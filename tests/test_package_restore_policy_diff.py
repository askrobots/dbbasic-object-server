"""A restore shows the permission-policy difference it would make, and is
applied only against the difference the operator saw.

A package restore puts back the snapshot's data/permissions/policy.json. A
deny rule added since the install -- to close a hole -- silently vanished
with it, and the box was looser after the rollback than before it, with
nothing on the way saying so.
"""

import json

import pytest

import object_policy_diff
from test_object_server import (
    auth_headers,
    enable_admin_token,
    request,
    write_package,
    write_source,
)

ALLOW_NOTES = {"effect": "allow", "principal": "role:editor", "actions": ["read", "update"],
               "collection": "notes"}
DENY_NOTES_DELETE = {"effect": "deny", "principal": "role:editor", "actions": ["delete"],
                     "collection": "notes", "reason": "closed after an incident"}


def _policy(*rules, **extra):
    return {"access_mode": "role_based", "rules": list(rules), **extra}


@pytest.fixture
def env(tmp_path, monkeypatch):
    packages_root = tmp_path / "packages"
    data_dir = tmp_path / "data"
    object_root = tmp_path / "objects"
    write_source(object_root / "site" / "home.py", "def GET(request): return {'before': True}\n")
    write_package(
        packages_root,
        "hello-world",
        {
            "id": "hello-world",
            "name": "Hello World",
            "version": "0.1.0",
            "objects": [{"id": "hello_world", "path": "objects/hello/world.py"}],
        },
        files=(("objects/hello/world.py", "def GET(request): return {'new': True}\n"),),
    )
    monkeypatch.setenv("DBBASIC_PACKAGES_DIR", str(packages_root))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(object_root))
    monkeypatch.setenv("DBBASIC_ENABLE_PACKAGE_INSTALLS", "true")
    monkeypatch.setenv("DBBASIC_ENABLE_PACKAGE_RESTORE", "true")
    monkeypatch.delenv("DBBASIC_BACKUPS_DIR", raising=False)
    enable_admin_token(monkeypatch)
    return data_dir, object_root


def _write_policy(data_dir, payload):
    path = data_dir / "permissions" / "policy.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))
    return path


def _install():
    status, _, result = request(
        "/packages/hello-world/install", method="POST",
        body=json.dumps({"allow_replace": True}).encode(), headers=auth_headers(),
    )
    assert status == 201, result
    return result["changes"]["installed"]


def _restore(body):
    return request(
        "/packages/hello-world/restore", method="POST",
        body=json.dumps(body).encode(), headers=auth_headers(),
    )


def _package_actions():
    status, _, history = request("/packages/hello-world/changes", headers=auth_headers())
    assert status == 200, history
    return [entry["action"] for entry in history["changes"]]


def _installed_then_tightened(data_dir):
    _write_policy(data_dir, _policy(ALLOW_NOTES))
    change = _install()
    # Since the install: a deny added to close a hole.
    _write_policy(data_dir, _policy(ALLOW_NOTES, DENY_NOTES_DELETE))
    return change


def test_preview_shows_a_loosening_difference_and_changes_nothing(env):
    data_dir, object_root = env
    change = _installed_then_tightened(data_dir)
    actions_before = _package_actions()

    status, _, preview = _restore({"change_id": change["change_id"], "preview": True})

    assert status == 200, preview
    assert preview["preview"] is True
    diff = preview["policy_diff"]
    assert diff["changed"] is True and diff["loosens"] is True
    removed = [c for c in diff["changes"] if c["kind"] == "rule_removed"]
    assert len(removed) == 1 and removed[0]["effect"] == "loosens"
    assert removed[0]["before"]["actions"] == ["delete"]
    assert preview["policy_diff_hash"].startswith("sha256:")
    assert "LOOSENS" in preview["policy_diff_text"]
    assert "deny role:editor delete on collection notes" in preview["policy_diff_text"]
    # Nothing restored, nothing logged.
    assert (object_root / "hello" / "world.py").exists()
    assert "deny" in (data_dir / "permissions" / "policy.json").read_text()
    assert _package_actions() == actions_before


def test_apply_without_the_previewed_hash_is_refused_with_the_difference(env):
    data_dir, object_root = env
    change = _installed_then_tightened(data_dir)

    status, _, refused = _restore({"change_id": change["change_id"], "confirm": "restore-runtime"})

    assert status == 409, refused
    assert "LOOSENS" in refused["error"]
    assert refused["policy_diff"]["loosens"] is True
    assert refused["policy_diff_hash"].startswith("sha256:")
    assert (object_root / "hello" / "world.py").exists()
    assert "deny" in (data_dir / "permissions" / "policy.json").read_text()
    assert _package_actions()[0] == "failed"


def test_apply_with_the_previewed_hash_restores_and_records_the_difference(env):
    data_dir, object_root = env
    change = _installed_then_tightened(data_dir)
    _, _, preview = _restore({"change_id": change["change_id"], "preview": True})

    status, _, restored = _restore({
        "change_id": change["change_id"], "confirm": "restore-runtime",
        "policy_diff_hash": preview["policy_diff_hash"],
    })

    assert status == 200, restored
    assert not (object_root / "hello" / "world.py").exists()
    assert json.loads((data_dir / "permissions" / "policy.json").read_text())["rules"] == [
        ALLOW_NOTES]
    details = restored["changes"]["rolled_back"]["details"]
    assert details["policy_diff_hash"] == preview["policy_diff_hash"]
    assert details["policy_diff"]["loosens"] is True


def test_a_policy_changed_after_the_preview_is_refused(env):
    data_dir, object_root = env
    change = _installed_then_tightened(data_dir)
    _, _, preview = _restore({"change_id": change["change_id"], "preview": True})
    # Someone tightens further between the preview and the apply.
    _write_policy(data_dir, _policy(ALLOW_NOTES, DENY_NOTES_DELETE,
                                    {**DENY_NOTES_DELETE, "actions": ["create"]}))

    status, _, refused = _restore({
        "change_id": change["change_id"], "confirm": "restore-runtime",
        "policy_diff_hash": preview["policy_diff_hash"],
    })

    assert status == 409, refused
    assert "not the one previewed" in refused["error"]
    assert refused["policy_diff_hash"] != preview["policy_diff_hash"]
    assert (object_root / "hello" / "world.py").exists()


def test_an_unreadable_policy_refuses_the_restore(env):
    data_dir, object_root = env
    change = _install()
    (data_dir / "permissions").mkdir(parents=True, exist_ok=True)
    (data_dir / "permissions" / "policy.json").write_text("{not json")
    actions_before = _package_actions()

    status, _, refused = _restore({"change_id": change["change_id"], "preview": True})
    assert status == 409 and "cannot be computed" in refused["error"]
    assert _package_actions() == actions_before  # a preview logs nothing

    for body in (
        {"change_id": change["change_id"], "confirm": "restore-runtime"},
        {"change_id": change["change_id"], "confirm": "restore-runtime",
         "policy_diff_hash": "sha256:" + "0" * 64},
    ):
        status, _, refused = _restore(body)
        assert status == 409, refused
        assert "cannot be computed" in refused["error"]
    assert (object_root / "hello" / "world.py").exists()


def test_no_policy_difference_needs_no_hash(env):
    data_dir, object_root = env
    _write_policy(data_dir, _policy(ALLOW_NOTES))
    change = _install()

    status, _, restored = _restore({"change_id": change["change_id"], "confirm": "restore-runtime"})

    assert status == 200, restored
    assert restored["policy_diff"]["changed"] is False
    assert not (object_root / "hello" / "world.py").exists()


def test_a_tightening_restore_is_not_called_loosening(env):
    data_dir, _ = env
    _write_policy(data_dir, _policy(ALLOW_NOTES, DENY_NOTES_DELETE))
    change = _install()
    _write_policy(data_dir, _policy(ALLOW_NOTES))  # the deny was dropped since

    status, _, preview = _restore({"change_id": change["change_id"], "preview": True})

    assert status == 200, preview
    assert preview["policy_diff"]["changed"] is True
    assert preview["policy_diff"]["loosens"] is False
    assert "LOOSENS" not in preview["policy_diff_text"]


def test_a_policy_the_snapshot_lacks_is_diffed_against_the_default(env):
    """No policy.json in the snapshot: the prune removes the live one and the
    default (role_based, no rules) applies -- that is the difference shown."""
    data_dir, _ = env
    change = _install()
    _write_policy(data_dir, _policy(ALLOW_NOTES, DENY_NOTES_DELETE))

    status, _, preview = _restore({"change_id": change["change_id"], "preview": True})

    assert status == 200, preview
    kinds = sorted((c["kind"], c["effect"]) for c in preview["policy_diff"]["changes"])
    assert kinds == [("rule_removed", "loosens"), ("rule_removed", "tightens")]


# --- the classification itself ---------------------------------------------------

def _diff(current, snapshot, current_fields=None, snapshot_fields=None):
    import object_permissions

    def norm(payload):
        return object_permissions.policy_to_dict(object_permissions.policy_from_dict(payload))

    return object_policy_diff.compute_policy_diff(
        norm(current), norm(snapshot), current_fields, snapshot_fields)


def _effects(diff):
    return [(c["kind"], c["effect"]) for c in diff["changes"]]


def test_rule_changes_are_classified_by_what_they_allow():
    wider = {**ALLOW_NOTES, "actions": ["read", "update", "delete"]}
    assert _effects(_diff(_policy(ALLOW_NOTES), _policy(wider))) == [("rule_changed", "loosens")]
    assert _effects(_diff(_policy(wider), _policy(ALLOW_NOTES))) == [("rule_changed", "tightens")]
    filtered = {**ALLOW_NOTES, "row_filter": {"owner_id": "$user_id"}}
    # A row filter that changes either way cannot be proven to tighten.
    assert _effects(_diff(_policy(filtered), _policy(ALLOW_NOTES))) == [("rule_changed", "loosens")]
    assert _effects(_diff(_policy(ALLOW_NOTES), _policy({**ALLOW_NOTES, "reason": "x"}))) == [
        ("rule_changed", "neutral")]
    assert _effects(_diff(_policy(), _policy(ALLOW_NOTES))) == [("rule_added", "loosens")]
    assert _effects(_diff(_policy(), _policy(DENY_NOTES_DELETE))) == [("rule_added", "tightens")]
    other = {**ALLOW_NOTES, "collection": "tasks"}
    assert _effects(_diff(_policy(ALLOW_NOTES, other), _policy(other, ALLOW_NOTES))) == [
        ("rules_reordered", "loosens")]


def test_roles_and_access_mode_are_classified():
    diff = _diff(_policy(user_roles={"7": ["viewer"]}),
                 _policy(user_roles={"7": ["admin"]}, admin_roles=["admin", "superuser", "ops"]))
    assert sorted(_effects(diff)) == [
        ("admin_role_added", "loosens"),
        ("user_role_added", "loosens"),
        ("user_role_removed", "tightens"),
    ]
    assert _effects(_diff(_policy(), {**_policy(), "access_mode": "public"})) == [
        ("access_mode", "loosens")]
    assert _effects(_diff({**_policy(), "access_mode": "registered"}, _policy())) == [
        ("access_mode", "tightens")]


def test_field_permissions_are_classified():
    hidden = {("people", "salary"): ({"role:staff": "hidden"}, "hidden")}
    readable = {("people", "salary"): ({"role:staff": "read"}, "hidden")}
    assert _effects(_diff(_policy(), _policy(), hidden, readable)) == [("field_permissions", "loosens")]
    assert _effects(_diff(_policy(), _policy(), readable, hidden)) == [("field_permissions", "tightens")]
    # Permissions gone (or the field / schema gone): unrestricted.
    assert _effects(_diff(_policy(), _policy(), hidden, {})) == [("field_permissions", "loosens")]


def test_the_hash_binds_the_difference_and_the_snapshot():
    diff = _diff(_policy(), _policy(ALLOW_NOTES))
    same = _diff(_policy(), _policy(ALLOW_NOTES))
    assert object_policy_diff.policy_diff_hash(diff, change_id="a") == \
        object_policy_diff.policy_diff_hash(same, change_id="a")
    assert object_policy_diff.policy_diff_hash(diff, change_id="a") != \
        object_policy_diff.policy_diff_hash(diff, change_id="b")
    other = _diff(_policy(), _policy({**ALLOW_NOTES, "actions": ["read"]}))
    assert object_policy_diff.policy_diff_hash(diff, change_id="a") != \
        object_policy_diff.policy_diff_hash(other, change_id="a")


# --- the CLI restore ---------------------------------------------------------------

def _cli_backup_with_policy(tmp_path, snapshot_policy, live_policy):
    import object_backup

    objects_dir, data_dir = tmp_path / "objects", tmp_path / "data"
    write_source(objects_dir / "site" / "home.py", "def GET(request): return {}\n")
    _write_policy(data_dir, snapshot_policy)
    backup = tmp_path / "runtime.tar.gz"
    object_backup.create_runtime_backup(backup, objects_dir=objects_dir, data_dir=data_dir)
    _write_policy(data_dir, live_policy)
    return backup, objects_dir, data_dir


def _cli(*args):
    import object_backup

    return object_backup.main(["restore", *map(str, args)])


def test_cli_preview_prints_the_policy_difference_and_writes_nothing(tmp_path, capsys):
    live = _policy(ALLOW_NOTES, DENY_NOTES_DELETE)
    backup, objects_dir, data_dir = _cli_backup_with_policy(tmp_path, _policy(ALLOW_NOTES), live)

    code = _cli(backup, "--objects-dir", objects_dir, "--data-dir", data_dir, "--preview")

    out = capsys.readouterr().out
    assert code == 0
    assert "LOOSENS" in out
    assert "- [rule removed] deny role:editor delete on collection notes" in out
    assert json.loads((data_dir / "permissions" / "policy.json").read_text()) == live

    code = _cli(backup, "--objects-dir", objects_dir, "--data-dir", data_dir, "--preview", "--json")
    payload = json.loads(capsys.readouterr().out)
    assert code == 0 and payload["policy_diff"]["loosens"] is True


def test_cli_overwrite_that_changes_policy_needs_yes(tmp_path, capsys, monkeypatch):
    live = _policy(ALLOW_NOTES, DENY_NOTES_DELETE)
    backup, objects_dir, data_dir = _cli_backup_with_policy(tmp_path, _policy(ALLOW_NOTES), live)
    args = (backup, "--objects-dir", objects_dir, "--data-dir", data_dir, "--overwrite", "--prune-extra")

    # Not a terminal, no --yes: refused after showing the difference.
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    code = _cli(*args)
    out = capsys.readouterr().out
    assert code == 1
    assert "LOOSENS" in out and "--yes" in out
    assert json.loads((data_dir / "permissions" / "policy.json").read_text()) == live

    code = _cli(*args, "--json")
    payload = json.loads(capsys.readouterr().out)
    assert code == 1 and payload["ok"] is False and payload["policy_diff"]["loosens"] is True

    code = _cli(*args, "--yes")
    capsys.readouterr()
    assert code == 0
    assert json.loads((data_dir / "permissions" / "policy.json").read_text())["rules"] == [ALLOW_NOTES]


def test_cli_overwrite_asks_on_a_terminal(tmp_path, capsys, monkeypatch):
    live = _policy(ALLOW_NOTES, DENY_NOTES_DELETE)
    backup, objects_dir, data_dir = _cli_backup_with_policy(tmp_path, _policy(ALLOW_NOTES), live)
    args = (backup, "--objects-dir", objects_dir, "--data-dir", data_dir, "--overwrite")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)

    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    assert _cli(*args) == 1
    assert json.loads((data_dir / "permissions" / "policy.json").read_text()) == live

    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    assert _cli(*args) == 0
    capsys.readouterr()
    assert json.loads((data_dir / "permissions" / "policy.json").read_text())["rules"] == [ALLOW_NOTES]


def test_cli_overwrite_refuses_when_the_difference_cannot_be_computed(tmp_path, capsys):
    backup, objects_dir, data_dir = _cli_backup_with_policy(
        tmp_path, _policy(ALLOW_NOTES), _policy(ALLOW_NOTES))
    (data_dir / "permissions" / "policy.json").write_text("{broken")

    code = _cli(backup, "--objects-dir", objects_dir, "--data-dir", data_dir, "--overwrite", "--yes")

    assert code == 1
    assert "cannot be computed" in capsys.readouterr().out
    assert (data_dir / "permissions" / "policy.json").read_text() == "{broken"


def test_cli_overwrite_without_a_policy_change_asks_nothing(tmp_path, capsys, monkeypatch):
    same = _policy(ALLOW_NOTES)
    backup, objects_dir, data_dir = _cli_backup_with_policy(tmp_path, same, same)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)

    assert _cli(backup, "--objects-dir", objects_dir, "--data-dir", data_dir, "--overwrite") == 0
