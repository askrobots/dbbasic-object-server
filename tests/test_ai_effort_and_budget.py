"""Output budget and effort follow the tool subset, and only reach models
that accept them.

1024 output tokens was too small once models think before answering and
once builder mode writes whole objects: a create_object call cut off
mid-source arrives as a truncated tool call. Effort is a Claude 4.6+
request field; sending it to claude-haiku-4-5 or to OpenAI would be a 400
that fails the turn, so it is dropped for them, never sent.
"""

import json

import pytest

import object_ai
import object_server
from ai_fakes import anthropic_message, chat_server, install_fake_transport, text_block
from test_object_server import request

CONVERSATION = ["global_search", "list_records", "get_record", "create_record"]
BUILDER = ["global_search", "list_objects", "get_object_source", "create_object",
           "update_object_source", "execute_object"]


def test_builder_mode_is_any_subset_that_can_write_object_source():
    assert object_ai.chat_mode(CONVERSATION) == "conversation"
    assert object_ai.chat_mode(BUILDER) == "builder"
    assert object_ai.chat_mode(["update_object_source"]) == "builder"
    assert object_ai.chat_mode([]) == "conversation"
    assert object_ai.chat_mode(None) == "conversation"


@pytest.mark.parametrize("model,expected", [
    ("claude-haiku-5-5", True),
    ("claude-sonnet-5-5", True),
    ("claude-opus-5-5", True),
    ("claude-sonnet-5", True),
    ("claude-opus-4-8", True),
    ("claude-sonnet-4-6", True),
    ("claude-haiku-4-5", False),
    ("claude-sonnet-4-5", False),
    ("claude-haiku-4-5-20251001", False),   # dated snapshot ids are not read
    ("claude-mystery", False),
])
def test_effort_only_for_claude_4_6_and_later(model, expected):
    assert object_ai.model_supports_effort("anthropic", model) is expected


def test_effort_never_for_openai():
    assert object_ai.model_supports_effort("openai", "gpt-5") is False
    assert object_ai.model_supports_effort("openai", "claude-haiku-5-5") is False


def test_max_tokens_defaults_by_mode_and_stream():
    assert object_ai.resolve_max_tokens(mode="conversation") == 4096
    assert object_ai.resolve_max_tokens(mode="builder") == 8192
    assert object_ai.resolve_max_tokens(mode="builder", stream=True) == 16384
    assert object_ai.resolve_max_tokens(mode="conversation", stream=True) == 4096


def test_max_tokens_requests_are_capped():
    assert object_ai.resolve_max_tokens(100_000) == object_ai.MAX_TOKENS_CAP == 8192
    assert object_ai.resolve_max_tokens(100_000, stream=True) == 16384
    assert object_ai.resolve_max_tokens(500) == 500
    # An operator cap bounds both paths, defaults included.
    assert object_ai.resolve_max_tokens(100_000, stream=True, cap=2000) == 2000
    assert object_ai.resolve_max_tokens(mode="builder", cap=2000) == 2000
    for bad in (0, -1, "8192", True, 1.5):
        with pytest.raises(object_ai.InvalidChatRequestError):
            object_ai.resolve_max_tokens(bad)


def test_effort_defaults_by_mode_and_validates():
    assert object_ai.resolve_effort(mode="conversation") == "low"
    assert object_ai.resolve_effort(mode="builder") == "high"
    assert object_ai.resolve_effort("max", mode="conversation") == "max"
    with pytest.raises(object_ai.InvalidChatRequestError):
        object_ai.resolve_effort("extreme")


def _body(model, service="anthropic", **kwargs):
    bodies = []

    def send_http(url, headers, body):
        bodies.append(json.loads(body))
        if service == "anthropic":
            return anthropic_message([text_block("ok")])
        return 200, json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()

    object_ai.run_chat(send_http=send_http, dispatch_tool=lambda n, a: {}, service=service,
                       model=model, key="sk-test", message="hi", **kwargs)
    return bodies[0]


def test_run_chat_sends_effort_inside_output_config_for_supported_models():
    body = _body("claude-haiku-5-5", effort="low")
    assert body["output_config"] == {"effort": "low"}
    assert "effort" not in body
    for refused in ("temperature", "top_p", "top_k", "thinking"):
        assert refused not in body


def test_run_chat_drops_effort_for_models_that_refuse_it():
    assert "output_config" not in _body("claude-haiku-4-5", effort="high")
    openai = _body("gpt-5-mini", service="openai", effort="high")
    assert "output_config" not in openai and "reasoning_effort" not in openai


def test_endpoint_uses_low_effort_and_4096_for_conversation(tmp_path, monkeypatch):
    _, headers = chat_server(tmp_path, monkeypatch)
    seen = []
    install_fake_transport(monkeypatch, [anthropic_message([text_block("ok")])], seen)
    status, _, chat = request("/api/ai/chat", method="POST", headers=headers,
                              body=json.dumps({"message": "hi", "tools": CONVERSATION}).encode())
    assert status == 200, chat
    sent = seen[0]["body"]
    assert sent["model"] == "claude-haiku-5-5"   # the default
    assert sent["max_tokens"] == 4096
    assert sent["output_config"] == {"effort": "low"}


def test_endpoint_uses_high_effort_and_8192_for_builder(tmp_path, monkeypatch):
    _, headers = chat_server(tmp_path, monkeypatch)
    seen = []
    install_fake_transport(monkeypatch, [anthropic_message([text_block("ok")])], seen)
    status, _, chat = request("/api/ai/chat", method="POST", headers=headers,
                              body=json.dumps({"message": "hi", "tools": BUILDER}).encode())
    assert status == 200, chat
    assert seen[0]["body"]["max_tokens"] == 8192
    assert seen[0]["body"]["output_config"] == {"effort": "high"}


def test_endpoint_effort_and_cap_are_configurable(tmp_path, monkeypatch):
    _, headers = chat_server(tmp_path, monkeypatch)
    monkeypatch.setenv(object_server.AI_EFFORT_ENV, "medium")
    monkeypatch.setenv(object_server.AI_BUILDER_EFFORT_ENV, "xhigh")
    monkeypatch.setenv(object_server.AI_MAX_TOKENS_CAP_ENV, "3000")
    seen = []
    install_fake_transport(monkeypatch, [anthropic_message([text_block("ok")])] * 3, seen)
    for tools in (CONVERSATION, BUILDER):
        request("/api/ai/chat", method="POST", headers=headers,
                body=json.dumps({"message": "hi", "tools": tools}).encode())
    request("/api/ai/chat", method="POST", headers=headers,
            body=json.dumps({"message": "hi", "effort": "max", "max_tokens": 50}).encode())
    assert [s["body"]["output_config"]["effort"] for s in seen] == ["medium", "xhigh", "max"]
    assert [s["body"]["max_tokens"] for s in seen] == [3000, 3000, 50]


def test_endpoint_refuses_a_bad_effort_or_max_tokens(tmp_path, monkeypatch):
    _, headers = chat_server(tmp_path, monkeypatch)
    install_fake_transport(monkeypatch, [])
    for extra in ({"effort": "turbo"}, {"max_tokens": "lots"}, {"max_tokens": 0}):
        status, _, body = request("/api/ai/chat", method="POST", headers=headers,
                                  body=json.dumps({"message": "hi", **extra}).encode())
        assert status == 400, body


def test_endpoint_sends_no_effort_to_haiku_4_5(tmp_path, monkeypatch):
    _, headers = chat_server(tmp_path, monkeypatch)
    seen = []
    install_fake_transport(monkeypatch, [anthropic_message([text_block("ok")])], seen)
    status, _, _ = request(
        "/api/ai/chat", method="POST", headers=headers,
        body=json.dumps({"message": "hi", "model": "anthropic:claude-haiku-4-5",
                         "tools": BUILDER}).encode())
    assert status == 200
    assert "output_config" not in seen[0]["body"]
    assert seen[0]["body"]["max_tokens"] == 8192
