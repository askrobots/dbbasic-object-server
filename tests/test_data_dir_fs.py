"""The data-directory filesystem check (object_data_dir_fs): file locks on a
network filesystem are unreliable, so replication refuses to start there
and everything else warns. The decision and the mount-table parsing are
pure and tested here for every type; the probe is a thin wrapper."""

from __future__ import annotations

import asyncio
import json

import pytest

import object_data_dir_fs as fs

NETWORK = ["nfs", "nfs4", "NFS4", "nfs3", "smbfs", "cifs", "smb3", "smb2", "afpfs", "webdav",
           "davfs", "ceph", "glusterfs", "lustre", "afs",
           "fuse.sshfs", "fuse.rclone", "fuse.s3fs", "fuse.gcsfuse", "fuse.davfs",
           "fuse.curlftpfs", "fuse.smbnetfs", "fuse.glusterfs", "fuse.juicefs",
           "fuse.mountpoint-s3"]
LOCAL = ["apfs", "hfs", "ext4", "xfs", "btrfs", "zfs", "tmpfs", "overlay", "overlayfs",
         "fuse.fuse-overlayfs", "fuse-overlayfs", "fuse.overlay", "fuse.grpcfuse", "grpcfuse",
         "fakeowner", "virtiofs", "fuse.virtiofs", "fuse.lxcfs", "fuse.portal",
         "fuse.gvfsd-fuse", "fuseblk", "fuse.ntfs-3g", "fuse.bindfs", "fuse.mergerfs",
         "fuse.orbstack", "orbstack", "macfuse", "osxfuse", "9p", "fuse.somethingnew", "",
         None]


@pytest.mark.parametrize("fs_type", NETWORK)
def test_network_types_are_flagged(fs_type):
    assert fs.is_network_type(fs_type)


@pytest.mark.parametrize("fs_type", LOCAL)
def test_local_and_vm_types_are_not_flagged(fs_type):
    assert not fs.is_network_type(fs_type)


def test_the_two_lists_do_not_overlap():
    assert not ({t for t in NETWORK} & {t for t in LOCAL if t})
    assert not (fs.NETWORK_TYPES & fs.LOCAL_FUSE_AND_VM_TYPES)
    for subtype in fs.NETWORK_FUSE_SUBTYPES:
        assert "fuse." + subtype not in fs.LOCAL_FUSE_AND_VM_TYPES


@pytest.mark.parametrize("fs_type", NETWORK)
def test_decision_for_a_network_type(fs_type):
    refuse = fs.decide("/srv/data", fs_type, replication=True, allow=False)
    assert refuse.action == fs.ACTION_REFUSE
    assert "/srv/data" in refuse.message and fs_type in refuse.message
    assert fs.ALLOW_ENV in refuse.message
    allowed = fs.decide("/srv/data", fs_type, replication=True, allow=True)
    assert allowed.action == fs.ACTION_WARN and "WARNING" in allowed.message
    off = fs.decide("/srv/data", fs_type, replication=False, allow=False)
    assert off.action == fs.ACTION_WARN and fs_type in off.message


@pytest.mark.parametrize("fs_type", LOCAL)
def test_decision_for_a_local_type(fs_type):
    for replication in (True, False):
        decision = fs.decide("/srv/data", fs_type, replication=replication, allow=False)
        assert decision.action == fs.ACTION_OK and decision.message is None


PROC = """\
overlay / overlay rw,relatime,lowerdir=/x 0 0
proc /proc proc rw 0 0
server:/export /data nfs4 rw,relatime 0 0
/dev/vda1 /data/local ext4 rw 0 0
grpcfuse /host fuse.grpcfuse rw 0 0
host:/a\\040b /mnt/with\\040space cifs rw 0 0
"""


def test_proc_mounts_longest_prefix_wins():
    mounts = fs.parse_proc_mounts(PROC)
    assert ("/mnt/with space", "cifs") in mounts
    assert fs.fs_type_for("/data/state", mounts) == "nfs4"
    assert fs.fs_type_for("/data", mounts) == "nfs4"
    assert fs.fs_type_for("/data/local/state", mounts) == "ext4"
    assert fs.fs_type_for("/datafoo", mounts) == "overlay"  # not under /data
    assert fs.fs_type_for("/host/x", mounts) == "fuse.grpcfuse"
    assert fs.fs_type_for("/mnt/with space/d", mounts) == "cifs"


BSD = """\
/dev/disk3s1s1 on / (apfs, sealed, local, read-only, journaled)
/dev/disk3s5 on /System/Volumes/Data (apfs, local, journaled, nobrowse)
//guest@nas.example/share on /Volumes/share (smbfs, nodev, nosuid, mounted by someone)
nas.example:/export on /Volumes/nfs data (nfs, nodev, nosuid)
"""


def test_bsd_mount_output():
    mounts = fs.parse_bsd_mount(BSD)
    assert fs.fs_type_for("/Volumes/share/data", mounts) == "smbfs"
    assert fs.fs_type_for("/Volumes/nfs data/x", mounts) == "nfs"
    assert fs.fs_type_for("/System/Volumes/Data/Users/x", mounts) == "apfs"
    assert fs.fs_type_for("/Users/x", mounts) == "apfs"


def test_probe_of_a_local_tmp_dir_is_not_a_network_type(tmp_path):
    assert not fs.is_network_type(fs.probe(tmp_path / "not" / "yet"))


def test_server_refuses_to_start_with_replication_on_a_network_dir(monkeypatch, tmp_path):
    import object_replication_journal as journal
    import object_server

    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(fs, "_CACHE", {})
    monkeypatch.setattr(fs, "probe", lambda path: "nfs4")
    monkeypatch.setenv(journal.ENABLE_ENV, "true")
    monkeypatch.setenv(journal.COLLECTIONS_ENV, "notes")
    monkeypatch.delenv(fs.ALLOW_ENV, raising=False)
    refusal = object_server._check_data_dir_filesystem()
    assert refusal and "nfs4" in refusal and str(tmp_path) in refusal
    # The lifespan reports the failure.
    sent = []

    async def receive():
        return {"type": "lifespan.startup"}

    async def send(message):
        sent.append(message)

    monkeypatch.setattr(fs, "_CACHE", {})
    monkeypatch.setattr(object_server, "_replication_settle_at_startup",
                        lambda: pytest.fail("settled on a refused start"))
    asyncio.run(object_server._handle_lifespan(receive, send))
    assert sent[-1]["type"] == "lifespan.startup.failed" and "nfs4" in sent[-1]["message"]
    # The override starts it, loudly.
    monkeypatch.setattr(fs, "_CACHE", {})
    monkeypatch.setenv(fs.ALLOW_ENV, "true")
    assert object_server._check_data_dir_filesystem() is None
    assert fs.last_warning().action == fs.ACTION_WARN


def test_admin_ops_shows_the_warning_only_when_there_is_one(monkeypatch, tmp_path):
    import object_server

    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(object_server.ADMIN_TOKEN_ENV, "admin-secret")

    def ops():
        sent = []

        async def send(message):
            sent.append(message)

        asyncio.run(object_server._handle_admin_ops(
            send, "GET", {}, {"authorization": "Token admin-secret"}))
        return json.loads(b"".join(m.get("body", b"") for m in sent if m["type"] ==
                                   "http.response.body"))

    monkeypatch.setattr(fs, "_CACHE", {})
    monkeypatch.setattr(fs, "probe", lambda path: "apfs")
    assert object_server._check_data_dir_filesystem() is None
    assert "data_dir_filesystem" not in ops()
    monkeypatch.setattr(fs, "_CACHE", {})
    monkeypatch.setattr(fs, "probe", lambda path: "smbfs")
    monkeypatch.delenv("DBBASIC_ENABLE_REPLICATION", raising=False)
    assert object_server._check_data_dir_filesystem() is None  # off: warn, start
    shown = ops()["data_dir_filesystem"]
    assert shown["type"] == "smbfs" and "WARNING" in shown["warning"]


@pytest.mark.parametrize("argv", [
    lambda d: ["object_backup", "restore", str(d / "b.tar.gz"), "--data-dir", str(d),
               "--objects-dir", str(d / "o")],
    lambda d: ["object_backup_schedule", "restore", str(d / "snap"), "--data-dir", str(d),
               "--objects-dir", str(d / "o")],
    lambda d: ["object_identity_cli", "--data-dir", str(d), "create-account",
               "--account-id", "a1", "--name", "A"],
    lambda d: ["object_import", "--data-dir", str(d), "run", str(d / "plan.json")],
])
def test_writing_clis_refuse_a_network_data_dir_with_replication_on(monkeypatch, tmp_path,
                                                                   capsys, argv):
    """Review L5: the CLIs that write the data directory run the same check
    as the server (refuse with replication on; warn with it off)."""
    import importlib

    import object_replication_journal as journal

    args = argv(tmp_path)
    module = importlib.import_module(args[0])
    monkeypatch.setattr(fs, "_CACHE", {})
    monkeypatch.setattr(fs, "probe", lambda path: "nfs4")
    monkeypatch.setenv(journal.ENABLE_ENV, "true")
    monkeypatch.setenv(journal.COLLECTIONS_ENV, "notes")
    monkeypatch.delenv(fs.ALLOW_ENV, raising=False)
    assert module.main(args[1:]) == 2
    err = capsys.readouterr().err
    assert "nfs4" in err and "refus" in err.lower()
    assert not (tmp_path / "accounts").exists()


def test_cli_guard_warns_and_goes_on_with_replication_off(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fs, "_CACHE", {})
    monkeypatch.setattr(fs, "probe", lambda path: "smbfs")
    monkeypatch.delenv("DBBASIC_ENABLE_REPLICATION", raising=False)
    assert fs.cli_guard(tmp_path) is None
    assert "smbfs" in capsys.readouterr().err
    monkeypatch.setattr(fs, "_CACHE", {})
    monkeypatch.setattr(fs, "probe", lambda path: "apfs")
    assert fs.cli_guard(tmp_path) is None
    assert capsys.readouterr().err == ""
