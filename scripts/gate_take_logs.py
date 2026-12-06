"""Take a remote gate lane's log archive into the local log directory, safely.

    python3 scripts/gate_take_logs.py ARCHIVE LOGS TOP[,TOP...]

scripts/gate.sh fetches a tar of the lane's log directories from the runner
and calls this to unpack it. The runner is not trusted with the local disk: a
plain `tar -x` into LOGS would create whatever the archive holds, so a symlink
entry (say `3.12.log.tmp -> ~/.zshrc`) would make the gate's next write to that
name go through it, into any file the user can write.

So the whole archive is checked before anything is written. Every entry must
be a directory or a regular file, within a TOP (what the lane writes:
versions/<v> and versions/build-<v>.log, linux, or replication), with no
absolute path and no `..`.
One entry that is not (a symlink, a hard link, a device, a path elsewhere)
refuses the whole archive: nothing is written, the reason is printed, and the
exit status is 1, which fails the lane. Files are then written without
following links: an existing symlink on the way, or in the file's place, is
refused too.

Standard library only; runs on the Python 3 the gate host has.
"""

import os
import sys
import tarfile


def refuse(why):
    print(f"refused the runner's log archive: {why}")
    sys.exit(1)


def clean_name(name, tops, is_dir):
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if name.startswith("/") or ".." in parts:
        refuse(f"{name!r} is outside the log directory")
    for top in tops:
        want = top.split("/")
        if parts[:len(want)] == want:                     # the top itself, or within it
            return "/".join(parts)
        if is_dir and parts == want[:len(parts)]:          # a directory on the way to it
            return "/".join(parts)
    refuse(f"{name!r} is not within {', '.join(t + '/' for t in tops)}")


def no_links_on_the_way(logs, rel):
    path = logs
    for part in rel.split("/"):
        path = os.path.join(path, part)
        if os.path.islink(path):
            refuse(f"{rel!r}: {path} is a symlink here")


def main():
    if len(sys.argv) != 4:
        sys.exit("usage: gate_take_logs.py ARCHIVE LOGS TOP[,TOP...]")
    archive, logs, tops = sys.argv[1], sys.argv[2], sys.argv[3].split(",")
    try:
        with tarfile.open(archive) as tar:
            members = tar.getmembers()
            plan = []
            for m in members:
                if m.isdir():
                    plan.append((clean_name(m.name, tops, True), None))
                elif m.isfile():          # a regular file (not a link of either kind)
                    plan.append((clean_name(m.name, tops, False), m))
                else:
                    kind = ("a symlink" if m.issym() else "a hard link" if m.islnk()
                            else "a device or other special file")
                    refuse(f"{m.name!r} is {kind}; only directories and regular files are taken")
            for rel, m in plan:
                if not rel:
                    continue
                no_links_on_the_way(logs, rel)
                dest = os.path.join(logs, rel)
                if m is None:
                    os.makedirs(dest, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                no_links_on_the_way(logs, rel)
                if os.path.lexists(dest):
                    os.unlink(dest)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(dest, flags, 0o644)
                with os.fdopen(fd, "wb") as out, tar.extractfile(m) as src:
                    while chunk := src.read(1 << 20):
                        out.write(chunk)
    except (tarfile.TarError, OSError) as exc:
        refuse(f"{type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()
