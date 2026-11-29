#!/usr/bin/env python3
"""Drive one scripted session through the real ASGI app and record every response.

Not a test: tests/test_platform_differential.py runs this twice, once against
the platform modules of a baseline commit and once against the working tree,
and compares the two recordings. It only uses surfaces both trees have: the
HTTP API, `object_packages.install_package`, the identity file writers, and
plain file writes into the data and objects directories.

The session is built to catch a cache that goes stale. Every change to what is
on disk (a schema, the policy, an object file, a records file, a package) is
made the instant after the requests that would have warmed a cache, with no
sleep, both through the API and by writing the file directly as an operator or
another process would, and the same probe requests are then repeated. The
baseline tree re-reads everything on every request, so it is the oracle.

usage: differential_driver.py --tree DIR --packages DIR --work DIR --out FILE
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

USERS = 6
ADMIN = "admin-t"
CORE = ["app-views", "app-projects", "app-notes", "app-orders", "app-invoices", "app-payments",
        "app-contacts", "app-tasks", "app-timers", "app-catalog", "app-shipping"]
LATE_PACKAGE = "hello-world"


_URANDOM = {"key": b"", "n": 0}


def deterministic_urandom() -> None:
    """Generated ids and tokens come out the same in both runs.

    Each request draws from its own stream (reseed_urandom, keyed by the
    request's label and how many times that label was issued before), so a
    request that one tree answers differently -- drawing more or fewer bytes,
    or making the driver issue a follow-up request the other run does not --
    cannot shift the ids and correlation ids of every request after it. An
    intended difference then shows up where it is, not everywhere."""
    import random

    state = _URANDOM

    def urandom(size: int) -> bytes:
        out = b""
        while len(out) < size:
            state["n"] += 1
            out += hashlib.sha256(b"differential-%s%d" % (state["key"], state["n"])).digest()
        return out[:size]

    os.urandom = urandom
    random._urandom = urandom


def reseed_urandom(key: str) -> None:
    _URANDOM["key"] = hashlib.sha256(key.encode()).hexdigest().encode() + b"-"
    _URANDOM["n"] = 0


def configure_env(work: Path, packages: Path) -> None:
    os.environ.update(
        DBBASIC_DATA_DIR=str(work / "data"),
        DBBASIC_OBJECTS_DIR=str(work / "objects"),
        DBBASIC_PACKAGES_DIR=str(packages),
        DBBASIC_ADMIN_TOKEN=ADMIN,
        DBBASIC_ENABLE_PERMISSION_ENFORCEMENT="true",
        DBBASIC_ALLOW_UNREADY_PERMISSION_ENFORCEMENT="true",
        DBBASIC_ENABLE_PERMISSION_AUDIT="true",
        DBBASIC_MAX_CONCURRENT_REQUESTS="0",
        DBBASIC_MAX_CONCURRENT_EXECUTIONS="0",
        DBBASIC_ENABLE_SITE_ROUTES="true",
        DBBASIC_ENABLE_EVENT_HANDLERS="true",
        DBBASIC_ENABLE_RECORD_EVENTS="true",
        DBBASIC_ENABLE_REALTIME="true",
        DBBASIC_ENABLE_SOURCE_WRITES="true",
        DBBASIC_ENABLE_PACKAGE_INSTALLS="true",
        DBBASIC_COOKIE_SECURE="false",
    )
    for name in ("DBBASIC_RATE_LIMIT_REQUESTS", "DBBASIC_OBJECT_TIMEOUT_SECONDS", "DBBASIC_OVERRIDES_DIR",
                 "DBBASIC_PRIVATE_PACKAGES_DIR"):
        os.environ.pop(name, None)


def package_order(root: Path, which: str) -> list[str]:
    deps: dict[str, list] = {}
    for manifest in sorted(root.glob("*/dbbasic-package.json")):
        payload = json.loads(manifest.read_text())
        deps[payload["id"]] = list(payload.get("dependencies") or [])
    want = CORE if which == "core" else [p for p in deps if p not in ("admin-write-probe", LATE_PACKAGE)]
    order: list[str] = []
    seen: set[str] = set()

    def visit(name) -> None:
        name = name["id"] if isinstance(name, dict) else name
        if name in seen or name not in deps:
            return
        seen.add(name)
        for dep in deps[name]:
            visit(dep)
        order.append(name)

    for name in want:
        visit(name)
    return order


def append_rows(work: Path, collection: str, rows: list[dict]) -> None:
    path = work / "data" / "collections" / collection / "records.tsv"
    if not path.exists():
        return
    header = path.read_text().split("\n", 1)[0].split("\t")
    with open(path, "a") as handle:
        for row in rows:
            handle.write("\t".join(str(row.get(name, "")) for name in header) + "\n")


def seed(work: Path, packages: Path, which: str) -> list[str]:
    import object_identity as oi
    import object_packages

    (work / "objects").mkdir(parents=True, exist_ok=True)
    for name in package_order(packages, which):
        object_packages.install_package(name, root=packages, base_dir=work / "data",
                                        object_roots=[work / "objects"])

    now = datetime.now(timezone.utc).replace(microsecond=0)
    stamp = oi._format_timestamp(now)
    expires = oi._format_timestamp(now + timedelta(days=30))
    users, sessions, tokens = [], [], []
    for i in range(USERS):
        uid = f"u{i}"
        users.append(oi.IdentityUser(user_id=uid, account_id=None, email=f"{uid}@example.test",
                                     display_name=f"User {i}", status="active", roles=(), subscriptions=(),
                                     created_at=stamp, updated_at=stamp))
        token = f"tok-{i}"
        sessions.append(oi.IdentitySession(session_id=oi._new_session_id(), token_hash=oi.hash_token(token),
                                           user_id=uid, account_id=None, roles=(), subscriptions=(), label="",
                                           created_at=stamp, expires_at=expires))
        tokens.append(token)
    oi._write_users(oi.users_path(work / "data"), users)
    oi._write_sessions(oi.sessions_path(work / "data"), sessions)

    rng = range(USERS)
    append_rows(work, "projects", [dict(id=f"p{i}_{p}", name=f"Project {i}.{p}", description="seed", status="active",
                                        owner_id=f"u{i}") for i in rng for p in range(2)])
    append_rows(work, "project_access", [dict(id=f"a{i}_{g}", project_id=f"p{(i + 1 + g) % USERS}_0", user_id=f"u{i}",
                                              permission="read", granted_by=f"u{(i + 1 + g) % USERS}")
                                         for i in rng for g in range(2)])
    append_rows(work, "notes", [dict(id=f"n{i}_{n}", content=f"note {n} of user {i}, some realistic length text",
                                     project_id=f"p{i}_0", is_public="true" if (i == 0 and n < 3) else "false",
                                     owner_id=f"u{i}") for i in rng for n in range(10)])
    append_rows(work, "orders", [dict(id=f"o{i}_{o}", doc_type="sale", number=f"SO-{i}-{o}", customer_name=f"Customer {i}",
                                      currency="USD", status="draft", subtotal_cents="3000", tax_cents="0",
                                      total_cents="3000", fulfillment_source="stock", fulfillment_method="shipping",
                                      owner_id=f"u{i}", created_at="2026-01-01T00:00:00") for i in rng for o in range(2)])
    append_rows(work, "order_lines", [dict(id=f"ol{i}_{o}_{n}", order_id=f"o{i}_{o}", description=f"line {n}", quantity="1",
                                           unit_price_cents="1000", line_total_cents="1000", line_tax_cents="0",
                                           owner_id=f"u{i}", created_at="2026-01-01T00:00:00")
                                      for i in rng for o in range(2) for n in range(3)])
    append_rows(work, "invoices", [dict(id=f"inv{i}", doc_type="invoice", number=f"INV-{i}", customer_name=f"Customer {i}",
                                        currency="USD", status="draft", subtotal_cents="2000", tax_cents="0",
                                        total_cents="2000", owner_id=f"u{i}", created_at="2026-01-01T00:00:00") for i in rng])
    append_rows(work, "invoice_lines", [dict(id=f"il{i}_{n}", invoice_id=f"inv{i}", description=f"iline {n}", quantity="1",
                                             unit_price_cents="1000", line_total_cents="1000", line_tax_cents="0",
                                             owner_id=f"u{i}", created_at="2026-01-01T00:00:00")
                                        for i in rng for n in range(2)])
    append_rows(work, "contacts", [dict(id=f"c{i}_{c}", first_name=f"First{c}", last_name=f"Last{i}",
                                        full_name=f"First{c} Last{i}", email=f"c{i}_{c}@example.test", project_id=f"p{i}_0",
                                        lead_status="warm", owner_id=f"u{i}", created_at="2026-01-01T00:00:00")
                                   for i in rng for c in range(3)])
    append_rows(work, "tasks", [dict(id=f"t{i}_{t}", title=f"Task {t} of user {i}", description="seed", task_type="STANDARD",
                                     project_id=f"p{i}_0", status="open", urgency="normal", assigned_to=f"u{i}",
                                     owner_id=f"u{i}", created_at="2026-01-01T00:00:00") for i in rng for t in range(3)])
    return tokens


class Session:
    def __init__(self, tokens: list[str]):
        import object_server

        self.app = object_server.app
        self.tokens = tokens
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.log: list[list] = []
        self.issued: dict[str, int] = {}

    def call(self, label: str, method: str, path: str, *, query: str = "", body=None, user: int | None = 0,
             token: str | None = None, accept: str = "application/json", host: str = "bench.test",
             headers: list | None = None):
        hdrs = [(b"accept", accept.encode()), (b"host", host.encode())]
        if token is None and user is not None:
            token = self.tokens[user % len(self.tokens)]
        if token:
            hdrs.append((b"authorization", f"Bearer {token}".encode()))
        raw = b""
        if body is not None:
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            hdrs.append((b"content-type", b"application/json"))
        hdrs += headers or []
        scope = {"type": "http", "method": method, "path": path, "query_string": query.encode(), "headers": hdrs,
                 "client": ("127.0.0.1", 1), "scheme": "http", "http_version": "1.1"}
        sent: list[dict] = []
        state = {"done": False}

        async def receive():
            if state["done"]:
                return {"type": "http.disconnect"}
            state["done"] = True
            return {"type": "http.request", "body": raw, "more_body": False}

        async def send(message):
            sent.append(message)

        full_label = f"{label} :: {method} {path}{'?' + query if query else ''}"
        self.issued[full_label] = self.issued.get(full_label, 0) + 1
        reseed_urandom(f"{full_label}#{self.issued[full_label]}")
        try:
            self.loop.run_until_complete(self.app(scope, receive, send))
        except Exception as exc:  # noqa: BLE001 -- an escaped exception is an outcome to compare, too
            self.log.append([full_label, -1, [], f"{type(exc).__name__}: {exc}"])
            return -1, {}, b""
        status = sent[0]["status"]
        out_headers = sorted((k.decode("latin-1").lower(), v.decode("latin-1")) for k, v in sent[0].get("headers", []))
        data = b"".join(m.get("body", b"") for m in sent[1:])
        self.log.append([full_label, status, out_headers, data.decode("latin-1")])
        return status, dict(out_headers), data

    def admin(self, label: str, method: str, path: str, **kw):
        return self.call(label, method, path, user=None, token=ADMIN, **kw)


def discard_refused_probe(content: str) -> None:
    """A probe note whose create was answered as refused must not be there.
    Trees before the fix for "a write lands but is reported refused when an
    unrelated schema file does not parse" (bug report 2026-11-29 11:07) wrote
    it anyway at m06, and the driver, seeing no 201, never deleted it: one
    step's intended difference became a different notes list in every step
    after it. Removed through storage, not over HTTP, so neither recording
    gains a request; when nothing landed (every refusal on a fixed tree)
    there is nothing to remove."""
    import object_records

    data = Path(os.environ["DBBASIC_DATA_DIR"])
    for row in object_records.read_collection_records("notes", base_dir=data):
        if row.get("content") == content:
            try:
                object_records.delete_collection_record("notes", row["id"], base_dir=data,
                                                        actor="differential")
            except Exception:  # noqa: BLE001 -- that bug raises again after this delete lands
                pass


def probes(s: Session, tag: str) -> None:
    """The requests whose answers depend on schemas, the policy, object files and records files."""
    c = lambda name, *a, **k: s.call(f"{tag}/{name}", *a, **k)  # noqa: E731
    c("list", "GET", "/collections/notes/records", query="limit=20", user=1)
    c("get", "GET", "/collections/notes/records/n1_3", user=1)
    c("get-foreign", "GET", "/collections/notes/records/n2_3", user=1)
    c("anon-rows", "GET", "/collections/notes/records", query="limit=20", user=None)
    status, _, data = c("create", "POST", "/collections/notes/records",
                        body={"content": f"probe {tag}", "project_id": "p1_0", "owner_id": "u1"}, user=1)
    if status == 201:
        rid = json.loads(data)["record"]["id"]
        c("update", "PUT", f"/collections/notes/records/{rid}", body={"content": f"probe {tag} edited"}, user=1)
        c("delete", "DELETE", f"/collections/notes/records/{rid}", user=1)
    else:
        discard_refused_probe(f"probe {tag}")
    c("orderline-create", "POST", "/collections/order_lines/records",
      body={"order_id": "o1_0", "owner_id": "u1", "description": tag, "quantity": 2, "unit_price_cents": 500}, user=1)
    c("order-after", "GET", "/collections/orders/records/o1_0", user=1)
    c("page", "GET", "/notes", user=1, accept="text/html")
    c("page-anon", "GET", "/notes", user=None, accept="text/html")
    c("asset-style", "GET", "/style", user=1, accept="*/*")
    c("asset-list", "GET", "/list", user=None, accept="*/*")
    c("search", "GET", "/api/search", query="q=note", user=1)
    c("schema-meta-notes", "GET", "/api/schema/notes", user=1)
    for name in ("site_hosts", "site_routes", "site", "action", "brandnew", "ghost_coll", "loose_coll",
                 "scratch_things", "record_shares", "nope_nothing"):
        c(f"schema-meta-{name}", "GET", f"/api/schema/{name}", user=1)
        s.admin(f"{tag}/schema-admin-{name}", "GET", f"/schemas/{name}")
    c("rows-ghost", "GET", "/collections/ghost_coll/records", user=1)
    c("rows-loose", "GET", "/collections/loose_coll/records", user=1)
    s.admin(f"{tag}/rows-loose-admin", "GET", "/collections/loose_coll/records")
    c("rows-scratch", "GET", "/collections/scratch_things/records", user=1)
    s.admin(f"{tag}/schemas", "GET", "/schemas")
    s.admin(f"{tag}/collections", "GET", "/collections")
    s.admin(f"{tag}/collection-notes", "GET", "/collections/notes")
    s.admin(f"{tag}/collection-site", "GET", "/collections/site")
    s.admin(f"{tag}/objects", "GET", "/objects")
    s.admin(f"{tag}/policy", "GET", "/permissions/policy")
    s.admin(f"{tag}/permissions-status", "GET", "/permissions/status")
    c("identity", "GET", "/identity", user=1)
    c("nav", "GET", "/objects/action_nav_entries", user=1)
    c("views", "GET", "/collections/views/records", query="limit=200", user=1)
    for path in ("/hello_diff", "/api_made", "/hello", "/no-such-page", "/orders/o1_0"):
        c(f"site{path}", "GET", path, user=1, accept="text/html")
        c(f"site-anon{path}", "GET", path, user=None, accept="text/html")
    c("site-other-host", "GET", "/", user=None, accept="text/html", host="other.test")
    c("object-hello-diff", "GET", "/objects/site_hello_diff", user=1)
    c("object-brandnew", "GET", "/objects/brandnew_thing", user=None)
    c("object-hello-world", "GET", "/objects/hello_world", user=1)
    s.admin(f"{tag}/object-hello-world-admin", "GET", "/objects/hello_world")
    s.admin(f"{tag}/permissions-audit", "GET", "/permissions/audit", query="limit=5")
    s.admin(f"{tag}/permissions-audit-denied", "GET", "/permissions/audit", query="limit=3&allowed=false")


def base_requests(s: Session) -> None:
    """What the request profiler issues, for several users, plus error paths."""
    c = s.call
    c("health", "GET", "/health", user=None)
    for u in (0, 3):
        c(f"u{u} list", "GET", "/collections/notes/records", query="limit=20", user=u)
        c(f"u{u} list-500", "GET", "/collections/notes/records", query="limit=500", user=u)
        c(f"u{u} projects", "GET", "/collections/projects/records", query="limit=500", user=u)
        c(f"u{u} get", "GET", f"/collections/notes/records/n{u}_4", user=u)
        c(f"u{u} view-record", "GET", "/collections/views/records/view_notes", user=u)
        c(f"u{u} views", "GET", "/collections/views/records", query="limit=200", user=u)
        c(f"u{u} entities", "GET", "/collections/entities/records", query="limit=200", user=u)
        c(f"u{u} notifications", "GET", "/collections/notifications/records", query="limit=50", user=u)
        c(f"u{u} prefs", "GET", "/prefs", user=u)
        c(f"u{u} nav", "GET", "/objects/action_nav_entries", user=u)
        c(f"u{u} page", "GET", "/notes", user=u, accept="text/html")
        c(f"u{u} search", "GET", "/api/search", query="q=note", user=u)
        for asset in ("style", "markdown", "list", "form", "detail", "thread", "attachments", "share", "nav"):
            c(f"u{u} asset", "GET", f"/{asset}", user=u, accept="*/*")
    c("anon rows", "GET", "/collections/notes/records", query="limit=20", user=None)
    c("anon page", "GET", "/notes", user=None, accept="text/html")
    c("schema meta", "GET", "/api/schema/notes", user=2)

    lifecycles = [
        ("notes", lambda u: {"content": "bench note", "project_id": f"p{u}_0", "owner_id": f"u{u}"},
         {"content": "bench note edited"}),
        ("order_lines", lambda u: {"order_id": f"o{u}_1", "owner_id": f"u{u}", "description": "bench", "quantity": 2,
                                   "unit_price_cents": 500}, {"quantity": 3}),
        ("payments", lambda u: {"invoice_id": f"inv{u}", "owner_id": f"u{u}", "amount_cents": 1,
                                "received_on": "2026-01-02", "method": "cash"}, {"amount_cents": 2}),
        ("contacts", lambda u: {"first_name": "Ann", "last_name": "Bench", "owner_id": f"u{u}"},
         {"last_name": "Edited"}),
    ]
    for coll, make, change in lifecycles:
        for u in (2, 4):
            status, _, data = c(f"u{u} create", "POST", f"/collections/{coll}/records", body=make(u), user=u)
            if status != 201:
                continue
            rid = json.loads(data)["record"]["id"]
            c(f"u{u} get-created", "GET", f"/collections/{coll}/records/{rid}", user=u)
            c(f"u{u} update", "PUT", f"/collections/{coll}/records/{rid}", body=change, user=u)
            c("other user update", "PUT", f"/collections/{coll}/records/{rid}", body=change, user=u + 1)
            c("anon delete", "DELETE", f"/collections/{coll}/records/{rid}", user=None)
            c(f"u{u} changes", "GET", f"/collections/{coll}/records/{rid}/changes", user=u)
            c(f"u{u} delete", "DELETE", f"/collections/{coll}/records/{rid}", user=u)
            c(f"u{u} get-deleted", "GET", f"/collections/{coll}/records/{rid}", user=u)
        c("order after lines", "GET", "/collections/orders/records/o2_1", user=2)
        c("invoice after payments", "GET", "/collections/invoices/records/inv2", user=2)

    # error paths
    c("err unknown collection", "GET", "/collections/no_such_thing/records", user=1)
    c("err unknown collection write", "POST", "/collections/no_such_thing/records", body={"a": 1}, user=1)
    c("err bad collection name", "GET", "/collections/bad!name/records", user=1)
    c("err bad record id", "GET", "/collections/notes/records/..%2Fx", user=1)
    c("err missing record", "GET", "/collections/notes/records/zzz", user=1)
    c("err foreign record", "GET", "/collections/notes/records/n5_1", user=1)
    c("err foreign update", "PUT", "/collections/notes/records/n5_1", body={"content": "x"}, user=1)
    c("err foreign delete", "DELETE", "/collections/notes/records/n5_1", user=1)
    c("err bad json", "POST", "/collections/notes/records", body=b"{not json", user=1)
    c("err no owner", "POST", "/collections/notes/records", body={"content": "no owner"}, user=1)
    c("err unknown field", "POST", "/collections/notes/records", body={"content": "x", "owner_id": "u1", "zz": 1}, user=1)
    c("err negative payment", "POST", "/collections/payments/records",
      body={"invoice_id": "inv1", "owner_id": "u1", "amount_cents": -5, "received_on": "2026-01-02", "method": "cash"}, user=1)
    c("err bad token", "GET", "/collections/notes/records", token="not-a-session", user=None)
    c("err method", "PATCH", "/collections/notes/records", user=1)
    c("err schema meta bad name", "GET", "/api/schema/bad!name", user=1)
    c("err schema admin as user", "GET", "/schemas/notes", user=1)
    c("err schemas anon", "GET", "/schemas", user=None)
    c("err collections as user", "GET", "/collections", user=1)
    c("err policy as user", "GET", "/permissions/policy", user=1)
    c("err unknown object", "GET", "/objects/no_such_object", user=1)
    c("err bad object id", "GET", "/objects/bad!id", user=1)
    c("err search empty", "GET", "/api/search", query="q=", user=1)
    c("err search anon", "GET", "/api/search", query="q=note", user=None)
    c("err unknown route", "GET", "/definitely/not/a/route", user=1)
    c("err site post", "POST", "/no-such-page", body={"a": 1}, user=1)
    c("err changes foreign", "GET", "/collections/notes/records/n5_1/changes", user=1)
    c("err collection changes", "GET", "/collections/notes/changes", user=1)


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def mutations(s: Session, work: Path) -> None:
    data, objects = work / "data", work / "objects"
    probes(s, "m00 start")

    # --- rules for the names the later steps create, added to the policy file by hand ----------------
    policy_file = data / "permissions" / "policy.json"
    stored = json.loads(policy_file.read_text())
    stored["rules"] += [
        {"effect": "allow", "principal": "public", "actions": ["execute"], "object_id": object_id,
         "reason": "differential"}
        for object_id in ("site_hello_diff", "site_api_made", "brandnew_thing")
    ] + [
        {"effect": "allow", "principal": "registered", "actions": ["read", "create", "update", "delete"],
         "collection": collection, "reason": "differential"}
        for collection in ("loose_coll", "scratch_things")
    ]
    policy_file.write_text(json.dumps(stored, indent=2, sort_keys=True) + "\n")
    probes(s, "m00b rules added by hand")

    # --- schema, through the API ------------------------------------------------------------
    _, _, raw = s.admin("m01 read schema", "GET", "/schemas/notes")
    schema = json.loads(raw)["schema"]
    edited = dict(schema)
    edited["fields"] = list(schema["fields"]) + [{"name": "diff_flag", "type": "text"}]
    s.admin("m01 put schema", "PUT", "/schemas/notes", body={"schema": edited})
    s.call("m01 create with new field", "POST", "/collections/notes/records",
           body={"content": "has flag", "owner_id": "u1", "diff_flag": "yes"}, user=1)
    probes(s, "m01 schema via api")

    # --- schema, by hand: same size, same instant -----------------------------------------------
    path = data / "schemas" / "notes.json"
    text = path.read_text()
    assert "diff_flag" in text
    path.write_text(text.replace("diff_flag", "diff_flug"))
    s.call("m02 create with old field", "POST", "/collections/notes/records",
           body={"content": "old flag", "owner_id": "u1", "diff_flag": "yes"}, user=1)
    s.call("m02 create with renamed field", "POST", "/collections/notes/records",
           body={"content": "new flag", "owner_id": "u1", "diff_flug": "yes"}, user=1)
    probes(s, "m02 schema by hand")
    path.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n")
    probes(s, "m03 schema restored by hand")

    # --- a schema file appears, gains a rollup onto notes, is broken, then disappears ---------------
    scratch = data / "schemas" / "scratch_things.json"
    write_text(scratch, json.dumps({"fields": [{"name": "id"}, {"name": "title"}, {"name": "owner_id"}]}))
    probes(s, "m04 new schema file")
    write_text(scratch, json.dumps({"fields": [
        {"name": "id"}, {"name": "title"}, {"name": "owner_id"},
        {"name": "note_count", "type": "computed",
         "rollup": {"collection": "notes", "fk_field": "project_id", "op": "count"}}]}))
    s.admin("m05 scratch row", "POST", "/collections/scratch_things/records", body={"id": "p1_0", "title": "t", "owner_id": "u1"})
    s.call("m05 note that the new rollup must count", "POST", "/collections/notes/records",
           body={"content": "counted", "project_id": "p1_0", "owner_id": "u1"}, user=1)
    s.admin("m05 scratch row counted", "GET", "/collections/scratch_things/records/p1_0")
    probes(s, "m05 schema gains rollup")
    s.admin("m05 scratch row after", "GET", "/collections/scratch_things/records/p1_0")
    write_text(scratch, "{ this is not json")
    probes(s, "m06 schema file broken")
    scratch.unlink()
    probes(s, "m07 schema file removed")
    shutil.rmtree(data / "collections" / "scratch_things", ignore_errors=True)
    probes(s, "m08 scratch records removed")

    # --- policy, through the API ---------------------------------------------------------------
    _, _, raw = s.admin("m09 read policy", "GET", "/permissions/policy")
    policy = json.loads(raw)["policy"]
    denied = dict(policy)
    denied["rules"] = [{"effect": "deny", "principal": "registered", "actions": ["read", "create"],
                        "collection": "notes", "reason": "differential"}] + list(policy["rules"])
    s.admin("m09 put policy", "PUT", "/permissions/policy", body={"policy": denied})
    probes(s, "m09 policy deny via api")
    s.admin("m10 put policy back", "PUT", "/permissions/policy", body={"policy": policy})
    probes(s, "m10 policy restored via api")

    # --- policy, by hand: deny, then a rule naming a collection nothing else knows, then broken ----
    original_text = policy_file.read_text()
    policy_file.write_text(json.dumps(denied, indent=2, sort_keys=True) + "\n")
    probes(s, "m11 policy deny by hand")
    ghost = dict(policy)
    ghost["rules"] = list(policy["rules"]) + [{"effect": "allow", "principal": "registered", "actions": ["read"],
                                              "collection": "ghost_coll", "reason": "differential"}]
    policy_file.write_text(json.dumps(ghost, indent=2, sort_keys=True) + "\n")
    probes(s, "m12 policy names ghost collection")
    policy_file.write_text("{ broken")
    probes(s, "m13 policy file broken")
    policy_file.write_text(original_text)
    probes(s, "m14 policy restored by hand")
    policy_file.unlink()
    probes(s, "m15 policy file removed")
    policy_file.write_text(original_text)
    probes(s, "m16 policy file back")

    # --- object files, by hand and through the API -------------------------------------------------
    page = ("def GET(request):\n"
            "    return {'status': 'ok', 'said': 'hello %s'}\n")
    write_text(objects / "site" / "hello_diff.py", page % "one")
    probes(s, "m17 object file created by hand")
    write_text(objects / "site" / "hello_diff.py", page % "two")
    probes(s, "m18 object file edited by hand")
    (objects / "site" / "hello_diff.py").unlink()
    probes(s, "m19 object file deleted by hand")
    write_text(objects / "brandnew" / "thing.py", page % "new category")
    s.call("m20 new category object", "GET", "/objects/brandnew_thing", user=1)
    probes(s, "m20 object in a new directory")
    shutil.rmtree(objects / "brandnew")
    s.call("m21 new category object gone", "GET", "/objects/brandnew_thing", user=1)
    probes(s, "m21 new directory removed")
    s.admin("m22 create object via api", "POST", "/objects", body={"object_id": "site_api_made", "code": page % "api"})
    probes(s, "m22 object created via api")
    s.admin("m23 update object via api", "PUT", "/objects/site_api_made", body={"code": page % "api v2"},
            query="source=true")
    probes(s, "m23 object updated via api")
    (objects / "site" / "api_made.py").unlink()
    probes(s, "m24 api object deleted by hand")

    # --- a records file for a collection with no schema, and site_hosts ---------------------------
    write_text(data / "collections" / "loose_coll" / "records.tsv", "id\ttitle\towner_id\nl1\tone\tu1\n")
    probes(s, "m25 loose records file")
    write_text(data / "collections" / "site_hosts" / "records.tsv",
               "id\thost\tprefix\thome_object\nh1\tother.test\tsite\tsite_view_render\n")
    probes(s, "m26 site_hosts records")
    shutil.rmtree(data / "collections" / "site_hosts")
    shutil.rmtree(data / "collections" / "loose_coll")
    probes(s, "m27 loose and site_hosts removed")

    # --- a package installed through the API, then taken out by hand -------------------------------
    before = {p for p in objects.rglob("*.py")}
    s.admin("m28 install package", "POST", f"/packages/{LATE_PACKAGE}/install", body={})
    s.admin("m28 package status", "GET", f"/packages/{LATE_PACKAGE}")
    probes(s, "m28 package installed via api")
    for added in sorted({p for p in objects.rglob("*.py")} - before):
        added.unlink()
    probes(s, "m29 package objects removed by hand")

    # --- identity: a grant, a share and a session that change between requests ---------------------
    s.call("m30 foreign project note before grant", "GET", "/collections/notes/records/n4_2", user=1)
    append_rows(work, "project_access", [dict(id="a_diff", project_id="p4_0", user_id="u1", permission="read",
                                              granted_by="u4")])
    s.call("m30 foreign project note after grant", "GET", "/collections/notes/records/n4_2", user=1)
    s.call("m30 list after grant", "GET", "/collections/notes/records", query="limit=500", user=1)
    access = data / "collections" / "project_access" / "records.tsv"
    access.write_text("".join(line for line in access.read_text().splitlines(True) if not line.startswith("a_diff\t")))
    s.call("m31 foreign project note after revoke", "GET", "/collections/notes/records/n4_2", user=1)
    s.call("m31 list after revoke", "GET", "/collections/notes/records", query="limit=500", user=1)

    # a project created and deleted through the API: ownership must follow at once
    status, _, raw = s.call("m31b create project", "POST", "/collections/projects/records",
                            body={"name": "Differential", "status": "active", "owner_id": "u1"}, user=1)
    if status == 201:
        pid = json.loads(raw)["record"]["id"]
        s.call("m31b note in the new project", "POST", "/collections/notes/records",
               body={"content": "in new project", "project_id": pid, "owner_id": "u1"}, user=1)
        s.call("m31b other user note in the new project", "POST", "/collections/notes/records",
               body={"content": "not mine", "project_id": pid, "owner_id": "u2"}, user=2)
        s.call("m31b share the new project", "POST", "/collections/project_access/records",
               body={"project_id": pid, "user_id": "u2", "permission": "write", "granted_by": "u1"}, user=1)
        s.call("m31b other user note after the share", "POST", "/collections/notes/records",
               body={"content": "shared in", "project_id": pid, "owner_id": "u2"}, user=2)
        s.call("m31b other user list after the share", "GET", "/collections/notes/records", query="limit=500", user=2)
        s.call("m31b delete project", "DELETE", f"/collections/projects/records/{pid}", user=1)
        s.call("m31b note in the deleted project", "POST", "/collections/notes/records",
               body={"content": "orphan", "project_id": pid, "owner_id": "u1"}, user=1)
        s.call("m31b list after the delete", "GET", "/collections/notes/records", query="limit=500", user=1)

    # a record share written by hand, then removed
    shares = data / "collections" / "record_shares" / "records.tsv"
    share_fields = [f["name"] for f in json.loads((data / "schemas" / "record_shares.json").read_text())["fields"]] \
        if (data / "schemas" / "record_shares.json").exists() else []
    if share_fields:
        had_file = shares.exists()
        kept_shares = shares.read_text() if had_file else "\t".join(share_fields) + "\n"
        row = dict(id="s_diff", collection="notes", record_id="n4_3", user_id="u1", permission="write", owner_id="u4",
                   granted_by="u4")
        s.call("m31c shared note before the share", "GET", "/collections/notes/records/n4_3", user=1)
        write_text(shares, kept_shares + "\t".join(row.get(name, "") for name in share_fields) + "\n")
        s.call("m31c shared note after the share", "GET", "/collections/notes/records/n4_3", user=1)
        s.call("m31c update shared note", "PUT", "/collections/notes/records/n4_3", body={"content": "edited by u1"}, user=1)
        s.call("m31c identity", "GET", "/identity", user=1)
        if had_file:
            shares.write_text(kept_shares)
        else:
            shares.unlink()
        s.call("m31c shared note after the unshare", "GET", "/collections/notes/records/n4_3", user=1)
        s.call("m31c update after the unshare", "PUT", "/collections/notes/records/n4_3", body={"content": "again"}, user=1)

    sessions = data / "identity" / "sessions.tsv"
    if sessions.exists():
        kept = sessions.read_text()
        sessions.write_text("".join(line for i, line in enumerate(kept.splitlines(True)) if i != 2))
        s.call("m32 session row removed", "GET", "/collections/notes/records", query="limit=5", user=1)
        s.call("m32 identity", "GET", "/identity", user=1)
        sessions.write_text(kept)
        s.call("m33 session row back", "GET", "/collections/notes/records", query="limit=5", user=1)
    probes(s, "m34 end")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tree", required=True)
    ap.add_argument("--packages", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--set", default="core", choices=["core", "full"])
    a = ap.parse_args()

    tree, work, packages = Path(a.tree).resolve(), Path(a.work), Path(a.packages).resolve()
    here = str(Path(__file__).resolve().parent)
    sys.path[:] = [str(tree)] + [p for p in sys.path if p not in ("", here, str(tree))]
    deterministic_urandom()
    configure_env(work, packages)

    import object_server

    loaded = Path(object_server.__file__).resolve()
    assert loaded.parent == tree, f"platform modules came from {loaded.parent}, not {tree}"

    tokens = seed(work, packages, a.set)
    session = Session(tokens)
    base_requests(session)
    mutations(session, work)
    Path(a.out).write_text(json.dumps(session.log))
    print(f"{len(session.log)} responses recorded from {tree}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
