"""The replication harness never puts a secret on a command line: the
follower's key reaches its container through stdin. Runs the harness's
pairing step against a recording stand-in for docker; no Docker needed."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

HARNESS = Path(__file__).resolve().parent / "replication_harness"
KEY = "drk_" + "s" * 32


def test_the_follower_key_never_goes_on_a_command_line(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(HARNESS))
    for name in ("cluster", "scenarios"):
        sys.modules.pop(name, None)
    import cluster
    import scenarios

    calls: list[tuple[list[str], bytes | None]] = []

    class Recording(cluster.Cluster):
        def sh(self, *args, check=True, stdin=None, timeout=300):
            calls.append((list(args), stdin))
            answer = {"ok": True, "key": KEY, "key_id": "k1", "status": 200}
            return subprocess.CompletedProcess(list(args), 0, json.dumps(answer).encode(), b"")

    recording = Recording("t", "img", tmp_path, tmp_path)
    try:
        scenarios._pair(recording)
    finally:
        for name in ("cluster", "scenarios"):
            sys.modules.pop(name, None)
    assert any(stdin and KEY.encode() in stdin for _args, stdin in calls), "key not delivered"
    for args, _stdin in calls:
        assert KEY not in " ".join(args), args
