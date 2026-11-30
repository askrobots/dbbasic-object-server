"""scripts/changelog_check.py lists commits the Unreleased section omits."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import changelog_check  # noqa: E402


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def commit(repo, name):
    (repo / name).write_text(name)
    git(repo, "add", name)
    git(repo, "commit", "-m", f"add {name}")
    return git(repo, "rev-parse", "--short", "HEAD")


def test_reports_missing_and_passes_when_complete(tmp_path, capsys):
    git(tmp_path, "init", "-q")
    commit(tmp_path, "a")
    git(tmp_path, "tag", "v1")
    old = commit(tmp_path, "b")
    new = commit(tmp_path, "c")
    log = tmp_path / "CHANGELOG.md"

    # old hash is only in a released section, so it does not count
    log.write_text(f"# Changelog\n\n## Unreleased\n\n- thing `{new}`\n\n## v1\n\n- `{old}`\n")
    assert changelog_check.main(["--repo", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert old in out and new not in out

    log.write_text(f"# Changelog\n\n## Unreleased\n\n- `{old}` `{new}`\n\n## v1\n")
    assert changelog_check.main(["--repo", str(tmp_path)]) == 0
