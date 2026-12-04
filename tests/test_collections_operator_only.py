"""GET /collections and /collections/{name} tell a signed-in user they are
operator-only, instead of 401 "Unauthorized".

A signed-in non-admin (snoop F4) got 401 "Unauthorized" from both, which
reads as "you are not signed in". They are: the route is the operator's.
That answer is now 403 with a message saying so. A request with no
credential, or one nobody could verify, still gets 401.
"""

import asyncio
import json

import pytest

import object_server


ADMIN_TOKEN = "made-up-admin-token-collections"


def call(path, headers=None):
    sent = {}

    async def run():
        scope = {
            "type": "http", "method": "GET", "path": path, "query_string": b"",
            "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        }

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                sent["status"] = message["status"]
            elif message["type"] == "http.response.body":
                sent["body"] = sent.get("body", b"") + message.get("body", b"")

        await object_server.app(scope, receive, send)

    asyncio.run(run())
    return sent["status"], json.loads(sent["body"])


@pytest.fixture(autouse=True)
def box(tmp_path, monkeypatch):
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(tmp_path / "objects"))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")
    (tmp_path / "objects" / "tools").mkdir(parents=True)
    (tmp_path / "objects" / "tools" / "cli.py").write_text("def GET(request):\n    return {}\n")


@pytest.mark.parametrize("path", ["/collections", "/collections/tools"])
def test_signed_in_non_admin_is_told_the_route_is_operator_only(path):
    status, payload = call(path, {"X-DBBasic-User-Id": "2"})

    assert status == 403
    assert payload["status"] == "error"
    assert "operator-only" in payload["error"]


@pytest.mark.parametrize("path", ["/collections", "/collections/tools"])
@pytest.mark.parametrize("headers", [None, {"Authorization": "Token not-a-real-token"}])
def test_no_credential_is_still_401(path, headers):
    status, payload = call(path, headers)

    assert status == 401
    assert payload["error"] == "Unauthorized"


@pytest.mark.parametrize("path", ["/collections", "/collections/tools"])
def test_admin_token_still_reads_them(path):
    status, payload = call(path, {"Authorization": f"Token {ADMIN_TOKEN}"})

    assert status == 200
    assert payload["status"] == "ok"
