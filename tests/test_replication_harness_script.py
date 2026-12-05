"""scripts/test_replication.sh's REPL_HARNESS_OFFLINE=1: the build fetches
nothing. Runs the script against a stub docker; no Docker needed."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(shutil.which("bash") is None or shutil.which("git") is None,
                                reason="needs bash and git")

STUB = """#!/bin/sh
echo "$*" >> "$STUB_LOG"
if [ "$1" = image ] && [ "$2" = inspect ]; then exit "$STUB_INSPECT"; fi
if [ "$1" = build ]; then exit 1; fi
exit 0
"""


def _run(tmp_path: Path, inspect_status: int) -> tuple[subprocess.CompletedProcess, list[str]]:
    stub = tmp_path / "docker"
    stub.write_text(STUB)
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "calls.log"
    env = {**os.environ, "DOCKER": str(stub), "STUB_LOG": str(log),
           "STUB_INSPECT": str(inspect_status), "REPL_HARNESS_OFFLINE": "1",
           "REPL_HARNESS_WORKTREE": "1", "REPL_HARNESS_LOGS": str(tmp_path / "logs"),
           "TMPDIR": str(tmp_path)}
    result = subprocess.run(["bash", str(ROOT / "scripts" / "test_replication.sh"), "H0"],
                            env=env, capture_output=True, text=True, timeout=60)
    calls = log.read_text().splitlines() if log.exists() else []
    return result, calls


def test_offline_refuses_to_build_without_the_cached_base_image(tmp_path):
    result, calls = _run(tmp_path, inspect_status=1)
    assert result.returncode == 2, result.stderr
    assert "python:3.14-slim is not in Docker's cache" in result.stderr
    assert not any(call.startswith("build") for call in calls)


def test_offline_builds_with_no_network_when_the_base_is_cached(tmp_path):
    result, calls = _run(tmp_path, inspect_status=0)
    builds = [call for call in calls if call.startswith("build")]
    assert len(builds) == 1 and "--network=none" in builds[0].split()
    assert result.returncode == 1  # the stub's build fails; nothing runs after it
