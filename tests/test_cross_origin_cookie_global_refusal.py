"""A cross-origin request that carries only the session cookie is refused by
app() for every route, before any handler runs. These handlers each had a
check of their own that could therefore never run; the tests pin the global
refusal (status and body) and that the handler is not reached."""

import json

import pytest

import object_server

from test_object_server import create_identity_session, enable_admin_token, request


HOST = "desk.example.com"
REFUSAL = {"status": "error", "error": "Cross-origin cookie request rejected"}
JSON_BODY = json.dumps({"name": "laptop"}).encode()

# (handler, method, path, body)
ROUTES = [
    ("_handle_identity_user_api_keys", "POST", "/identity/users/dan/api-keys", JSON_BODY),
    ("_handle_identity_user_api_keys", "PUT", "/identity/users/dan/api-keys/k1", JSON_BODY),
    ("_handle_identity_user_api_keys", "DELETE", "/identity/users/dan/api-keys/k1", b""),
    ("_handle_identity_user_service_keys", "PUT", "/identity/users/dan/service-keys/openai", JSON_BODY),
    ("_handle_identity_user_service_keys", "POST", "/identity/users/dan/service-keys/openai", JSON_BODY),
    ("_handle_identity_user_service_keys", "DELETE", "/identity/users/dan/service-keys/openai", b""),
    ("_handle_user_file_upload", "POST", "/api/files", b"not multipart"),
    ("_handle_ai_chat", "POST", "/api/ai/chat", b"{}"),
    ("_handle_tts", "POST", "/api/tts", b"{}"),
    ("_handle_stt", "POST", "/api/stt", b""),
    ("_handle_read", "POST", "/api/read", b"{}"),
]


@pytest.mark.parametrize(
    "handler, method, path, body", ROUTES, ids=[f"{method} {path}" for _, method, path, _ in ROUTES]
)
def test_a_cross_origin_cookie_request_is_refused_by_the_global_check(
    tmp_path, monkeypatch, handler, method, path, body
):
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(tmp_path / "data"))
    # Every feature on, so nothing but the origin stands between the request
    # and the handler's work.
    for flag in (
        object_server.USER_FILES_ENABLED_ENV,
        object_server.AI_CHAT_ENABLED_ENV,
        object_server.TTS_ENABLED_ENV,
        object_server.STT_ENABLED_ENV,
        object_server.READER_ENABLED_ENV,
    ):
        monkeypatch.setenv(flag, "true")
    enable_admin_token(monkeypatch)
    token, _ = create_identity_session({"user_id": "dan"})
    cookie = ("cookie", f"dbbasic_session={token}")

    reached = []
    real = getattr(object_server, handler)

    async def spy(*args, **kwargs):
        reached.append(handler)
        return await real(*args, **kwargs)

    monkeypatch.setattr(object_server, handler, spy)

    for origin in (("origin", "https://evil.example.com"), ("referer", "https://evil.example.com/page")):
        status, _, payload = request(path, method=method, body=body, headers=[cookie, ("host", HOST), origin])
        assert status == 403
        assert payload == REFUSAL
    assert reached == []

    # The same cookie from the box's own origin is the signed-in user at work:
    # the handler runs and gives its own answer.
    status, _, payload = request(
        path, method=method, body=body, headers=[cookie, ("host", HOST), ("origin", f"https://{HOST}")]
    )
    assert reached == [handler]
    assert payload != REFUSAL
