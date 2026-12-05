"""Messages that misled (sims 1205): sharing off, schema PUT, operator gate."""

import json

import object_server
from test_object_server import request
from test_user_object_sharing import ADMIN, USER_1, USER_2, call, make_box

SCHEMA = {"collection": "things", "fields": [{"name": "name", "type": "string"}]}


def test_put_shares_with_sharing_off_says_sharing_is_off(tmp_path, monkeypatch):
    make_box(tmp_path, monkeypatch, enforce=False)
    monkeypatch.delenv(object_server.USER_OBJECT_SHARING_ENV)
    (tmp_path / "objects" / "users" / "1" / "noput.py").write_text(
        "def GET(request):\n    return {}\n")
    r = call("PUT", "/objects/u_1_noput?shares=true", USER_1, {"user_id": 2})
    assert r["status"] == 403, r
    assert object_server.USER_OBJECT_SHARING_ENV in r["json"]["error"]
    assert "disabled" in r["json"]["error"]
    # An unrelated PUT on an object without PUT keeps the plain 405.
    r = call("PUT", "/objects/u_1_noput", USER_1, {})
    assert r["status"] == 405, r


def test_schema_put_message_agrees_with_the_body(tmp_path, monkeypatch):
    make_box(tmp_path, monkeypatch, enforce=False)
    for _ in range(2):
        r = call("PUT", "/schemas/things", ADMIN, {"schema": SCHEMA})
        assert r["status"] == 200, r
    body = r["json"]
    assert body["version_id"] == 2 and body["schema"]["version"] == 1
    assert "history entry 2" in body["message"]
    assert "version field is 1" in body["message"]
    assert "to version 2" not in body["message"]


def test_signed_in_non_admin_is_told_the_operator_token_is_needed(tmp_path, monkeypatch):
    make_box(tmp_path, monkeypatch, enforce=False)
    for path, body in (("/schemas/things", {"schema": SCHEMA}),
                       ("/permissions/policy", {"policy": {"rules": []}})):
        r = call("PUT", path, USER_2, body)
        assert r["status"] == 401, r
        assert "operator (admin) token" in r["json"]["error"], r
        anon = call("PUT", path, None, body)
        assert anon["status"] == 401 and anon["json"]["error"] == "Unauthorized"
