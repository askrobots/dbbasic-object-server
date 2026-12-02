"""stop_reason is read before content, and each unusual stop says so.

- refusal: the content is not an answer; the user reads that the model
  declined, with the provider's category and explanation.
- max_tokens: the partial text is kept and marked as cut off, and a tool
  call in the same response is NOT run -- its input may be unfinished.
- pause_turn: the paused content goes back as-is and the turn resumes; if
  the round limit arrives first the user is told so.
"""

import json

import object_ai
import object_mcp
import object_records
from ai_fakes import (
    anthropic_message,
    chat_server,
    install_fake_transport,
    text_block,
    tool_block,
)
from test_object_server import request


def _run(responses, *, dispatched=None, sent=None, **kwargs):
    def send_http(url, headers, body):
        if sent is not None:
            sent.append(json.loads(body))
        return responses.pop(0)

    def dispatch_tool(name, arguments):
        if dispatched is not None:
            dispatched.append((name, arguments))
        return {"http_status": 200, "response": {"ok": True}}

    kwargs.setdefault("tools", object_ai.mcp_tools_as_provider_tools(
        ["global_search"], object_mcp.TOOLS, service="anthropic"))
    return object_ai.run_chat(send_http=send_http, dispatch_tool=dispatch_tool,
                              service="anthropic", model="claude-haiku-5-5", key="sk-test",
                              message="hi", **kwargs)


def test_refusal_names_category_and_explanation_and_ignores_content():
    dispatched = []
    result = _run([anthropic_message(
        [text_block("Sure, here is"), tool_block("global_search", {"query": "x"})],
        stop_reason="refusal",
        stop_details={"category": "cyber", "explanation": "This looks like intrusion work."},
    )], dispatched=dispatched)
    assert result["stop_reason"] == "refusal"
    assert result["refusal"] == {"category": "cyber",
                                 "explanation": "This looks like intrusion work."}
    assert result["reply"] == ("The model declined to answer this request (cyber): "
                               "This looks like intrusion work.")
    assert "Sure, here is" not in result["reply"]
    assert dispatched == []


def test_refusal_without_details_still_reads_as_a_refusal():
    result = _run([anthropic_message([], stop_reason="refusal")])
    assert result["reply"] == "The model declined to answer this request."
    assert result["refusal"] == {"category": None, "explanation": None}


def test_max_tokens_keeps_the_partial_text_marks_it_and_runs_no_tool():
    dispatched = []
    result = _run([anthropic_message(
        [text_block("Here is the first half"), tool_block("global_search", {"query": "x"})],
        stop_reason="max_tokens",
    )], dispatched=dispatched, max_tokens=4096)
    assert result["stop_reason"] == "max_tokens"
    assert result["cut_off"] is True
    assert result["reply"].startswith("Here is the first half\n\n(The answer was cut off")
    assert "4096-token" in result["reply"]
    assert dispatched == []
    assert result["rounds"] == 1


def test_openai_length_is_treated_as_max_tokens():
    def send_http(url, headers, body):
        return 200, json.dumps({"choices": [{"finish_reason": "length",
                                             "message": {"content": "partial"}}]}).encode()

    result = object_ai.run_chat(send_http=send_http, dispatch_tool=lambda n, a: {},
                                service="openai", model="gpt-5-mini", key="sk-test",
                                message="hi")
    assert result["stop_reason"] == "max_tokens"
    assert result["reply"].startswith("partial\n\n(The answer was cut off")


def test_pause_turn_resends_the_paused_content_and_continues():
    paused = [text_block("Working on it...")]
    sent = []
    dispatched = []
    result = _run([
        anthropic_message(paused, stop_reason="pause_turn"),
        anthropic_message([tool_block("global_search", {"query": "x"})], stop_reason="tool_use"),
        anthropic_message([text_block("Done.")]),
    ], sent=sent, dispatched=dispatched)
    assert result["reply"] == "Done."
    assert result["rounds"] == 3
    assert result["stop_reason"] == "end_turn"
    assert dispatched == [("global_search", {"query": "x"})]
    # The second request carries the paused content back verbatim, and no
    # new user message was invented to follow it.
    assert sent[1]["messages"][-1] == {"role": "assistant", "content": paused}


def test_pause_turn_at_the_round_limit_tells_the_user():
    result = _run([anthropic_message([text_block("Partway")], stop_reason="pause_turn")],
                  max_rounds=1)
    assert result["truncated"] is True
    assert result["stop_reason"] == "pause_turn"
    assert result["reply"].startswith("Partway\n\n(The model paused a long-running turn")


def test_normal_replies_report_end_turn():
    result = _run([anthropic_message([text_block("hello")])])
    assert result["stop_reason"] == "end_turn"
    assert "refusal" not in result and "cut_off" not in result


def test_endpoint_returns_and_records_a_refusal_as_a_reply(tmp_path, monkeypatch):
    data_dir, headers = chat_server(tmp_path, monkeypatch)
    install_fake_transport(monkeypatch, [anthropic_message(
        [], stop_reason="refusal",
        stop_details={"category": "harm", "explanation": "Not something I can help with."},
        usage={"input_tokens": 12, "output_tokens": 3},
    )])
    status, _, chat = request("/api/ai/chat", method="POST", headers=headers,
                              body=json.dumps({"message": "hi"}).encode())
    assert status == 200, chat
    assert chat["stop_reason"] == "refusal"
    assert chat["refusal"]["category"] == "harm"
    assert chat["reply"].startswith("The model declined")
    # Tokens of a refused turn are still spent and still recorded.
    [row] = object_records.read_collection_records("ai_usage", base_dir=data_dir)
    assert row["tokens_in"] == "12"
