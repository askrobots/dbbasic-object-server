"""Anthropic requests mark the stable prefix for prompt caching.

A request renders as tools -> system -> messages, and a cache entry is a
prefix of that. The breakpoints sit on the last tool and the stable system
text; per-request text (the local time, the last page read) is a separate
system block after them. The shell used to append the current time to its
system string, which made every request's prefix unique.
"""

import json
import re

import object_ai
import object_mcp
from ai_fakes import anthropic_message, chat_server, install_fake_transport, text_block
from test_app_talk_object import SHELL_SOURCE, TALK_SOURCE
from test_object_server import request


def _capture(service="anthropic", **kwargs):
    bodies = []

    def send_http(url, headers, body):
        bodies.append(json.loads(body))
        if service == "anthropic":
            return anthropic_message([text_block("ok")])
        return 200, json.dumps({"choices": [{"message": {"content": "ok"}}],
                                "usage": {"prompt_tokens": 1, "completion_tokens": 1}}).encode()

    object_ai.run_chat(
        send_http=send_http, dispatch_tool=lambda n, a: {},
        service=service, model=kwargs.pop("model", "claude-haiku-5-5"), key="sk-test",
        message="hello", **kwargs,
    )
    return bodies[0]


def _tools(service="anthropic"):
    return object_ai.mcp_tools_as_provider_tools(
        ["global_search", "get_record"], object_mcp.TOOLS, service=service)


def test_last_tool_and_stable_system_carry_the_breakpoints():
    body = _capture(system="You are the shell.", context="Now: 12:00", tools=_tools())
    assert [("cache_control" in t) for t in body["tools"]] == [False, True]
    assert body["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert body["system"] == [
        {"type": "text", "text": "You are the shell.", "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": "Now: 12:00"},
    ]
    # Nothing in the messages carries a breakpoint.
    assert "cache_control" not in json.dumps(body["messages"])


def test_volatile_context_never_lands_before_the_cached_prefix():
    body = _capture(system="Stable.", context="Current local date/time: 12:34:56", tools=_tools())
    rendered_prefix = json.dumps(body["tools"]) + json.dumps(body["system"][0])
    assert "12:34:56" not in rendered_prefix


def test_caller_tool_definitions_are_not_mutated():
    tools = _tools()
    _capture(system="s", tools=tools)
    assert all("cache_control" not in t for t in tools)


def test_cache_off_sends_no_breakpoints():
    body = _capture(system="s", context="c", tools=_tools(), cache=False)
    assert "cache_control" not in json.dumps(body)


def test_no_system_and_no_tools_sends_no_system_field():
    body = _capture()
    assert "system" not in body and "tools" not in body


def test_openai_gets_system_and_context_as_one_system_message():
    body = _capture(service="openai", model="gpt-5-mini", system="Stable.", context="Now.",
                    tools=_tools("openai"))
    assert body["messages"][0] == {"role": "system", "content": "Stable.\n\nNow."}
    assert "cache_control" not in json.dumps(body)


def test_endpoint_passes_context_apart_from_system(tmp_path, monkeypatch):
    _, headers = chat_server(tmp_path, monkeypatch)
    seen = []
    install_fake_transport(monkeypatch, [anthropic_message([text_block("ok")])], seen)
    status, _, chat = request(
        "/api/ai/chat", method="POST", headers=headers,
        body=json.dumps({"message": "hi", "system": "Stable.", "context": "Now: 9am"}).encode(),
    )
    assert status == 200, chat
    assert seen[0]["body"]["system"][0]["text"] == "Stable."
    assert seen[0]["body"]["system"][1] == {"type": "text", "text": "Now: 9am"}


def test_shell_and_talk_send_the_time_as_context_not_inside_system():
    for source in (SHELL_SOURCE, TALK_SOURCE):
        assert re.search(r'context: "Current local date/time: " \+ new Date\(\)', source)
        assert not re.search(r'system:[^\n]*new Date\(\)', source)
        assert '" Current local date/time: " + new Date()' not in source
    assert "readerContextNote()});" in TALK_SOURCE
