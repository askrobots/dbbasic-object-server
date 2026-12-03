"""Test-only root helper: signal one sandbox-user process for a test.

Under the real setup the tests run as the server user and user-code workers
run as the sandbox user, started by the root launcher. The server user
cannot signal them, so the tests that kill a worker to see what the server
does next could not run there. This helper is root and sends the signal for
them. It exists only in the test image (tests/linux_sandbox/Dockerfile); the
real image has no such thing and the server has no code that talks to it.

It is root, so it checks everything, and does as little as possible:

- only the one client uid may connect (SO_PEERCRED), on a socket in a
  directory only that uid can enter;
- a request is one short JSON object, ``{"pid": <int>, "signal": <name>}``;
- the signal is SIGKILL or SIGSTOP, nothing else;
- every uid of the target (real, effective, saved, filesystem) must be the
  sandbox uid. The process is opened as a pidfd first and checked after, and
  the signal goes to the pidfd, so a recycled pid is never signalled.

Standard library only; run with ``python -I -S``.
"""
from __future__ import annotations

import argparse
import json
import os
import pwd
import signal
import socket
import struct
import sys

ALLOWED = {"SIGKILL": signal.SIGKILL, "SIGSTOP": signal.SIGSTOP}
MAX_REQUEST = 256


def target_uids(pid: int) -> list[int]:
    with open(f"/proc/{pid}/status") as handle:
        for line in handle:
            if line.startswith("Uid:"):
                return [int(part) for part in line.split()[1:]]
    raise ValueError("no Uid line")


def handle(body: bytes, sandbox_uid: int) -> str:
    """Do one request; return "ok" or the reason it was refused."""
    try:
        request = json.loads(body)
    except ValueError:
        return "refused: not JSON"
    if not isinstance(request, dict) or set(request) != {"pid", "signal"}:
        return "refused: expected exactly pid and signal"
    pid, name = request["pid"], request["signal"]
    if type(pid) is not int or pid <= 1:
        return "refused: pid must be an integer above 1"
    if not isinstance(name, str) or name not in ALLOWED:
        return "refused: signal must be SIGKILL or SIGSTOP"
    try:
        pidfd = os.pidfd_open(pid)
    except OSError as exc:
        return f"refused: no such process ({exc.strerror})"
    try:
        try:
            uids = target_uids(pid)
        except (OSError, ValueError):
            return "refused: cannot read the process's uids"
        if len(uids) != 4 or any(uid != sandbox_uid for uid in uids):
            return "refused: the process is not the sandbox user's"
        try:
            signal.pidfd_send_signal(pidfd, ALLOWED[name])
        except OSError as exc:
            return f"refused: {exc.strerror}"
        return "ok"
    finally:
        os.close(pidfd)


def peer_uid(conn: socket.socket) -> int:
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    return uid


def serve(path: str, client_uid: int, client_gid: int, sandbox_uid: int) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chown(directory, client_uid, client_gid)
    os.chmod(directory, 0o700)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    os.chown(path, client_uid, client_gid)
    os.chmod(path, 0o600)
    server.listen(8)
    while True:
        conn, _ = server.accept()
        with conn:
            try:
                conn.settimeout(2.0)
                if peer_uid(conn) != client_uid:
                    continue  # a stranger gets no reply
                body = conn.recv(MAX_REQUEST + 1)
                if len(body) > MAX_REQUEST:
                    reply = "refused: request too long"
                else:
                    reply = handle(body, sandbox_uid)
                print(f"[dbbasic-test-signal] {body[:MAX_REQUEST]!r}: {reply}", file=sys.stderr, flush=True)
                conn.sendall(reply.encode())
            except OSError:
                continue


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--socket", required=True)
    parser.add_argument("--client-user", required=True)
    parser.add_argument("--target-user", required=True)
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        print("the signal helper must run as root", file=sys.stderr)
        return 2
    client = pwd.getpwnam(args.client_user)
    sandbox = pwd.getpwnam(args.target_user)
    if 0 in (client.pw_uid, sandbox.pw_uid) or client.pw_uid == sandbox.pw_uid:
        print("the client and target users must be two different non-root users", file=sys.stderr)
        return 2
    serve(args.socket, client.pw_uid, client.pw_gid, sandbox.pw_uid)
    return 0


if __name__ == "__main__":
    sys.exit(main())
