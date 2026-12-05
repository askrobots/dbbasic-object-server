"""The device-token stream of the replication journal (replication plan,
section 2, rows 13-14): issue and revoke append `device_token` entries
under the store's write lock, journal first; `_touch` (last_used_at) never
does. Entries carry the hash and the tombstone, never the raw token or
last_used_at. In process; children are plain `python -c`.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import object_device_tokens as tokens
import object_replication_journal as journal

ROOT = Path(__file__).resolve().parents[1]
STREAM = "@device_tokens"


@pytest.fixture
def replicated(monkeypatch):
    monkeypatch.setenv(journal.ENABLE_ENV, "true")
    monkeypatch.setenv(journal.COLLECTIONS_ENV, "notes," + STREAM)
    journal.forget()
    yield
    journal.forget()


def _entries(data: Path) -> list[dict]:
    return [entry for _line, entry in journal.read_entries(data)]


def _journal_bytes(data: Path) -> bytes:
    return b"".join(path.read_bytes() for path in journal._segments(data))


def test_issue_rotate_revoke_append_entries_with_no_secret(tmp_path, replicated):
    data = tmp_path / "data"
    first, raw1, _ = tokens.issue_token("home.example.org", "u1", base_dir=data)
    second, raw2, rotated = tokens.issue_token("home.example.org", "u1", base_dir=data)
    assert rotated is not None and rotated.token_hash == first.token_hash
    revoked = tokens.revoke_token("home.example.org", base_dir=data)
    assert revoked.token_hash == second.token_hash
    entries = _entries(data)
    assert [(e["stream"], e["kind"]) for e in entries] == [(STREAM, "device_token")] * 4
    # issue: one row; rotation: the revoke and the new row in one batch; revoke: one.
    assert [e["body"].get("part") for e in entries] == [None, [0, 2], [1, 2], None]
    assert entries[0]["body"]["before"] is None
    assert entries[1]["body"]["before"]["revoked_at"] == ""
    assert entries[1]["body"]["row"]["revoked_at"] == rotated.revoked_at
    assert entries[3]["body"]["row"]["revoked_at"] == revoked.revoked_at
    for entry in entries:
        for row in (entry["body"]["before"], entry["body"]["row"]):
            if row is not None:
                assert set(row) == {"token_hash", "name", "owner_user_id", "created_at",
                                    "revoked_at"}
    blob = _journal_bytes(data)
    assert raw1.encode() not in blob and raw2.encode() not in blob
    assert raw1[4:].encode() not in blob and raw2[4:].encode() not in blob
    assert b"last_used_at" not in blob
    target = tmp_path / "replay"
    journal.replay_into(data, target)
    assert journal.token_digest(target) == journal.token_digest(data)
    assert journal.token_digest(data)["count"] == 2


def test_last_used_at_writes_no_entry_and_is_not_in_the_digest(tmp_path, replicated):
    data = tmp_path / "data"
    _row, raw, _ = tokens.issue_token("a.example.org", None, base_dir=data)
    before = journal.token_digest(data)
    count = len(_entries(data))
    later = datetime.now(timezone.utc) + timedelta(hours=2)
    assert tokens.check_token(raw, base_dir=data, now=later).reason == tokens.REASON_OK
    assert tokens.read_rows(base_dir=data)[0].last_used_at  # it was written
    assert len(_entries(data)) == count
    assert journal.token_digest(data) == before


def test_not_journalled_unless_named(tmp_path, monkeypatch):
    monkeypatch.setenv(journal.ENABLE_ENV, "true")
    monkeypatch.setenv(journal.COLLECTIONS_ENV, "notes")
    journal.forget()
    data = tmp_path / "data"
    tokens.issue_token("a.example.org", None, base_dir=data)
    tokens.revoke_token("a.example.org", base_dir=data)
    assert not (data / "replication").exists()
    monkeypatch.delenv(journal.ENABLE_ENV)
    monkeypatch.setenv(journal.COLLECTIONS_ENV, STREAM)
    tokens.issue_token("b.example.org", None, base_dir=data)
    assert not (data / "replication").exists()


def test_the_tripwire_refuses_an_unjournalled_token_write(tmp_path, replicated):
    data = tmp_path / "data"
    tokens.issue_token("a.example.org", None, base_dir=data)
    path = tokens.device_tokens_path(data)
    rows = tokens.read_rows(base_dir=data)
    with pytest.raises(journal.UnjournalledWriteError):
        tokens._write_rows(path, rows)


def test_the_token_lock_is_never_taken_under_the_journal_lock(tmp_path, replicated):
    data = tmp_path / "data"
    with journal._journal_lock(data):
        with pytest.raises(journal.JournalLockOrderError):
            tokens.issue_token("a.example.org", None, base_dir=data)
    # And issue takes the journal lock with the token lock held.
    seen: list[bool] = []
    real = journal._journal_lock

    def spy(base_dir):
        seen.append(tokens._thread_lock(tokens.device_tokens_path(data)).locked())
        return real(base_dir)

    journal._journal_lock = spy
    try:
        tokens.issue_token("b.example.org", None, base_dir=data)
    finally:
        journal._journal_lock = real
    assert seen and all(seen)


def _child(data: Path, script: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update({journal.ENABLE_ENV: "true", journal.COLLECTIONS_ENV: "notes," + STREAM})
    code = "import sys; sys.path.insert(0, %r)\n" % str(ROOT) + textwrap.dedent(script)
    return subprocess.run([sys.executable, "-c", code, str(data)], env=env,
                          capture_output=True, text=True, timeout=120)


def test_a_crash_between_entry_and_file_is_undone_and_the_token_never_works(tmp_path,
                                                                           replicated):
    data = tmp_path / "data"
    _first, raw1, _ = tokens.issue_token("a.example.org", None, base_dir=data)
    result = _child(data, """
        import os, sys, object_device_tokens
        object_device_tokens._write_rows = lambda *a, **k: os._exit(9)
        row, raw, _ = object_device_tokens.issue_token("a.example.org", None, base_dir=sys.argv[1])
        print(raw)
    """)
    assert result.returncode == 9, result.stderr
    assert [e["body"].get("part") for e in _entries(data)] == [None, [0, 2], [1, 2]]
    journal.forget()
    # The next write settles it first: both halves of the rotation are undone.
    tokens.issue_token("b.example.org", None, base_dir=data)
    comps = [e["body"].get("compensates") for e in _entries(data)]
    assert comps[3:5] == [2, 3]
    assert tokens.check_token(raw1, base_dir=data).reason == tokens.REASON_OK
    assert journal.settle_tail(data, STREAM) == "none"
    target = tmp_path / "replay"
    journal.replay_into(data, target)
    assert journal.token_digest(target) == journal.token_digest(data)


def test_a_failed_token_write_appends_a_compensation(tmp_path, replicated, monkeypatch):
    data = tmp_path / "data"
    tokens.issue_token("a.example.org", None, base_dir=data)
    real = tokens._write_rows

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(tokens, "_write_rows", full)
    with pytest.raises(OSError):
        tokens.revoke_token("a.example.org", base_dir=data)
    monkeypatch.setattr(tokens, "_write_rows", real)
    last = _entries(data)[-1]
    assert last["body"]["compensates"] == 2
    assert tokens.list_tokens(base_dir=data)  # still active
    journal.forget()
    assert journal.settle_all(data)[STREAM] == "current"


def test_a_token_stream_that_pins_is_checkpointed_by_prune(tmp_path, replicated, monkeypatch):
    import object_records
    import json

    data = tmp_path / "data"
    (data / "schemas").mkdir(parents=True)
    (data / "schemas" / "notes.json").write_text(json.dumps(
        {"name": "notes", "fields": [{"name": "id"}, {"name": "title", "type": "text"}]}))
    monkeypatch.setenv(journal.SEGMENT_BYTES_ENV, "1024")
    tokens.issue_token("a.example.org", None, base_dir=data)
    for i in range(40):
        object_records.create_collection_record("notes", {"id": f"n{i}", "title": "x" * 40},
                                                base_dir=data)
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "2048")
    journal.forget()
    result = journal.prune(data)
    assert STREAM in result["checkpointed"]
    assert journal.bounds(data)["bytes"] <= 2048
    journal.forget()
    tokens.revoke_token("a.example.org", base_dir=data)  # settles past the checkpoint
    assert not tokens.list_tokens(base_dir=data)
