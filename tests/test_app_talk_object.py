"""Tests for packages/app-shell's Talk surface (site_talk / /talk).

Talk is a second projection of the same conversation as the shell: same
POST /api/ai/chat, same prefs/model/tools, same shell_commands history --
just staged as voice instead of transcript. These tests mirror the
package/renderer testing conventions used in tests/test_app_views_package.py
and add coverage specific to Talk's conversation-mode mic loop and the
places shell.py was patched to stay in sync with it.
"""

import importlib.util
import json
import re
import shutil
import subprocess

import pytest
from pathlib import Path

import object_execution
import object_packages
import object_permissions
import python_object_runtime

pytestmark = pytest.mark.node  # needs the `node` binary; `pytest -m node` selects these (scripts/release_gate.sh node)

PACKAGES_ROOT = Path(__file__).resolve().parents[1] / "packages"
APP_SHELL_DIR = PACKAGES_ROOT / "app-shell"
TALK_PATH = APP_SHELL_DIR / "objects" / "site" / "talk.py"
TALK_SOURCE = TALK_PATH.read_text()
SHELL_SOURCE = (APP_SHELL_DIR / "objects" / "site" / "shell.py").read_text()
SHELL_PREFS_SCHEMA = json.loads((APP_SHELL_DIR / "schemas" / "shell_preferences.json").read_text())


def _render_talk_html(user_id="u1"):
    """Import talk.py fresh and render its GET() body for a signed-in user,
    the same way the object runtime would -- used by tests that need the
    *actual evaluated* inline <script>, not just the Python source text."""
    spec = importlib.util.spec_from_file_location("site_talk_under_test", TALK_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class _NullLogger:
        def info(self, *args, **kwargs):
            pass

    module._logger = _NullLogger()
    return module.GET({"_identity": {"user_id": user_id}})["body"]


def _extract_inline_script(html):
    """Pull the content of the one bare `<script>...</script>` block (the
    page's own inline script, as opposed to the `<script src=...>` tags)."""
    blocks = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert blocks, "no inline <script> block found in rendered Talk HTML"
    return blocks[0]


def test_get_package_lists_site_talk_alongside_site_shell():
    package = object_packages.get_package("app-shell", root=PACKAGES_ROOT)

    assert package["id"] == "app-shell"
    assert {obj["id"] for obj in package["objects"]} == {"site_shell", "site_talk"}
    ids_to_paths = {obj["id"]: obj["path"] for obj in package["objects"]}
    assert ids_to_paths["site_talk"] == "objects/site/talk.py"


def test_dry_run_app_shell_package_is_safe(tmp_path):
    object_root = tmp_path / "objects"
    object_root.mkdir()

    plan = object_packages.dry_run_package(
        "app-shell",
        root=PACKAGES_ROOT,
        base_dir=tmp_path / "data",
        object_roots=[object_root],
    )

    assert plan["safe_to_install"] is True
    assert plan["warnings"] == []


def test_install_app_shell_package_writes_talk_object(tmp_path):
    data_dir = tmp_path / "data"
    object_root = tmp_path / "objects"
    object_root.mkdir()

    object_packages.install_package(
        "app-shell",
        root=PACKAGES_ROOT,
        base_dir=data_dir,
        object_roots=[object_root],
    )

    assert (object_root / "site" / "talk.py").is_file()
    # Convention routing (/talk -> site_talk, no site_routes record needed)
    # is exactly what lets a page-object addition create its own URL, the
    # same way /shell -> site_shell already works.
    import object_site_routes

    assert object_site_routes.convention_object_id("/talk") == "site_talk"
    assert object_site_routes.convention_object_id("/shell") == "site_shell"


def _app_shell_policy():
    payload = json.loads((APP_SHELL_DIR / "permissions" / "rules.json").read_text())
    return object_permissions.policy_from_dict({"access_mode": "role_based", "rules": payload["rules"]})


def test_talk_page_execute_is_public_like_shell():
    policy = _app_shell_policy()

    for object_id in ("site_shell", "site_talk"):
        decision = object_permissions.check_permission(
            None, object_permissions.EXECUTE, policy=policy, object_id=object_id
        )
        assert decision.allowed is True, object_id


def test_talk_object_serves_sign_in_prompt_when_anonymous(tmp_path):
    data_dir = tmp_path / "data"
    object_root = tmp_path / "objects"
    object_root.mkdir()
    object_packages.install_package(
        "app-shell", root=PACKAGES_ROOT, base_dir=data_dir, object_roots=[object_root]
    )

    runtime = python_object_runtime.PythonObjectRuntime(base_dir=data_dir)
    result = object_execution.execute_object(
        runtime,
        object_execution.ObjectExecutionRequest("site_talk", payload={"_identity": {}}),
        roots=[object_root],
    )

    assert result.ok is True
    body = result.result["body"]
    assert result.result["content_type"] == "text/html; charset=utf-8"
    assert "Sign in" in body
    assert "/login?next=/talk" in body


def test_talk_object_serves_stage_scaffolding_when_signed_in(tmp_path):
    data_dir = tmp_path / "data"
    object_root = tmp_path / "objects"
    object_root.mkdir()
    object_packages.install_package(
        "app-shell", root=PACKAGES_ROOT, base_dir=data_dir, object_roots=[object_root]
    )

    runtime = python_object_runtime.PythonObjectRuntime(base_dir=data_dir)
    result = object_execution.execute_object(
        runtime,
        object_execution.ObjectExecutionRequest(
            "site_talk", payload={"_identity": {"user_id": "u1"}}
        ),
        roots=[object_root],
    )

    assert result.ok is True
    body = result.result["body"]
    assert result.result["content_type"] == "text/html; charset=utf-8"
    # Stage/caption/mic scaffolding.
    assert 'id="stage"' in body
    assert 'id="capUser"' in body and 'id="capAssistant"' in body
    assert 'id="mic"' in body
    assert 'id="prompt"' in body
    assert 'href="/shell"' in body
    # Same brain: it is the /api/ai/chat call, not a new endpoint.
    assert "/api/ai/chat" in body
    # History is written server-side now; the page carries its session id
    # instead of a collections URL.
    assert "session_id: SESSION_ID" in body
    # The talk-mode system prompt marker, plus the base capabilities text
    # copied verbatim from shell.py (proves the two are still in sync).
    assert "You are in voice mode" in body
    assert "NEVER read ids, urls, uuids, or paths aloud" in body
    assert "MATERIALIZE PAGES" in body
    assert "u1" in body


def test_talk_source_pauses_recognition_around_tts_playback():
    """The core anti-feedback-loop requirement: the mic must not hear the
    machine talk. Assert the shape directly on source since it's an
    interaction between async callbacks that's easiest to prove by
    inspecting the wiring: speak() marks `speaking` and stops listening
    before playback, both playback-completion paths clear it and resume,
    and onend / startListening both respect the `speaking` flag.
    """
    assert "speaking = true" in TALK_SOURCE
    assert "stopListening();" in TALK_SOURCE

    speak_fn = re.search(r"async function speak\(text\) \{(.*?)\n\}\n", TALK_SOURCE, re.S)
    assert speak_fn, "speak() not found in talk.py"
    body = speak_fn.group(1)
    # speaking flips true and recognition RELEASE IS AWAITED before either
    # playback path -- not merely requested. iOS shares one audio session
    # between mic and speaker, and recognizer.stop() is a request whose
    # teardown completes asynchronously (onend); starting playback before
    # that finishes can play into a still-recording session and come out
    # silent, with no error anywhere -- Dan's own diagnosis of an iPad
    # that spoke on desktop but not there, verbatim: "listening while
    # talking, maybe not allowed."
    assert body.index("speaking = true") < body.index('await player.play()')
    assert body.index("await stopListeningAndWaitForRelease();") < body.index('await player.play()')
    # Both the server-TTS path and the speechSynthesis fallback route
    # playback-completion through the ONE shared stopSpeaking() (see
    # test_talk_stop_speaking_is_shared_by_natural_end_and_interrupt for
    # its actual cleanup behavior) rather than each duplicating
    # `speaking = false; resumeListeningIfNeeded();` inline -- that
    # duplication is exactly what would let a natural end and a
    # deliberate interrupt (headphones mode) drift apart.
    assert "player.onended = stopSpeaking;" in body
    assert "player.onerror = stopSpeaking;" in body
    assert "player.onstalled = stopSpeaking;" in body
    assert "speaking = false;" in TALK_SOURCE
    assert "resumeListeningIfNeeded();" in TALK_SOURCE

    # startListening() itself refuses to start while speaking, and the
    # recognizer's own onend only auto-restarts when not speaking.
    assert "if (!recognizer || listening || speaking) return;" in TALK_SOURCE
    assert "if (conversationMode && !speaking) startListening();" in TALK_SOURCE


def test_talk_source_conversation_mode_auto_restarts_on_end():
    assert "conversationMode" in TALK_SOURCE
    assert "recognizer.onend = () => {" in TALK_SOURCE
    assert "resumeListeningIfNeeded" in TALK_SOURCE


def test_talk_stripforspeech_strips_urls_and_view_paths():
    fn = re.search(r"function stripForSpeech\(text\) \{(.*?)\n\}\n", TALK_SOURCE, re.S)
    assert fn, "stripForSpeech() not found in talk.py"
    body = fn.group(1)
    assert "https?" in body
    assert "/views" in body


def test_talk_base_capabilities_match_shell_verbatim():
    """The views MATERIALIZE PAGES block must be copied verbatim into
    talk.py so the two prompts stay in sync, per the module docstring."""
    marker = "You can also MATERIALIZE PAGES"
    assert marker in TALK_SOURCE
    assert marker in SHELL_SOURCE

    talk_block = TALK_SOURCE[TALK_SOURCE.index(marker):TALK_SOURCE.index(marker) + 900]
    shell_block = SHELL_SOURCE[SHELL_SOURCE.index(marker):SHELL_SOURCE.index(marker) + 900]
    # Normalize away Python vs. JS string-literal concatenation syntax so
    # this compares the actual prose, not the quoting style.
    def normalize(s):
        s = re.sub(r'["\'+]|\\+', "", s)
        return re.sub(r"\s+", " ", s).strip()

    assert normalize(talk_block)[:400] == normalize(shell_block)[:400]


def test_talk_marker_instruction_has_worked_example():
    """Live use showed the model ignoring the [[view:<id>]] marker
    instruction; a literal worked example was added to the shared
    MATERIALIZE-PAGES block (in both files) to reinforce it."""
    example_id = "26b247ed-3b1a-4206-b060-1d92847194de"
    expected = f'Example reply: "Here are your open tasks. [[view:{example_id}]]"'

    spec = importlib.util.spec_from_file_location("site_talk_marker_example", TALK_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert expected in module.TALK_SYSTEM

    assert f"[[view:{example_id}]]" in SHELL_SOURCE
    assert "Example reply" in SHELL_SOURCE


def test_talk_marker_example_renders_verbatim_identical_in_shell_js(tmp_path):
    """Behavioral verbatim-sync check for the appended example specifically
    (the source-level verbatim test above only compares the first 400
    normalized chars of the block, which ends before the example): evaluate
    shell.py's actual system-prompt JS expression under node and confirm it
    contains the exact same example text as talk.py's TALK_SYSTEM."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    example_id = "26b247ed-3b1a-4206-b060-1d92847194de"
    expected = f'Example reply: "Here are your open tasks. [[view:{example_id}]]"'

    spec = importlib.util.spec_from_file_location("site_shell_under_test", APP_SHELL_DIR / "objects" / "site" / "shell.py")
    module = importlib.util.module_from_spec(spec)

    class _NullLogger:
        def info(self, *args, **kwargs):
            pass

    module._logger = _NullLogger()
    spec.loader.exec_module(module)

    script = module._SCRIPT
    start = script.index('system: "You are the shell')
    # The system prompt is a chain of string literals joined by `+`. Match
    # exactly that chain, so fields the request object carries after it
    # (context:, callbacks) can never leak into the probe.
    literal = r'"(?:[^"\\\n]|\\.)*"'
    chain = re.compile(rf"{literal}(?:\s*\+\s*{literal})*")
    match = chain.match(script, start + len("system: "))
    assert match, "could not find the system-prompt string expression in shell.py"
    expr = match.group(0)

    probe_path = tmp_path / "shell_system_probe.js"
    probe_path.write_text(f"const d = {expr};\nconsole.log(JSON.stringify(d));\n")
    result = subprocess.run([node, str(probe_path)], capture_output=True, text=True)
    assert result.returncode == 0, f"node probe failed:\n{result.stderr}"
    shell_system = json.loads(result.stdout)
    assert expected in shell_system


def test_talk_falls_back_to_tool_calls_for_the_view_path():
    assert "viewPathFromToolCalls" in TALK_SOURCE
    assert "create_record" in TALK_SOURCE
    assert "update_record" in TALK_SOURCE
    assert 'args.collection !== "views"' in TALK_SOURCE


# --- fresh model context per session (no shell_commands replay) ----------
#
# Root cause of the model ignoring the [[view:<id>]] marker in live use:
# Talk used to replay up to 1000 old shell_commands rows into aiHistory on
# every page load, and every historical turn recorded before the marker
# convention existed demonstrated the pre-marker habit -- in-context
# examples override instructions no matter how the system prompt is
# reworded. Talk must start each session with an empty aiHistory and only
# ever grow it from turns submitted in *this* session; shell.py's own
# replay (which drives its visible transcript, not just model context) is
# unaffected.


def test_talk_never_auto_resumes_a_session():
    """Talk reads shell_commands now -- but only to BUILD the session
    picker. Restoring old turns into model context is a hand action on
    the picker, never an automatic on load: a voice page that silently
    reloads twenty turns changes what the next answer means without the
    user hearing anything change. (The shell auto-resumes inside a
    30-minute window; eyes can see a restored transcript, ears cannot.)"""
    assert "loadHistory" not in TALK_SOURCE
    assert "let aiHistory = [];" in TALK_SOURCE
    load = TALK_SOURCE[TALK_SOURCE.index("async function loadSessions"):]
    load = load[:load.index("loadSessions();")]
    before_handler = load[:load.index('addEventListener("change"')]
    assert "aiHistory.push" not in before_handler
    # Turn WRITES are the server's inside /api/ai/chat; the page only
    # reads, to fold the picker, and declares its session on each call.
    assert "session_id: SESSION_ID" in TALK_SOURCE

    # aiHistory grows in exactly two places: submitTurn (the turn just
    # made) and the picker's change handler (an explicit resume).
    submit_turn = re.search(r"async function submitTurn\(input\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert submit_turn, "submitTurn() not found in talk.py"
    push_sites = [m.start() for m in re.finditer(r"aiHistory\.push\(", TALK_SOURCE)]
    assert len(push_sites) == 4   # 2 in submitTurn, 2 in the resume handler
    handler_at = TALK_SOURCE.index('addEventListener("change"')
    for site in push_sites:
        inside_submit = submit_turn.start() < site < submit_turn.end()
        inside_resume = site > handler_at
        assert inside_submit or inside_resume, site


def test_talk_object_no_longer_calls_loadhistory_on_page_load():
    html = _render_talk_html()
    script = _extract_inline_script(html)
    assert "loadHistory" not in script
    # initMic() must run AFTER loadPrefs() resolves, not as two independent
    # standalone calls -- see test_talk_init_order_loads_prefs_before_deciding_mic_path
    # for why the ordering itself is load-bearing, not just style.
    assert "loadPrefs().then(() => { initMic(); initCloudVoiceToggle(); initHeadphonesToggle(); });" in script


def test_shell_replay_into_model_context_is_unaffected():
    """shell.py's replay behavior stays as-is -- it drives the visible
    transcript on load (not just aiHistory), so it is unrelated to the
    Talk-specific in-context-examples problem."""
    assert "async function loadHistory()" in SHELL_SOURCE
    assert "shell_commands/records?limit=1000" in SHELL_SOURCE
    assert "aiHistory.push" in SHELL_SOURCE
    assert "loadHistory();" in SHELL_SOURCE


# --- shell.py patches (linkify + embed, extended stripForSpeech) ---------


def test_shell_finish_linkifies_and_embeds_views_paths():
    assert "function linkifyViews(html)" in SHELL_SOURCE
    assert "VIEWS_PATH_RE" in SHELL_SOURCE
    assert "viewembed" in SHELL_SOURCE
    assert 'target="_blank" rel="noopener">open ↗' in SHELL_SOURCE

    finish_fn = re.search(r"function finish\(out, text,.*?\n\}\n", SHELL_SOURCE, re.S)
    assert finish_fn, "finish() not found in shell.py"
    body = finish_fn.group(0)
    assert "linkifyViews(" in body
    assert "insertAdjacentElement(\"afterend\", embed)" in body


def test_shell_stripforspeech_strips_urls_and_view_paths():
    fn = re.search(r"function stripForSpeech\(text\) \{(.*?)\n\}\n", SHELL_SOURCE, re.S)
    assert fn, "stripForSpeech() not found in shell.py"
    body = fn.group(1)
    assert "https?" in body
    assert "/views" in body


# --- bug fixes: placeholder escaping + the dead submit path --------------
#
# The placeholder bug was a context mismatch: `…` is a JS/Python
# unicode escape, but the placeholder lives in plain HTML markup (the
# `body` string), not inside the `<script>` tag -- so the browser never
# gets a chance to interpret it and shows the six literal characters
# `…` instead of an ellipsis. `node --check` on the *actual evaluated*
# script is the strongest guard against this whole class of Python-string/
# JS-string escaping fault recurring; it is skipped (not failed) when node
# isn't on PATH, falling back to a source assertion that the placeholder
# is clean.


def test_talk_placeholder_has_no_backslash_escape():
    assert 'placeholder="or type...' in TALK_SOURCE
    assert "or type\\u2026" not in TALK_SOURCE
    assert "or type\\\\u2026" not in TALK_SOURCE

    html = _render_talk_html()
    assert 'placeholder="or type...' in html
    input_tag = re.search(r'<input name="line"[^>]*>', html)
    assert input_tag, "line input not found in rendered Talk HTML"
    assert "\\u2026" not in input_tag.group(0)
    assert "\\" not in input_tag.group(0)


def test_talk_evaluated_script_passes_node_check(tmp_path):
    html = _render_talk_html()
    script = _extract_inline_script(html)

    node = shutil.which("node")
    if not node:
        # No node on PATH in this environment -- fall back to the source
        # assertion above, which is the part node --check would have caught
        # for this specific bug class anyway.
        assert 'placeholder="or type...' in html
        return

    script_path = tmp_path / "talk_inline.js"
    script_path.write_text(script)
    result = subprocess.run(
        [node, "--check", str(script_path)], capture_output=True, text=True
    )
    assert result.returncode == 0, f"node --check failed:\n{result.stderr}"


def test_talk_submit_handler_reads_line_input_and_calls_submitturn():
    """The dead-send-button symptom: verify the actual wiring end to end --
    the form's submit listener is attached (not just present as dead code),
    it prevents default navigation, reads the named `line` input, and always
    calls submitTurn() so voice and typed input share one code path."""
    handler = re.search(
        r'document\.getElementById\("prompt"\)\.addEventListener\("submit", \(event\) => \{(.*?)\n\}\);',
        TALK_SOURCE,
        re.S,
    )
    assert handler, "submit listener not found in talk.py"
    body = handler.group(1)
    assert "event.preventDefault();" in body
    assert 'event.target.elements["line"]' in body
    assert "submitTurn(input)" in body
    # Manual submit folds in the voice buffer regardless of protocol state.
    assert "pendingText()" in body
    assert "resetTalkState();" in body


def test_talk_recognition_final_results_feed_the_same_submit_function():
    onresult = re.search(r"recognizer\.onresult = \(event\) => \{(.*?)\n  \};", TALK_SOURCE, re.S)
    assert onresult, "recognizer.onresult not found in talk.py"
    body = onresult.group(1)
    assert "processTranscript(isFinal)" in body
    # processTranscript() is the one funnel that can call submitTurn (via
    # finalizeVoiceSubmit) -- both the mic path and the form path resolve
    # to the same submitTurn() used for /api/ai/chat.
    assert "async function submitTurn(input)" in TALK_SOURCE
    assert "finalizeVoiceSubmit" in TALK_SOURCE
    finalize = re.search(r"function finalizeVoiceSubmit\(text\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert finalize
    assert "submitTurn(clean)" in finalize.group(1)


def test_talk_prefs_reads_go_through_pref_helper_not_raw_field_access():
    """A shell_preferences record written before a field existed in the
    schema won't have that key; `prefs.tools.split(",")` on undefined would
    throw and silently kill the turn (send button/voice submit both call
    submitTurn). pref() with a fallback closes that hole."""
    submit_turn = re.search(r"async function submitTurn\(input\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert submit_turn, "submitTurn() not found in talk.py"
    body = submit_turn.group(1)
    assert "prefs.tools.split" not in body
    assert 'pref("tools", DEFAULT_TOOLS)' in body
    assert 'pref("ai_model", DEFAULT_MODEL)' in body


# --- radio protocol: wake word / end word / VAD endpointing --------------


def test_talk_schema_bumped_with_radio_protocol_fields():
    assert SHELL_PREFS_SCHEMA["version"] == 7   # +talk_tts_engine, +talk_stt_engine, +talk_headphones_mode

    fields = {f["name"]: f for f in SHELL_PREFS_SCHEMA["fields"]}
    assert fields["talk_wake_word"]["default"] == "computer"
    assert fields["talk_end_word"]["default"] == "over"
    assert fields["talk_endpoint"]["type"] == "enum"
    assert fields["talk_endpoint"]["default"] == "silence"
    assert set(fields["talk_endpoint"]["enum"]) == {"silence", "word", "manual"}
    assert fields["talk_silence_ms"]["default"] == "1400"

    # The defaults are mirrored client-side so a first-ever load (before
    # loadPrefs() resolves) already behaves per spec.
    assert 'talk_wake_word: "computer"' in TALK_SOURCE
    assert 'talk_end_word: "over"' in TALK_SOURCE
    assert 'talk_endpoint: "silence"' in TALK_SOURCE
    assert 'talk_silence_ms: "1400"' in TALK_SOURCE


def test_talk_cloud_voice_prefs_default_off():
    fields = {f["name"]: f for f in SHELL_PREFS_SCHEMA["fields"]}
    # Both default to the free, local, zero-behavior-change option -- a
    # user who never opens settings must see EXACTLY today's behavior.
    assert fields["talk_tts_engine"]["type"] == "enum"
    assert fields["talk_tts_engine"]["default"] == "local"
    assert set(fields["talk_tts_engine"]["enum"]) == {"local", "openai"}
    assert fields["talk_stt_engine"]["type"] == "enum"
    assert fields["talk_stt_engine"]["default"] == "browser"
    assert set(fields["talk_stt_engine"]["enum"]) == {"browser", "openai"}

    assert 'talk_tts_engine: "local"' in TALK_SOURCE
    assert 'talk_stt_engine: "browser"' in TALK_SOURCE

    # The settings form must actually surface both, or they're invisible.
    default_form_fields = SHELL_PREFS_SCHEMA["forms"]["default"]["fields"]
    assert "talk_tts_engine" in default_form_fields
    assert "talk_stt_engine" in default_form_fields


def test_talk_cloud_voice_url_override():
    # "/talk?stt=openai" (or ?tts=openai) tries cloud voice for one page
    # load without touching settings or persisting anything -- both reader
    # functions must consult the URL before falling back to the stored
    # preference.
    override = re.search(r"function urlOverride\(param, allowed\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert override, "urlOverride() not found in talk.py"
    assert "URLSearchParams(location.search)" in override.group(1)

    tts_fn = re.search(r"function talkTtsEngine\(\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert tts_fn and 'urlOverride("tts", ["local", "openai"])' in tts_fn.group(1)

    stt_fn = re.search(r"function talkSttEngine\(\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert stt_fn and 'urlOverride("stt", ["browser", "openai"])' in stt_fn.group(1)


def test_talk_auto_mode_reliably_reaches_openai_engine(tmp_path):
    """Behavioral, not source-string: a real live test hit exactly this --
    "?tts=openai" set, still heard an espeak voice -- because "auto" mode
    used to prefer ANY browser-native speechSynthesis voice over the
    server unconditionally, before ever consulting the engine choice.
    Executes the actual talkTtsMode/talkTtsEngine/urlOverride functions
    under node with a handful of real scenarios, not a string match.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    # Pull each function verbatim (brace-counted scan to its own closing
    # brace) rather than hand-copying logic into the test -- a future edit
    # to talk.py is what this test must catch, not a frozen duplicate of it.
    def extract_function(name):
        start = TALK_SOURCE.index(f"function {name}(")
        depth = 0
        i = TALK_SOURCE.index("{", start)
        for j in range(i, len(TALK_SOURCE)):
            if TALK_SOURCE[j] == "{":
                depth += 1
            elif TALK_SOURCE[j] == "}":
                depth -= 1
                if depth == 0:
                    return TALK_SOURCE[start : j + 1]
        raise AssertionError(f"unbalanced braces extracting {name}()")

    functions = "\n".join(
        extract_function(name) for name in
        ("urlOverride", "talkTtsEngine", "talkSttEngine", "talkTtsMode")
    )

    probe = f"""
const DEFAULT_TALK_TTS = "auto";
const DEFAULT_TALK_TTS_ENGINE = "local";
const DEFAULT_TALK_STT_ENGINE = "browser";
let prefs = {{}};
let location = {{search: ""}};
function pref(name, fallback) {{
  const v = prefs[name];
  return v === undefined || v === null ? fallback : v;
}}
{functions}

const results = [];
// 1. Nobody touched anything: unchanged "auto" behavior (browser wins).
prefs = {{}}; location = {{search: ""}};
results.push(["default", talkTtsMode(), talkTtsEngine()]);

// 2. The persisted-setting case: talk_tts_engine=openai, mode left at
//    auto -- must now resolve to "server", not silently stay "auto".
prefs = {{talk_tts_engine: "openai"}}; location = {{search: ""}};
results.push(["persisted-openai", talkTtsMode(), talkTtsEngine()]);

// 3. The exact bug reported live: no persisted settings, only a
//    "?tts=openai" URL override -- must also resolve to "server".
prefs = {{}}; location = {{search: "?tts=openai"}};
results.push(["url-override", talkTtsMode(), talkTtsEngine()]);

// 4. Explicit "browser" mode is never overridden by engine choice --
//    it is an unconditional "always the browser's own voice" setting.
prefs = {{talk_tts: "browser", talk_tts_engine: "openai"}}; location = {{search: ""}};
results.push(["explicit-browser-mode", talkTtsMode(), talkTtsEngine()]);

console.log(JSON.stringify(results));
"""
    probe_path = tmp_path / "talk_tts_mode_probe.js"
    probe_path.write_text(probe)
    result = subprocess.run([node, str(probe_path)], capture_output=True, text=True)
    assert result.returncode == 0, f"node probe failed:\n{result.stderr}"
    outcomes = dict((row[0], (row[1], row[2])) for row in json.loads(result.stdout))

    assert outcomes["default"] == ("auto", "local")
    assert outcomes["persisted-openai"] == ("server", "openai")
    assert outcomes["url-override"] == ("server", "openai")
    assert outcomes["explicit-browser-mode"] == ("browser", "openai")


def test_reader_context_note_grounds_followups_in_real_links(tmp_path):
    """Behavioral: a real live session hit exactly this -- read_page
    fetched Techmeme, the model summarized it in prose with no link
    numbers, and the next turn ("go to that story about Astra") had no
    real href to resolve against because only the model's own prose
    survives in conversation history, never a tool's actual result.
    readerContextNote() re-grounds the NEXT turn in the real (capped)
    link list from object_ai.py's new tool_calls[].result echo.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    match = re.search(r"function readerContextNote\(\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert match, "readerContextNote() not found in talk.py"

    probe = f"""
let lastReaderPage = null;
function readerContextNote() {{{match.group(1)}\n}}

const results = {{}};
results.noPage = readerContextNote();

lastReaderPage = {{
  title: "Techmeme", final_url: "https://techmeme.com",
  links: [
    {{n: 1, label: "OpenAI announces Astra", href: "https://example.com/astra"}},
    {{n: 2, label: "Other story", href: "https://example.com/other"}},
  ],
}};
results.withPage = readerContextNote();

lastReaderPage = {{title: "Empty page", final_url: "https://example.com", links: []}};
results.noLinks = readerContextNote();

console.log(JSON.stringify(results));
"""
    probe_path = tmp_path / "reader_context_note_probe.js"
    probe_path.write_text(probe)
    result = subprocess.run([node, str(probe_path)], capture_output=True, text=True)
    assert result.returncode == 0, f"node probe failed:\n{result.stderr}"
    outcomes = json.loads(result.stdout)

    assert outcomes["noPage"] == ""
    assert outcomes["noLinks"] == ""
    assert "Techmeme" in outcomes["withPage"]
    assert "https://techmeme.com" in outcomes["withPage"]
    assert "OpenAI announces Astra" in outcomes["withPage"]
    assert "https://example.com/astra" in outcomes["withPage"]
    assert "Other story" in outcomes["withPage"]


def test_talk_captures_reader_result_and_resets_it_with_session():
    # The capture: a read_page tool call's echoed result (object_ai.py's
    # new tool_calls[].result) becomes lastReaderPage for the NEXT turn.
    assert (
        'const readerCall = (body.tool_calls || []).find((c) => c.name === "read_page" && c.result);'
        in TALK_SOURCE
    )
    assert "if (readerCall) lastReaderPage = readerCall.result;" in TALK_SOURCE

    # The reset: switching sessions must not carry a PREVIOUS session's
    # read page into a different conversation's context.
    reset_sites = [
        m.start() for m in re.finditer(r"aiHistory = \[\];", TALK_SOURCE)
    ]
    # One is the top-level declaration-adjacent initial value; the other
    # two are the "new session" / "resume a session" handlers, and both
    # must reset lastReaderPage right alongside aiHistory.
    assert len(reset_sites) >= 2
    for site in reset_sites:
        nearby = TALK_SOURCE[site : site + 120]
        if TALK_SOURCE[max(0, site - 4) : site] == "let ":
            continue  # the initial declaration, not a reset handler
        assert "lastReaderPage = null;" in nearby, (
            f"an aiHistory reset near offset {site} does not also reset lastReaderPage"
        )


def test_talk_page_has_cloud_voice_toggle_button():
    assert '<button type="button" id="cloudvoice" class="backlink" hidden>cloud voice: off</button>' in TALK_SOURCE
    assert "#cloudvoice, #headphonestoggle { background: none; border: none;" in TALK_SOURCE


def test_talk_init_order_loads_prefs_before_deciding_mic_path():
    # The real bug this guards: initMic() decides browser-vs-cloud ONCE,
    # synchronously, at load -- calling it before loadPrefs() resolves
    # means it always saw the shipped defaults, never the real stored
    # talk_stt_engine, so settings-based cloud STT could never activate
    # (only a ?stt= URL override, which doesn't depend on prefs, ever
    # could). initCloudVoiceToggle() has the identical dependency for its
    # initial label.
    assert "loadPrefs().then(() => { initMic(); initCloudVoiceToggle(); initHeadphonesToggle(); });" in TALK_SOURCE
    assert re.search(r"^initMic\(\);\s*$", TALK_SOURCE, re.M) is None, (
        "initMic() must not be called standalone before loadPrefs() resolves"
    )


def test_talk_cloud_voice_toggle_resolves_and_saves_both_engines_together(tmp_path):
    """Behavioral: executes the real resolvedCloudVoiceOn()/initCloudVoiceToggle()
    functions under node with a fake DOM/fetch, not a source-text match --
    clicking the toggle must flip BOTH talk_tts_engine and talk_stt_engine
    together (the whole point is one switch for "this mode", not two
    settings to remember), persist them via the real savePrefs()/api()
    call shape, and land on a query-string-free URL afterward so a stale
    ?stt=/?tts= link can never look like the toggle silently did nothing.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    def extract_function(name):
        start = TALK_SOURCE.index(f"function {name}(")
        depth = 0
        i = TALK_SOURCE.index("{", start)
        for j in range(i, len(TALK_SOURCE)):
            if TALK_SOURCE[j] == "{":
                depth += 1
            elif TALK_SOURCE[j] == "}":
                depth -= 1
                if depth == 0:
                    return TALK_SOURCE[start : j + 1]
        raise AssertionError(f"unbalanced braces extracting {name}()")

    def extract_async_function(name):
        start = TALK_SOURCE.index(f"async function {name}(")
        depth = 0
        i = TALK_SOURCE.index("{", start)
        for j in range(i, len(TALK_SOURCE)):
            if TALK_SOURCE[j] == "{":
                depth += 1
            elif TALK_SOURCE[j] == "}":
                depth -= 1
                if depth == 0:
                    return TALK_SOURCE[start : j + 1]
        raise AssertionError(f"unbalanced braces extracting {name}()")

    functions = "\n".join([
        extract_function("urlOverride"),
        extract_function("talkTtsEngine"),
        extract_function("talkSttEngine"),
        extract_function("resolvedCloudVoiceOn"),
        extract_async_function("api"),
        extract_async_function("savePrefs"),
        extract_function("initCloudVoiceToggle"),
    ])

    probe = f"""
const DEFAULT_TALK_TTS_ENGINE = "local";
const DEFAULT_TALK_STT_ENGINE = "browser";
const OWNER_ID = "dan";
let prefs = {{talk_tts_engine: "local", talk_stt_engine: "browser"}};
let location = {{search: "", pathname: "/talk", href: "/talk"}};
function pref(name, fallback) {{
  const v = prefs[name];
  return v === undefined || v === null ? fallback : v;
}}

const putCalls = [];
function fetch(path, opts) {{
  const body = opts.body ? JSON.parse(opts.body) : undefined;
  putCalls.push({{method: opts.method, path, body}});
  return Promise.resolve({{ok: true, json: () => Promise.resolve({{status: "ok"}})}});
}}

class FakeButton {{
  constructor() {{ this.hidden = true; this.textContent = ""; this.disabled = false; this._handlers = {{}}; }}
  addEventListener(name, fn) {{ this._handlers[name] = fn; }}
  click() {{ return this._handlers["click"](); }}
}}
const btn = new FakeButton();
const document = {{getElementById: (id) => id === "cloudvoice" ? btn : null}};

{functions}

const results = {{}};
initCloudVoiceToggle();
results.initialHidden = btn.hidden;
results.initialText = btn.textContent;

(async () => {{
  await btn.click();
  results.afterClickText = btn.textContent;
  results.putCalls = putCalls;
  results.finalHref = location.href;
  results.finalPrefs = prefs;
  console.log(JSON.stringify(results));
}})();
"""
    probe_path = tmp_path / "talk_cloud_toggle_probe.js"
    probe_path.write_text(probe)
    result = subprocess.run([node, str(probe_path)], capture_output=True, text=True)
    assert result.returncode == 0, f"node probe failed:\n{result.stderr}"
    outcome = json.loads(result.stdout)

    assert outcome["initialHidden"] is False
    assert outcome["initialText"] == "cloud voice: off"

    put_calls = outcome["putCalls"]
    assert len(put_calls) == 1
    call = put_calls[0]
    assert call["method"] == "PUT"
    assert call["path"] == "/collections/shell_preferences/records/dan"
    # Both engines flip TOGETHER in one call -- not two separate saves a
    # user could half-apply.
    assert call["body"] == {"talk_tts_engine": "openai", "talk_stt_engine": "openai"}

    assert outcome["finalPrefs"]["talk_tts_engine"] == "openai"
    assert outcome["finalPrefs"]["talk_stt_engine"] == "openai"
    # Lands on a clean, query-string-free URL -- no leftover ?tts=/?stt=
    # that could make the freshly-saved preference look inert.
    assert outcome["finalHref"] == "/talk"


def test_talk_headphones_mode_pref_defaults_off():
    fields = {f["name"]: f for f in SHELL_PREFS_SCHEMA["fields"]}
    assert fields["talk_headphones_mode"]["type"] == "boolean"
    assert fields["talk_headphones_mode"]["default"] == "false"
    default_form_fields = SHELL_PREFS_SCHEMA["forms"]["default"]["fields"]
    assert "talk_headphones_mode" in default_form_fields

    assert 'function talkHeadphonesMode() {' in TALK_SOURCE
    assert 'String(pref("talk_headphones_mode", "false")).trim() === "true"' in TALK_SOURCE


def test_talk_headphones_mode_wired_into_cloud_mic_click_handler():
    fn = re.search(r"function initCloudMic\(mic\) \{(.*?)\n\}\n", TALK_SOURCE, re.S)
    assert fn, "initCloudMic() not found in talk.py"
    body = fn.group(1)
    assert "if (talkHeadphonesMode()) {" in body
    assert "if (headphonesArmed) stopHeadphonesMode(mic); else await startHeadphonesMode(mic);" in body


def test_talk_headphones_mode_interrupts_speech_not_just_ignores_it():
    """The one genuinely new behavior versus push-to-talk: real speech
    detected WHILE the assistant is talking must interrupt it (safe only
    because headphones mean the mic can't be hearing the assistant's own
    voice), not be silently dropped or queued."""
    frame = re.search(r"function frame\(\) \{(.*?)\n  \}\n  headphonesRafId", TALK_SOURCE, re.S)
    assert frame, "headphones mode's frame() loop not found in talk.py"
    body = frame.group(1)
    assert "if (speaking) stopSpeaking();" in body


def test_talk_headphones_mode_rms_matches_the_browser_paths_technique(tmp_path):
    """Not a shared function (see the comment above headphonesRms in
    talk.py for why: the browser path's meter is tightly coupled to
    SpeechRecognition-specific state), but the same amplitude-analysis
    math -- getByteTimeDomainData -> normalize to [-1, 1] -> RMS."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    match = re.search(r"function headphonesRms\(analyser, data\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert match, "headphonesRms() not found in talk.py"

    probe = f"""
function headphonesRms(analyser, data) {{{match.group(1)}\n}}

const silent = {{getByteTimeDomainData: (arr) => arr.fill(128)}};
const loud = {{getByteTimeDomainData: (arr) => {{ for (let i = 0; i < arr.length; i++) arr[i] = i % 2 === 0 ? 0 : 255; }}}};

console.log(JSON.stringify({{
  silent: headphonesRms(silent, new Uint8Array(8)),
  loud: headphonesRms(loud, new Uint8Array(8)),
}}));
"""
    probe_path = tmp_path / "rms_probe.js"
    probe_path.write_text(probe)
    result = subprocess.run([node, str(probe_path)], capture_output=True, text=True)
    assert result.returncode == 0, f"node probe failed:\n{result.stderr}"
    outcome = json.loads(result.stdout)
    assert outcome["silent"] == 0
    assert outcome["loud"] > 0.9


def test_talk_headphones_mode_resets_alongside_session_switches():
    # A previous session's live, armed headphones mode must not survive a
    # session switch -- it holds an open mic stream that belongs to the
    # conversation that just ended.
    reset_sites = [
        m.start() for m in re.finditer(r"lastReaderPage = null;", TALK_SOURCE)
    ]
    handler_sites = [
        site for site in reset_sites
        if TALK_SOURCE[max(0, site - 4) : site] != "let "
    ]
    assert len(handler_sites) >= 2, "expected at least the new-session and resume-session handlers"
    for site in handler_sites:
        nearby = TALK_SOURCE[site : site + 200]
        assert "if (headphonesArmed) stopHeadphonesMode(document.getElementById(\"mic\"));" in nearby


def test_talk_page_has_headphones_toggle_button():
    assert '<button type="button" id="headphonestoggle" class="backlink" hidden>headphones: off</button>' in TALK_SOURCE
    assert "#cloudvoice, #headphonestoggle { background: none;" in TALK_SOURCE


def test_talk_headphones_toggle_hidden_unless_cloud_stt_and_saves_live_without_reload(tmp_path):
    """Behavioral: unlike the cloud-voice toggle (which reloads, since it
    changes which mic implementation initMic() wires up), this one must
    NOT reload -- it only changes behavior read fresh on each tap inside
    the already-running initCloudMic click handler."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    def extract_function(name):
        start = TALK_SOURCE.index(f"function {name}(")
        depth = 0
        i = TALK_SOURCE.index("{", start)
        for j in range(i, len(TALK_SOURCE)):
            if TALK_SOURCE[j] == "{":
                depth += 1
            elif TALK_SOURCE[j] == "}":
                depth -= 1
                if depth == 0:
                    return TALK_SOURCE[start : j + 1]
        raise AssertionError(f"unbalanced braces extracting {name}()")

    def extract_async_function(name):
        start = TALK_SOURCE.index(f"async function {name}(")
        depth = 0
        i = TALK_SOURCE.index("{", start)
        for j in range(i, len(TALK_SOURCE)):
            if TALK_SOURCE[j] == "{":
                depth += 1
            elif TALK_SOURCE[j] == "}":
                depth -= 1
                if depth == 0:
                    return TALK_SOURCE[start : j + 1]
        raise AssertionError(f"unbalanced braces extracting {name}()")

    functions = "\n".join([
        extract_function("urlOverride"),
        extract_function("talkSttEngine"),
        extract_function("talkHeadphonesMode"),
        extract_async_function("api"),
        extract_async_function("savePrefs"),
        extract_function("initHeadphonesToggle"),
    ])

    probe = f"""
const DEFAULT_TALK_STT_ENGINE = "browser";
const OWNER_ID = "dan";
let prefs = {{talk_stt_engine: "browser"}};
let location = {{search: ""}};
function pref(name, fallback) {{
  const v = prefs[name];
  return v === undefined || v === null ? fallback : v;
}}
const putCalls = [];
function fetch(path, opts) {{
  putCalls.push({{path, body: JSON.parse(opts.body)}});
  return Promise.resolve({{ok: true, json: () => Promise.resolve({{status: "ok"}})}});
}}
class FakeButton {{
  constructor() {{ this.hidden = true; this.textContent = ""; this.disabled = false; this._handlers = {{}}; }}
  addEventListener(name, fn) {{ this._handlers[name] = fn; }}
  click() {{ return this._handlers["click"](); }}
}}
const btn = new FakeButton();
const document = {{getElementById: (id) => id === "headphonestoggle" ? btn : null}};

{functions}

const results = {{}};
initHeadphonesToggle();
results.hiddenWhenBrowserStt = btn.hidden;

prefs = {{talk_stt_engine: "openai", talk_headphones_mode: "false"}};
initHeadphonesToggle();
results.shownWhenCloudStt = btn.hidden;
results.initialText = btn.textContent;

(async () => {{
  await btn.click();
  results.afterClickText = btn.textContent;
  results.putCalls = putCalls;
  results.finalPrefs = prefs;
  console.log(JSON.stringify(results));
}})();
"""
    probe_path = tmp_path / "headphones_toggle_probe.js"
    probe_path.write_text(probe)
    result = subprocess.run([node, str(probe_path)], capture_output=True, text=True)
    assert result.returncode == 0, f"node probe failed:\n{result.stderr}"
    outcome = json.loads(result.stdout)

    assert outcome["hiddenWhenBrowserStt"] is True
    assert outcome["shownWhenCloudStt"] is False
    assert outcome["initialText"] == "headphones: off"
    assert outcome["afterClickText"] == "headphones: on"
    assert outcome["putCalls"] == [
        {"path": "/collections/shell_preferences/records/dan", "body": {"talk_headphones_mode": "true"}}
    ]
    assert outcome["finalPrefs"]["talk_headphones_mode"] == "true"


def test_talk_stop_speaking_is_shared_by_natural_end_and_interrupt(tmp_path):
    """Behavioral: stopSpeaking() must be reachable both as a normal
    playback-ended handler AND as a deliberate interrupt call from
    outside speak() -- executes the real function under node against a
    fake Audio element and fake speechSynthesis.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    def extract_function(name):
        start = TALK_SOURCE.index(f"function {name}(")
        depth = 0
        i = TALK_SOURCE.index("{", start)
        for j in range(i, len(TALK_SOURCE)):
            if TALK_SOURCE[j] == "{":
                depth += 1
            elif TALK_SOURCE[j] == "}":
                depth -= 1
                if depth == 0:
                    return TALK_SOURCE[start : j + 1]
        raise AssertionError(f"unbalanced braces extracting {name}()")

    probe = f"""
let speaking = true;
let currentTtsObjectUrl = "blob:fake-url";
let revoked = null;
let cancelled = false;
let resumeCalled = false;
function resumeListeningIfNeeded() {{ resumeCalled = true; }}
const URL = {{revokeObjectURL: (u) => {{ revoked = u; }}}};
const fakePlayer = {{onended: "x", onerror: "x", onstalled: "x", paused: false, pause() {{ this.paused = true; }}}};
function sharedTtsAudio() {{ return fakePlayer; }}
const window = {{speechSynthesis: {{cancel: () => {{ cancelled = true; }}}}}};

{extract_function("stopSpeaking")}

stopSpeaking();
console.log(JSON.stringify({{
  speaking, revoked, cancelled, resumeCalled,
  playerPaused: fakePlayer.paused,
  handlersCleared: fakePlayer.onended === null && fakePlayer.onerror === null && fakePlayer.onstalled === null,
}}));
"""
    probe_path = tmp_path / "stop_speaking_probe.js"
    probe_path.write_text(probe)
    result = subprocess.run([node, str(probe_path)], capture_output=True, text=True)
    assert result.returncode == 0, f"node probe failed:\n{result.stderr}"
    outcome = json.loads(result.stdout)

    assert outcome["speaking"] is False
    assert outcome["revoked"] == "blob:fake-url"
    assert outcome["cancelled"] is True
    assert outcome["resumeCalled"] is True
    assert outcome["playerPaused"] is True
    assert outcome["handlersCleared"] is True

    # Both call sites must actually use it -- a duplicate inline cleanup
    # anywhere would mean an interrupt and a natural end could drift apart.
    assert "player.onended = stopSpeaking;" in TALK_SOURCE
    assert "utter.addEventListener(\"end\", stopSpeaking);" in TALK_SOURCE


def test_talk_wake_word_gating_discards_until_heard():
    process = re.search(r"function processTranscript\(isFinal\) \{(.*?)\n\}\n", TALK_SOURCE, re.S)
    assert process, "processTranscript() not found in talk.py"
    body = process.group(1)
    assert "if (armed) {" in body
    assert "findWakeSplit(combinedRaw, w)" in body
    # Nothing found yet -> stays armed and shows the dim hint, does not fold
    # into the active buffer.
    # Per-event splitting: cumulative interims restate the wake word
    # every event, so the split runs every event too (the recorded turn
    # "Show me my notes computer show me my notes" is the old behaviour).
    assert "if (w && split === null) {" in body
    assert "updateCaptionArmed();" in body

    armed_caption = re.search(r"function updateCaptionArmed\(\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert armed_caption
    assert "to address me" in armed_caption.group(1)
    assert '.add("armed")' in armed_caption.group(1)


def test_talk_wake_word_match_is_case_insensitive_word_boundary():
    find_split = re.search(r"function findWakeSplit\(text, word\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert find_split, "findWakeSplit() not found in talk.py"
    body = find_split.group(1)
    assert ".toLowerCase()" in body
    assert "tokenize(text)" in body
    # Whole-token compare, not substring -- via matchesWakeWord, which is
    # the exact match PLUS a bounded Damerau tolerance ("compture" arrived
    # for "computer" and the strict version invisibly discarded everything
    # said after it; see tests/test_talk_mobile.py for that contract).
    assert "matchesWakeWord(key, target)" in body


def test_talk_end_word_tail_match_and_strip():
    tail_match = re.search(r"function tailMatchesEndWord\(text, word\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert tail_match, "tailMatchesEndWord() not found in talk.py"
    body = tail_match.group(1)
    assert ".toLowerCase()" in body
    assert "tokens[tokens.length - 1]" in body  # only the tail token
    assert "tokens.slice(0, -1).join" in body  # strips it from the remainder

    word_key = re.search(r"function wordKey\(token\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert word_key, "wordKey() not found in talk.py"
    assert "[.,!?;:]" in word_key.group(1)  # tolerant of trailing punctuation

    process = re.search(r"function processTranscript\(isFinal\) \{(.*?)\n\}\n", TALK_SOURCE, re.S)
    assert process
    body = process.group(1)
    assert 'endpoint === "word" || endpoint === "silence"' in body
    assert "tailMatchesEndWord(active, ew)" in body
    assert "finalizeVoiceSubmit(stripped)" in body


def test_talk_empty_wake_word_captures_everything():
    process = re.search(r"function processTranscript\(isFinal\) \{(.*?)\n\}\n", TALK_SOURCE, re.S)
    assert process
    body = process.group(1)
    assert "armed = false;   // empty wake word: capture everything while the mic is on" in body


def test_talk_empty_end_word_falls_back_to_debounced_isfinal():
    process = re.search(r"function processTranscript\(isFinal\) \{(.*?)\n\}\n", TALK_SOURCE, re.S)
    assert process
    body = process.group(1)
    assert 'endpoint === "word" && !ew' in body
    assert "setTimeout(() => {" in body
    assert "}, 300);" in body   # short: stability endpointing owns the long wait now
    assert "finalizeVoiceSubmit(buffer);" in body


def test_talk_buffer_cleared_and_rearmed_after_any_submit():
    finalize = re.search(r"function finalizeVoiceSubmit\(text\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert finalize, "finalizeVoiceSubmit() not found in talk.py"
    body = finalize.group(1)
    assert "resetTalkState();" in body

    reset = re.search(r"function resetTalkState\(\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert reset, "resetTalkState() not found in talk.py"
    body = reset.group(1)
    assert 'buffer = "";' in body
    assert 'sessionLive = "";' in body
    assert "armed = true;" in body
    assert "clearTimeout(finalDebounceTimer);" in body

    # Manual submit also resets before/around submitTurn, per "after any
    # submit: clear the buffer and return to armed state".
    handler = re.search(
        r'document\.getElementById\("prompt"\)\.addEventListener\("submit", \(event\) => \{(.*?)\n\}\);',
        TALK_SOURCE,
        re.S,
    )
    assert handler
    assert "resetTalkState();" in handler.group(1)


def test_talk_manual_submit_bypasses_arming_and_joins_voice_plus_typed():
    handler = re.search(
        r'document\.getElementById\("prompt"\)\.addEventListener\("submit", \(event\) => \{(.*?)\n\}\);',
        TALK_SOURCE,
        re.S,
    )
    assert handler
    body = handler.group(1)
    assert "const typed = box.value.trim();" in body
    assert "const voice = conversationMode ? pendingText() : " in body
    assert "[voice, typed].filter(Boolean).join" in body


def test_talk_tts_pause_keeps_buffer_from_accumulating_machine_speech():
    """Recognition is already stopped for the whole speaking span (asserted
    elsewhere); this just confirms the VAD path independently refuses to run
    while speaking, since its getUserMedia stream is not gated by the
    recognizer's own stop/start."""
    vad = re.search(r"function evaluateVAD\(rms, now\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert vad, "evaluateVAD() not found in talk.py"
    assert "if (speaking || !conversationMode) {" in vad.group(1)

    meter = re.search(r"function updateMeterVisual\(rms\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert meter, "updateMeterVisual() not found in talk.py"
    assert "speaking ? 0 :" in meter.group(1)  # ring idles during playback


# --- mic level metering + VAD silence endpointing -------------------------


def test_talk_meter_uses_getusermedia_and_analysernode():
    start_meter = re.search(r"async function startMeter\(\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert start_meter, "startMeter() not found in talk.py"
    body = start_meter.group(1)
    assert "navigator.mediaDevices.getUserMedia({audio: true})" in body
    assert "createMediaStreamSource(micStream)" in body
    assert "createAnalyser()" in body
    assert "requestAnimationFrame(frame)" in body


def test_talk_noise_floor_calibration_then_threshold():
    start_meter = re.search(r"async function startMeter\(\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert start_meter
    body = start_meter.group(1)
    assert "CALIBRATION_MS" in body
    assert "calibrationSamples.push(rms)" in body
    assert "noiseFloor = avg;" in body
    assert "speechThreshold = Math.max(avg * 3, MIN_SPEECH_THRESHOLD);" in body
    assert "const CALIBRATION_MS = 800;" in TALK_SOURCE


def test_talk_silence_timer_submits_buffer_respecting_wake_gate():
    vad = re.search(r"function evaluateVAD\(rms, now\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert vad
    body = vad.group(1)
    assert "utteranceStarted" in body
    assert "bufferHasContent()" in body
    assert "now - silenceStartTs < silenceMs()) return;" in body
    assert "if (armed) {" in body
    assert "resetTalkState();" in body  # discard, not submit, if never woken
    assert "finalizeVoiceSubmit(pendingText());" in body  # submit once woken


def test_talk_meter_stream_released_when_conversation_mode_turns_off():
    stop_meter = re.search(r"function stopMeter\(\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert stop_meter, "stopMeter() not found in talk.py"
    body = stop_meter.group(1)
    assert "cancelAnimationFrame(meterRafId)" in body
    assert "audioCtx.close()" in body
    assert "micStream.getTracks().forEach((t) => t.stop())" in body
    assert 'ring.hidden = true;' in body  # visibly dead -- the privacy indicator

    mic_click = re.search(r'mic\.addEventListener\("click", \(\) => \{(.*?)\n  \}\);', TALK_SOURCE, re.S)
    assert mic_click, "mic click handler not found in talk.py"
    body = mic_click.group(1)
    # The OFF path must still release the stream from here -- that is what
    # this test is for, and the privacy indicator depends on it.
    assert "stopMeter();" in body
    # The ON path starts the meter AT THE CLICK -- deliberately, again,
    # after the deferred design killed desktop endpointing (a meter
    # started mid-speech calibrates on the voice itself). The iOS
    # exclusive-mic theft is handled by the conviction instead, and the
    # conviction flag gates the restart (see tests/test_talk_mobile.py's
    # design history note).
    assert "startMeter()" in body
    assert "!meterContended" in body


def test_talk_endpoint_mode_helper_validates_and_defaults():
    fn = re.search(r"function endpointMode\(\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert fn, "endpointMode() not found in talk.py"
    body = fn.group(1)
    assert '"word"' in body and '"manual"' in body and '"silence"' in body
    assert "DEFAULT_ENDPOINT" in body


def test_talk_helper_functions_behave_correctly_under_node():
    """Behavioral (not just source-string) coverage for the pure word-match
    helpers, run against the actual evaluated script when node is available."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    html = _render_talk_html()
    script = _extract_inline_script(html)
    start = script.index("function tokenize(text)")
    end = script.index("function resetTalkState()")
    helpers = script[start:end]

    probe = (
        helpers
        + "\nconsole.log(JSON.stringify({"
        + 'wake: findWakeSplit("hey computer turn on the lights", "computer"),'
        + 'noWake: findWakeSplit("turn on the lights", "computer"),'
        + 'wakeCasePunct: findWakeSplit("Computer, whats the time", "computer"),'
        + 'endStrip: tailMatchesEndWord("turn on the lights over", "over"),'
        + 'endStripPunct: tailMatchesEndWord("turn on the lights, over.", "over"),'
        + 'noEnd: tailMatchesEndWord("turn on the lights", "over"),'
        + "}));\n"
    )
    result = subprocess.run([node, "-e", probe], capture_output=True, text=True)
    assert result.returncode == 0, f"node probe failed:\n{result.stderr}"
    out = json.loads(result.stdout)
    assert out["wake"] == "turn on the lights"
    assert out["noWake"] is None
    assert out["wakeCasePunct"] == "whats the time"
    assert out["endStrip"] == "turn on the lights"
    assert out["endStripPunct"] == "turn on the lights,"
    assert out["noEnd"] is None


# --- voice engine preference (talk_tts: auto / server / browser) ---------


def test_talk_tts_schema_field_added_with_default_auto():
    fields = {f["name"]: f for f in SHELL_PREFS_SCHEMA["fields"]}
    assert fields["talk_tts"]["type"] == "enum"
    assert fields["talk_tts"]["default"] == "auto"
    assert set(fields["talk_tts"]["enum"]) == {"auto", "server", "browser"}
    assert "talk_tts" in SHELL_PREFS_SCHEMA["forms"]["default"]["fields"]

    # Client-side defaults mirror the schema default in both objects.
    assert 'talk_tts: "auto"' in TALK_SOURCE
    assert 'talk_tts: "auto"' in SHELL_SOURCE


def test_talk_speak_routes_by_talk_tts_preference():
    fn = re.search(r"async function speak\(text\) \{(.*?)\n\}\n", TALK_SOURCE, re.S)
    assert fn, "speak() not found in talk.py"
    body = fn.group(1)
    assert "talkTtsMode()" in body
    assert 'mode === "browser"' in body
    assert 'mode === "auto" && window.speechSynthesis && hasLocalVoice()' in body
    assert "speakBrowser(spoken)" in body
    # "server" (and "auto" without a local voice) keep the original POST
    # /api/tts-first, speechSynthesis-fallback behavior.
    assert '/api/tts' in body
    assert "catch (e) {" in body

    mode_fn = re.search(r"function talkTtsMode\(\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert mode_fn, "talkTtsMode() not found in talk.py"
    assert '"server"' in mode_fn.group(1) and '"browser"' in mode_fn.group(1)
    assert "DEFAULT_TALK_TTS" in mode_fn.group(1)
    assert 'const DEFAULT_TALK_TTS = "auto";' in TALK_SOURCE


def test_talk_speak_browser_sets_and_clears_speaking_flag():
    """The browser-voice path must uphold the same recognition-pause
    contract as the server path: set `speaking` and stop listening before
    the utterance, clear it and resume only once the utterance ends."""
    fn = re.search(r"async function speakBrowser\(text\) \{(.*?)\n\}\n", TALK_SOURCE, re.S)
    assert fn, "speakBrowser() not found in talk.py"
    body = fn.group(1)
    assert "speaking = true;" in body
    # Awaits the real mic release, same as the server-TTS path, and for
    # the same iOS shared-audio-session reason.
    assert "await stopListeningAndWaitForRelease();" in body
    assert "speaking = false; resumeListeningIfNeeded();" in body
    assert body.index("speaking = true;") < body.index("window.speechSynthesis.speak(utter);")
    assert "utter.addEventListener(\"end\"," in body

    # "browser" mode, the "auto"-with-a-local-voice shortcut, and the
    # server-mode fallback all funnel through this one function -- no
    # separate untracked speechSynthesis path.
    speak_fn = re.search(r"async function speak\(text\) \{(.*?)\n\}\n", TALK_SOURCE, re.S)
    assert speak_fn
    assert speak_fn.group(1).count("speakBrowser(spoken)") == 3


def test_talk_pick_voice_prefers_named_then_local_english_else_default():
    assert "const PREFERRED_VOICE_RE = /Samantha|Ava|Karen|Daniel/;" in TALK_SOURCE

    fn = re.search(r"function pickVoice\(\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert fn, "pickVoice() not found in talk.py"
    body = fn.group(1)
    assert "PREFERRED_VOICE_RE.test(v.name)" in body
    assert "v.localService && /^en/i.test(v.lang)" in body
    assert "return localEn || null;" in body

    has_local = re.search(r"function hasLocalVoice\(\) \{(.*?)\n\}", TALK_SOURCE, re.S)
    assert has_local, "hasLocalVoice() not found in talk.py"
    assert "v.localService" in has_local.group(1)


def test_talk_voice_picking_behaves_correctly_under_node(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    html = _render_talk_html()
    script = _extract_inline_script(html)
    start = script.index("const PREFERRED_VOICE_RE")
    end = script.index("async function speakBrowser(text)")
    helpers = script[start:end]

    probe = (
        "let voicesFixture = [];\n"
        "const window = {speechSynthesis: {getVoices: () => voicesFixture}};\n"
        + helpers
        + "\n"
        "voicesFixture = [\n"
        "  {name: 'Generic Voice', lang: 'en-US', localService: true},\n"
        "  {name: 'Karen', lang: 'en-AU', localService: true},\n"
        "];\n"
        "const named = pickVoice();\n"
        "voicesFixture = [{name: 'Generic Voice', lang: 'en-US', localService: true}];\n"
        "const localEn = pickVoice();\n"
        "voicesFixture = [{name: 'Generic Voice', lang: 'fr-FR', localService: false}];\n"
        "const none = pickVoice();\n"
        "voicesFixture = [{name: 'Generic Voice', lang: 'en-US', localService: true}];\n"
        "const anyLocalTrue = hasLocalVoice();\n"
        "voicesFixture = [];\n"
        "const anyLocalFalse = hasLocalVoice();\n"
        "console.log(JSON.stringify({\n"
        "  named: named && named.name,\n"
        "  localEn: localEn && localEn.name,\n"
        "  none,\n"
        "  anyLocalTrue,\n"
        "  anyLocalFalse,\n"
        "}));\n"
    )
    probe_path = tmp_path / "voice_probe.js"
    probe_path.write_text(probe)
    result = subprocess.run([node, str(probe_path)], capture_output=True, text=True)
    assert result.returncode == 0, f"node probe failed:\n{result.stderr}"
    out = json.loads(result.stdout)
    assert out["named"] == "Karen"
    assert out["localEn"] == "Generic Voice"
    assert out["none"] is None
    assert out["anyLocalTrue"] is True
    assert out["anyLocalFalse"] is False


def test_shell_speak_routes_by_talk_tts_preference():
    fn = re.search(r"async function speak\(text\) \{(.*?)\n\}\n", SHELL_SOURCE, re.S)
    assert fn, "speak() not found in shell.py"
    body = fn.group(1)
    assert "talkTtsMode()" in body
    assert 'mode === "browser"' in body
    assert 'mode === "auto" && window.speechSynthesis && hasLocalVoice()' in body
    assert "speakBrowser(spoken)" in body
    assert '/api/tts' in body
    assert "catch (e) {" in body

    assert "function talkTtsMode() {" in SHELL_SOURCE
    assert "function speakBrowser(text) {" in SHELL_SOURCE
    assert "function pickVoice() {" in SHELL_SOURCE
    assert "function hasLocalVoice() {" in SHELL_SOURCE
    assert "const PREFERRED_VOICE_RE = /Samantha|Ava|Karen|Daniel/;" in SHELL_SOURCE
    assert 'const DEFAULT_TALK_TTS = "auto";' in SHELL_SOURCE
