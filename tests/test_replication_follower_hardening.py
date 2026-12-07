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

import contextlib
import json
import os
import socket
import threading
import time
import tracemalloc
from pathlib import Path

import pytest

import object_ops_log
import object_device_tokens
import object_records
import object_replication as replication
import object_schemas
import object_server
import object_replication_journal as journal
from test_replication_follower import (  # noqa: F401 - boxes is a fixture
    _page_with,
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


# --- the transport: no proxy, one deadline -----------------------------------------------------


class _Local:
    """A one-connection-at-a-time HTTP server on 127.0.0.1 that sends
    ``parts`` (bytes), sleeping ``gap`` seconds between them."""

    def __init__(self, parts, gap=0.0):
        self.parts, self.gap = parts, gap
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(4)
        self.port = self.listener.getsockname()[1]
        self.asked = []
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            try:
                conn, _addr = self.listener.accept()
            except OSError:
                return
            with conn:
                with contextlib.suppress(OSError):
                    self.asked.append(conn.recv(65536))
                    for part in self.parts:
                        conn.sendall(part)
                        time.sleep(self.gap)

    def close(self):
        self.listener.close()

    def settings(self, key_file):
        return replication.FollowerSettings(primary=f"http://127.0.0.1:{self.port}",
                                            key_file=str(key_file),
                                            streams=frozenset({"notes"}))


OK_BODY = b'{"status":"ok"}'
OK_ANSWER = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
             + str(len(OK_BODY)).encode() + b"\r\nConnection: close\r\n\r\n" + OK_BODY)


def test_the_transport_ignores_proxy_settings(monkeypatch, tmp_path):
    for name in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy",
                 "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")  # discard: nothing listens
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    server = _Local([OK_ANSWER])
    try:
        call = replication.http_transport(server.settings(tmp_path / "k"), "drk_" + "a" * 32)
        answer = call("changes", {"after": "0"}, 1024)
    finally:
        server.close()
    assert answer.status == 200 and answer.body == OK_BODY
    assert server.asked and server.asked[0].startswith(b"GET /replication/changes?after=0 ")


@pytest.mark.parametrize("parts", [
    # The body, one byte at a time.
    [b"HTTP/1.1 200 OK\r\nContent-Length: 40\r\n\r\n"] + [b"x"] * 40,
    # The headers, one line at a time.
    [b"HTTP/1.1 200 OK\r\n"] + [b"X-Slow: 1\r\n"] * 40 + [b"Content-Length: 0\r\n\r\n"],
])
def test_a_request_has_one_deadline_however_slowly_bytes_come(monkeypatch, tmp_path, parts):
    monkeypatch.setattr(replication, "REQUEST_TIMEOUT_SECONDS", 5.0)
    monkeypatch.setattr(replication, "REQUEST_DEADLINE_SECONDS", 0.5)
    server = _Local(parts, gap=0.1)
    try:
        call = replication.http_transport(server.settings(tmp_path / "k"), "drk_" + "a" * 32)
        started = time.monotonic()
        with pytest.raises(replication.Unreachable) as caught:
            call("changes", {"after": "0"}, 1024)
        took = time.monotonic() - started
    finally:
        server.close()
    assert "longer than" in str(caught.value)
    # Without a deadline the 40 gaps of 0.1 s take at least 4 s (sleeps never
    # run short), so anything under that shows the deadline ended it; the
    # slack over 0.5 s is for a loaded machine.
    assert took < 3.5, took


# --- the key file ------------------------------------------------------------------------------


def test_a_key_file_owned_by_someone_else_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "key"
    replication.write_key_file(path, "drk_" + "a" * 32)
    assert replication.read_key(str(path)) == "drk_" + "a" * 32
    real = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real + 1)
    with pytest.raises(replication.KeyFileError) as caught:
        replication.read_key(str(path))
    assert "another user" in str(caught.value) and "drk_" not in str(caught.value)


# --- a create cannot replace a row -------------------------------------------------------------


def test_a_create_entry_cannot_overwrite_a_row(boxes):
    primary, follower = boxes
    write_note(primary, "victim", "kept")
    pull(primary, follower)
    write_note(primary, "n1")
    victim = [row for row in _rows(follower) if row["id"] == "victim"][0]

    def forge(page):
        entry = page["entries"][-1]
        after = {"id": "victim", "title": "evil", "body": ""}
        entry["body"].update(id="victim", after=after, before=None, change=None,
                             before_rev=journal.row_rev(victim),
                             after_rev=journal.row_rev(after))
        # A primary that lies can hash its lie: the chain holds.
        page["chain"] = journal.line_hash(journal.encode_entry(entry))

    before = files_of(follower)
    result = pull(primary, follower, transport=_page_with(primary, follower, forge))
    assert result["state"] == "rejected", follower_state(follower)
    assert files_of(follower) == before


# --- the schema, on every pull -----------------------------------------------------------------


def _change_schema(box, extra="flag"):
    path = box.data / "schemas" / "notes.json"
    schema = json.loads(path.read_text())
    schema["fields"].append({"name": extra, "type": "text"})
    path.write_text(json.dumps(schema))
    object_schemas._SCHEMA_CACHE.clear()


@pytest.mark.parametrize("side", ["follower", "primary"])
def test_a_schema_change_on_either_side_stops_the_next_pull(boxes, side):
    primary, follower = boxes
    pull(primary, follower)
    _change_schema(follower if side == "follower" else primary)
    write_note(primary, "n1")
    before = files_of(follower)
    result = pull(primary, follower)
    state = follower_state(follower)
    assert result["state"] == state["state"] == "schema_mismatch", state
    assert state["divergence"]["stream"] == "notes" and state["divergence"]["kind"] == "schema"
    assert files_of(follower) == before
    events = object_ops_log.read_events(kind=object_ops_log.REPLICATION, base_dir=follower.data,
                                        event="follower_diverged")
    assert events and events[0]["entry_kind"] == "schema"
    # Stopped until a person asks for a reseed.
    assert pull(primary, follower)["state"] == "schema_mismatch"


def test_a_page_without_schemas_is_still_read(boxes):
    """An older primary sends none: the snapshot's check is all there is."""
    primary, follower = boxes
    pull(primary, follower)
    write_note(primary, "n1")
    result = pull(primary, follower,
                  transport=_page_with(primary, follower, lambda page: page.pop("schemas")))
    assert result["state"] == "ok" and result["applied"] == 1


def test_schemas_of_the_wrong_shape_are_refused(boxes):
    primary, follower = boxes
    pull(primary, follower)
    write_note(primary, "n1")
    result = pull(primary, follower, transport=_page_with(
        primary, follower, lambda page: page.update(schemas={"notes": "../x"})))
    assert result["state"] == "rejected"


# --- device tokens on a follower ---------------------------------------------------------------


def _token(primary, follower, name="a.example.net"):
    with primary.active():
        _row, raw, _old = object_device_tokens.issue_token(name, "u1", base_dir=primary.data)
    assert pull(primary, follower)["state"] == "ok"
    return raw


def _probe(follower, raw):
    return follower.call("GET", "/objects/probe_reader",
                         headers=[("authorization", f"Bearer {raw}")])


def _last_ok(follower, seconds_ago):
    state = follower_state(follower)
    state["last_ok_at"] = replication._utc(time.time() - seconds_ago)
    replication._save(follower.data, state)


def test_a_token_works_on_a_fresh_follower(boxes):
    primary, follower = boxes
    raw = _token(primary, follower)
    status, _headers, payload = _probe(follower, raw)
    assert status == 200 and payload == {"read": True}


def test_a_token_is_refused_once_the_follower_is_stale(boxes):
    primary, follower = boxes
    raw = _token(primary, follower)
    follower.env[replication.TOKEN_STALE_ENV] = "600"
    _last_ok(follower, 590)
    assert _probe(follower, raw)[0] == 200
    _last_ok(follower, 610)
    status, headers, payload = _probe(follower, raw)
    assert status == 503 and payload["code"] == object_server.IDENTITY_STORE_UNAVAILABLE_CODE
    # Not counted against the device: it did nothing wrong.
    assert not object_ops_log.read_events(base_dir=follower.data,
                                          event=object_server.DEVICE_TOKEN_REFUSED_EVENT)
    # A good pull and it works again.
    assert pull(primary, follower)["state"] == "ok"
    assert _probe(follower, raw)[0] == 200


def test_the_default_threshold_is_fifteen_minutes(boxes):
    primary, follower = boxes
    raw = _token(primary, follower)
    _last_ok(follower, 890)
    assert _probe(follower, raw)[0] == 200
    _last_ok(follower, 910)
    assert _probe(follower, raw)[0] == 503


def test_a_token_is_refused_on_a_stopped_follower(boxes):
    primary, follower = boxes
    raw = _token(primary, follower)
    state = follower_state(follower)
    state.update(state=replication.STATE_DIVERGED, divergence={"seq": 1})
    replication._save(follower.data, state)
    assert _probe(follower, raw)[0] == 503


def test_a_token_is_refused_before_the_first_pull(boxes):
    primary, follower = boxes
    raw = _token(primary, follower)
    replication.follower_path(follower.data).unlink()
    assert _probe(follower, raw)[0] == 503


def test_the_primary_is_not_affected(boxes):
    primary, _follower = boxes
    with primary.active():
        _row, raw, _old = object_device_tokens.issue_token("p.example.net", "u1",
                                                           base_dir=primary.data)
    assert primary.call("GET", "/objects/probe_reader",
                        headers=[("authorization", f"Bearer {raw}")])[0] == 200


def test_a_token_a_follower_cannot_revoke_is_refused_401(boxes, monkeypatch):
    """The dns_names check wants it revoked; a follower cannot write the
    token store, and the request is still a counted 401, not a 409."""
    primary, follower = boxes
    raw = _token(primary, follower)
    monkeypatch.setattr(object_server, "_device_token_may_authenticate",
                        lambda check: "dns_names_row_gone")
    status, _headers, payload = _probe(follower, raw)
    assert status == 401 and payload["code"] == object_server.DEVICE_TOKEN_INVALID_CODE
    assert object_ops_log.read_events(base_dir=follower.data,
                                      event=object_server.DEVICE_TOKEN_REFUSED_EVENT)
    assert all(row.active for row in object_device_tokens.read_rows(base_dir=follower.data))


# --- the pre-scan is linear --------------------------------------------------------------------


def _unclosed(size):
    """An opening quote that never closes, then escaped quotes: the shape
    that made a one-pattern string match quadratic."""
    return b'{"status":"ok","entries":["' + b'\\"' * (size // 2)


def _refusal_time(body, max_bytes, max_tokens, runs=5):
    """The best of a few runs (the least disturbed by a loaded machine),
    and why the last one was refused."""
    best, why = None, ""
    for _ in range(runs):
        started = time.perf_counter()
        with pytest.raises(replication._Rejected) as caught:
            replication._prescan(body, max_bytes, max_tokens)
        took = time.perf_counter() - started
        best = took if best is None else min(best, took)
        why = str(caught.value)
    return best, why


def test_an_unclosed_string_is_refused_in_linear_time():
    """No wall-clock bound: a loaded machine slows both sizes alike, so
    only the growth is measured. The large body is 8x the small one;
    linear work costs about 8x, the quadratic scan about 64x. The floor
    on ``small`` keeps timer noise on a very fast run from inflating
    the ratio. The sizes are small because the quadratic scan this
    guards against takes about a minute on 64 KiB; the largest
    permitted body is refused only after the ratio has held."""
    small, _ = _refusal_time(_unclosed(8 * 1024), 1 << 30, 1 << 30)
    large, why = _refusal_time(_unclosed(64 * 1024), 1 << 30, 1 << 30, runs=2)
    assert "never closes" in why
    assert large < 24 * max(small, 0.0005), (small, large)
    _whole, why = _refusal_time(_unclosed(replication.CHANGES_MAX_BYTES - 64),
                                replication.CHANGES_MAX_BYTES, replication.PAGE_MAX_TOKENS,
                                runs=1)
    assert "never closes" in why


def test_an_unclosed_string_in_a_page_or_an_error_body_ends_the_pull_quickly(boxes, monkeypatch):
    """Quickly is shown by the mechanism, not a clock: the pre-scan refuses
    the body, so json.loads is never given it, and the pull asks the
    primary for it once and stops (no retry, no second page)."""
    primary, follower = boxes
    pull(primary, follower)
    write_note(primary, "n1")
    parsed, asked = [], []

    real_loads = replication.json.loads

    def watching_loads(text, *args, **kwargs):
        if '\\"\\"' in text:  # the hostile body; the state files are not it
            parsed.append(len(text))
        return real_loads(text, *args, **kwargs)

    for status, body in ((200, _unclosed(replication.CHANGES_MAX_BYTES - 64)),
                         (500, _unclosed(replication.ERROR_BODY_MAX_BYTES))):
        inner = _answering(primary, follower, body, status=status)
        asked.clear()

        def counting(name, query, max_bytes, inner=inner):
            asked.append(name)
            return inner(name, query, max_bytes)

        with monkeypatch.context() as patch:
            patch.setattr(replication.json, "loads", watching_loads)
            result = pull(primary, follower, transport=counting)
        assert not parsed, "json.loads was given a body the pre-scan should have refused"
        assert asked.count("changes") == 1, asked
        assert result["state"] == "rejected", follower_state(follower)


def test_strings_with_escapes_still_parse():
    page = {"title": 'say "hi" \\ back\\slash \\"', "list": ["]", "{", "\\", ',"x":['],
            "nested": {"a": ["\\\\", "\""]}}
    body = json.dumps(page).encode()
    replication._prescan(body, 1 << 20, 100)
    assert replication._json_answer(replication.Answer(200, {}, body), 1 << 20) == page
