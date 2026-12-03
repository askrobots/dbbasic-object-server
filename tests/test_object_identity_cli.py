"""Tests for the identity management CLI."""

import json

import pytest

import object_credentials
import object_identity
import object_identity_cli


def run_cli(args, tmp_path):
    return object_identity_cli.main(["--data-dir", str(tmp_path), *args])


def test_create_account_and_user(tmp_path, capsys):
    assert run_cli(["create-account", "--account-id", "acme", "--name", "Acme"], tmp_path) == 0
    assert (
        run_cli(
            [
                "create-user",
                "--user-id",
                "dan",
                "--email",
                "dan@example.com",
                "--account-id",
                "acme",
                "--roles",
                "admin,ops",
            ],
            tmp_path,
        )
        == 0
    )

    users = object_identity.list_users(base_dir=tmp_path)
    assert users[0]["user_id"] == "dan"
    assert users[0]["roles"] == ["admin", "ops"]
    output = capsys.readouterr().out
    assert "Created account acme" in output
    assert "Created user dan" in output


def test_create_superuser_sets_admin_role_and_password(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("long enough password\n"))

    exit_code = run_cli(
        ["create-superuser", "--user-id", "dan", "--email", "dan@example.com", "--password-stdin"],
        tmp_path,
    )

    assert exit_code == 0
    user = object_identity.get_user("dan", base_dir=tmp_path)
    assert user["roles"] == ["admin"]
    assert object_credentials.verify_password("dan", "long enough password", base_dir=tmp_path)
    output = capsys.readouterr().out
    assert "long enough password" not in output


def test_set_password_prompts_and_rejects_mismatch(tmp_path, monkeypatch, capsys):
    run_cli(["create-user", "--user-id", "dan"], tmp_path)

    prompts = iter(["first password!", "different password"])
    monkeypatch.setattr(object_identity_cli.getpass, "getpass", lambda _: next(prompts))

    assert run_cli(["set-password", "--user-id", "dan"], tmp_path) == 1
    assert "passwords do not match" in capsys.readouterr().err
    assert not object_credentials.has_password("dan", base_dir=tmp_path)


def test_set_password_unknown_user_fails(tmp_path, capsys):
    assert run_cli(["set-password", "--user-id", "ghost"], tmp_path) == 1
    assert "User not found" in capsys.readouterr().err


def test_remove_password(tmp_path, monkeypatch, capsys):
    run_cli(["create-user", "--user-id", "dan"], tmp_path)
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("long enough password\n"))
    run_cli(["set-password", "--user-id", "dan", "--password-stdin"], tmp_path)

    assert run_cli(["remove-password", "--user-id", "dan"], tmp_path) == 0
    assert not object_credentials.has_password("dan", base_dir=tmp_path)
    assert "Password removed" in capsys.readouterr().out


def test_list_users_reports_password_state(tmp_path, monkeypatch, capsys):
    run_cli(["create-user", "--user-id", "dan", "--email", "dan@example.com"], tmp_path)
    run_cli(["create-user", "--user-id", "sam"], tmp_path)
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("long enough password\n"))
    run_cli(["set-password", "--user-id", "dan", "--password-stdin"], tmp_path)
    capsys.readouterr()

    assert run_cli(["list-users"], tmp_path) == 0
    output = capsys.readouterr().out

    assert "dan" in output and "password" in output
    assert "sam" in output and "no-password" in output
    assert "2 user(s)" in output
    assert "scrypt" not in output


def test_list_users_json(tmp_path, capsys):
    run_cli(["create-user", "--user-id", "dan"], tmp_path)
    capsys.readouterr()

    assert run_cli(["list-users", "--json"], tmp_path) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload[0]["user_id"] == "dan"
    assert "password_hash" not in payload[0]


def test_duplicate_user_fails_cleanly(tmp_path, capsys):
    run_cli(["create-user", "--user-id", "dan"], tmp_path)

    assert run_cli(["create-user", "--user-id", "dan"], tmp_path) == 1
    assert "already exists" in capsys.readouterr().err


def _leftover_password(tmp_path, user_id="dan"):
    """A credential row with no user: what a user removed from users.tsv by hand leaves behind."""
    object_credentials.set_password(user_id, "the old owner's pass", base_dir=tmp_path)


def test_create_user_refuses_an_id_with_a_leftover_password(tmp_path, capsys):
    _leftover_password(tmp_path)
    assert run_cli(["create-user", "--user-id", "dan"], tmp_path) == 1
    assert "already stored for user id dan" in capsys.readouterr().err
    assert object_identity.list_users(base_dir=tmp_path) == []

    # remove-password takes the leftover away even though there is no user, and then the id is free
    assert run_cli(["remove-password", "--user-id", "dan"], tmp_path) == 0
    assert "which has no user" in capsys.readouterr().out
    assert run_cli(["create-user", "--user-id", "dan"], tmp_path) == 0
    assert not object_credentials.has_password("dan", base_dir=tmp_path)


def test_create_user_refuses_leftover_sessions_and_keys_and_clear_leftovers_frees_the_id(tmp_path, capsys):
    import object_api_keys

    run_cli(["create-user", "--user-id", "dan"], tmp_path)
    _leftover_password(tmp_path)
    token = object_identity.create_session({"user_id": "dan"}, base_dir=tmp_path)["token"]
    _meta, key = object_api_keys.create_api_key("dan", "script", base_dir=tmp_path)
    path = object_identity.users_path(tmp_path)
    path.write_text(path.read_text().splitlines()[0] + "\n")   # the user removed by hand
    capsys.readouterr()

    assert run_cli(["create-user", "--user-id", "dan"], tmp_path) == 1
    err = capsys.readouterr().err
    assert "a password" in err and "1 API key(s)" in err and "clear-leftovers --user-id dan" in err
    assert object_identity.list_users(base_dir=tmp_path) == []

    assert run_cli(["clear-leftovers", "--user-id", "dan"], tmp_path) == 0
    assert "password removed, 1 session(s) signed out, 1 API key(s) deleted" in capsys.readouterr().out
    assert run_cli(["create-user", "--user-id", "dan"], tmp_path) == 0
    assert object_identity.resolve_session_token(token, base_dir=tmp_path) is None
    assert object_api_keys.resolve_api_key(key, base_dir=tmp_path) is None
    assert not object_credentials.has_password("dan", base_dir=tmp_path)


def test_clear_leftovers_refuses_an_id_that_has_a_user(tmp_path, capsys):
    run_cli(["create-user", "--user-id", "dan"], tmp_path)
    assert run_cli(["clear-leftovers", "--user-id", "dan"], tmp_path) == 1
    assert "not leftovers" in capsys.readouterr().err


def test_create_superuser_deletes_api_keys_left_under_the_id(tmp_path, monkeypatch, capsys):
    import object_api_keys

    _meta, key = object_api_keys.create_api_key("dan", "the old owner's script", base_dir=tmp_path)
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("long enough password\n"))
    assert run_cli(["create-superuser", "--user-id", "dan", "--password-stdin"], tmp_path) == 0
    assert object_api_keys.resolve_api_key(key, base_dir=tmp_path) is None
    assert object_api_keys.list_api_keys("dan", base_dir=tmp_path) == []


def test_remove_password_for_an_unknown_id_with_nothing_stored_still_fails(tmp_path, capsys):
    assert run_cli(["remove-password", "--user-id", "nobody"], tmp_path) == 1


def test_create_superuser_leaves_nothing_when_the_password_cannot_be_written(tmp_path, monkeypatch, capsys):
    """The admin used to be created before its password was set, so a failure writing the password left an
    admin without the password the operator just chose."""
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("long enough password\n"))

    def unwritable(*args, **kwargs):
        raise OSError("credentials file is not writable")

    monkeypatch.setattr(object_credentials, "_write_credentials", unwritable)
    with pytest.raises(OSError):
        run_cli(["create-superuser", "--user-id", "dan", "--password-stdin"], tmp_path)
    assert object_identity.list_users(base_dir=tmp_path) == []


def test_create_superuser_takes_the_password_back_when_the_user_cannot_be_made(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("long enough password\n"))
    assert run_cli(["create-superuser", "--user-id", "dan", "--account-id", "no-such-account",
                    "--password-stdin"], tmp_path) == 1
    assert object_identity.list_users(base_dir=tmp_path) == []
    assert not object_credentials.has_password("dan", base_dir=tmp_path)


def test_create_superuser_never_touches_an_existing_users_password(tmp_path, monkeypatch, capsys):
    run_cli(["create-user", "--user-id", "dan"], tmp_path)
    object_credentials.set_password("dan", "dan's own password", base_dir=tmp_path)
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("long enough password\n"))
    assert run_cli(["create-superuser", "--user-id", "dan", "--password-stdin"], tmp_path) == 1
    assert object_credentials.verify_password("dan", "dan's own password", base_dir=tmp_path)


def test_create_superuser_replaces_a_leftover_password_with_the_chosen_one(tmp_path, monkeypatch, capsys):
    _leftover_password(tmp_path)
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("long enough password\n"))
    assert run_cli(["create-superuser", "--user-id", "dan", "--password-stdin"], tmp_path) == 0
    assert object_credentials.verify_password("dan", "long enough password", base_dir=tmp_path)
    assert not object_credentials.verify_password("dan", "the old owner's pass", base_dir=tmp_path)
