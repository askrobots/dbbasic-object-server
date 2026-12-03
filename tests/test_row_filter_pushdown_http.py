"""DBBASIC_ROW_FILTER_INDEX changes how fast a list is, and nothing else.

``tests/test_row_filter_pushdown.py`` proves the planner + index agree with
the engine on random data. This file is the other half: the flag wired into
the real server, the real records cache, and real writes.

  - HTTP equivalence. Every request below is made through the real ASGI
    app, in process, with the flag ``off`` and then ``on`` (and ``shadow``),
    and the WHOLE response is compared: status, records, their order,
    ``total``, ``count``, ``has_more``, ``revs``, redacted fields. Lists
    with limit / offset / sort / field filters, ``/api/search``, an
    anonymous visitor's public rows, the admin, a user with project grants
    and record shares, a role that sees everything, a ``store: extra``
    field in a row filter -- and all of it again after a create, an update
    and a delete, in classic and in append storage. The index is warm
    before each write, so a missed invalidation shows up as a stale list.
  - Shadow mode. A deliberately wrong planner must be LOGGED, must not
    change the response, and must not be able to flood the ops log.
  - The None / missing-column end-to-end cases from
    ``tests/test_permission_missing_column.py``, re-run with the flag on.
  - The index's lifecycle on the records cache entry, and its safety when
    threads fill it at once or a write lands mid-read.

A response that differs between ``off`` and ``on`` is never acceptable here:
where exact equivalence cannot be had, the request shape must fall back to
the full scan (see ``object_permissions.plan_row_filter``).
"""

from __future__ import annotations

import json
import threading

import pytest

import object_api_keys
import object_identity
import object_ops_log
import object_permissions as permissions
import object_records
import object_server
import test_permission_missing_column as missing_column
from test_object_server import TEST_ADMIN_TOKEN, request, save_permission_policy, write_records

MODES = ("off", "on", "shadow")

POLICY = {
    "access_mode": "role_based",
    "rules": [
        # A deny that depends on the row (owner principal + a row filter):
        # it never narrows the plan, but it must still hide a user's own
        # archived notes -- even ones another rule (public, a shared
        # project) would otherwise show them. (A filtered deny for a
        # non-owner principal behaves the same way: the collection-level
        # check skips it and the per-row check applies it --
        # tests/test_findings_access_control.py, filtered deny.)
        {"effect": "deny", "principal": "owner", "actions": ["read"], "collection": "notes",
         "row_filter": {"status": "archived"}, "reason": "your archived notes are put away"},
        {"effect": "allow", "principal": "registered", "actions": ["create", "read", "update", "delete"],
         "collection": "notes", "row_filter": {"owner_id": "$user_id"}, "reason": "own notes"},
        {"effect": "allow", "principal": "public", "actions": ["read"], "collection": "notes",
         "row_filter": {"is_public": "true"}, "denied_fields": ["owner_id"], "reason": "public notes"},
        {"effect": "allow", "principal": "registered", "actions": ["read"], "collection": "notes",
         "row_filter": {"project_id": "$accessible_projects"}, "reason": "notes in shared projects"},
        {"effect": "allow", "principal": "registered", "actions": ["create", "read", "update", "delete"],
         "collection": "tasks", "row_filter": {"owner_id": "$user_id"}, "reason": "own tasks"},
        {"effect": "allow", "principal": "registered", "actions": ["read"], "collection": "tasks",
         "row_filter": {"id": "$shared_records"}, "reason": "tasks shared with me"},
        {"effect": "allow", "principal": "role:manager", "actions": ["read"], "collection": "tasks",
         "reason": "managers see every task"},
        {"effect": "allow", "principal": "registered", "actions": ["read"], "collection": "projects",
         "row_filter": {"owner_id": "$user_id"}, "reason": "own projects"},
        {"effect": "allow", "principal": "registered", "actions": ["read"], "collection": "projects",
         "row_filter": {"id": "$accessible_projects"}, "reason": "projects shared with me"},
        {"effect": "allow", "principal": "registered", "actions": ["read"], "collection": "docs",
         "reason": "every signed-in user reads every doc"},
        {"effect": "allow", "principal": "registered", "actions": ["read"], "collection": "teams",
         "row_filter": {"team": "red"}, "reason": "the red team's rows (team is a store: extra field)"},
        {"effect": "allow", "principal": "registered", "actions": ["read"], "collection": "ranges",
         "row_filter": {"n": {"op": "gte", "value": "5"}}, "reason": "a range-only rule: not indexable"},
    ],
}

USERS = ("ann", "bob", "cat", "dan")


def _schema(data, name, fields, *, storage, search=None):
    payload = {"name": name, "fields": [{"name": "id"}, *fields]}
    if storage == "append":
        payload["storage"] = "append"
    if search:
        payload["search"] = {"fields": search}
    path = data / "schemas" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))


def _tsv(header, rows):
    return "\t".join(header) + "\n" + "".join("\t".join(row) + "\n" for row in rows)


@pytest.fixture(params=["classic", "append"])
def site(request, tmp_path, monkeypatch):
    """A small permissioned install: four users, notes / tasks / projects
    with owner, public, project-grant and record-share rules, one
    collection everyone reads whole, one filtered on a `store: extra`
    field, one with a range-only rule. Seeded as classic files; in the
    `append` variant the schemas say `storage: append`, so the first write
    to a collection converts its file and every later write appends."""
    storage = request.param
    data = tmp_path / "data"
    _schema(data, "notes", [
        {"name": "content"}, {"name": "project_id"},
        {"name": "is_public", "type": "boolean", "default": "false"},
        {"name": "status"}, {"name": "owner_id"},
        {"name": "internal", "permissions": {"edit": ["owner", "role:manager"], "default": "hidden"}},
    ], storage=storage, search=["content"])
    _schema(data, "tasks", [{"name": "title"}, {"name": "owner_id"}, {"name": "assigned_to"}],
            storage=storage, search=["title"])
    _schema(data, "projects", [{"name": "name"}, {"name": "owner_id"}], storage=storage, search=["name"])
    _schema(data, "docs", [{"name": "title"}, {"name": "owner_id"}], storage=storage, search=["title"])
    _schema(data, "teams", [{"name": "name"}, {"name": "team", "store": "extra"}], storage="classic")
    _schema(data, "ranges", [{"name": "n", "type": "integer"}], storage="classic")
    _schema(data, "project_access", [{"name": "project_id"}, {"name": "user_id"}, {"name": "permission"}],
            storage="classic")
    _schema(data, "record_shares", [{"name": "collection"}, {"name": "record_id"}, {"name": "user_id"},
                                    {"name": "permission"}], storage="classic")

    notes = []
    for i in range(60):
        owner = USERS[i % 3]                                  # dan owns nothing
        notes.append([
            f"n{i:02d}", f"note {i} flywheel" if i % 4 == 0 else f"note {i}",
            ("p-ann", "p-cat", "", "p-solo")[i % 4],
            "true" if i % 7 == 0 else "false",
            ("open", "done", "archived")[i % 5 % 3],
            owner if i % 11 else "",                          # a few ownerless rows
            f"secret {i}",
        ])
    write_records(data, "notes", _tsv(
        ["id", "content", "project_id", "is_public", "status", "owner_id", "internal"], notes))
    write_records(data, "tasks", _tsv(["id", "title", "owner_id", "assigned_to"], [
        [f"t{i:02d}", f"task {i} flywheel", USERS[i % 4], USERS[(i + 1) % 4]] for i in range(24)]))
    write_records(data, "projects", _tsv(["id", "name", "owner_id"], [
        ["p-ann", "Ann's flywheel project", "ann"], ["p-cat", "Cat's project", "cat"],
        ["p-solo", "Solo flywheel", "cat"], ["bob", "A project whose id is a user id", "ann"]]))
    write_records(data, "docs", _tsv(["id", "title", "owner_id"], [
        [f"d{i}", f"doc {i} flywheel", USERS[i % 4]] for i in range(12)]))
    write_records(data, "teams", _tsv(["id", "name", "extra"], [
        [f"m{i}", f"member {i}", json.dumps({"team": ("red", "blue")[i % 2]})] for i in range(8)]))
    write_records(data, "ranges", _tsv(["id", "n"], [[f"r{i}", str(i)] for i in range(10)]))
    write_records(data, "project_access", _tsv(["id", "project_id", "user_id", "permission"], [
        ["a1", "p-ann", "bob", "read"], ["a2", "p-cat", "bob", "write"], ["a3", "p-ann", "dan", "read"]]))
    write_records(data, "record_shares", _tsv(["id", "collection", "record_id", "user_id", "permission"], [
        ["s1", "tasks", "t00", "bob", "read"], ["s2", "tasks", "t05", "bob", "write"],
        ["s3", "tasks", "t02", "dan", "read"], ["s4", "notes", "t00", "bob", "read"]]))

    save_permission_policy(data, POLICY)
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data))
    monkeypatch.setenv(object_server.ADMIN_TOKEN_ENV, TEST_ADMIN_TOKEN)
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV, "true")
    monkeypatch.delenv(object_server.ROW_FILTER_INDEX_ENV, raising=False)

    headers = {"anonymous": [], "admin": [("authorization", f"Token {TEST_ADMIN_TOKEN}")]}
    for user in USERS:
        object_identity.create_user(
            {"user_id": user, "roles": ["manager"] if user == "cat" else []}, base_dir=data)
        _, token = object_api_keys.create_api_key(user, "test", base_dir=data)
        headers[user] = [("authorization", f"Bearer {token}"), ("content-type", "application/json")]
    return {"data": data, "headers": headers, "storage": storage}


@pytest.fixture(autouse=True)
def fresh_shadow_state(monkeypatch):
    """Shadow logging is throttled by module state; start every test clean."""
    monkeypatch.setattr(object_server, "_ROW_FILTER_SHADOW_LAST", {})
    monkeypatch.setattr(object_server, "_ROW_FILTER_SHADOW_LOGGED", 0)
    monkeypatch.setattr(object_server, "_ROW_FILTER_SHADOW_SUPPRESSED", 0)
    object_server._ROW_FILTER_INDEX_COUNTS.clear()


def in_mode(monkeypatch, mode, path, query="", headers=()):
    monkeypatch.setenv(object_server.ROW_FILTER_INDEX_ENV, mode)
    status, _, body = request(path, query_string=query, headers=list(headers))
    return status, body


def same_in_every_mode(monkeypatch, path, query="", headers=()):
    """The request with the flag off, on and shadow: all three must agree on
    everything. Returns the (status, body) they agree on."""
    off = in_mode(monkeypatch, "off", path, query, headers)
    for mode in MODES[1:]:
        got = in_mode(monkeypatch, mode, path, query, headers)
        assert got == off, f"{mode} differs from off for GET {path}?{query}"
    return off


LIST_QUERIES = [
    "", "limit=5", "limit=5&offset=3", "limit=1000", "limit=3&offset=1000", "limit=1&offset=0",
    "sort=content", "sort=-content&limit=4",
    "is_public=true", "is_public=1&limit=2", "status=open", "status.in=open,done&limit=7&offset=2",
    "status.ne=open", "project_id=p-ann&status=done", "owner_id=ann&limit=2&offset=1",
    "content=note%204", "id.in=n00,n07,n14,n21,nope",
    "limit=0", "offset=-1", "limit=abc", "nope=1", "status.like=x", "internal=secret%203",
]
COLLECTIONS = ("notes", "tasks", "projects", "docs", "teams", "ranges", "nowhere")
SEARCHES = ["q=flywheel", "q=flywheel&limit=3", "q=note", "q=project&collections=projects,notes", "q=zzz", ""]


AFTER_A_WRITE = ["limit=1000", "limit=5&offset=3", "is_public=true", "status.in=open,done&limit=7&offset=2"]


def every_read(monkeypatch, site, *, after_a_write=False):
    """Every list and search this file compares, for every subject. Returns
    {(who, path, query): (status, body)} so a caller can also assert what
    the agreed answer IS. `after_a_write` is the shorter set the write test
    repeats after each write (every subject and collection, fewer query
    shapes: the shapes do not interact with invalidation)."""
    seen = {}
    for who, headers in site["headers"].items():
        for collection in COLLECTIONS:
            queries = LIST_QUERIES if collection == "notes" else LIST_QUERIES[:6]
            if after_a_write:
                queries = AFTER_A_WRITE if collection == "notes" else AFTER_A_WRITE[:1]
            for query in queries:
                path = f"/collections/{collection}/records"
                seen[who, path, query] = same_in_every_mode(monkeypatch, path, query, headers)
        for query in SEARCHES[:1] if after_a_write else SEARCHES:
            seen[who, "/api/search", query] = same_in_every_mode(monkeypatch, "/api/search", query, headers)
    return seen


def ids(result):
    status, body = result
    assert status == 200, body
    return [record["id"] for record in body["records"]]


# --- HTTP equivalence -----------------------------------------------------------


def test_every_list_and_search_is_identical_with_the_flag_off_on_and_shadow(site, monkeypatch):
    """The core HTTP claim, and the control that the comparison means
    something: the agreed answers are the right ones (not, say, three empty
    lists), and with the flag on the index really was used."""
    seen = every_read(monkeypatch, site)
    notes = "/collections/notes/records"

    everything = ids(seen["admin", notes, "limit=1000"])
    assert everything == [f"n{i:02d}" for i in range(60)]
    archived = {f"n{i:02d}" for i in range(60) if i % 5 % 3 == 2}
    public = {f"n{i:02d}" for i in range(60) if i % 7 == 0}
    owned = lambda user: {f"n{i:02d}" for i in range(60) if USERS[i % 3] == user and i % 11}
    in_project = lambda *names: {f"n{i:02d}" for i in range(60) if ("p-ann", "p-cat", "", "p-solo")[i % 4] in names}

    def expect(visible, user=None):
        put_away = owned(user) & archived if user else set()
        return [note for note in everything if note in visible - put_away]

    assert ids(seen["anonymous", notes, "limit=1000"]) == expect(public)
    assert ids(seen["ann", notes, "limit=1000"]) == expect(public | owned("ann"), "ann")
    assert ids(seen["bob", notes, "limit=1000"]) == expect(
        public | owned("bob") | in_project("p-ann", "p-cat"), "bob")
    assert ids(seen["dan", notes, "limit=1000"]) == expect(public | in_project("p-ann"))
    assert owned("bob") & archived & (public | in_project("p-ann", "p-cat"))   # the deny really bites

    # pagination is over the VISIBLE rows, in file order
    status, page = seen["ann", notes, "limit=5&offset=3"]
    full = expect(public | owned("ann"), "ann")
    assert [r["id"] for r in page["records"]] == full[3:8]
    assert (page["total"], page["count"], page["has_more"]) == (len(full), 5, True)
    assert sorted(page["revs"]) == sorted(full[3:8])
    # redaction: a public row read through the public rule loses owner_id; a
    # schema-hidden field is gone for everyone but its owner and managers
    anonymous_rows = seen["anonymous", notes, "limit=1000"][1]["records"]
    assert all("owner_id" not in row and "internal" not in row for row in anonymous_rows)
    assert all("internal" in row for row in seen["ann", notes, "owner_id=ann&limit=2&offset=1"][1]["records"])

    # tasks: owner + record shares (bob), everything (cat, a manager), shares only (dan)
    assert ids(seen["bob", "/collections/tasks/records", "limit=1000"]) == sorted(
        {f"t{i:02d}" for i in range(24) if USERS[i % 4] == "bob"} | {"t00", "t05"})
    assert ids(seen["dan", "/collections/tasks/records", "limit=1000"]) == sorted(
        {f"t{i:02d}" for i in range(24) if USERS[i % 4] == "dan"} | {"t02"})
    assert len(ids(seen["cat", "/collections/tasks/records", "limit=1000"])) == 24
    assert ids(seen["bob", "/collections/projects/records", ""]) == ["p-ann", "p-cat"]
    assert ids(seen["dan", "/collections/teams/records", ""]) == ["m0", "m2", "m4", "m6"]
    assert ids(seen["dan", "/collections/ranges/records", ""]) == ["r5", "r6", "r7", "r8", "r9"]
    assert seen["anonymous", "/collections/docs/records", ""][0] == 403
    assert seen["ann", "/collections/nowhere/records", ""][0] in (403, 404)
    assert seen["ann", notes, "nope=1"][0] == 400 and seen["ann", notes, "limit=0"][0] == 400

    status, found = seen["bob", "/api/search", "q=flywheel"]
    assert status == 200 and set(found["results"]) == {"notes", "tasks", "projects", "docs"}
    assert {hit["id"] for hit in found["results"]["projects"]} == {"p-ann"}
    assert [hit["id"] for hit in seen["anonymous", "/api/search", "q=flywheel"][1]["results"]["notes"]] == [
        note for note in expect(public) if int(note[1:]) % 4 == 0]

    counts = object_server._ROW_FILTER_INDEX_COUNTS
    assert counts["narrowed"] > 100 and counts["all_rows"] > 0, counts
    assert counts["shadow_compared"] > 100 and counts["shadow_differences"] == 0, counts
    assert object_ops_log.read_events(base_dir=site["data"], kind=object_ops_log.ROW_FILTER_SHADOW) == []


def test_lists_and_searches_stay_identical_after_a_create_an_update_and_a_delete(site, monkeypatch):
    """Index invalidation, through the real write path, in classic and in
    append storage. Every round reads everything in all three modes (which
    warms the index), then writes; a stale index would serve the previous
    round's rows to the `on` request while `off` served the truth."""
    ann, bob = site["headers"]["ann"], site["headers"]["bob"]
    notes = "/collections/notes/records"
    monkeypatch.setenv(object_server.ROW_FILTER_INDEX_ENV, "on")
    before = every_read(monkeypatch, site, after_a_write=True)

    def write(method, path, payload=None, headers=ann):
        monkeypatch.setenv(object_server.ROW_FILTER_INDEX_ENV, "on")
        status, _, body = request(
            path, method=method, body=json.dumps(payload).encode() if payload is not None else b"",
            headers=headers)
        assert status in (200, 201), body
        return body

    created = write("POST", notes, {"content": "a new flywheel note", "owner_id": "ann", "status": "open"})
    new_id = created["record"]["id"]
    after_create = every_read(monkeypatch, site, after_a_write=True)
    assert ids(after_create["ann", notes, "limit=1000"]) == ids(before["ann", notes, "limit=1000"]) + [new_id]
    assert new_id not in ids(after_create["bob", notes, "limit=1000"])

    # an update that moves rows between buckets: one becomes public, one changes project
    write("PUT", f"{notes}/{new_id}", {"is_public": "true"})
    write("PUT", f"{notes}/n01", {"project_id": "p-cat"}, headers=bob)        # bob owns n01
    after_update = every_read(monkeypatch, site, after_a_write=True)
    assert new_id in ids(after_update["anonymous", notes, "limit=1000"])
    assert new_id in ids(after_update["dan", notes, "limit=1000"])
    assert "n01" in ids(after_update["bob", notes, "limit=1000"])

    # a delete shifts the position of every later row
    write("DELETE", f"{notes}/n03")                                           # ann's, near the front
    write("DELETE", f"{notes}/{new_id}")
    after_delete = every_read(monkeypatch, site, after_a_write=True)
    survivors = ids(after_delete["admin", notes, "limit=1000"])
    assert survivors == [f"n{i:02d}" for i in range(60) if i != 3]
    assert "n03" not in ids(after_delete["ann", notes, "limit=1000"])
    assert ids(after_delete["ann", notes, "limit=1000"]) == [
        note for note in ids(after_update["ann", notes, "limit=1000"]) if note not in ("n03", new_id)]

    # a second process writing behind this one's cache (no cache refresh at all)
    path = site["data"] / "collections" / "tasks" / "records.tsv"
    header = path.read_text().split("\n", 1)[0].split("\t")
    row = {"_op": "put", "id": "t-oob", "title": "out of band flywheel", "owner_id": "dan", "assigned_to": ""}
    with path.open("a") as handle:
        handle.write("\t".join(row.get(column, "") for column in header) + "\n")
    after_oob = every_read(monkeypatch, site, after_a_write=True)
    assert "t-oob" in ids(after_oob["dan", "/collections/tasks/records", "limit=1000"])
    assert "t-oob" not in ids(after_oob["ann", "/collections/tasks/records", "limit=1000"])

    # the fixture's storage mode really is what the notes file is in by now
    notes_file = (site["data"] / "collections" / "notes" / "records.tsv").read_text()
    assert notes_file.startswith("_op\t") == (site["storage"] == "append")


def test_with_the_flag_on_the_engine_is_asked_about_the_candidates_not_the_collection(site, monkeypatch):
    """What the flag is for, pinned as a count instead of a timing. ann sees
    a fraction of the 60 notes: off, the row filter asks the engine about
    all 60; on, only about the rows the plan found."""
    calls = []
    real = permissions.check_permission
    redacting = []  # non-empty while the list redacts: those calls are not the row filter's
    real_redact = object_server._redact_records_for_permission

    def counting(*args, **kwargs):
        if kwargs.get("record") is not None:
            calls.append(None if redacting else kwargs["record"]["id"])
        return real(*args, **kwargs)

    def redact(*args, **kwargs):
        redacting.append(True)
        try:
            return real_redact(*args, **kwargs)
        finally:
            redacting.pop()

    monkeypatch.setattr(permissions, "check_permission", counting)
    monkeypatch.setattr(object_server, "_redact_records_for_permission", redact)
    headers = site["headers"]["ann"]

    status, off = in_mode(monkeypatch, "off", "/collections/notes/records", "limit=1000", headers)
    off_calls, calls[:] = len(calls), []
    status, on = in_mode(monkeypatch, "on", "/collections/notes/records", "limit=1000", headers)
    filter_calls = [call for call in calls if call is not None]

    assert on == off and status == 200
    visible = len(on["records"])
    assert off_calls == 60 + visible                 # the row filter on every row + redaction of the visible
    assert visible <= len(filter_calls) < 40         # candidates: a superset of the visible, well short of 60
    assert len(calls) - len(filter_calls) == visible  # redaction is unchanged


@pytest.mark.parametrize("who", ["cat", "admin"])
def test_a_subject_who_sees_everything_is_not_narrowed(site, monkeypatch, who):
    """An admin, and a role with an unfiltered allow rule: the plan is "all
    rows" and the read is exactly the old one."""
    status, body = in_mode(monkeypatch, "on", "/collections/tasks/records", "limit=1000", site["headers"][who])

    assert status == 200 and body["total"] == 24
    assert object_server._ROW_FILTER_INDEX_COUNTS["narrowed"] == 0
    assert object_server._ROW_FILTER_INDEX_COUNTS["all_rows"] == 1


def test_an_unknown_operator_in_the_policy_is_the_same_500_in_every_mode(site, monkeypatch):
    """The engine raises when a row reaches the bad condition; the list
    turns that into a 500. With the index on the same rows must reach it."""
    broken = json.loads(json.dumps(POLICY))
    broken["rules"].append({
        "effect": "allow", "principal": "registered", "actions": ["read"], "collection": "notes",
        "row_filter": {"status": {"op": "like", "value": "o%"}}, "reason": "an operator the engine does not know"})
    object_server.object_permission_store.policy_path(site["data"]).write_text(json.dumps(broken))

    status, body = same_in_every_mode(monkeypatch, "/collections/notes/records", "", site["headers"]["dan"])

    assert status == 500 and "Unknown filter operator" in body["error"]


@pytest.mark.parametrize("value, mode", [
    (None, "off"), ("", "off"), ("off", "off"), ("0", "off"), ("false", "off"), ("maybe", "off"),
    ("on", "on"), ("ON", "on"), (" true ", "on"), ("1", "on"), ("shadow", "shadow"), ("Shadow", "shadow"),
])
def test_the_flag_defaults_to_off_and_anything_unrecognised_is_off(monkeypatch, value, mode):
    if value is None:
        monkeypatch.delenv(object_server.ROW_FILTER_INDEX_ENV, raising=False)
    else:
        monkeypatch.setenv(object_server.ROW_FILTER_INDEX_ENV, value)

    assert object_server._row_filter_index_mode() == mode


def test_with_the_flag_off_the_planner_and_the_index_are_never_touched(site, monkeypatch):
    """Default OFF has to mean the old code path, not "the new one, hoping
    it agrees"."""
    def forbidden(*args, **kwargs):
        raise AssertionError("the row-filter index was used with the flag off")

    monkeypatch.setattr(permissions, "plan_row_filter", forbidden)
    monkeypatch.setattr(object_records, "read_collection_records_for_plan", forbidden)
    monkeypatch.setattr(object_records, "read_collection_records_and_candidates", forbidden)
    monkeypatch.delenv(object_server.ROW_FILTER_INDEX_ENV, raising=False)

    status, _, body = request("/collections/notes/records", headers=site["headers"]["ann"])
    search_status, _, _ = request("/api/search", query_string="q=flywheel", headers=site["headers"]["ann"])

    assert status == 200 and body["total"] > 0 and search_status == 200
    cached = object_records._RECORDS_CACHE[
        str((site["data"] / "collections" / "notes" / "records.tsv").resolve())]
    assert cached.field_index == {}


# --- shadow mode ----------------------------------------------------------------


def sabotage(monkeypatch, groups=()):
    """A planner that claims `groups` are all the rows anyone can see."""
    monkeypatch.setattr(
        permissions, "plan_row_filter",
        lambda *args, **kwargs: permissions.RowFilterPlan(groups, "sabotaged"),
    )


def shadow_events(site):
    return object_ops_log.read_events(base_dir=site["data"], kind=object_ops_log.ROW_FILTER_SHADOW)


def test_shadow_mode_logs_a_wrong_planner_and_still_serves_the_full_scan(site, monkeypatch, capsys):
    """The reason shadow exists. The planner here hides every row. `on`
    would serve an empty list (which is also the proof that a planner bug
    hides and never reveals); `shadow` must serve what `off` serves and
    leave one ops-log row saying exactly what the index would have lost."""
    headers = site["headers"]["ann"]
    truth = in_mode(monkeypatch, "off", "/collections/notes/records", "limit=1000", headers)
    sabotage(monkeypatch)

    hidden = in_mode(monkeypatch, "on", "/collections/notes/records", "limit=1000", headers)
    shadowed = in_mode(monkeypatch, "shadow", "/collections/notes/records", "limit=1000", headers)

    assert hidden[1]["records"] == [] and hidden[1]["total"] == 0
    assert shadowed == truth and truth[1]["total"] > 10
    events = shadow_events(site)
    assert len(events) == 1
    event = events[0]
    assert event["event"] == "difference" and event["collection"] == "notes" and event["user_id"] == "ann"
    assert event["plan"] == "sabotaged"
    assert event["full_scan_count"] == truth[1]["total"] and event["index_count"] == 0
    assert event["missing_from_index_count"] == truth[1]["total"]
    assert event["missing_from_index"] == [r["id"] for r in truth[1]["records"]][:object_server.ROW_FILTER_SHADOW_MAX_IDS]
    assert "only_in_index" not in event
    # ids and counts only: no record content reaches the operator log
    assert "flywheel" not in json.dumps(event) and "secret" not in json.dumps(event)
    assert "disagreed with the full scan" in capsys.readouterr().err


def test_shadow_mode_logs_a_partially_wrong_planner_through_search_too(site, monkeypatch):
    """A subtler bug than "hides everything": the planner forgets every rule
    but ownership. /api/search has its own call site; it must shadow too."""
    headers = site["headers"]["bob"]
    truth = in_mode(monkeypatch, "off", "/api/search", "q=note&collections=notes&limit=100", headers)
    sabotage(monkeypatch, ((((("owner_id", frozenset({"bob"})),),),)))

    shadowed = in_mode(monkeypatch, "shadow", "/api/search", "q=note&collections=notes&limit=100", headers)

    assert shadowed == truth
    (event,) = shadow_events(site)
    assert event["collection"] == "notes" and 0 < event["index_count"] < event["full_scan_count"]
    assert event["missing_from_index_count"] == event["full_scan_count"] - event["index_count"]


def test_shadow_mode_survives_a_planner_that_raises(site, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("planner exploded")

    headers = site["headers"]["ann"]
    truth = in_mode(monkeypatch, "off", "/collections/notes/records", "", headers)
    monkeypatch.setattr(permissions, "plan_row_filter", boom)

    shadowed = in_mode(monkeypatch, "shadow", "/collections/notes/records", "", headers)

    assert shadowed == truth
    (event,) = shadow_events(site)
    assert event["event"] == "error" and "planner exploded" in event["error"]


def test_shadow_mode_cannot_flood_the_ops_log(site, monkeypatch):
    """AGENTS.md: unbounded logs are a repeated production incident, and the
    login lockout reads this same capped file. A planner that is wrong on
    EVERY request writes one row per collection per interval, and stops
    for good at the per-process cap; the rest is counted, not written."""
    headers = site["headers"]["ann"]
    sabotage(monkeypatch)
    monkeypatch.setenv(object_server.ROW_FILTER_INDEX_ENV, "shadow")

    for _ in range(25):
        request("/collections/notes/records", headers=headers)
        request("/collections/tasks/records", headers=headers)
    assert sorted(event["collection"] for event in shadow_events(site)) == ["notes", "tasks"]
    assert object_server._ROW_FILTER_INDEX_COUNTS["shadow_differences"] == 50
    assert object_server._ROW_FILTER_INDEX_COUNTS["shadow_suppressed"] == 48

    # once the interval has passed, the next row says how many it stood for
    monkeypatch.setattr(object_server, "ROW_FILTER_SHADOW_MIN_INTERVAL_SECONDS", 0.0)
    request("/collections/notes/records", headers=headers)
    assert shadow_events(site)[0]["suppressed_before"] == 48

    # the lifetime cap
    monkeypatch.setattr(object_server, "ROW_FILTER_SHADOW_MAX_EVENTS", 5)
    for _ in range(40):
        request("/collections/notes/records", headers=headers)
    events = shadow_events(site)
    assert len(events) == 5
    assert "further differences are counted but not logged" in events[0]["note"]
    assert object_server._ROW_FILTER_INDEX_COUNTS["shadow_differences"] == 91


def test_shadow_rows_live_in_the_capped_ops_log_and_are_readable_through_admin_ops(site):
    """The shadow kind lives in the existing ops log (one bounded file, one
    reader, /admin/ops and the MCP tool), not in a file of its own."""
    assert object_ops_log.ROW_FILTER_SHADOW in object_ops_log.VALID_KINDS
    object_ops_log.append_event(object_ops_log.AUTH, {"event": "login_failed", "identifier": "x"},
                                base_dir=site["data"])
    for i in range(12):
        object_ops_log.append_event(object_ops_log.ROW_FILTER_SHADOW, {"collection": f"c{i}"},
                                    base_dir=site["data"], max_rows=10)

    lines = object_ops_log.events_path(site["data"]).read_text().splitlines()

    assert len(lines) == 10
    status, _, body = request("/admin/ops", query_string="kind=row_filter_shadow&limit=3",
                              headers=site["headers"]["admin"])
    assert status == 200 and [event["collection"] for event in body["events"]] == ["c11", "c10", "c9"]


# --- the None / missing-column end-to-end cases, with the index on ---------------

MISSING_COLUMN_CASES = [
    "test_signed_in_user_with_no_account_reaches_no_invoice_when_the_file_has_no_account_column",
    "test_anonymous_visitor_reaches_no_draft_when_the_file_has_no_owner_column",
    "test_the_same_files_with_the_column_present_but_empty_were_always_refused",
    "test_an_account_member_still_reaches_exactly_their_accounts_invoices",
]


@pytest.mark.parametrize("mode", ["on", "shadow"])
@pytest.mark.parametrize("case", MISSING_COLUMN_CASES)
def test_missing_column_cases_hold_with_the_index(case, mode, tmp_path, monkeypatch):
    """A row filter never matches a field the record does not have -- the
    fail-closed fix -- must be just as true when the rows are found through
    an index that has no bucket for "no such field". These are the
    end-to-end tests of tests/test_permission_missing_column.py, verbatim,
    with the flag on (and in shadow, where they must also log nothing)."""
    monkeypatch.setenv(object_server.ROW_FILTER_INDEX_ENV, mode)

    getattr(missing_column, case)(tmp_path, monkeypatch)

    counts = object_server._ROW_FILTER_INDEX_COUNTS
    assert counts["narrowed"] + counts["shadow_compared"] > 0, counts
    assert counts["shadow_differences"] == 0
    assert set(MISSING_COLUMN_CASES) == {
        name for name in dir(missing_column)
        if name.startswith("test_") and "tmp_path" in getattr(missing_column, name).__code__.co_varnames
    }, "tests/test_permission_missing_column.py gained or lost an end-to-end case: update this list"


# --- the index on the records cache entry -----------------------------------------

OWNED_BY = lambda user: (((("owner_id", frozenset({user})),),),)      # one group, one option, one lookup


def cache_entry(data, collection):
    path = object_records.collection_records_file(collection, base_dir=data)
    return object_records._RECORDS_CACHE[str(path.resolve())]


def narrowed_ids(data, collection, groups):
    rows, narrowed = object_records.read_collection_records_for_plan(collection, groups, base_dir=data)
    return [row["id"] for row in rows], narrowed


def all_owned(data, collection, user):
    return [row["id"] for row in object_records.read_collection_records(collection, base_dir=data)
            if row.get("owner_id") == user]


def test_the_index_is_built_lazily_only_for_the_fields_asked_for_and_kept_until_a_write(site):
    data = site["data"]
    object_records.read_collection_records("notes", base_dir=data)
    entry = cache_entry(data, "notes")
    assert entry.field_index == {}                                   # reading builds nothing

    found, narrowed = narrowed_ids(data, "notes", OWNED_BY("ann"))

    assert narrowed and found == all_owned(data, "notes", "ann") and len(found) > 5
    assert set(entry.field_index) == {"owner_id"}                    # not user_id, not is_public, not id
    buckets = entry.field_index["owner_id"]
    narrowed_ids(data, "notes", OWNED_BY("bob"))
    assert cache_entry(data, "notes") is entry and entry.field_index["owner_id"] is buckets   # reused


def test_every_kind_of_write_replaces_the_entry_and_with_it_the_index(site):
    """No invalidation code exists to get wrong: the index is an attribute
    of the cache entry, and every write installs a new entry. This pins
    that for create / update / delete in the fixture's storage mode
    (append mode takes the incremental cache paths, which REUSE id_index
    on an update -- the field index must not be reused with it)."""
    data = site["data"]
    seen = []

    def check(label):
        for user in ("ann", "bob", "nobody"):
            found, narrowed = narrowed_ids(data, "notes", OWNED_BY(user))
            assert narrowed and found == all_owned(data, "notes", user), (label, user)
        entry = cache_entry(data, "notes")
        assert all(entry is not earlier for earlier in seen), f"{label}: the cache entry was not replaced"
        seen.append(entry)

    check("before any write")
    created = object_records.create_collection_record(
        "notes", {"content": "x", "owner_id": "ann"}, base_dir=data, actor="ann")
    check("after create")
    object_records.update_collection_record("notes", "n05", {"owner_id": "ann"}, base_dir=data, actor="x")
    check("after an update that moves a row to another bucket")
    object_records.update_collection_record("notes", created["id"], {"content": "y"}, base_dir=data, actor="x")
    check("after an update that moves nothing")
    object_records.delete_collection_record("notes", "n00", base_dir=data, actor="x")
    check("after a delete, which shifts every later position")
    if site["storage"] == "append":
        object_records.compact_collection("notes", base_dir=data)
        check("after compaction")


def test_an_append_from_another_process_is_seen_through_the_incremental_cache_fold(tmp_path):
    data = tmp_path / "data"
    _schema(data, "log", [{"name": "owner_id"}], storage="append")
    for owner in ("ann", "bob", "ann"):
        object_records.create_collection_record("log", {"owner_id": owner}, base_dir=data, actor=owner)
    before, narrowed = narrowed_ids(data, "log", OWNED_BY("ann"))
    assert narrowed and len(before) == 2
    folds = object_records._INCREMENTAL_CACHE_FOLDS

    path = object_records.collection_records_file("log", base_dir=data)
    with path.open("a") as handle:
        handle.write("put\toob\tann\n")

    after, narrowed = narrowed_ids(data, "log", OWNED_BY("ann"))
    assert narrowed and after == before + ["oob"]
    assert object_records._INCREMENTAL_CACHE_FOLDS == folds + 1


def test_a_collection_too_large_for_the_records_cache_is_not_indexed(site, monkeypatch):
    """Over DBBASIC_RECORDS_CACHE_MAX_ROWS there is no cache entry to hang
    an index on, so the read is every row -- and the HTTP answer is still
    the same as with the flag off."""
    data = site["data"]
    monkeypatch.setenv(object_records.RECORDS_CACHE_MAX_ROWS_ENV, "10")
    object_records._RECORDS_CACHE.clear()

    rows, narrowed = object_records.read_collection_records_for_plan("notes", OWNED_BY("ann"), base_dir=data)

    assert not narrowed and len(rows) == 60
    assert rows == object_records.read_collection_records("notes", base_dir=data)
    same_in_every_mode(monkeypatch, "/collections/notes/records", "limit=1000", site["headers"]["bob"])
    assert object_server._ROW_FILTER_INDEX_COUNTS["narrowed"] == 0


def test_a_store_extra_field_is_never_indexed(site):
    """The value of a `store: extra` field lives in the JSON `extra` column
    and is surfaced onto the row on the way out. An index over the cached
    column would look for a `team` column that does not exist and hide
    every row (the prototype measured exactly that), so the field is
    refused and the read falls back."""
    data = site["data"]
    by_team = (((("team", frozenset({"red"})),),),)
    team_or_name = (((("team", frozenset({"red"})),), (("name", frozenset({"member 3"})),)),)

    rows, narrowed = object_records.read_collection_records_for_plan("teams", by_team, base_dir=data)
    assert not narrowed and len(rows) == 8 and rows[0]["team"] == "red"
    assert "team" not in cache_entry(data, "teams").field_index

    # one indexable option in the same rule is enough to narrow on that instead
    rows, narrowed = object_records.read_collection_records_for_plan("teams", team_or_name, base_dir=data)
    assert narrowed and [(row["id"], row["team"]) for row in rows] == [("m3", "blue")]


def test_id_lookups_reuse_id_index_only_when_ids_are_unique_and_present(tmp_path):
    """`{"id": "$shared_records"}` is a lookup on the one field the cache
    already indexes. id_index is reused for it (no second copy of the
    largest index a collection can have) -- but id_index keeps only the
    FIRST row of a duplicated id and skips blank ids, so a hand-edited file
    with duplicates gets real buckets instead, or the second row would
    silently vanish from a list it was on with the flag off."""
    data = tmp_path / "data"
    by_id = (((("id", frozenset({"a", "c", "nope", ""})),),),)
    write_records(data, "clean", "id\tname\na\tone\nb\ttwo\nc\tthree\n")
    write_records(data, "dupes", "id\tname\na\tone\nb\ttwo\na\tagain\n\tblank\nc\tthree\n")

    rows, narrowed = object_records.read_collection_records_for_plan("clean", by_id, base_dir=data)
    assert narrowed and [row["name"] for row in rows] == ["one", "three"]
    assert "id" not in cache_entry(data, "clean").field_index

    rows, narrowed = object_records.read_collection_records_for_plan("dupes", by_id, base_dir=data)
    assert narrowed and [row["name"] for row in rows] == ["one", "again", "blank", "three"]
    assert "id" in cache_entry(data, "dupes").field_index


def test_a_column_the_file_does_not_have_matches_nothing_and_an_empty_cell_is_a_value(tmp_path):
    data = tmp_path / "data"
    write_records(data, "things", "id\towner_id\na\tann\nb\t\nc\tann\n")

    assert narrowed_ids(data, "things", (((("account_id", frozenset({"acme", ""})),),),)) == ([], True)
    assert narrowed_ids(data, "things", OWNED_BY("")) == (["b"], True)
    assert narrowed_ids(data, "things", OWNED_BY("ann")) == (["a", "c"], True)
    assert narrowed_ids(data, "things", ()) == ([], True)
    assert narrowed_ids(data, "things", None) == (["a", "b", "c"], False)


def test_narrowed_rows_are_copies_in_file_order_and_match_the_full_read(site):
    data = site["data"]
    groups = (
        ((("owner_id", frozenset({"bob"})),),),
        ((("is_public", frozenset({"true"})),),),
        ((("project_id", frozenset({"p-cat", "p-ann"})),),),
    )
    everything = object_records.read_collection_records("notes", base_dir=data)
    want = [row for row in everything
            if row["owner_id"] == "bob" or row["is_public"] == "true" or row["project_id"] in ("p-cat", "p-ann")]

    rows, narrowed = object_records.read_collection_records_for_plan("notes", groups, base_dir=data)
    full, positions = object_records.read_collection_records_and_candidates("notes", groups, base_dir=data)

    assert narrowed and rows == want and 10 < len(rows) < 60
    assert full == everything and [full[position] for position in positions] == want
    rows[0]["content"] = "mutated by the caller"
    assert object_records.read_collection_records("notes", base_dir=data) == everything


def test_the_plan_reader_raises_what_the_plain_reader_raises(tmp_path):
    data = tmp_path / "data"
    write_records(data, "broken", "id\tname\na\tone\textra-cell\n")

    for collection, error in (("nowhere", LookupError), ("Bad Name", ValueError), ("broken", ValueError)):
        with pytest.raises(error) as plain:
            object_records.read_collection_records(collection, base_dir=data)
        for reader in (object_records.read_collection_records_for_plan,
                       object_records.read_collection_records_and_candidates):
            with pytest.raises(type(plain.value)) as planned:
                reader(collection, OWNED_BY("ann"), base_dir=data)
            assert str(planned.value) == str(plain.value)


# --- concurrency ----------------------------------------------------------------


def test_threads_that_hit_a_cold_index_together_build_it_once_and_all_get_the_right_rows(site, monkeypatch):
    """The server can run code in threads. The lazy fill installs a field's
    buckets with one assignment (a reader sees them whole or not at all)
    and serializes the build, so N simultaneous first readers cost one
    build, not N."""
    data = site["data"]
    want = {user: all_owned(data, "notes", user) for user in USERS}
    builds = []
    real_build = object_records._build_field_buckets
    monkeypatch.setattr(object_records, "_build_field_buckets",
                        lambda records, field: builds.append(field) or real_build(records, field))
    object_records._RECORDS_CACHE.clear()
    object_records.read_collection_records("notes", base_dir=data)        # warm rows, cold index
    barrier = threading.Barrier(16)
    results, errors = [], []

    def reader(number):
        user = USERS[number % 4]
        try:
            barrier.wait(timeout=10)
            for _ in range(20):
                results.append((user, narrowed_ids(data, "notes", OWNED_BY(user))))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=reader, args=(number,)) for number in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors and len(results) == 320
    assert all(found == (want[user], True) for user, found in results)
    assert builds == ["owner_id"]


def test_a_write_that_lands_mid_read_never_pairs_one_entrys_index_with_anothers_rows(site, monkeypatch):
    """The rows + index snapshot. A write is forced to land after the reader
    took its records list and before it asks for the index: the first row
    is deleted, so every position in the NEW entry's index is off by one
    against the list the reader holds. The reader must notice the entry
    is no longer its own and read every row of ITS snapshot (the engine
    then filters them) -- not apply the new positions to the old list.

    Checked both ways: the same interleaving through a lookup that skips
    the identity check returns the wrong rows, so this test can fail."""
    data = site["data"]
    before_rows = object_records.read_collection_records("notes", base_dir=data)
    narrowed_ids(data, "notes", OWNED_BY("ann"))                          # the index is warm
    real_extra = object_records._extra_field_names
    fired = []

    def write_in_the_gap(collection, **kwargs):
        if collection == "notes" and not fired:
            fired.append(True)
            object_records.delete_collection_record("notes", "n00", base_dir=data, actor="x")
        return real_extra(collection, **kwargs)

    monkeypatch.setattr(object_records, "_extra_field_names", write_in_the_gap)

    rows, narrowed = object_records.read_collection_records_for_plan("notes", OWNED_BY("ann"), base_dir=data)

    assert fired and not narrowed
    assert rows == before_rows                                            # the reader's own snapshot, whole
    after, narrowed = narrowed_ids(data, "notes", OWNED_BY("ann"))        # the next read is narrowed again
    assert narrowed and after == all_owned(data, "notes", "ann") and "n00" not in after

    # ...and the control: an index looked up by collection instead of by entry identity
    def by_name(path, records, id_index, extra_names):
        entry = object_records._RECORDS_CACHE[str(path.resolve())]
        return lambda field: entry.field_index.setdefault(
            field, object_records._build_field_buckets(entry[2], field))

    fired_again = []

    def delete_first_row(collection, **kwargs):
        if collection == "notes" and not fired_again:
            fired_again.append(True)
            object_records.delete_collection_record("notes", "n01", base_dir=data, actor="x")
        return real_extra(collection, **kwargs)

    snapshot = object_records.read_collection_records("notes", base_dir=data)
    monkeypatch.setattr(object_records, "_field_index_lookup", by_name)
    monkeypatch.setattr(object_records, "_extra_field_names", delete_first_row)
    wrong, _ = object_records.read_collection_records_for_plan("notes", OWNED_BY("ann"), base_dir=data)
    assert fired_again and snapshot[0]["id"] == "n01"
    assert [row["id"] for row in wrong] != [row["id"] for row in snapshot if row["owner_id"] == "ann"]
    assert any(row["owner_id"] != "ann" for row in wrong)                # positions from another entry


def test_readers_stay_exact_while_a_writer_keeps_shifting_row_positions(tmp_path):
    """Stress version of the test above, with real threads: a writer deletes
    rows from the FRONT of the file (shifting every position) and appends
    new ones, while readers list one user's rows through the index. That
    user's rows never change, so every single read must return exactly
    them -- a mispaired index returns a neighbour's row or drops one."""
    data = tmp_path / "data"
    filler = [f"w{i:03d}\tw\n" for i in range(150)]
    mine = [f"m{i:03d}\tme\n" for i in range(40)]
    write_records(data, "busy", "id\towner_id\n" + "".join(filler[:100] + mine[:20] + filler[100:] + mine[20:]))
    want = [f"m{i:03d}" for i in range(40)]
    stop = threading.Event()
    errors, reads = [], [0]

    def writer():
        try:
            for i in range(60):
                object_records.delete_collection_record("busy", f"w{i:03d}", base_dir=data, actor="w")
                object_records.create_collection_record("busy", {"id": f"x{i:03d}", "owner_id": "w"},
                                                        base_dir=data, actor="w")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            stop.set()

    def reader():
        try:
            while not stop.is_set():
                rows, _narrowed = object_records.read_collection_records_for_plan(
                    "busy", OWNED_BY("me"), base_dir=data)
                found = [row["id"] for row in rows if row["owner_id"] == "me"]
                if found != want:
                    errors.append(AssertionError(f"a read returned {len(found)} of 40 rows: {found[:5]}..."))
                    stop.set()
                reads[0] += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
            stop.set()

    threads = [threading.Thread(target=writer)] + [threading.Thread(target=reader) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)

    assert not errors, errors[:3]
    assert reads[0] > 20
