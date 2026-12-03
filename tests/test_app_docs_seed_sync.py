"""The public /docs pages (packages/app-docs/seed/doc_pages.tsv) are a
generated copy of docs/, written by scripts/sync_app_docs.py. A page that
differs from what the script makes of docs/ today is drift: someone edited a
doc and did not run the script, or edited the seed by hand."""

import re
from pathlib import Path

import pytest

from scripts import sync_app_docs

REPO = Path(__file__).resolve().parents[1]
PAGES = {"guide", "other"}


def test_every_seeded_page_is_what_the_script_makes_of_docs_today():
    current = sync_app_docs.read_seed()
    wanted, changed = sync_app_docs.build(current)
    assert not changed, (
        f"/docs pages differ from docs/: {', '.join(changed)}. Run "
        "`python scripts/sync_app_docs.py`, commit packages/app-docs/seed/doc_pages.tsv, "
        "and bump the version in packages/app-docs/dbbasic-package.json if it has been released."
    )
    # and the file is byte for byte what the script writes
    assert sync_app_docs.SEED.read_text(encoding="utf-8") == sync_app_docs.dump(wanted)


def test_every_page_has_a_docs_file_and_no_banned_name():
    rows = sync_app_docs.read_seed()
    assert len(rows) > 30
    for row in rows[1:]:
        assert sync_app_docs.doc_path(row[0]).is_file(), row[0]
        assert not sync_app_docs.BANNED.search(row[-1]), row[0]


def test_the_title_goes_and_links_point_at_pages():
    doc = (
        "# Guide\n\nSee [the other\npage](other.md#part), [here](#below), "
        "[the readme](../README.md), [status](status.md) and (see docs/other.md)\n"
    )
    assert sync_app_docs.render("guide", doc, PAGES) == (
        "See [the other\npage](/docs/other#part), [here](#below), "
        "the readme, status and (see `docs/other.md`)\n"
    )
    with pytest.raises(sync_app_docs.SyncError):
        sync_app_docs.render("guide", "No title line\n\ntext\n", PAGES)


def test_the_repository_address_becomes_a_placeholder():
    url = sync_app_docs.REPOSITORY_URL
    doc = f"# Guide\n\ngit clone {url}\ncd dbbasic-object-server\ngit clone {url} /opt/x\n"
    assert sync_app_docs.render("guide", doc, PAGES) == (
        "git clone <repository-url> dbbasic-object-server\ncd dbbasic-object-server\n"
        "git clone <repository-url> /opt/x\n"
    )
    org_link = "# Guide\n\nThe console ([Scroll](https://github.com/askrobots/dbbasic-scroll)) too.\n"
    assert sync_app_docs.render("guide", org_link, PAGES) == "The console (Scroll) too.\n"


def test_a_banned_name_with_no_rewording_is_refused_not_shipped(monkeypatch):
    doc = "# Guide\n\nAs q9 did before.\n"
    with pytest.raises(sync_app_docs.SyncError, match="REWORDED"):
        sync_app_docs.render("guide", doc, PAGES)
    monkeypatch.setitem(sync_app_docs.REWORDED, "guide", [("As q9 did", "As an earlier project did")])
    assert sync_app_docs.render("guide", doc, PAGES) == "As an earlier project did before.\n"
    # a rewording whose text docs/ no longer has is an error, so the list cannot rot
    with pytest.raises(sync_app_docs.SyncError, match="no longer says"):
        sync_app_docs.render("guide", "# Guide\n\nNothing to swap.\n", PAGES)


def test_every_rewording_is_for_a_seeded_page():
    ids = {row[0] for row in sync_app_docs.read_seed()[1:]}
    assert set(sync_app_docs.REWORDED) <= ids
    assert set(sync_app_docs.DOC_FILES) <= ids


def test_a_link_to_a_page_that_is_not_seeded_is_refused():
    with pytest.raises(sync_app_docs.SyncError, match="not a seeded page"):
        sync_app_docs.render("guide", "# Guide\n\n[x](/docs/nowhere)\n", PAGES)


def test_check_mode_names_a_page_that_differs(tmp_path, monkeypatch, capsys):
    rows = sync_app_docs.read_seed()
    rows[1][-1] += "edited by hand\n"
    seed = tmp_path / "doc_pages.tsv"
    seed.write_text(sync_app_docs.dump(rows), encoding="utf-8", newline="")
    monkeypatch.setattr(sync_app_docs, "SEED", seed)
    assert sync_app_docs.main(["--check"]) == 1
    assert rows[1][0] in capsys.readouterr().out
    assert sync_app_docs.main([]) == 0
    assert sync_app_docs.main(["--check"]) == 0


def _commands(markdown):
    lines = []
    for block in re.findall(r"```[^\n]*\n(.*?)```", markdown, re.S):
        lines += [line.strip() for line in block.split("\n")]
    return lines


def test_documented_install_matches_install_sh():
    """The pages are copies of docs/, so docs/ is held to scripts/install.sh."""
    script = (REPO / "scripts" / "install.sh").read_text(encoding="utf-8")
    repo_url = re.search(r'REPO_URL="\$\{DBBASIC_REPO_URL:-([^}]+)\}"', script).group(1)
    assert repo_url == sync_app_docs.REPOSITORY_URL
    extras = re.search(r'pip install -q -e "\$\{CODE_DIR\}(\[[a-z,]+\])"', script).group(1)
    assert "dbbasic-object-daemon.service" in script  # so an upgrade restarts it too
    for name in ("quickstart", "single-vm-deployment"):
        text = (REPO / "docs" / f"{name}.md").read_text(encoding="utf-8")
        commands = _commands(text)
        clones = [c for c in commands if "git clone" in c]
        assert clones and all(f"git clone {repo_url}" in c for c in clones), (name, clones)
        installs = [c for c in commands if "pip install -e" in c]
        assert installs and all(f"'.{extras}'" in c for c in installs), (name, installs)
        upgrade = text[text.index("git pull --ff-only"):]
        restart = next(line for line in upgrade.split("\n") if "systemctl restart" in line)
        assert "dbbasic-object-server" in restart and "dbbasic-object-daemon" in restart, (name, restart)
