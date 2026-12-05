"""Docker plumbing for the replication harness: the network, the volumes and the
boxes. Runs on the host; standard library only.

Every resource is named repl-<run>-... and labelled repl.run=<run>, so
remove_all() (and scripts/test_replication.sh's own trap) can find and remove
all of it. The network is created with --internal: nothing on it reaches the
internet, and no port is published; the driver reaches a box only through
`docker exec`.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
INBOX = HERE / "inbox.py"


class DockerError(RuntimeError):
    pass


class Cluster:
    def __init__(self, run: str, image: str, logs: Path, src: Path, docker: str = "docker") -> None:
        self.run = run
        self.image = image
        self.logs = logs
        self.src = src
        self.docker = docker
        self.network = f"repl-{run}-net"
        self.label = f"repl.run={run}"
        self.boxes: dict[str, Box] = {}

    # -- docker ---------------------------------------------------------------------

    def sh(self, *args: str, check: bool = True, stdin: bytes | None = None,
           timeout: float = 300) -> subprocess.CompletedProcess:
        result = subprocess.run([self.docker, *args], input=stdin, capture_output=True,
                                timeout=timeout)
        if check and result.returncode != 0:
            raise DockerError(f"docker {' '.join(args[:3])} failed: "
                              f"{result.stderr.decode('utf-8', 'replace')[-800:]}")
        return result

    def create_network(self) -> None:
        self.sh("network", "create", "--internal", "--label", self.label, self.network)
        info = json.loads(self.sh("network", "inspect", self.network).stdout)[0]
        if not info.get("Internal"):
            raise DockerError(f"{self.network} is not internal")

    def box(self, name: str, env: dict[str, str]) -> "Box":
        box = Box(self, name, env)
        self.boxes[name] = box
        return box

    def remove_all(self) -> None:
        for box in self.boxes.values():
            box.save_logs()
        ids = self.sh("ps", "-aq", "--filter", f"label={self.label}", check=False).stdout.split()
        if ids:
            self.sh("rm", "-f", *[i.decode() for i in ids], check=False)
        vols = self.sh("volume", "ls", "-q", "--filter", f"label={self.label}",
                       check=False).stdout.split()
        if vols:
            self.sh("volume", "rm", "-f", *[v.decode() for v in vols], check=False)
        nets = self.sh("network", "ls", "-q", "--filter", f"label={self.label}",
                       check=False).stdout.split()
        if nets:
            self.sh("network", "rm", *[n.decode() for n in nets], check=False)


class Box:
    """One box: the server (two uvicorn workers) and the daemon, two
    containers on one pair of named volumes, as docker-compose.yml runs it."""

    def __init__(self, cluster: Cluster, name: str, env: dict[str, str]) -> None:
        self.cluster = cluster
        self.name = name
        prefix = f"repl-{cluster.run}-{name}"
        self.server = f"{prefix}-server"
        self.daemon = f"{prefix}-daemon"
        self.volumes = {f"{prefix}-objects": "/data/objects", f"{prefix}-data": "/data/state"}
        self.env = {
            "DBBASIC_ADMIN_TOKEN": secrets.token_urlsafe(24),
            "TZ": "UTC",
            **env,
        }

    def _run_args(self, container: str) -> list[str]:
        args = ["run", "-d", "--name", container, "--hostname", container,
                "--network", self.cluster.network, "--label", self.cluster.label]
        for volume, mount in self.volumes.items():
            args += ["-v", f"{volume}:{mount}"]
        args += ["-v", f"{self.cluster.src / 'tests' / 'replication_harness' / 'package'}"
                       ":/harness/packages:ro"]
        for key, value in sorted(self.env.items()):
            args += ["-e", f"{key}={value}"]
        return args

    def up(self, *, daemon: bool = True, daemon_args: tuple[str, ...] = ()) -> None:
        for volume in self.volumes:
            self.cluster.sh("volume", "create", "--label", self.cluster.label, volume)
        self.cluster.sh(*self._run_args(self.server), self.cluster.image,
                        "uvicorn", "object_server:app", "--host", "0.0.0.0", "--port", "8001",
                        "--workers", "2")
        health = self.inbox("health", {"timeout": 90})
        if not health.get("ok"):
            raise DockerError(f"{self.server} did not become healthy: {health}")
        if daemon:
            self.start_daemon(daemon_args)

    def start_daemon(self, args: tuple[str, ...] = ()) -> None:
        """Run the daemon container (``python object_daemon.py *args``), or
        start it again when it exists (stopped or killed)."""
        if self.cluster.sh("ps", "-aq", "--filter", f"name=^{self.daemon}$",
                           check=False).stdout.strip():
            self.cluster.sh("start", self.daemon)
            return
        self.cluster.sh(*self._run_args(self.daemon), self.cluster.image,
                        "python", "object_daemon.py", *args)

    def stop_daemon(self) -> None:
        self.cluster.sh("stop", "-t", "5", self.daemon)

    def kill(self) -> None:
        """kill -9 the server (both uvicorn workers), mid-whatever."""
        self.cluster.sh("kill", "-s", "KILL", self.server)

    def stop(self) -> None:
        self.cluster.sh("stop", "-t", "5", self.server)

    def start(self) -> None:
        self.cluster.sh("start", self.server)
        health = self.inbox("health", {"timeout": 90})
        if not health.get("ok"):
            raise DockerError(f"{self.server} did not come back: {health}")

    def recreate(self, env: dict[str, str | None], *, daemon_args: tuple[str, ...] | None = None
                 ) -> None:
        """A box's environment is fixed at `docker run`: changing it (as an
        operator edits a compose file) means new containers on the same
        volumes. ``env`` values of None unset a variable. The daemon starts
        again with ``daemon_args`` (not at all when None)."""
        self.generation = getattr(self, "generation", 0) + 1
        for container in (self.server, self.daemon):
            if self.cluster.sh("ps", "-aq", "--filter", f"name=^{container}$",
                               check=False).stdout.strip():
                try:  # keep what the old containers said
                    (self.cluster.logs / f"{container}.{self.generation}.log").write_text(
                        self.logs_text(container))
                except (OSError, subprocess.SubprocessError):
                    pass
            self.cluster.sh("rm", "-f", container, check=False)
        for key, value in env.items():
            if value is None:
                self.env.pop(key, None)
            else:
                self.env[key] = value
        self.up(daemon=daemon_args is not None, daemon_args=daemon_args or ())

    def disconnect(self, *, daemon: bool = False) -> None:
        for container in (self.server, self.daemon) if daemon else (self.server,):
            self.cluster.sh("network", "disconnect", self.cluster.network, container)

    def connect(self, *, daemon: bool = False) -> None:
        for container in (self.server, self.daemon) if daemon else (self.server,):
            self.cluster.sh("network", "connect", self.cluster.network, container)

    def put_secret(self, path: str, data: bytes) -> None:
        """Write ``data`` to ``path`` in the server container, owner-only,
        through stdin: a secret never goes on a command line (where ps and
        docker's own logs would show it)."""
        result = self.cluster.sh(
            "exec", "-i", "-u", "dbbasic", self.server, "sh", "-c",
            'umask 077 && mkdir -p "$(dirname "$0")" && cat > "$0"', path, stdin=data, check=False)
        if result.returncode != 0:
            raise DockerError(f"could not write a secret on {self.server}: "
                              f"{result.stderr.decode('utf-8', 'replace')[-300:]}")

    def inbox(self, command: str, args: dict | None = None, *, container: str | None = None,
              timeout: float = 300) -> dict:
        result = self.cluster.sh(
            "exec", "-i", "-u", "dbbasic", container or self.server, "python", "-", command,
            json.dumps(args or {}), stdin=INBOX.read_bytes(), check=False, timeout=timeout)
        out = result.stdout.decode("utf-8", "replace").strip().splitlines()
        try:
            parsed = json.loads(out[-1]) if out else {}
        except ValueError:
            parsed = {}
        if not parsed:
            parsed = {"ok": False, "error": "no answer from inbox",
                      "stderr": result.stderr.decode("utf-8", "replace")[-1500:]}
        return parsed

    def inbox_background(self, command: str, args: dict | None = None) -> subprocess.Popen:
        """inbox, without waiting: for a fault applied while it runs."""
        process = subprocess.Popen(
            [self.cluster.docker, "exec", "-i", "-u", "dbbasic", self.server, "python", "-",
             command, json.dumps(args or {})],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        assert process.stdin is not None
        process.stdin.write(INBOX.read_bytes())
        process.stdin.close()
        return process

    def logs_text(self, container: str) -> str:
        result = self.cluster.sh("logs", container, check=False)
        return (result.stdout + result.stderr).decode("utf-8", "replace")

    def save_logs(self) -> None:
        for container in (self.server, self.daemon):
            if not self.cluster.sh("ps", "-aq", "--filter", f"name=^{container}$",
                                   check=False).stdout.strip():
                continue
            try:
                (self.cluster.logs / f"{container}.log").write_text(self.logs_text(container))
            except (OSError, subprocess.SubprocessError):
                pass

    def wait(self, seconds: float) -> None:
        time.sleep(seconds)


def run_id() -> str:
    return f"{int(time.time()) % 100000000:08d}{os.getpid() % 10000:04d}"
