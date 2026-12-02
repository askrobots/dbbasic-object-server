"""Provider-neutral AI chat with MCP tool calling.

This is the shell's brain: one conversation turn goes to an AI provider
using the caller's own stored service key, the model may call a small,
caller-chosen subset of the server's MCP tools, and every tool call is
dispatched back through the server's own routing so permission checks
and audit apply exactly as if the caller made the request directly.

Models are named ``service:model`` (``anthropic:claude-haiku-5-5``,
``openai:gpt-5-mini``). Handing the model only a few named tools keeps
the context small enough for fast, inexpensive models — the tool subset
is configuration, not code.

The module is pure: HTTP is injected by the caller, so tests run without
a network and the server owns timeouts and threading.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Mapping

DEFAULT_MAX_ROUNDS = 6
MAX_ROUNDS_LIMIT = 12

# Output budget per provider round. 1024 was too low once models think
# before answering (thinking counts against max_tokens) and once builder
# mode writes whole objects: a create_object call whose source is cut off
# mid-function arrives as a truncated tool call. Conversation keeps a
# smaller default; builder mode (a tool subset that can write object
# source) gets more. A caller may ask for any value up to the cap.
DEFAULT_MAX_TOKENS = 4096
BUILDER_MAX_TOKENS = 8192
# Non-streaming requests hold one HTTP response open until the whole
# answer exists, so their cap is lower than a streamed request's, whose
# bytes start arriving at once. An operator can set its own cap
# (DBBASIC_AI_MAX_TOKENS_CAP), which then bounds both.
MAX_TOKENS_CAP = 8192
STREAM_MAX_TOKENS_CAP = 16384

# A tool subset containing any of these can write object source: that is
# "builder mode", which gets a larger output budget and more effort.
BUILDER_TOOLS = frozenset({"create_object", "update_object_source"})

EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_CONVERSATION_EFFORT = "low"
DEFAULT_BUILDER_EFFORT = "high"

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"

SUPPORTED_SERVICES = ("anthropic", "openai")

# The gpt-5.6 family defaults to a non-"none" reasoning_effort that OpenAI's
# /v1/chat/completions rejects outright when tools are also present ("Function
# tools with reasoning_effort are not supported ... set reasoning_effort to
# 'none'" -- their error, not ours). Older models (gpt-5, gpt-5-mini, ...)
# already work fine with tools under their own default, so this is scoped to
# the specific family that needs it rather than applied to every OpenAI call.
_REASONING_EFFORT_NONE_MODELS = ("gpt-5.6-luna", "gpt-5.6-terra", "gpt-5.6-sol")

# send_http(url, headers, body_bytes) -> (status, response_bytes)
SendHttp = Callable[[str, Mapping[str, str], bytes], tuple[int, bytes]]
# dispatch_tool(name, arguments) -> {"http_status": int, "response": Any}
DispatchTool = Callable[[str, dict[str, Any]], dict[str, Any]]


class AIProviderError(RuntimeError):
    """Raised when the provider returns an unusable response."""


class InvalidChatRequestError(ValueError):
    """Raised when a chat request payload is not usable."""


def chat_mode(tool_names: list[str] | None) -> str:
    """"builder" when the tool subset can write object source, else
    "conversation"."""
    return "builder" if BUILDER_TOOLS.intersection(tool_names or ()) else "conversation"


_CLAUDE_ID = re.compile(r"^claude-(?:opus|sonnet|haiku)-(\d+)(?:-(\d+))?$")


def claude_version(model: str) -> tuple[int, int] | None:
    """(major, minor) of a current-style Claude id, or None.

    ``claude-haiku-5-5`` -> (5, 5); ``claude-sonnet-5`` -> (5, 0). Anything
    else -- an older naming scheme, a dated snapshot id, a typo -- is None,
    and callers treat None as "do not send newer request fields".
    """
    match = _CLAUDE_ID.match(model or "")
    if not match:
        return None
    return int(match.group(1)), int(match.group(2) or 0)


def model_supports_effort(service: str, model: str) -> bool:
    """Whether to send ``output_config.effort`` (and strict tools).

    The Claude 4.6+ family accepts both; claude-haiku-4-5 and older do
    not, and OpenAI has its own, different knob (reasoning_effort, which
    this module only touches for the gpt-5.6 tool-use case). An id this
    function cannot read gets neither: an unknown field is a 400 that
    fails the whole turn, and leaving it out only means the model uses
    its own default.
    """
    if service != "anthropic":
        return False
    version = claude_version(model)
    return version is not None and version >= (4, 6)


def model_supports_strict_tools(service: str, model: str) -> bool:
    """Whether to mark eligible tools ``strict``. Same family gate as
    effort, for the same reason: an id this module cannot place gets the
    request shape it always got."""
    return model_supports_effort(service, model)


# Strict tool use makes the provider guarantee that a tool call's input
# matches the tool's input_schema, which needs a CLOSED schema: every
# object lists its properties, sets additionalProperties: false and has a
# required list. MCP catalog schemas are written for humans and agents and
# several take a free-form object (create_record's ``record``,
# update_record's ``changes``, list_records' ``where``, execute_object's
# ``payload``, update_schema's ``schema``) -- those cannot be closed
# without rejecting the very fields the tool exists to carry, so those
# tools stay non-strict. A closed copy is made only from the keywords
# below; anything else in a schema leaves its tool non-strict rather than
# risk a request the provider refuses. ``default`` is dropped from the
# copy (the server's tool routing applies its own defaults when an
# optional field is absent) and kept, readable, in the description.
_STRICT_KEYWORDS = frozenset({"type", "description", "properties", "required", "enum",
                              "items", "default", "additionalProperties"})


def strict_input_schema(schema: Any) -> dict[str, Any] | None:
    """A strict-ready copy of a tool input schema, or None if it cannot be
    closed without changing what the tool accepts."""
    if not isinstance(schema, dict) or set(schema) - _STRICT_KEYWORDS:
        return None
    if schema.get("additionalProperties") not in (None, False):
        return None
    kind = schema.get("type")
    out: dict[str, Any] = {key: schema[key] for key in ("type", "enum") if key in schema}
    description = schema.get("description")
    if "default" in schema:
        note = f"Default: {json.dumps(schema['default'])}."
        if not description or "default" not in description.lower():
            description = f"{description.rstrip('.')}. {note}" if description else note
    if description:
        out["description"] = description
    if kind == "object":
        properties = schema.get("properties")
        if not isinstance(properties, dict):
            return None   # a free-form object cannot be closed
        closed = {}
        for name, prop in properties.items():
            sub = strict_input_schema(prop)
            if sub is None:
                return None
            closed[name] = sub
        required = schema.get("required") or []
        if not isinstance(required, list) or any(name not in properties for name in required):
            return None
        out["properties"] = closed
        out["required"] = list(required)
        out["additionalProperties"] = False
    elif kind == "array":
        items = strict_input_schema(schema.get("items"))
        if items is None:
            return None
        out["items"] = items
    elif kind not in ("string", "integer", "number", "boolean"):
        return None
    return out


def with_strict_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Anthropic tool definitions with ``strict: true`` on every tool whose
    input schema can be closed (strict_input_schema); the rest unchanged."""
    out = []
    for tool in tools:
        closed = strict_input_schema(tool.get("input_schema"))
        if closed is None:
            out.append(tool)
        else:
            out.append({**tool, "input_schema": closed, "strict": True})
    return out


def resolve_max_tokens(
    requested: Any = None,
    *,
    mode: str = "conversation",
    stream: bool = False,
    cap: int | None = None,
) -> int:
    """The max_tokens to send: the caller's ask, or the mode's default,
    never above the cap."""
    limit = STREAM_MAX_TOKENS_CAP if stream else MAX_TOKENS_CAP
    if cap is not None:
        limit = cap
    if requested is None:
        default = BUILDER_MAX_TOKENS if mode == "builder" else DEFAULT_MAX_TOKENS
        if stream and mode == "builder":
            default = STREAM_MAX_TOKENS_CAP
        return min(default, limit)
    if isinstance(requested, bool) or not isinstance(requested, int) or requested < 1:
        raise InvalidChatRequestError("max_tokens must be a positive integer")
    return min(requested, limit)


def resolve_effort(requested: Any = None, *, mode: str = "conversation",
                   conversation_default: str = DEFAULT_CONVERSATION_EFFORT,
                   builder_default: str = DEFAULT_BUILDER_EFFORT) -> str:
    """The effort level for this turn: the caller's ask, else the mode's
    default. Whether it is SENT depends on the model (run_chat decides)."""
    if requested is None:
        return builder_default if mode == "builder" else conversation_default
    if requested not in EFFORT_LEVELS:
        raise InvalidChatRequestError(f"effort must be one of: {', '.join(EFFORT_LEVELS)}")
    return requested


def split_model(model: str) -> tuple[str, str]:
    """Split 'service:model' and validate the service."""
    if not isinstance(model, str) or ":" not in model:
        raise InvalidChatRequestError(
            "model must be 'service:model', like anthropic:claude-haiku-5-5"
        )
    service, _, name = model.partition(":")
    if service not in SUPPORTED_SERVICES or not name:
        supported = ", ".join(SUPPORTED_SERVICES)
        raise InvalidChatRequestError(f"model service must be one of: {supported}")
    return service, name


def mcp_tools_as_provider_tools(
    tool_names: list[str],
    catalog: list[dict[str, Any]],
    *,
    service: str,
) -> list[dict[str, Any]]:
    """Convert named MCP catalog entries into the provider's tool format."""
    by_name = {tool["name"]: tool for tool in catalog}
    unknown = [name for name in tool_names if name not in by_name]
    if unknown:
        raise InvalidChatRequestError(f"Unknown tools: {', '.join(sorted(unknown))}")

    tools = []
    for name in tool_names:
        tool = by_name[name]
        if service == "anthropic":
            tools.append(
                {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "input_schema": tool.get("inputSchema", {"type": "object"}),
                }
            )
        else:
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool.get("description", ""),
                        "parameters": tool.get("inputSchema", {"type": "object"}),
                    },
                }
            )
    return tools


# read_page's real links (with real hrefs) are exactly the kind of precise
# fact a model's own restated prose loses -- conversation history only ever
# carries the model's text, never a tool's actual result, so "go to that
# story" on a LATER turn had nothing but the model's own possibly-vague
# summary to resolve against. Caught live: a real Talk session fetched
# Techmeme, summarized it in prose with no link numbers at all (voice
# mode's "keep it short" instruction won against "cite link numbers" on a
# link-heavy page), and the very next turn had no way back to the actual
# article. Echoing the real link list back to the caller here -- capped,
# so a link-heavy page can't balloon every subsequent turn's context size
# once a caller starts re-injecting it -- lets a later turn ground a
# reference in real hrefs instead of the model's own memory of what it
# said. Scoped to read_page only: most tools' results are either already
# small (a single record) or not the kind of thing a later turn needs to
# resolve a vague reference against.
READER_LINKS_ECHO_CAP = 40


def _tool_result_summary(name: str, response: Any) -> dict[str, Any] | None:
    """A bounded, caller-facing echo of read_page's real result, or None
    for every other tool (including a read_page call that returned no
    usable links). Not persisted server-side -- the caller (Talk) owns
    carrying this forward on later turns, the same way it already owns
    aiHistory; the server stays stateless about chats either way.
    """
    if name != "read_page" or not isinstance(response, dict):
        return None
    links = response.get("links")
    if not isinstance(links, list) or not links:
        return None
    return {
        "final_url": response.get("final_url"),
        "title": response.get("title"),
        "links": links[:READER_LINKS_ECHO_CAP],
    }


def run_chat(
    *,
    send_http: SendHttp,
    dispatch_tool: DispatchTool,
    service: str,
    model: str,
    key: str,
    message: str,
    system: str | None = None,
    tools: list[dict[str, Any]] | None = None,
    history: list[dict[str, str]] | None = None,
    attachments: list[dict[str, Any]] | None = None,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    context: str | None = None,
    cache: bool = True,
    effort: str | None = None,
) -> dict[str, Any]:
    """Run one chat turn, looping through tool calls until a final reply.

    ``history`` is prior conversation turns ({"role": "user"|"assistant",
    "content": ...}) so a caller can resume a conversation it logged —
    the server itself stays stateless about chats.

    ``system`` is the stable instruction text; ``context`` is per-request
    system text that changes every turn (the local time, the last page
    read). They are kept apart so the stable part can be cached: see
    _AnthropicProvider.request.

    ``effort`` is sent as ``output_config.effort`` only to models that
    accept it (model_supports_effort); for any other model it is dropped,
    never sent and refused.
    """
    if not isinstance(message, str) or not message.strip():
        raise InvalidChatRequestError("message is required")
    if attachments and len(attachments) > MAX_ATTACHMENTS_PER_TURN:
        raise InvalidChatRequestError(
            f"{len(attachments)} attachments; the limit is "
            f"{MAX_ATTACHMENTS_PER_TURN} per message."
        )
    rounds = max(1, min(int(max_rounds), MAX_ROUNDS_LIMIT))

    if service == "anthropic":
        if tools and model_supports_strict_tools(service, model):
            tools = with_strict_tools(tools)
        provider = _AnthropicProvider(
            key, model, system, tools or [], max_tokens, context=context, cache=cache,
            effort=effort if effort and model_supports_effort(service, model) else None,
        )
    else:
        provider = _OpenAIProvider(key, model, _join_system(system, context),
                                   tools or [], max_tokens)

    for turn in normalize_history(history):
        provider.messages.append(turn)
    provider.start(message.strip(), attachments or None)
    tool_log: list[dict[str, Any]] = []
    usage = new_usage()

    def finish(parsed, rounds_used, reply, **extra):
        result = {
            "reply": reply,
            "rounds": rounds_used,
            "tool_calls": tool_log,
            "usage": usage,
            "stop_reason": parsed.get("stop_reason"),
        }
        result.update(extra)
        return result

    for round_index in range(rounds):
        status, body = send_http(*provider.request())
        parsed = provider.parse(status, body)
        add_usage(usage, parsed["usage"])

        # stop_reason is read BEFORE the content. A refusal's content is
        # not an answer, and a max_tokens stop can end inside a tool call
        # whose input is incomplete -- running that tool would act on
        # arguments the model never finished writing.
        stop_reason = parsed.get("stop_reason")
        if stop_reason == "refusal":
            details = parsed.get("stop_details") or {}
            refusal = {"category": details.get("category"),
                       "explanation": details.get("explanation")}
            return finish(parsed, round_index + 1, refusal_message(refusal), refusal=refusal)
        if stop_reason == "max_tokens":
            return finish(parsed, round_index + 1,
                          cut_off_message(parsed["text"], provider.max_tokens), cut_off=True)
        if stop_reason == "pause_turn":
            # The provider paused a long turn and expects the paused
            # content sent back as-is to resume it. No tool runs here;
            # the resumed round may still ask for tools.
            provider.resume_paused(parsed)
            continue

        if not parsed["tool_calls"]:
            return finish(parsed, round_index + 1, parsed["text"])

        results = []
        for call in parsed["tool_calls"]:
            result = dispatch_tool(call["name"], call["arguments"])
            entry = {
                "name": call["name"],
                "arguments": call["arguments"],
                "http_status": result.get("http_status"),
            }
            summary = _tool_result_summary(call["name"], result.get("response"))
            if summary is not None:
                entry["result"] = summary
            tool_log.append(entry)
            results.append((call, result))
        provider.add_tool_results(parsed, results)

    if parsed.get("stop_reason") == "pause_turn":
        reply = (parsed["text"] + "\n\n" if parsed["text"] else "") + PAUSED_AT_LIMIT_NOTE
    else:
        reply = parsed["text"] or "(stopped after reaching the tool-call round limit)"
    return finish(parsed, rounds, reply, truncated=True)


PAUSED_AT_LIMIT_NOTE = (
    "(The model paused a long-running turn and the round limit was reached "
    "before it finished. Ask it to continue.)"
)


def refusal_message(refusal: dict[str, Any]) -> str:
    """What the user reads when the model declines. Names the provider's
    category and explanation when it gave them, so "it said no" is not
    mistaken for "it broke"."""
    message = "The model declined to answer this request"
    category = refusal.get("category")
    explanation = refusal.get("explanation")
    if category:
        message += f" ({category})"
    if explanation:
        return f"{message}: {explanation}"
    return message + "."


def cut_off_message(text: str, max_tokens: int) -> str:
    """The partial answer plus a plain note that it was cut, so a reply
    that stops mid-sentence is never taken for a complete one."""
    note = (f"(The answer was cut off at the {max_tokens}-token output limit. "
            "Ask for the rest, or for a shorter answer.)")
    return f"{text}\n\n{note}" if text else note


USAGE_TOKEN_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)


def new_usage() -> dict[str, int]:
    """A turn's running token totals, summed over its provider rounds.

    Anthropic reports cached prompt tokens BESIDE ``input_tokens``, not
    inside it: ``input_tokens`` is only the uncached part, so a turn that
    hits the cache reports a small ``input_tokens`` and a large
    ``cache_read_input_tokens``. Summing only the first two keys (all this
    did before prompt caching) would make a cached turn look nearly free.

    ``largest_prompt_tokens`` is the biggest single round's whole prompt
    (uncached + cache read + cache write). It is not a sum: a price that
    changes above a prompt size applies per request, so it is the largest
    request, not the turn's total, that decides whether a turn crossed it.
    """
    usage = {key: 0 for key in USAGE_TOKEN_KEYS}
    usage["largest_prompt_tokens"] = 0
    return usage


def add_usage(total: dict[str, int], round_usage: dict[str, Any]) -> None:
    values = {key: int(round_usage.get(key) or 0) for key in USAGE_TOKEN_KEYS}
    for key, value in values.items():
        total[key] += value
    prompt = (values["input_tokens"] + values["cache_creation_input_tokens"]
              + values["cache_read_input_tokens"])
    total["largest_prompt_tokens"] = max(total["largest_prompt_tokens"], prompt)


MAX_HISTORY_TURNS = 40


def normalize_history(history: list[dict[str, str]] | None) -> list[dict[str, str]]:
    """Validate and trim prior turns to plain user/assistant text messages."""
    if history is None:
        return []
    if not isinstance(history, list):
        raise InvalidChatRequestError("history must be a list of {role, content} turns")
    turns = []
    for item in history:
        if not isinstance(item, dict):
            raise InvalidChatRequestError("history turns must be objects")
        role = item.get("role")
        content = item.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str) or not content.strip():
            raise InvalidChatRequestError(
                "history turns need role user|assistant and non-empty content"
            )
        turns.append({"role": role, "content": content.strip()})
    return turns[-MAX_HISTORY_TURNS:]


# === chat attachments ========================================================
#
# A dropped file becomes a provider-neutral PART here, and the split of
# labour is the point: the SERVER resolves file ids to bytes (permissions,
# ownership, reading the blob -- all I/O), while this module classifies and
# formats -- pure, testable without a data directory, like everything else
# in it. run_chat then renders parts per provider, because Anthropic wants
# a content array with base64 image blocks and OpenAI wants data: URLs,
# and neither difference belongs anywhere near the caller.

MAX_ATTACHMENTS_PER_TURN = 8
MAX_IMAGE_BYTES = 5 * 1024 * 1024        # both providers cap around here
MAX_TEXT_BYTES = 200 * 1024              # ~50k tokens of context is plenty

IMAGE_MEDIA_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
TEXTUAL_CONTENT_TYPES = (
    "application/json", "application/xml", "application/x-yaml",
    "application/csv", "application/javascript", "application/sql",
)


def attachment_part(filename: str, content_type: str, data: bytes) -> dict[str, Any]:
    """Classify one file's bytes into a chat part, or refuse by name.

    Images pass through as base64 for the provider's vision input; anything
    that reads as text is inlined as text. Everything else is refused with
    a message that says what IS supported -- a binary the model cannot see
    must fail here, loudly, rather than arrive as mojibake the model
    hallucinates an interpretation of. That silent path is the whole
    reason this function exists as a gate rather than a best-effort
    decoder.
    """
    import base64

    name = str(filename or "file")
    ctype = str(content_type or "").split(";")[0].strip().lower()

    if ctype in IMAGE_MEDIA_TYPES:
        if len(data) > MAX_IMAGE_BYTES:
            raise InvalidChatRequestError(
                f"{name}: image is {len(data) // 1024}KB; the limit is "
                f"{MAX_IMAGE_BYTES // 1024}KB. Resize it before attaching."
            )
        return {"kind": "image", "name": name, "media_type": ctype,
                "data_b64": base64.b64encode(data).decode("ascii")}

    looks_textual = (
        ctype.startswith("text/")
        or ctype in TEXTUAL_CONTENT_TYPES
        or ctype.endswith("+json") or ctype.endswith("+xml")
    )
    if not looks_textual:
        try:
            data.decode("utf-8")
            looks_textual = True          # honest text under a lazy MIME type
        except UnicodeDecodeError:
            looks_textual = False
    if looks_textual:
        if len(data) > MAX_TEXT_BYTES:
            raise InvalidChatRequestError(
                f"{name}: text file is {len(data) // 1024}KB; the limit is "
                f"{MAX_TEXT_BYTES // 1024}KB. Attach an excerpt instead."
            )
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InvalidChatRequestError(
                f"{name}: declared {ctype or 'text'} but is not valid UTF-8."
            ) from exc
        return {"kind": "text", "name": name, "text": text}

    raise InvalidChatRequestError(
        f"{name}: cannot attach {ctype or 'unknown'} to a chat. Supported: "
        f"images ({', '.join(IMAGE_MEDIA_TYPES)}) and text-like files "
        f"(anything UTF-8). PDFs and other binaries need their text "
        f"extracted first."
    )


def _content_with_parts_anthropic(message: str, parts: list[dict[str, Any]]):
    content: list[dict[str, Any]] = []
    for part in parts:
        if part["kind"] == "image":
            content.append({"type": "image", "source": {
                "type": "base64", "media_type": part["media_type"],
                "data": part["data_b64"]}})
        else:
            content.append({"type": "text",
                            "text": f"[file: {part['name']}]\n{part['text']}"})
    content.append({"type": "text", "text": message})
    return content


def _content_with_parts_openai(message: str, parts: list[dict[str, Any]]):
    content: list[dict[str, Any]] = []
    for part in parts:
        if part["kind"] == "image":
            content.append({"type": "image_url", "image_url": {
                "url": f"data:{part['media_type']};base64,{part['data_b64']}"}})
        else:
            content.append({"type": "text",
                            "text": f"[file: {part['name']}]\n{part['text']}"})
    content.append({"type": "text", "text": message})
    return content


def _join_system(system: str | None, context: str | None) -> str | None:
    joined = "\n\n".join(part for part in (system, context) if part)
    return joined or None


# Prompt caching. A request renders as tools -> system -> messages, and a
# cache entry is a PREFIX of that: anything that differs between two
# requests ends the shared prefix at that point. So the breakpoints go on
# the parts that are the same turn after turn -- the last tool definition
# and the stable system text -- and the volatile per-request text
# (``context``: the local time, the last page read) is a separate system
# block AFTER the cached one. Before this, the shell put the current time
# at the end of its system string, which would have made every request's
# system text unique and every cache write a wasted 25% surcharge.
#
# Why explicit breakpoints and not the simpler top-level cache_control
# (which caches up to the last cacheable block): the last block of a turn
# is the new user message, and the next turn's history carries that
# message as plain text without its context, so the prefix written at the
# end of one turn is not the prefix the next turn sends. Every turn would
# pay a cache write over the whole conversation and rarely read it back.
# tools + system is the part that IS identical every turn.
#
# A prefix shorter than the model's minimum cacheable length is simply not
# cached -- no error, cache token counts stay 0.
CACHE_CONTROL = {"type": "ephemeral"}


class _AnthropicProvider:
    def __init__(self, key, model, system, tools, max_tokens, *, context=None, cache=True,
                 effort=None):
        self.key = key
        self.effort = effort
        self.model = model
        self.system = system
        self.context = context
        self.cache = cache
        self.tools = tools
        self.max_tokens = max_tokens
        self.messages: list[dict[str, Any]] = []

    def _system_blocks(self) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        if self.system:
            block: dict[str, Any] = {"type": "text", "text": self.system}
            if self.cache:
                block["cache_control"] = dict(CACHE_CONTROL)
            blocks.append(block)
        if self.context:
            blocks.append({"type": "text", "text": self.context})
        return blocks

    def _tool_definitions(self) -> list[dict[str, Any]]:
        tools = [dict(tool) for tool in self.tools]
        if tools and self.cache:
            tools[-1]["cache_control"] = dict(CACHE_CONTROL)
        return tools

    def start(self, message: str, parts: list[dict[str, Any]] | None = None) -> None:
        # A plain string when there are no parts, so a text-only chat's
        # outbound payload is byte-identical to what it always was.
        content = (_content_with_parts_anthropic(message, parts)
                   if parts else message)
        self.messages.append({"role": "user", "content": content})

    def request(self) -> tuple[str, dict[str, str], bytes]:
        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": self.messages,
        }
        # Inside output_config, not top level. Temperature, top_p, top_k
        # and a thinking budget are never sent: current models think
        # adaptively by default and refuse those fields when not default.
        if self.effort:
            payload["output_config"] = {"effort": self.effort}
        system_blocks = self._system_blocks()
        if system_blocks:
            payload["system"] = system_blocks
        if self.tools:
            payload["tools"] = self._tool_definitions()
        headers = {
            "x-api-key": self.key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        return ANTHROPIC_URL, headers, json.dumps(payload).encode("utf-8")

    def parse(self, status: int, body: bytes) -> dict[str, Any]:
        payload = _json_or_error(status, body)
        content = payload.get("content") or []
        text_parts = [item.get("text", "") for item in content if item.get("type") == "text"]
        tool_calls = [
            {
                "id": item.get("id"),
                "name": item.get("name"),
                "arguments": item.get("input") or {},
            }
            for item in content
            if item.get("type") == "tool_use"
        ]
        raw_usage = payload.get("usage") or {}
        self._last_content = content
        return {
            "stop_reason": payload.get("stop_reason"),
            "stop_details": payload.get("stop_details"),
            "text": "\n".join(part for part in text_parts if part),
            "tool_calls": tool_calls,
            "usage": {
                "input_tokens": raw_usage.get("input_tokens") or 0,
                "output_tokens": raw_usage.get("output_tokens") or 0,
                "cache_creation_input_tokens":
                    raw_usage.get("cache_creation_input_tokens") or 0,
                "cache_read_input_tokens": raw_usage.get("cache_read_input_tokens") or 0,
            },
        }

    def resume_paused(self, parsed) -> None:
        self.messages.append({"role": "assistant", "content": self._last_content})

    def add_tool_results(self, parsed, results) -> None:
        self.messages.append({"role": "assistant", "content": self._last_content})
        result_blocks = []
        for call, result in results:
            result_blocks.append(
                {
                    "type": "tool_result",
                    "tool_use_id": call["id"],
                    "content": json.dumps(result.get("response"), default=str)[:8000],
                }
            )
        self.messages.append({"role": "user", "content": result_blocks})


class _OpenAIProvider:
    def __init__(self, key, model, system, tools, max_tokens):
        self.key = key
        self.model = model
        self.tools = tools
        self.max_tokens = max_tokens
        self.messages: list[dict[str, Any]] = []
        if system:
            self.messages.append({"role": "system", "content": system})

    def start(self, message: str, parts: list[dict[str, Any]] | None = None) -> None:
        content = (_content_with_parts_openai(message, parts)
                   if parts else message)
        self.messages.append({"role": "user", "content": content})

    def request(self) -> tuple[str, dict[str, str], bytes]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": self.messages,
            "max_completion_tokens": self.max_tokens,
        }
        if self.tools:
            payload["tools"] = self.tools
            if self.model in _REASONING_EFFORT_NONE_MODELS:
                payload["reasoning_effort"] = "none"
        headers = {
            "authorization": f"Bearer {self.key}",
            "content-type": "application/json",
        }
        return OPENAI_URL, headers, json.dumps(payload).encode("utf-8")

    def parse(self, status: int, body: bytes) -> dict[str, Any]:
        payload = _json_or_error(status, body)
        choices = payload.get("choices") or []
        if not choices:
            raise AIProviderError("Provider returned no choices")
        message = choices[0].get("message") or {}
        finish_reason = choices[0].get("finish_reason")
        raw_calls = message.get("tool_calls") or []
        tool_calls = []
        for item in raw_calls:
            function = item.get("function") or {}
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except json.JSONDecodeError:
                arguments = {}
            tool_calls.append(
                {"id": item.get("id"), "name": function.get("name"), "arguments": arguments}
            )
        raw_usage = payload.get("usage") or {}
        self._last_message = message
        return {
            # "length" is OpenAI's name for running out of output tokens;
            # mapped so the shared loop gives both providers the same
            # cut-off handling.
            "stop_reason": "max_tokens" if finish_reason == "length" else finish_reason,
            "text": message.get("content") or "",
            "tool_calls": tool_calls,
            "usage": {
                "input_tokens": raw_usage.get("prompt_tokens", 0),
                "output_tokens": raw_usage.get("completion_tokens", 0),
            },
        }

    def add_tool_results(self, parsed, results) -> None:
        self.messages.append(self._last_message)
        for call, result in results:
            self.messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": json.dumps(result.get("response"), default=str)[:8000],
                }
            )


def select_price_row(
    rows: list[dict[str, Any]], *, provider: str, model: str
) -> dict[str, Any] | None:
    """Pick the most recent ai_prices row for (provider, model), or None.

    "Most recent" is the matching row with the greatest ``effective_date``
    (ISO 8601 strings sort lexicographically). Prices are ordinary records —
    editable live, never hardcoded — so a missing row is expected, not an
    error; the caller decides what that means (it records tokens with a
    null cost rather than failing the chat).
    """
    candidates = [
        row for row in rows if row.get("provider") == provider and row.get("model") == model
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda row: row.get("effective_date") or "")


def _optional_rate(price_row: dict[str, Any], field: str) -> int | None:
    """A per-million rate from a price row, or None when the cell is blank.

    Blank means "not known", never zero: a cache price nobody has entered
    must not price cache tokens as free.
    """
    raw = price_row.get(field)
    if raw is None or str(raw).strip() == "":
        return None
    return int(raw)


def compute_cost_cents(
    tokens_in: int,
    tokens_out: int,
    price_row: dict[str, Any] | None,
    *,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    largest_prompt_tokens: int = 0,
) -> int | None:
    """Integer-cent cost for a turn, or None when it cannot be priced.

    Money math stays in integer cents throughout: sum the raw
    tokens*per_million_cents products for every kind of token first, then
    floor once -- never a float division on money. Flooring each side
    separately before summing (the previous approach) silently
    undercounts cheap models: e.g. gpt-5-mini at 25c/M input, 200c/M
    output floors a 36,428-token call to 0+0=0c even though the combined
    cost is a real ~1c.

    None (cost unknown; the caller still records the tokens) when:

    - there is no price row for the model;
    - the turn read or wrote prompt cache and the row's matching cache
      rate is blank. Cache tokens are billed at their own rates, and a
      guessed rate is a wrong number stamped as a fact;
    - the row sets ``price_max_prompt_tokens`` and one round's whole
      prompt went over it. Some models charge a higher rate above a
      prompt size (Claude Haiku 5.5 above 100K tokens); this table holds
      one rate per row, so a turn past the line is unpriced rather than
      priced at the lower rate.
    """
    if price_row is None:
        return None
    input_rate = int(price_row.get("input_per_million_cents") or 0)
    output_rate = int(price_row.get("output_per_million_cents") or 0)
    total = tokens_in * input_rate + tokens_out * output_rate
    for tokens, field in (
        (cache_read_tokens, "cache_read_per_million_cents"),
        (cache_write_tokens, "cache_write_per_million_cents"),
    ):
        if not tokens:
            continue
        rate = _optional_rate(price_row, field)
        if rate is None:
            return None
        total += tokens * rate
    prompt_limit = _optional_rate(price_row, "price_max_prompt_tokens")
    if prompt_limit is not None and largest_prompt_tokens > prompt_limit:
        return None
    return total // 1_000_000


def cost_cents_for_usage(
    usage: dict[str, Any], price_row: dict[str, Any] | None
) -> int | None:
    """compute_cost_cents for a run_chat ``usage`` dict."""
    return compute_cost_cents(
        int(usage.get("input_tokens") or 0),
        int(usage.get("output_tokens") or 0),
        price_row,
        cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
        cache_write_tokens=int(usage.get("cache_creation_input_tokens") or 0),
        largest_prompt_tokens=int(usage.get("largest_prompt_tokens") or 0),
    )


def _json_or_error(status: int, body: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AIProviderError(f"Provider returned unreadable response (HTTP {status})") from exc
    if status >= 400:
        detail = payload.get("error")
        if isinstance(detail, dict):
            detail = detail.get("message") or json.dumps(detail)
        raise AIProviderError(f"Provider error (HTTP {status}): {str(detail)[:300]}")
    if not isinstance(payload, dict):
        raise AIProviderError("Provider returned a non-object response")
    return payload
