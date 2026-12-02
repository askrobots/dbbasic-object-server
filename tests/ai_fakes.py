"""Canned provider traffic for AI chat tests. No test here touches a network.

Anthropic Messages API responses are built as plain dicts and returned as
bytes; streamed responses are built as the server-sent-event byte lines
the provider sends, so the stream parser is exercised on real framing
(``event:`` / ``data:`` / blank line), not on pre-parsed objects.
"""

from __future__ import annotations

import json
from pathlib import Path

import object_server
from test_object_server import create_identity_session, enable_admin_token, request

AI_USAGE_FIELDS = [
    {"name": "id"},
    {"name": "owner_id", "type": "text"},
    {"name": "provider", "type": "text", "required": True},
    {"name": "model", "type": "text", "required": True},
    {"name": "tokens_in", "type": "int", "required": True},
    {"name": "tokens_out", "type": "int", "required": True},
    {"name": "tokens_cache_read", "type": "int"},
    {"name": "tokens_cache_write", "type": "int"},
    {"name": "cost_cents", "type": "int"},
    {"name": "created_at", "type": "datetime", "read_only": True},
]


def anthropic_message(content, *, stop_reason="end_turn", usage=None, stop_details=None):
    payload = {
        "type": "message",
        "role": "assistant",
        "content": content,
        "stop_reason": stop_reason,
        "usage": usage or {"input_tokens": 10, "output_tokens": 5},
    }
    if stop_details is not None:
        payload["stop_details"] = stop_details
    return 200, json.dumps(payload).encode()


def text_block(text):
    return {"type": "text", "text": text}


def tool_block(name, arguments, block_id="call-1"):
    return {"type": "tool_use", "id": block_id, "name": name, "input": arguments}


def sse(event, data):
    """One server-sent event as the provider frames it."""
    return [f"event: {event}\n".encode(), f"data: {json.dumps(data)}\n".encode(), b"\n"]


def sse_stream(blocks, *, stop_reason="end_turn", usage=None, final_usage=None,
               stop_details=None, chunk=7):
    """A full streamed message: ``blocks`` are ("text", str) or
    ("tool", name, raw_json_string, id) or ("thinking", str, signature).
    Text and tool JSON are split into ``chunk``-sized deltas so the parser
    must reassemble them."""
    start_usage = usage or {"input_tokens": 10, "output_tokens": 1}
    lines = sse("message_start", {"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "content": [],
        "stop_reason": None, "usage": start_usage}})
    lines += sse("ping", {"type": "ping"})
    for index, block in enumerate(blocks):
        kind = block[0]
        if kind == "text":
            lines += sse("content_block_start", {"type": "content_block_start", "index": index,
                                                 "content_block": {"type": "text", "text": ""}})
            text = block[1]
            for i in range(0, len(text), chunk):
                lines += sse("content_block_delta", {
                    "type": "content_block_delta", "index": index,
                    "delta": {"type": "text_delta", "text": text[i:i + chunk]}})
        elif kind == "thinking":
            lines += sse("content_block_start", {"type": "content_block_start", "index": index,
                                                 "content_block": {"type": "thinking", "thinking": ""}})
            lines += sse("content_block_delta", {
                "type": "content_block_delta", "index": index,
                "delta": {"type": "thinking_delta", "thinking": block[1]}})
            lines += sse("content_block_delta", {
                "type": "content_block_delta", "index": index,
                "delta": {"type": "signature_delta", "signature": block[2]}})
        else:
            _, name, raw, block_id = block
            lines += sse("content_block_start", {"type": "content_block_start", "index": index,
                                                 "content_block": {"type": "tool_use", "id": block_id,
                                                                   "name": name, "input": {}}})
            for i in range(0, len(raw), chunk):
                lines += sse("content_block_delta", {
                    "type": "content_block_delta", "index": index,
                    "delta": {"type": "input_json_delta", "partial_json": raw[i:i + chunk]}})
        lines += sse("content_block_stop", {"type": "content_block_stop", "index": index})
    delta = {"stop_reason": stop_reason, "stop_sequence": None}
    if stop_details is not None:
        delta["stop_details"] = stop_details
    lines += sse("message_delta", {"type": "message_delta", "delta": delta,
                                   "usage": final_usage or {"output_tokens": 5}})
    lines += sse("message_stop", {"type": "message_stop"})
    return lines


class FakeResponse:
    """Stands in for urllib's response: read() for JSON, iteration for SSE."""

    def __init__(self, status, body=b"", lines=None):
        self.status = status
        self._body = body
        self._lines = lines
        self.closed = False

    def read(self):
        if self._lines is not None:
            return b"".join(self._lines)
        return self._body

    def __iter__(self):
        lines = self._lines if self._lines is not None else self._body.splitlines(keepends=True)
        return iter(lines)

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False


def install_fake_transport(monkeypatch, responses, seen=None):
    """Patch urlopen inside object_server. ``responses`` items are
    (status, bytes) for JSON or ("sse", [lines]) for a stream."""

    def fake_urlopen(request_obj, timeout=None):
        if seen is not None:
            seen.append({"url": request_obj.full_url,
                         "headers": dict(request_obj.header_items()),
                         "body": json.loads(request_obj.data)})
        item = responses.pop(0)
        if item[0] == "sse":
            return FakeResponse(200, lines=item[1])
        return FakeResponse(item[0], body=item[1])

    monkeypatch.setattr(object_server.urllib.request, "urlopen", fake_urlopen)


def chat_server(tmp_path, monkeypatch, *, prices_tsv=None, user="dan"):
    """A data dir with ai_usage (+ optional ai_prices), chat enabled, a
    signed-in user with a stored anthropic key. Returns (data_dir, headers)."""
    from test_object_server import write_records

    data_dir = tmp_path / "data"
    if prices_tsv is not None:
        write_records(data_dir, "ai_prices", prices_tsv)
    schema_file = Path(data_dir) / "schemas" / "ai_usage.json"
    schema_file.parent.mkdir(parents=True, exist_ok=True)
    schema_file.write_text(json.dumps({"fields": AI_USAGE_FIELDS}))
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data_dir))
    monkeypatch.setenv(object_server.AI_CHAT_ENABLED_ENV, "true")
    enable_admin_token(monkeypatch)
    token, _ = create_identity_session({"user_id": user})
    headers = [("authorization", f"Bearer {token}"), ("content-type", "application/json")]
    request(
        f"/identity/users/{user}/service-keys", method="PUT",
        body=json.dumps({"service": "anthropic", "key": "sk-test-not-real"}).encode(),
        headers=headers,
    )
    return data_dir, headers


PRICES_HEADER = (
    "id\tprovider\tmodel\tinput_per_million_cents\toutput_per_million_cents\t"
    "cache_read_per_million_cents\tcache_write_per_million_cents\t"
    "price_max_prompt_tokens\teffective_date\n"
)
