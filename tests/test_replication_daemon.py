"""The follower's daemon, ops page, digest pass and divergence item
(object_daemon, object_replication, replication plan phase 5).

Two boxes in one process, as tests/test_replication_follower.py runs them
(its fixture and in-process transport are reused). What is proved here:

  * a follower daemon runs only its heartbeat, the pull, the digest pass,
    the rate-limit cleanup and the attention sync, and never any other
    pass (a reaction run on a follower would run twice: once on the
    primary, once here);
  * with replication off (and on a primary) the daemon runs every pass in
    exactly the order it always has;
  * the pull pass honours follower.json's backoff and asks again at once
    while the primary says has_more;
  * the digest pass reports a one-byte difference in a row no entry
    touches, within one pass; it never compares a copy that is a step
    behind or ahead of the primary's digest;
  * lag, time since the last good pull and the divergence are on
    /admin/ops and /admin/replication, and nowhere for anyone but an admin;
  * one attention item per divergence, however many passes see it.
"""

from __future__ import annotations

import json
import sys
import time

import pytest

import object_attention
import object_daemon
import object_daemon_status
import object_ops_log
import object_records
import object_replication as replication
import object_replication_journal as journal
from test_replication_follower import (  # noqa: F401 - the fixture
    STREAMS,
    _hand_edit,
    assert_converged,
    boxes,
    files_of,
    follower_state,
    pull,
    transport_to,
    update_note,
    write_event,
    write_note,
)

SKIPPED_PASSES = (
    "process_scheduler", "process_queue", "process_events", "process_compactions",
    "process_replication_prune", "process_stale_transitions", "process_rollups",
    "process_materializations", "process_notifications", "process_email_outbox",
    "process_connectors", "process_analytics_retention", "process_change_log_retention",
    "process_restore_point_retention", "process_scheduled_backup", "process_attention",
    "cleanup_events",
)

# The order main()'s loop ran its passes in before followers existed.
PRIMARY_ORDER = [
    "_beat", "process_scheduler", "process_queue", "process_events", "cleanup_ratelimit",
    "process_compactions", "process_replication_prune", "process_stale_transitions",
    "process_rollups", "process_materializations", "process_notifications",
    "dispatch_pending", "process_email_outbox", "process_connectors",
    "process_analytics_retention", "process_change_log_retention",
    "process_restore_point_retention", "process_scheduled_backup", "process_attention",
    "cleanup_events",
]

FOLLOWER_ORDER = ["_beat", "process_follower_pull", "process_follower_digest",
                  "cleanup_ratelimit", "sync_attention"]


def _spy_on_every_pass(monkeypatch) -> list[str]:
    calls: list[str] = []

    def spy(name):
        def record(*_args, **_kwargs):
            calls.append(name)
            return [] if name == "process_follower_pull" else None
        return record

    for name in (*SKIPPED_PASSES, "_beat", "cleanup_ratelimit", "process_follower_pull",
                 "process_follower_digest", "sync_attention"):
        monkeypatch.setattr(object_daemon, name, spy(name))
    monkeypatch.setattr(object_daemon.object_change_dispatch, "dispatch_pending",
                        spy("dispatch_pending"))
    return calls


def test_a_follower_daemon_never_calls_a_skipped_pass(boxes, monkeypatch):
    """Each skipped pass is a spy. Three polls on a follower: the four
    follower passes (and the attention sync), in order, every poll; no
    other pass, ever. Decided from the environment, as the server decides
    what is read-only."""
    _primary, follower = boxes
    calls = _spy_on_every_pass(monkeypatch)
    with follower.active():
        loop = object_daemon.DaemonLoop()
        for _poll in range(3):
            object_daemon.run_passes(follower.data, object(), loop)
    assert calls == FOLLOWER_ORDER * 3
    assert not set(calls) & {*SKIPPED_PASSES, "dispatch_pending"}


def test_the_primary_daemon_runs_every_pass_in_the_old_order(boxes, monkeypatch):
    """A primary (replication on, no DBBASIC_FOLLOWER_OF) and a box with
    replication off: the loop body is the one main() always ran, pass for
    pass, and no follower pass runs."""
    primary, _follower = boxes
    calls = _spy_on_every_pass(monkeypatch)
    with primary.active():
        object_daemon.run_passes(primary.data, object(), object_daemon.DaemonLoop())
    assert calls == PRIMARY_ORDER
    calls.clear()
    monkeypatch.setenv(journal.ENABLE_ENV, "false")
    with primary.active():
        loop = object_daemon.DaemonLoop()
        object_daemon.run_passes(primary.data, object(), loop)
        object_daemon.run_passes(primary.data, None, loop)
    # The second poll: no runtime (no scheduler/queue/events), and the event
    # cleanup waits for its own interval, as before.
    assert calls == PRIMARY_ORDER + [name for name in PRIMARY_ORDER if name not in {
        "process_scheduler", "process_queue", "process_events", "cleanup_events"}]


def test_the_daemon_status_and_banner_say_follower_reactions_off(boxes):
    primary, follower = boxes
    with follower.active():
        status = object_daemon_status.daemon_status(base_dir=follower.data)
        banner = object_daemon.follower_banner(replication.primary_url())
    reactions = status["daemon"]["reactions"]
    assert reactions["follower"]["message"] == "follower: reactions off"
    assert {p["id"] for p in reactions["problems"]} <= {"daemon_not_running"}
    assert banner.startswith("Follower: reactions off")
    with primary.active():
        assert "follower" not in object_daemon_status.daemon_status(
            base_dir=primary.data)["daemon"]["reactions"]


# --- the pull pass --------------------------------------------------------------------------


def test_the_pull_pass_respects_the_backoff(boxes):
    primary, follower = boxes
    pull(primary, follower)
    state = follower_state(follower)
    state.update(state="unreachable", failures=3, next_attempt_at=time.time() + 120)
    replication._save(follower.data, state)
    write_note(primary, "n1")
    log: list = []
    with follower.active():
        [summary] = object_daemon.process_follower_pull(
            base_dir=follower.data, transport=transport_to(primary, follower.key, log))
    assert summary["waited"] and log == []
    with follower.active():
        [summary] = object_daemon.process_follower_pull(
            base_dir=follower.data, transport=transport_to(primary, follower.key, log),
            now=time.time() + 121)
    assert summary["state"] == "ok" and summary["applied"] == 1 and log


def test_the_pull_pass_asks_again_while_the_primary_has_more(boxes, monkeypatch):
    """Pages of 4 entries and one page per pull_once call: one pass still
    stores all 30 writes, calling pull_once again each time it said more."""
    primary, follower = boxes
    pull(primary, follower)
    for index in range(30):
        write_note(primary, f"n{index}")
    monkeypatch.setattr(replication, "PAGE_LIMIT", 4)
    monkeypatch.setattr(object_daemon, "FOLLOWER_PULL_PAGES", 1)
    log: list = []
    with follower.active():
        summaries = object_daemon.process_follower_pull(
            base_dir=follower.data, transport=transport_to(primary, follower.key, log))
    assert len(summaries) >= 8 and all(s["more"] for s in summaries[:-1])
    assert not summaries[-1]["more"]
    assert sum(s["applied"] for s in summaries) == 30
    assert_converged(primary, follower)


# --- the digest pass ------------------------------------------------------------------------


def digest(primary, follower, **kwargs):
    kwargs.setdefault("transport", transport_to(primary, follower.key))
    with follower.active():
        return replication.digest_once(follower.data, **kwargs)


def _flip_one_byte(follower, collection, old: bytes, new: bytes):
    """A disk (or a person with an editor) changes one byte of a stored row."""
    path = object_records.collection_records_file(collection, base_dir=follower.data)
    data = path.read_bytes()
    assert data.count(old) == 1 and len(old) == len(new)
    path.write_bytes(data.replace(old, new))
    stat = path.stat()
    # A new mtime, so no cache can answer from before the edit.
    import os
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))


def test_equal_copies_compare_clean(boxes):
    primary, follower = boxes
    write_note(primary, "n1", "hello")
    write_event(primary, "e1")
    pull(primary, follower)
    result = digest(primary, follower)
    assert result["diverged"] is None and result["error"] is None
    assert sorted(result["compared"]) == sorted(STREAMS)
    assert follower_state(follower)["state"] == "ok"
    assert follower_state(follower)["last_digest_at"]


def test_a_one_byte_difference_is_reported_within_one_digest_pass(boxes):
    """No entry will ever touch n1 again, so only the digest can see it."""
    primary, follower = boxes
    write_note(primary, "n1", "hello")
    write_note(primary, "n2", "other")
    pull(primary, follower)
    _flip_one_byte(follower, "notes", b"hello", b"hellp")
    edited = files_of(follower)
    result = digest(primary, follower)
    divergence = result["diverged"]
    assert divergence and divergence["stream"] == "notes" and divergence["kind"] == "digest"
    assert divergence["expected_rev"] == primary.digest("notes")["hash"]
    assert divergence["local_rev"] == follower.digest("notes")["hash"]
    state = follower_state(follower)
    assert state["state"] == "diverged" and state["divergence"] == divergence
    assert files_of(follower) == edited  # nothing overwritten
    events = object_ops_log.read_events(kind=object_ops_log.REPLICATION, base_dir=follower.data)
    assert [e for e in events if "follower_diverged" in json.dumps(e)]
    # Stopped: the pull does not even ask.
    log: list = []
    assert pull(primary, follower, transport=transport_to(primary, follower.key, log))[
        "state"] == "diverged" and log == []


def test_a_copy_behind_the_primarys_digest_is_pulled_forward_then_compared(boxes):
    """Not compared as it stands (a step behind is not a divergence): the
    pass first pulls to the digest's seq, under its lock, then compares."""
    primary, follower = boxes
    write_note(primary, "n1", "hello")
    pull(primary, follower)
    write_note(primary, "n2", "not pulled yet")
    result = digest(primary, follower)
    assert result["diverged"] is None and result["pulled"] == 1
    assert "notes" in result["compared"]
    assert follower_state(follower)["state"] == "ok"


def test_a_stream_stored_after_the_primarys_digest_is_not_compared(boxes):
    """The primary's digest was taken (seq S); then the follower stored a
    notes entry after S. Its notes copy is newer than that digest and must
    not be compared; events, untouched since, is."""
    primary, follower = boxes
    write_note(primary, "n1", "hello")
    write_event(primary, "e1")
    pull(primary, follower)
    captured = []
    real = transport_to(primary, follower.key)
    captured.append(real("digest", {"collections": ",".join(sorted(STREAMS))}, 1 << 20))
    update_note(primary, "n1", title="later")
    pull(primary, follower)

    def stale(route, query, max_bytes):
        if route == "digest":
            return captured[0]
        return real(route, query, max_bytes)

    # The stale digest says seq S; this follower is now past S.
    state = follower_state(follower)
    answer = json.loads(captured[0].body)
    stale_seq = answer["collections"]["notes"]["seq"]
    assert state["seq"] > stale_seq and state["applied_seqs"]["notes"] > stale_seq
    result = digest(primary, follower, transport=stale)
    assert result["diverged"] is None
    assert "notes" in result["skipped"] and "events" in result["compared"]


def test_the_daemon_runs_the_digest_when_idle_after_catching_up(boxes, monkeypatch):
    monkeypatch.setenv(object_daemon.REPLICATION_DIGEST_INTERVAL_ENV, "3600")
    primary, follower = boxes
    pull(primary, follower)
    loop = object_daemon.DaemonLoop()
    loop.last_digest = time.time()  # the timer is not due
    transport = transport_to(primary, follower.key)
    write_note(primary, "n1", "hello")
    with follower.active():
        pulled = object_daemon.process_follower_pull(base_dir=follower.data,
                                                     transport=transport, now=time.time())
        assert pulled[-1]["applied"] == 1
        # Caught up, but not yet idle: no digest.
        assert object_daemon.process_follower_digest(
            base_dir=follower.data, loop=loop, pulled=pulled, transport=transport,
            now=loop.last_digest + 31) is None
        idle = object_daemon.process_follower_pull(base_dir=follower.data,
                                                   transport=transport, now=time.time())
        assert idle[-1]["applied"] == 0
        result = object_daemon.process_follower_digest(
            base_dir=follower.data, loop=loop, pulled=idle, transport=transport,
            now=loop.last_digest + 32)
    assert result is not None and "notes" in result["compared"]
    assert not loop.digest_after_catch_up


# --- the ops page and /admin/replication -----------------------------------------------------


def _diverge(primary, follower):
    write_note(primary, "n1", "original")
    pull(primary, follower)
    _hand_edit(follower, "notes", "n1", title="edited by hand")
    update_note(primary, "n1", title="from the primary")
    assert pull(primary, follower)["state"] == "diverged"


def test_lag_and_time_since_the_last_pull_are_on_the_ops_page(boxes, monkeypatch):
    primary, follower = boxes
    pull(primary, follower)
    for index in range(10):
        write_note(primary, f"n{index}")
    monkeypatch.setattr(replication, "PAGE_LIMIT", 4)
    pull(primary, follower, max_pages=1)  # four of the ten
    status, _h, ops = follower.call("GET", "/admin/ops")
    assert status == 200
    panel = ops["replication"]
    assert panel["role"] == "follower" and panel["state"] == "ok"
    assert panel["primary"] == replication.primary_url() or panel["primary"]
    assert panel["epoch"] == 1
    assert panel["lag_entries"] == 6
    assert panel["lag_seconds"] is not None and panel["seconds_since_last_ok"] is not None
    assert panel["divergence"] is None and panel["schema_mismatch"] is None
    status, _h, body = follower.call("GET", "/admin/replication")
    assert status == 200 and body["replication"]["lag_entries"] == 6
    pull(primary, follower)
    caught_up = follower.call("GET", "/admin/replication")[2]["replication"]
    assert caught_up["lag_entries"] == 0 and caught_up["lag_seconds"] == 0


def test_the_divergence_is_on_the_ops_page_and_admin_replication(boxes):
    primary, follower = boxes
    _diverge(primary, follower)
    for path in ("/admin/ops", "/admin/replication"):
        status, _h, body = follower.call("GET", path)
        assert status == 200, path
        panel = body["replication"]
        assert panel["state"] == "diverged"
        assert panel["divergence"]["id"] == "n1" and panel["divergence"]["stream"] == "notes"
        assert panel["divergence"]["expected_rev"] != panel["divergence"]["local_rev"]


def test_a_schema_mismatch_is_on_admin_replication(boxes):
    primary, follower = boxes
    pull(primary, follower)
    schema = follower.data / "schemas" / "notes.json"
    changed = json.loads(schema.read_text())
    changed["fields"].append({"name": "extra", "type": "text"})
    schema.write_text(json.dumps(changed))
    write_note(primary, "n1")
    assert pull(primary, follower)["state"] == "schema_mismatch"
    panel = follower.call("GET", "/admin/replication")[2]["replication"]
    assert panel["schema_mismatch"]["stream"] == "notes" and panel["divergence"] is None


def test_the_replication_panel_is_for_admins_only(boxes):
    primary, follower = boxes
    _diverge(primary, follower)
    for path in ("/admin/ops", "/admin/replication"):
        for headers in ([], [("authorization", "Token wrong-token")],
                        [("authorization", f"Bearer {follower.key}")]):
            status, _h, body = follower.call("GET", path, headers=headers)
            assert status in (401, 403), (path, headers, status)
            assert "divergence" not in json.dumps(body) and "n1" not in json.dumps(body)
    # A primary's /admin/ops is what it always was: no panel.
    assert "replication" not in primary.call("GET", "/admin/ops")[2]
    assert primary.call("GET", "/admin/replication")[2]["replication"]["role"] == "primary"


def test_admin_replication_is_not_routed_with_replication_off(boxes, monkeypatch):
    primary, _follower = boxes
    monkeypatch.setenv(journal.ENABLE_ENV, "false")
    status, _h, _body = primary.call("GET", "/admin/replication")
    assert status == 404


# --- the attention item ---------------------------------------------------------------------


@pytest.fixture
def with_attention(boxes):
    """app-nav's attention_counts schema on the follower, as it is on a box
    with the nav package installed."""
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "packages" / "app-nav" / "schemas"
    _primary, follower = boxes
    (follower.data / "schemas" / "attention_counts.json").write_text(
        (source / "attention_counts.json").read_text())
    replication._ATTENTION_SYNCED.clear()
    yield boxes
    replication._ATTENTION_SYNCED.clear()


def _attention_rows(follower):
    with follower.active():
        try:
            return object_records.read_collection_records(object_attention.COUNTS_COLLECTION,
                                                          base_dir=follower.data)
        except Exception:  # noqa: BLE001 - no file yet
            return []


def test_one_attention_item_per_divergence_not_one_per_pass(with_attention):
    """Four daemon polls over one divergence (the pull is stopped, so no
    poll asks the primary anything), the in-process memory dropped after
    each as a restart would: one item, written once."""
    primary, follower = with_attention
    _diverge(primary, follower)
    with follower.active():
        loop = object_daemon.DaemonLoop()
        for _poll in range(4):
            object_daemon.run_passes(follower.data, None, loop, follower=True)
            replication._ATTENTION_SYNCED.clear()
    rows = [r for r in _attention_rows(follower) if r["id"] == replication.ATTENTION_ITEM_ID]
    assert len(rows) == 1
    [row] = rows
    assert row["count"] == "1" and row["severity"] == "urgent"
    assert "n1" in row["detail"] and row["path"] == "/admin/replication"
    # Written once, not once per pass.
    log = follower.data / "record_changes" / object_attention.COUNTS_COLLECTION / "changes.jsonl"
    assert len(log.read_text().splitlines()) == 1
    events = object_ops_log.read_events(kind=object_ops_log.REPLICATION, base_dir=follower.data)
    assert len([e for e in events if "follower_diverged" in json.dumps(e)]) == 1
    # A person asks for a reseed; the pull is ok again; the item goes.
    with follower.active():
        replication.request_reseed(follower.data)
    assert pull(primary, follower)["state"] == "ok"
    with follower.active():
        assert replication.sync_attention(follower.data) == "cleared"
    assert not [r for r in _attention_rows(follower) if r["id"] == replication.ATTENTION_ITEM_ID]


def test_the_attention_item_is_shown_to_admins_only(with_attention):
    primary, follower = with_attention
    _diverge(primary, follower)
    with follower.active():
        assert replication.sync_attention(follower.data) == "raised"
        admin = object_attention.rows_for({"user_id": "1", "roles": ["admin"]},
                                          base_dir=follower.data)
        member = object_attention.rows_for({"user_id": "2", "roles": []},
                                           base_dir=follower.data)
    assert [r["id"] for r in admin] == [replication.ATTENTION_ITEM_ID]
    assert member == []


# --- the boot banner names held reactions -----------------------------------------------------


def test_the_boot_banner_says_held_reactions_after_a_promotion_until_released(boxes, tmp_path):
    """After a promotion the mail, connector and timed-transition passes
    wait for release-reactions. An operator who reads only the boot banner
    would otherwise see a daemon that looks healthy and sends nothing."""
    from test_replication_promotion import as_primary, caught_up, promote

    primary, follower = boxes
    with primary.active():
        assert object_daemon.held_reactions_banner(primary.data) == "Held reactions: none"
    assert object_daemon.held_reactions_banner(tmp_path / "no-replication") == "Held reactions: none"
    caught_up(primary, follower, "a1")
    promote(follower)
    as_primary(follower)
    with follower.active():
        banner = object_daemon.held_reactions_banner(follower.data)
        assert banner.startswith("Held reactions: 3 passes held")
        for named in ("mail", "connectors", "timed transitions", "/admin/replication",
                      "release-reactions"):
            assert named in banner
        replication.release_row_reactions(follower.data)
        assert object_daemon.held_reactions_banner(follower.data) == "Held reactions: none"


def test_the_banner_line_on_held_reactions_never_stops_the_daemon(tmp_path, monkeypatch):
    def broken(_base_dir):
        raise OSError("disk gone")

    monkeypatch.setattr(journal, "read_state", broken)
    assert "unreadable (disk gone)" in object_daemon.held_reactions_banner(tmp_path)


def test_main_prints_the_held_reactions_line(tmp_path, monkeypatch, capsys):
    """The real main, with its loop switched off, prints the line: a banner
    function nobody calls would pass the tests above and show an operator
    nothing."""
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["object_daemon.py"])
    monkeypatch.setattr(object_daemon, "_running", False)
    object_daemon.main()
    assert "Held reactions: none" in capsys.readouterr().out
