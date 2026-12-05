"""The primary's replication routes and the drk_ key at the HTTP surface.

`GET /replication/{changes,snapshot,digest,status}` and the key admin routes
(docs/http-api-contract.md, "Replication"). What is proved here:

  * every documented status code, and the documented shape of each answer;
  * a key sees only the collections and streams it names;
  * a drk_ key is refused on every other route, is never a session, never
    reaches an identity source and confers no subject;
  * an unknown or revoked key is 401 before anything runs; failures are
    counted per address and logged without the key;
  * a snapshot taken while writers run is exactly the collection at its seq;
  * a follower written from the documented contract alone converges.

In process, over ASGI. Nothing uses the network.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import threading
from pathlib import Path

import pytest

import http_api_contract
import object_device_tokens
import object_identity
import object_identity_sources
import object_ops_log
import object_records
import object_replication_journal as journal
import object_replication_keys
import object_server
from test_object_server import (
    TEST_ADMIN_TOKEN,
    auth_headers,
    create_identity_session,
    enable_admin_token,
    raw_request,
    request,
    write_source,
)

NOTES = {"name": "notes", "fields": [{"name": "id"}, {"name": "title", "type": "text"},
                                     {"name": "body", "type": "text"}]}
TASKS = {"name": "tasks", "fields": [{"name": "id"}, {"name": "what", "type": "text"}]}
PLAIN = {"name": "plain", "fields": [{"name": "id"}, {"name": "what", "type": "text"}]}
TOKENS = "@device_tokens"
REPLICATED = f"notes,tasks,{TOKENS}"
SECRET_TASK = "the-out-of-scope-task-text"

PROBE = (
    "import os\n"
    "def _mark():\n"
    "    with open(os.environ['DRK_TEST_PROBE_MARK'], 'a') as handle:\n"
    "        handle.write('x')\n"
    "def GET(request):\n"
    "    _mark()\n"
    "    return {'identity': request.get('_identity')}\n"
    "def POST(request):\n"
    "    _mark()\n"
    "    return {'identity': request.get('_identity')}\n"
)


@pytest.fixture
def box(tmp_path, monkeypatch):
    root = tmp_path / "objects"
    write_source(root / "probe" / "dyn.py", PROBE)
    data = tmp_path / "data"
    (data / "schemas").mkdir(parents=True)
    for schema in (NOTES, TASKS, PLAIN):
        (data / "schemas" / f"{schema['name']}.json").write_text(json.dumps(schema))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(root))
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data))
    monkeypatch.setenv(object_server.TRUSTED_IN_PROCESS_OBJECTS_ENV, "probe_dyn")
    monkeypatch.setenv("DRK_TEST_PROBE_MARK", str(tmp_path / "probe-ran"))
    monkeypatch.setenv(journal.ENABLE_ENV, "true")
    monkeypatch.setenv(journal.COLLECTIONS_ENV, REPLICATED)
    enable_admin_token(monkeypatch)
    # Most tests here fail a key on purpose, many times, from one address.
    monkeypatch.setenv(object_server.REPLICATION_KEY_FAILURE_LIMIT_ENV, "100000")
    object_server._REPLICATION_KEY_RATE_LOGGED.clear()
    object_server._DEVICE_TOKEN_RATE_LOGGED.clear()
    journal.forget()
    yield data
    journal.forget()


def bearer(token):
    return [("authorization", f"Bearer {token}")]


def issue(collections, name="box-b"):
    status, _, payload = request(
        "/admin/replication/keys", method="POST",
        body=json.dumps({"name": name, "collections": collections}).encode(),
        headers=auth_headers() + [("content-type", "application/json")])
    assert status == 201, payload
    return payload


def key_for(*collections):
    return issue(list(collections))["key"]


def get(route, key=None, query="", headers=None):
    return request(f"/replication/{route}", query_string=query,
                   headers=headers if headers is not None else bearer(key))


def write_note(data, record_id, title="t", body=""):
    return object_records.create_collection_record(
        "notes", {"id": record_id, "title": title, "body": body}, base_dir=data)


def write_task(data, record_id, what=SECRET_TASK):
    return object_records.create_collection_record(
        "tasks", {"id": record_id, "what": what}, base_dir=data)


def probe_runs(tmp_path):
    mark = tmp_path / "probe-ran"
    return len(mark.read_text()) if mark.exists() else 0


def entry_hash(entry):
    """An entry's hash as the contract states it: sha256 of its canonical
    JSON (sorted keys, no spaces, UTF-8 as is)."""
    text = json.dumps(entry, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def row_rev(row):
    if row is None:
        return ""
    text = json.dumps({k: v for k, v in row.items() if v not in ("", None)}, sort_keys=True,
                      ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def missing(shape, payload):
    return http_api_contract.missing_response_fields(shape, payload)


# --- off unless the flag is on --------------------------------------------------------------


def test_with_replication_off_no_route_exists_and_nothing_is_created(box, monkeypatch):
    monkeypatch.delenv(journal.ENABLE_ENV)
    for route in ("changes", "snapshot", "digest", "status", "anything"):
        status, _, _payload = get(route, headers=auth_headers(), query="after=0&epoch=1")
        assert status == 404, route
    assert request("/admin/replication/keys", headers=auth_headers())[0] == 404
    status, _, _payload = request(
        "/admin/replication/keys", method="POST", headers=auth_headers(),
        body=json.dumps({"name": "b", "collections": ["notes"]}).encode())
    assert status == 404
    assert request("/admin/replication/keys/rk_0000000000000000", method="DELETE",
                   headers=auth_headers())[0] == 404
    assert not (box / "replication").exists()
    assert not object_replication_keys.keys_path(box).exists()


def test_with_replication_off_a_drk_key_is_still_refused_everywhere(box, monkeypatch):
    """Off does not mean "an unknown bearer token": a follower pointed at the
    wrong box must not have its key tried as a session or forwarded."""
    key = key_for("notes")
    monkeypatch.delenv(journal.ENABLE_ENV)
    source = RecordingSource()
    monkeypatch.setattr(object_identity_sources, "configured_sources", lambda: (source,))
    for path in ("/replication/changes", "/replication/status", "/identity",
                 "/collections/notes/records", "/objects/probe_dyn"):
        status, _, payload = request(path, headers=bearer(key))
        assert status == 401 and payload["code"] == "replication_key_invalid", path
    assert source.calls == []


# --- the key admin routes ---------------------------------------------------------------------


def test_issue_list_and_revoke_a_key(box):
    issued = issue(["notes", TOKENS])
    assert not missing("replication_key_issued", issued)
    key = issued["key"]
    assert key.startswith("drk_") and len(key) == 36
    assert issued["collections"] == [TOKENS, "notes"] and "not_replicated" not in issued

    status, headers, listed = request("/admin/replication/keys", headers=auth_headers())
    assert status == 200 and not missing("replication_key_list", listed)
    assert listed["count"] == 1 and not missing("replication_key", listed["keys"][0])
    assert set(listed["keys"][0]) == set(http_api_contract.RESPONSE_FIELDS["replication_key"])
    assert key not in json.dumps(listed) and "sha256:" not in json.dumps(listed)
    assert headers[b"cache-control"] == b"no-store"

    assert get("status", key)[0] == 200
    status, _, revoked = request(f"/admin/replication/keys/{issued['key_id']}", method="DELETE",
                                 headers=auth_headers())
    assert status == 200 and not missing("replication_key_revoked", revoked)
    assert revoked["key"]["revoked_at"] and key not in json.dumps(revoked)
    assert get("status", key)[0] == 401
    # still listed, as a tombstone; revoking again is the same answer
    assert request("/admin/replication/keys", headers=auth_headers())[2]["keys"][0]["revoked_at"]
    again = request(f"/admin/replication/keys/{issued['key_id']}", method="DELETE",
                    headers=auth_headers())
    assert again[0] == 200 and again[2]["key"]["revoked_at"] == revoked["key"]["revoked_at"]

    events = [e["event"] for e in object_ops_log.read_events(base_dir=box, limit=20)]
    assert "replication_key_issued" in events and "replication_key_revoked" in events


def test_the_raw_key_is_never_written_to_disk(box, tmp_path):
    key = key_for("notes")
    get("status", key)
    request("/identity", headers=bearer(key))           # refused, and logged
    request("/identity", headers=bearer(key + "x"))
    for path in tmp_path.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            assert key.encode() not in data and key[4:].encode() not in data, path


def test_a_key_naming_a_collection_that_is_not_replicated_says_so(box):
    issued = issue(["notes", "plain", "not_yet"])
    assert issued["not_replicated"] == ["not_yet", "plain"]


@pytest.mark.parametrize("headers_of", [
    lambda: [],
    lambda: bearer("not-the-admin-token"),
    lambda: bearer("drk_" + "a" * 32),
])
def test_only_the_admin_gate_manages_keys(box, headers_of):
    body = json.dumps({"name": "b", "collections": ["notes"]}).encode()
    assert request("/admin/replication/keys", headers=headers_of())[0] == 401
    assert request("/admin/replication/keys", method="POST", body=body,
                   headers=headers_of())[0] == 401
    assert request("/admin/replication/keys/rk_0000000000000000", method="DELETE",
                   headers=headers_of())[0] == 401
    assert not object_replication_keys.keys_path(box).exists()


def test_a_signed_in_user_and_a_good_key_cannot_manage_keys(box):
    key = key_for("notes")
    token, _session = create_identity_session({"user_id": "u1", "roles": ["member"]})
    body = json.dumps({"name": "b", "collections": ["notes", "tasks"]}).encode()
    for headers in (bearer(token), bearer(key)):
        assert request("/admin/replication/keys", headers=headers)[0] == 401
        assert request("/admin/replication/keys", method="POST", body=body,
                       headers=headers)[0] == 401
    assert len(object_replication_keys.list_keys(base_dir=box)) == 1


@pytest.mark.parametrize("body, status", [
    (b"not json", 400), (b"[]", 400), (b"{}", 400),
    (json.dumps({"name": "b"}).encode(), 400),
    (json.dumps({"name": "b", "collections": []}).encode(), 400),
    (json.dumps({"name": "b", "collections": "notes"}).encode(), 400),
    (json.dumps({"name": "b", "collections": ["*"]}).encode(), 400),
    (json.dumps({"name": "b", "collections": ["@epoch"]}).encode(), 400),
    (json.dumps({"name": "", "collections": ["notes"]}).encode(), 400),
    (json.dumps({"name": "b", "collections": ["notes"], "admin": True}).encode(), 400),
    (json.dumps({"name": "b", "collections": ["notes"], "key": "drk_" + "a" * 32}).encode(), 400),
])
def test_a_bad_issue_request_is_400_and_writes_nothing(box, body, status):
    answer = request("/admin/replication/keys", method="POST", body=body, headers=auth_headers())
    assert answer[0] == status and answer[2]["status"] == "error"
    assert not object_replication_keys.keys_path(box).exists()


def test_key_admin_other_answers(box, monkeypatch):
    assert request("/admin/replication/keys", method="PUT", headers=auth_headers())[0] == 405
    assert request("/admin/replication/keys", method="DELETE", headers=auth_headers())[0] == 405
    assert request("/admin/replication/keys/rk_0000000000000000", method="GET",
                   headers=auth_headers())[0] == 405
    for unknown in ("rk_0000000000000000", "nope", "..%2Fx"):
        assert request(f"/admin/replication/keys/{unknown}", method="DELETE",
                       headers=auth_headers())[0] == 404
    monkeypatch.setattr(object_replication_keys, "MAX_ACTIVE_KEYS", 1)
    key_for("notes")
    full = request("/admin/replication/keys", method="POST", headers=auth_headers(),
                   body=json.dumps({"name": "b", "collections": ["notes"]}).encode())
    assert full[0] == 409
    # a store that cannot be read: 503, for the admin and for a key alike
    path = object_replication_keys.keys_path(box)
    path.write_text(path.read_text().replace("rk_", "zz_"))
    assert request("/admin/replication/keys", headers=auth_headers())[0] == 503
    assert get("status", "drk_" + "a" * 32)[0] == 503


# --- changes ------------------------------------------------------------------------------------


def test_changes_pages_the_journal_in_order(box):
    key = key_for("notes", "tasks", TOKENS)
    for index in range(5):
        write_note(box, f"n{index}")
    status, headers, page = get("changes", key, "after=0&epoch=1&limit=2")
    assert status == 200 and not missing("replication_changes", page)
    assert headers[b"cache-control"] == b"no-store"
    assert [e["seq"] for e in page["entries"]] == [1, 2]
    assert (page["last_seq"], page["head_seq"], page["oldest_seq"], page["has_more"]) == (2, 5, 1, True)
    assert page["entries"][0]["prev"] == "" and page["entries"][1]["prev"] == entry_hash(page["entries"][0])
    assert page["chain"] == entry_hash(page["entries"][1]) == journal._hash_of(
        journal._view(box), journal._segments(box), 2)
    entry = page["entries"][0]
    assert set(entry) == {"seq", "epoch", "prev", "at", "stream", "kind", "body"}
    assert entry["stream"] == "notes" and entry["kind"] == "record"
    assert set(entry["body"]) >= {"action", "id", "before", "after", "before_rev", "after_rev",
                                  "fields", "change"}
    assert entry["body"]["after_rev"] == row_rev(entry["body"]["after"])
    assert entry["body"]["before"] is None and entry["body"]["before_rev"] == ""

    chain = entry_hash(page["entries"][1])
    status, _, rest = get("changes", key, f"after=2&epoch=1&chain={chain}")
    assert status == 200 and [e["seq"] for e in rest["entries"]] == [3, 4, 5]
    assert rest["has_more"] is False and rest["last_seq"] == 5
    # caught up: an empty page, not an error
    head = entry_hash(rest["entries"][-1])
    status, _, empty = get("changes", key, f"after=5&epoch=1&chain={head}")
    assert status == 200 and empty["entries"] == [] and empty["last_seq"] == 5
    assert empty["chain"] == head == journal.head(box)["hash"]
    assert empty["has_more"] is False


def test_changes_on_an_empty_journal_is_an_empty_page(box):
    status, _, page = get("changes", key_for("notes"), "after=0&epoch=1")
    assert status == 200 and page["entries"] == []
    assert (page["epoch"], page["head_seq"], page["last_seq"], page["has_more"]) == (1, 0, 0, False)
    assert page["chain"] == ""


def test_changes_409_when_the_chain_differs_or_the_follower_is_ahead(box):
    key = key_for("notes")
    write_note(box, "n1")
    write_note(box, "n2")
    status, _, payload = get("changes", key, f"after=1&epoch=1&chain={'0' * 64}")
    assert status == 409 and payload["error"] == "chain_mismatch"
    assert not missing("replication_cursor_conflict", payload)
    assert (payload["epoch"], payload["head_seq"]) == (1, 2)
    assert get("changes", key, "after=1&epoch=1")[2]["error"] == "chain_mismatch"  # no chain given
    status, _, payload = get("changes", key, f"after=9&epoch=1&chain={'0' * 64}")
    assert status == 409 and payload["error"] == "follower_ahead"
    assert not missing("replication_cursor_conflict", payload)


def test_changes_410_when_the_epoch_differs(box):
    key = key_for("notes")
    write_note(box, "n1")
    marker = journal.bump_epoch(box, "restore")
    assert marker["epoch"] == 2
    status, _, payload = get("changes", key, "after=0&epoch=1")
    assert status == 410 and payload["error"] == "cursor_gone"
    assert not missing("replication_cursor_gone", payload)
    assert payload["epoch"] == 2 and payload["oldest_seq"] == 1
    # an epoch the server has not reached is gone too, and changes nothing here
    status, _, payload = get("changes", key, "after=0&epoch=7")
    assert status == 410 and payload["epoch"] == 2
    assert journal.read_state(box)["epoch"] == 2 and journal.read_state(box)["role"] == "primary"
    assert get("changes", key, "after=0&epoch=2")[0] == 200


def test_changes_410_when_the_position_was_pruned(box, monkeypatch):
    key = key_for("notes")
    monkeypatch.setenv(journal.SEGMENT_BYTES_ENV, "1024")
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "4096")
    for index in range(60):
        write_note(box, f"n{index}", body="x" * 200)
    journal.prune(box)
    oldest = journal.oldest_seq(box)
    assert oldest > 2
    status, _, payload = get("changes", key, "after=0&epoch=1")
    assert status == 410 and payload["error"] == "cursor_gone"
    assert payload["oldest_seq"] == oldest and payload["epoch"] == 1
    assert payload["head_seq"] == journal.head_seq(box)
    # a reader that reseeds at the head carries on
    snap = get("snapshot", key, "collection=notes")[2]
    status, _, page = get("changes", key, f"after={snap['seq']}&epoch=1&chain={snap['chain']}")
    assert status == 200 and page["entries"] == []


def test_changes_409_when_the_box_is_not_the_primary(box):
    key = key_for("notes")
    write_note(box, "n1")
    state_path = journal.replication_dir(box) / journal.STATE_FILE
    for role, primary in (("follower", "https://primary.example"), ("fenced", None)):
        state = json.loads(state_path.read_text())
        state["role"] = role
        state.pop("primary", None)
        if primary:
            state["primary"] = primary
        state_path.write_text(json.dumps(state))
        journal.forget()
        status, _, payload = get("changes", key, "after=0&epoch=1")
        assert status == 409 and payload["error"] == "not_primary"
        assert not missing("replication_not_primary", payload)
        assert (payload["role"], payload["primary"], payload["epoch"]) == (role, primary, 1)
        status, _, payload = get("snapshot", key, "collection=notes")
        assert status == 409 and payload["error"] == "not_primary" and payload["role"] == role
        status, _, payload = get("status", key)
        assert status == 200 and not missing("replication_status_other", payload)
        assert (payload["role"], payload["primary"]) == (role, primary)
        # a digest is served by a box that is not the primary
        status, _, payload = get("digest", key, "collections=notes")
        assert status == 200 and payload["role"] == role
        assert payload["collections"]["notes"]["count"] == 1


@pytest.mark.parametrize("query", [
    "", "epoch=1", "after=0", "after=-1&epoch=1", "after=x&epoch=1", "after=0&epoch=0",
    "after=0&epoch=x", "after=+1&epoch=1", "after=%201&epoch=1", "after=1_0&epoch=1",
    "after=1.0&epoch=1", "after=" + "9" * 30 + "&epoch=1", "after=%D9%A1&epoch=1",
    "after=0&epoch=1&limit=0", "after=0&epoch=1&limit=1001", "after=0&epoch=1&limit=x",
    "after=0&epoch=1&chain=zz", "after=0&epoch=1&chain=" + "A" * 64,
    "after=0&epoch=1&chain=" + "a" * 63,
])
def test_changes_400_for_parameters_it_cannot_use(box, query):
    status, _, payload = get("changes", key_for("notes"), query)
    assert status == 400 and payload["status"] == "error", payload


def test_the_limit_is_1_to_1000_and_defaults_to_500(box, monkeypatch):
    key = key_for("notes")
    seen = []
    real = journal.read_after

    def watching(*args, **kwargs):
        seen.append(kwargs["limit"])
        return real(*args, **kwargs)

    monkeypatch.setattr(journal, "read_after", watching)
    for query in ("after=0&epoch=1", "after=0&epoch=1&limit=1", "after=0&epoch=1&limit=1000"):
        assert get("changes", key, query)[0] == 200
    assert seen == [500, 1, 1000]


# --- who may call ------------------------------------------------------------------------------


def test_replication_routes_take_a_key_and_nothing_else(box):
    key_for("notes")
    token, _session = create_identity_session({"user_id": "u1", "roles": ["admin"]})
    ddt = object_device_tokens.issue_token("den.example.net", "", base_dir=box)[1]
    for route, query in (("changes", "after=0&epoch=1"), ("snapshot", "collection=notes"),
                         ("digest", ""), ("status", "")):
        assert get(route, query=query, headers=[])[0] == 401, route
        assert get(route, query=query, headers=bearer(token))[0] == 401, route
        assert get(route, query=query, headers=bearer("some-other-token"))[0] == 401, route
        assert get(route, query=query, headers=bearer(ddt))[0] == 401, route
        assert get(route, query=query, headers=[("cookie", f"dbbasic_session={token}")])[0] == 401
    # the admin token reads status and digest, never rows
    assert get("status", headers=auth_headers())[0] == 200
    assert get("digest", headers=auth_headers())[0] == 200
    for route, query in (("changes", "after=0&epoch=1"), ("snapshot", "collection=notes")):
        status, _, payload = get(route, query=query, headers=auth_headers())
        assert status == 403 and payload["error"] == "replication_key_required"


def test_replication_routes_are_get_only_and_unknown_ones_are_404(box):
    key = key_for("notes")
    for method in ("POST", "PUT", "DELETE", "PATCH"):
        for route in ("changes", "snapshot", "digest", "status"):
            answer = request(f"/replication/{route}", method=method, headers=bearer(key),
                             query_string="after=0&epoch=1&collection=notes", body=b"{}")
            assert answer[0] == 405, (method, route)
    for route in ("", "nope", "changes/", "status/x", "promote", "keys"):
        assert get(route, key)[0] == 404, route
    assert journal.head_seq(box) == 0


# --- scope --------------------------------------------------------------------------------------


def test_a_key_sees_only_the_streams_it_names(box):
    notes_key = key_for("notes")
    write_note(box, "n1")
    write_task(box, "t1")
    write_task(box, "t2")
    object_device_tokens.issue_token("den.example.net", "u1", base_dir=box)
    write_note(box, "n2")

    status, _, raw = raw_request("/replication/changes", query_string="after=0&epoch=1",
                                 headers=bearer(notes_key))
    assert status == 200
    assert SECRET_TASK.encode() not in raw and b"den.example.net" not in raw
    assert b"tasks" not in raw and b"sha256:" not in raw and b"device_token" not in raw
    page = json.loads(raw)
    shapes = [("skip", e["skip"]) if "skip" in e else (e["stream"], e["seq"])
              for e in page["entries"]]
    assert shapes == [("notes", 1), ("skip", [2, 4]), ("notes", 5)]
    stub = page["entries"][1]
    assert set(stub) == {"skip", "hash"}
    # the chain still verifies across the stub
    assert page["entries"][2]["prev"] == stub["hash"]
    full = get("changes", key_for("notes", "tasks", TOKENS), "after=0&epoch=1")[2]
    assert [e["seq"] for e in full["entries"]] == [1, 2, 3, 4, 5]
    assert entry_hash(full["entries"][3]) == stub["hash"]
    assert full["entries"][3]["stream"] == TOKENS

    # tokens only when named
    tokens_key = key_for(TOKENS)
    seen = get("changes", tokens_key, "after=0&epoch=1")[2]["entries"]
    assert [e.get("stream") for e in seen] == [None, TOKENS, None]
    # a page that ends in a stub hands on the stub's hash
    tail = get("changes", tokens_key, "after=0&epoch=1")[2]
    assert tail["chain"] == tail["entries"][-1]["hash"] == journal.head(box)["hash"]
    assert get("snapshot", tokens_key, f"collection={TOKENS}")[0] == 200

    for name in ("tasks", TOKENS, "plain", "no_such_thing"):
        status, _, payload = get("snapshot", notes_key, f"collection={name}")
        assert status == 403 and payload["error"] == "out_of_scope", name
        status, _, payload = get("digest", notes_key, f"collections=notes,{name}")
        assert status == 403 and payload["error"] == "out_of_scope", name
        assert "hash" not in json.dumps(payload)
    status, _, digest = get("digest", notes_key)
    assert status == 200 and list(digest["collections"]) == ["notes"]
    assert get("status", notes_key)[2]["collections"] == ["notes"]
    assert get("status", headers=auth_headers())[2]["collections"] == sorted(REPLICATED.split(","))


def test_a_key_reads_nothing_of_a_collection_this_box_does_not_replicate(box):
    """Scope is what the key names AND what the box replicates."""
    key = key_for("notes", "plain")
    object_records.create_collection_record("plain", {"id": "p1", "what": "private"},
                                            base_dir=box)
    write_note(box, "n1")
    status, _, payload = get("snapshot", key, "collection=plain")
    assert status == 404 and payload["error"] == "collection_not_replicated"
    status, _, payload = get("digest", key, "collections=plain")
    assert status == 404 and payload["error"] == "collection_not_replicated"
    assert list(get("digest", key)[2]["collections"]) == ["notes"]
    assert get("status", key)[2]["collections"] == ["notes"]
    assert b"private" not in raw_request("/replication/changes", query_string="after=0&epoch=1",
                                         headers=bearer(key))[2]


def test_a_stream_dropped_from_the_setting_is_no_longer_served(box, monkeypatch):
    key = key_for("notes", "tasks")
    write_task(box, "t1")
    write_note(box, "n1")
    monkeypatch.setenv(journal.COLLECTIONS_ENV, "notes")
    raw = raw_request("/replication/changes", query_string="after=0&epoch=1",
                      headers=bearer(key))[2]
    assert SECRET_TASK.encode() not in raw
    assert [("skip" in e) for e in json.loads(raw)["entries"]] == [True, False]
    assert get("snapshot", key, "collection=tasks")[0] == 404


def test_the_epoch_stream_is_not_something_a_key_can_be_scoped_to_or_ask_for(box):
    key = key_for("notes")
    for name in ("@epoch", "@", "@device_tokens2", "no-dash", "a" * 65, "notes/../tasks", ""):
        assert get("snapshot", key, f"collection={name}")[0] == 400, name
        assert get("digest", key, f"collections=notes,{name}" if name else "collections=,")[0] == 400


# --- drk_ is nothing anywhere else ----------------------------------------------------------------


OTHER_ROUTES = [
    ("GET", "/health"), ("GET", "/identity"), ("GET", "/objects"), ("GET", "/objects/probe_dyn"),
    ("POST", "/objects/probe_dyn"), ("GET", "/collections"), ("GET", "/collections/notes/records"),
    ("POST", "/collections/notes/records"), ("GET", "/collections/notes/records/n1"),
    ("DELETE", "/collections/notes/records/n1"), ("GET", "/schemas"), ("GET", "/events"),
    ("GET", "/packages"), ("POST", "/mcp"), ("GET", "/search"), ("GET", "/admin/status"),
    ("GET", "/admin/ops"), ("GET", "/admin/collections/notes/records"),
    ("POST", "/admin/collections/notes/records"), ("GET", "/admin/device-tokens"),
    ("POST", "/admin/device-tokens"), ("GET", "/admin/replication/keys"),
    ("POST", "/admin/replication/keys"), ("GET", "/admin/identity/users"),
    ("GET", "/admin/backups"), ("GET", "/daemon/status"), ("POST", "/identity/sessions"),
    ("GET", "/dav/"), ("PROPFIND", "/dav/"), ("GET", "/"), ("GET", "/replication"),
    ("GET", "/replications/changes"), ("GET", "/x/replication/changes"),
    ("GET", "//replication/changes"), ("GET", "/Replication/changes"),
]


def test_a_good_drk_key_is_refused_on_every_other_route(box, tmp_path):
    key = key_for("notes", "tasks", TOKENS)
    write_note(box, "n1")
    head = journal.head_seq(box)
    body = json.dumps({"id": "forged", "title": "x", "name": "den.example.net",
                       "collections": ["notes"]}).encode()
    for method, path in OTHER_ROUTES:
        for headers in (bearer(key), [("authorization", f"Token {key}")]):
            status, _, raw = raw_request(path, method=method, headers=headers, body=body)
            assert status == 401, (method, path, status)
            assert json.loads(raw)["code"] == "replication_key_invalid", (method, path)
    assert probe_runs(tmp_path) == 0
    assert journal.head_seq(box) == head
    assert object_records.get_collection_record("notes", "n1", base_dir=box) is not None
    assert len(object_replication_keys.list_keys(base_dir=box)) == 1
    assert object_device_tokens.read_rows(base_dir=box) == []


def b64(text, pad=True):
    raw = base64.b64encode(text.encode()).decode()
    return raw if pad else raw.rstrip("=")


def test_a_drk_key_in_any_other_form_fails_closed(box, tmp_path):
    """Basic, a cookie, odd spacing, the wrong case: each is a 401, on the
    replication routes too. Never anonymous, never the route."""
    key = key_for("notes")
    forms = [
        [("authorization", f"Basic {b64('follower:' + key)}")],
        [("authorization", f"Basic {b64('a:' + key, pad=False)}")],
        [("authorization", f"Basic {b64(key + ':x')}")],
        [("authorization", f"bearer  {key}")],
        [("authorization", f"Bearer\t{key}")],
        [("authorization", f"Bearer {key.upper()}")],
        [("authorization", f"Bearer {key} ")],
        [("authorization", f"Bearer {key}x")],
        [("authorization", f"Bearer {key[:-1]}")],
        [("authorization", f"Custom {key}")],
        [("authorization", key)],
        [("cookie", f"dbbasic_session={key}")],
    ]
    for headers in forms:
        for path, query in (("/replication/changes", "after=0&epoch=1"), ("/identity", ""),
                            ("/objects/probe_dyn", "")):
            status, _, raw = raw_request(path, query_string=query, headers=headers)
            assert status == 401, (headers, path, raw)
            assert json.loads(raw)["code"] == "replication_key_invalid"
    assert probe_runs(tmp_path) == 0


def test_two_authorization_headers_are_refused(box):
    key = key_for("notes")
    headers = [("authorization", f"Token {TEST_ADMIN_TOKEN}"), ("authorization", f"Bearer {key}")]
    assert get("changes", query="after=0&epoch=1", headers=headers)[0] == 400
    assert get("changes", query="after=0&epoch=1", headers=list(reversed(headers)))[0] == 400


def test_a_drk_key_confers_no_subject(box):
    key = key_for("notes")
    headers = dict(bearer(key))
    with pytest.raises(object_server.ReplicationKeyRefused):
        object_server._permission_identity(headers)
    assert object_server._resolve_session_token(key) is None
    assert object_server._signed_in_user_id(headers) is None
    assert object_server._identity_source_principal(headers) is None
    assert object_server._admin_token_gate_error(headers, "") == (401, "Unauthorized")
    assert object_server._request_is_operator(headers) is False


def test_the_second_line_holds_without_the_entry_check(box, monkeypatch):
    """Each lookup refuses a drk_ key by itself, so a caller that reaches one
    without passing _handle_http's check still cannot use the key as a
    session or send it upstream."""
    import asyncio

    key = key_for("notes")
    source = RecordingSource()
    monkeypatch.setattr(object_identity_sources, "configured_sources", lambda: (source,))
    lookups = []
    monkeypatch.setattr(object_identity, "resolve_session_token",
                        lambda token, *a, **k: lookups.append(token))
    for candidate in (key, "drk_bad", " DRK_" + "a" * 32):
        headers = dict(bearer(candidate))
        assert object_server._resolve_session_token(candidate) is None
        assert object_server._identity_source_principal(headers) is None
        assert asyncio.run(object_server._prewarm_identity_sources(headers)) is True
        assert object_server._signed_in_user_id(headers) is None
        with pytest.raises(object_server.ReplicationKeyRefused):
            object_server._permission_identity_and_device(headers)
    assert lookups == [] and source.calls == []


def test_a_request_let_in_with_a_key_can_reach_no_other_handler(box, monkeypatch):
    """Structural, not by listing routes: once the entry check has accepted
    a key, the request goes to the replication handler or is refused. Here
    the entry check is made to accept the key on other paths (as a routing
    bug might), and nothing else runs."""
    key = key_for("notes")
    real = object_server._replication_key_entry_check

    def lenient(headers, path):
        return real(headers, "/replication/status")

    monkeypatch.setattr(object_server, "_replication_key_entry_check", lenient)
    for method, path in OTHER_ROUTES:
        if path == "/health":
            continue  # answered before the limiter; reads no credential
        status, _, raw = raw_request(path, method=method, headers=bearer(key), body=b"{}")
        assert status == 401 and json.loads(raw)["code"] == "replication_key_invalid", path
    assert get("status", key)[0] == 200


def test_an_admin_token_that_looks_like_a_key_is_the_admin_and_not_a_key(box, monkeypatch):
    admin = "drk_" + "a" * 32
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", admin)
    assert request("/identity", headers=bearer(admin))[2]["auth"]["method"] == "admin_token"
    assert get("status", headers=bearer(admin))[0] == 200
    assert get("changes", query="after=0&epoch=1", headers=bearer(admin))[0] == 403
    assert object_replication_keys.check_key(admin, base_dir=box).reason == "unknown"


class RecordingSource:
    name = "recorder"

    def __init__(self):
        self.calls = []

    def resolve(self, headers):
        self.calls.append(dict(headers))
        return object_identity_sources.Principal(user_id="41", source="recorder",
                                                 roles=("member",))


def test_a_drk_key_is_never_forwarded_or_looked_up_as_a_session(box, monkeypatch):
    issued = issue(["notes"])
    key = issued["key"]
    gone = issue(["notes"], name="gone")
    revoked = gone["key"]
    assert request(f"/admin/replication/keys/{gone['key_id']}", method="DELETE",
                   headers=auth_headers())[0] == 200
    source = RecordingSource()
    monkeypatch.setattr(object_identity_sources, "configured_sources", lambda: (source,))
    session_lookups = []
    real_resolve = object_identity.resolve_session_token

    def recording_resolve(token_value, *args, **kwargs):
        session_lookups.append(token_value)
        return real_resolve(token_value, *args, **kwargs)

    monkeypatch.setattr(object_identity, "resolve_session_token", recording_resolve)

    # The control: an ordinary unknown bearer token does reach the source.
    _status, _, payload = request("/identity", headers=bearer("some-upstream-token"))
    assert payload["subject"]["user_id"] == "41" and source.calls
    source.calls.clear()
    session_lookups.clear()

    candidates = [key, revoked, "drk_" + "z" * 32, "drk_bad", key.upper(), " " + key]
    paths = [("/replication/changes", "after=0&epoch=1"), ("/replication/status", ""),
             ("/replication/snapshot", "collection=notes"), ("/replication/digest", ""),
             ("/identity", ""), ("/objects/probe_dyn", ""), ("/admin/replication/keys", ""),
             ("/collections/notes/records", "")]
    for candidate in candidates:
        for headers in (bearer(candidate), [("authorization", f"Token {candidate}")],
                        [("authorization", f"Basic {b64('a:' + candidate)}")],
                        [("cookie", f"dbbasic_session={candidate}")]):
            for path, query in paths:
                request(path, query_string=query, headers=headers)
    assert get("status", key)[0] == 200  # the good key did work through all that
    assert source.calls == []
    assert not any(object_replication_keys.looks_like_replication_key(t) for t in session_lookups)
    assert object_server._identity_source_principal(dict(bearer(key))) is None


WRAPPERS = ['"{}"', "'{}'", "<{}>", ";{}", "({})", "[{}]", "{{{}}}", "x{}", "session{}tail",
            "`{}`", "\\{}", "/{}", "|{}", "+{}", ".{}", "%22{}%22", "Bearer {}", "a b {}"]


@pytest.mark.parametrize("prefix", ["drk_", "ddt_"])
def test_a_wrapped_key_or_device_token_is_never_forwarded(box, monkeypatch, prefix):
    """`Bearer "drk_..."` (quotes from a config file, a templating slip)
    used to pass as some other bearer token and reach the identity source
    with the whole secret in it. Every wrapper, both prefixes, upper case
    too, as Bearer and inside Basic."""
    if prefix == "drk_":
        secret = key_for("notes")
    else:
        secret = object_device_tokens.issue_token("den.example.net", "", base_dir=box)[1]
    source = RecordingSource()
    monkeypatch.setattr(object_identity_sources, "configured_sources", lambda: (source,))
    assert request("/identity", headers=bearer("upstream-token"))[2]["subject"]["user_id"] == "41"
    source.calls.clear()
    for wrapper in WRAPPERS:
        for value in (secret, secret.upper()):
            wrapped = wrapper.format(value)
            for headers in (bearer(wrapped), [("authorization", f"Token {wrapped}")],
                            [("authorization", f"Basic {b64('u:' + wrapped)}")]):
                for path in ("/identity", "/replication/status", "/objects/probe_dyn"):
                    status = raw_request(path, headers=headers)[0]
                    assert source.calls == [], (wrapper, path, status)
                    if value == secret:  # the real secret, in any wrapper, is refused outright
                        assert status in (401, 429), (wrapper, path, status)
                # and the lookups refuse it by themselves, without the entry check
                plain = dict(headers)
                assert object_server._identity_source_principal(plain) is None, wrapper
                assert asyncio.run(object_server._prewarm_identity_sources(plain)) is True
                assert source.calls == [], wrapper


def test_a_session_that_happens_to_contain_a_prefix_still_works(box, monkeypatch):
    """Sessions and API keys are random URL-safe text; "drk_" or "ddt_"
    turns up inside some of them. Only a whole secret inside a token counts,
    so these are ordinary tokens: looked up, and forwarded like any other."""
    source = RecordingSource()
    monkeypatch.setattr(object_identity_sources, "configured_sources", lambda: (source,))
    for token in ("abcdrk_" + "Q" * 30 + "-x", "Zddt_9" + "k" * 20, "xx-DRK_yy_ddT_zz",
                  "a_drk_" + "a" * 31, "9ddt_" + "b" * 31 + "!"):
        source.calls.clear()
        status, _, payload = request("/identity", headers=bearer(token))
        assert status == 200 and payload["subject"]["user_id"] == "41", token
        assert source.calls, token


def test_the_websocket_refuses_a_drk_key(box):
    from test_enforcement_fail_closed import _ws_session

    key = key_for("notes")
    for headers in (bearer(key), bearer("drk_" + "w" * 32)):
        ws = _ws_session(headers, [])
        assert "websocket.accept" not in ws.kinds()
    events = object_ops_log.read_events(base_dir=box, limit=10, event="replication_key_refused")
    assert len(events) == 2 and all("reason=wrong_route" in e["label"] for e in events)


# --- unknown and revoked keys, and the failure limit ---------------------------------------------


def test_an_unknown_or_revoked_key_is_401_before_anything_runs(box, monkeypatch):
    issued = issue(["notes"])
    request(f"/admin/replication/keys/{issued['key_id']}", method="DELETE", headers=auth_headers())
    write_note(box, "n1")
    ran = []
    for name in ("_handle_replication", "_replication_answer", "_send_rate_limit_if_needed",
                 "_prewarm_identity_sources", "_read_body"):
        real = getattr(object_server, name)

        def spy(*args, _real=real, _name=name, **kwargs):
            ran.append(_name)
            return _real(*args, **kwargs)

        monkeypatch.setattr(object_server, name, spy)
    monkeypatch.setattr(journal, "read_after", lambda *a, **k: ran.append("read_after"))
    for key in (issued["key"], "drk_" + "q" * 32, "drk_short"):
        for route, query in (("changes", "after=0&epoch=1"), ("snapshot", "collection=notes"),
                             ("digest", ""), ("status", ""), ("nope", "")):
            status, headers, payload = get(route, key, query)
            assert status == 401, (key, route)
            assert payload == {"status": "error", "error": "Replication key not accepted.",
                               "code": "replication_key_invalid"}
            assert headers[b"www-authenticate"] == b'Bearer error="invalid_token"'
    assert ran == []


def test_the_401_does_not_say_whether_the_key_exists(box):
    issued = issue(["notes"])
    request(f"/admin/replication/keys/{issued['key_id']}", method="DELETE", headers=auth_headers())
    answers = {raw_request("/replication/status", headers=bearer(key))[2]
               for key in (issued["key"], "drk_" + "q" * 32, "drk_short", issued["key"].upper())}
    assert len(answers) == 1


def test_failures_are_limited_per_address_and_a_good_key_still_passes(box, monkeypatch):
    monkeypatch.setenv(object_server.REPLICATION_KEY_FAILURE_LIMIT_ENV, "3")
    key = key_for("notes")
    attacker = ("203.0.113.9", 4000)
    statuses = []
    for index in range(6):
        guess = "drk_" + base64.b32encode(bytes([index]) * 20).decode().lower()
        status, headers, payload = request("/replication/status", headers=bearer(guess),
                                           client=attacker)
        statuses.append(status)
    assert statuses == [401, 401, 401, 429, 429, 429]
    assert payload["code"] == "replication_key_rate_limited" and payload["retry_after"] >= 1
    assert int(headers[b"retry-after"]) == payload["retry_after"]
    # a good key from the same address is not locked out with it (NAT)
    assert request("/replication/status", headers=bearer(key), client=attacker)[0] == 200
    # misuse on another route counts too, and another address is untouched
    assert request("/identity", headers=bearer(key), client=attacker)[0] == 429
    assert request("/replication/status", headers=bearer("drk_" + "y" * 32),
                   client=("198.51.100.4", 1))[0] == 401

    refused = object_ops_log.read_events(base_dir=box, limit=50, event="replication_key_refused")
    limited = object_ops_log.read_events(base_dir=box, limit=50,
                                         event="replication_key_rate_limited")
    assert len(refused) == 4 and len(limited) == 1  # one row a minute while held at 429
    assert {e["identifier"] for e in limited} == {"203.0.113.9"}
    assert all("reason=unknown" in e["label"] for e in refused)
    logged = json.dumps(refused + limited)
    assert "drk_" not in logged and key[4:] not in logged
    for event in refused + limited:
        prefix = event["label"].rsplit("hash=", 1)[1]
        assert len(prefix) == 8 and int(prefix, 16) >= 0


def test_the_failure_limit_cannot_be_switched_off(box, monkeypatch):
    for value in ("0", "-1", "off", ""):
        monkeypatch.setenv(object_server.REPLICATION_KEY_FAILURE_LIMIT_ENV, value)
        assert object_server._replication_key_failure_limit()[0] == 20


def test_a_limiter_that_cannot_count_refuses(box, monkeypatch):
    import object_rate_limit

    real = object_rate_limit.check_rate_limit

    def broken(**kwargs):
        if kwargs["identity"].startswith("replication_key_failures:"):
            assert kwargs["fail_closed"] is True
            return object_rate_limit.RateLimitResult(False, 30, 20, 900, 0, degraded=True)
        return real(**kwargs)

    monkeypatch.setattr(object_rate_limit, "check_rate_limit", broken)
    key = key_for("notes")
    assert get("status", "drk_" + "y" * 32)[0] == 429
    assert get("status", key)[0] == 200


# --- what a key holder can cost the writers ---------------------------------------------------------


def _only_in(thread_box, real, before):
    """`real`, with `before()` run first when called on the thread in thread_box."""
    def wrapped(*args, **kwargs):
        if threading.current_thread() is thread_box.get("thread"):
            before()
        return real(*args, **kwargs)
    return wrapped


def test_a_deep_read_does_not_hold_up_a_writer(box, monkeypatch):
    """read_after used to scan back to the reader's cursor with the journal
    lock held, the lock every write to every replicated collection waits
    on. Here the scan is stopped half way and a write must still go through."""
    for index in range(10):
        write_note(box, f"n{index}")
    scanning, release = threading.Event(), threading.Event()
    reader = {}

    def pause():
        scanning.set()
        assert release.wait(10)

    monkeypatch.setattr(journal, "_lines_between",
                        _only_in(reader, journal._lines_between, pause))
    results = []
    chain = journal._hash_of(journal._view(box), journal._segments(box), 2)
    reader["thread"] = threading.Thread(
        target=lambda: results.append(journal.read_after(box, 2, 1, chain)))
    chain_thread = reader["thread"]
    chain_thread.start()
    try:
        assert scanning.wait(5)
        writer = threading.Thread(target=write_note, args=(box, "during-the-scan"))
        writer.start()
        writer.join(3)
        blocked = writer.is_alive()
    finally:
        release.set()
        chain_thread.join(5)
    assert not blocked, "a write waited for a reader's scan"
    assert journal.head_seq(box) == 11
    # the reader got the journal as it stood when it looked: not the new entry
    assert results[0]["status"] == "ok" and results[0]["head_seq"] == 10
    assert [e["seq"] for e in results[0]["entries"]] == list(range(3, 11))


def test_a_segment_pruned_in_the_middle_of_a_read_is_gone_not_an_error(box, monkeypatch):
    key = key_for("notes")
    monkeypatch.setenv(journal.SEGMENT_BYTES_ENV, "1024")
    for index in range(60):
        write_note(box, f"n{index}", body="x" * 200)
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "4096")
    reader = {"thread": threading.current_thread()}
    pruned = []

    def prune_now():
        if not pruned:
            reader["thread"] = None  # prune reads the journal itself
            pruned.append(journal.prune(box))
            reader["thread"] = threading.current_thread()

    monkeypatch.setattr(journal, "_lines_between",
                        _only_in(reader, journal._lines_between, prune_now))
    result = journal.read_after(box, 0, 1, "")
    assert pruned and result["status"] == "gone"
    assert result["oldest_seq"] == journal.oldest_seq(box) > 1
    assert result["head_seq"] == 60 and result["epoch"] == 1
    reader["thread"] = None
    status, _, payload = get("changes", key, "after=0&epoch=1")
    assert status == 410 and payload["oldest_seq"] == result["oldest_seq"]


def test_one_key_gets_one_changes_or_snapshot_at_a_time(box, monkeypatch):
    key, other = key_for("notes"), key_for("notes")
    write_note(box, "n1")
    started, release = threading.Event(), threading.Event()
    real = object_server._REPLICATION_ANSWERS["changes"]
    slow = {"on": True}

    def slow_changes(*args):
        if slow["on"]:
            slow["on"] = False
            started.set()
            assert release.wait(10)
        return real(*args)

    monkeypatch.setitem(object_server._REPLICATION_ANSWERS, "changes", slow_changes)
    first = []
    thread = threading.Thread(
        target=lambda: first.append(get("changes", key, "after=0&epoch=1")[0]))
    thread.start()
    try:
        assert started.wait(5)
        for route, query in (("changes", "after=0&epoch=1"), ("snapshot", "collection=notes")):
            status, headers, payload = get(route, key, query)
            assert status == 429 and payload["code"] == "replication_busy", route
            assert headers[b"retry-after"] == b"1" and payload["retry_after"] == 1
        # cheap routes, another key and the admin are not held up by it
        assert get("status", key)[0] == 200 and get("digest", key)[0] == 200
        assert get("changes", other, "after=0&epoch=1")[0] == 200
        assert get("status", headers=auth_headers())[0] == 200
    finally:
        release.set()
        thread.join(5)
    assert first == [200]
    assert get("changes", key, "after=0&epoch=1")[0] == 200  # the slot came back
    assert get("changes", key, "after=x&epoch=1")[0] == 400  # and after an error too
    assert get("snapshot", key, "collection=notes")[0] == 200
    assert object_server._REPLICATION_SLOTS == {}
    # a slot nobody gave back does not lock the key out for ever
    taken = object_server._replication_slot_take("rk_stuck")
    assert object_server._replication_slot_take("rk_stuck") is None
    monkeypatch.setattr(object_server, "REPLICATION_SLOT_STALE_SECONDS", 0.0)
    assert object_server._replication_slot_take("rk_stuck") is not None
    object_server._replication_slot_release(*taken)  # the old holder cannot free the new slot
    assert "rk_stuck" in object_server._REPLICATION_SLOTS
    object_server._REPLICATION_SLOTS.clear()


# --- snapshot -------------------------------------------------------------------------------------


def test_snapshot_is_the_collection_at_its_seq(box):
    key = key_for("notes", "tasks")
    write_note(box, "b", "second")
    write_note(box, "a", "first", body="ü text")
    write_task(box, "t1")
    object_records.update_collection_record("notes", "b", {"title": "changed"}, base_dir=box)
    object_records.delete_collection_record("notes", "a", base_dir=box)
    write_note(box, "c", "third")
    status, headers, snap = get("snapshot", key, "collection=notes")
    assert status == 200 and not missing("replication_snapshot", snap)
    assert headers[b"cache-control"] == b"no-store"
    assert snap["collection"] == "notes" and snap["epoch"] == 1 and snap["seq"] == 6
    assert snap["chain"] == journal.head(box)["hash"]
    assert snap["count"] == 2 and [r["id"] for r in snap["records"]] == ["b", "c"]
    assert snap["records"][0] == {"id": "b", "title": "changed", "body": ""}
    assert set(snap["fields"]) == {"id", "title", "body"}
    assert snap["schema_sha256"] == journal.schema_sha256(box, "notes")
    assert len(snap["schema_sha256"]) == 64
    assert snap["schema_sha256"] != get("snapshot", key, "collection=tasks")[2]["schema_sha256"]
    # the documented digest of those rows is the digest route's
    digest = hashlib.sha256("".join(
        f"{row['id']}\t{row_rev(row)}\n" for row in snap["records"]).encode()).hexdigest()
    assert get("digest", key, "collections=notes")[2]["collections"]["notes"]["hash"] == digest


def test_snapshot_other_answers(box, monkeypatch):
    key = key_for("notes", "tasks", "plain", "ghost")
    monkeypatch.setenv(journal.COLLECTIONS_ENV, REPLICATED + ",ghost")
    assert get("snapshot", key)[0] == 400                                   # no collection
    assert get("snapshot", key, "collection=notes,tasks")[0] == 400         # one at a time
    status, _, payload = get("snapshot", key, "collection=ghost")           # replicated, absent
    assert status == 404 and payload["error"] == "unknown_collection"
    status, _, payload = get("snapshot", key, "collection=plain")
    assert status == 404 and payload["error"] == "collection_not_replicated"
    # a collection with a schema and no row yet is an empty snapshot, not a 404
    status, _, payload = get("snapshot", key, "collection=tasks")
    assert status == 200 and payload["count"] == 0 and payload["records"] == []
    assert payload["seq"] == 0 and payload["chain"] == ""


def test_snapshot_413_above_the_limit(box, monkeypatch):
    key = key_for("notes")
    for index in range(30):
        write_note(box, f"n{index}", body="x" * 100)
    # the file fits, the answer (longer, as JSON) does not: refused after it is built
    limit = object_records.collection_records_file("notes", base_dir=box).stat().st_size + 50
    monkeypatch.setattr(object_server, "REPLICATION_SNAPSHOT_MAX_BYTES", limit)
    status, _, raw = raw_request("/replication/snapshot", query_string="collection=notes",
                                 headers=bearer(key))
    payload = json.loads(raw)
    assert status == 413 and payload["error"] == "snapshot_too_large"
    assert payload["limit_bytes"] == limit and payload["count"] == 30
    assert b"xxxx" not in raw and "records" not in payload
    monkeypatch.setattr(object_server, "REPLICATION_SNAPSHOT_MAX_BYTES", 64 * 1024 * 1024)
    assert get("snapshot", key, "collection=notes")[0] == 200


def test_a_snapshot_of_a_file_over_the_limit_is_refused_before_anything_is_read(box, monkeypatch):
    """Anyone holding a key can ask for a snapshot. One that could never be
    answered must not parse the file or make the writers wait first."""
    key = key_for("notes")
    for index in range(30):
        write_note(box, f"n{index}", body="x" * 100)
    monkeypatch.setattr(object_server, "REPLICATION_SNAPSHOT_MAX_BYTES", 2000)
    touched = []
    real_lock, real_cache = object_records._records_file_lock, object_records._cache_entry
    monkeypatch.setattr(object_records, "_records_file_lock",
                        lambda path: touched.append("lock") or real_lock(path))
    monkeypatch.setattr(object_records, "_cache_entry",
                        lambda *a, **k: touched.append("read") or real_cache(*a, **k))
    status, _, payload = get("snapshot", key, "collection=notes")
    assert status == 413 and payload == {"status": "error", "error": "snapshot_too_large",
                                         "collection": "notes", "limit_bytes": 2000}
    assert touched == []


def test_a_snapshot_parses_the_file_before_it_takes_the_write_lock(box, monkeypatch):
    key = key_for("notes")
    write_note(box, "n1")
    object_records._RECORDS_CACHE.clear()  # a cold process
    order = []
    real_lock, real_parse = object_records._records_file_lock, object_records._parse_records_file

    import contextlib

    @contextlib.contextmanager
    def lock(path):
        order.append("lock")
        with real_lock(path):
            yield
        order.append("unlock")

    monkeypatch.setattr(object_records, "_records_file_lock", lock)
    monkeypatch.setattr(object_records, "_parse_records_file",
                        lambda *a, **k: order.append("parse") or real_parse(*a, **k))
    assert get("snapshot", key, "collection=notes")[0] == 200
    assert order[0] == "parse" and "parse" not in order[order.index("lock"):]


def test_the_token_snapshot_carries_hashes_and_tombstones_and_no_secret(box):
    key = key_for(TOKENS)
    _first, raw1, _ = object_device_tokens.issue_token("den.example.net", "u1", base_dir=box)
    _second, raw2, _ = object_device_tokens.issue_token("den.example.net", "u1", base_dir=box)
    object_device_tokens.check_token(raw2, base_dir=box)  # writes last_used_at locally
    status, _, body = raw_request("/replication/snapshot", query_string=f"collection={TOKENS}",
                                  headers=bearer(key))
    snap = json.loads(body)
    assert status == 200 and snap["count"] == 2 and snap["seq"] == journal.head_seq(box)
    for secret in (raw1, raw2, raw1[4:], raw2[4:]):
        assert secret.encode() not in body
    assert b"last_used_at" not in body
    rows = snap["records"]
    assert [r["token_hash"] for r in rows] == sorted(r["token_hash"] for r in rows)
    assert {r["token_hash"] for r in rows} == {object_identity.hash_token(raw1),
                                               object_identity.hash_token(raw2)}
    assert sorted(bool(r["revoked_at"]) for r in rows) == [False, True]  # the tombstone is there
    for row in rows:
        assert set(row) <= set(snap["fields"]) and "seq" not in row
    # the documented token digest
    lines = "".join("\t".join(row[name] for name in ("token_hash", "name", "owner_user_id",
                                                     "created_at", "revoked_at")) + "\n"
                    for row in rows)
    digest = get("digest", key)[2]["collections"][TOKENS]
    assert digest["hash"] == hashlib.sha256(lines.encode()).hexdigest() and digest["count"] == 2


def replay_notes(box, through):
    rows = {}
    for _line, entry in journal.read_entries(box):
        if entry["seq"] > through or entry["stream"] != "notes" or entry["kind"] != "record":
            continue
        body = entry["body"]
        assert row_rev(rows.get(body["id"])) == body["before_rev"]
        if body["after"] is None:
            rows.pop(body["id"], None)
        else:
            rows[body["id"]] = body["after"]
    return rows


def test_a_snapshot_taken_during_concurrent_writes_is_exact_at_its_seq(box):
    """The claim a follower rests on: the rows of a snapshot are the
    collection after entry `seq` and before entry `seq + 1`, however many
    writers were mid-write. Replaying the journal up to `seq` must give
    exactly those rows, every time."""
    key = key_for("notes", "tasks")
    for index in range(20):
        write_note(box, f"seed{index}", "seed")
    stop = threading.Event()
    errors = []

    def writer(number):
        count = 0
        try:
            while not stop.is_set():
                count += 1
                record_id = f"w{number}-{count}"
                write_note(box, record_id, f"v{count}")
                object_records.update_collection_record(
                    "notes", record_id, {"title": f"v{count}b"}, base_dir=box)
                if count % 3 == 0:
                    object_records.delete_collection_record("notes", record_id, base_dir=box)
                write_task(box, f"t{number}-{count}")  # another stream moves the head too
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    snapshots = []
    try:
        for _ in range(25):
            status, _, snap = get("snapshot", key, "collection=notes")
            assert status == 200
            snapshots.append(snap)
    finally:
        stop.set()
        for thread in threads:
            thread.join()
    assert not errors
    assert len({snap["seq"] for snap in snapshots}) > 5, "the writers did not interleave"
    hashes = {entry["seq"]: journal.line_hash(line) for line, entry in journal.read_entries(box)}
    for snap in snapshots:
        expected = replay_notes(box, snap["seq"])
        assert {row["id"]: row_rev(row) for row in snap["records"]} == {
            record_id: row_rev(row) for record_id, row in expected.items()}, snap["seq"]
        assert snap["count"] == len(expected)
        assert snap["chain"] == hashes[snap["seq"]]


def test_a_snapshot_is_not_exact_without_the_records_lock(box, monkeypatch):
    """The test above can fail: with the lock taken away the same run shows
    snapshots that are not the collection at their seq."""
    import contextlib

    key = key_for("notes")
    real_lock = object_records._records_file_lock
    in_snapshot = threading.local()

    @contextlib.contextmanager
    def maybe_lock(path):
        if getattr(in_snapshot, "on", False):
            yield
        else:
            with real_lock(path):
                yield

    real_snapshot = object_records.replication_snapshot

    def unlocked_snapshot(*args, **kwargs):
        in_snapshot.on = True
        try:
            return real_snapshot(*args, **kwargs)
        finally:
            in_snapshot.on = False

    real_bounds = journal.bounds

    def slow_bounds(base_dir):
        result = real_bounds(base_dir)
        if getattr(in_snapshot, "on", False):
            threading.Event().wait(0.02)  # the window the lock closes
        return result

    monkeypatch.setattr(object_records, "_records_file_lock", maybe_lock)
    monkeypatch.setattr(object_records, "replication_snapshot", unlocked_snapshot)
    monkeypatch.setattr(journal, "bounds", slow_bounds)
    stop = threading.Event()

    def writer():
        count = 0
        while not stop.is_set():
            count += 1
            write_note(box, f"w{count}")

    thread = threading.Thread(target=writer)
    thread.start()
    wrong = 0
    try:
        for _ in range(15):
            snap = get("snapshot", key, "collection=notes")[2]
            expected = replay_notes(box, snap["seq"])
            wrong += {row["id"] for row in snap["records"]} != set(expected)
    finally:
        stop.set()
        thread.join()
    assert wrong > 0


def test_a_snapshot_settles_a_write_that_died_before_its_data(box):
    """An entry whose data never landed was never acknowledged. A snapshot
    must not hand out a seq that includes it without its compensation: the
    reader would later meet an undo for a row it was never given."""
    key = key_for("notes")
    write_note(box, "n1")
    ghost = {"id": "ghost", "title": "never written", "body": ""}
    journal.append(box, [("notes", journal.KIND_RECORD, journal.record_body(
        action="create", record_id="ghost", before=None, after=ghost,
        fields=["id", "title", "body"], change=None))])
    journal.forget()
    assert journal.head_seq(box) == 2
    status, _, snap = get("snapshot", key, "collection=notes")
    assert status == 200 and [r["id"] for r in snap["records"]] == ["n1"]
    assert snap["seq"] == 3  # the compensation is behind the snapshot, not ahead of it
    entries = [entry for _line, entry in journal.read_entries(box)]
    assert entries[2]["body"]["compensates"] == 2
    assert {r["id"]: row_rev(r) for r in snap["records"]} == {
        k: row_rev(v) for k, v in replay_notes(box, snap["seq"]).items()}


def test_a_snapshot_is_refused_while_the_file_matches_neither_side(box):
    key = key_for("notes")
    write_note(box, "n1", "as written")
    journal.append(box, [("notes", journal.KIND_RECORD, journal.record_body(
        action="update", record_id="n1",
        before={"id": "n1", "title": "something else", "body": ""},
        after={"id": "n1", "title": "another thing", "body": ""},
        fields=["id", "title", "body"], change=None))])
    journal.forget()
    status, _, payload = get("snapshot", key, "collection=notes")
    assert status == 503 and payload == {"status": "error", "error": "replication_unavailable"}
    # the digest still describes the file as it is
    assert get("digest", key, "collections=notes")[0] == 200


def test_a_damaged_journal_is_503_and_says_nothing_about_the_box(box):
    key = key_for("notes")
    write_note(box, "n1")
    write_note(box, "n2")
    segment = journal._segments(box)[0]
    lines = segment.read_bytes().splitlines(keepends=True)
    segment.write_bytes(lines[1] + lines[0])  # out of order
    for route, query in (("changes", "after=0&epoch=1"), ("status", ""),
                         ("snapshot", "collection=notes"), ("digest", "")):
        journal.forget()  # each as a process that has not read the journal yet
        status, _, raw = raw_request(f"/replication/{route}", query_string=query,
                                     headers=bearer(key))
        assert status == 503, route
        assert json.loads(raw) == {"status": "error", "error": "replication_unavailable"}
        assert str(box).encode() not in raw


# --- digest and status ------------------------------------------------------------------------------


def test_digest_gives_each_collection_its_hash_and_seq(box):
    key = key_for("notes", "tasks", TOKENS)
    write_note(box, "n1")
    write_task(box, "t1")
    object_device_tokens.issue_token("den.example.net", "u1", base_dir=box)
    status, _, payload = get("digest", key)
    assert status == 200 and not missing("replication_digest", payload)
    assert (payload["role"], payload["epoch"]) == ("primary", 1)
    assert sorted(payload["collections"]) == sorted(["notes", "tasks", TOKENS])
    for name, digest in payload["collections"].items():
        assert not missing("replication_digest_collection", digest)
        assert digest["seq"] == 3
        expected = journal.stream_digest(box, name)
        assert (digest["count"], digest["hash"]) == (expected["count"], expected["hash"])
        assert digest["schema_sha256"] == journal.schema_sha256(box, name)
    one = get("digest", key, "collections=tasks")[2]
    assert list(one["collections"]) == ["tasks"]
    assert get("digest", headers=auth_headers())[2]["collections"] == payload["collections"]
    assert get("digest", key, "collections=,")[0] == 400


def test_digest_changes_when_one_field_changes(box):
    key = key_for("notes")
    write_note(box, "n1", "a")
    before = get("digest", key)[2]["collections"]["notes"]
    object_records.update_collection_record("notes", "n1", {"title": "b"}, base_dir=box)
    after = get("digest", key)[2]["collections"]["notes"]
    assert after["hash"] != before["hash"] and after["seq"] == before["seq"] + 1
    assert after["schema_sha256"] == before["schema_sha256"]


def test_the_schema_fingerprint_changes_with_the_schema(box):
    key = key_for("notes")
    before = get("digest", key)[2]["collections"]["notes"]["schema_sha256"]
    changed = dict(NOTES, fields=NOTES["fields"] + [{"name": "extra", "type": "text"}])
    (box / "schemas" / "notes.json").write_text(json.dumps(changed))
    import object_schemas
    object_schemas._SCHEMA_CACHE.clear()
    after = get("digest", key)[2]["collections"]["notes"]["schema_sha256"]
    assert after != before and len(after) == 64


def test_status_on_a_primary(box):
    key = key_for("notes")
    write_note(box, "n1")
    write_note(box, "n2")
    status, _, payload = get("status", key)
    assert status == 200 and not missing("replication_status_primary", payload)
    assert set(payload) == set(http_api_contract.RESPONSE_FIELDS["replication_status_primary"])
    admin = get("status", headers=auth_headers())[2]
    assert set(admin) == set(http_api_contract.RESPONSE_FIELDS["replication_status_primary_admin"])
    assert admin["journal_bytes"] == sum(p.stat().st_size for p in journal._segments(box))
    assert "journal_bytes" not in payload  # the whole journal's size is not a key's to know
    assert (payload["role"], payload["epoch"], payload["epoch_started_after_seq"]) == ("primary", 1, 0)
    assert (payload["head_seq"], payload["oldest_seq"]) == (2, 1)
    journal.bump_epoch(box, "restore")
    payload = get("status", key)[2]
    assert (payload["epoch"], payload["epoch_started_after_seq"], payload["head_seq"]) == (2, 2, 3)


def test_a_key_that_can_read_nothing_here_learns_only_role_and_epoch(box):
    """A key whose collections this box does not replicate used to be told
    the journal's head, its oldest entry and its size."""
    key = key_for("plain", "not_here")
    for index in range(5):
        write_task(box, f"t{index}")
    status, _, payload = get("status", key)
    assert status == 200 and payload == {"status": "ok", "role": "primary", "epoch": 1}
    assert set(payload) == set(http_api_contract.RESPONSE_FIELDS["replication_status_bare"])
    state_path = journal.replication_dir(box) / journal.STATE_FILE
    state = json.loads(state_path.read_text())
    state.update(role="follower", primary="https://primary.example")
    state_path.write_text(json.dumps(state))
    journal.forget()
    assert get("status", key)[2] == {"status": "ok", "role": "follower", "epoch": 1}
    assert get("status", key_for("notes"))[2]["primary"] == "https://primary.example"


# --- a follower written from the contract -----------------------------------------------------------


class ContractFollower:
    """What docs/http-api-contract.md says a follower does, and nothing the
    server's modules know: seed from snapshots, pull pages, check the chain,
    apply by rev. It imports nothing from the server."""

    def __init__(self, key, collections):
        self.key, self.collections = key, collections
        self.tables = {}
        self.floors = {}
        self.cursor = None  # (epoch, seq, chain)
        self.reseeds = 0

    def _get(self, route, query=""):
        return get(route, self.key, query)

    def reseed(self):
        self.reseeds += 1
        snaps = {}
        for name in self.collections:
            status, _, snap = self._get("snapshot", f"collection={name}")
            assert status == 200, snap
            key_field = "token_hash" if name == TOKENS else "id"
            self.tables[name] = {row[key_field]: row for row in snap["records"]}
            self.floors[name] = snap["seq"]
            snaps[name] = snap
        lowest = min(snaps.values(), key=lambda snap: snap["seq"])
        self.cursor = (lowest["epoch"], lowest["seq"], lowest["chain"])

    def pull(self):
        if self.cursor is None:
            self.reseed()
        while True:
            epoch, seq, chain = self.cursor
            status, _, page = self._get("changes", f"after={seq}&epoch={epoch}&chain={chain}&limit=7")
            if status == 410:
                self.reseed()
                continue
            assert status == 200, page
            for entry in page["entries"]:
                if "skip" in entry:
                    assert entry["skip"][0] == seq + 1
                    seq, chain = entry["skip"][1], entry["hash"]
                else:
                    assert entry["seq"] == seq + 1 and entry["prev"] == chain
                    self.apply(entry)
                    seq, chain = entry["seq"], entry_hash(entry)
                self.cursor = (epoch, seq, chain)
            assert seq == page["last_seq"] and chain == page["chain"]
            if not page["has_more"]:
                return

    def apply(self, entry):
        stream, kind, body = entry["stream"], entry["kind"], entry["body"]
        if kind in ("epoch", "settled") or stream not in self.collections:
            return
        if entry["seq"] <= self.floors[stream]:
            return
        table = self.tables[stream]
        if kind == "record":
            have = row_rev(table.get(body["id"]))
            if have == body["after_rev"]:
                return
            assert have == body["before_rev"], ("diverged", entry["seq"])
            if body["after"] is None:
                table.pop(body["id"], None)
            else:
                table[body["id"]] = body["after"]
        elif kind == "prune":
            for record_id, before_rev in body["removed"]:
                if record_id in table:
                    assert row_rev(table[record_id]) == before_rev
                    del table[record_id]
        elif kind == "device_token":
            have = row_rev(table.get(body["token_hash"]))
            if have == body["after_rev"]:
                return
            assert have == body["before_rev"], ("diverged", entry["seq"])
            if body["row"] is None:
                table.pop(body["token_hash"], None)
            else:
                table[body["token_hash"]] = body["row"]
        else:
            raise AssertionError(f"undocumented kind {kind}")

    def digest(self, name):
        table = self.tables[name]
        if name == TOKENS:
            text = "".join(
                "\t".join(table[k].get(f, "") for f in ("token_hash", "name", "owner_user_id",
                                                        "created_at", "revoked_at")) + "\n"
                for k in sorted(table))
        else:
            text = "".join(f"{k}\t{row_rev(table[k])}\n" for k in sorted(table))
        return {"count": len(table), "hash": hashlib.sha256(text.encode()).hexdigest()}

    def agrees_with_the_primary(self):
        status, _, payload = self._get("digest", "collections=" + ",".join(self.collections))
        assert status == 200
        for name in self.collections:
            theirs = payload["collections"][name]
            assert self.cursor[1] >= theirs["seq"], "pull first"
            assert self.digest(name) == {"count": theirs["count"], "hash": theirs["hash"]}, name
        return True


def test_a_follower_written_from_the_contract_converges(box, monkeypatch):
    monkeypatch.setenv(journal.SEGMENT_BYTES_ENV, "2048")
    monkeypatch.setenv(journal.MAX_BYTES_ENV, "8192")
    follower = ContractFollower(key_for("notes", TOKENS), ["notes", TOKENS])
    write_note(box, "n0", "before the follower existed")
    object_device_tokens.issue_token("old.example.net", "u1", base_dir=box)
    follower.pull()
    assert follower.reseeds == 1 and follower.agrees_with_the_primary()

    # steady writes, an out-of-scope stream in between, tokens issued, rotated, revoked
    for index in range(12):
        write_note(box, f"n{index + 1}", f"title {index}")
        write_task(box, f"t{index}")
    object_records.update_collection_record("notes", "n3", {"title": "edited"}, base_dir=box)
    object_records.delete_collection_record("notes", "n4", base_dir=box)
    object_device_tokens.issue_token("den.example.net", "u1", base_dir=box)
    object_device_tokens.issue_token("den.example.net", "u1", base_dir=box)
    object_device_tokens.revoke_token("old.example.net", base_dir=box)
    follower.pull()
    assert follower.reseeds == 1 and follower.agrees_with_the_primary()
    assert follower.tables["notes"]["n3"]["title"] == "edited" and "n4" not in follower.tables["notes"]
    assert "tasks" not in follower.tables
    assert sum(1 for row in follower.tables[TOKENS].values() if not row["revoked_at"]) == 1

    # a half-done write on the primary, settled by the next reader
    journal.append(box, [("notes", journal.KIND_RECORD, journal.record_body(
        action="create", record_id="ghost", before=None,
        after={"id": "ghost", "title": "never written", "body": ""},
        fields=["id", "title", "body"], change=None))])
    journal.forget()
    write_note(box, "after-ghost")
    follower.pull()
    assert follower.agrees_with_the_primary() and "ghost" not in follower.tables["notes"]

    # fall behind past the bound: one 410, one reseed, converged
    for index in range(80):
        write_note(box, f"bulk{index}", body="x" * 150)
    journal.prune(box)
    assert journal.oldest_seq(box) > follower.cursor[1] + 1
    follower.pull()
    assert follower.reseeds == 2 and follower.agrees_with_the_primary()

    # a restore starts a new epoch: the old cursor is gone
    journal.bump_epoch(box, "restore")
    write_note(box, "after-restore")
    follower.pull()
    assert follower.reseeds == 3 and follower.cursor[0] == 2
    assert follower.agrees_with_the_primary()
