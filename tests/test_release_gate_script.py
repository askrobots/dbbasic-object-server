"""scripts/release_gate.sh is the pre-push/pre-tag gate (see CONTRIBUTING.md, "Release gate").

It needs Docker, so pytest never runs it; this only keeps it from rotting unnoticed: present, executable,
syntactically valid bash, still offering its stages, and still cleaning up only what it created.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "release_gate.sh"


def test_release_gate_script_exists_and_is_executable():
    assert SCRIPT.is_file()
    assert os.access(SCRIPT, os.X_OK)


def test_release_gate_script_has_its_stages_and_safety_rails():
    text = SCRIPT.read_text()
    assert text.startswith("#!/usr/bin/env bash")
    assert "set -euo pipefail" in text
    for stage in ("fresh", "upgrade", "node", "all"):
        assert f"{stage})" in text or f"|{stage}" in text or f"{stage}|" in text, stage
        if stage != "all":
            assert f"stage_{stage}()" in text
    assert 'PREFIX="gate-' in text          # everything it creates is named gate-...
    assert "trap cleanup EXIT" in text      # ...and removed on exit


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")
def test_release_gate_script_is_valid_bash_and_rejects_an_unknown_stage():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0
    # an unknown stage is refused before it looks for Docker or creates anything
    result = subprocess.run(["bash", str(SCRIPT), "nonsense"], capture_output=True, text=True)
    assert result.returncode == 2
    assert "usage" in result.stderr
