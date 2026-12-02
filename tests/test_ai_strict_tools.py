"""Tools whose schema can be closed are sent ``strict``; the rest are not.

Strict tool use needs every object in the input schema to list its
properties, set additionalProperties: false and carry a required list.
Several MCP tools take a free-form object (a record, a change set, a
filter, a payload); closing those would refuse the fields the tool exists
to carry, so they stay non-strict, by name, below.
"""

import json

import object_ai
import object_mcp

NON_STRICT = {"execute_object", "list_records", "create_record", "update_record",
              "update_schema"}


def _all_tools():
    names = [tool["name"] for tool in object_mcp.TOOLS]
    return object_ai.mcp_tools_as_provider_tools(names, object_mcp.TOOLS, service="anthropic")


def _walk_objects(schema):
    if schema.get("type") == "object":
        yield schema
        for prop in schema.get("properties", {}).values():
            yield from _walk_objects(prop)
    if schema.get("type") == "array":
        yield from _walk_objects(schema["items"])


def test_exactly_the_free_form_tools_stay_non_strict():
    tools = object_ai.with_strict_tools(_all_tools(), limit=None)
    assert {t["name"] for t in tools if not t.get("strict")} == NON_STRICT
    assert {t["name"] for t in tools if t.get("strict")} >= {
        "global_search", "get_record", "create_object", "update_object_source",
        "read_page", "list_collections", "delete_record"}


def test_every_strict_schema_is_closed_at_every_level():
    for tool in object_ai.with_strict_tools(_all_tools(), limit=None):
        if not tool.get("strict"):
            continue
        assert tool["strict"] is True
        for obj in _walk_objects(tool["input_schema"]):
            assert obj["additionalProperties"] is False, tool["name"]
            assert isinstance(obj["required"], list), tool["name"]
            assert isinstance(obj["properties"], dict), tool["name"]
        assert '"default":' not in json.dumps(tool["input_schema"]), tool["name"]


def test_closing_keeps_required_fields_and_moves_defaults_into_descriptions():
    [tool] = object_ai.with_strict_tools(
        object_ai.mcp_tools_as_provider_tools(["global_search"], object_mcp.TOOLS,
                                              service="anthropic"))
    schema = tool["input_schema"]
    assert schema["required"] == ["query"]
    assert schema["properties"]["limit"]["description"].endswith("Default: 10.")
    assert schema["properties"]["collections"]["items"] == {"type": "string"}


def test_the_catalog_itself_is_never_mutated():
    before = json.dumps(object_mcp.TOOLS, sort_keys=True)
    object_ai.with_strict_tools(_all_tools(), limit=None)
    assert json.dumps(object_mcp.TOOLS, sort_keys=True) == before


def test_strict_input_schema_refuses_what_it_cannot_close():
    assert object_ai.strict_input_schema({"type": "object"}) is None
    assert object_ai.strict_input_schema(
        {"type": "object", "properties": {"x": {"type": "object"}}}) is None
    assert object_ai.strict_input_schema(
        {"type": "object", "properties": {}, "additionalProperties": True}) is None
    assert object_ai.strict_input_schema(
        {"type": "object", "properties": {"x": {"type": "string", "pattern": "^a"}}}) is None
    assert object_ai.strict_input_schema(
        {"type": "object", "properties": {}, "required": ["ghost"]}) is None
    assert object_ai.strict_input_schema(
        {"type": "object", "properties": {"x": {"anyOf": []}}}) is None
    assert object_ai.strict_input_schema({"type": "object", "properties": {}}) == {
        "type": "object", "properties": {}, "required": [], "additionalProperties": False}


def _sent_tools(model, service="anthropic"):
    bodies = []

    def send_http(url, headers, body):
        bodies.append(json.loads(body))
        if service == "anthropic":
            return 200, json.dumps({"content": [{"type": "text", "text": "ok"}],
                                    "stop_reason": "end_turn", "usage": {}}).encode()
        return 200, json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()

    tools = object_ai.mcp_tools_as_provider_tools(
        ["global_search", "create_record"], object_mcp.TOOLS, service=service)
    object_ai.run_chat(send_http=send_http, dispatch_tool=lambda n, a: {}, service=service,
                       model=model, key="sk-test", message="hi", tools=tools)
    return bodies[0]["tools"]


def test_run_chat_sends_strict_only_where_valid_and_only_to_current_claude():
    sent = {t["name"]: t for t in _sent_tools("claude-haiku-5-5")}
    assert sent["global_search"]["strict"] is True
    assert "strict" not in sent["create_record"]
    # The last tool still carries the cache breakpoint alongside.
    assert sent["create_record"]["cache_control"] == {"type": "ephemeral"}

    assert all("strict" not in t for t in _sent_tools("claude-haiku-4-5"))
    openai = _sent_tools("gpt-5-mini", service="openai")
    assert all("strict" not in t and "strict" not in t["function"] for t in openai)


def test_no_more_strict_tools_than_the_provider_accepts():
    """A live call with every tool marked strict was refused: 'Too many
    strict tools (25). The maximum ... is 20.' The default keeps to the cap
    and marks the tools that change something first."""
    tools = object_ai.with_strict_tools(_all_tools())
    strict = [t["name"] for t in tools if t.get("strict")]
    assert len(strict) == object_ai.MAX_STRICT_TOOLS == 20
    assert [t["name"] for t in tools] == [t["name"] for t in _all_tools()]
    closable = [t["name"] for t in object_ai.with_strict_tools(_all_tools(), limit=None) if t.get("strict")]
    writers = [n for n in closable if n.startswith(("create_", "update_", "delete_", "rollback_", "setup_", "start_", "stop_"))]
    assert set(writers) <= set(strict)
    assert len(closable) > 20


def test_a_small_subset_is_all_strict_under_the_cap():
    names = ["global_search", "list_objects", "get_object_source", "create_object", "update_object_source"]
    subset = [t for t in _all_tools() if t["name"] in names]
    assert all(t.get("strict") for t in object_ai.with_strict_tools(subset))
