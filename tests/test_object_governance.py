"""Governance introspection: the placement table live, and the workflow
diagram compiled from declarations.

The claim under test is the one that separates this from every
hand-maintained workflow picture: because each kind of rule has exactly
one declared home, the diagram is COMPILED from the same declarations the
server enforces -- install a handler or add a transition and the next
render shows it, with no drawing to forget to update.
"""

import json
import pathlib

from conftest import stage_collection

import object_governance

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
PACKAGES = REPO_ROOT / "packages"
ROOTS = [PACKAGES / "app-payments" / "objects", PACKAGES / "app-invoices" / "objects"]


def setup_env(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    for pkg, name in (("app-invoices", "invoices"), ("app-payments", "payments"),
                      ("app-tasks", "tasks")):
        stage_collection(data_dir, pkg, name)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    return data_dir


def test_governs_answers_the_seven_layers_in_one_call(tmp_path, monkeypatch):
    data_dir = setup_env(tmp_path, monkeypatch)
    info = object_governance.governs("payments", base_dir=data_dir, roots=ROOTS)

    # gate: the schema names its hook, and the report says it fails closed
    assert info["gates"][0]["object_id"] == "hook_payments"
    assert "fails closed" in info["gates"][0]["note"]
    # reactions: parsed from HANDLES source, never by importing the objects
    reacting = {r["object_id"] for r in info["reactions"]}
    assert {"system_books", "system_invoice_status"} <= reacting
    # declarations: enums/relations/transitions from the schema itself
    assert "invoice_id" in info["declarations"]["relations"]
    assert info["declarations"]["relations"]["invoice_id"] == "invoices"


def test_governs_reads_transitions_with_their_guards(tmp_path, monkeypatch):
    data_dir = setup_env(tmp_path, monkeypatch)
    info = object_governance.governs("invoices", base_dir=data_dir, roots=ROOTS)
    moves = info["declarations"]["transitions"]["status"]
    targets = {t["to"] for t in moves["draft"]}
    assert targets == {"sent", "void"}
    # guards travel with the edge -- who may make the move is part of the map.
    # (invoices dropped its owner guards in app-invoices 0.15.0: who may move
    # an invoice is a staff field permission now, so tasks carries the example.)
    tasks = object_governance.governs("tasks", base_dir=data_dir, roots=ROOTS)
    draft = tasks["declarations"]["transitions"]["status"]["draft"]
    assert draft[0]["when"] == {"owner_id": "$user_id"}


def test_handles_parser_accepts_the_real_source_shape(tmp_path, monkeypatch):
    """books.py's HANDLES has a trailing comma -- legal Python, illegal
    JSON, and exactly the kind of gap that silently empties an index."""
    setup_env(tmp_path, monkeypatch)
    handlers = object_governance._handler_index(ROOTS)
    by_id = {h["object_id"]: h for h in handlers}
    assert "system_books" in by_id
    events = {(e["collection"], e["action"]) for e in by_id["system_books"]["events"]}
    assert ("invoices", "created") in events
    assert ("payments", "updated") in events


def test_mermaid_compiles_states_guards_gates_and_reactions(tmp_path, monkeypatch):
    data_dir = setup_env(tmp_path, monkeypatch)
    source = object_governance.workflow_mermaid("payments", base_dir=data_dir, roots=ROOTS)
    assert source.startswith("flowchart LR")
    assert 'gate: hook_payments' in source
    assert '-->|"on created"| system_books' in source
    # a reaction node is declared once even when it fires on several actions
    assert source.count('system_books[/"system_books"/]') == 1

    invoices = object_governance.workflow_mermaid("invoices", base_dir=data_dir, roots=ROOTS)
    assert "invoices_draft --> invoices_sent" in invoices   # an unguarded edge
    assert "system_invoice_portal_link" in invoices
    tasks = object_governance.workflow_mermaid("tasks", base_dir=data_dir, roots=ROOTS)
    assert 'tasks_draft -->|"owner_id=$user_id"| tasks_open' in tasks


def test_missing_layers_report_as_empty_not_as_errors(tmp_path, monkeypatch):
    """A collection with no hooks simply has no gate rows -- that IS the
    honest report, and a governance tool that raised on a plain collection
    would never get used."""
    data_dir = tmp_path / "data"
    stage_collection(data_dir, "app-links", "links")
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    info = object_governance.governs("links", base_dir=data_dir, roots=ROOTS)
    assert info["gates"] == []
    assert info["reactions"] == []
    assert info["declarations"]["transitions"] == {}
    source = object_governance.workflow_mermaid("links", base_dir=data_dir, roots=ROOTS)
    assert "links" in source          # renders a plain node, not a traceback


def test_unknown_collection_is_a_plain_empty_report(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    info = object_governance.governs("nothing_here", base_dir=data_dir, roots=ROOTS)
    assert info["collection"] == "nothing_here"
    assert info["gates"] == [] and info["views"] == []
    assert info["declarations"]["unique"] == []
    assert info["declarations"]["locked_when"] == []


def test_governs_reports_the_rules_enforced_inside_the_write_lock(tmp_path, monkeypatch):
    """`unique` and `locked_when` refuse writes for every writer. A
    placement table that left them out would say nothing stops a duplicate
    or an edit to settled data on a collection where something does."""
    data_dir = tmp_path / "data"
    (data_dir / "schemas").mkdir(parents=True)
    (data_dir / "schemas" / "entries.json").write_text(json.dumps({
        "name": "entries",
        "fields": [{"name": "id"}, {"name": "status"}, {"name": "ref"}, {"name": "owner_id"}],
        "unique": [{"fields": ["ref"], "scope": ["owner_id"]}],
        "locked_when": [{"when": {"status": "approved"}, "except": ["status"]}],
        "hooks": {"before_write": "hook_entries"},
    }))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))

    info = object_governance.governs("entries", base_dir=data_dir, roots=ROOTS)

    assert info["declarations"]["unique"] == [
        {"fields": ["ref"], "scope": ["owner_id"], "ignore_case": False}]
    assert info["declarations"]["locked_when"] == [
        {"when": {"status": ["approved"]}, "except": ["status"], "allow_delete": False}]
    # ...and the hook's note no longer says it only sees creates and updates.
    assert "delete" in info["gates"][0]["note"]


# --- the /flow page -----------------------------------------------------------

def _flow(payload):
    import object_execution
    import python_object_runtime
    runtime = python_object_runtime.PythonObjectRuntime()
    return object_execution.execute_object(
        runtime,
        object_execution.ObjectExecutionRequest("site_flow", method="GET", payload=payload),
        roots=[PACKAGES / "app-views" / "objects"]).result


def test_flow_page_renders_the_compiled_picture(tmp_path, monkeypatch):
    data_dir = setup_env(tmp_path, monkeypatch)
    # The page compiles reactions from the SERVER's object roots (in
    # production: the installed objects dir). Point the env at the package
    # that carries system_books so the compiled picture has its reactions.
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(PACKAGES / "app-payments" / "objects"))
    anon = _flow({})
    assert "Sign in" in anon["body"]          # the map is gated like the data

    index = _flow({"_identity": {"user_id": "dan"}})
    assert "/flow/invoices" in index["body"]

    detail = _flow({"_identity": {"user_id": "dan"}, "collection": "invoices"})
    body = detail["body"]
    assert "<svg" in body                      # the drawn state machine
    assert "system_books" in body              # reactions listed
    assert "flowchart LR" in body              # mermaid source for reuse
    guarded = _flow({"_identity": {"user_id": "dan"}, "collection": "tasks"})["body"]
    assert "owner_id = $user_id" in guarded    # guards are readable, not hidden


def test_flow_page_shows_the_rules_enforced_inside_the_write_lock(tmp_path, monkeypatch):
    """governs() reports `unique` and `locked_when`, and the page dropped
    them: a collection whose posted rows nobody can touch read on /flow as
    if only its hook stood in the way. Each rule is shown with its fields,
    its scope and condition, and the message a refused writer gets."""
    data_dir = tmp_path / "data"
    (data_dir / "schemas").mkdir(parents=True)
    (data_dir / "schemas" / "entries.json").write_text(json.dumps({
        "name": "entries",
        "fields": [{"name": "id"}, {"name": "status"}, {"name": "ref"},
                   {"name": "notes"}, {"name": "owner_id"}],
        "unique": [{"fields": ["ref"], "scope": ["owner_id"], "ignore_case": True,
                    "message": "That <ref> is taken."}],
        "locked_when": [{"when": {"status": ["approved", "billed"]},
                         "except": ["status", "notes"],
                         "message": "Approved entries are final."}],
    }))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))

    body = _flow({"_identity": {"user_id": "dan"}, "collection": "entries"})["body"]

    assert "Unique" in body and "Frozen" in body
    assert "<code>ref</code>" in body and "per <code>owner_id</code>" in body
    assert "ignoring case" in body
    assert "That &lt;ref&gt; is taken." in body          # escaped, like everything else
    assert "<code>status</code> is approved or billed" in body
    assert "may still change: <code>status</code>, <code>notes</code>" in body
    assert "cannot be deleted" in body
    assert "Approved entries are final." in body


def test_flow_page_says_when_nothing_is_enforced_in_the_lock(tmp_path, monkeypatch):
    data_dir = setup_env(tmp_path, monkeypatch)
    body = _flow({"_identity": {"user_id": "dan"}, "collection": "payments"})["body"]
    assert "Inside the write lock" in body
    assert "nothing frozen" in body


def test_flow_page_rejects_an_invalid_collection_name(tmp_path, monkeypatch):
    setup_env(tmp_path, monkeypatch)
    detail = _flow({"_identity": {"user_id": "dan"},
                    "collection": "../../../etc/passwd"})
    # An unusable name falls back to the index rather than echoing anything.
    assert "How things work" in detail["body"]


# --- the /urls page -------------------------------------------------------------

def test_urls_page_compiles_the_site_map(tmp_path, monkeypatch):
    """A hand-written sitemap is wrong within a week; a compiled one cannot
    be. Convention pages, routed patterns, view routes and the core API all
    appear, and the anonymous gate holds -- the complete map of a server's
    surface is reconnaissance data."""
    data_dir = setup_env(tmp_path, monkeypatch)
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR",
                       str(PACKAGES / "app-views" / "objects"))
    import object_execution
    import python_object_runtime
    runtime = python_object_runtime.PythonObjectRuntime()

    def page(payload):
        return object_execution.execute_object(
            runtime,
            object_execution.ObjectExecutionRequest("site_urls", method="GET",
                                                    payload=payload),
            roots=[PACKAGES / "app-views" / "objects"]).result

    assert "Sign in" in page({})["body"]
    body = page({"_identity": {"user_id": "dan"}})["body"]
    assert "/webhooks/{name}" in body          # core surface listed
    assert "site_flow" in body                 # convention pages discovered
    assert "convention" in body and "core" in body
