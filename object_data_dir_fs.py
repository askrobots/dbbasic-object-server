"""Is the data directory on a filesystem whose file locks can be trusted?

Every write to a collection takes an advisory lock (flock/fcntl) on a file
next to it, and the replication journal's sequence and hash chain rest on
its own flock. On network filesystems those locks are unreliable: NFS, SMB
and FUSE network mounts may grant two holders at once, or drop a lock when
the connection blinks (SQLite's documentation says the same of its own
locking; git on a network share corrupts commits the same way). Two writers
that both believe they hold the lock can interleave a records file or fork
the journal's chain.

So at startup the server and the daemon look up the filesystem type of the
data directory:

* replication ON and a network type: refuse to start, naming the path and
  the type, unless DBBASIC_ALLOW_NETWORK_DATA_DIR=true, which is then said
  loudly at every start and on /admin/ops;
* replication OFF and a network type: start, with a loud warning at startup
  and on /admin/ops.

``decide`` is the decision (pure; tested for every type); ``fs_type_for``
picks the mount from a mount table (pure); ``probe`` reads the table
(/proc/self/mounts on Linux, ``mount`` on macOS) and is a thin wrapper. A
type this module does not know is treated as local: the list below is
explicit, and local FUSE filesystems (fuse-overlayfs, Docker Desktop's
grpcfuse and fakeowner, virtiofs bind mounts) are not network mounts.
Known gap: macFUSE reports every mount as "macfuse" (or "osxfuse") with no
subtype, so an sshfs mount on macOS cannot be told from a local FUSE disk
and is not flagged.

Standard library only.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ALLOW_ENV = "DBBASIC_ALLOW_NETWORK_DATA_DIR"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})

# Filesystem types whose locks are not to be trusted. Linux names come from
# /proc/self/mounts, macOS names from `mount` (statfs f_fstypename).
NETWORK_TYPES = frozenset({
    "nfs", "nfs3", "nfs4",          # NFS (Linux and macOS)
    "smbfs",                        # SMB on macOS
    "cifs", "smb3", "smb2",         # SMB on Linux
    "afpfs",                        # Apple Filing Protocol (macOS)
    "webdav", "davfs",              # WebDAV (macOS webdav; Linux davfs2)
    "ncpfs",                        # NetWare
    "ceph", "glusterfs", "lustre", "gpfs", "beegfs", "ocfs2", "gfs2",
    "afs", "openafs",
})

# FUSE subtypes ("fuse.<subtype>" on Linux; macFUSE reports "macfuse" or
# "osxfuse" with no subtype, see below) that are network mounts.
NETWORK_FUSE_SUBTYPES = frozenset({
    "sshfs", "rclone", "s3fs", "gcsfuse", "goofys", "davfs", "davfs2", "curlftpfs",
    "smbnetfs", "glusterfs", "cephfs", "ceph-fuse", "juicefs", "blobfuse", "blobfuse2",
    "mountpoint-s3", "geesefs", "seaweedfs", "lizardfs", "moosefs", "mfs",
})

# Named here so a reader (and the tests) can see they were considered and
# are local: they must never be flagged.
LOCAL_FUSE_AND_VM_TYPES = frozenset({
    "fuse.fuse-overlayfs", "fuse-overlayfs", "fuse.overlay", "overlay",  # container layers
    "fuse.grpcfuse", "grpcfuse",            # Docker Desktop bind mounts
    "fakeowner",                            # Docker Desktop (virtiofs) bind mounts
    "virtiofs", "fuse.virtiofs",            # Docker Desktop, OrbStack, VMs
    "fuse.lxcfs", "fuse.portal", "fuse.gvfsd-fuse", "fuse.snapfuse", "fuse.squashfuse",
    "fuse.appimagefuse", "fuse.bindfs", "fuse.mergerfs", "fuse.encfs", "fuse.gocryptfs",
    "fuse.ntfs-3g", "fuseblk", "fuse.jmtpfs",
    "orbstack", "fuse.orbstack",
})

ACTION_OK = "ok"
ACTION_WARN = "warn"
ACTION_REFUSE = "refuse"


def is_network_type(fs_type: str | None) -> bool:
    """True for a filesystem type whose file locks are not to be trusted."""
    if not fs_type:
        return False
    name = fs_type.strip().lower()
    if name in LOCAL_FUSE_AND_VM_TYPES:
        return False
    if name in NETWORK_TYPES or name.startswith("nfs"):
        return True
    if name.startswith("fuse."):
        return name[len("fuse."):] in NETWORK_FUSE_SUBTYPES
    return False


@dataclass(frozen=True)
class Decision:
    action: str            # ok | warn | refuse
    fs_type: str | None
    path: str
    message: str | None


def decide(path: str, fs_type: str | None, *, replication: bool, allow: bool) -> Decision:
    """What to do at startup about the data directory ``path`` on ``fs_type``."""
    if not is_network_type(fs_type):
        return Decision(ACTION_OK, fs_type, path, None)
    where = f"the data directory {path} is on a network filesystem ({fs_type})"
    if replication and not allow:
        return Decision(ACTION_REFUSE, fs_type, path, (
            f"Refusing to start: {where}. File locks there are unreliable, and replication's "
            f"journal depends on them. Move the data directory to a local disk, or set "
            f"{ALLOW_ENV}=true to start anyway (not recommended)."))
    if replication:
        return Decision(ACTION_WARN, fs_type, path, (
            f"WARNING: {where} and replication is on; {ALLOW_ENV}=true lets it start. File "
            "locks there are unreliable: two writers can corrupt a records file or fork the "
            "replication journal. Move the data directory to a local disk."))
    return Decision(ACTION_WARN, fs_type, path, (
        f"WARNING: {where}. File locks there are unreliable: two writers (workers, the "
        "daemon, a CLI) can corrupt a records file. Move the data directory to a local disk."))


def _unescape_proc(text: str) -> str:
    r"""/proc/self/mounts writes space, tab, newline and backslash as \040 etc."""
    out, i = [], 0
    while i < len(text):
        if text[i] == "\\" and i + 3 < len(text) and text[i + 1:i + 4].isdigit():
            out.append(chr(int(text[i + 1:i + 4], 8)))
            i += 4
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def parse_proc_mounts(text: str) -> list[tuple[str, str]]:
    """[(mount point, type)] from /proc/self/mounts."""
    mounts = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            mounts.append((_unescape_proc(parts[1]), parts[2]))
    return mounts


def parse_bsd_mount(text: str) -> list[tuple[str, str]]:
    """[(mount point, type)] from macOS ``mount``: "<from> on <point> (<type>, ...)"."""
    mounts = []
    for line in text.splitlines():
        head, sep, rest = line.rpartition(" (")
        if not sep or " on " not in head:
            continue
        point = head.split(" on ", 1)[1]
        fs_type = rest.split(",", 1)[0].rstrip(")").strip()
        if point and fs_type:
            mounts.append((point, fs_type))
    return mounts


def fs_type_for(path: str, mounts: list[tuple[str, str]]) -> str | None:
    """The type of the mount with the longest mount point containing ``path``."""
    best: tuple[int, str] | None = None
    for point, fs_type in mounts:
        prefix = point.rstrip("/") or "/"
        if path == prefix or prefix == "/" or path.startswith(prefix + "/"):
            if best is None or len(prefix) >= best[0]:
                best = (len(prefix), fs_type)
    return best[1] if best else None


def probe(path: Path | str) -> str | None:
    """The filesystem type of ``path`` (an existing ancestor when it does
    not exist yet), or None when it cannot be told."""
    target = Path(path).resolve(strict=False)
    while not target.exists() and target.parent != target:
        target = target.parent
    resolved = str(target)
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/self/mounts", encoding="utf-8", errors="replace") as handle:
                return fs_type_for(resolved, parse_proc_mounts(handle.read()))
        if sys.platform == "darwin":
            output = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=10,
                                    check=False).stdout
            return fs_type_for(resolved, parse_bsd_mount(output))
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def allow_override() -> bool:
    return str(os.environ.get(ALLOW_ENV, "")).strip().lower() in _TRUE_VALUES


_CACHE: dict[str, Decision] = {}


def check(path: Path | str, *, replication: bool, refresh: bool = False) -> Decision:
    """decide() for this box, probed once per process and data directory."""
    key = f"{Path(path).resolve(strict=False)}|{replication}|{allow_override()}"
    if refresh or key not in _CACHE:
        _CACHE[key] = decide(str(path), probe(path), replication=replication,
                             allow=allow_override())
    return _CACHE[key]


def last_warning() -> Decision | None:
    """The warning this process found at startup, for /admin/ops."""
    for decision in _CACHE.values():
        if decision.action != ACTION_OK:
            return decision
    return None


def cli_guard(data_dir: Path | str) -> int | None:
    """The same check for a command-line tool about to write ``data_dir``
    (restore, import, the identity CLI), after the replication settings
    check (object_replication_journal.settings): prints the refusal or the
    warning on stderr. Returns the exit status to stop with (2), or None to go on.
    Note: a server in a container and a CLI on the host writing the same
    bind mount (virtiofs, grpcfuse) may not see each other's locks; run the
    CLI inside the container."""
    import object_replication_journal

    # The replication settings, by the same parser as the server and the
    # daemon: a tool must not write a replicated box under settings the
    # server itself refuses to start with.
    try:
        object_replication_journal.settings()
    except object_replication_journal.ReplicationConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        decision = check(data_dir, replication=object_replication_journal.enabled())
    except Exception as exc:  # noqa: BLE001 - advisory unless it finds a network fs
        print(f"data directory filesystem check failed ({exc})", file=sys.stderr)
        return None
    if decision.action == ACTION_REFUSE:
        print(f"error: {decision.message}", file=sys.stderr)
        return 2
    if decision.action == ACTION_WARN:
        print(decision.message, file=sys.stderr)
    return None
