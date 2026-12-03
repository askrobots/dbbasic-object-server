#!/usr/bin/env python3
"""Regenerate the public /docs pages (packages/app-docs) from docs/.

packages/app-docs/seed/doc_pages.tsv ships one record per guide. Each
record's `content` is a generated copy of a file under docs/; its `id`,
`title`, `category`, `nav_order` and `summary` are written by hand in the TSV
and are left alone. Never edit `content` by hand: edit the file under docs/
and run this script. tests/test_app_docs_seed_sync.py fails while the two
differ.

    python scripts/sync_app_docs.py           # rewrite the seed from docs/
    python scripts/sync_app_docs.py --check   # exit 1 and name the pages that differ

What a page's copy changes, in this order:

1. The first line (the `# Title`) and the blank line after it are dropped:
   the page template prints the record's title itself.
2. A link to another docs/ file becomes a link to its page
   (`[x](site-routing.md#hosts)` to `[x](/docs/site-routing#hosts)`). A link
   to a file that has no page (README.md, a doc that is not seeded) keeps its
   words and loses the link.
3. The package may not name the organisation that hosts the repository
   (tests/test_app_docs_package.py bans those names), so the clone address
   becomes `<repository-url>`, links to that organisation keep only their
   words, and the sentences listed in REWORDED are swapped for neutral ones.
   A REWORDED entry whose text is no longer in its docs/ file is an error, so
   the list cannot rot.
4. The result is refused if it still holds a banned name, a raw `.md)` link
   or a link to a page that is not seeded. Add a REWORDED entry or fix docs/.

To add a page: add its row to the TSV (any `content`), add it to DOC_FILES if
its docs/ file is not `<id>.md`, and run the script. After a change, bump
`version` in packages/app-docs/dbbasic-package.json so installs pick it up.

Standard library only.
"""

from __future__ import annotations

import argparse
import csv
import io
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DOCS = REPO / "docs"
SEED = REPO / "packages" / "app-docs" / "seed" / "doc_pages.tsv"

# page id -> docs/ file stem, where the two differ
DOC_FILES = {
    "why": "why-dbbasic",
    "append-only-storage": "append-only-storage-design",
    "per-tenant-storage": "per-tenant-storage-direction",
}

REPOSITORY_URL = "https://github.com/askrobots/dbbasic-object-server.git"
PLACEHOLDER = "<repository-url>"
ORG_LINK = re.compile(r"\[([^\]\n]+)\]\(https://github\.com/askrobots/[^)\s]*\)")
# the same names tests/test_app_docs_package.py refuses anywhere in the package
BANNED = re.compile(r"\bq9\b|askrobots|\bwold\b", re.IGNORECASE)

# page id -> (text in docs/, text on the page). Exact strings; each must be found.
REWORDED = {
    "comparisons": [
        ("A q9-scale Django app ran", "A large Django app ran"),
    ],
    "design-system": [
        ("predecessor (q9) paired", "predecessor paired"),
        ("the palette q9 already established", "the palette an earlier project already established"),
        ("the successor to q9's `django_tables2`", "the successor to an earlier project's `django_tables2`"),
        ("is the next build. q9's honest lesson", "is the next build. The earlier project's honest lesson"),
        ("q9 itself shipped", "an earlier project itself shipped"),
        ("why q9 accumulated", "why that earlier project accumulated"),
        ("form engine. q9 grew", "form engine. The earlier project grew"),
    ],
    "object-authoring": [
        ("The askrobots signatures, so", "The earlier object server's signatures, so"),
    ],
    "site-routing": [
        ("h2  q9.is        q9\n", "h2  example.org  eg\n"),
        ("on q9.is serves `q9_home`", "on example.org serves `eg_home`"),
    ],
    "shell-and-ai": [
        # the sentence sits above the list on the page once the title is gone
        ("cloud voice paths above (", "cloud voice paths below ("),
    ],
}

_LINK = re.compile(r"\[([^\]\n]*(?:\n[^\]\n]*)?)\]\(([^)\s]+)\)")
# a file named in prose just before a closing bracket: "(see docs/dron.md)"
_BARE_MD = re.compile(r"(?<![`\w./-])([A-Za-z0-9_./-]+\.md)\)")
_PAGE_LINK = re.compile(r"\]\(/docs/([A-Za-z0-9_-]+)")


class SyncError(Exception):
    pass


def doc_path(page_id: str) -> Path:
    return DOCS / f"{DOC_FILES.get(page_id, page_id)}.md"


def render(page_id: str, markdown: str, page_ids: set[str]) -> str:
    """The seeded `content` for one page, from its docs/ file's text."""
    lines = markdown.split("\n")
    if not lines[0].startswith("# ") or (len(lines) > 1 and lines[1] != ""):
        raise SyncError(f"{page_id}: docs file must start with a '# Title' line and a blank line")
    text = "\n".join(lines[2:])
    stems = {DOC_FILES.get(pid, pid): pid for pid in page_ids}

    def relink(match: re.Match) -> str:
        words, target = match.group(1), match.group(2)
        if target.startswith(("http://", "https://", "#", "/", "mailto:")):
            return match.group(0)
        path, _, anchor = target.partition("#")
        if path.endswith(".md") and "/" not in path and path[:-3] in stems:
            return f"[{words}](/docs/{stems[path[:-3]]}{'#' + anchor if anchor else ''})"
        return words

    text = _LINK.sub(relink, text)
    # "git clone <url>" alone names its directory after the repository; a placeholder cannot
    text = text.replace(f"git clone {REPOSITORY_URL}\n", f"git clone {PLACEHOLDER} dbbasic-object-server\n")
    text = text.replace(REPOSITORY_URL, PLACEHOLDER)
    text = ORG_LINK.sub(r"\1", text)
    for old, new in REWORDED.get(page_id, []):
        if old not in text:
            raise SyncError(
                f"{page_id}: REWORDED in scripts/sync_app_docs.py expects {old!r}, which "
                f"{doc_path(page_id).relative_to(REPO)} no longer says; update or remove the entry"
            )
        text = text.replace(old, new)
    text = _BARE_MD.sub(r"`\1`)", text)

    banned = sorted({hit.lower() for hit in BANNED.findall(text)})
    if banned:
        raise SyncError(
            f"{page_id}: {doc_path(page_id).relative_to(REPO)} names {banned}, which the package may "
            "not ship; add a REWORDED entry in scripts/sync_app_docs.py"
        )
    if ".md)" in text:
        raise SyncError(f"{page_id}: a raw .md link survived")
    for slug in _PAGE_LINK.findall(text):
        if slug not in page_ids:
            raise SyncError(f"{page_id}: links to /docs/{slug}, which is not a seeded page")
    return text


def read_seed(path: Path | None = None) -> list[list[str]]:
    csv.field_size_limit(10**9)
    with (path or SEED).open(newline="", encoding="utf-8") as handle:
        return list(csv.reader(handle, delimiter="\t"))


def build(rows: list[list[str]]) -> tuple[list[list[str]], list[str]]:
    """The rows as docs/ says they should be today, and the ids that changed."""
    header = rows[0]
    id_col, content_col = header.index("id"), header.index("content")
    page_ids = {row[id_col] for row in rows[1:]}
    out, changed = [header], []
    for row in rows[1:]:
        page_id = row[id_col]
        source = doc_path(page_id)
        if not source.is_file():
            raise SyncError(f"{page_id}: no {source.relative_to(REPO)}; add it to DOC_FILES or remove the row")
        content = render(page_id, source.read_text(encoding="utf-8"), page_ids)
        if content != row[content_col]:
            changed.append(page_id)
        new_row = list(row)
        new_row[content_col] = content
        out.append(new_row)
    return out, changed


def dump(rows: list[list[str]]) -> str:
    out = io.StringIO(newline="")
    csv.writer(out, delimiter="\t", lineterminator="\n").writerows(rows)
    return out.getvalue()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--check", action="store_true", help="change nothing; exit 1 if any page differs")
    args = parser.parse_args(argv)
    try:
        rows, changed = build(read_seed())
    except SyncError as error:
        print(f"sync_app_docs: {error}", file=sys.stderr)
        return 2
    if args.check:
        for page_id in changed:
            print(f"differs from docs/: {page_id}")
        return 1 if changed else 0
    if changed:
        SEED.write_text(dump(rows), encoding="utf-8", newline="")
    print(f"{len(changed)} page(s) rewritten" + (": " + ", ".join(changed) if changed else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
