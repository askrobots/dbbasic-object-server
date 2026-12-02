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
from typing import Any, Callable, Mapping

DEFAULT_MAX_ROUNDS = 6
MAX_ROUNDS_LIMIT = 12
DEFAULT_MAX_TOKENS = 1024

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
) -> dict[str, Any]:
    """Run one chat turn, looping through tool calls until a final reply.

    ``history`` is prior conversation turns ({"role": "user"|"assistant",
    "content": ...}) so a caller can resume a conversation it logged —
    the server itself stays stateless about chats.

    ``system`` is the stable instruction text; ``context`` is per-request
    system text that changes every turn (the local time, the last page
    read). They are kept apart so the stable part can be cached: see
    _AnthropicProvider.request.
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
        provider = _AnthropicProvider(key, model, system, tools or [], max_tokens,
                                      context=context, cache=cache)
    else:
        provider = _OpenAIProvider(key, model, _join_system(system, context),
                                   tools or [], max_tokens)

    for turn in normalize_history(history):
        provider.messages.append(turn)
    provider.start(message.strip(), attachments or None)
    tool_log: list[dict[str, Any]] = []
    usage = new_usage()

    for round_index in range(rounds):
        status, body = send_http(*provider.request())
        parsed = provider.parse(status, body)
        add_usage(usage, parsed["usage"])

        if not parsed["tool_calls"]:
            return {
                "reply": parsed["text"],
                "rounds": round_index + 1,
                "tool_calls": tool_log,
                "usage": usage,
            }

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

    return {
        "reply": parsed["text"] or "(stopped after reaching the tool-call round limit)",
        "rounds": rounds,
        "tool_calls": tool_log,
        "usage": usage,
        "truncated": True,
    }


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
    def __init__(self, key, model, system, tools, max_tokens, *, context=None, cache=True):
        self.key = key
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
