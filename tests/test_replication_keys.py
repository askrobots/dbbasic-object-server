"""Replication keys (drk_), the store: object_replication_keys.

A key is issued once, stored only as a hash in an owner-only file, scoped to
the collections it names, and revocable. The store fails closed: a file it
cannot read answers nobody.
"""

from __future__ import annotations

import stat
from datetime import datetime, timedelta, timezone

import pytest

import object_identity
import object_replication_keys as keys


def test_key_shape_and_only_the_hash_is_stored(tmp_path):
    row, raw = keys.issue_key("box-b", ["notes", "@device_tokens"], base_dir=tmp_path)
    assert raw.startswith("drk_") and len(raw) == 36
    assert set(raw[4:]) <= set("abcdefghijklmnopqrstuvwxyz234567")
    assert keys.valid_key_id(row.key_id)
    path = keys.keys_path(tmp_path)
    on_disk = path.read_text()
    assert raw not in on_disk and raw[4:] not in on_disk
    assert object_identity.hash_token(raw) in on_disk
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    public = row.public()
    assert set(public) == {"key_id", "name", "collections", "created_at", "last_used_at",
                           "revoked_at"}
    assert raw not in str(public) and row.key_hash not in str(public)
    assert public["collections"] == ["@device_tokens", "notes"]


def test_two_keys_never_share_a_secret_or_an_id(tmp_path):
    issued = [keys.issue_key("b", ["notes"], base_dir=tmp_path) for _ in range(20)]
    assert len({raw for _row, raw in issued}) == 20
    assert len({row.key_id for row, _raw in issued}) == 20


def test_check_says_ok_unknown_malformed_or_revoked(tmp_path):
    row, raw = keys.issue_key("box-b", ["notes"], base_dir=tmp_path)
    good = keys.check_key(raw, base_dir=tmp_path)
    assert good.ok and good.key_id == row.key_id and good.collections == frozenset({"notes"})
    assert keys.check_key("drk_" + "a" * 32, base_dir=tmp_path).reason == "unknown"
    for bad in (raw.upper(), raw + "a", raw[:-1], " " + raw, "drk_", "", None, 5,
                "ddt_" + raw[4:], raw.replace("drk_", "DRK_")):
        check = keys.check_key(bad, base_dir=tmp_path)
        assert not check.ok and check.reason == "malformed", bad
        assert check.key_id is None and check.collections == frozenset()
    assert keys.revoke_key(row.key_id, base_dir=tmp_path).revoked_at
    revoked = keys.check_key(raw, base_dir=tmp_path)
    assert not revoked.ok and revoked.reason == "revoked" and revoked.collections == frozenset()


def test_revoking_keeps_a_tombstone_and_is_final(tmp_path):
    row, raw = keys.issue_key("box-b", ["notes"], base_dir=tmp_path)
    first = keys.revoke_key(row.key_id, base_dir=tmp_path,
                            now=datetime(2026, 1, 1, tzinfo=timezone.utc))
    again = keys.revoke_key(row.key_id, base_dir=tmp_path,
                            now=datetime(2026, 2, 1, tzinfo=timezone.utc))
    assert first.revoked_at == again.revoked_at == "2026-01-01T00:00:00Z"
    listed = keys.list_keys(base_dir=tmp_path)
    assert [k["key_id"] for k in listed] == [row.key_id] and listed[0]["revoked_at"]
    assert keys.revoke_key("rk_" + "0" * 16, base_dir=tmp_path) is None
    for junk in ("", None, "../x", row.key_id + "\n", 7):
        assert keys.revoke_key(junk, base_dir=tmp_path) is None
    assert not keys.check_key(raw, base_dir=tmp_path).ok


@pytest.mark.parametrize("name, collections", [
    ("", ["notes"]), (None, ["notes"]), ("x" * 65, ["notes"]), ("a\tb", ["notes"]),
    ("a\nb", ["notes"]), ("box", []), ("box", None), ("box", "notes"),
    ("box", ["*"]), ("box", ["notes", ""]), ("box", ["@epoch"]), ("box", ["@anything"]),
    ("box", ["no-dash"]), ("box", ["a" * 65]), ("box", [5]), ("box", ["../notes"]),
    ("box", ["notes,tasks"]), ("box", [f"c{i}" for i in range(65)]),
])
def test_a_bad_name_or_scope_is_refused_and_nothing_is_written(tmp_path, name, collections):
    with pytest.raises(keys.InvalidReplicationKeyError):
        keys.issue_key(name, collections, base_dir=tmp_path)
    assert not keys.keys_path(tmp_path).exists()


def test_there_is_no_wildcard_scope(tmp_path):
    """A key reads what it names. Nothing a caller can write means "all"."""
    for scope in (["*"], ["all"], ["@all"], ["%"]):
        try:
            _row, raw = keys.issue_key("box", scope, base_dir=tmp_path)
        except keys.InvalidReplicationKeyError:
            continue
        assert keys.check_key(raw, base_dir=tmp_path).collections == frozenset(scope)


def test_last_used_is_written_at_most_once_an_hour(tmp_path):
    row, raw = keys.issue_key("box-b", ["notes"], base_dir=tmp_path)
    t0 = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
    keys.check_key(raw, base_dir=tmp_path, now=t0)
    keys.check_key(raw, base_dir=tmp_path, now=t0 + timedelta(minutes=30))
    assert keys.list_keys(base_dir=tmp_path)[0]["last_used_at"] == "2026-03-01T12:00:00Z"
    keys.check_key(raw, base_dir=tmp_path, now=t0 + timedelta(minutes=61))
    assert keys.list_keys(base_dir=tmp_path)[0]["last_used_at"] == "2026-03-01T13:01:00Z"
    # a bad key never touches the file
    before = keys.keys_path(tmp_path).read_bytes()
    keys.check_key("drk_" + "b" * 32, base_dir=tmp_path, now=t0 + timedelta(days=9))
    assert keys.keys_path(tmp_path).read_bytes() == before
    assert row.last_used_at == ""


def test_the_number_of_keys_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(keys, "MAX_ACTIVE_KEYS", 2)
    monkeypatch.setattr(keys, "MAX_ROWS", 3)
    first, _ = keys.issue_key("a", ["notes"], base_dir=tmp_path)
    keys.issue_key("b", ["notes"], base_dir=tmp_path)
    with pytest.raises(keys.KeyLimitReached):
        keys.issue_key("c", ["notes"], base_dir=tmp_path)
    keys.revoke_key(first.key_id, base_dir=tmp_path)
    keys.issue_key("c", ["notes"], base_dir=tmp_path)  # a revoked one frees an active slot
    keys.revoke_key(keys.list_keys(base_dir=tmp_path)[1]["key_id"], base_dir=tmp_path)
    with pytest.raises(keys.KeyLimitReached):  # but tombstones are bounded too
        keys.issue_key("d", ["notes"], base_dir=tmp_path)


def test_a_hash_that_is_revoked_on_any_row_is_revoked(tmp_path):
    """Fail closed against a hand-edited file: appending a second, active
    row with the same hash does not bring a revoked key back."""
    row, raw = keys.issue_key("box-b", ["notes"], base_dir=tmp_path)
    keys.revoke_key(row.key_id, base_dir=tmp_path)
    path = keys.keys_path(tmp_path)
    forged = "\t".join(["rk_" + "f" * 16, object_identity.hash_token(raw), "forged", "notes",
                        "2026-01-01T00:00:00Z", "", ""])
    for text in (path.read_text() + forged + "\n",
                 path.read_text().replace("\n", "\n" + forged + "\n", 1)):
        path.write_text(text)
        assert keys.check_key(raw, base_dir=tmp_path).reason == "revoked"


@pytest.mark.parametrize("damage", [
    lambda text: text.replace("rk_", "zz_", 1),            # an id this module never wrote
    lambda text: text.replace("sha256:", "", 1),           # no hash
    lambda text: text.replace("\tnotes\t", "\t\t", 1),     # no scope
    lambda text: text.replace("\tnotes\t", "\t*\t", 1),    # a scope that is not a name
])
def test_a_damaged_store_answers_nobody(tmp_path, damage):
    """A row that cannot be read is not skipped: skipping a damaged
    tombstone would un-revoke its key."""
    _row, raw = keys.issue_key("box-b", ["notes"], base_dir=tmp_path)
    path = keys.keys_path(tmp_path)
    path.write_text(damage(path.read_text()))
    with pytest.raises(ValueError):
        keys.check_key(raw, base_dir=tmp_path)
    with pytest.raises(ValueError):
        keys.issue_key("another", ["notes"], base_dir=tmp_path)


def test_the_comparison_is_constant_time_and_reads_every_row(tmp_path, monkeypatch):
    import hmac

    issued = [keys.issue_key(f"b{i}", ["notes"], base_dir=tmp_path) for i in range(4)]
    seen = []
    real = hmac.compare_digest

    def watching(a, b):
        seen.append(a)
        return real(a, b)

    monkeypatch.setattr(keys.hmac, "compare_digest", watching)
    assert keys.check_key(issued[0][1], base_dir=tmp_path).ok
    assert len(seen) == 4  # the first row matched; the other three were still compared
    seen.clear()
    assert not keys.check_key("drk_" + "c" * 32, base_dir=tmp_path).ok
    assert len(seen) == 4


@pytest.mark.parametrize("damage", [
    lambda lines: [lines[0], "\t".join(lines[1].split("\t")[:6])],        # no revoked_at column
    lambda lines: [lines[0], "\t".join(lines[1].split("\t")[:5])],
    lambda lines: [lines[0], lines[1] + "\textra"],                       # one column too many
    lambda lines: ["\ufeff" + lines[0], lines[1]],                        # a header that is not ours
    lambda lines: [lines[0].replace("revoked_at", "revoked"), lines[1]],
    lambda lines: [lines[1]],                                             # no header
])
def test_a_row_with_the_wrong_columns_answers_nobody(tmp_path, damage):
    """A revoked row cut short of its revoked_at column used to read as an
    active key."""
    row, raw = keys.issue_key("box-b", ["notes"], base_dir=tmp_path)
    keys.revoke_key(row.key_id, base_dir=tmp_path)
    path = keys.keys_path(tmp_path)
    path.write_text("\n".join(damage(path.read_text().splitlines())) + "\n")
    with pytest.raises(ValueError):
        keys.check_key(raw, base_dir=tmp_path)
    with pytest.raises(ValueError):
        keys.list_keys(base_dir=tmp_path)


def test_a_key_file_left_open_is_closed_again_and_said_so(tmp_path):
    import os

    import object_ops_log

    _row, raw = keys.issue_key("box-b", ["notes"], base_dir=tmp_path)
    path = keys.keys_path(tmp_path)
    os.chmod(path, 0o644)
    os.chmod(path.parent, 0o777)
    assert keys.check_key(raw, base_dir=tmp_path).ok  # repaired, not refused
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o755  # write taken away, read left
    events = object_ops_log.read_events(base_dir=tmp_path, limit=10,
                                        event="replication_keys_mode_repaired")
    assert sorted((e["identifier"], e["label"]) for e in events) == [
        ("directory", "was=0777 now=0755"), ("file", "was=0644 now=0600")]
    assert keys.check_key(raw, base_dir=tmp_path).ok
    assert len(object_ops_log.read_events(base_dir=tmp_path, limit=10,
                                          event="replication_keys_mode_repaired")) == 2
