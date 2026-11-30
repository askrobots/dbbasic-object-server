#!/usr/bin/env python3
"""List commits since the newest tag that CHANGELOG.md's Unreleased section omits.

Exits 1 if any are missing, 0 if the section is complete. Standard library only.

    python scripts/changelog_check.py [--repo DIR] [--changelog FILE]
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


def newest_tag(repo: Path) -> str | None:
    out = _git(repo, "tag", "--merged", "HEAD", "--sort=-creatordate").split()
    return out[0] if out else None


def unreleased_section(text: str) -> str:
    lines, inside = [], False
    for line in text.splitlines():
        if re.match(r"^##\s+", line):
            if inside:
                break
            inside = bool(re.match(r"^##\s+Unreleased\b", line, re.I))
            continue
        if inside:
            lines.append(line)
    return "\n".join(lines)


def missing(repo: Path, changelog: Path) -> list[tuple[str, str]]:
    tag = newest_tag(repo)
    rng = f"{tag}..HEAD" if tag else "HEAD"
    section = unreleased_section(changelog.read_text(encoding="utf-8"))
    found = set(re.findall(r"\b[0-9a-f]{7,40}\b", section))
    out = []
    for row in _git(repo, "log", "--format=%H %h %s", rng).splitlines():
        full, short, subject = row.split(" ", 2)
        if any(full.startswith(h) for h in found):
            continue
        # A commit that only updates the changelog cannot cite its own hash.
        touched = _git(repo, "show", "--format=", "--name-only", full).split()
        if touched and all(p == changelog.name for p in touched):
            continue
        out.append((short, subject))
    return out


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parent.parent
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", type=Path, default=root)
    ap.add_argument("--changelog", type=Path, default=None)
    args = ap.parse_args(argv)
    changelog = args.changelog or args.repo / "CHANGELOG.md"
    rows = missing(args.repo, changelog)
    for short, subject in rows:
        print(f"{short} {subject}")
    if rows:
        print(f"{len(rows)} commit(s) missing from the Unreleased section", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
