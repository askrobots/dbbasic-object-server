"""Tests for scripts/migrate_from_object_primitive.py against a fake old server."""
import hashlib
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "migrate_from_object_primitive.py"
spec = importlib.util.spec_from_file_location("migrate_tool", SCRIPT)
mig = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mig)

SECRET = "Basic c3VwZXItc2VjcmV0LXZhbHVl"


def _src(n):
    return f"def GET(request):\n    return {{'n': {n}}}\n"


def _versions(oid):
    return [
        {"version_id": i, "timestamp": f"2026-01-0{i}T10:00:00", "author": a, "message": m,
         "content": _src(i)}
        for i, (a, m) in enumerate([("system", "Initial version"), ("alice", "tweak"), ("bob", "again")], 1)
    ]


def make_fixture():
    objs = {
        "basics_counter": ("basics/counter.py", "system", {"count": 7, "name": "hello", "ratio": 1.5}),
        "tools_scan_ingest": ("tools/scan_ingest.py", "system", {"cfg": {"a": [1, 2]}, "flag": True}),
        "u_1_deals": ("users/1/deals.py", "1", {"stage": "won", "amount": 120}),
        "demo_stateless": ("demo/stateless.py", "system", {}),
        "demo_other": ("demo/other.py", "system", {"x": "y"}),
    }
    out = {}
    for oid, (path, owner, state) in objs.items():
        vs = _versions(oid)
        out[oid] = {"path": path, "owner": owner, "state": state, "versions": vs, "source": vs[-1]["content"]}
    return out


@pytest.fixture
def old_server():
    fixture = make_fixture()
    # "limit": answer HTTP 429 to requests number `from`..`from + count - 1`
    # (1-based), phrased the way the old server does.
    seen = {"writes": 0, "auths": [], "requests": 0, "limited": 0, "limit": None}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, headers=()):
            data = json.dumps(body).encode()
            self.send_response(code)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            seen["auths"].append(self.headers.get("Authorization"))
            if self.headers.get("Authorization") != SECRET:
                return self._send(401, {"error": "Authentication required"})
            seen["requests"] += 1
            limit = seen["limit"]
            if limit and limit["from"] <= seen["requests"] < limit["from"] + limit["count"]:
                seen["limited"] += 1
                secs = limit.get("seconds", 17)
                headers = [("Retry-After", str(secs))] if limit.get("header", True) else []
                text = limit.get("text", f"Rate limit exceeded. Try again in {secs} seconds.")
                return self._send(429, {"error": text}, headers)
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path == "/objects":
                return self._send(200, {"status": "ok", "count": len(fixture), "objects": [
                    {"object_id": k, "path": v["path"], "file": "x/" + v["path"], "owner": v["owner"]}
                    for k, v in fixture.items()]})
            oid = u.path.split("/objects/")[1]
            o = fixture.get(oid)
            if o is None:
                return self._send(404, {"error": "nope"})
            if "version" in q:
                v = next(v for v in o["versions"] if v["version_id"] == int(q["version"]))
                return self._send(200, {"status": "ok", "version": {**v, "hash": "h"}})
            if "versions" in q:
                return self._send(200, {"status": "ok", "versions": [
                    {k: v[k] for k in ("version_id", "timestamp", "author", "message")}
                    for v in reversed(o["versions"])]})
            if "state" in q:
                return self._send(200, {"status": "ok", "state": o["state"]})
            return self._send(200, {"status": "ok", "source": o["source"]})

        def do_POST(self):
            seen["writes"] += 1
            self._send(405, {})

        do_PUT = do_DELETE = do_POST

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", fixture, seen
    srv.shutdown()


@pytest.fixture
def env(tmp_path, monkeypatch, old_server):
    monkeypatch.setenv("OLD_AUTH", SECRET)
    url, fixture, seen = old_server
    lines = []

    def run(*extra):
        lines.clear()
        rc = mig.main(["--old-url", url, "--auth-env", "OLD_AUTH",
                       "--objects-dir", str(tmp_path / "objects"), "--data-dir", str(tmp_path / "data"),
                       "--report", str(tmp_path / "report.json"), *extra], out=lines.append)
        return rc, "\n".join(lines)

    return run, tmp_path, fixture, seen


def test_dry_run_writes_nothing(env):
    run, tmp, fixture, seen = env
    rc, out = run()
    assert rc == 0 and "DRY RUN" in out and "create=5" in out
    assert not (tmp / "objects").exists() and not (tmp / "data").exists()
    assert json.loads((tmp / "report.json").read_text())["apply"] is False
    assert seen["writes"] == 0


def test_apply_copies_everything_and_verifies(env):
    run, tmp, fixture, _ = env
    rc, out = run("--apply")
    assert rc == 0, out
    assert "5 match, 0 mismatch" in out
    assert (tmp / "objects/basics/counter.py").read_text() == fixture["basics_counter"]["source"]
    assert (tmp / "objects/users/1/deals.py").exists()
    import object_state, object_versions
    assert object_state.get_object_state("basics_counter", tmp / "data") == {"count": 7, "name": "hello", "ratio": 1.5}
    st = object_state.get_object_state("tools_scan_ingest", tmp / "data")
    assert st["flag"] == "true" and json.loads(st["cfg"]) == {"a": [1, 2]}
    hist = object_versions.VersionManager(tmp / "data").get_history("u_1_deals")
    assert [(v["version_id"], v["author"], v["message"]) for v in reversed(hist)] == [
        (1, "system", "Initial version"), (2, "alice", "tweak"), (3, "bob", "again")]
    assert hist[0]["timestamp"] == "2026-01-03T10:00:00"
    assert object_versions.VersionManager(tmp / "data").get_version("u_1_deals", 2)["content"] == _src(2)


def test_rerun_is_noop(env):
    run, tmp, *_ = env
    run("--apply")
    before = {p: p.read_bytes() for p in tmp.rglob("*") if p.is_file() and p.name != "report.json"}
    rc, out = run("--apply")
    assert rc == 0 and "identical=5" in out
    after = {p: p.read_bytes() for p in tmp.rglob("*") if p.is_file() and p.name != "report.json"}
    assert before == after


def test_conflict_skipped_then_overwritten(env):
    run, tmp, fixture, _ = env
    (tmp / "objects/basics").mkdir(parents=True)
    (tmp / "objects/basics/counter.py").write_text("def GET(r):\n    return 'mine'\n")
    rc, out = run("--apply")
    assert "conflict=1" in out and "create=4" in out
    assert (tmp / "objects/basics/counter.py").read_text().endswith("'mine'\n")
    rc, out = run("--apply", "--overwrite")
    assert rc == 0 and "overwrite=1" in out and "mismatch" in out and "0 mismatch" in out
    assert (tmp / "objects/basics/counter.py").read_text() == fixture["basics_counter"]["source"]


def test_selection_flags(env):
    run, tmp, *_ = env
    _, out = run("--only", "tools_*", "--only", "users/*")
    assert "2 object(s) selected" in out
    _, out = run("--exclude", "demo_*")
    assert "3 object(s) selected" in out
    run("--apply", "--only", "basics_counter")
    assert (tmp / "objects/basics/counter.py").exists()
    assert not (tmp / "objects/tools").exists()


def test_auth_header_never_printed_and_required(env, capsys, tmp_path):
    run, tmp, _, seen = env
    rc, out = run("--apply")
    assert SECRET not in out and "c3VwZXI" not in out
    assert SECRET not in (tmp / "report.json").read_text()
    assert set(seen["auths"]) == {SECRET}
    # wrong auth: reports an error, exit non-zero, secret still not echoed
    lines = []
    rc = mig.main(["--old-url", f"http://127.0.0.1:1", "--auth-env", "OLD_AUTH",
                   "--objects-dir", str(tmp / "o2"), "--data-dir", str(tmp / "d2"),
                   "--report", str(tmp / "r2.json")], out=lines.append)
    assert rc == 2 and SECRET not in "\n".join(lines)


def test_unstorable_state_value_is_an_error_not_a_write(env, old_server):
    run, tmp, fixture, _ = env
    fixture["demo_other"]["state"] = {"x": "line1\nline2"}
    rc, out = run("--apply")
    assert rc == 1 and "error" in out
    assert not (tmp / "objects/demo/other.py").exists()
    assert (tmp / "objects/basics/counter.py").exists()


# ---------------------------------------------------------------- HTTP 429

@pytest.fixture
def sleeps(monkeypatch):
    """Record the tool's waits instead of sleeping."""
    slept = []
    monkeypatch.setattr(mig.time, "sleep", slept.append)
    return slept


def _requests_for_one_pass(env):
    run, _, _, seen = env
    run()
    return seen["requests"]


def test_rate_limit_delay_reads_header_then_text_then_default():
    assert mig.rate_limit_delay("42", "") == 42
    assert mig.rate_limit_delay(None, '{"error": "Rate limit exceeded. Try again in 17 seconds."}') == 17
    assert mig.rate_limit_delay("9", "Try again in 17 seconds.") == 9
    assert mig.rate_limit_delay("Wed, 21 Oct 2026 07:28:00 GMT", "Try again in 1 second.") == 1
    assert mig.rate_limit_delay(None, "slow down") == mig.RATE_LIMIT_FALLBACK_WAIT
    assert mig.rate_limit_delay("-5", "") == mig.RATE_LIMIT_FALLBACK_WAIT


def test_429_during_verify_is_waited_out_and_retried(env, sleeps):
    run, tmp, fixture, seen = env
    per_pass = _requests_for_one_pass(env)
    # the first three requests of the verify pass are refused
    seen["requests"] = 0
    seen["limit"] = {"from": per_pass + 1, "count": 3, "seconds": 17}
    rc, out = run("--apply")
    assert rc == 0, out
    assert seen["limited"] == 3 and sleeps == [18.0, 18.0, 18.0]
    assert "5 match, 0 mismatch, 0 could not verify" in out
    assert "MISMATCH" not in out and "COULD NOT VERIFY" not in out
    assert "waiting 18s" in out and "waited 54s in total" in out
    report = json.loads((tmp / "report.json").read_text())
    assert report["unverified"] == {} and all(v == [] for v in report["verify"].values())


def test_429_wait_comes_from_the_text_when_there_is_no_header(env, sleeps):
    run, _, _, seen = env
    seen["limit"] = {"from": 2, "count": 1, "seconds": 23, "header": False}
    rc, out = run()
    assert rc == 0 and sleeps == [24.0] and "create=5" in out


def test_429_past_the_wait_budget_is_could_not_verify_not_mismatch(env, sleeps):
    run, tmp, fixture, seen = env
    per_pass = _requests_for_one_pass(env)
    seen["requests"] = 0
    seen["limit"] = {"from": per_pass + 1, "count": 10 ** 6, "seconds": 30}
    rc, out = run("--apply", "--rate-limit-wait", "70")
    assert rc == 3, out
    assert sleeps == [31.0, 31.0]                       # 62s spent, a third wait would pass 70s
    assert "verified 0 object(s): 0 match, 0 mismatch, 5 could not verify" in out
    assert out.count("COULD NOT VERIFY") == 5 and "MISMATCH" not in out and "HTTP 429" in out
    report = json.loads((tmp / "report.json").read_text())
    assert report["verify"] == {} and len(report["unverified"]) == 5
    # the copy itself happened; a later run verifies it
    assert (tmp / "objects/basics/counter.py").read_text() == fixture["basics_counter"]["source"]
    seen["limit"] = None
    rc, out = run("--apply")
    assert rc == 0 and "5 match, 0 mismatch, 0 could not verify" in out


def test_429_unverified_objects_are_never_counted_as_match(env, sleeps):
    run, tmp, fixture, seen = env
    per_pass = _requests_for_one_pass(env)
    # verify re-reads 5 objects; refuse everything after the first object's reads
    per_object = (per_pass - 1) // 5
    seen["requests"] = 0
    seen["limit"] = {"from": per_pass + per_object + 1, "count": 10 ** 6}
    rc, out = run("--apply", "--rate-limit-wait", "0")
    assert rc == 3 and sleeps == []
    assert "verified 1 object(s): 1 match, 0 mismatch, 4 could not verify" in out


def test_real_mismatch_still_exits_1_and_wins_over_could_not_verify(env, sleeps):
    run, tmp, fixture, seen = env
    per_pass = _requests_for_one_pass(env)
    per_object = (per_pass - 1) // 5
    run("--apply")
    (tmp / "objects/basics/counter.py").write_text("def GET(r):\n    return 'changed'\n")
    real = mig.plan_object
    # plan sees it as identical, so nothing is rewritten and verify must catch it
    mig_plan = lambda old, target, oid, overwrite: {**real(old, target, oid, True), "action": "identical"}
    seen["requests"] = 0
    seen["limit"] = {"from": per_pass + per_object + 1, "count": 10 ** 6}
    import unittest.mock
    with unittest.mock.patch.object(mig, "plan_object", mig_plan):
        rc, out = run("--apply", "--rate-limit-wait", "0")
    assert rc == 1
    assert "MISMATCH basics_counter: source hash differs" in out
    assert "0 match, 1 mismatch, 4 could not verify" in out


def test_429_on_the_listing_past_the_budget_exits_2(env, sleeps):
    run, _, _, seen = env
    seen["limit"] = {"from": 1, "count": 10 ** 6, "seconds": 40}
    rc, out = run("--rate-limit-wait", "10")
    assert rc == 2 and "HTTP 429" in out and sleeps == []
