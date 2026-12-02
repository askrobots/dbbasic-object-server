"""The shell's AI defaults track the current Claude models.

Every place a default model is defined has to move together: the server
constant, the shell and Talk pages' own fallbacks, and the stored
preference's schema default. A page that still falls back to an older id
sends that id on every turn of a user who never ran /model, whatever the
server constant says -- so these assert each definition, not just one.
"""

import csv
import json
from pathlib import Path

import object_server

REPO = Path(__file__).resolve().parents[1]
PACKAGES = REPO / "packages"
CURRENT_DEFAULT = "anthropic:claude-haiku-5-5"


def _seed_prices():
    path = PACKAGES / "app-settings" / "seed" / "ai_prices.tsv"
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle, delimiter="\t"))


def test_server_default_model_is_claude_haiku_5_5():
    assert object_server.DEFAULT_AI_MODEL == CURRENT_DEFAULT


def test_shell_and_talk_pages_fall_back_to_the_same_default():
    shell = (PACKAGES / "app-shell" / "objects" / "site" / "shell.py").read_text()
    talk = (PACKAGES / "app-shell" / "objects" / "site" / "talk.py").read_text()
    assert f'ai_model: "{CURRENT_DEFAULT}"' in shell
    assert f'ai_model: "{CURRENT_DEFAULT}"' in talk
    assert f'const DEFAULT_MODEL = "{CURRENT_DEFAULT}";' in talk
    schema = json.loads(
        (PACKAGES / "app-shell" / "schemas" / "shell_preferences.json").read_text()
    )
    field = next(f for f in schema["fields"] if f["name"] == "ai_model")
    assert field["default"] == CURRENT_DEFAULT


def test_model_ids_never_carry_date_suffixes_in_defaults_or_prices():
    """Current Claude ids are bare aliases; a dated id would pin a snapshot
    the provider may retire, and a price row keyed on one never matches the
    bare id the shell sends."""
    import re

    for row in _seed_prices():
        if row["provider"] == "anthropic":
            assert not re.search(r"-\d{8}$", row["model"]), row["model"]
    assert not re.search(r"-\d{8}$", CURRENT_DEFAULT)


def test_price_rows_exist_for_the_claude_5_5_family():
    rows = {row["model"]: row for row in _seed_prices() if row["provider"] == "anthropic"}
    expected = {
        "claude-haiku-5-5": ("10", "50"),
        "claude-sonnet-5-5": ("200", "1000"),
        "claude-opus-5-5": ("400", "2000"),
    }
    for model, (cents_in, cents_out) in expected.items():
        assert rows[model]["input_per_million_cents"] == cents_in
        assert rows[model]["output_per_million_cents"] == cents_out
    # Older rows stay: a stored model choice from before keeps its price.
    for model in ("claude-haiku-4-5", "claude-sonnet-5", "claude-opus-4-8"):
        assert model in rows


def test_docs_name_the_current_default():
    for doc in ("shell-and-ai.md", "http-api-contract.md", "single-vm-deployment.md"):
        text = (REPO / "docs" / doc).read_text()
        assert CURRENT_DEFAULT in text, doc
    seed = (PACKAGES / "app-docs" / "seed" / "doc_pages.tsv").read_text()
    assert "DBBASIC_AI_DEFAULT_MODEL=anthropic:claude-haiku-5-5" in seed


def _seed_page(slug):
    csv.field_size_limit(10**9)
    path = PACKAGES / "app-docs" / "seed" / "doc_pages.tsv"
    with path.open(newline="", encoding="utf-8") as handle:
        return next(r for r in csv.DictReader(handle, delimiter="\t") if r["id"] == slug)["content"]


def test_public_docs_site_carries_the_current_shell_and_ai_page():
    """/docs serves seeded copies of docs/. The shell-and-ai copy differs
    from the file only by its dropped title and site-style links, so a
    section added to one and not the other is drift."""
    import re

    doc = (REPO / "docs" / "shell-and-ai.md").read_text()
    body = doc.split("\n", 2)[2]
    body = body.replace("cloud voice paths above (", "cloud voice paths below (")
    body = re.sub(r"\]\(([a-z0-9-]+)\.md\)", r"](/docs/\1)", body)
    assert _seed_page("shell-and-ai").strip() == body.strip()

    contract = (REPO / "docs" / "http-api-contract.md").read_text()
    start, end = "## AI Chat (The Shell's Brain)", "## Text-to-Speech"
    section = contract[contract.index(start):contract.index(end)]
    assert section in _seed_page("http-api-contract")
