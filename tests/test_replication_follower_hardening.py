"""The follower, hardened after review (object_replication, replication plan
phase 4). Same two in-process boxes as tests/test_replication_follower.py.

  * a box that already holds rows is not made a follower unless the operator
    says its rows may be replaced;
  * nothing the primary sends makes a pull raise: every failure is a saved
    state with a backoff;
  * a page is refused on its shape before it is parsed;
  * the follower's records reach the disk before its position does;
  * the transport ignores proxy settings and has one deadline per request;
  * a key file owned by someone else is refused;
  * a create entry cannot overwrite a row;
  * the schema is compared on every pull;
  * device tokens stop working on a follower that has stopped or gone stale.
"""

from __future__ import annotations

import json
import os
import tracemalloc
from pathlib import Path

import pytest

import object_ops_log
import object_records
import object_replication as replication
import object_replication_journal as journal
from test_replication_follower import (  # noqa: F401 - boxes is a fixture
    boxes,
    files_of,
    follower_state,
    pull,
    transport_to,
    write_note,
)


def _rows(box, collection="notes"):
    with box.active():
        return object_records._read_collection_records(collection, base_dir=box.data)


# --- a box that already holds rows -------------------------------------------------------------


def _write_before_following(follower, record_id):
    """Rows written while the box ran without replication (so its journal is
    empty), before it was pointed at a primary."""
    env = dict(follower.env)
    follower.env.update({replication.FOLLOWER_OF_ENV: None, journal.ENABLE_ENV: "false"})
    journal.forget()
    try:
        write_note(follower, record_id, "precious")
    finally:
        follower.env = env
        journal.forget()


def test_a_box_with_rows_is_not_made_a_follower(boxes):
    primary, follower = boxes
    write_note(primary, "n1")
    _write_before_following(follower, "mine")
    result = pull(primary, follower)
    assert result["state"] == "misconfigured" and not result["reseeded"]
    assert [row["id"] for row in _rows(follower)] == ["mine"]
    error = follower_state(follower)["last_error"]
    assert "notes" in error and replication.REPLACE_LOCAL_DATA_ENV in error
    assert journal.read_state(follower.data) in (None, {}) or \
        journal.read_state(follower.data)["role"] != journal.ROLE_FOLLOWER
    events = object_ops_log.read_events(kind=object_ops_log.REPLICATION, base_dir=follower.data,
                                        event="follower_refused_local_data")
    assert len(events) == 1
    # Asked again: still refused, one ops line for the one refusal.
    assert pull(primary, follower)["state"] == "misconfigured"
    assert len(object_ops_log.read_events(kind=object_ops_log.REPLICATION,
                                          base_dir=follower.data,
                                          event="follower_refused_local_data")) == 1


def test_the_operator_can_let_the_rows_be_replaced(boxes):
    primary, follower = boxes
    write_note(primary, "n1")
    _write_before_following(follower, "mine")
    follower.env[replication.REPLACE_LOCAL_DATA_ENV] = "1"
    result = pull(primary, follower)
    assert result["state"] == "ok" and result["reseeded"]
    assert [row["id"] for row in _rows(follower)] == ["n1"]
    assert journal.read_state(follower.data)["role"] == journal.ROLE_FOLLOWER
    # Once a follower, its own (replicated) rows are no reason to refuse.
    del follower.env[replication.REPLACE_LOCAL_DATA_ENV]
    write_note(primary, "n2")
    assert pull(primary, follower)["state"] == "ok"


# --- nothing the primary sends makes a pull raise ----------------------------------------------


def _answering(primary, follower, body, *, status=200, route="changes"):
    """The primary's real answers, except ``route``, which answers ``body``."""
    inner = transport_to(primary, follower.key)

    def call(name, query, max_bytes):
        if name == route:
            return replication.Answer(status, {}, body)
        return inner(name, query, max_bytes)

    return call


def _backed_off(follower, moment):
    state = follower_state(follower)
    return state["next_attempt_at"] is not None and state["next_attempt_at"] > moment


@pytest.mark.parametrize("status, body", [
    (200, b"[" * 200_000 + b"]" * 200_000),
    (200, b'{"status":"ok","entries":' + b"[" * 60_000 + b"]" * 60_000 + b"}"),
    (500, b"[" * 60_000 + b"]" * 5_000),
    (409, b"{" * 60_000),
    (200, b'{"a":' * 30 + b"1" + b"}" * 30),
])
def test_deep_json_is_refused_without_raising(boxes, status, body):
    primary, follower = boxes
    pull(primary, follower)
    write_note(primary, "n1")
    before = files_of(follower)
    result = pull(primary, follower, transport=_answering(primary, follower, body,
                                                          status=status), now=1000.0)
    assert result["state"] == "rejected", follower_state(follower)
    assert _backed_off(follower, 1000.0) and follower_state(follower)["last_error"]
    assert files_of(follower) == before


def test_deep_json_in_a_snapshot_is_refused_without_raising(boxes):
    primary, follower = boxes
    result = pull(primary, follower, transport=_answering(
        primary, follower, b"[" * 200_000 + b"]" * 200_000, route="snapshot"), now=1000.0)
    assert result["state"] == "rejected" and _backed_off(follower, 1000.0)


def test_anything_unexpected_is_a_saved_state_with_a_backoff(boxes):
    primary, follower = boxes
    pull(primary, follower)

    def broken(route, query, max_bytes):
        raise RuntimeError("drk_ something the primary said")

    result = pull(primary, follower, transport=broken, now=1000.0)
    state = follower_state(follower)
    assert result["state"] == state["state"] == "local_error"
    assert "RuntimeError" in state["last_error"] and "drk_" not in state["last_error"]
    assert _backed_off(follower, 1000.0) and state["failures"] == 1


def test_an_error_outside_the_pages_does_not_raise_either(boxes, monkeypatch):
    primary, follower = boxes
    pull(primary, follower)

    def broken(*args, **kwargs):
        raise journal.ReplicationError("state.json cannot be read")

    monkeypatch.setattr(replication, "adopt_role", broken)
    result = pull(primary, follower, now=1000.0)
    assert result["state"] == "local_error" and _backed_off(follower, 1000.0)


# --- a page is refused on its shape before it is parsed ----------------------------------------


def _parse_spy(monkeypatch):
    sizes: list[int] = []
    real = json.loads

    def loads(text, *args, **kwargs):
        sizes.append(len(text))
        return real(text, *args, **kwargs)

    monkeypatch.setattr(replication.json, "loads", loads)
    return sizes


def test_a_page_of_tokens_is_refused_before_parsing(boxes, monkeypatch):
    primary, follower = boxes
    pull(primary, follower)
    write_note(primary, "n1")
    count = (replication.CHANGES_MAX_BYTES - 64) // 3
    body = b'{"status":"ok","entries":[' + b",".join([b"{}"] * count) + b"]}"
    assert len(body) <= replication.CHANGES_MAX_BYTES
    asked: list = []
    inner = _answering(primary, follower, body)

    def call(route, query, max_bytes):
        asked.append((route, query.get("limit"), max_bytes))
        return inner(route, query, max_bytes)

    sizes = _parse_spy(monkeypatch)
    tracemalloc.start()
    try:
        result = pull(primary, follower, transport=call)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result["state"] == "rejected"
    assert "tokens" in follower_state(follower)["last_error"]
    assert not [size for size in sizes if size > 100_000], sizes
    # Parsing it would cost ~40 bytes a token (over 100 MiB); refused, a few copies.
    assert peak < 6 * len(body), peak
    # Asked once whole, once one entry at a time.
    assert [(route, limit) for route, limit, _ in asked] == [
        ("changes", str(replication.PAGE_LIMIT)), ("changes", "1")]
    assert asked[1][2] == replication.ENTRY_MAX_BYTES


def test_a_large_entry_is_fetched_alone(boxes, monkeypatch):
    primary, follower = boxes
    pull(primary, follower)
    write_note(primary, "small")
    write_note(primary, "large", body="x" * 5000)
    write_note(primary, "after")
    monkeypatch.setattr(replication, "CHANGES_MAX_BYTES", 4000)
    log: list = []
    result = pull(primary, follower, transport=transport_to(primary, follower.key, log))
    assert result["state"] == "ok", follower_state(follower)
    assert {row["id"] for row in _rows(follower)} == {"small", "large", "after"}
    assert ("1",) in {(query["limit"],) for route, query in log if route == "changes"}


def test_a_snapshot_is_prescanned_too(boxes, monkeypatch):
    primary, follower = boxes
    write_note(primary, "n1")
    monkeypatch.setattr(replication, "SNAPSHOT_MAX_TOKENS", 5)
    sizes = _parse_spy(monkeypatch)
    result = pull(primary, follower)
    assert result["state"] == "rejected" and "tokens" in follower_state(follower)["last_error"]
    assert sizes == [] or max(sizes) < 1000


# --- the rows reach the disk before the position -----------------------------------------------


def _fd_path(fd):
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        import fcntl

        return fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0").decode()


def test_rows_are_fsynced_before_the_position_is_saved(boxes, monkeypatch):
    primary, follower = boxes
    pull(primary, follower)
    for index in range(3):
        write_note(primary, f"n{index}")
    events: list = []
    real_fsync, real_save = os.fsync, replication._save

    def fsync(fd):
        events.append(("fsync", os.path.realpath(_fd_path(fd))))
        return real_fsync(fd)

    def save(base_dir, state):
        events.append(("save", state["seq"]))
        return real_save(base_dir, state)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(replication, "_save", save)
    result = pull(primary, follower)
    assert result["applied"] == 3
    notes = os.path.realpath(object_records.collection_records_file("notes",
                                                                     base_dir=follower.data))
    saves = [index for index, event in enumerate(events) if event[0] == "save"]
    advancing = [index for index in saves if events[index][1] is not None]
    state_dir = os.path.realpath(replication.follower_path(follower.data).parent)
    checked = 0
    previous = -1
    for index in advancing:
        between = [path for kind, path in events[previous + 1:index]
                   if kind == "fsync" and not path.startswith(state_dir)]
        if between:  # an entry was stored since the last save
            assert any(Path(path).name.startswith(".records.tsv.") for path in between), between
            assert notes in between and os.path.dirname(notes) in between, between
            checked += 1
        previous = index
    assert checked == 3, events
    # follower.json itself: its temp file and its directory, inside every save.
    assert sum(1 for kind, path in events if kind == "fsync" and path == state_dir) >= 3
    assert sum(1 for kind, path in events if kind == "fsync"
               and Path(path).name.startswith(".follower.json.")) >= 3
