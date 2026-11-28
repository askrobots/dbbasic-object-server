#!/usr/bin/env python3
"""How does the server stand up as the number of USERS grows?

Seeds U users (3 sessions each, 2 projects each, 3 project grants each, 10 owned
notes each) into a throwaway data dir with the real app-notes package installed and
permission enforcement ON, then measures, as U grows:

  health        no identity at all -- the server's own floor
  list_notes    GET /collections/notes?limit=20 as a signed-in user (row filter owner_id=$user)
  create_note   POST /collections/notes/records as a signed-in user
  8 users at once   8 different users, 4 connections each, for a few seconds (aggregate req/s)
  identity()    in-process cost of ONE identity resolution (session -> subject), no HTTP

usage: multiuser.py [--users 10,100,1000,3000] [--python PY] [--seconds 6]
needs oha. Everything lives in temp dirs and is removed.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))


def free_port() -> int:
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def seed(tmp: Path, users: int) -> list[str]:
    """Build the data dir; return one raw session token per user (first session)."""
    os.environ["DBBASIC_DATA_DIR"] = str(tmp / "data")
    import object_identity as oi
    import object_packages

    for name in ("app-projects", "app-views", "app-notes"):
        object_packages.install_package(name, root=REPO / "packages", base_dir=tmp / "data", object_roots=[tmp / "objects"])

    now = datetime.now(timezone.utc).replace(microsecond=0)
    stamp = oi._format_timestamp(now)
    expires = oi._format_timestamp(now + timedelta(days=30))
    user_rows, sessions, tokens = [], [], []
    for i in range(users):
        uid = f"u{i}"
        user_rows.append(oi.IdentityUser(user_id=uid, account_id=None, email=f"{uid}@example.test", display_name=f"User {i}",
                                         status="active", roles=(), subscriptions=(), created_at=stamp, updated_at=stamp))
        for d in range(3):                                   # three devices -> three live sessions
            token = f"tok-{i}-{d}"
            sessions.append(oi.IdentitySession(session_id=oi._new_session_id(), token_hash=oi.hash_token(token), user_id=uid, account_id=None,
                                               roles=(), subscriptions=(), label="", created_at=stamp, expires_at=expires))
            if d == 0:
                tokens.append(token)
    oi._write_users(oi.users_path(tmp / "data"), user_rows)
    oi._write_sessions(oi.sessions_path(tmp / "data"), sessions)

    rng = random.Random(1)
    coll = tmp / "data" / "collections"
    with open(coll / "projects" / "records.tsv", "a") as f:
        for i in range(users):
            for p in range(2):
                f.write(f"p{i}_{p}\tProject {i}.{p}\tseed\tactive\tu{i}\n")
    with open(coll / "project_access" / "records.tsv", "a") as f:
        for i in range(users):
            for g in range(3):
                other = (i + 1 + g) % users            # deterministic: user i can read the next 3 users' first project
                f.write(f"a{i}_{g}\tp{other}_0\tu{i}\tread\tu{other}\n")
    with open(coll / "notes" / "records.tsv", "a") as f:
        for i in range(users):
            for n in range(10):
                f.write(f"n{i}_{n}\tnote {n} of user {i}, some realistic length text\tp{i}_0\tfalse\tu{i}\n")
    return tokens


def oha(args: list[str]) -> dict:
    out = subprocess.run(["oha", "--no-tui", "--output-format", "json", *args], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def p(d: dict, q: str) -> float:
    v = d["latencyPercentiles"].get(q)          # oha reports null when too few requests finished
    return float("nan") if v is None else v * 1000


def identity_cost(tmp: Path, token: str) -> tuple[float, float]:
    """ms for one resolve_session_token and for one full _permission_identity()."""
    code = f"""
import os, sys, time
sys.path.insert(0, {str(REPO)!r})
os.environ['DBBASIC_DATA_DIR'] = {str(tmp / 'data')!r}
import object_identity, object_server
base = {str(tmp / 'data')!r}
def t(fn, n=30):
    fn(); s = time.perf_counter()
    for _ in range(n): fn()
    return (time.perf_counter() - s) / n * 1000
a = t(lambda: object_identity.resolve_session_token({token!r}, base_dir=base))
h = {{'authorization': 'Bearer ' + {token!r}}}
b = t(lambda: object_server._permission_identity(h))
print(a, b)
"""
    out = subprocess.run([PY, "-c", code], capture_output=True, text=True, cwd=REPO)
    if out.returncode:
        sys.exit(out.stderr[-800:])
    a, b = out.stdout.split()
    return float(a), float(b)


def run_one(users: int, seconds: int) -> dict:
    tmp = Path(tempfile.mkdtemp())
    try:
        (tmp / "objects").mkdir()
        tokens = seed(tmp, users)
        port = free_port(); base = f"http://127.0.0.1:{port}"
        env = {k: v for k, v in os.environ.items() if k != "DBBASIC_RATE_LIMIT_REQUESTS"}
        env.update(DBBASIC_OBJECTS_DIR=str(tmp / "objects"), DBBASIC_DATA_DIR=str(tmp / "data"), DBBASIC_ADMIN_TOKEN="admin-t",
                   DBBASIC_ENABLE_PERMISSION_ENFORCEMENT="true", DBBASIC_ALLOW_UNREADY_PERMISSION_ENFORCEMENT="true",
                   DBBASIC_MAX_CONCURRENT_REQUESTS="0", DBBASIC_MAX_CONCURRENT_EXECUTIONS="0", DBBASIC_COOKIE_SECURE="false")
        log = open(tmp / "server.log", "w")
        srv = subprocess.Popen([PY, "-m", "uvicorn", "object_server:app", "--host", "127.0.0.1", "--port", str(port),
                                "--log-level", "warning", "--no-access-log"], cwd=REPO, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            for _ in range(80):
                try: urllib.request.urlopen(base + "/health", timeout=1).read(); break
                except Exception: time.sleep(0.5)
            else:
                sys.exit("server did not start: " + (tmp / "server.log").read_text()[-600:])

            def auth(i: int) -> list[str]:
                return ["-H", f"Authorization: Bearer {tokens[i % len(tokens)]}", "-H", "Accept: application/json"]

            # sanity: the user must see exactly their own 10 notes, enforcement on
            req = urllib.request.Request(base + "/collections/notes/records?limit=200", headers={"Authorization": f"Bearer {tokens[0]}", "Accept": "application/json"})
            body = json.loads(urllib.request.urlopen(req, timeout=20).read())
            rows = body.get("records", body.get("items", []))
            expected = 10 + 10 * min(3, users - 1)          # own notes + the notes of the projects shared with u0
            if len(rows) != expected or any(r.get("owner_id") != "u0" and r.get("project_id") not in {"p1_0", "p2_0", "p3_0"} for r in rows):
                sys.exit(f"sanity failed: user u0 saw {len(rows)} notes, expected {expected}: {str(body)[:300]}")

            res: dict = {"users": users}
            res["health_p50"] = p(oha(["-n", "1500", "-c", "1", base + "/health"]), "p50")
            d = oha(["-n", "600", "-c", "1", *auth(0), base + "/collections/notes/records?limit=20"])
            if d["statusCodeDistribution"] != {"200": 600}:
                sys.exit(f"list_notes did not succeed: {d['statusCodeDistribution']}")
            res["list_p50"], res["list_rps"] = p(d, "p50"), d["summary"]["requestsPerSec"]
            # The generated form sends owner_id; without it the write is refused (403) before the server would stamp it.
            d = oha(["-n", "200", "-c", "1", "-m", "POST", "-T", "application/json", "-d", '{"content":"bench note","owner_id":"u1"}', *auth(1), base + "/collections/notes/records"])
            if d["statusCodeDistribution"] != {"201": 200}:
                sys.exit(f"create_note did not succeed: {d['statusCodeDistribution']}")
            res["create_p50"] = p(d, "p50")
            with ThreadPoolExecutor(8) as ex:
                futs = [ex.submit(oha, ["-z", f"{seconds}s", "-c", "4", *auth(i * 7 + 2), base + "/collections/notes/records?limit=20"]) for i in range(8)]
                ds = [f.result() for f in futs]
            res["x8_rps"] = sum(x["summary"]["requestsPerSec"] for x in ds)
            res["x8_p99"] = max((p(x, "p99") for x in ds), default=float("nan"))
            res["x8_err"] = sum(sum(v for k, v in x["statusCodeDistribution"].items() if k != "200") for x in ds)
            res["session_ms"], res["identity_ms"] = identity_cost(tmp, tokens[0])
            return res
        finally:
            srv.send_signal(signal.SIGTERM)
            try: srv.wait(10)
            except subprocess.TimeoutExpired: srv.kill()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    global PY
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", default="10,100,1000,3000")
    ap.add_argument("--python", default=str(REPO / ".venv-jit/bin/python"))
    ap.add_argument("--seconds", type=int, default=6)
    a = ap.parse_args()
    PY = a.python
    print(f"{'users':>6} {'health':>8} {'list':>9} {'list rps':>9} {'create':>9} {'8 users x4 conns':>28} {'identity cost, in-process':>27}")
    print(f"{'':>6} {'p50 ms':>8} {'p50 ms':>9} {'(1 conn)':>9} {'p50 ms':>9} {'agg req/s':>14} {'worst p99 ms':>12} {'err':>4} {'session ms':>12} {'whole ms':>10}")
    for u in [int(x) for x in a.users.split(",")]:
        r = run_one(u, a.seconds)
        print(f"{r['users']:>6} {r['health_p50']:>8.2f} {r['list_p50']:>9.2f} {r['list_rps']:>9.0f} {r['create_p50']:>9.2f} "
              f"{r['x8_rps']:>14.0f} {r['x8_p99']:>12.1f} {r['x8_err']:>4} {r['session_ms']:>12.2f} {r['identity_ms']:>10.2f}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
