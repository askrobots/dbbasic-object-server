"""The parsed-session cache behind resolve_session_token.

The cache stores parsed rows keyed on the sessions file's stat signature and
is dropped by every in-module write.  It must never change what a lookup
returns, so the last test compares it with the pre-cache implementation from
git across randomized session files.
"""

import importlib.util
import os
import random
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import object_identity

REPO = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _cache_everything(monkeypatch):
    """Cache freshly written files (the racy-file guard is tested separately)."""
    monkeypatch.setattr(object_identity, "_SESSION_CACHE_RACY_NS", 0)
    object_identity._SESSION_CACHE.clear()
    yield
    object_identity._SESSION_CACHE.clear()


@pytest.fixture
def parse_count(monkeypatch):
    calls = []
    real = object_identity._parse_sessions_file

    def counting(path):
        calls.append(path)
        return real(path)

    monkeypatch.setattr(object_identity, "_parse_sessions_file", counting)
    return calls


def _make(tmp_path, user="u_1", ttl=3600, now=NOW):
    return object_identity.create_session(
        {"user_id": user, "ttl_seconds": ttl}, base_dir=tmp_path, now=now
    )


def _resolve(token, tmp_path, now=NOW):
    return object_identity.resolve_session_token(token, base_dir=tmp_path, now=now)


def test_second_lookup_does_not_reparse(tmp_path, parse_count):
    made = _make(tmp_path)
    parse_count.clear()
    for _ in range(5):
        assert _resolve(made["token"], tmp_path).session_id == made["session"]["session_id"]
    assert len(parse_count) == 1
    assert _resolve("unknown-token", tmp_path) is None
    assert len(parse_count) == 1


def test_session_created_after_cached_lookup_is_found(tmp_path, parse_count):
    first = _make(tmp_path, "u_1")
    assert _resolve(first["token"], tmp_path) is not None
    second = _make(tmp_path, "u_2")
    assert _resolve(second["token"], tmp_path).user_id == "u_2"
    assert _resolve(first["token"], tmp_path).user_id == "u_1"


def test_revoked_session_stops_resolving_immediately(tmp_path):
    made = _make(tmp_path)
    assert _resolve(made["token"], tmp_path) is not None
    object_identity.revoke_session(made["session"]["session_id"], base_dir=tmp_path, now=NOW)
    assert _resolve(made["token"], tmp_path) is None


def test_revoke_user_sessions_stops_resolving_immediately(tmp_path):
    a, b = _make(tmp_path, "u_1"), _make(tmp_path, "u_1")
    keep = _make(tmp_path, "u_2")
    for made in (a, b, keep):
        assert _resolve(made["token"], tmp_path) is not None
    assert object_identity.revoke_user_sessions("u_1", base_dir=tmp_path, now=NOW) == 2
    assert _resolve(a["token"], tmp_path) is None
    assert _resolve(b["token"], tmp_path) is None
    assert _resolve(keep["token"], tmp_path) is not None


def test_expiry_is_judged_against_now_without_file_change(tmp_path, parse_count):
    made = _make(tmp_path, ttl=60)
    expires = datetime.fromisoformat(made["session"]["expires_at"].replace("Z", "+00:00"))
    assert _resolve(made["token"], tmp_path, now=expires - timedelta(seconds=1)) is not None
    parse_count.clear()
    assert _resolve(made["token"], tmp_path, now=expires) is None
    assert _resolve(made["token"], tmp_path, now=expires + timedelta(days=1)) is None
    assert _resolve(made["token"], tmp_path, now=expires - timedelta(seconds=1)) is not None
    assert len(parse_count) == 0


def test_expired_first_match_wins_over_active_duplicate(tmp_path):
    made = _make(tmp_path, ttl=60)
    path = object_identity.sessions_path(tmp_path)
    rows = object_identity._parse_sessions_file(path)
    later = object_identity.replace(
        rows[0],
        session_id="11111111-1111-4111-8111-111111111111",
        expires_at="2099-01-01T00:00:00Z",
    )
    object_identity._write_sessions(path, [rows[0], later])
    after_expiry = NOW + timedelta(hours=2)
    assert _resolve(made["token"], tmp_path, now=after_expiry) is None


def test_external_rewrite_is_picked_up(tmp_path, parse_count):
    made = _make(tmp_path)
    other = _make(tmp_path, "u_2")
    path = object_identity.sessions_path(tmp_path)
    assert _resolve(made["token"], tmp_path) is not None
    original = path.read_text()

    # Another process truncates the file in place to a single session.
    header, first, second = original.splitlines(keepends=True)
    path.write_text(header + second)
    assert _resolve(made["token"], tmp_path) is None
    assert _resolve(other["token"], tmp_path) is not None


def test_external_same_size_rewrite_is_picked_up(tmp_path, monkeypatch):
    # The autouse fixture turns the racy window off; this test is about it, and
    # without it a rewrite inside one ctime tick of the parse is invisible.
    monkeypatch.setattr(object_identity, "_SESSION_CACHE_RACY_NS", 50_000_000)
    made = _make(tmp_path)
    path = object_identity.sessions_path(tmp_path)
    assert _resolve(made["token"], tmp_path) is not None
    before = path.stat()
    text = path.read_bytes()
    # Same-length edit: swap one hex digit of the stored hash so it no longer
    # matches, then restore mtime so only size/ino/ctime could tell.
    marker = b"sha256:"
    index = text.index(marker) + len(marker)
    flipped = b"0" if text[index : index + 1] != b"0" else b"1"
    path.write_bytes(text[:index] + flipped + text[index + 1 :])
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_size == before.st_size
    assert path.stat().st_mtime_ns == before.st_mtime_ns
    assert _resolve(made["token"], tmp_path) is None


def test_fresh_file_is_not_trusted_inside_racy_window(tmp_path, monkeypatch, parse_count):
    monkeypatch.setattr(object_identity, "_SESSION_CACHE_RACY_NS", 10**18)
    made = _make(tmp_path)
    path = object_identity.sessions_path(tmp_path)
    before = path.stat()
    parse_count.clear()
    assert _resolve(made["token"], tmp_path) is not None
    assert _resolve(made["token"], tmp_path) is not None
    assert len(parse_count) == 2  # never cached while the file is that young
    text = path.read_bytes()
    index = text.index(b"sha256:") + len(b"sha256:")
    flipped = b"0" if text[index : index + 1] != b"0" else b"1"
    path.write_bytes(text[:index] + flipped + text[index + 1 :])
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert _resolve(made["token"], tmp_path) is None


def test_in_module_write_drops_entry_even_if_stat_is_identical(tmp_path, monkeypatch):
    made = _make(tmp_path)
    path = object_identity.sessions_path(tmp_path)
    assert _resolve(made["token"], tmp_path) is not None
    assert str(path) in object_identity._SESSION_CACHE
    # Make the stat check blind, as it would be on a coarse-timestamp filesystem.
    frozen = os.stat(path)
    monkeypatch.setattr(object_identity, "os", SimpleNamespace(stat=lambda p: frozen))
    rows = object_identity._parse_sessions_file(path)
    object_identity._write_sessions(path, [object_identity.replace(rows[0], revoked_at="2026-01-01T00:00:00Z")])
    assert str(path) not in object_identity._SESSION_CACHE
    assert _resolve(made["token"], tmp_path) is None


def test_missing_file_and_deleted_file(tmp_path):
    assert _resolve("anything", tmp_path) is None
    made = _make(tmp_path)
    assert _resolve(made["token"], tmp_path) is not None
    object_identity.sessions_path(tmp_path).unlink()
    assert _resolve(made["token"], tmp_path) is None
    assert object_identity._read_sessions(object_identity.sessions_path(tmp_path)) == []


def test_corrupt_rows_are_still_skipped(tmp_path):
    made = _make(tmp_path)
    path = object_identity.sessions_path(tmp_path)
    with path.open("a") as handle:
        handle.write("not-a-uuid\tsha256:" + "a" * 64 + "\tu_9\t\t[]\t[]\t\t2026-01-01T00:00:00Z\t2099-01-01T00:00:00Z\t\n")
        handle.write("garbage line without tabs\n")
        handle.write("\n")
    assert _resolve(made["token"], tmp_path) is not None
    assert len(object_identity._read_sessions(path)) == 1
    assert len(object_identity.list_sessions(base_dir=tmp_path)) == 1


def test_mutating_returned_list_does_not_change_lookups(tmp_path):
    made = _make(tmp_path)
    path = object_identity.sessions_path(tmp_path)
    assert _resolve(made["token"], tmp_path) is not None
    returned = object_identity._read_sessions(path)
    returned.clear()
    assert _resolve(made["token"], tmp_path) is not None
    again = object_identity._read_sessions(path)
    assert again is not returned and len(again) == 1
    again.append(again[0])
    assert len(object_identity._read_sessions(path)) == 1


def test_cache_holds_one_entry_per_path_and_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(object_identity, "_SESSION_CACHE_MAX_PATHS", 3)
    for index in range(8):
        base = tmp_path / f"b{index}"
        made = _make(base)
        assert _resolve(made["token"], base) is not None
        assert _resolve(made["token"], base) is not None
    assert len(object_identity._SESSION_CACHE) <= 3


# --- equivalence with the pre-cache implementation -------------------------


def _load_original(scratch):
    source = subprocess.run(
        ["git", "show", "HEAD:object_identity.py"],
        cwd=REPO, capture_output=True, text=True, check=True,
    ).stdout
    tmp = scratch / "original_object_identity.py"  # never written into the checkout
    try:
        tmp.write_text(source)
        spec = importlib.util.spec_from_file_location("object_identity_original", tmp)
        module = importlib.util.module_from_spec(spec)
        sys.modules["object_identity_original"] = module
        spec.loader.exec_module(module)
    finally:
        tmp.unlink(missing_ok=True)
    return module


def test_equivalent_to_original_implementation(tmp_path):
    try:
        original = _load_original(tmp_path)
    except (subprocess.CalledProcessError, FileNotFoundError):
        pytest.skip("git history for object_identity.py is unavailable")
    if not hasattr(original, "_read_sessions") or hasattr(original, "_parse_sessions_file"):
        pytest.skip("HEAD already contains the cache; nothing to compare against")

    rng = random.Random(20260101)
    cases = 0
    for trial in range(300):
        base = tmp_path / f"t{trial}"
        rows, tokens = [], []
        for n in range(rng.randint(0, 12)):
            token = f"tok-{trial}-{n}"
            kind = rng.choice(["active", "expired", "revoked", "dup"])
            created = NOW
            expires = NOW + timedelta(hours=1 if kind != "expired" else -1)
            if kind == "dup" and rows:
                token = tokens[rng.randrange(len(tokens))]
                expires = NOW + timedelta(hours=rng.choice([-1, 1]))
            session = object_identity.IdentitySession(
                session_id=str(__import__("uuid").UUID(int=rng.getrandbits(128), version=4)),
                token_hash=object_identity.hash_token(token),
                user_id=f"u_{n}",
                account_id=None,
                roles=("r",),
                subscriptions=(),
                label="",
                created_at=object_identity._format_timestamp(created),
                expires_at=object_identity._format_timestamp(expires),
                revoked_at=object_identity._format_timestamp(NOW) if kind == "revoked" else None,
            )
            rows.append(session)
            tokens.append(token)
        path = object_identity.sessions_path(base)
        object_identity._write_sessions(path, rows)
        with path.open("a") as handle:
            for junk in rng.sample(
                ["bad\trow\n", "\n", "x" * 36 + "\tsha256:zz\n", "not-uuid\t" + "sha256:" + "b" * 64 + "\n"],
                k=rng.randint(0, 3),
            ):
                handle.write(junk)
        probes = tokens + ["unknown", "", None, "tok-missing"]
        for token in probes:
            for now in (NOW, NOW + timedelta(hours=2), NOW - timedelta(hours=2)):
                # Twice: the second call is served from the cache.
                for _ in range(2):
                    old = original.resolve_session_token(token, base_dir=base, now=now)
                    new = object_identity.resolve_session_token(token, base_dir=base, now=now)
                    assert (old is None) == (new is None), (trial, token, now)
                    if old is not None:
                        assert old.session_id == new.session_id
                        assert old.token_hash == new.token_hash
                        assert old.expires_at == new.expires_at
                        assert old.revoked_at == new.revoked_at
                    cases += 1
    assert cases >= 1000


def _set_old_mtime(path):
    """Put mtime far in the past, as a writer that restores it would; ctime
    stays at the moment of the change, which no writer can set."""
    old = path.stat().st_mtime_ns - 3600 * 10**9
    os.utime(path, ns=(old, old))
    assert path.stat().st_ctime_ns > old + 10**9


def test_file_with_old_mtime_but_fresh_ctime_is_not_cached(tmp_path, parse_count, monkeypatch):
    monkeypatch.setattr(object_identity, "_SESSION_CACHE_RACY_NS", 50_000_000)
    # Deterministic form of the same-size-rewrite race: a rewrite that restored
    # mtime inside one ctime tick of the last parse leaves the signature
    # unchanged, so the racy decision must follow ctime, not mtime alone.
    made = _make(tmp_path)
    path = object_identity.sessions_path(tmp_path)
    _set_old_mtime(path)
    parse_count.clear()
    assert _resolve(made["token"], tmp_path) is not None
    assert _resolve(made["token"], tmp_path) is not None
    assert len(parse_count) == 2
    assert str(path) not in object_identity._SESSION_CACHE


def test_account_and_user_files_with_old_mtime_but_fresh_ctime_are_not_cached(tmp_path, monkeypatch):
    monkeypatch.setattr(object_identity, "_SESSION_CACHE_RACY_NS", 50_000_000)
    object_identity._STANDING_CACHE.clear()
    calls = []

    def parse(path):
        calls.append(path)
        return {}

    target = tmp_path / "users.tsv"
    target.write_text("x\n", encoding="utf-8")
    _set_old_mtime(target)
    object_identity._stat_cached(target, parse)
    object_identity._stat_cached(target, parse)
    assert len(calls) == 2
    assert str(target) not in object_identity._STANDING_CACHE
