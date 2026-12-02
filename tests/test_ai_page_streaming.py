"""The shell and Talk pages show the reply as it is written.

Both pages ask /api/ai/chat for a stream and read it with one small
function, chatTurn(), that returns the same [ok, body] pair the JSON call
did -- body being the final ``done`` event -- so everything after the call
(rendering, history, speech, view detection) is untouched. A response that
is not an event stream is read as JSON, which keeps refusals made before
the provider call (and any proxy that answers JSON) working.

The script is checked AFTER Python evaluates the page source: the JS lives
inside a Python string, and a "\\n" written once instead of twice would put
a raw newline inside a JS string literal and break the whole page.
"""

import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.node  # needs the `node` binary; `pytest -m node` selects these (scripts/release_gate.sh node)

SITE = Path(__file__).resolve().parents[1] / "packages" / "app-shell" / "objects" / "site"


def _script(name):
    spec = importlib.util.spec_from_file_location(f"site_{name}_streaming_probe", SITE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._SCRIPT


def _chat_turn_source(script):
    match = re.search(r"async function chatTurn\(payload, onText\) \{.*?\n\}\n", script, re.S)
    assert match, "chatTurn() not found"
    return match.group(0)


@pytest.mark.parametrize("page", ["shell", "talk"])
def test_pages_ask_for_a_stream_and_fall_back_to_json(page):
    source = _chat_turn_source(_script(page))
    assert '"/api/ai/chat"' in source
    assert "{stream: true}" in source
    assert 'accept: "text/event-stream, application/json"' in source
    assert 'if (!type.startsWith("text/event-stream") || !res.body) return [res.ok, await res.json()];' in source
    # Escapes survived Python: JS sees backslash-n, not a raw newline.
    assert 'buffer.indexOf("\\n\\n")' in source
    assert 'block.split("\\n")' in source
    assert 'event === "done"' in source and 'event === "error"' in source


def test_shell_streams_into_the_pending_line_then_finishes_with_the_final_reply():
    script = _script("shell")
    assert "const [ok, body] = await chatTurn(" in script
    assert "showDelta);" in script
    assert 'await api("POST", "/api/ai/chat"' not in script
    # The authoritative reply still renders through finish().
    assert "finish(out, ok ? body.reply : body.error," in script


def test_talk_streams_into_the_caption_but_speaks_only_the_final_reply():
    script = _script("talk")
    assert "[ok, body] = await chatTurn(" in script
    assert 'await api("POST", "/api/ai/chat"' not in script
    submit = re.search(r"async function submitTurn\(input\) \{(.*?)\n\}", script, re.S).group(1)
    delta = submit[submit.index("const showDelta"):submit.index("[ok, body] = await chatTurn(")]
    assert "capAssistant.textContent" in delta
    assert "speak(" not in delta                    # never speaks a partial reply
    assert "stripViewMarker(streamed)" in delta      # the machine marker never shows
    assert "speak(replyText);" in submit


NODE_PROBE = r"""
%(chat_turn)s

function streamOf(chunks) {
  let i = 0;
  return {getReader() { return {read: async () =>
    i < chunks.length ? {value: new TextEncoder().encode(chunks[i++]), done: false}
                      : {value: undefined, done: true}}; }};
}
function response(type, chunks, json, ok) {
  return {ok, headers: {get: () => type}, body: chunks ? streamOf(chunks) : null,
          json: async () => json};
}
let next = null;
let sent = null;
globalThis.fetch = async (url, init) => { sent = JSON.parse(init.body); return next; };

(async () => {
  const out = {};
  const sse = 'event: text\ndata: {"text": "Hel"}\n\nevent: te' +
              'xt\ndata: {"text": "lo"}\n\nevent: tool_call\ndata: {"name": "x"}\n\n' +
              'event: done\ndata: {"status": "ok", "reply": "Hello"}\n\n';
  next = response("text/event-stream; charset=utf-8", [sse.slice(0, 17), sse.slice(17, 50), sse.slice(50)], null, true);
  const deltas = [];
  out.streamed = await chatTurn({message: "hi"}, (t) => deltas.push(t));
  out.deltas = deltas;
  out.sentStream = sent.stream;

  next = response("text/event-stream", ['event: error\ndata: {"status": "error", "error": "boom"}\n\n'], null, true);
  out.error = await chatTurn({message: "hi"}, null);

  next = response("application/json", null, {status: "error", error: "No anthropic key"}, false);
  out.json = await chatTurn({message: "hi"}, null);

  next = response("text/event-stream", ['event: text\ndata: {"text": "cut"}\n\n'], null, true);
  out.cut = await chatTurn({message: "hi"}, null);
  console.log(JSON.stringify(out));
})();
"""


@pytest.mark.parametrize("page", ["shell", "talk"])
def test_chat_turn_reassembles_events_split_across_reads(page, tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    probe = tmp_path / "chat_turn_probe.js"
    probe.write_text(NODE_PROBE % {"chat_turn": _chat_turn_source(_script(page))})
    result = subprocess.run([node, str(probe)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["deltas"] == ["Hel", "lo"]
    assert out["streamed"] == [True, {"status": "ok", "reply": "Hello"}]
    assert out["sentStream"] is True
    assert out["error"] == [False, {"status": "error", "error": "boom"}]
    assert out["json"] == [False, {"status": "error", "error": "No anthropic key"}]
    assert out["cut"][0] is False and "stopped" in out["cut"][1]["error"]


@pytest.mark.parametrize("page", ["shell", "talk"])
def test_page_script_parses_under_node(page):
    """The whole evaluated script must be valid JavaScript: a syntax error
    anywhere breaks the page in every browser."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    result = subprocess.run([node, "--check", "-"], input=re.sub(r"</?script[^>]*>", "", _script(page)), capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
