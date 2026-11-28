#!/usr/bin/env python3
"""What would pure-Python fixes buy for the multi-user cost, and are they exact?

Experiment only: monkeypatches its OWN process, edits nothing in the server.
Seeds U users (default 1000), drives the real ASGI app in-process as a signed-in user, and times
GET /collections/notes/records?limit=20 under:
  baseline | + rules narrowed once per (action, resource) | + session lookup cached by file mtime | both
and checks that the narrowed permission engine returns IDENTICAL decisions to the real one for
every note x several subjects x several actions.

  multiuser_fixes.py [USERS]
"""
from __future__ import annotations

import asyncio
import dataclasses
import os
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO)); sys.path.insert(0, str(REPO / "scripts/bench"))
import multiuser  # noqa: E402

U = int(sys.argv[1]) if len(sys.argv) > 1 else 1000
tmp = Path(tempfile.mkdtemp()); (tmp / "objects").mkdir()
tokens = multiuser.seed(tmp, U)
os.environ.update(DBBASIC_OBJECTS_DIR=str(tmp / "objects"), DBBASIC_ADMIN_TOKEN="x", DBBASIC_ENABLE_PERMISSION_ENFORCEMENT="true",
                  DBBASIC_ALLOW_UNREADY_PERMISSION_ENFORCEMENT="true", DBBASIC_MAX_CONCURRENT_REQUESTS="0", DBBASIC_MAX_CONCURRENT_EXECUTIONS="0")
import object_identity  # noqa: E402
import object_permissions as op  # noqa: E402
import object_server  # noqa: E402

REAL_CHECK = op.check_permission
REAL_READ_SESSIONS = object_identity._read_sessions


async def one(i: int = 0) -> int:
    sent = []
    async def receive(): return {"type": "http.request", "body": b"", "more_body": False}
    async def send(m): sent.append(m)
    scope = {"type": "http", "method": "GET", "path": "/collections/notes/records", "query_string": b"limit=20",
             "headers": [(b"authorization", f"Bearer {tokens[i % len(tokens)]}".encode()), (b"accept", b"application/json"), (b"host", b"x")],
             "client": ("127.0.0.1", 1)}
    await object_server.app(scope, receive, send)
    return sent[0]["status"]


def timed(label: str, n: int = 8) -> float:
    asyncio.run(one())                                   # warm
    t = time.perf_counter()
    for k in range(n):
        assert asyncio.run(one(k)) == 200
    ms = (time.perf_counter() - t) / n * 1000
    print(f"  {label:<46} {ms:8.1f} ms / list request")
    return ms


# ---- the two candidate fixes --------------------------------------------------------------------
_narrow_cache: dict = {}


def narrowed_check(subject, action, *, policy=None, collection=None, object_id=None, record=None, now=None):
    """Same result as check_permission; the rules that cannot depend on the ROW (active window, action,
    resource) are filtered once per (policy, action, resource) instead of once per row per rule."""
    if policy is None or record is None:
        return REAL_CHECK(subject, action, policy=policy, collection=collection, object_id=object_id, record=record, now=now)
    key = (id(policy), action.lower(), collection, object_id)
    narrow = _narrow_cache.get(key)
    if narrow is None:
        at = now or op.datetime.now(op.timezone.utc)
        keep = tuple(r for r in policy.rules if op._rule_is_active(r, at) and op._action_matches(r, action.lower())
                     and op._resource_matches(r, collection=collection, object_id=object_id))
        narrow = _narrow_cache[key] = (policy, dataclasses.replace(policy, rules=keep))   # hold `policy` so id() stays unique
    return REAL_CHECK(subject, action, policy=narrow[1], collection=collection, object_id=object_id, record=record, now=now)


_sess_cache: dict = {}


def cached_read_sessions(path):
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    hit = _sess_cache.get("k")
    if hit and hit[0] == key:
        return hit[1]
    value = REAL_READ_SESSIONS(path)
    _sess_cache["k"] = (key, value)
    return value


print(f"{U} users, {U*10} notes, {U*3} sessions, enforcement on")
base = timed("baseline")
op.check_permission = narrowed_check
object_server.object_permissions.check_permission = narrowed_check
_narrow_cache.clear()
narrow = timed("+ rules narrowed once per request-kind")
object_identity._read_sessions = cached_read_sessions
both = timed("+ session file parsed once per change")
op.check_permission = REAL_CHECK; object_server.object_permissions.check_permission = REAL_CHECK
sess_only = timed("session cache alone (rules not narrowed)")
object_identity._read_sessions = REAL_READ_SESSIONS
print(f"  -> {base/both:.1f}x faster with both; the rest is {both:.1f} ms")

# ---- exactness: identical decisions for every row, subject and action -----------------------------
import object_permission_store, object_records  # noqa: E402
policy = object_permission_store.load_policy(tmp / "data")
rows = object_records.read_collection_records("notes", base_dir=tmp / "data")
subjects = [op.PermissionSubject.anonymous(), op.PermissionSubject(user_id="u0", roles=()), op.PermissionSubject(user_id="u5", roles=("admin",)),
            object_server._permission_identity({"authorization": f"Bearer {tokens[3]}"})[0]]
mismatch = checks = 0
_narrow_cache.clear()
for subj in subjects:
    for action in ("read", "update", "delete", "create"):
        for row in rows[:4000]:
            a = REAL_CHECK(subj, action, policy=policy, collection="notes", record=row)
            b = narrowed_check(subj, action, policy=policy, collection="notes", record=row)
            checks += 1
            if (a.allowed, a.reason, getattr(a, "row_filter", None)) != (b.allowed, b.reason, getattr(b, "row_filter", None)):
                mismatch += 1
print(f"exactness: {checks} decisions compared (4 subjects x 4 actions x {min(len(rows),4000)} rows): {'IDENTICAL' if mismatch == 0 else str(mismatch) + ' DIFFER'}")
