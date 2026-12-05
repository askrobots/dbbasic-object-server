"""The replication settings are read by one parser
(object_replication_journal.settings), used by the server, the daemon and the
command-line tools.

Found by an operator simulation (2026-12-05): each setting was read on its
own, leniently, so a box started cleanly and did not do what was meant. A
journal bound of 1000 was raised to 1024 without a word and the refusal then
quoted 1024; a prune interval of "-5" or "soon" was accepted; replication on
with no collection named, or with a misspelt one, journalled nothing and said
nothing; and a prune deleted history with no ops event.

A value that is not valid refuses the start, naming the setting, the value
given and what is allowed. What only time can tell (a named collection that
does not exist yet) is a warning: in the log, and on GET /admin/ops.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

import object_data_dir_fs
import object_ops_log
import object_records
import object_replication_journal as journal
import object_server

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_policy_strict_save import Box  # noqa: E402

ON = {journal.ENABLE_ENV: "true", journal.COLLECTIONS_ENV: "notes"}


def _refusal(env: dict[str, str]) -> str:
    with pytest.raises(journal.ReplicationConfigError) as caught:
        journal.settings(env)
    return str(caught.value)


def test_valid_settings_parse_to_what_was_written():
    parsed = journal.settings({**ON, journal.COLLECTIONS_ENV: " notes, @device_tokens ,tags",
                               journal.SEGMENT_BYTES_ENV: "4096", journal.MAX_BYTES_ENV: "16384",
                               journal.PRUNE_INTERVAL_ENV: "5", journal.FSYNC_ENV: "yes"})
    assert parsed == journal.Settings(
        enabled=True, collections=frozenset({"notes", "tags", "@device_tokens"}), fsync=True,
        segment_bytes=4096, max_bytes=16384, prune_interval_seconds=5)
    assert journal.settings(ON).prune_interval_seconds == 60
    assert journal.settings({}) == journal.Settings()


def test_a_journal_bound_under_the_minimum_is_refused_naming_the_number_given():
    """R3: 1000 was raised to 1024 in silence, and the refusal that followed
    told the operator about a 1024 they never typed."""
    message = _refusal({**ON, journal.MAX_BYTES_ENV: "1000"})
    assert message.startswith("DBBASIC_REPLICATION_JOURNAL_MAX_BYTES=1000 is not valid")
    assert "1024" in message and "bytes" in message  # the rule: at least 1024
    assert "=1024" not in message
    # And a bound that is a valid number but under two segments quotes itself.
    message = _refusal({**ON, journal.MAX_BYTES_ENV: "5000"})
    assert "DBBASIC_REPLICATION_JOURNAL_MAX_BYTES=5000 is smaller than twice" in message
    assert "set it to at least 16777216" in message


@pytest.mark.parametrize("value", ["-5", "soon", "0", "1.5", "86401"])
def test_a_prune_interval_that_is_not_a_number_in_range_is_refused(value):
    """R5: "-5" was accepted and logged as "every -5s"; "soon" was read as
    some other number nobody could see."""
    message = _refusal({**ON, journal.PRUNE_INTERVAL_ENV: value})
    assert message.startswith(f"DBBASIC_REPLICATION_PRUNE_INTERVAL_SECONDS={value} is not valid")
    assert "from 1 to 86400" in message and "seconds" in message


def test_the_daemon_pass_reads_the_interval_through_the_same_parser(tmp_path, monkeypatch):
    import object_daemon

    for name, value in ON.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(journal.PRUNE_INTERVAL_ENV, "soon")
    monkeypatch.setattr(object_daemon, "_last_replication_prune", {})
    with pytest.raises(journal.ReplicationConfigError, match="=soon is not valid"):
        object_daemon.process_replication_prune(base_dir=tmp_path, now=0)


def test_the_daemon_refuses_to_start_on_an_invalid_setting(tmp_path, monkeypatch, capsys):
    import object_daemon

    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path))
    for name, value in ON.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(journal.PRUNE_INTERVAL_ENV, "-5")
    monkeypatch.setattr(sys, "argv", ["object_daemon.py"])
    with pytest.raises(SystemExit) as stopped:
        object_daemon.main()
    assert stopped.value.code == 2
    err = capsys.readouterr().err
    assert "Refusing to start: DBBASIC_REPLICATION_PRUNE_INTERVAL_SECONDS=-5 is not valid" in err


def test_replication_on_with_no_collection_named_is_refused():
    """R2: it started, took writes, and journalled nothing."""
    for env in ({journal.ENABLE_ENV: "true"},
                {journal.ENABLE_ENV: "true", journal.COLLECTIONS_ENV: " , "}):
        message = _refusal(env)
        assert "DBBASIC_ENABLE_REPLICATION is on but DBBASIC_REPLICATION_COLLECTIONS names no collection" in message
        assert "DBBASIC_REPLICATION_COLLECTIONS=orders,customers" in message


def test_a_misspelt_switch_or_an_impossible_collection_name_is_refused():
    message = _refusal({journal.ENABLE_ENV: "ture"})
    assert message.startswith("DBBASIC_ENABLE_REPLICATION=ture is not valid") and "true or false" in message
    message = _refusal({**ON, journal.COLLECTIONS_ENV: "notes;orders"})
    assert message.startswith("DBBASIC_REPLICATION_COLLECTIONS=notes;orders is not valid")
    assert "'notes;orders' is not a collection name" in message and "commas" in message
    message = _refusal({**ON, journal.FSYNC_ENV: "always"})
    assert message.startswith("DBBASIC_REPLICATION_FSYNC=always is not valid")


def test_with_replication_off_the_other_settings_stop_nothing():
    """A box that does not replicate is not stopped over a setting it never reads."""
    assert journal.settings({journal.PRUNE_INTERVAL_ENV: "soon", journal.MAX_BYTES_ENV: "1",
                             journal.ENABLE_ENV: "off"}) == journal.Settings()


def test_the_server_refuses_to_start_and_says_which_setting(tmp_path, monkeypatch):
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(journal.ENABLE_ENV, "true")
    monkeypatch.delenv(journal.COLLECTIONS_ENV, raising=False)
    refusal = object_server._check_replication_settings()
    assert refusal.startswith("Refusing to start: DBBASIC_ENABLE_REPLICATION is on but")
    sent = []

    async def receive():
        return {"type": "lifespan.startup"}

    async def send(message):
        sent.append(message)

    monkeypatch.setattr(object_server, "_replication_settle_at_startup",
                        lambda: pytest.fail("settled on a refused start"))
    asyncio.run(object_server._handle_lifespan(receive, send))
    assert sent[-1]["type"] == "lifespan.startup.failed"
    assert "DBBASIC_REPLICATION_COLLECTIONS names no collection" in sent[-1]["message"]

    monkeypatch.setenv(journal.COLLECTIONS_ENV, "notes")
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "1000")
    assert "DBBASIC_REPLICATION_JOURNAL_MAX_BYTES=1000 is not valid" in object_server._check_replication_settings()
    monkeypatch.delenv(journal.MAX_BYTES_ENV)
    assert object_server._check_replication_settings() is None


def test_the_writing_command_line_tools_refuse_the_same_settings(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(object_data_dir_fs, "_CACHE", {})
    for name, value in ON.items():
        monkeypatch.setenv(name, value)
    assert object_data_dir_fs.cli_guard(tmp_path) is None
    monkeypatch.setenv(journal.PRUNE_INTERVAL_ENV, "soon")
    assert object_data_dir_fs.cli_guard(tmp_path) == 2
    assert "DBBASIC_REPLICATION_PRUNE_INTERVAL_SECONDS=soon is not valid" in capsys.readouterr().err


def test_a_misspelt_collection_is_warned_at_start_and_on_admin_ops_until_it_exists(
        tmp_path, monkeypatch, capsys):
    """R1: DBBASIC_REPLICATION_COLLECTIONS=nots started, wrote notes, and
    journalled nothing; no log line and no route said so."""
    box = Box(tmp_path, monkeypatch)
    notes = box.data / "collections" / "notes"
    notes.mkdir(parents=True)
    (notes / "records.tsv").write_text("id\ttitle\nn1\thello\n")
    monkeypatch.setenv(journal.ENABLE_ENV, "true")
    monkeypatch.setenv(journal.COLLECTIONS_ENV, "nots,contacts")

    assert object_server._check_replication_settings() is None  # a warning, not a refusal
    err = capsys.readouterr().err
    assert "replication WARNING" in err and "names 'nots'" in err and "did you mean 'notes'?" in err
    assert "'contacts'" not in err  # that one exists

    status, body = box.call("/admin/ops", headers=box.admin)
    assert status == 200
    [warning] = body["replication"]["warnings"]
    assert "DBBASIC_REPLICATION_COLLECTIONS names 'nots'" in warning
    assert "nothing is journalled for it" in warning and "did you mean 'notes'?" in warning

    # Derived, not stored: once the collection exists the warning is gone.
    (box.data / "collections" / "nots").mkdir()
    (box.data / "collections" / "nots" / "records.tsv").write_text("id\nx\n")
    assert "replication" not in box.call("/admin/ops", headers=box.admin)[1]
    # And with replication off the answer never carries the key.
    monkeypatch.setenv(journal.ENABLE_ENV, "false")
    monkeypatch.setenv(journal.COLLECTIONS_ENV, "nowhere")
    assert "replication" not in box.call("/admin/ops", headers=box.admin)[1]


def test_a_prune_that_deletes_segments_writes_one_ops_event(tmp_path, monkeypatch):
    """R6: history was cut and GET /admin/ops stayed empty."""
    data = tmp_path / "data"
    monkeypatch.setenv(journal.ENABLE_ENV, "true")
    monkeypatch.setenv(journal.COLLECTIONS_ENV, "notes")
    monkeypatch.setenv(journal.SEGMENT_BYTES_ENV, "1024")
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "2048")
    journal.forget()
    try:
        (data / "schemas").mkdir(parents=True)
        (data / "schemas" / "notes.json").write_text(
            '{"name": "notes", "fields": [{"name": "id"}, {"name": "title", "type": "text"}]}')
        for i in range(40):
            object_records.create_collection_record("notes", {"id": f"x{i}", "title": "y" * 40},
                                                    base_dir=data)
        result = journal.prune(data)
        assert result["deleted"]
        [event] = object_ops_log.read_events(base_dir=data, kind=object_ops_log.REPLICATION,
                                             event="journal_pruned")
        assert event["segments_deleted"] == len(result["deleted"])
        assert event["oldest_seq"] == result["oldest_seq"]
        assert event["bytes_before"] > event["bytes_after"] == result["bytes_after"]
        # A pass with nothing to delete writes nothing.
        assert not journal.prune(data)["deleted"]
        assert len(object_ops_log.read_events(base_dir=data, event="journal_pruned")) == 1
    finally:
        journal.forget()
