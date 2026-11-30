"""A backup holds what docs/http-api-contract.md ("Backups") says it holds.

Found by simulation: the contract said "everything -- records, identity,
credentials, service keys", the archive omitted user_files (the bytes
behind every `files` record), the permissions policy and identity, and a
restored file record answered 404 "File bytes missing" while `verify`
said ok.
"""

import tarfile
from pathlib import Path

import object_backup
from test_object_backup import archive_names, make_runtime_tree, write_file

FILES_TSV = ("id\tname\towner_id\n"
             "f1\tphoto.png\tada\n"
             "f2\tlost.png\tada\n")


def _tree(tmp_path):
    objects_dir, data_dir = make_runtime_tree(tmp_path)
    write_file(data_dir / "collections" / "files" / "records.tsv", FILES_TSV)
    write_file(data_dir / "user_files" / "ada" / "f1", b"\x89PNG bytes")
    write_file(data_dir / "permissions" / "policy.json", '{"rules": []}\n')
    write_file(data_dir / "identity" / "users.tsv",
               "user_id\taccount_id\temail\tdisplay_name\tstatus\troles\tsubscriptions\t"
               "created_at\tupdated_at\nada\tacct1\tada@example.com\tAda\tactive\tadmin\t\t\t\n")
    write_file(data_dir / "identity" / "accounts.tsv",
               "account_id\tname\tstatus\tsubscriptions\tcreated_at\tupdated_at\n"
               "acct1\tAcme\tactive\t\t\t\n")
    for secret in ("sessions.tsv", "credentials.tsv", "api_keys.tsv", "service_keys.tsv"):
        write_file(data_dir / "identity" / secret, "id\tsecret\nx\tHUNTER2\n")
    return objects_dir, data_dir


def test_a_backup_carries_user_file_bytes_permissions_and_users(tmp_path):
    objects_dir, data_dir = _tree(tmp_path)
    backup = tmp_path / "b.tar.gz"
    object_backup.create_runtime_backup(backup, objects_dir=objects_dir, data_dir=data_dir)
    names = archive_names(backup)
    assert "data/user_files/ada/f1" in names
    assert "data/permissions/policy.json" in names
    assert "data/identity/users.tsv" in names
    assert "data/identity/accounts.tsv" in names


def test_secrets_stay_out_of_the_archive(tmp_path):
    objects_dir, data_dir = _tree(tmp_path)
    backup = tmp_path / "b.tar.gz"
    object_backup.create_runtime_backup(backup, objects_dir=objects_dir, data_dir=data_dir)
    names = archive_names(backup)
    for secret in ("sessions", "credentials", "api_keys", "service_keys"):
        assert f"data/identity/{secret}.tsv" not in names
    with tarfile.open(backup) as archive:
        for member in archive.getmembers():
            if member.isfile():
                assert b"HUNTER2" not in archive.extractfile(member).read()


def test_a_round_trip_restores_the_bytes_and_the_users(tmp_path):
    objects_dir, data_dir = _tree(tmp_path)
    backup = tmp_path / "b.tar.gz"
    object_backup.create_runtime_backup(backup, objects_dir=objects_dir, data_dir=data_dir)
    new_objects, new_data = tmp_path / "o2", tmp_path / "d2"
    object_backup.restore_runtime_backup(backup, objects_dir=new_objects, data_dir=new_data)
    assert (new_data / "user_files" / "ada" / "f1").read_bytes() == b"\x89PNG bytes"
    assert (new_data / "permissions" / "policy.json").exists()
    assert "ada@example.com" in (new_data / "identity" / "users.tsv").read_text()
    assert not (new_data / "identity" / "credentials.tsv").exists()


def test_prune_extra_does_not_delete_the_credentials_a_backup_never_held(tmp_path):
    objects_dir, data_dir = _tree(tmp_path)
    backup = tmp_path / "b.tar.gz"
    object_backup.create_runtime_backup(backup, objects_dir=objects_dir, data_dir=data_dir)
    object_backup.restore_runtime_backup(backup, objects_dir=objects_dir, data_dir=data_dir,
                                         overwrite=True, prune_extra=True)
    assert (data_dir / "identity" / "credentials.tsv").exists()
    assert (data_dir / "identity" / "sessions.tsv").exists()


def test_verify_names_file_records_whose_bytes_are_missing(tmp_path):
    objects_dir, data_dir = _tree(tmp_path)
    backup = tmp_path / "b.tar.gz"
    object_backup.create_runtime_backup(backup, objects_dir=objects_dir, data_dir=data_dir)

    result = object_backup.verify_runtime_backup(backup)

    assert result.ok  # the archive is sound and restorable...
    assert result.missing_file_bytes == ["files/f2 (owner ada)"]  # ...and incomplete
    assert any("f2" in warning for warning in result.warnings)


def test_a_backup_made_before_user_files_was_included_is_reported(tmp_path):
    """Exactly the archive the old code produced."""
    objects_dir, data_dir = _tree(tmp_path)
    import shutil
    shutil.rmtree(data_dir / "user_files")
    backup = tmp_path / "old.tar.gz"
    object_backup.create_runtime_backup(backup, objects_dir=objects_dir, data_dir=data_dir)
    result = object_backup.verify_runtime_backup(backup)
    assert result.ok
    assert result.missing_file_bytes == ["files/f1 (owner ada)", "files/f2 (owner ada)"]


def test_the_cli_exits_nonzero_for_an_incomplete_backup(tmp_path):
    objects_dir, data_dir = _tree(tmp_path)
    backup = tmp_path / "b.tar.gz"
    object_backup.create_runtime_backup(backup, objects_dir=objects_dir, data_dir=data_dir)
    assert object_backup.main(["verify", str(backup)]) == 2


def test_verify_is_quiet_when_every_record_has_its_bytes(tmp_path):
    objects_dir, data_dir = _tree(tmp_path)
    write_file(data_dir / "user_files" / "ada" / "f2", b"x")
    backup = tmp_path / "b.tar.gz"
    object_backup.create_runtime_backup(backup, objects_dir=objects_dir, data_dir=data_dir)
    result = object_backup.verify_runtime_backup(backup)
    assert result.ok and result.missing_file_bytes == []
    assert object_backup.main(["verify", str(backup)]) == 0
