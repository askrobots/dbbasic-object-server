"""Pool vs in-process equivalence for REAL packaged objects.

docs recommend DBBASIC_OBJECT_TIMEOUT_SECONDS=5, which makes every HTTP-invoked
object run out of process. DBBASIC_WORKER_POOL_SIZE keeps warm workers instead
of spawning an interpreter per call. These tests run the same requests through
(a) default in-process execution and (b) timeout=5 + pool size 2 and require
identical observable behaviour. Real packages (app-projects, app-views,
app-notes) are installed into tmp_path, as scripts/bench/experiments/
real_page_modes.sh does.
"""
import asyncio
import json
import re
from pathlib import Path

import pytest

import object_packages
import object_server
import object_worker_pool

PACKAGES_ROOT = Path(__file__).resolve().parents[1] / "packages"
TOKEN = "unit-test-only-admin-token"
IN_PROCESS = "in_process"
POOLED = "pooled"


def configure(monkeypatch, tmp_path, mode, *, timeout="5"):
    data_dir = tmp_path / "data"
    root = tmp_path / "objects"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(root))
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", TOKEN)
    monkeypatch.setenv("DBBASIC_ENABLE_SITE_ROUTES", "true")
    monkeypatch.delenv(object_server.TRUSTED_IN_PROCESS_OBJECTS_ENV, raising=False)
    if mode == POOLED:
        monkeypatch.setenv(object_server.OBJECT_TIMEOUT_SECONDS_ENV, timeout)
        monkeypatch.setenv(object_worker_pool.WORKER_POOL_SIZE_ENV, "2")
    else:
        monkeypatch.delenv(object_server.OBJECT_TIMEOUT_SECONDS_ENV, raising=False)
        monkeypatch.delenv(object_worker_pool.WORKER_POOL_SIZE_ENV, raising=False)
    return data_dir, root


def install_real_packages(data_dir, root):
    for name in ("app-projects", "app-views", "app-notes"):
        object_packages.install_package(
            name, root=PACKAGES_ROOT, base_dir=data_dir, object_roots=[root]
        )


async def raw_request(path, method="GET", body=b"", headers=None, accept="text/html"):
    messages = []

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        messages.append(message)

    scope_headers = [(b"accept", accept.encode())]
    for name, value in headers or []:
        scope_headers.append((name.encode("latin-1"), value.encode("latin-1")))
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": scope_headers,
        "client": ("127.0.0.1", 12345),
    }
    await object_server.app(scope, receive, send)
    start = next(m for m in messages if m["type"] == "http.response.start")
    payload = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    hdrs = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    return start["status"], hdrs, payload


def run(coro_factory):
    """One event loop for the whole scenario; always shut the pool down on it."""

    async def wrapper():
        try:
            return await coro_factory()
        finally:
            await object_server._shutdown_worker_pool()

    return asyncio.run(wrapper())


ADMIN = [("authorization", f"Token {TOKEN}")]

# Per-request values that legitimately differ between two runs.
_VOLATILE = [
    (re.compile(rb"corr_[0-9a-zA-Z_-]+"), b"CORR"),
    (re.compile(rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"), b"UUID"),
    (re.compile(rb"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z?"), b"TS"),
    (re.compile(rb'nonce="[^"]*"'), b'nonce="N"'),
]


def normalise(body):
    for pattern, repl in _VOLATILE:
        body = pattern.sub(repl, body)
    return body


def stable_headers(hdrs):
    return {k: v for k, v in hdrs.items()
            if k in ("content-type", "cache-control", "location", "www-authenticate")}


async def notes_scenario():
    return {
        "anon": await raw_request("/notes"),
        "admin": await raw_request("/notes", headers=ADMIN),
        "admin_missing": await raw_request("/notes/not-a-real-note", headers=ADMIN),
    }


def collect_notes_page(monkeypatch, tmp_path, mode):
    data_dir, root = configure(monkeypatch, tmp_path / mode, mode)
    install_real_packages(data_dir, root)
    return run(notes_scenario)


def test_real_notes_page_same_response_in_both_modes(monkeypatch, tmp_path):
    inproc = collect_notes_page(monkeypatch, tmp_path, IN_PROCESS)
    pooled = collect_notes_page(monkeypatch, tmp_path, POOLED)

    # Sanity: the admin page is a real rendered page, not an error in both modes.
    status, hdrs, body = inproc["admin"]
    assert status == 200, body[:300]
    assert "text/html" in hdrs["content-type"]
    assert len(body) > 1000

    for key in inproc:
        i_status, i_hdrs, i_body = inproc[key]
        p_status, p_hdrs, p_body = pooled[key]
        assert p_status == i_status, key
        assert stable_headers(p_hdrs) == stable_headers(i_hdrs), key
        assert normalise(p_body) == normalise(i_body), key


def test_anonymous_and_admin_differ_the_same_way_in_both_modes(monkeypatch, tmp_path):
    inproc = collect_notes_page(monkeypatch, tmp_path, IN_PROCESS)
    pooled = collect_notes_page(monkeypatch, tmp_path, POOLED)
    # Whatever anonymous gets (redirect/denial/page), it must be what in-process gives,
    # and it must not be the admin response in either mode.
    assert pooled["anon"][0] == inproc["anon"][0]
    assert (pooled["anon"][0], normalise(pooled["anon"][2])) != (
        pooled["admin"][0], normalise(pooled["admin"][2])
    ) or inproc["anon"][0] == inproc["admin"][0]


ECHO_SOURCE = """
def GET(request):
    return {"identity": request.get("_identity"), "keys": sorted(request.keys())}
"""


def collect_identity(monkeypatch, tmp_path, mode):
    data_dir, root = configure(monkeypatch, tmp_path / mode, mode)
    install_real_packages(data_dir, root)
    (root / "basics").mkdir(parents=True, exist_ok=True)
    (root / "basics" / "echo.py").write_text(ECHO_SOURCE)

    async def scenario():
        out = {}
        out["anon"] = await raw_request("/objects/basics_echo", accept="application/json")
        out["admin"] = await raw_request(
            "/objects/basics_echo", headers=ADMIN, accept="application/json"
        )
        return out

    return run(scenario)


def test_identity_payload_is_the_same_in_both_modes(monkeypatch, tmp_path):
    inproc = collect_identity(monkeypatch, tmp_path, IN_PROCESS)
    pooled = collect_identity(monkeypatch, tmp_path, POOLED)
    for key in ("anon", "admin"):
        assert pooled[key][0] == inproc[key][0], key
        if inproc[key][0] == 200:
            i = json.loads(inproc[key][2])
            p = json.loads(pooled[key][2])
            assert p == i, key
    admin = json.loads(pooled["admin"][2])
    assert admin["identity"]["auth_method"]
    if inproc["anon"][0] == 200:
        assert json.loads(pooled["anon"][2])["identity"] != admin["identity"]


def test_pool_picks_up_source_edit_of_real_page_object(monkeypatch, tmp_path):
    """Live edit on a packaged object (site_view_render) between two requests."""
    results = {}
    for mode in (IN_PROCESS, POOLED):
        data_dir, root = configure(monkeypatch, tmp_path / mode, mode)
        install_real_packages(data_dir, root)
        source = next(root.rglob("view_render.py"))
        marker = "<!-- live-edit-marker -->"

        async def scenario(source=source, marker=marker):
            first = await raw_request("/notes", headers=ADMIN)
            text = source.read_text()
            source.write_text(text + f"\n\n_LIVE_EDIT = {marker!r}\n" + _patch_tail(marker))
            second = await raw_request("/notes", headers=ADMIN)
            return first, second, marker

        first, second, marker = run(scenario)
        results[mode] = (first, second, marker)

    for mode, (first, second, marker) in results.items():
        assert first[0] == 200 and second[0] == 200, mode
        assert marker.encode() not in first[2], mode
        assert marker.encode() in second[2], f"{mode}: source edit not picked up"


def _patch_tail(marker):
    # Wrap the module's GET so the rendered HTML carries the marker.
    return (
        "_orig_GET = GET\n"
        "def GET(request):\n"
        "    result = _orig_GET(request)\n"
        "    if isinstance(result, dict):\n"
        "        for key in ('html', 'body', 'content'):\n"
        "            if isinstance(result.get(key), str):\n"
        "                result[key] = result[key] + _LIVE_EDIT\n"
        "                break\n"
        "    elif isinstance(result, str):\n"
        "        result = result + _LIVE_EDIT\n"
        "    return result\n"
    )


def test_raising_object_returns_same_error_shape(monkeypatch, tmp_path):
    out = {}
    for mode in (IN_PROCESS, POOLED):
        data_dir, root = configure(monkeypatch, tmp_path / mode, mode)
        (root / "basics").mkdir(parents=True, exist_ok=True)
        (root / "basics" / "broken.py").write_text(
            "def GET(request):\n    raise RuntimeError('boom')\n"
        )

        async def scenario():
            return await raw_request("/objects/basics_broken", accept="application/json")

        status, hdrs, body = run(scenario)
        payload = json.loads(body)
        # The traceback embeds the (per-mode) tmp path; everything else must match.
        payload["error"] = payload["error"].replace(str(tmp_path / mode), "<ROOT>")
        out[mode] = (status, hdrs["content-type"], payload)

    i, p = out[IN_PROCESS], out[POOLED]
    assert p[0] == i[0] == 500
    assert p[1] == i[1]
    assert set(p[2]) == set(i[2])
    assert p[2]["status"] == i[2]["status"] == "error"
    assert "RuntimeError: boom" in p[2]["error"]
    assert "RuntimeError: boom" in i[2]["error"]
    assert p[2]["error"] == i[2]["error"]


def test_timeout_returns_504_and_pool_keeps_serving(monkeypatch, tmp_path):
    """Two claims, kept apart so neither rests on how fast the CPU is.

    1. The timeout fires: with a 0.5 s timeout, a handler that would sleep a
       minute is cut off with a 504 that names the timeout, twice (killing
       both workers of the pool).
    2. The pool keeps serving afterwards: the killed workers are replaced and
       the next requests succeed.

    The second claim used to run under the same 0.5 s timeout, which also has
    to cover a freshly started worker's first request (imports, loading the
    object). On a slower CPU under load that alone took over 0.5 s, and the
    test failed with the pool working perfectly. The timeout is read per
    request, so claim 2 runs under the documented 5 s: what it checks is that
    the pool serves at all after its workers were killed, not how fast a
    cold worker starts.
    """
    data_dir, root = configure(monkeypatch, tmp_path, POOLED, timeout="0.5")
    install_real_packages(data_dir, root)
    (root / "basics").mkdir(parents=True, exist_ok=True)
    (root / "basics" / "slow.py").write_text(
        "import time\n\ndef GET(request):\n    time.sleep(60)\n    return {'ok': True}\n"
    )
    (root / "basics" / "fast.py").write_text("def GET(request):\n    return {'ok': True}\n")

    async def scenario():
        slow = await raw_request("/objects/basics_slow", accept="application/json")
        slow_again = await raw_request("/objects/basics_slow", accept="application/json")
        monkeypatch.setenv(object_server.OBJECT_TIMEOUT_SECONDS_ENV, "5")
        fast = await raw_request("/objects/basics_fast", accept="application/json")
        page = await raw_request("/notes", headers=ADMIN)
        return slow, slow_again, fast, page

    slow, slow_again, fast, page = run(scenario)
    assert slow[0] == 504 and slow_again[0] == 504
    assert json.loads(slow[2])["error"] == (
        "Execution failed: GET timed out for object basics_slow after 0.5 seconds"
    )
    assert json.loads(slow_again[2])["error"] == (
        "Execution failed: GET timed out for object basics_slow after 0.5 seconds"
    )
    assert fast[0] == 200 and json.loads(fast[2]) == {"ok": True}
    assert page[0] == 200 and b"<" in page[2]
