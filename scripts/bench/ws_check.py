#!/usr/bin/env python3
"""Does /ws (realtime push) behave the same under a given server?

Starts the app on a throwaway data dir under uvicorn or granian, then checks the
protocol docs/http-api-contract.md promises, plus the things that usually break
at a server boundary: rejected anonymous sockets, abrupt disconnects, fan-out,
and shutting down cleanly with sockets still open.

  python ws_check.py --server uvicorn|granian [--python PATH] [--threads N] [--workers N]

Prints one PASS/FAIL line per check and a delivery-latency summary; exit 1 on any FAIL.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
TOKEN = "benchtoken"
AUTH = {"Authorization": f"Token {TOKEN}"}

try:
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed, InvalidStatus
except ImportError:                                    # pragma: no cover
    sys.exit("needs the `websockets` package (it is in the project venv)")


def free_port() -> int:
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def http(method: str, url: str, body: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={**AUTH, "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {}


async def ahttp(*a, **k):
    return await asyncio.to_thread(http, *a, **k)


class Server:
    def __init__(self, kind: str, python: str, workers: int, threads: int | None):
        self.kind, self.python, self.workers, self.threads = kind, python, workers, threads
        self.tmp = Path(tempfile.mkdtemp()); self.port = free_port(); self.proc = None

    @property
    def base(self) -> str: return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        subprocess.run([self.python, str(HERE / "seed_tsv.py"), str(self.tmp / "data"), str(self.tmp / "urls"),
                        self.base, "200"], check=True)
        (self.tmp / "objects").mkdir()
        if self.kind == "uvicorn":
            cmd = [self.python, "-m", "uvicorn", "object_server:app", "--host", "127.0.0.1", "--port", str(self.port),
                   "--workers", str(self.workers), "--log-level", "warning", "--no-access-log"]
        else:
            cmd = [self.python, "-m", "granian", "--interface", "asgi", "--host", "127.0.0.1", "--port", str(self.port),
                   "--workers", str(self.workers), "--log-level", "warning"]
            if self.threads:
                cmd += ["--runtime-threads", str(self.threads), "--blocking-threads", str(self.threads)]
            cmd += ["object_server:app"]
        env = {k: v for k, v in os.environ.items() if k != "DBBASIC_RATE_LIMIT_REQUESTS"}
        env.update(DBBASIC_OBJECTS_DIR=str(self.tmp / "objects"), DBBASIC_DATA_DIR=str(self.tmp / "data"),
                   DBBASIC_ADMIN_TOKEN=TOKEN, DBBASIC_COOKIE_SECURE="false")
        self.log = open(self.tmp / "server.log", "w")
        self.proc = subprocess.Popen(cmd, cwd=REPO, env=env, stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(80):
            if self.proc.poll() is not None:
                sys.exit(f"server exited during startup:\n{(self.tmp / 'server.log').read_text()[-1500:]}")
            try:
                urllib.request.urlopen(self.base + "/health", timeout=1).read(); return
            except Exception:
                time.sleep(0.5)
        sys.exit("server did not become ready")

    def stop_timed(self) -> float | None:
        """SIGTERM and time how long the server takes to exit."""
        t = time.perf_counter(); self.proc.send_signal(signal.SIGTERM)
        try:
            self.proc.wait(timeout=20); return time.perf_counter() - t
        except subprocess.TimeoutExpired:
            self.proc.kill(); self.proc.wait(); return None

    def kill(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.kill(); self.proc.wait()


results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail)); print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"   ({detail})" if detail else ""), flush=True)


async def recv_json(ws, timeout=3.0):
    return json.loads(await asyncio.wait_for(ws.recv(), timeout))


async def recv_record(ws, record_id, action, timeout=3.0):
    end = time.perf_counter() + timeout
    while time.perf_counter() < end:
        m = await recv_json(ws, max(0.05, end - time.perf_counter()))
        if m.get("type") == "record" and m.get("record_id") == record_id and m.get("action") == action:
            return m
    raise asyncio.TimeoutError


async def run_checks(srv: Server) -> None:
    uri = f"ws://127.0.0.1:{srv.port}/ws"
    coll = "bench_log"

    # 1. anonymous sockets are refused or closed
    try:
        async with connect(uri) as ws:
            try:
                await asyncio.wait_for(ws.recv(), 3); check("anonymous connection is refused", False, "got a message")
            except ConnectionClosed as e:
                check("anonymous connection is refused", True, f"closed {e.rcvd.code if e.rcvd else '?'}")
    except (InvalidStatus, ConnectionClosed, OSError) as e:
        check("anonymous connection is refused", True, type(e).__name__)

    # 2-4. welcome, subscribe, ping
    async with connect(uri, additional_headers=AUTH) as ws:
        m = await recv_json(ws); check("welcome frame after connect", m.get("type") == "welcome", str(m))
        await ws.send(json.dumps({"action": "subscribe", "collections": [coll, "not a valid name!"]}))
        m = await recv_json(ws); check("subscribe is acknowledged, invalid names dropped", m == {"type": "subscribed", "collections": [coll]}, str(m))
        await ws.send(json.dumps({"action": "ping"}))
        m = await recv_json(ws); check("ping gets pong", m.get("type") == "pong", str(m))
        await ws.send("this is not json"); await ws.send(json.dumps([1, 2]))
        await ws.send(json.dumps({"action": "ping"}))
        m = await recv_json(ws); check("garbage frames are ignored, socket stays usable", m.get("type") == "pong", str(m))

        # 5-7. created / updated / deleted signals; signal carries no body
        st, body = await ahttp("POST", f"{srv.base}/collections/{coll}/records", {"title": "ws-test", "note": "SECRET-BODY"})
        rid = body.get("record", {}).get("id")
        check("HTTP create succeeds", st == 201 and rid, f"status {st}")
        try:
            m = await recv_record(ws, rid, "create")
            check("create signal arrives", True)
            check("signal never carries the record body", "SECRET-BODY" not in json.dumps(m) and set(m) <= {"type", "collection", "record_id", "action"}, str(m))
        except asyncio.TimeoutError:
            check("create signal arrives", False, "timeout")
        await ahttp("PUT", f"{srv.base}/collections/{coll}/records/{rid}", {"title": "changed"})
        try: await recv_record(ws, rid, "update"); check("update signal arrives", True)
        except asyncio.TimeoutError: check("update signal arrives", False, "timeout")
        await ahttp("DELETE", f"{srv.base}/collections/{coll}/records/{rid}")
        try: await recv_record(ws, rid, "delete"); check("delete signal arrives", True)
        except asyncio.TimeoutError: check("delete signal arrives", False, "timeout")

        # 8. unsubscribe stops delivery
        await ws.send(json.dumps({"action": "unsubscribe", "collections": [coll]}))
        await recv_json(ws)
        _, body = await ahttp("POST", f"{srv.base}/collections/{coll}/records", {"title": "after-unsub"})
        try:
            await recv_record(ws, body["record"]["id"], "create", timeout=1.0); check("no signals after unsubscribe", False, "still delivered")
        except asyncio.TimeoutError:
            check("no signals after unsubscribe", True)

    # 9. fan-out to many clients, each exactly once
    n = 25
    sockets = [await connect(uri, additional_headers=AUTH).__aenter__() for _ in range(n)]
    try:
        for ws in sockets:
            await recv_json(ws); await ws.send(json.dumps({"action": "subscribe", "collections": [coll]})); await recv_json(ws)
        _, body = await ahttp("POST", f"{srv.base}/collections/{coll}/records", {"title": "fanout"})
        rid = body["record"]["id"]
        got = await asyncio.gather(*[recv_record(ws, rid, "create") for ws in sockets], return_exceptions=True)
        check(f"fan-out reaches all {n} clients", all(not isinstance(g, Exception) for g in got), f"{sum(not isinstance(g, Exception) for g in got)}/{n}")

        # 10. abrupt disconnects don't hurt the others or the server
        for ws in sockets[: n // 2]:
            ws.transport.abort()
        await asyncio.sleep(0.3)
        _, body = await ahttp("POST", f"{srv.base}/collections/{coll}/records", {"title": "after-abort"})
        rid = body["record"]["id"]
        live = await asyncio.gather(*[recv_record(ws, rid, "create") for ws in sockets[n // 2:]], return_exceptions=True)
        check("survivors still get signals after half the clients vanish", all(not isinstance(g, Exception) for g in live))
        st, _ = await ahttp("GET", f"{srv.base}/health")
        check("server healthy after abrupt disconnects", st == 200)

        # 11. delivery latency (sequential creates, one subscriber)
        ws = sockets[-1]
        lat = []
        for i in range(60):
            t = time.perf_counter()
            _, body = await ahttp("POST", f"{srv.base}/collections/{coll}/records", {"title": f"lat{i}"})
            await recv_record(ws, body["record"]["id"], "create")
            lat.append((time.perf_counter() - t) * 1000)
        lat.sort()
        print(f"      create->signal latency over 60 creates: median {statistics.median(lat):.1f} ms, p95 {lat[int(len(lat)*.95)-1]:.1f} ms")
        check("latency measured", True)
    finally:
        for ws in sockets:
            try: await ws.close()
            except Exception: pass

    # 12. shutdown with sockets still open
    held = [await connect(uri, additional_headers=AUTH).__aenter__() for _ in range(3)]
    for ws in held: await recv_json(ws)
    secs = await asyncio.to_thread(srv.stop_timed)
    check("clean shutdown with 3 sockets open", secs is not None and secs < 10, "did not exit in 20s" if secs is None else f"exited in {secs:.1f}s")
    for ws in held:
        try: await ws.close()
        except Exception: pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", choices=["uvicorn", "granian"], required=True)
    ap.add_argument("--python", default=str(REPO / ".venv-jit/bin/python"))
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--threads", type=int, default=None, help="granian runtime/blocking threads")
    args = ap.parse_args()
    srv = Server(args.server, args.python, args.workers, args.threads)
    print(f"== /ws under {args.server} (workers={args.workers}, threads={args.threads}) with {args.python}")
    srv.start()
    try:
        asyncio.run(run_checks(srv))
    finally:
        srv.kill()
    bad = [r for r in results if not r[1]]
    print(f"== {len(results) - len(bad)} passed, {len(bad)} failed")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
