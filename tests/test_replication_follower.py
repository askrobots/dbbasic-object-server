"""The follower (object_replication, replication plan phase 4).

Two boxes in one process: a primary and a follower, each its own data
directory, sharing the objects directory (the same packages, as a follower
must). The follower reaches the primary through the real ASGI app, raw bytes
in and out (the style of tests/exchange_harness.py): `transport` swaps the
environment to the primary's for the one request and back. Nothing uses the
network.

What is proved here:

  * applying into an empty box gives the primary's digests, change log
    included, and applying again changes nothing;
  * a row that matches neither side of an entry is left alone and the
    divergence is written to follower.json and the ops log; the pull stays
    stopped until a reseed is asked for;
  * a crash between an entry and its position replays cleanly (the position
    is written after every entry);
  * applying runs no validation, default, computed field, transition,
    unique, locked_when, locked check, hook, rollup, event or handler;
  * every write route answers 409 naming the primary on a follower;
  * a token revoked here is never made active again;
  * 410 means exactly one reseed, and a reseed cut short resumes;
  * 401/403 is `unauthorized` with the data kept; a network failure is
    `unreachable` with a capped backoff;
  * everything the primary sends is checked before anything is written, and
    the key is never stored or said anywhere but its own file.
"""

from __future__ import annotations

import contextlib
import json
import os
import urllib.parse
from pathlib import Path

import pytest

import object_device_tokens
import object_ops_log
import object_packages
import object_record_changes
import object_records
import object_replication as replication
import object_replication_journal as journal
import object_server
from test_object_server import TEST_ADMIN_TOKEN, auth_headers, raw_request, request, write_source

NOTES = {"name": "notes", "fields": [{"name": "id"}, {"name": "title", "type": "text"},
                                     {"name": "body", "type": "text"}]}
EVENTS = {"name": "events", "storage": "append",
          "fields": [{"name": "id"}, {"name": "created_at", "type": "text"},
                     {"name": "what", "type": "text"}]}
PLAIN = {"name": "plain", "fields": [{"name": "id"}, {"name": "what", "type": "text"}]}
TOKENS = "@device_tokens"
STREAMS = ("events", "notes", TOKENS)
PRIMARY_URL = "https://primary.test"

WRITER = (
    "import os\n"
    "import object_records\n"
    "def GET(request):\n"
    "    object_records.create_collection_record(\n"
    "        'notes', {'id': 'from-object', 'title': 'x'},\n"
    "        base_dir=os.environ['DBBASIC_DATA_DIR'])\n"
    "    return {'ok': True}\n"
    "def POST(request):\n"
    "    return {'ok': True}\n"
)
READER = "def GET(request):\n    return {'read': True}\n"


class Box:
    def __init__(self, data: Path, env: dict[str, str | None]) -> None:
        self.data = data
        self.env = {object_server.DATA_DIR_ENV: str(data), **env}

    @contextlib.contextmanager
    def active(self):
        saved = {name: os.environ.get(name) for name in self.env}
        for name, value in self.env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        try:
            yield self
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def call(self, method, path, body=None, headers=None, query=""):
        with self.active():
            payload = b"" if body is None else json.dumps(body).encode()
            hdrs = (headers if headers is not None else auth_headers()) + (
                [("content-type", "application/json")] if body is not None else [])
            return request(path, method=method, body=payload, headers=hdrs, query_string=query)

    def digest(self, stream):
        return journal.stream_digest(self.data, stream)


def _make_data(path: Path, schemas=(NOTES, EVENTS, PLAIN)) -> Path:
    (path / "schemas").mkdir(parents=True)
    for schema in schemas:
        (path / "schemas" / f"{schema['name']}.json").write_text(json.dumps(schema))
    return path


@pytest.fixture
def boxes(tmp_path, monkeypatch):
    root = tmp_path / "objects"
    write_source(root / "probe" / "writer.py", WRITER)
    write_source(root / "probe" / "reader.py", READER)
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(root))
    monkeypatch.setenv(object_server.TRUSTED_IN_PROCESS_OBJECTS_ENV, "probe_writer,probe_reader")
    monkeypatch.setenv(object_server.ADMIN_TOKEN_ENV, TEST_ADMIN_TOKEN)
    monkeypatch.setenv(journal.ENABLE_ENV, "true")
    monkeypatch.setenv(journal.COLLECTIONS_ENV, ",".join(STREAMS))
    monkeypatch.setenv(object_server.REPLICATION_KEY_FAILURE_LIMIT_ENV, "100000")
    monkeypatch.delenv(replication.FOLLOWER_OF_ENV, raising=False)
    journal.forget()
    primary = Box(_make_data(tmp_path / "primary"), {replication.FOLLOWER_OF_ENV: None})
    key_file = tmp_path / "secrets" / "follower.key"
    follower = Box(_make_data(tmp_path / "follower"), {
        replication.FOLLOWER_OF_ENV: PRIMARY_URL,
        replication.FOLLOWER_KEY_FILE_ENV: str(key_file)})
    status, _h, issued = primary.call("POST", "/admin/replication/keys",
                                      {"name": "follower", "collections": list(STREAMS)})
    assert status == 201, issued
    replication.write_key_file(key_file, issued["key"])
    follower.key = issued["key"]
    follower.key_id = issued["key_id"]
    follower.key_file = key_file
    yield primary, follower
    journal.forget()


def transport_to(primary: Box, key: str, log: list | None = None):
    """The follower's transport: the primary's real ASGI app, in process."""

    def call(route, query, max_bytes):
        if log is not None:
            log.append((route, dict(query)))
        with primary.active():
            status, headers, body = raw_request(
                f"/replication/{route}", query_string=urllib.parse.urlencode(query),
                headers=[("authorization", f"Bearer {key}")])
        decoded = {(k.decode() if isinstance(k, bytes) else k).lower():
                   (v.decode() if isinstance(v, bytes) else v) for k, v in headers.items()}
        return replication.Answer(status, decoded, body)

    return call


def pull(primary, follower, **kwargs):
    kwargs.setdefault("transport", transport_to(primary, follower.key))
    kwargs.setdefault("force", True)
    with follower.active():
        return replication.pull_once(follower.data, **kwargs)


def follower_state(follower):
    return replication.read_follower_state(follower.data)


def write_note(box, record_id, title="t", body=""):
    with box.active():
        return object_records.create_collection_record(
            "notes", {"id": record_id, "title": title, "body": body}, base_dir=box.data)


def update_note(box, record_id, **changes):
    with box.active():
        return object_records.update_collection_record("notes", record_id, changes,
                                                       base_dir=box.data)


def write_event(box, record_id, created_at="2026-01-01", what="e"):
    with box.active():
        return object_records.create_collection_record(
            "events", {"id": record_id, "created_at": created_at, "what": what},
            base_dir=box.data)


def busy_primary(primary):
    """Every kind of entry a follower stores, on every followed stream."""
    for index in range(5):
        write_note(primary, f"n{index}", f"title {index}")
    update_note(primary, "n1", title="edited")
    with primary.active():
        object_records.delete_collection_record("notes", "n2", base_dir=primary.data)
    for index in range(6):
        write_event(primary, f"e{index}", created_at=f"2026-01-0{index + 1}")
    with primary.active():
        object_records.prune_collection_records("events", keep_newer_than="2026-01-03",
                                                base_dir=primary.data)
        object_device_tokens.issue_token("a.example.net", "u1", base_dir=primary.data)
        object_device_tokens.issue_token("a.example.net", "u1", base_dir=primary.data)
        object_device_tokens.issue_token("b.example.net", "u1", base_dir=primary.data)
        object_device_tokens.revoke_token("b.example.net", base_dir=primary.data)
        object_records.create_collection_record("plain", {"id": "p1", "what": "local"},
                                                base_dir=primary.data)


def assert_converged(primary, follower):
    for stream in STREAMS:
        assert follower.digest(stream) == primary.digest(stream), stream


def change_lines(box, collection):
    path = object_record_changes.record_changes_file(collection, base_dir=box.data)
    return path.read_text().splitlines() if path.exists() else []


def files_of(box):
    return {str(p.relative_to(box.data)): p.read_bytes()
            for p in sorted(box.data.rglob("*")) if p.is_file() and "collections" in p.parts}


# --- applying ----------------------------------------------------------------------------------


def test_apply_into_an_empty_box_gives_equal_digests_and_change_logs(boxes):
    primary, follower = boxes
    pull(primary, follower)  # seeds from (empty) snapshots
    busy_primary(primary)
    result = pull(primary, follower)
    assert result["state"] == "ok" and result["applied"] > 0
    assert_converged(primary, follower)
    # The audit lines are the primary's own bytes, line for line.
    assert change_lines(follower, "notes") == change_lines(primary, "notes")
    assert change_lines(follower, "events") == change_lines(primary, "events")
    # A collection the follower does not follow is not copied.
    assert not object_records.collection_records_file("plain", base_dir=follower.data).exists()
    status = replication.follower_status(follower.data)
    assert status["state"] == "ok" and status["seq"] == journal.head_seq(primary.data)
    assert status["reseeds"] == 1


def test_seeding_from_snapshots_then_pulling_converges(boxes):
    primary, follower = boxes
    busy_primary(primary)
    result = pull(primary, follower)
    assert result["reseeded"] and result["state"] == "ok"
    assert_converged(primary, follower)
    write_note(primary, "later")
    assert pull(primary, follower)["applied"] == 1
    assert_converged(primary, follower)


def test_reapplying_an_entry_is_a_no_op(boxes):
    """Every entry applied, then applied again at once: the second time it
    is already there (or not this box's to store), and not a byte moves."""
    primary, follower = boxes
    pull(primary, follower)
    busy_primary(primary)
    floors = follower_state(follower)["floors"]
    seen = set()
    with follower.active():
        for _line, entry in journal.read_entries(primary.data):
            first, _d = replication.apply_entry(follower.data, entry, floors=floors,
                                                streams=frozenset(STREAMS))
            assert first in {"applied", "skipped"}, (entry["seq"], first)
            before = files_of(follower)
            tokens = object_device_tokens.device_tokens_path(follower.data)
            tokens_before = tokens.read_bytes() if tokens.exists() else b""
            again, _d = replication.apply_entry(follower.data, entry, floors=floors,
                                                streams=frozenset(STREAMS))
            assert again in {"present", "skipped"}, (entry["seq"], again)
            assert files_of(follower) == before
            assert (tokens.read_bytes() if tokens.exists() else b"") == tokens_before
            seen.add(again)
    assert "present" in seen
    assert_converged(primary, follower)


def _hand_edit(follower, collection, record_id, **changes):
    """A person edits the follower's copy directly (not through a write path)."""
    with follower.active():
        fields, rows, _index = object_records._cache_entry(
            collection, object_records.collection_records_file(collection, base_dir=follower.data))
        rows = [dict(row, **changes) if row["id"] == record_id else dict(row) for row in rows]
        object_records.replace_replicated_collection(collection, list(fields), rows,
                                                     base_dir=follower.data)


def test_a_rev_mismatch_writes_nothing_and_records_the_divergence(boxes):
    primary, follower = boxes
    write_note(primary, "n1", "original")
    pull(primary, follower)
    _hand_edit(follower, "notes", "n1", title="edited by hand")
    edited = files_of(follower)
    update_note(primary, "n1", title="from the primary")
    write_note(primary, "n9", "after it")
    result = pull(primary, follower)
    assert result["state"] == "diverged"
    assert files_of(follower) == edited  # neither the row nor anything after it
    state = follower_state(follower)
    divergence = state["divergence"]
    assert divergence["stream"] == "notes" and divergence["id"] == "n1"
    assert divergence["kind"] == "record"
    assert divergence["expected_rev"] != divergence["local_rev"]
    assert divergence["local_rev"] == journal.row_rev(
        {"id": "n1", "title": "edited by hand"})
    events = object_ops_log.read_events(kind=object_ops_log.REPLICATION, base_dir=follower.data)
    assert "follower_diverged" in json.dumps(events)
    # Stopped: the next pull does not even ask the primary.
    log: list = []
    again = pull(primary, follower, transport=transport_to(primary, follower.key, log))
    assert again["state"] == "diverged" and log == []
    # A person looks and asks for a reseed: the primary's copy wins.
    with follower.active():
        replication.request_reseed(follower.data)
    assert pull(primary, follower)["state"] == "ok"
    assert_converged(primary, follower)


class _Crash(BaseException):
    """kill -9 between two lines of code."""


def test_a_crash_between_an_entry_and_its_position_replays_cleanly(boxes, monkeypatch):
    """Two entries for one row (create, then update), killed after the
    update's row is stored and before its position is: the replay meets
    the update again and skips it by after_rev. Were the position written
    once per page, the replay would start before the create, find the
    updated row, and call it a divergence."""
    primary, follower = boxes
    pull(primary, follower)
    write_note(primary, "row", "v1")
    update_note(primary, "row", title="v2")
    target = journal.head_seq(primary.data)
    real = replication.apply_entry

    def crashing(base_dir, entry, **kwargs):
        outcome = real(base_dir, entry, **kwargs)
        if entry["seq"] == target:
            raise _Crash()
        return outcome

    monkeypatch.setattr(replication, "apply_entry", crashing)
    with pytest.raises(_Crash):
        pull(primary, follower)
    monkeypatch.setattr(replication, "apply_entry", real)
    assert follower_state(follower)["seq"] == target - 1
    result = pull(primary, follower)
    assert result["state"] == "ok" and follower_state(follower)["divergence"] is None
    assert follower_state(follower)["seq"] == target
    assert_converged(primary, follower)


SPIED = [
    (object_records, "_validate_record_against_schema"),
    (object_records, "_apply_schema_defaults"),
    (object_records, "_apply_computed_fields"),
    (object_records, "_apply_auto_created_at"),
    (object_records, "_validate_field_transitions"),
    (object_records, "_check_unique_constraints"),
    (object_records, "_record_lock_rules"),
    (object_records, "_check_record_locks"),
    (object_records, "_run_locked_checks"),
    (object_records, "_write_checks_plan"),
    (object_records, "_recompute_rollups_for_source"),
    (object_records, "_journalled_write"),
    (object_server, "_apply_before_write_hook"),
    (object_server, "_publish_record_change_event"),
]


def test_applying_runs_no_gate_and_no_reaction(boxes, monkeypatch):
    primary, follower = boxes
    pull(primary, follower)
    busy_primary(primary)
    called: list[str] = []
    for module, name in SPIED:
        def spy(*_a, _name=name, **_k):
            called.append(_name)
            raise AssertionError(f"{_name} ran during apply")
        monkeypatch.setattr(module, name, spy)
    import object_change_dispatch
    import object_events
    import object_handlers

    for module, name in ((object_events, "publish_event"),
                         (object_change_dispatch, "dispatch_pending"),
                         (object_handlers, "dispatch_guard")):
        monkeypatch.setattr(module, name, lambda *_a, _name=name, **_k: called.append(_name))
    result = pull(primary, follower)
    assert result["state"] == "ok" and result["applied"] > 0, result
    assert called == []
    monkeypatch.undo()
    assert_converged(primary, follower)


# --- read-only -------------------------------------------------------------------------------


def _refused(status, payload):
    return (status == 409 and payload.get("primary") == PRIMARY_URL
            and payload.get("code") == "follower_read_only")


def test_every_write_route_answers_409_naming_the_primary(boxes, monkeypatch):
    primary, follower = boxes
    write_note(primary, "n1")
    with primary.active():
        object_device_tokens.issue_token("a.example.net", "u1", base_dir=primary.data)
    pull(primary, follower)
    monkeypatch.setenv(object_server.PACKAGE_RESTORE_ENABLED_ENV, "true")
    before = files_of(follower)
    tokens = object_device_tokens.device_tokens_path(follower.data).read_bytes()
    attempts = [
        ("POST", "/admin/collections/notes/records", {"id": "x", "title": "t"}),
        ("PUT", "/admin/collections/notes/records/n1", {"title": "t2"}),
        ("DELETE", "/admin/collections/notes/records/n1", None),
        ("POST", "/admin/collections/events/records", {"id": "e", "what": "w"}),
        ("POST", "/admin/collections/events/compact", {}),
        ("POST", "/objects/probe_reader", {}),
        ("PUT", "/objects/probe_reader", {}),
        ("DELETE", "/objects/probe_reader", None),
        ("GET", "/objects/probe_writer", None),
        ("POST", "/packages/anything/restore", {"restore_point": "x"}),
        ("POST", "/admin/device-tokens", {"name": "c.example.net"}),
        ("DELETE", "/admin/device-tokens/a.example.net", None),
    ]
    for method, path, body in attempts:
        status, _h, payload = follower.call(method, path, body)
        assert _refused(status, payload), (method, path, status, payload)
    assert files_of(follower) == before
    assert object_device_tokens.device_tokens_path(follower.data).read_bytes() == tokens
    # What it does not follow, it still takes; and reads still run.
    status, _h, _p = follower.call("POST", "/admin/collections/plain/records",
                                   {"id": "p", "what": "w"})
    assert status == 201
    status, _h, payload = follower.call("GET", "/objects/probe_reader")
    assert status == 200 and payload == {"read": True}


def test_storage_level_writers_are_refused_too(boxes):
    primary, follower = boxes
    with follower.active():
        for call in (
            lambda: object_records.create_collection_record(
                "notes", {"id": "x"}, base_dir=follower.data),
            lambda: object_records.compact_collection("events", base_dir=follower.data),
            lambda: object_records.prune_collection_records(
                "events", keep_newer_than="2027", base_dir=follower.data),
            lambda: object_device_tokens.issue_token("a.example.net", "u", base_dir=follower.data),
            lambda: object_device_tokens.revoke_where(lambda row: True, base_dir=follower.data),
            # The second line: a raw writer reached around every choke point,
            # with the journal's tripwire satisfied (as compaction is).
            lambda: _physical_write(follower),
        ):
            with pytest.raises(replication.FollowerReadOnlyError) as caught:
                call()
            assert caught.value.primary == PRIMARY_URL
    assert not (follower.data / "collections" / "notes").exists() or not any(
        (follower.data / "collections" / "notes").glob("records.tsv"))


def _physical_write(follower):
    with journal.physical_only("notes"):
        object_records._write_collection_records(
            "notes", object_records.collection_records_file("notes", base_dir=follower.data),
            ["id"], [])


def test_a_follower_does_not_touch_last_use_of_a_device_token(boxes):
    primary, follower = boxes
    with primary.active():
        _row, raw, _old = object_device_tokens.issue_token("a.example.net", "u1",
                                                           base_dir=primary.data)
    pull(primary, follower)
    stored = object_device_tokens.device_tokens_path(follower.data).read_bytes()
    with follower.active():
        check = object_device_tokens.check_token(raw, base_dir=follower.data)
    assert check.name == "a.example.net"
    assert object_device_tokens.device_tokens_path(follower.data).read_bytes() == stored


def test_a_package_seed_for_a_followed_collection_is_skipped(boxes, tmp_path):
    primary, follower = boxes
    root = tmp_path / "pkgs"
    pkg = root / "seeded"
    (pkg / "schemas").mkdir(parents=True)
    (pkg / "seed").mkdir()
    (pkg / "schemas" / "notes.json").write_text(json.dumps(NOTES))
    (pkg / "seed" / "notes.tsv").write_text("id\ttitle\nseed1\tfrom the seed\n")
    (pkg / object_packages.MANIFEST_FILE).write_text(json.dumps({
        "id": "seeded", "name": "Seeded", "version": "0.1.0",
        "compatibility": {"object_server": ">=0.0.1"}, "dependencies": [], "objects": [],
        "schemas": [{"collection": "notes", "path": "schemas/notes.json"}],
        "permissions": [], "seed": [{"collection": "notes", "path": "seed/notes.tsv"}],
        "migrations": []}))
    with follower.active():
        result = object_packages.install_package("seeded", root=root, base_dir=follower.data,
                                                 allow_replace=True)
    assert [entry["status"] for entry in result["seed"]] == ["skipped"]
    assert not object_records.collection_records_file("notes", base_dir=follower.data).exists()


def test_follower_mode_is_off_unless_configured(boxes):
    primary, _follower = boxes
    with primary.active():
        assert not replication.configured()
        replication.refuse_follower_write("notes")  # no-op
        assert replication.follower_settings() is None
    write_note(primary, "n1")
    assert not replication.follower_path(primary.data).exists()


@pytest.mark.parametrize("env, needle", [
    ({replication.FOLLOWER_OF_ENV: "http://primary.test"}, "https"),
    ({replication.FOLLOWER_OF_ENV: "https://user:pw@primary.test"}, "user name"),
    ({replication.FOLLOWER_OF_ENV: "https://primary.test/?x=1"}, "query"),
    ({replication.FOLLOWER_KEY_FILE_ENV: "relative.key"}, "absolute"),
])
def test_follower_settings_refuse_what_cannot_be_used(env, needle):
    base = {journal.ENABLE_ENV: "true", journal.COLLECTIONS_ENV: "notes",
            replication.FOLLOWER_OF_ENV: PRIMARY_URL,
            replication.FOLLOWER_KEY_FILE_ENV: "/secrets/key"}
    with pytest.raises(journal.ReplicationConfigError, match=needle):
        replication.follower_settings({**base, **env})


def test_http_is_accepted_only_when_allowed():
    env = {journal.ENABLE_ENV: "true", journal.COLLECTIONS_ENV: "notes",
           replication.FOLLOWER_OF_ENV: "http://primary.test/",
           replication.FOLLOWER_KEY_FILE_ENV: "/secrets/key",
           replication.ALLOW_HTTP_ENV: "true"}
    assert replication.follower_settings(env).primary == "http://primary.test"


# --- tokens ------------------------------------------------------------------------------------


def test_a_local_revoke_is_never_undone(boxes):
    primary, follower = boxes
    with primary.active():
        row, _raw, _old = object_device_tokens.issue_token("a.example.net", "u1",
                                                           base_dir=primary.data)
    pull(primary, follower)
    rows = [object_device_tokens.replicated_row(item)
            for item in object_device_tokens.read_rows(base_dir=follower.data)]
    revoked = [dict(item, revoked_at="2026-12-01T00:00:00Z") for item in rows]
    with follower.active(), journal.applying(TOKENS):
        object_device_tokens.write_replayed_rows(revoked, base_dir=follower.data)
    local = revoked[0]
    active = dict(local, revoked_at="")
    # An entry from the primary that would make it active again.
    outcome, _rev = object_device_tokens.apply_replicated_token(
        row.token_hash, active, before_rev=journal.row_rev(local),
        after_rev=journal.row_rev(active), base_dir=follower.data)
    assert outcome == "diverged"
    # A reseed whose snapshot says active keeps it revoked.
    with follower.active():
        object_device_tokens.replace_replicated_rows([active], base_dir=follower.data)
    stored = object_device_tokens.read_rows(base_dir=follower.data)
    assert [item.revoked_at for item in stored] == ["2026-12-01T00:00:00Z"]
    # Only the primary undoing its own unfinished revoke may.
    outcome, _rev = object_device_tokens.apply_replicated_token(
        row.token_hash, active, before_rev=journal.row_rev(local),
        after_rev=journal.row_rev(active), compensation=True, base_dir=follower.data)
    assert outcome == "applied"


# --- reseeding, refusals, backoff ----------------------------------------------------------


def test_410_means_exactly_one_reseed(boxes, monkeypatch):
    primary, follower = boxes
    monkeypatch.setenv(journal.SEGMENT_BYTES_ENV, "2048")
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "8192")
    write_note(primary, "n0")
    pull(primary, follower)
    for index in range(80):
        write_note(primary, f"bulk{index}", body="x" * 150)
    with primary.active():
        journal.prune(primary.data)
    assert journal.oldest_seq(primary.data) > follower_state(follower)["seq"] + 1
    log: list = []
    result = pull(primary, follower, transport=transport_to(primary, follower.key, log))
    assert result["reseeded"] and result["state"] == "ok"
    assert follower_state(follower)["reseeds"] == 2  # the first seed, and this one
    assert sum(1 for route, _q in log if route == "snapshot") == len(STREAMS)
    assert_converged(primary, follower)


def test_a_reseed_cut_short_resumes(boxes, monkeypatch):
    primary, follower = boxes
    busy_primary(primary)
    real = object_records.replace_replicated_collection

    def crashing(collection, *args, **kwargs):
        real(collection, *args, **kwargs)
        raise _Crash()

    monkeypatch.setattr(object_records, "replace_replicated_collection", crashing)
    with pytest.raises(_Crash):
        pull(primary, follower)
    state = follower_state(follower)
    assert state["state"] == "reseeding" and state["reseed_started"]
    monkeypatch.setattr(object_records, "replace_replicated_collection", real)
    # Also cut short by the network: still pending.
    unreachable = pull(primary, follower, transport=_down)
    assert unreachable["state"] == "unreachable" and follower_state(follower)["reseed_started"]
    result = pull(primary, follower)
    assert result["reseeded"] and result["state"] == "ok"
    assert follower_state(follower)["reseeds"] == 1
    assert_converged(primary, follower)


def test_a_schema_that_differs_stops_before_anything_is_replaced(boxes):
    primary, follower = boxes
    write_note(primary, "n1")
    other = dict(NOTES, fields=NOTES["fields"] + [{"name": "extra_field", "type": "text"}])
    (follower.data / "schemas" / "notes.json").write_text(json.dumps(other))
    result = pull(primary, follower)
    assert result["state"] == "schema_mismatch"
    assert not object_records.collection_records_file("notes", base_dir=follower.data).exists()
    assert "notes" in follower_state(follower)["last_error"]


def test_a_refused_key_is_unauthorized_and_the_data_is_kept(boxes):
    primary, follower = boxes
    write_note(primary, "n1")
    pull(primary, follower)
    kept = files_of(follower)
    status, _h, _p = primary.call("DELETE", f"/admin/replication/keys/{follower.key_id}")
    assert status == 200
    write_note(primary, "n2")
    result = pull(primary, follower, now=1000.0)
    assert result["state"] == "unauthorized"
    assert files_of(follower) == kept
    state = follower_state(follower)
    assert state["next_attempt_at"] == 1000.0 + replication.BACKOFF_CAP_SECONDS


def _down(route, query, max_bytes):
    raise replication.Unreachable("ConnectionRefusedError: refused")


def test_a_network_error_is_unreachable_with_a_capped_backoff(boxes):
    primary, follower = boxes
    write_note(primary, "n1")
    pull(primary, follower)
    kept = files_of(follower)
    delays = []
    moment = 5000.0
    for _attempt in range(10):
        result = pull(primary, follower, transport=_down, now=moment)
        assert result["state"] == "unreachable"
        delays.append(follower_state(follower)["next_attempt_at"] - moment)
        moment += 100
    assert all(0 < delay <= replication.BACKOFF_CAP_SECONDS for delay in delays)
    assert delays[0] <= 1 and delays[3] > 4 and delays[-1] > 40
    assert files_of(follower) == kept
    # Not yet time: nothing is asked.
    log: list = []
    waited = pull(primary, follower, transport=transport_to(primary, follower.key, log),
                  now=moment - 100 + 0.5, force=False)
    assert waited["waited"] and log == []
    # Back: the backoff resets.
    assert pull(primary, follower)["state"] == "ok"
    assert follower_state(follower)["failures"] == 0


def test_one_pull_at_a_time(boxes):
    """A second pull while one runs does nothing: two at once would each
    write the position, and the older written last makes the next pull
    replay entries that look like a divergence."""
    primary, follower = boxes
    pull(primary, follower)
    write_note(primary, "n1")
    log: list = []
    with replication._pull_lock(follower.data) as held:
        assert held
        result = pull(primary, follower, transport=transport_to(primary, follower.key, log))
    assert result["busy"] and log == []
    assert pull(primary, follower)["applied"] == 1


def test_a_busy_primary_is_waited_for_without_counting_a_failure(boxes):
    primary, follower = boxes
    pull(primary, follower)

    def busy(route, query, max_bytes):
        return replication.Answer(429, {"retry-after": "3"},
                                  b'{"status":"error","code":"replication_busy"}')

    result = pull(primary, follower, transport=busy, now=100.0)
    state = follower_state(follower)
    assert state["next_attempt_at"] == 103.0 and state["failures"] == 0
    assert result["state"] == "ok"


# --- untrusted input ---------------------------------------------------------------------------


def _page_with(primary, follower, mutate):
    """A transport whose changes page is the primary's, changed by ``mutate``."""
    inner = transport_to(primary, follower.key)

    def call(route, query, max_bytes):
        answer = inner(route, query, max_bytes)
        if route == "changes" and answer.status == 200:
            page = json.loads(answer.body)
            mutate(page)
            answer = replication.Answer(200, answer.headers, json.dumps(page).encode())
        return answer

    return call


def _last_entry(page):
    return page["entries"][-1]


@pytest.mark.parametrize("mutate, state", [
    (lambda page: _last_entry(page)["body"]["after"].update(title="tampered"), "rejected"),
    (lambda page: _last_entry(page)["body"].update(id="../../etc"), "rejected"),
    (lambda page: _last_entry(page)["body"]["after"].update({"bad\tname": "x"}), "rejected"),
    (lambda page: _last_entry(page).update(kind="mystery"), "rejected"),
    (lambda page: _last_entry(page).update(seq=_last_entry(page)["seq"] + 5), "rejected"),
    (lambda page: _last_entry(page).update(prev="0" * 64), "diverged"),
    (lambda page: page.update(entries="nope"), "rejected"),
])
def test_an_answer_that_does_not_check_out_writes_nothing(boxes, mutate, state):
    primary, follower = boxes
    pull(primary, follower)
    write_note(primary, "n1", "honest")
    before = files_of(follower)
    result = pull(primary, follower, transport=_page_with(primary, follower, mutate))
    assert result["state"] == state, follower_state(follower)
    assert files_of(follower) == before


def test_a_stream_this_box_does_not_follow_is_never_written(boxes):
    primary, follower = boxes
    pull(primary, follower)
    write_note(primary, "n1")

    def rename(page):
        entry = _last_entry(page)
        entry["stream"] = "../outside"

    result = pull(primary, follower, transport=_page_with(primary, follower, rename))
    # The prev chain still holds the page to the primary's hashes: renaming
    # an entry changes its hash, so the page's chain no longer matches.
    assert result["state"] == "rejected"
    assert not (follower.data / "outside").exists()
    assert not (follower.data.parent / "outside").exists()


def test_an_oversized_answer_is_refused(boxes, monkeypatch):
    primary, follower = boxes
    pull(primary, follower)
    write_note(primary, "n1")
    monkeypatch.setattr(replication, "CHANGES_MAX_BYTES", 64)
    monkeypatch.setattr(replication, "ENTRY_MAX_BYTES", 64)
    result = pull(primary, follower)
    assert result["state"] == "rejected" and "bytes" in follower_state(follower)["last_error"]


def test_the_key_is_never_stored_or_said_outside_its_file(boxes):
    primary, follower = boxes
    busy_primary(primary)
    pull(primary, follower)
    os.chmod(follower.key_file, 0o644)
    result = pull(primary, follower, transport=None)
    assert result["state"] == "misconfigured"
    error = follower_state(follower)["last_error"]
    assert "owner-only" in error and str(follower.key_file) in error
    os.chmod(follower.key_file, 0o600)
    for path in follower.data.rglob("*"):
        if path.is_file():
            assert follower.key.encode() not in path.read_bytes(), path
    assert follower.key not in json.dumps(replication.follower_status(follower.data))


def test_a_key_file_that_holds_something_else_is_refused_without_quoting_it(tmp_path):
    path = tmp_path / "key"
    path.write_text("not-a-key-but-secret\n")
    os.chmod(path, 0o600)
    with pytest.raises(replication.KeyFileError) as caught:
        replication.read_key(str(path))
    assert "not-a-key-but-secret" not in str(caught.value)


def test_a_redirect_is_never_followed():
    handler = replication._NoRedirect()
    assert handler.redirect_request(None, None, 302, "Found", {}, "https://elsewhere.test/") is None


# --- two stations over HTTP --------------------------------------------------------------------


def test_two_stations_over_the_replication_routes(boxes):
    """Writes over the primary's HTTP API, a follower pulling through the
    documented routes, digests compared through GET /replication/digest on
    each box (the follower answers it too)."""
    primary, follower = boxes
    records = "/admin/collections/notes/records"
    assert pull(primary, follower)["state"] == "ok"
    for index in range(8):
        status, _h, _p = primary.call("POST", records, {"id": f"h{index}", "title": str(index)})
        assert status == 201
    assert primary.call("PUT", f"{records}/h1", {"title": "changed"})[0] == 200
    assert primary.call("DELETE", f"{records}/h2")[0] == 200
    assert primary.call("POST", "/admin/device-tokens", {"name": "d.example.net"})[0] == 201
    assert pull(primary, follower)["state"] == "ok"

    def digest(box):
        status, _h, payload = box.call("GET", "/replication/digest",
                                       query="collections=" + ",".join(STREAMS))
        assert status == 200, payload
        return {name: (value["count"], value["hash"])
                for name, value in payload["collections"].items()}

    assert digest(follower) == digest(primary)
    status, _h, payload = follower.call("GET", "/replication/status")
    assert payload["role"] == "follower" and payload["primary"] == PRIMARY_URL
    # A write sent to the follower is refused and names where to send it.
    status, _h, payload = follower.call("POST", records, {"id": "nope"})
    assert _refused(status, payload)
    # More writes; the follower keeps up.
    for index in range(8, 12):
        primary.call("POST", records, {"id": f"h{index}", "title": str(index)})
    assert pull(primary, follower)["applied"] == 4
    assert digest(follower) == digest(primary)
    assert change_lines(follower, "notes") == change_lines(primary, "notes")
