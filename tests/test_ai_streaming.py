"""Streamed turns: text arrives as it is written, tools still run between
rounds, and a tool never runs on input that did not finish assembling.

Every stream here is canned server-sent-event bytes (tests/ai_fakes.py),
split into small deltas so the parser has to reassemble text and tool
JSON exactly as it would from the provider.
"""

import json

import pytest

import object_ai
import object_mcp
from ai_fakes import anthropic_message, sse, sse_stream, text_block


def _stream_run(streams, *, dispatched=None, sent=None, events=None, **kwargs):
    def send_http_stream(url, headers, body):
        if sent is not None:
            sent.append(json.loads(body))
        return 200, iter(streams.pop(0))

    def send_http(url, headers, body):
        raise AssertionError("a streamed anthropic turn must not use send_http")

    def dispatch_tool(name, arguments):
        if dispatched is not None:
            dispatched.append((name, arguments))
        return {"http_status": 200, "response": {"results": ["n1"]}}

    def on_event(kind, data):
        if events is not None:
            events.append((kind, data))

    kwargs.setdefault("tools", object_ai.mcp_tools_as_provider_tools(
        ["global_search", "get_record"], object_mcp.TOOLS, service="anthropic"))
    return object_ai.run_chat(
        send_http=send_http, send_http_stream=send_http_stream, dispatch_tool=dispatch_tool,
        on_event=on_event, stream=True, service="anthropic", model="claude-haiku-5-5",
        key="sk-test", message="hi", **kwargs)


def test_iter_sse_follows_the_framing():
    lines = [b": comment\n", b"event: a\n", b"data: {\"x\":\n", b"data: 1}\n", b"\n",
             b"data: plain\r\n", b"\r\n", b"event: tail\n", b"data: last\n"]
    assert list(object_ai.iter_sse(lines)) == [
        ("a", '{"x":\n1}'), ("message", "plain"), ("tail", "last")]


def test_text_streams_as_deltas_and_the_reply_is_the_whole_text():
    events, sent = [], []
    result = _stream_run([sse_stream([("text", "Hello there, how can I help?")])],
                         events=events, sent=sent)
    deltas = [data["text"] for kind, data in events if kind == "text"]
    assert len(deltas) > 1
    assert "".join(deltas) == "Hello there, how can I help?"
    assert result["reply"] == "Hello there, how can I help?"
    assert result["stop_reason"] == "end_turn"
    assert sent[0]["stream"] is True


def test_usage_takes_message_delta_totals_over_message_start():
    result = _stream_run([sse_stream(
        [("text", "hi")],
        usage={"input_tokens": 40, "output_tokens": 1, "cache_read_input_tokens": 900,
               "cache_creation_input_tokens": 0},
        final_usage={"output_tokens": 25},
    )])
    assert result["usage"]["input_tokens"] == 40
    assert result["usage"]["output_tokens"] == 25          # cumulative, not 26
    assert result["usage"]["cache_read_input_tokens"] == 900
    assert result["usage"]["largest_prompt_tokens"] == 940


def test_tools_run_between_streamed_rounds():
    events, dispatched, sent = [], [], []
    result = _stream_run([
        sse_stream([("thinking", "I should search.", "sig-abc"),
                    ("text", "Let me look."),
                    ("tool", "global_search", json.dumps({"query": "flywheel", "limit": 3}),
                     "toolu_1")],
                   stop_reason="tool_use"),
        sse_stream([("text", "Found one note.")]),
    ], events=events, dispatched=dispatched, sent=sent)

    assert dispatched == [("global_search", {"query": "flywheel", "limit": 3})]
    assert result["reply"] == "Found one note."
    assert result["rounds"] == 2
    assert result["tool_calls"] == [{"name": "global_search",
                                     "arguments": {"query": "flywheel", "limit": 3},
                                     "http_status": 200}]
    kinds = [kind for kind, _ in events]
    assert kinds.index("tool_call") > kinds.index("text")
    assert kinds[-1] == "text"     # round two's text comes after the tool ran

    # Round two sends round one's content back whole: the thinking block
    # with its signature, the text, and the tool_use with parsed input.
    assistant = sent[1]["messages"][-2]
    assert assistant["role"] == "assistant"
    assert assistant["content"][0] == {"type": "thinking", "thinking": "I should search.",
                                       "signature": "sig-abc"}
    assert assistant["content"][1] == {"type": "text", "text": "Let me look."}
    assert assistant["content"][2]["input"] == {"query": "flywheel", "limit": 3}
    tool_result = sent[1]["messages"][-1]["content"][0]
    assert tool_result["tool_use_id"] == "toolu_1" and "is_error" not in tool_result


@pytest.mark.parametrize("raw,problem", [
    ('{"query": "flyw', "not valid JSON"),
    ('["query"]', "not a JSON object"),
])
def test_malformed_tool_json_is_never_dispatched(raw, problem):
    dispatched, sent = [], []
    result = _stream_run([
        sse_stream([("tool", "global_search", raw, "toolu_bad")], stop_reason="tool_use"),
        sse_stream([("text", "Sorry, retrying failed.")]),
    ], dispatched=dispatched, sent=sent)
    assert dispatched == []
    [entry] = result["tool_calls"]
    assert entry["http_status"] == 400 and entry["error"] == "invalid_arguments"
    tool_result = sent[1]["messages"][-1]["content"][0]
    assert tool_result["is_error"] is True
    assert problem in tool_result["content"]
    # What goes back as the assistant's tool_use is still a valid object.
    assert sent[1]["messages"][-2]["content"][0]["input"] == {}


def test_a_tool_with_no_arguments_streams_no_fragments_and_still_runs():
    dispatched = []
    _stream_run([
        sse_stream([("tool", "global_search", "", "toolu_2")], stop_reason="tool_use"),
        sse_stream([("text", "ok")]),
    ], dispatched=dispatched)
    assert dispatched == [("global_search", {})]


def test_max_tokens_mid_tool_runs_nothing_and_says_cut_off():
    dispatched = []
    result = _stream_run([sse_stream(
        [("text", "Writing the object"), ("tool", "global_search", '{"query": "fl', "toolu_3")],
        stop_reason="max_tokens")], dispatched=dispatched, max_tokens=16384)
    assert dispatched == []
    assert result["cut_off"] is True
    assert "16384-token" in result["reply"]


def test_streamed_refusal_replaces_whatever_text_had_arrived():
    events = []
    result = _stream_run([sse_stream(
        [("text", "Sure, step one")], stop_reason="refusal",
        stop_details={"category": "cyber", "explanation": "Not this."})], events=events)
    assert any(kind == "text" for kind, _ in events)        # the preview did stream
    assert result["reply"] == "The model declined to answer this request (cyber): Not this."
    assert result["refusal"]["category"] == "cyber"


def test_streamed_pause_turn_resumes():
    sent = []
    result = _stream_run([
        sse_stream([("text", "Partway")], stop_reason="pause_turn"),
        sse_stream([("text", " and done.")]),
    ], sent=sent)
    assert result["reply"] == " and done."
    assert sent[1]["messages"][-1] == {"role": "assistant",
                                       "content": [{"type": "text", "text": "Partway"}]}


def test_stream_error_event_raises_provider_error():
    lines = sse("message_start", {"type": "message_start", "message": {"usage": {}}})
    lines += sse("error", {"type": "error", "error": {"type": "overloaded_error",
                                                      "message": "Overloaded"}})
    with pytest.raises(object_ai.AIProviderError, match="Overloaded"):
        _stream_run([lines])


def test_stream_that_ends_early_raises_and_runs_no_tool():
    dispatched = []
    lines = sse_stream([("tool", "global_search", '{"query": "x"}', "toolu_4")],
                       stop_reason="tool_use")
    cut = lines[: len(lines) - 6]     # drop message_delta and message_stop
    with pytest.raises(object_ai.AIProviderError, match="ended before"):
        _stream_run([cut], dispatched=dispatched)
    assert dispatched == []


def test_http_error_on_a_stream_raises_with_the_providers_message():
    def send_http_stream(url, headers, body):
        return 529, [json.dumps({"type": "error",
                                 "error": {"message": "Overloaded, try later"}}).encode()]

    with pytest.raises(object_ai.AIProviderError, match="HTTP 529.*Overloaded"):
        object_ai.run_chat(send_http=None, send_http_stream=send_http_stream,
                           dispatch_tool=lambda n, a: {}, stream=True, service="anthropic",
                           model="claude-haiku-5-5", key="sk-test", message="hi")


def test_openai_turns_are_not_streamed_but_still_report_text():
    events = []

    def send_http(url, headers, body):
        assert "stream" not in json.loads(body)
        return 200, json.dumps({"choices": [{"message": {"content": "whole reply"}}]}).encode()

    result = object_ai.run_chat(send_http=send_http, dispatch_tool=lambda n, a: {},
                                on_event=lambda k, d: events.append((k, d)), stream=True,
                                service="openai", model="gpt-5-mini", key="sk-test",
                                message="hi")
    assert result["reply"] == "whole reply"
    assert events == [("text", {"text": "whole reply"})]


def test_non_streamed_turns_are_unchanged_by_the_streaming_path():
    sent = []

    def send_http(url, headers, body):
        sent.append(json.loads(body))
        return anthropic_message([text_block("plain")])

    result = object_ai.run_chat(send_http=send_http, dispatch_tool=lambda n, a: {},
                                service="anthropic", model="claude-haiku-5-5", key="sk-test",
                                message="hi")
    assert result["reply"] == "plain"
    assert "stream" not in sent[0]
