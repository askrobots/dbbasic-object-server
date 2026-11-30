#!/usr/bin/env python3
"""Where does the time actually go, per request type, in a realistic install?

MEASUREMENT ONLY.  Edits nothing in the server: everything is monkeypatched inside THIS process
(wrappers that count/time calls) and everything lives in a throwaway temp dir.

What it does
  * installs a realistic package set (default: every package under packages/, dependency order),
    with permission enforcement ON, event handlers ON (DBBASIC_ENABLE_EVENT_HANDLERS) and the durable
    event log ON (DBBASIC_ENABLE_RECORD_EVENTS, the default), realtime ON (default), site routes ON;
  * seeds U users (3 sessions, 2 projects, 3 project grants, 10 notes, 2 orders x 3 lines, 1 invoice x 2
    lines, 3 contacts, 3 tasks each) straight into the TSVs (so seeding is not O(n^2));
  * drives the REAL ASGI app in-process (no HTTP server) as a signed-in NON-admin user;
  * for each request type: wall time (best-of-N / median / p90, no profiler), a per-stage breakdown from
    exclusive-time wrappers (perf_counter, own process), a call-count table (permission checks,
    read_collection_records, file parses, opens, json, csv, object loads, identity...), and cProfile
    top lists (cumulative and total).  Every response is validated (status AND body shape), so a
    request that falls onto an error path fails loudly instead of being profiled.

usage (run with .venv-jit/bin/python)
  profile_requests.py --users 10                 one size, prints the report
  profile_requests.py --compare 10,1000          spawns one subprocess per size, prints both + growth tables
                                                 (--out FILE keeps the text, --json FILE keeps the raw numbers)
  profile_requests.py --from-json a.json[,b.json]   re-print a saved report without measuring
  profile_requests.py --whatif --users 1000      re-time hot requests with the cheapest candidate fixes monkeypatched in (own process)
  profile_requests.py --micro                    isolate: rule-scan share of check_permission, load_policy, get_schema, event-log size
  options: --only a,b  --reps N  --profile-reps N  --budget SECONDS  --packages full|core  --no-cprofile
           --changelog-prefill N   (pre-existing change-log lines per written collection, to test O(log size))

Phases, in this order, so the instruments never contaminate the bare number: (1) bare wall, nothing patched;
(2) exclusive-time wrappers + audit hook (perf_counter, counts); (3) cProfile with the wrappers switched off.

Numbers on a shared machine are indicative; prefer the counts and the percentages.
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import cProfile
import functools
import json
import os
import pstats
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
PY = str(REPO / ".venv-jit/bin/python")
pc = time.perf_counter


# =====================================================================================================
# environment + seeding
# =====================================================================================================
def configure_env(tmp: Path) -> None:
    os.environ.update(
        DBBASIC_DATA_DIR=str(tmp / "data"),
        DBBASIC_OBJECTS_DIR=str(tmp / "objects"),
        DBBASIC_ADMIN_TOKEN="admin-t",
        DBBASIC_ENABLE_PERMISSION_ENFORCEMENT="true",
        DBBASIC_ALLOW_UNREADY_PERMISSION_ENFORCEMENT="true",
        DBBASIC_MAX_CONCURRENT_REQUESTS="0",
        DBBASIC_MAX_CONCURRENT_EXECUTIONS="0",
        DBBASIC_ENABLE_SITE_ROUTES="true",
        DBBASIC_ENABLE_EVENT_HANDLERS="true",   # HANDLES objects (object_handlers.HANDLERS_ENABLED_ENV)
        DBBASIC_ENABLE_RECORD_EVENTS="true",    # durable event log (default on; set explicitly)
        DBBASIC_ENABLE_REALTIME="true",         # realtime publish overlay (default on)
        DBBASIC_COOKIE_SECURE="false",
    )
    os.environ.pop("DBBASIC_RATE_LIMIT_REQUESTS", None)
    os.environ.pop("DBBASIC_OBJECT_TIMEOUT_SECONDS", None)


def package_order(root: Path, which: str) -> list[str]:
    deps: dict[str, list[str]] = {}
    for f in sorted(root.glob("*/dbbasic-package.json")):
        j = json.loads(f.read_text())
        deps[j["id"]] = list(j.get("dependencies") or [])
    if which == "core":
        want = ["app-views", "app-projects", "app-notes", "app-orders", "app-invoices", "app-payments",
                "app-contacts", "app-tasks", "app-timers", "app-catalog", "app-shipping"]
    else:
        want = [p for p in deps if p not in ("admin-write-probe", "hello-world")]
    order: list[str] = []
    seen: set[str] = set()

    def visit(n: str) -> None:
        if n in seen or n not in deps:
            return
        seen.add(n)
        for d in deps[n]:
            visit(d)
        order.append(n)

    for n in want:
        visit(n)
    return order


def install_packages(tmp: Path, which: str) -> tuple[list[str], dict[str, str]]:
    import object_packages
    ok, failed = [], {}
    for name in package_order(REPO / "packages", which):
        try:
            object_packages.install_package(name, root=REPO / "packages", base_dir=tmp / "data", object_roots=[tmp / "objects"])
            ok.append(name)
        except Exception as exc:  # noqa: BLE001 -- reported, not hidden
            failed[name] = str(exc)[:200]
    return ok, failed


def append_rows(tmp: Path, collection: str, rows: list[dict[str, str]]) -> None:
    path = tmp / "data" / "collections" / collection / "records.tsv"
    header = path.read_text().split("\n", 1)[0].split("\t")
    with open(path, "a") as f:
        for r in rows:
            f.write("\t".join(str(r.get(h, "")) for h in header) + "\n")


def seed(tmp: Path, users: int, packages: str) -> dict:
    """Install packages and seed `users` users.  Returns {tokens, installed, failed}."""
    (tmp / "objects").mkdir(parents=True, exist_ok=True)
    configure_env(tmp)
    import object_identity as oi
    installed, failed = install_packages(tmp, packages)

    now = datetime.now(timezone.utc).replace(microsecond=0)
    stamp = oi._format_timestamp(now)
    expires = oi._format_timestamp(now + timedelta(days=30))
    user_rows, sessions, tokens = [], [], []
    for i in range(users):
        uid = f"u{i}"
        user_rows.append(oi.IdentityUser(user_id=uid, account_id=None, email=f"{uid}@example.test", display_name=f"User {i}",
                                         status="active", roles=(), subscriptions=(), created_at=stamp, updated_at=stamp))
        for d in range(3):
            token = f"tok-{i}-{d}"
            sessions.append(oi.IdentitySession(session_id=oi._new_session_id(), token_hash=oi.hash_token(token), user_id=uid, account_id=None,
                                               roles=(), subscriptions=(), label="", created_at=stamp, expires_at=expires))
            if d == 0:
                tokens.append(token)
    oi._write_users(oi.users_path(tmp / "data"), user_rows)
    oi._write_sessions(oi.sessions_path(tmp / "data"), sessions)

    A = lambda coll, rows: append_rows(tmp, coll, rows)  # noqa: E731
    A("projects", [dict(id=f"p{i}_{p}", name=f"Project {i}.{p}", description="seed", status="active", owner_id=f"u{i}")
                   for i in range(users) for p in range(2)])
    A("project_access", [dict(id=f"a{i}_{g}", project_id=f"p{(i + 1 + g) % users}_0", user_id=f"u{i}", permission="read",
                              granted_by=f"u{(i + 1 + g) % users}") for i in range(users) for g in range(3)])
    A("notes", [dict(id=f"n{i}_{n}", content=f"note {n} of user {i}, some realistic length text", project_id=f"p{i}_0",
                     is_public="true" if (i == 0 and n < 3) else "false", owner_id=f"u{i}")
                for i in range(users) for n in range(10)])
    if "app-orders" in installed:
        A("orders", [dict(id=f"o{i}_{o}", doc_type="sale", number=f"SO-{i}-{o}", customer_name=f"Customer {i}", currency="USD",
                          status="draft", subtotal_cents="3000", tax_cents="0", total_cents="3000", fulfillment_source="stock",
                          fulfillment_method="shipping", owner_id=f"u{i}", created_at="2026-01-01T00:00:00")
                     for i in range(users) for o in range(2)])
        A("order_lines", [dict(id=f"ol{i}_{o}_{l}", order_id=f"o{i}_{o}", description=f"line {l}", quantity="1", unit_price_cents="1000",
                               line_total_cents="1000", line_tax_cents="0", owner_id=f"u{i}", created_at="2026-01-01T00:00:00")
                          for i in range(users) for o in range(2) for l in range(3)])
    if "app-invoices" in installed:
        A("invoices", [dict(id=f"inv{i}", doc_type="invoice", number=f"INV-{i}", customer_name=f"Customer {i}", currency="USD",
                            status="draft", subtotal_cents="2000", tax_cents="0", total_cents="2000", owner_id=f"u{i}",
                            created_at="2026-01-01T00:00:00") for i in range(users)])
        A("invoice_lines", [dict(id=f"il{i}_{l}", invoice_id=f"inv{i}", description=f"iline {l}", quantity="1", unit_price_cents="1000",
                                 line_total_cents="1000", line_tax_cents="0", owner_id=f"u{i}", created_at="2026-01-01T00:00:00")
                            for i in range(users) for l in range(2)])
    if "app-contacts" in installed:
        A("contacts", [dict(id=f"c{i}_{c}", first_name=f"First{c}", last_name=f"Last{i}", full_name=f"First{c} Last{i}",
                            email=f"c{i}_{c}@example.test", project_id=f"p{i}_0", lead_status="warm", owner_id=f"u{i}",
                            created_at="2026-01-01T00:00:00") for i in range(users) for c in range(3)])
    if "app-tasks" in installed:
        A("tasks", [dict(id=f"t{i}_{t}", title=f"Task {t} of user {i}", description="seed", task_type="STANDARD", project_id=f"p{i}_0",
                         status="open", urgency="normal", assigned_to=f"u{i}", owner_id=f"u{i}", created_at="2026-01-01T00:00:00")
                    for i in range(users) for t in range(3)])
    return {"tokens": tokens, "installed": installed, "failed": failed}


# =====================================================================================================
# the in-process ASGI driver
# =====================================================================================================
class Driver:
    def __init__(self, tokens: list[str]):
        import object_server
        self.srv = object_server
        self.tokens = tokens
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)

    def call(self, method: str, path: str, *, query: str = "", body=None, user: int | None = 0, token: str | None = None,
             accept: str = "application/json", extra_headers: list | None = None):
        """-> (status, headers dict, body bytes).  user=None means anonymous."""
        headers = [(b"accept", accept.encode()), (b"host", b"bench.test")]
        if token is None and user is not None:
            token = self.tokens[user % len(self.tokens)]
        if token:
            headers.append((b"authorization", f"Bearer {token}".encode()))
        raw = b""
        if body is not None:
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            headers.append((b"content-type", b"application/json"))
        headers += extra_headers or []
        scope = {"type": "http", "method": method, "path": path, "query_string": query.encode(), "headers": headers,
                 "client": ("127.0.0.1", 1), "scheme": "http", "http_version": "1.1"}
        sent: list[dict] = []
        done = False

        async def receive():
            nonlocal done
            if done:
                return {"type": "http.disconnect"}
            done = True
            return {"type": "http.request", "body": raw, "more_body": False}

        async def send(m):
            sent.append(m)

        self.loop.run_until_complete(self.srv.app(scope, receive, send))
        status = sent[0]["status"]
        hdrs = {k.decode().lower(): v.decode("latin-1") for k, v in sent[0].get("headers", [])}
        data = b"".join(m.get("body", b"") for m in sent[1:])
        return status, hdrs, data


def jbody(data: bytes):
    return json.loads(data.decode())


# =====================================================================================================
# instrumentation: exclusive-time stage wrappers + leaf counters + file-open audit hook
# =====================================================================================================
class Meter:
    def __init__(self):
        self.enabled = False
        self.calls: collections.Counter = collections.Counter()
        self.incl: dict[str, float] = collections.defaultdict(float)
        self.excl: dict[str, float] = collections.defaultdict(float)
        self.depth: collections.Counter = collections.Counter()
        self.stack: list[list[float]] = []
        self.opens_r = 0
        self.opens_w = 0
        self.open_paths: collections.Counter = collections.Counter()
        self.fsyncs = 0
        self.renames = 0
        self.skipped: list[str] = []

    def reset(self):
        self.calls.clear(); self.incl.clear(); self.excl.clear(); self.depth.clear(); self.stack.clear()
        self.opens_r = self.opens_w = self.fsyncs = self.renames = 0
        self.open_paths.clear()

    def stage(self, fn, label):
        m = self

        @functools.wraps(fn)
        def w(*a, **k):
            if not m.enabled:
                return fn(*a, **k)
            st = m.stack
            frame = [0.0]
            st.append(frame)
            m.depth[label] += 1
            t0 = pc()
            try:
                return fn(*a, **k)
            finally:
                dt = pc() - t0
                st.pop()
                m.depth[label] -= 1
                m.calls[label] += 1
                m.excl[label] += dt - frame[0]
                if m.depth[label] == 0:
                    m.incl[label] += dt
                if st:
                    st[-1][0] += dt
        return w

    def leaf(self, fn, label):
        """Counted and inclusive-timed, but does NOT take part in the exclusive accounting."""
        m = self

        @functools.wraps(fn)
        def w(*a, **k):
            if not m.enabled:
                return fn(*a, **k)
            t0 = pc()
            try:
                return fn(*a, **k)
            finally:
                m.calls[label] += 1
                m.incl[label] += pc() - t0
        return w

    def count_only(self, fn, label):
        m = self

        @functools.wraps(fn)
        def w(*a, **k):
            if m.enabled:
                m.calls[label] += 1
            return fn(*a, **k)
        return w


METER = Meter()
SKIP_SET: set[str] = set()


def install_audit_hook():
    def hook(event, args):
        if not METER.enabled:
            return
        if event == "open":
            path, mode, flags = args
            p = str(path)
            if "/data/" not in p and "/objects/" not in p:
                return                                    # interpreter/imports/bytecode
            writing = (isinstance(mode, str) and any(c in mode for c in "wa+x")) or (isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT))
            if writing:
                METER.opens_w += 1
            else:
                METER.opens_r += 1
            rel = p.split("/data/", 1)[-1] if "/data/" in p else p.split("/objects/", 1)[-1]
            rel = re.sub(r"\bu\d+\b|\b[0-9a-f]{8}-[0-9a-f-]{27,}\b", "*", rel)
            METER.open_paths[("W " if writing else "R ") + rel] += 1
    sys.addaudithook(hook)


def patch_everywhere(orig, new, skip_modules=()):
    """Replace every reference to `orig` (module-level names) with `new` in all loaded repo modules."""
    for mod in list(sys.modules.values()):
        f = getattr(mod, "__file__", None)
        if not f or not str(f).startswith(str(REPO)) or mod is sys.modules[__name__]:
            continue
        for k, v in list(vars(mod).items()):
            if v is orig:
                setattr(mod, k, new)


STAGES = [
    # identity / permission engine
    ("object_server", "_permission_identity", "identity.total"),
    ("object_server", "_with_accessible_projects", "identity.project_access+projects scan"),
    ("object_server", "_with_shared_records", "identity.record_shares scan"),
    ("object_identity", "resolve_session_token", "identity.session lookup"),
    ("object_permission_store", "load_policy", "policy.load_policy"),
    ("object_permissions", "check_permission", "perm.check_permission"),
    ("object_server", "_filter_records_for_permission", "list.row filter (check_permission/row)"),
    ("object_server", "_redact_records_for_permission", "list.redact (check_permission+field policy/row)"),
    ("object_server", "_apply_record_field_policy", "perm.field policy"),
    ("object_field_permissions", "redact_record", "perm.field redact_record"),
    ("object_field_permissions", "denied_write_fields", "perm.denied_write_fields"),
    # storage
    ("object_records", "read_collection_records", "storage.read_collection_records"),
    ("object_records", "_parse_records_file", "storage.parse_records_file (cache MISS)"),
    ("object_records", "get_collection_record", "storage.get_collection_record"),
    ("object_records", "create_collection_record", "storage.create_collection_record"),
    ("object_records", "update_collection_record", "storage.update_collection_record"),
    ("object_records", "delete_collection_record", "storage.delete_collection_record"),
    ("object_records", "_persist_write", "storage.persist_write(lock+file)"),
    ("object_records", "_apply_computed_fields", "write.computed fields"),
    ("object_records", "_recompute_rollups_for_source", "write.rollup re-trigger"),
    ("object_records", "_validate_record_against_schema", "write.schema validation"),
    ("object_records", "_validate_field_transitions", "write.transition check"),
    ("object_records", "_apply_schema_defaults", "write.schema defaults"),
    ("object_record_changes", "append_record_change", "write.change-log append"),
    ("object_record_changes", "latest_record_change", "write.change-log latest lookup"),
    ("object_schemas", "get_schema", "schema.get_schema"),
    ("object_collections", "get_collection", "schema.get_collection"),
    # fan-out
    ("object_server", "_publish_record_change_event", "fanout.publish_record_change_event"),
    ("object_server", "_realtime_publish", "fanout.realtime"),
    ("object_server", "_dispatch_event_handlers", "fanout.event handlers dispatch"),
    ("object_server", "_record_change_for_publish", "fanout.change lookup"),
    ("object_events", "publish_event", "fanout.durable event log"),
    ("object_handlers", "get_handlers", "fanout.handler index lookup"),
    ("object_handlers", "build_index", "fanout.handler index BUILD"),
    # object execution
    ("object_execution", "execute_object", "exec.execute_object"),
    ("python_object_runtime", "_load_module", "exec.load_module (object import)"),
    ("object_state", "get_object_state", "state.get_object_state"),
    ("object_state", "_write_object_state", "state.write_object_state"),
    # search / site
    ("object_search", "search_records", "search.search_records"),
    ("object_site_routes", "match_records", "site.match_records"),
    ("object_site_routes", "resolve_host", "site.resolve_host"),
    ("object_namespace", "iter_object_sources", "ns.iter_object_sources (dir scan)"),
    ("object_namespace", "resolve_object_id", "ns.resolve_object_id"),
    ("object_records", "compute_record_rev", "list.compute_record_rev"),
    ("object_records", "collection_records_payload", "list.payload build"),
    ("object_records", "filter_records", "list.field filter"),
]
LEAVES = [
    ("json", "loads", "json.loads"),
    ("json", "dumps", "json.dumps"),
    ("json", "load", "json.load"),
    ("json", "dump", "json.dump"),
    ("csv", "reader", "csv.reader"),
    ("csv", "writer", "csv.writer"),
    ("os", "fsync", "os.fsync"),
    ("os", "replace", "os.replace"),
    ("os", "stat", "os.stat"),
    ("os", "scandir", "os.scandir"),
    ("os", "listdir", "os.listdir"),
    ("hashlib", "sha256", "hashlib.sha256"),
    ("importlib.util", "spec_from_file_location", "importlib.spec_from_file_location"),
]


# ---- instrument control: wrappers can be switched off so the wall / cProfile phases run bare code --------
REGISTRY: list[tuple] = []        # (orig, new)
DYN = collections.Counter()       # dynamic-label counts, e.g. ("exec", object_id), ("parse", collection)


def _dyn(fn, kind, labelfn):
    @functools.wraps(fn)
    def w(*a, **k):
        if METER.enabled:
            try:
                DYN[(kind, labelfn(*a, **k))] += 1
            except Exception:  # noqa: BLE001
                pass
        return fn(*a, **k)
    return w


def wrap(modname: str, attr: str, label: str, kind: str = "stage", dyn=None):
    mod = sys.modules.get(modname) or __import__(modname)
    name = attr
    orig = getattr(mod, name, None)
    if orig is None or not callable(orig):
        METER.skipped.append(f"{modname}.{attr}")
        return
    new = getattr(METER, kind)(orig, label) if kind != "dyn" else _dyn(orig, *dyn)
    setattr(mod, name, new)
    patch_everywhere(orig, new)
    REGISTRY.append((orig, new))


def set_instruments(active: bool) -> None:
    for orig, new in (REGISTRY if active else list(reversed(REGISTRY))):   # unwind in reverse: wrappers are stacked
        a, b = (orig, new) if active else (new, orig)
        patch_everywhere(a, b)
        for mod in list(sys.modules.values()):                         # stdlib leaf wrappers
            if mod is None or getattr(mod, "__name__", "") in ("json", "csv", "os", "hashlib", "importlib.util"):
                for k, v in list(vars(mod).items()):
                    if v is a:
                        setattr(mod, k, b)


def install_instruments():
    install_audit_hook()
    for m, a, l in STAGES:
        try:
            wrap(m, a, l, "stage")
        except Exception as exc:  # noqa: BLE001
            METER.skipped.append(f"{m}.{a}: {exc}")
    for m, a, l in LEAVES:
        try:
            wrap(m, a, l, "leaf")
        except Exception as exc:  # noqa: BLE001
            METER.skipped.append(f"{m}.{a}: {exc}")
    # dynamic per-object / per-collection counters (counted, not timed)
    wrap("object_execution", "execute_object", "", "dyn", ("exec", lambda rt, req, *a, **k: req.object_id))
    wrap("python_object_runtime", "_load_module", "", "dyn", ("load_module", lambda path, oid, *a, **k: oid))
    wrap("object_records", "_parse_records_file", "", "dyn", ("parse_file", lambda coll, path, *a, **k: coll))
    wrap("object_records", "read_collection_records", "", "dyn", ("read_collection", lambda coll, *a, **k: coll))
    wrap("object_schemas", "get_schema", "", "dyn", ("get_schema", lambda schema, *a, **k: schema))
    wrap("object_state", "get_object_state", "", "dyn", ("get_object_state", lambda oid, *a, **k: oid))
    wrap("object_permissions", "check_permission", "", "dyn", ("check_permission", lambda subj, action, *a, collection=None, object_id=None, **k: f"{action}:{collection or object_id}"))


# =====================================================================================================
# cases
# =====================================================================================================
class Fail(AssertionError):
    pass


def expect(cond, msg):
    if not cond:
        raise Fail(msg)


def ok_json(resp, status=200, keys=()):
    st, hdrs, data = resp
    expect(st == status, f"status {st} != {status}: {data[:200]!r}")
    body = jbody(data)
    expect(isinstance(body, dict), "body not an object")
    for k in keys:
        expect(k in body, f"missing key {k!r} in {list(body)[:8]}")
    return body


class Ctx:
    def __init__(self, drv: Driver, users: int):
        self.d = drv
        self.U = users
        self.ids: dict[str, list] = collections.defaultdict(list)
        self.stats: dict = {}

    def user(self, j: int) -> int:
        return (j * 37 + 11) % self.U


class Case:
    def __init__(self, name, title, run, check, group=None, kind="read"):
        self.name, self.title, self.run, self.check, self.group, self.kind = name, title, run, check, group, kind


def build_cases(ctx: Ctx, installed: list[str]) -> list[Case]:
    d, U = ctx.d, ctx.U
    cases: list[Case] = []
    add = cases.append
    H = lambda j: "tok"  # noqa: E731

    # ---- floor --------------------------------------------------------------------------------------
    add(Case("floor_health", "GET /health (no identity: the in-process driver + ASGI floor)",
             lambda j: d.call("GET", "/health", user=None),
             lambda j, r: ok_json(r, 200)))

    # ---- 1. list --------------------------------------------------------------------------------------
    def list_run(j): return d.call("GET", "/collections/notes/records", query="limit=20", user=ctx.user(j))

    def list_check(j, r):
        b = ok_json(r, 200, ("records", "total"))
        expect(len(b["records"]) == 20, f"expected 20 rows, got {len(b['records'])}")
        u = f"u{ctx.user(j)}"
        expect(all(x.get("owner_id") == u or x.get("project_id") or x.get("is_public") == "true" for x in b["records"]), "foreign rows leaked")
        expect(b["total"] >= 20, "total")
        ctx.stats["list_total"] = b["total"]
    add(Case("list_notes", "1. GET /collections/notes/records?limit=20 (owner-scoped list, signed-in)", list_run, list_check))

    # ---- 2. one record ------------------------------------------------------------------------------
    def get_run(j): u = ctx.user(j); return d.call("GET", f"/collections/notes/records/n{u}_{j % 10}", user=u)

    def get_check(j, r):
        b = ok_json(r, 200, ("record",))
        expect(b["record"]["id"] == f"n{ctx.user(j)}_{j % 10}", "wrong record")
    add(Case("get_note", "2. GET /collections/notes/records/{id}", get_run, get_check))

    # ---- 3/4. generic lifecycle builder ----------------------------------------------------------------
    def lifecycle(group, coll, make_body, upd_body, title, extra_check=None):
        def c_run(j): u = ctx.user(j); return d.call("POST", f"/collections/{coll}/records", body=make_body(u, j), user=u)

        def c_check(j, r):
            b = ok_json(r, 201, ("record",))
            ctx.ids[group].append((b["record"]["id"], ctx.user(j)))
            if extra_check: extra_check("create", j, b)

        def u_run(j): rid, u = ctx.ids[group][j]; return d.call("PUT", f"/collections/{coll}/records/{rid}", body=upd_body(u, j), user=u)

        def u_check(j, r):
            b = ok_json(r, 200, ("record",))
            expect(b["record"]["id"] == ctx.ids[group][j][0], "wrong record")
            if extra_check: extra_check("update", j, b)

        def d_run(j): rid, u = ctx.ids[group][j]; return d.call("DELETE", f"/collections/{coll}/records/{rid}", user=u)

        def d_check(j, r):
            b = ok_json(r, 200)
            expect(b.get("deleted") is True, "not deleted")
        return [Case(f"{group}_create", f"POST /collections/{coll}/records  [{title}]", c_run, c_check, group, "create"),
                Case(f"{group}_update", f"PUT  /collections/{coll}/records/{{id}}  [{title}]", u_run, u_check, group, "update"),
                Case(f"{group}_delete", f"DELETE /collections/{coll}/records/{{id}}  [{title}]", d_run, d_check, group, "delete")]

    cases += lifecycle("note", "notes",
                       lambda u, j: {"content": f"bench note {j}", "project_id": f"p{u}_0", "owner_id": f"u{u}"},
                       lambda u, j: {"content": f"bench note {j} edited"},
                       "3/4. plain collection, owner_id sent as the form does")

    # ---- 5. order lines: HANDLES order_totals + (order_portal_link/order_email/.. handlers) ---------------
    if "app-orders" in installed:
        cases += lifecycle("orderline", "order_lines",
                           lambda u, j: {"order_id": f"o{u}_{j % 2}", "owner_id": f"u{u}", "description": f"bench {j}", "quantity": 2, "unit_price_cents": 500},
                           lambda u, j: {"quantity": 3},
                           "5. order line: HANDLES order_totals re-stamps the order")
    if "app-payments" in installed:
        cases += lifecycle("payment", "payments",
                           lambda u, j: {"invoice_id": f"inv{u}", "owner_id": f"u{u}", "amount_cents": 1, "received_on": "2026-01-02", "method": "cash"},
                           lambda u, j: {"amount_cents": 2},
                           "5b. payment: before_write hook + invoice rollup re-trigger + HANDLES (books/invoice_status)")
    if "app-contacts" in installed:
        cases += lifecycle("contact", "contacts",
                           lambda u, j: {"first_name": "Ann", "last_name": f"Bench{j}", "owner_id": f"u{u}"},
                           lambda u, j: {"last_name": f"Edited{j}"},
                           "5c. contact: computed formula field (full_name)",
                           extra_check=lambda ph, j, b: expect(b["record"].get("full_name", "").startswith("Ann "), "computed full_name missing"))

    # ---- 6. the page -------------------------------------------------------------------------------
    def page_run(j): return d.call("GET", "/notes", user=ctx.user(j), accept="text/html")

    def page_check(j, r):
        st, h, data = r
        expect(st == 200 and h.get("content-type", "").startswith("text/html"), f"page {st} {h.get('content-type')}")
        t = data.decode()
        expect("VIEW_ID = 'view_notes'" in t and f"VIEWER_ID = 'u{ctx.user(j)}'" in t, "page does not carry this viewer / view")
    add(Case("page_notes", "6. GET /notes (site_view_render, signed-in HTML)", page_run, page_check))

    # ---- 7. search ----------------------------------------------------------------------------------
    def search_run(j): return d.call("GET", "/api/search", query="q=note", user=ctx.user(j))

    def search_check(j, r):
        b = ok_json(r, 200, ("results",))
        n = b["results"].get("notes")
        expect(isinstance(n, list) and len(n) > 0, f"no notes hits: {str(b)[:200]}")
        ctx.stats["search_collections"] = len(b["results"])
    add(Case("search_note", "7. GET /api/search?q=note (all searchable collections)", search_run, search_check))

    # ---- 8. what the /notes page asks of the server on load (read from the HTML/JS it serves) ------------
    def get_json(name, title, path, query, keys, shape=None):
        def run(j): return d.call("GET", path, query=query, user=ctx.user(j))

        def check(j, r):
            b = ok_json(r, 200, keys)
            if shape: shape(j, b)
        add(Case(name, title, run, check))

    get_json("load_schema_notes", "8. GET /api/schema/notes", "/api/schema/notes", "", ("schema",),
             lambda j, b: expect(b["schema"]["name"] == "notes" and b["schema"]["fields"], "schema shape"))
    get_json("load_view_record", "8. GET /collections/views/records/view_notes", "/collections/views/records/view_notes", "", ("record",),
             lambda j, b: expect(b["record"]["id"] == "view_notes", "view"))
    get_json("load_notes_500", "8. GET /collections/notes/records?limit=500 (what the list block fetches)", "/collections/notes/records", "limit=500",
             ("records",), lambda j, b: expect(len(b["records"]) >= 10, "rows"))
    get_json("load_projects_labels", "8. GET /collections/projects/records?limit=500 (relation labels)", "/collections/projects/records", "limit=500",
             ("records",), lambda j, b: expect(len(b["records"]) >= 2, "rows"))
    get_json("load_nav_entries", "8. GET /objects/action_nav_entries (nav bar)", "/objects/action_nav_entries", "", ("groups",))
    get_json("load_views_200", "8. GET /collections/views/records?limit=200 (nav)", "/collections/views/records", "limit=200", ("records",),
             lambda j, b: expect(len(b["records"]) > 5, "views"))
    get_json("load_entities_200", "8. GET /collections/entities/records?limit=200 (nav)", "/collections/entities/records", "limit=200", ("records",))
    get_json("load_notifications_50", "8. GET /collections/notifications/records?limit=50 (nav bell)", "/collections/notifications/records", "limit=50", ("records",))
    get_json("load_prefs", "8. GET /prefs (nav)", "/prefs", "", ("prefs",))
    for asset in ("style", "markdown", "list", "form", "detail", "thread", "attachments", "share", "nav"):
        def mk(asset):
            def run(j): return d.call("GET", f"/{asset}", user=ctx.user(j), accept="*/*")

            def check(j, r):
                st, h, data = r
                expect(st == 200 and len(data) > 1000, f"/{asset}: {st} {len(data)}B")
                expect(h.get("content-type", "").startswith(("application/javascript", "text/css")), f"/{asset} ctype {h.get('content-type')}")
            return Case(f"asset_{asset}", f"8. GET /{asset} (page asset served by a site object)", run, check)
        add(mk(asset))

    # ---- 9. anonymous ------------------------------------------------------------------------------
    def anon_rows_run(j): return d.call("GET", "/collections/notes/records", query="limit=20", user=None)

    def anon_rows_check(j, r):
        b = ok_json(r, 200, ("records",))
        expect(len(b["records"]) == 3 and all(x["is_public"] == "true" for x in b["records"]), f"anon rows: {len(b['records'])}")
    add(Case("anon_public_rows", "9. anonymous GET /collections/notes/records?limit=20 (public rows)", anon_rows_run, anon_rows_check))

    def anon_page_run(j): return d.call("GET", "/notes", user=None, accept="text/html")

    def anon_page_check(j, r):
        st, h, data = r
        expect(st == 200 and h.get("content-type", "").startswith("text/html"), f"anon page {st}")
        expect("VIEW_ID = 'view_notes'" in data.decode(), "anon page")
    add(Case("anon_page_notes", "9. anonymous GET /notes (public page)", anon_page_run, anon_page_check))
    return cases


def case_groups(cases: list[Case]) -> list[list[Case]]:
    out, cur = [], None
    for c in cases:
        if c.group is None:
            out.append([c]); cur = None
        elif cur is not None and cur[0].group == c.group:
            cur.append(c)
        else:
            cur = [c]; out.append(cur)
    return out


# =====================================================================================================
# prefill + fan-out verification
# =====================================================================================================
def prefill_event_log(tmp: Path, target: int = 1000) -> int:
    """Put the durable event log at its retention cap (steady state) so a publish pays the real cost."""
    import object_events
    for _ in range(target + 10):
        object_events.publish_event("bench.prefill", payload={"collection": "notes", "record_id": "x", "action": "create"},
                                    source="record_changes", actor="bench", base_dir=tmp / "data",
                                    keep_count=object_events.DEFAULT_EVENT_KEEP_COUNT, keep_seconds=object_events.DEFAULT_EVENT_KEEP_SECONDS)
    f = tmp / "data" / "state" / "events" / "state.tsv"
    return sum(1 for _ in open(f)) if f.exists() else -1


def prefill_changelog(tmp: Path, n: int, collections_: list[str]) -> None:
    import object_record_changes as orc
    if n <= 0:
        return
    for coll in collections_:
        path = orc.record_changes_file(coll, base_dir=tmp / "data")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            for i in range(n):
                e = {"action": "update", "actor": "u1", "after": {"id": f"old{i}", "content": "x" * 60, "owner_id": "u1"},
                     "before": {"id": f"old{i}", "content": "y" * 60, "owner_id": "u1"}, "change_id": f"2025-01-01T00:00:00.{i:06d}Z-{coll}-old{i}-update",
                     "changed_fields": ["content"], "collection": coll, "correlation_id": None, "message": "Record updated",
                     "record_id": f"old{i}", "timestamp": "2025-01-01T00:00:00Z"}
                f.write(json.dumps(e, sort_keys=True, separators=(",", ":")) + "\n")


def events_count(tmp: Path) -> int:
    """Rows in the durable event log, plus a fingerprint of the newest row (the log is capped, so the count alone stays flat)."""
    f = tmp / "data" / "state" / "events" / "state.tsv"
    return (sum(1 for _ in open(f)), hash(open(f).read()[-400:])) if f.exists() else (0, 0)


def verify_fanout(ctx: Ctx, tmp: Path, installed: list[str]) -> dict:
    """Prove the write fan-out actually runs (handlers, rollups, hook, event log), not just that writes return 201."""
    d, out = ctx.d, {}
    ev0 = events_count(tmp)
    r = d.call("POST", "/collections/notes/records", body={"content": "v", "owner_id": "u1"}, user=1)
    rid = ok_json(r, 201)["record"]["id"]
    out["event_log_published_on_note_create"] = events_count(tmp) != ev0
    d.call("DELETE", f"/collections/notes/records/{rid}", user=1)
    if "app-orders" in installed:
        before = ok_json(d.call("GET", "/collections/orders/records/o1_0", user=1))["record"]
        r = d.call("POST", "/collections/order_lines/records", body={"order_id": "o1_0", "owner_id": "u1", "description": "v", "quantity": 2, "unit_price_cents": 500}, user=1)
        lid = ok_json(r, 201)["record"]["id"]
        after = ok_json(d.call("GET", "/collections/orders/records/o1_0", user=1))["record"]
        out["order_totals_handler_fired"] = int(after["total_cents"]) - int(before["total_cents"]) == 1000
        out["order_total_before_after"] = [before["total_cents"], after["total_cents"]]
        d.call("DELETE", f"/collections/order_lines/records/{lid}", user=1)
    if "app-payments" in installed:
        r = d.call("POST", "/collections/payments/records", body={"invoice_id": "inv1", "owner_id": "u1", "amount_cents": -5, "received_on": "2026-01-02"}, user=1)
        out["payments_before_write_hook_rejects_negative"] = (r[0] == 400 and b"positive" in r[2])
        r = d.call("POST", "/collections/payments/records", body={"invoice_id": "inv1", "owner_id": "u1", "amount_cents": 1, "received_on": "2026-01-02"}, user=1)
        pid = ok_json(r, 201)["record"]["id"]
        inv = ok_json(d.call("GET", "/collections/invoices/records/inv1", user=1))["record"]
        out["invoice_rollup_retriggered"] = inv.get("payments_received_cents") == "1"
        d.call("DELETE", f"/collections/payments/records/{pid}", user=1)
    import object_handlers
    out["handler_index"] = {k: v for k, v in object_handlers.build_index().items() if k.startswith(("order_lines.", "payments.", "notes.", "contacts."))}
    out["handlers_enabled"] = object_handlers.handlers_enabled()
    return out


# =====================================================================================================
# the measurement phases
# =====================================================================================================
def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


class GroupRun:
    """Runs one group of cases (a lone read, or create/update/delete of one collection) in one mode."""

    def __init__(self, ctx: Ctx, group: list[Case], mode: str, args):
        self.ctx, self.group, self.mode, self.args = ctx, group, mode, args
        self.results: dict[str, dict] = {}

    def run(self) -> dict:
        ctx, args = self.ctx, self.args
        gname = self.group[0].group
        if gname:
            ctx.ids[gname].clear()
        n = None
        budget = {"wall": args.budget, "meter": args.budget, "cprof": args.budget}[self.mode]
        nmax = {"wall": args.reps, "meter": args.reps, "cprof": args.profile_reps}[self.mode]
        nmin = 3 if self.mode == "cprof" else 5
        for case in self.group:
            res = {"title": case.title}
            self.results[case.name] = res
            try:
                warm = 2
                t_warm = []
                for j in range(warm):
                    t = pc(); r = case.run(j); t_warm.append(pc() - t); case.check(j, r)
                if n is None:
                    # cost model: cProfile and wrappers add ~2-3x; budget is seconds of measured work per phase
                    n = clamp(int(budget / max(statistics.mean(t_warm) * (2.5 if self.mode != "wall" else 1.0), 1e-6)), nmin, nmax)
                if self.mode == "wall":
                    ts = []
                    for j in range(warm, warm + n):
                        t = pc(); r = case.run(j); ts.append(pc() - t); case.check(j, r)
                    res.update(n=n, wall_ms=sorted(x * 1000 for x in ts))
                elif self.mode == "meter":
                    METER.reset(); DYN.clear(); ts = []
                    for j in range(warm, warm + n):
                        METER.stack.clear()
                        METER.enabled = True
                        t = pc(); r = case.run(j); ts.append(pc() - t)
                        METER.enabled = False
                        case.check(j, r)
                    res.update(n=n, meter_wall_ms=sum(ts) / n * 1000, meter_wall_list=sorted(x * 1000 for x in ts),
                               calls={k: v / n for k, v in METER.calls.items()},
                               excl_ms={k: v / n * 1000 for k, v in METER.excl.items()},
                               incl_ms={k: v / n * 1000 for k, v in METER.incl.items()},
                               dyn={f"{k[0]}:{k[1]}": v / n for k, v in DYN.items()},
                               opens_r=METER.opens_r / n, opens_w=METER.opens_w / n,
                               open_paths={k: v / n for k, v in METER.open_paths.most_common(10)})
                else:
                    prof = cProfile.Profile(); ts = []
                    for j in range(warm, warm + n):
                        prof.enable()
                        t = pc(); r = case.run(j); ts.append(pc() - t)
                        prof.disable()
                        case.check(j, r)
                    res.update(n=n, prof_wall_ms=sum(ts) / n * 1000, **summarize_profile(prof, n))
            except Fail as exc:
                res["FAILED"] = f"response check failed: {exc}"
            except Exception as exc:  # noqa: BLE001
                import traceback
                res["FAILED"] = f"{type(exc).__name__}: {exc}\n{traceback.format_exc()[-600:]}"
        return self.results


def summarize_profile(prof: cProfile.Profile, n: int, top: int = 14) -> dict:
    st = pstats.Stats(prof)
    rows = []
    here = str(Path(__file__).resolve())
    for (fn, line, name), (cc, nc, tt, ct, _callers) in st.stats.items():
        if fn == here or name in ("disable", "enable"):
            continue
        short = fn.replace(str(REPO) + "/", "")
        if "/lib/python" in short:
            short = "py:" + short.split("/lib/python3.15/")[-1] if "/lib/python3.15/" in short else short.rsplit("/", 1)[-1]
        rows.append({"fn": f"{short}:{line}({name})", "calls": nc / n, "tot_ms": tt / n * 1000, "cum_ms": ct / n * 1000})
    return {"prof_cum": sorted(rows, key=lambda r: -r["cum_ms"])[:top], "prof_tot": sorted(rows, key=lambda r: -r["tot_ms"])[:top],
            "prof_total_calls": sum(r["calls"] for r in rows)}


def measure(args) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="profreq-"))
    try:
        t0 = pc()
        info = seed(tmp, args.users, args.packages)
        seed_s = pc() - t0
        drv = Driver(info["tokens"])
        ctx = Ctx(drv, args.users)
        t0 = pc()
        ev_rows = prefill_event_log(tmp)
        prefill_changelog(tmp, args.changelog_prefill, ["notes", "order_lines", "payments", "contacts"])
        cases = build_cases(ctx, info["installed"])
        if args.only:
            keep = set(args.only.split(","))
            cases = [c for c in cases if c.name in keep or (c.group and c.group in keep)]
        groups = case_groups(cases)
        out: dict = {"users": args.users, "packages": len(info["installed"]), "failed_installs": info["failed"], "seed_s": seed_s,
                     "event_log_rows_after_prefill": ev_rows, "changelog_prefill": args.changelog_prefill, "cases": {}, "order": [c.name for c in cases]}
        # one cold request first so imports / first-use caches are not billed to anyone
        verify = verify_fanout(ctx, tmp, info["installed"])
        out["fanout_verified"] = verify
        out["files"] = {coll: (tmp / "data" / "collections" / coll / "records.tsv").stat().st_size
                        for coll in ("notes", "orders", "order_lines", "projects", "project_access", "payments", "contacts") if (tmp / "data" / "collections" / coll / "records.tsv").exists()}
        out["policy_rules"] = len(json.loads((tmp / "data" / "permissions" / "policy.json").read_text())["rules"])
        out["sessions_file_bytes"] = (tmp / "data" / "identity" / "sessions.tsv").stat().st_size if (tmp / "data" / "identity" / "sessions.tsv").exists() else None
        for mode in ("wall", "meter", "cprof"):
            if mode == "wall" and False:
                pass
            if mode == "meter":
                install_instruments()
            if mode == "cprof":
                set_instruments(False)
            elif mode == "meter":
                set_instruments(True)
            if mode == "cprof" and args.no_cprofile:
                continue
            for g in groups:
                res = GroupRun(ctx, g, mode, args).run()
                for k, v in res.items():
                    out["cases"].setdefault(k, {}).update({f"{mode}": v})
                print(f"  [{args.users} users] {mode:5s} {g[0].name}" + (" ..." if len(g) > 1 else "") +
                      "".join(f"  FAILED({k})" for k, v in res.items() if "FAILED" in v), file=sys.stderr, flush=True)
        out["skipped_instruments"] = METER.skipped
        return out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# =====================================================================================================
# reporting
# =====================================================================================================
KNOWN = [  # (name, labels whose INCLUSIVE time is summed)
    ("(1) check_permission, all calls", ["perm.check_permission"]),
    ("(2) session lookup", ["identity.session lookup"]),
    ("(3a) durable event publish", ["fanout.durable event log"]),
    ("(3b) change-log latest lookup", ["fanout.change lookup"]),
    ("(4) _redact_records_for_permission", ["list.redact (check_permission+field policy/row)"]),
    ("(5) project_access/projects/record_shares scans", ["identity.project_access+projects scan", "identity.record_shares scan"]),
]
COUNTS = [("read_collection_records", "storage.read_collection_records"), ("parse_records_file (cache miss)", "storage.parse_records_file (cache MISS)"),
          ("get_object_state", "state.get_object_state"), ("check_permission", "perm.check_permission"), ("identity resolutions", "identity.total"),
          ("session lookups", "identity.session lookup"), ("policy load_policy", "policy.load_policy"), ("object loads (_load_module)", "exec.load_module (object import)"),
          ("execute_object", "exec.execute_object"), ("get_schema", "schema.get_schema"), ("json.loads", "json.loads"), ("json.dumps", "json.dumps"),
          ("csv.reader", "csv.reader"), ("os.stat", "os.stat"), ("os.fsync", "os.fsync"), ("os.replace", "os.replace"), ("iter_object_sources (dir scans)", "ns.iter_object_sources (dir scan)"),
          ("handler index BUILD", "fanout.handler index BUILD")]


def fmt_ms(x):
    return f"{x:9.3f}" if x < 100 else f"{x:9.1f}"


def stage_table(m: dict, top: int = 14) -> list[str]:
    wall = m["meter_wall_ms"]
    rows = sorted(m["excl_ms"].items(), key=lambda kv: -kv[1])
    out = [f"    {'stage (exclusive time)':<52}{'calls/req':>10}{'excl ms':>10}{'excl %':>8}{'incl ms':>10}{'incl %':>8}"]
    acc = 0.0
    for label, ex in rows[:top]:
        if label in ("json.loads", "json.dumps"):
            continue
        inc = m["incl_ms"].get(label, 0.0)
        acc += ex
        out.append(f"    {label:<52}{m['calls'].get(label, 0):>10.1f}{ex:>10.3f}{ex / wall * 100:>7.1f}%{inc:>10.3f}{inc / wall * 100:>7.1f}%")
    total_ex = sum(m["excl_ms"].values())
    out.append(f"    {'(all other: routing, framework, response build, python glue)':<52}{'':>10}{wall - total_ex:>10.3f}{(wall - total_ex) / wall * 100:>7.1f}%")
    return out


def report_one(out: dict, w=sys.stdout):
    P = lambda *a: print(*a, file=w)  # noqa: E731
    P(f"\n{'#' * 110}\n# {out['users']} users | {out['packages']} packages | policy rules {out['policy_rules']} | event log prefilled to {out['event_log_rows_after_prefill']} rows | "
      f"changelog prefill {out['changelog_prefill']}/collection | seed {out['seed_s']:.0f}s\n{'#' * 110}")
    P("fan-out verified:", json.dumps(out["fanout_verified"]))
    P("collection file bytes:", json.dumps(out["files"]))
    for name in out["order"]:
        c = out["cases"].get(name, {})
        wl, mt, cp = c.get("wall", {}), c.get("meter", {}), c.get("cprof", {})
        P(f"\n== {name}: {wl.get('title') or mt.get('title') or cp.get('title')}")
        for mode, r in (("wall", wl), ("meter", mt), ("cprof", cp)):
            if "FAILED" in r:
                P(f"   !! {mode} phase FAILED (this request type is NOT profiled): {r['FAILED']}")
        if "wall_ms" in wl:
            ws = wl["wall_ms"]
            P(f"   wall (bare, no profiler, n={wl['n']}):  best {ws[0]:.3f} ms   median {statistics.median(ws):.3f} ms   p90 {pct(ws, .9):.3f} ms   max {ws[-1]:.3f} ms")
        if "meter_wall_ms" in mt and "wall_ms" in wl:
            P(f"   with stage wrappers: {mt['meter_wall_ms']:.3f} ms/req (x{mt['meter_wall_ms'] / statistics.median(wl['wall_ms']):.2f} of bare median -- wrapper overhead; percentages below use this denominator)")
            for line in stage_table(mt):
                P(line)
            kn = []
            for nm, labels in KNOWN:
                inc = sum(mt["incl_ms"].get(l, 0.0) for l in labels)
                kn.append(f"{nm}: {inc:.3f} ms ({inc / mt['meter_wall_ms'] * 100:.1f}%)")
            P("   known items (inclusive, may overlap):")
            for k in kn:
                P("      " + k)
            cnt = ", ".join(f"{nm} {mt['calls'].get(l, 0):.1f}" for nm, l in COUNTS if mt["calls"].get(l, 0))
            P(f"   counts/req: {cnt}")
            P(f"   file opens/req (data+objects dirs only): read {mt['opens_r']:.1f}, write/append {mt['opens_w']:.1f}")
            P("   opens by path: " + "; ".join(f"{k} x{v:.1f}" for k, v in list(mt["open_paths"].items())[:7]))
            dyn = mt["dyn"]
            for kind in ("read_collection", "parse_file", "exec", "load_module", "get_object_state"):
                items = sorted(((k.split(':', 1)[1], v) for k, v in dyn.items() if k.startswith(kind + ':')), key=lambda kv: -kv[1])[:8]
                if items:
                    P(f"   {kind} by target: " + ", ".join(f"{k} x{v:.1f}" for k, v in items))
            cp_items = sorted(((k.split(':', 1)[1], v) for k, v in dyn.items() if k.startswith("check_permission:")), key=lambda kv: -kv[1])[:5]
            if cp_items:
                P("   check_permission by action:collection: " + ", ".join(f"{k} x{v:.1f}" for k, v in cp_items))
        if "prof_cum" in cp:
            P(f"   cProfile (n={cp['n']}, {cp['prof_wall_ms']:.3f} ms/req under profiler, {cp['prof_total_calls']:.0f} python calls/req):")
            P(f"     {'by CUMULATIVE':<92}{'calls/req':>10}{'tot ms':>9}{'cum ms':>9}")
            for r in cp["prof_cum"][:10]:
                P(f"     {r['fn'][:90]:<92}{r['calls']:>10.1f}{r['tot_ms']:>9.3f}{r['cum_ms']:>9.3f}")
            P(f"     {'by TOTAL (self) time':<92}{'calls/req':>10}{'tot ms':>9}{'cum ms':>9}")
            for r in cp["prof_tot"][:10]:
                P(f"     {r['fn'][:90]:<92}{r['calls']:>10.1f}{r['tot_ms']:>9.3f}{r['cum_ms']:>9.3f}")


def report_compare(outs: list[dict], w=sys.stdout):
    P = lambda *a: print(*a, file=w)  # noqa: E731
    sizes = [o["users"] for o in outs]
    P(f"\n{'=' * 110}\nCOMPARISON  {' vs '.join(str(s) + ' users' for s in sizes)}\n{'=' * 110}")
    P("\nWALL TIME per request, bare (no profiler/wrappers), ms.  best / median.  Status+shape checked on every response.")
    P(f"{'request':<26}" + "".join(f"{s:>9}u best{s:>9}u med" for s in sizes) + f"{'x growth (med)':>16}   status")
    for name in outs[0]["order"]:
        row, meds = f"{name:<26}", []
        stat = "ok"
        for o in outs:
            c = o["cases"].get(name, {}).get("wall", {})
            if "FAILED" in c or "wall_ms" not in c:
                row += f"{'FAILED':>14}{'':>14}"; stat = "FAILED"; meds.append(None)
            else:
                ws = c["wall_ms"]; row += f"{ws[0]:>14.3f}{statistics.median(ws):>14.3f}"; meds.append(statistics.median(ws))
        gr = f"{meds[-1] / meds[0]:.1f}x" if all(meds) else "-"
        P(row + f"{gr:>16}   {stat}")
    # page-load bundle
    P("\nPAGE-LOAD BUNDLE for /notes (server time, median ms, sum of the page's own requests; a browser would issue these)")
    bundle_names = [n for n in outs[0]["order"] if n.startswith(("page_notes", "load_", "asset_"))]
    for o in outs:
        tot = sum(statistics.median(o["cases"][n]["wall"]["wall_ms"]) for n in bundle_names if "wall_ms" in o["cases"].get(n, {}).get("wall", {}))
        assets = sum(statistics.median(o["cases"][n]["wall"]["wall_ms"]) for n in bundle_names if n.startswith("asset_") and "wall_ms" in o["cases"].get(n, {}).get("wall", {}))
        data = sum(statistics.median(o["cases"][n]["wall"]["wall_ms"]) for n in bundle_names if n.startswith("load_") and "wall_ms" in o["cases"].get(n, {}).get("wall", {}))
        pg = statistics.median(o["cases"]["page_notes"]["wall"]["wall_ms"])
        P(f"   {o['users']:>5} users: total {tot:8.1f} ms  = html {pg:7.1f} + {len([n for n in bundle_names if n.startswith('asset_')])} static assets {assets:7.1f} + {len([n for n in bundle_names if n.startswith('load_')])} data calls {data:7.1f}")
    # stage growth
    P("\nSTAGE GROWTH (exclusive ms/req from wrapper run; only stages that are >=3% of a request at some size)")
    for name in outs[0]["order"]:
        ms = [o["cases"].get(name, {}).get("meter", {}) for o in outs]
        if any("excl_ms" not in m for m in ms):
            continue
        labels = set()
        for m in ms:
            for l, v in m["excl_ms"].items():
                if v / m["meter_wall_ms"] >= 0.03 and l not in ("json.loads", "json.dumps"):
                    labels.add(l)
        if not labels:
            continue
        P(f"  {name}")
        P(f"    {'stage':<52}" + "".join(f"{s:>9}u ms{'%':>6}" for s in sizes) + f"{'calls/req':>22}   grows")
        for l in sorted(labels, key=lambda l: -ms[-1]["excl_ms"].get(l, 0)):
            vals = [m["excl_ms"].get(l, 0.0) for m in ms]
            calls = [m["calls"].get(l, 0.0) for m in ms]
            g = vals[-1] / vals[0] if vals[0] > 1e-6 else float("inf")
            flag = "SCALES" if g > 3 else ""
            P(f"    {l:<52}" + "".join(f"{v:>12.3f}{v / m['meter_wall_ms'] * 100:>5.0f}%" for v, m in zip(vals, ms)) + f"{'/'.join(f'{c:.0f}' for c in calls):>22}   {g:5.1f}x {flag}")
        other = [m["meter_wall_ms"] - sum(m["excl_ms"].values()) for m in ms]
        P(f"    {'(other / framework)':<52}" + "".join(f"{v:>12.3f}{v / m['meter_wall_ms'] * 100:>5.0f}%" for v, m in zip(other, ms)))
    P("\nPER-REQUEST COUNTS (calls/req).  columns: " + " / ".join(f"{s}u" for s in sizes))
    keys = [(nm, l) for nm, l in COUNTS]
    for name in outs[0]["order"]:
        ms = [o["cases"].get(name, {}).get("meter", {}) for o in outs]
        if any("calls" not in m for m in ms):
            continue
        parts = []
        for nm, l in keys:
            vals = [m["calls"].get(l, 0.0) for m in ms]
            if any(vals):
                parts.append(f"{nm} {'/'.join(f'{v:.0f}' for v in vals)}")
        opens_r = "/".join(f"{m['opens_r']:.0f}" for m in ms)
        opens_w = "/".join(f"{m['opens_w']:.0f}" for m in ms)
        parts.append(f"opens R {opens_r} W {opens_w}")
        P(f"  {name:<24} " + "; ".join(parts))
    P("\nKNOWN ITEMS as % of request (inclusive, bare wrapper-run wall).  columns: " + " / ".join(f"{s}u" for s in sizes))
    P(f"  {'request':<24}" + "".join(f"{nm.split(')')[0] + ')':>9}" for nm, _ in KNOWN))
    for name in outs[0]["order"]:
        ms = [o["cases"].get(name, {}).get("meter", {}) for o in outs]
        if any("incl_ms" not in m for m in ms):
            continue
        cells = []
        for nm, labels in KNOWN:
            vals = [sum(m["incl_ms"].get(l, 0.0) for l in labels) / m["meter_wall_ms"] * 100 for m in ms]
            cells.append("/".join(f"{v:.0f}" for v in vals))
        P(f"  {name:<24}" + "".join(f"{c:>9}" for c in cells))


# =====================================================================================================
# what-if: the cheapest plausible fixes, monkeypatched into THIS process only, to turn "inferred" into "measured"
# =====================================================================================================
def _replace(modname: str, attr: str, new):
    mod = sys.modules[modname]
    orig = getattr(mod, attr)
    setattr(mod, attr, new)
    patch_everywhere(orig, new)
    return (modname, attr, orig, new)


def _undo(tok):
    modname, attr, orig, new = tok
    setattr(sys.modules[modname], attr, orig)
    patch_everywhere(new, orig)


def whatif_patches():
    """name -> factory returning a list of undo tokens.  Each is the smallest obvious cache; none is wired into the server."""
    import object_permission_store
    import object_records
    import object_schemas
    import object_server

    def p_schema():
        real = object_schemas.get_schema
        cache: dict = {}

        def fast(schema, *, base_dir=object_schemas.DEFAULT_DATA_DIR, roots=None):
            if not object_schemas.validate_schema_name(schema):
                return real(schema, base_dir=base_dir, roots=roots)
            path = f"{base_dir}/schemas/{schema}.json"
            try:
                st = os.stat(path)
            except OSError:
                return real(schema, base_dir=base_dir, roots=roots)       # absent: keep the real (slow) semantics
            sig = (st.st_mtime_ns, st.st_size, st.st_ino)
            hit = cache.get(path)
            if hit is not None and hit[0] == sig:
                return hit[1]
            val = real(schema, base_dir=base_dir, roots=roots)
            cache[path] = (sig, val)
            return val
        return [_replace("object_schemas", "get_schema", fast)]

    def p_policy():
        real = object_permission_store.load_policy
        cache: dict = {}

        def fast(base_dir=object_permission_store.DEFAULT_DATA_DIR):
            path = f"{base_dir}/permissions/policy.json"
            try:
                st = os.stat(path)
            except OSError:
                return real(base_dir)
            sig = (st.st_mtime_ns, st.st_size, st.st_ino)
            hit = cache.get(path)
            if hit is not None and hit[0] == sig:
                return hit[1]
            val = real(base_dir)
            cache[path] = (sig, val)
            return val
        return [_replace("object_permission_store", "load_policy", fast)]

    def p_rollup():
        real = object_records._rollup_parents_for_source
        cache: dict = {}

        def fast(source_collection, *, base_dir, roots):
            try:
                sig = os.stat(f"{base_dir}/schemas").st_mtime_ns          # dir mtime: add/remove/atomic-replace of a schema file
            except OSError:
                return real(source_collection, base_dir=base_dir, roots=roots)
            key = (str(base_dir), source_collection)
            hit = cache.get(key)
            if hit is not None and hit[0] == sig:
                return hit[1]
            val = real(source_collection, base_dir=base_dir, roots=roots)
            cache[key] = (sig, val)
            return val
        return [_replace("object_records", "_rollup_parents_for_source", fast)]

    def p_site_hosts():
        real = object_server._site_host_records

        def fast():
            if not (Path(object_server._data_dir()) / "collections" / "site_hosts" / "records.tsv").exists():
                return []                                                  # exactly what the real one returns on CollectionNotFound
            return real()
        return [_replace("object_server", "_site_host_records", fast)]

    def p_sources():
        import object_namespace
        real = object_namespace.iter_object_sources
        cache: dict = {}

        def fast(roots=None):
            search_roots = list(roots) if roots is not None else object_namespace.get_object_roots()
            try:
                sig = []
                for r in search_roots:
                    sig.append(os.stat(r).st_mtime_ns)
                    with os.scandir(r) as it:                                # objects live one directory deep (+ users/<id>/)
                        for e in it:
                            if e.is_dir(follow_symlinks=False) and not e.name.startswith((".", "__")):
                                sig.append(e.stat().st_mtime_ns)
                                if e.name == "users":
                                    with os.scandir(e.path) as it2:
                                        sig.extend(x.stat().st_mtime_ns for x in it2 if x.is_dir(follow_symlinks=False))
                sig = tuple(sig)
            except OSError:
                return real(roots)
            key = tuple(str(r) for r in search_roots)
            hit = cache.get(key)
            if hit is not None and hit[0] == sig:
                return list(hit[1])
            val = real(roots)
            cache[key] = (sig, val)
            return list(val)
        return [_replace("object_namespace", "iter_object_sources", fast)]

    return [("get_schema stat-keyed cache", p_schema), ("load_policy stat-keyed cache", p_policy),
            ("rollup-parents memo (schemas dir mtime)", p_rollup), ("iter_object_sources cached by objects-dir mtimes", p_sources),
            ("site_hosts absent short-circuit", p_site_hosts)]


WHATIF_CASES = ["list_notes", "get_note", "note", "orderline", "payment", "page_notes", "asset_style", "search_note", "load_views_200",
                "load_nav_entries", "anon_public_rows"]
WHATIF_EQ = ["list_notes", "get_note", "load_views_200", "page_notes", "asset_style", "load_schema_notes", "search_note", "anon_public_rows"]


def whatif(args) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="profreq-wi-"))
    try:
        info = seed(tmp, args.users, args.packages)
        drv = Driver(info["tokens"])
        ctx = Ctx(drv, args.users)
        prefill_event_log(tmp)
        cases = build_cases(ctx, info["installed"])
        keep = set(WHATIF_CASES)
        cases = [c for c in cases if c.name in keep or (c.group and c.group in keep)]
        groups = case_groups(cases)
        eqcases = {c.name: c for c in build_cases(ctx, info["installed"]) if c.name in WHATIF_EQ}
        verify_fanout(ctx, tmp, info["installed"])

        def snapshot():
            out = {}
            for n, c in eqcases.items():
                r = c.run(0)
                out[n] = r[2] if r[0] == 200 else f"status {r[0]}".encode()
            return out

        a = argparse.Namespace(**vars(args)); a.budget = args.budget
        configs, tokens = [("baseline", None)], []
        for name, factory in whatif_patches():
            configs.append(("+ " + name, factory))
        results, base_snap = {}, None
        for label, factory in configs:
            if factory is not None:
                tokens += factory()
            snap = snapshot()
            if base_snap is None:
                base_snap = snap
            same = {n: (snap[n] == base_snap[n]) for n in snap}
            row = {}
            for g in groups:
                res = GroupRun(ctx, g, "wall", a).run()
                for k, v in res.items():
                    row[k] = statistics.median(v["wall_ms"]) if "wall_ms" in v else None
            results[label] = {"ms": row, "responses_identical_to_baseline": same}
            print(f"  [{args.users} users] what-if done: {label}", file=sys.stderr, flush=True)
        for t in reversed(tokens):
            _undo(t)
        return {"users": args.users, "results": results, "order": [c.name for c in cases]}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def report_whatif(outs: list[dict]):
    for o in outs:
        labels = list(o["results"])
        print(f"\nWHAT-IF (median ms, bare, cumulative patches, {o['users']} users)")
        print(f"{'request':<20}" + "".join(f"{('c' + str(i)):>10}" for i in range(len(labels))) + f"{'saved':>9}")
        for i, l in enumerate(labels):
            print(f"   c{i} = {l}")
        for n in o["order"]:
            vals = [o["results"][l]["ms"].get(n) for l in labels]
            if not all(vals):
                continue
            print(f"{n:<20}" + "".join(f"{v:>10.2f}" for v in vals) + f"{(1 - vals[-1] / vals[0]) * 100:>8.0f}%")
        last = o["results"][labels[-1]]["responses_identical_to_baseline"]
        print("   response bytes identical to baseline after all patches: " + ", ".join(f"{k}={'yes' if v else 'NO'}" for k, v in last.items()))


# =====================================================================================================
# micro-measurements for the scaling questions that a whole-request number cannot isolate
# =====================================================================================================
def best_of(fn, n=200, trials=7):
    best = 1e9
    for _ in range(trials):
        t = pc()
        for _ in range(n):
            fn()
        best = min(best, (pc() - t) / n)
    return best * 1e6


def micro(args):
    tmp = Path(tempfile.mkdtemp(prefix="profreq-micro-"))
    try:
        info = seed(tmp, 10, args.packages)
        data = tmp / "data"
        import object_events, object_permission_store, object_permissions as op, object_schemas, object_server, object_records, object_collections
        print("\nMICRO (best-of-7 trials, microseconds per call, single process, shared machine => indicative)")
        policy = object_permission_store.load_policy(data)
        subj = op.PermissionSubject(user_id="u1", roles=(), project_ids=("p2_0", "p3_0", "p4_0"), owned_project_ids=("p1_0", "p1_1"))
        row = {"id": "n1_1", "owner_id": "u1", "project_id": "p1_0", "is_public": "false", "content": "x"}
        t_full = best_of(lambda: op.check_permission(subj, "read", policy=policy, collection="notes", record=row), n=300)
        at = op.datetime.now(op.timezone.utc)
        keep = tuple(r for r in policy.rules if op._rule_is_active(r, at) and op._action_matches(r, "read") and op._resource_matches(r, collection="notes", object_id=None))
        import dataclasses
        narrow = dataclasses.replace(policy, rules=keep)
        t_narrow = best_of(lambda: op.check_permission(subj, "read", policy=narrow, collection="notes", record=row), n=300)
        print(f"  check_permission(read notes row): full policy {len(policy.rules)} rules {t_full:7.1f} us | narrowed to the {len(keep)} rules for (read, notes) {t_narrow:7.1f} us | rule scan = {(1 - t_narrow / t_full) * 100:.0f}% of the call")
        print(f"  load_policy (parse policy.json + rule_from_dict x{len(policy.rules)}): {best_of(lambda: object_permission_store.load_policy(data), n=30):9.1f} us/call")
        print(f"  get_schema('notes') warm (mtime-cached object, but 4x resolve + 3x stat per call): {best_of(lambda: object_schemas.get_schema('notes', base_dir=data), n=300):7.1f} us/call")
        print(f"  os.stat of the schema file alone: {best_of(lambda: os.stat(data / 'schemas' / 'notes.json'), n=2000):7.1f} us/call   Path.resolve(): {best_of(lambda: (data / 'schemas' / 'notes.json').resolve(strict=False), n=300):7.1f} us/call")
        n_sch = len(list((data / 'schemas').glob('*.json')))
        print(f"  schemas on disk: {n_sch}   _rollup_parents_for_source('notes') (runs on EVERY write): {best_of(lambda: object_records._rollup_parents_for_source('notes', base_dir=data, roots=None), n=20):9.1f} us/call")
        for coll in ("site_hosts", "record_shares", "project_access"):
            def rd(coll=coll):
                try:
                    object_records.read_collection_records(coll, base_dir=data)
                except Exception:
                    pass
            has_schema = (data / "schemas" / f"{coll}.json").exists(); has_rec = (data / "collections" / coll / "records.tsv").exists()
            print(f"  read_collection_records('{coll}') [schema file: {has_schema}, records file: {has_rec}]: {best_of(rd, n=5):10.1f} us/call")
        print(f"  object_collections.list_collections() (what a missing-schema collection triggers): {best_of(lambda: object_collections.list_collections(base_dir=data), n=3, trials=5):10.1f} us/call")
        # durable event log: publish cost vs rows already in the log
        print("  durable event publish vs log rows (default retention caps the log at 1000 rows):")
        ev_tmp = tmp / "evdata"
        for target in (0, 100, 500, 1000):
            f = ev_tmp / "state" / "events" / "state.tsv"
            if f.exists():
                f.unlink()
            for _ in range(target):
                object_events.publish_event("bench.x", payload={"collection": "notes", "record_id": "x", "action": "create"}, base_dir=ev_tmp, keep_count=None, keep_seconds=None)
            us = best_of(lambda: object_events.publish_event("bench.x", payload={"collection": "notes", "record_id": "x", "action": "create"}, base_dir=ev_tmp,
                                                            keep_count=target + 1000, keep_seconds=7 * 86400), n=10, trials=3)
            print(f"      log at ~{target:>4} rows: {us:9.1f} us/publish   file {f.stat().st_size / 1024:.0f} KiB")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# =====================================================================================================
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--users", type=int, default=10)
    ap.add_argument("--compare", help="comma list of sizes, e.g. 10,1000 (one subprocess per size)")
    ap.add_argument("--packages", default="full", choices=["full", "core"])
    ap.add_argument("--only", default="")
    ap.add_argument("--reps", type=int, default=100, help="max timed repetitions per request")
    ap.add_argument("--profile-reps", type=int, default=40)
    ap.add_argument("--budget", type=float, default=1.2, help="target seconds of measured work per case per phase")
    ap.add_argument("--changelog-prefill", type=int, default=0, help="pre-existing change-log entries per written collection")
    ap.add_argument("--no-cprofile", action="store_true")
    ap.add_argument("--micro", action="store_true", help="isolate scaling questions: rule scan, get_schema, policy load, event-log size")
    ap.add_argument("--whatif", action="store_true", help="re-time the hot requests with the cheapest candidate fixes monkeypatched in")
    ap.add_argument("--json", default="")
    ap.add_argument("--out", default="", help="also write the text report here")
    ap.add_argument("--from-json", default="", help="no measuring: re-print the report from saved --json file(s), comma separated")
    a = ap.parse_args()

    if a.micro:
        micro(a)
        return 0

    if a.whatif:
        outs = []
        for sz in ([int(x) for x in a.compare.split(",")] if a.compare else [a.users]):
            b = argparse.Namespace(**vars(a)); b.users = sz
            outs.append(whatif(b))
        if a.json:
            Path(a.json).write_text(json.dumps(outs))
        report_whatif(outs)
        return 0

    if a.from_json:
        outs = []
        for f in a.from_json.split(","):
            j = json.loads(Path(f).read_text())
            outs += j if isinstance(j, list) else [j]
        for o in outs:
            report_one(o)
        if len(outs) > 1:
            report_compare(outs)
        return 0

    if a.compare:
        outs = []
        for s in [int(x) for x in a.compare.split(",")]:
            jf = tempfile.mktemp(suffix=".json")
            cmd = [PY, "-I", __file__ if False else str(Path(__file__).resolve()), "--users", str(s), "--packages", a.packages, "--reps", str(a.reps),
                   "--profile-reps", str(a.profile_reps), "--budget", str(a.budget), "--changelog-prefill", str(a.changelog_prefill), "--json", jf]
            if a.only: cmd += ["--only", a.only]
            if a.no_cprofile: cmd += ["--no-cprofile"]
            subprocess.run(cmd, check=True, cwd=REPO)
            outs.append(json.loads(Path(jf).read_text())); os.unlink(jf)
        sink = open(a.out, "w") if a.out else None
        for o in outs:
            report_one(o); sink and report_one(o, sink)
        report_compare(outs); sink and report_compare(outs, sink)
        if a.json:
            Path(a.json).write_text(json.dumps(outs))
        return 0

    out = measure(a)
    if a.json:
        Path(a.json).write_text(json.dumps(out))
    else:
        report_one(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
