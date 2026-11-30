"""Enabling change dispatch on a box that already has history.

Found by simulation: DBBASIC_ENABLE_CHANGE_DISPATCH turned on after payments
had landed silently skipped every earlier write -- paid invoices stayed
"sent", paying subscribers went past_due.  The first pass still starts at
"now" by default (replaying years of history through the handlers would,
among other things, queue a confirmation email for every order ever
confirmed: system_order_email's idempotency marker only knows about messages
that handler itself composed), but it now says loudly what it skipped, and
the operator can choose a replay point.
"""

import json

import object_change_dispatch as ocd
from test_change_dispatch import create_widget, setup_env


def _log_lines(path):
    return path.read_text(encoding="utf-8").strip().splitlines() if path.exists() else []


def test_the_first_pass_reports_the_history_it_did_not_dispatch(tmp_path, monkeypatch):
    _, data_dir, log_path = setup_env(tmp_path, monkeypatch)
    create_widget(data_dir, "w1")
    create_widget(data_dir, "w2")

    ocd.dispatch_pending(base_dir=data_dir)

    baseline = ocd.first_pass_report(base_dir=data_dir)
    assert baseline["mode"] == "from_now"
    assert baseline["skipped_total"] == 2
    assert baseline["skipped_before"] == {"widgets": 2}
    assert "DBBASIC_CHANGE_DISPATCH_FROM" in baseline["message"]
    assert _log_lines(log_path) == []


def test_a_clean_install_reports_nothing_skipped(tmp_path, monkeypatch):
    _, data_dir, _ = setup_env(tmp_path, monkeypatch)
    ocd.dispatch_pending(base_dir=data_dir)
    assert ocd.first_pass_report(base_dir=data_dir)["skipped_total"] == 0


def test_the_operator_can_replay_from_the_beginning(tmp_path, monkeypatch):
    _, data_dir, log_path = setup_env(tmp_path, monkeypatch)
    create_widget(data_dir, "w1")
    create_widget(data_dir, "w2")
    monkeypatch.setenv(ocd.FROM_ENV, "beginning")

    first = ocd.dispatch_pending(base_dir=data_dir)

    assert first["dispatched"] == 2
    assert len(_log_lines(log_path)) == 2
    baseline = ocd.first_pass_report(base_dir=data_dir)
    assert baseline["mode"] == "replay"
    assert baseline["skipped_total"] == 0
    # and it is a one-off: the next pass dispatches nothing twice
    assert ocd.dispatch_pending(base_dir=data_dir)["dispatched"] == 0
    assert len(_log_lines(log_path)) == 2


def test_the_operator_can_replay_from_a_timestamp(tmp_path, monkeypatch):
    _, data_dir, log_path = setup_env(tmp_path, monkeypatch)
    create_widget(data_dir, "old")
    changes = ocd.object_record_changes.list_record_changes("widgets", base_dir=data_dir)
    cutoff = changes["changes"][0]["timestamp"]
    # A later write, strictly after the cutoff.
    import time
    time.sleep(1.1)
    create_widget(data_dir, "new")
    monkeypatch.setenv(ocd.FROM_ENV, cutoff)

    first = ocd.dispatch_pending(base_dir=data_dir)

    assert first["dispatched"] == 1
    assert json.loads(_log_lines(log_path)[0])["record_id"] == "new"


def test_a_bad_replay_point_is_loud_and_falls_back_to_now(tmp_path, monkeypatch):
    _, data_dir, log_path = setup_env(tmp_path, monkeypatch)
    create_widget(data_dir)
    monkeypatch.setenv(ocd.FROM_ENV, "last tuesday")

    ocd.dispatch_pending(base_dir=data_dir)

    baseline = ocd.first_pass_report(base_dir=data_dir)
    assert baseline["mode"] == "from_now"
    assert "last tuesday" in baseline["message"]
    assert _log_lines(log_path) == []


def test_more_changes_than_one_page_are_not_dropped(tmp_path, monkeypatch):
    """The cursor used to jump to the newest change even when only the
    newest `limit` had been read, so a backlog bigger than one page lost its
    older entries for good."""
    _, data_dir, log_path = setup_env(tmp_path, monkeypatch)
    ocd.dispatch_pending(base_dir=data_dir)
    for i in range(12):
        create_widget(data_dir, f"w{i:02d}")

    result = ocd.dispatch_pending(base_dir=data_dir, limit=5)

    assert result["dispatched"] == 12
    assert len(_log_lines(log_path)) == 12


def test_daemon_status_warns_about_skipped_history(tmp_path, monkeypatch):
    import object_daemon_status
    objects_dir, data_dir, _ = setup_env(tmp_path, monkeypatch)
    create_widget(data_dir)
    ocd.dispatch_pending(base_dir=data_dir)

    status = object_daemon_status.reactions_status(base_dir=data_dir, object_roots=[objects_dir])
    ids = [p["id"] for p in status["problems"]]
    assert "change_dispatch_skipped_history" in ids
    assert status["handlers"]["change_dispatch_baseline"]["skipped_total"] == 1
