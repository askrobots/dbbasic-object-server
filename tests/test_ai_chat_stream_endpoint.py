"""POST /api/ai/chat with "stream": true answers in server-sent events.

The streamed turn is the same turn: tools run between rounds through the
server's own routing with the caller's credentials (so a tool the caller
may not use is refused exactly as on the JSON path), and the turn is
priced and recorded by the same code before the final ``done`` event.
Anything that refuses a turn before the provider is called stays an
ordinary JSON error with its real status.
"""

import json

import object_ai
import object_records
import object_server
from ai_fakes import (
    PRICES_HEADER,
    chat_server,
    install_fake_transport,
    sse_stream,
)
from test_object_server import raw_request, request, save_permission_policy, write_records


def _events(payload: bytes):
    return [(kind, json.loads(data))
            for kind, data in object_ai.iter_sse(payload.splitlines(keepends=True))]


def _post_stream(headers, body):
    status, response_headers, payload = raw_request(
        "/api/ai/chat", method="POST", headers=headers,
        body=json.dumps({**body, "stream": True}).encode())
    return status, response_headers, _events(payload)


def test_text_streams_then_done_carries_the_json_response(tmp_path, monkeypatch):
    data_dir, headers = chat_server(
        tmp_path, monkeypatch,
        prices_tsv=PRICES_HEADER + "p\tanthropic\tclaude-haiku-5-5\t10\t50\t\t\t100000\t2026-12-01\n")
    seen = []
    install_fake_transport(monkeypatch, [("sse", sse_stream(
        [("text", "Streaming works fine.")],
        usage={"input_tokens": 100_000, "output_tokens": 1},
        final_usage={"output_tokens": 1_000_000}))], seen)

    status, response_headers, events = _post_stream(headers, {"message": "hi"})

    assert status == 200
    assert response_headers[b"content-type"].startswith(b"text/event-stream")
    assert response_headers[b"cache-control"] == b"no-cache"
    kinds = [kind for kind, _ in events]
    assert kinds[-1] == "done" and kinds.count("done") == 1
    assert "".join(d["text"] for k, d in events if k == "text") == "Streaming works fine."
    done = events[-1][1]
    assert done["status"] == "ok"
    assert done["reply"] == "Streaming works fine."
    assert done["model"] == "anthropic:claude-haiku-5-5"
    # 100K in @ 10c/M + 1M out @ 50c/M = 1c + 50c, priced by the same code
    # as JSON turns (and within the row's 100K-token prompt limit).
    assert done["usage"]["cost_cents"] == 51
    assert seen[0]["body"]["stream"] is True
    [row] = object_records.read_collection_records("ai_usage", base_dir=data_dir)
    assert row["tokens_out"] == "1000000" and row["cost_cents"] == "51"


def test_tools_run_between_rounds_with_the_callers_permissions(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    write_records(data_dir, "notes", "id\tcontent\nn1\tflywheel plan\n")
    schema_file = data_dir / "schemas" / "notes.json"
    schema_file.parent.mkdir(parents=True, exist_ok=True)
    schema_file.write_text(json.dumps(
        {"fields": [{"name": "id"}, {"name": "content"}], "search": {"fields": ["content"]}}))
    save_permission_policy(data_dir, {"access_mode": "role_based", "rules": [
        {"effect": "allow", "principal": "registered", "actions": ["read"],
         "collection": "notes", "reason": "signed-in users read notes"}]})
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    data_dir, headers = chat_server(tmp_path, monkeypatch)
    seen = []
    install_fake_transport(monkeypatch, [
        ("sse", sse_stream([
            ("text", "Checking."),
            ("tool", "global_search", json.dumps({"query": "flywheel"}), "t1"),
            # An admin-only tool: a signed-in user's credentials do not reach it.
            ("tool", "get_admin_status", "{}", "t2"),
        ], stop_reason="tool_use")),
        ("sse", sse_stream([("text", "Your note says flywheel plan.")])),
    ], seen)

    status, _, events = _post_stream(headers, {"message": "find flywheel",
                                               "tools": ["global_search", "get_admin_status"]})

    assert status == 200
    tool_events = [d for k, d in events if k == "tool_call"]
    assert [e["name"] for e in tool_events] == ["global_search", "get_admin_status"]
    assert tool_events[0]["http_status"] == 200
    assert tool_events[1]["http_status"] in (401, 403)
    kinds = [k for k, _ in events]
    assert kinds.index("tool_call") < kinds.index("done")
    done = events[-1][1]
    assert done["reply"] == "Your note says flywheel plan."
    assert done["rounds"] == 2
    assert [c["http_status"] for c in done["tool_calls"]] == [
        e["http_status"] for e in tool_events]
    # The real search result went back to the model in round two.
    results = seen[1]["body"]["messages"][-1]["content"]
    assert "n1" in results[0]["content"]


def test_a_tool_outside_the_offered_subset_is_refused_while_streaming(tmp_path, monkeypatch):
    _, headers = chat_server(tmp_path, monkeypatch)
    install_fake_transport(monkeypatch, [
        ("sse", sse_stream([("tool", "delete_record",
                             json.dumps({"collection": "notes", "record_id": "n1"}), "t1")],
                           stop_reason="tool_use")),
        ("sse", sse_stream([("text", "I could not.")])),
    ])
    status, _, events = _post_stream(headers, {"message": "delete", "tools": ["get_record"]})
    assert status == 200
    [tool_event] = [d for k, d in events if k == "tool_call"]
    assert tool_event["http_status"] == 400


def test_a_provider_error_mid_turn_ends_in_an_error_event(tmp_path, monkeypatch):
    data_dir, headers = chat_server(tmp_path, monkeypatch)
    broken = sse_stream([("text", "Half")])[:-6]    # no message_delta / message_stop
    install_fake_transport(monkeypatch, [("sse", broken)])
    status, _, events = _post_stream(headers, {"message": "hi"})
    assert status == 200
    kind, data = events[-1]
    assert kind == "error"
    assert data["http_status"] == 502 and "ended before" in data["error"]
    assert "done" not in [k for k, _ in events]
    # Same as the JSON path: a failed turn writes no usage row.
    assert object_records.read_collection_records("ai_usage", base_dir=data_dir) == []


def test_refusals_before_the_provider_stay_json_errors(tmp_path, monkeypatch):
    _, headers = chat_server(tmp_path, monkeypatch)
    install_fake_transport(monkeypatch, [])
    status, _, body = request("/api/ai/chat", method="POST", headers=headers,
                              body=json.dumps({"message": "hi", "stream": "yes"}).encode())
    assert status == 400 and "stream" in body["error"]
    status, _, body = request(
        "/api/ai/chat", method="POST", headers=headers,
        body=json.dumps({"message": "hi", "stream": True,
                         "model": "openai:gpt-5-mini"}).encode())
    assert status == 400 and "No openai key" in body["error"]


def test_streamed_builder_turns_get_the_streaming_budget(tmp_path, monkeypatch):
    _, headers = chat_server(tmp_path, monkeypatch)
    seen = []
    install_fake_transport(monkeypatch, [("sse", sse_stream([("text", "ok")]))], seen)
    _post_stream(headers, {"message": "build", "tools": ["create_object"]})
    assert seen[0]["body"]["max_tokens"] == 16384
    assert seen[0]["body"]["output_config"] == {"effort": "high"}


def test_the_json_endpoint_is_unchanged_when_stream_is_absent(tmp_path, monkeypatch):
    _, headers = chat_server(tmp_path, monkeypatch)
    seen = []
    install_fake_transport(monkeypatch, [(200, json.dumps({
        "content": [{"type": "text", "text": "plain"}], "stop_reason": "end_turn",
        "usage": {"input_tokens": 1, "output_tokens": 1}}).encode())], seen)
    status, response_headers, body = request("/api/ai/chat", method="POST", headers=headers,
                                             body=json.dumps({"message": "hi"}).encode())
    assert status == 200 and body["reply"] == "plain"
    assert response_headers[b"content-type"].startswith(b"application/json")
    assert "stream" not in seen[0]["body"]
