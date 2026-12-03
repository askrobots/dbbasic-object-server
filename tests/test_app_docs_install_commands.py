"""The public /docs pages (packages/app-docs seed) are copies of docs/. The
install and upgrade commands in them are the ones people paste into a new
server, so they must be the commands docs/ gives, and those must be what
scripts/install.sh really runs."""

import csv
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SEED = REPO / "packages" / "app-docs" / "seed" / "doc_pages.tsv"
INSTALL_PAGES = ("quickstart", "single-vm-deployment", "docker-deployment")
PLACEHOLDER = "<repository-url>"
COMMAND = re.compile(
    r"pip install|git clone|git pull|systemctl (restart|enable) |scripts/install\.sh|docker (compose|build)"
)


def _seed_page(slug):
    csv.field_size_limit(10**9)
    with SEED.open(newline="", encoding="utf-8") as handle:
        return next(r for r in csv.DictReader(handle, delimiter="\t") if r["id"] == slug)["content"]


def _commands(markdown, repo_url=None):
    lines = []
    for block in re.findall(r"```[^\n]*\n(.*?)```", markdown, re.S):
        lines += [line.strip() for line in block.split("\n") if COMMAND.search(line)]
    if repo_url:
        # The package never names where the repository is hosted: its pages
        # say <repository-url>, and so must name the directory to clone into.
        lines = [line.replace(repo_url, PLACEHOLDER) for line in lines]
        lines = [f"{line} dbbasic-object-server" if line.endswith(PLACEHOLDER) else line for line in lines]
    return sorted(lines)


def _repo_url():
    script = (REPO / "scripts" / "install.sh").read_text(encoding="utf-8")
    return re.search(r'REPO_URL="\$\{DBBASIC_REPO_URL:-([^}]+)\}"', script).group(1)


def test_seeded_install_pages_give_the_same_commands_as_docs():
    for slug in INSTALL_PAGES:
        doc = (REPO / "docs" / f"{slug}.md").read_text(encoding="utf-8")
        wanted = _commands(doc, repo_url=_repo_url())
        assert wanted, slug
        assert _commands(_seed_page(slug)) == wanted, (
            f"/docs/{slug} (packages/app-docs/seed/doc_pages.tsv) has different install or "
            f"upgrade commands from docs/{slug}.md: copy the page again and bump app-docs' version"
        )


def test_documented_install_matches_install_sh():
    script = (REPO / "scripts" / "install.sh").read_text(encoding="utf-8")
    repo_url = _repo_url()
    extras = re.search(r'pip install -q -e "\$\{CODE_DIR\}(\[[a-z,]+\])"', script).group(1)
    assert "dbbasic-object-daemon.service" in script  # so an upgrade restarts it too
    for slug in ("quickstart", "single-vm-deployment"):
        doc = (REPO / "docs" / f"{slug}.md").read_text(encoding="utf-8")
        for text, url in ((doc, repo_url), (_seed_page(slug), PLACEHOLDER)):
            commands = _commands(text)
            clones = [c for c in commands if "git clone" in c]
            assert clones and all(f"git clone {url}" in c for c in clones), (slug, clones)
            installs = [c for c in commands if "pip install -e" in c]
            assert installs and all(f"'.{extras}'" in c for c in installs), (slug, installs)
            upgrade = text[text.index("git pull --ff-only"):]
            restart = next(line for line in upgrade.split("\n") if "systemctl restart" in line)
            assert "dbbasic-object-server" in restart and "dbbasic-object-daemon" in restart, (slug, restart)
