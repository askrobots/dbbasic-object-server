"""A parsed permission policy is served only while its file still has the stat it was read under.

load_policy parsed policy.json and rebuilt every rule on each call (about
1 ms with 246 rules, one to three calls per request). It now keeps the
parsed policy. Every permission decision is made from it, so the other side
of the trade is absolute: whoever changes the policy (the API in another
worker, the package installer, the daemon, an operator's editor, a restore),
and however little the change shows in size or mtime, the very next call --
and the very next request -- must decide from what is on disk. When in doubt
the file is read. The oracle is a fresh parse.
"""

import json
import os
import random
import threading
import time
from pathlib import Path

import pytest

import object_packages
import object_permission_store
import object_permissions
import object_server
from test_object_server import TEST_ADMIN_TOKEN, enable_admin_token, request, write_records


def settle() -> None:
    """Wait until a policy read now may be kept (_POLICY_CACHE_RACY_NS)."""
    time.sleep(object_permission_store._POLICY_CACHE_RACY_NS / 1e9 + 0.03)


def rule(principal: str, collection: str, *actions: str, effect: str = "allow") -> dict:
    return {"effect": effect, "principal": principal, "actions": list(actions or ("read",)),
            "collection": collection, "reason": "test"}


def policy_text(*rules: dict) -> str:
    return json.dumps({"access_mode": "role_based", "rules": list(rules)}, indent=2, sort_keys=True) + "\n"


def policy_file(data_dir: Path) -> Path:
    return data_dir / "permissions" / "policy.json"


def write_policy(data_dir: Path, *rules: dict) -> Path:
    path = policy_file(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(policy_text(*rules))
    return path


def collections(data_dir) -> list[str]:
    return [r.collection for r in object_permission_store.load_policy(data_dir).rules]


def fresh(data_dir: Path) -> object_permissions.PermissionPolicy:
    """What an uncached read returns."""
    return object_permissions.policy_from_dict(json.loads(policy_file(data_dir).read_text()))


@pytest.fixture
def parses(monkeypatch):
    calls = []
    real = object_permissions.policy_from_dict

    def counting(payload):
        calls.append(1)
        return real(payload)

    monkeypatch.setattr(object_permission_store.object_permissions, "policy_from_dict", counting)
    return calls


@pytest.fixture
def data_dir(tmp_path):
    data_dir = tmp_path / "data"
    write_policy(data_dir, rule("registered", "notes"))
    return data_dir


# --- the store ---------------------------------------------------------------------------------


def test_a_settled_policy_is_parsed_once(data_dir, parses):
    settle()
    first = object_permission_store.load_policy(data_dir)
    assert first == fresh(data_dir)
    for base in (data_dir, str(data_dir), data_dir):
        assert object_permission_store.load_policy(base) is first
    assert len(parses) == 2  # the load, and the oracle's own parse


def test_a_same_size_edit_in_the_same_instant_is_seen(data_dir):
    """The dangerous edit: an operator swaps one word for another of the
    same length ("allow" for "deny " would do it), twice within a tick. A
    policy read inside that window must not be kept."""
    settle()
    assert collections(data_dir) == ["notes"]
    path = policy_file(data_dir)
    text = path.read_text()
    path.write_text(text.replace('"notes"', '"tasks"'))
    assert collections(data_dir) == ["tasks"]
    path.write_text(text.replace('"notes"', '"deals"'))
    assert collections(data_dir) == ["deals"]
    path.write_text(text)
    assert collections(data_dir) == ["notes"]


def test_a_policy_read_moments_after_it_was_written_is_not_kept(data_dir, parses):
    settle()
    collections(data_dir)
    write_policy(data_dir, rule("registered", "notes"), rule("registered", "tasks"))
    before = len(parses)
    collections(data_dir)
    collections(data_dir)
    assert len(parses) == before + 2, "inside the racy window every load reads the file"
    settle()
    collections(data_dir)
    collections(data_dir)
    assert len(parses) == before + 3, "once the file has settled one parse is kept"


def test_a_policy_saved_through_the_store_is_seen(data_dir):
    """save_policy replaces the file: what the API and the installer do."""
    settle()
    assert collections(data_dir) == ["notes"]
    object_permission_store.replace_policy(json.loads(policy_text(rule("registered", "tasks"))), data_dir)
    assert collections(data_dir) == ["tasks"]
    assert collections(str(data_dir)) == ["tasks"]
    object_permission_store.replace_policy(json.loads(policy_text()), str(data_dir))
    assert collections(data_dir) == []


def test_an_atomic_replace_that_keeps_size_and_mtime_is_seen(data_dir):
    """A restore: a different file with the old size and the old mtime.
    Only inode and ctime give it away."""
    settle()
    path = policy_file(data_dir)
    before = os.stat(path)
    assert collections(data_dir) == ["notes"]
    replacement = path.with_name("policy.json.restored")
    replacement.write_text(path.read_text().replace('"notes"', '"tasks"'))
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.replace(replacement, path)
    after = os.stat(path)
    assert (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns, before.st_size)
    assert collections(data_dir) == ["tasks"]


def test_an_in_place_edit_whose_mtime_is_set_back_is_seen(data_dir):
    settle()
    path = policy_file(data_dir)
    before = os.stat(path)
    assert collections(data_dir) == ["notes"]
    path.write_text(path.read_text().replace('"notes"', '"tasks"'))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert os.stat(path).st_mtime_ns == before.st_mtime_ns
    assert collections(data_dir) == ["tasks"]


def test_a_removed_policy_file_means_the_default_at_once_and_a_new_one_is_seen(data_dir):
    """The default policy has no rules: with enforcement on, nothing is
    allowed. Serving the old rules after the file is gone would be the
    opposite of failing closed."""
    settle()
    assert collections(data_dir) == ["notes"]
    policy_file(data_dir).unlink()
    assert object_permission_store.load_policy(data_dir) is object_permission_store.DEFAULT_POLICY
    assert object_permission_store.load_policy(data_dir) is object_permission_store.DEFAULT_POLICY
    write_policy(data_dir, rule("registered", "tasks"))
    assert collections(data_dir) == ["tasks"]


def test_a_policy_file_that_stops_parsing_raises_every_time_and_recovers(data_dir):
    """Never an older policy in place of one that cannot be read, and never
    a remembered error once the file is fixed."""
    settle()
    assert collections(data_dir) == ["notes"]
    path = policy_file(data_dir)
    path.write_text("{ not json")
    settle()
    for _ in range(3):
        with pytest.raises(ValueError, match="invalid JSON"):
            object_permission_store.load_policy(data_dir)
    path.write_text(json.dumps({"access_mode": "no-such-mode"}))
    for _ in range(2):
        with pytest.raises(ValueError, match="access_mode"):
            object_permission_store.load_policy(data_dir)
    write_policy(data_dir, rule("registered", "tasks"))
    assert collections(data_dir) == ["tasks"]


def test_a_policy_file_replaced_by_a_link_out_of_the_directory_is_refused(data_dir, tmp_path):
    settle()
    assert collections(data_dir) == ["notes"]
    outside = tmp_path / "outside.json"
    outside.write_text(policy_text(rule("public", "notes", "read", "create", "update", "delete")))
    policy_file(data_dir).unlink()
    os.symlink(outside, policy_file(data_dir))
    for _ in range(2):
        with pytest.raises(ValueError, match="escapes"):
            object_permission_store.load_policy(data_dir)


def test_a_linked_policy_file_is_read_every_time(data_dir, parses):
    target = data_dir / "permissions" / "policy.shared"
    target.write_text(policy_text(rule("registered", "notes")))
    policy_file(data_dir).unlink()
    os.symlink(target, policy_file(data_dir))
    settle()
    assert collections(data_dir) == ["notes"]
    assert collections(data_dir) == ["notes"]
    assert len(parses) == 2
    target.write_text(policy_text(rule("registered", "tasks")))
    assert collections(data_dir) == ["tasks"]


def test_a_relative_data_directory_follows_the_working_directory(tmp_path, monkeypatch):
    write_policy(tmp_path / "a" / "data", rule("registered", "in_a"))
    write_policy(tmp_path / "b" / "data", rule("registered", "in_b"))
    settle()
    monkeypatch.chdir(tmp_path / "a")
    assert collections("data") == ["in_a"]
    assert collections("data") == ["in_a"]
    monkeypatch.chdir(tmp_path / "b")
    assert collections("data") == ["in_b"]


def test_installing_a_package_that_ships_rules_is_seen(data_dir, tmp_path):
    settle()
    assert collections(data_dir) == ["notes"]
    package_dir = tmp_path / "packages" / "app-pallets"
    (package_dir / "schemas").mkdir(parents=True)
    (package_dir / "permissions").mkdir()
    (package_dir / object_packages.MANIFEST_FILE).write_text(json.dumps({
        "id": "app-pallets", "name": "Pallets", "version": "0.1.0",
        "schemas": [{"collection": "pallets", "path": "schemas/pallets.json"}],
        "permissions": [{"path": "permissions/rules.json"}],
    }))
    (package_dir / "schemas" / "pallets.json").write_text(json.dumps({"fields": [{"name": "id"}]}))
    (package_dir / "permissions" / "rules.json").write_text(json.dumps({"rules": [rule("registered", "pallets")]}))
    object_packages.install_package(
        "app-pallets", root=tmp_path / "packages", base_dir=data_dir, object_roots=[tmp_path / "objects"]
    )
    assert "pallets" in collections(data_dir)
    assert object_permission_store.load_policy(data_dir) == fresh(data_dir)


def test_the_shared_policy_is_not_changed_by_being_used(data_dir):
    """Callers get the cached object itself. Checks, serialising and the
    package installer's merge must leave it exactly as parsed."""
    write_policy(data_dir, {**rule("registered", "notes"), "row_filter": {"owner_id": "$user_id"}},
                 rule("role:sales", "deals", "read", "update"))
    settle()
    policy = object_permission_store.load_policy(data_dir)
    snapshot = json.dumps(object_permissions.policy_to_dict(policy), sort_keys=True)
    subject = object_permissions.PermissionSubject(user_id="7", roles=("sales",))
    for action in ("read", "update", "delete"):
        for collection in ("notes", "deals", "other"):
            object_permissions.check_permission(
                subject, action, policy=policy, collection=collection, record={"owner_id": "7"}
            )
    object_permissions.policy_to_dict(policy)
    assert object_permission_store.load_policy(data_dir) is policy
    assert json.dumps(object_permissions.policy_to_dict(policy), sort_keys=True) == snapshot
    assert policy == fresh(data_dir)


def test_a_random_run_of_edits_never_disagrees_with_a_fresh_parse(tmp_path):
    rng = random.Random(20261128)
    data_dir = tmp_path / "data"
    names = ["notes", "tasks", "deals", "leads", "items"]
    path = write_policy(data_dir, rule("registered", "notes"))
    for step in range(150):
        rules = [rule(rng.choice(["registered", "public"]), name, effect=rng.choice(["allow", "deny "]).strip())
                 for name in rng.sample(names, rng.randrange(0, 4))]
        move = rng.random()
        if move < 0.40:
            path.write_text(policy_text(*rules))
        elif move < 0.70:
            object_permission_store.replace_policy(json.loads(policy_text(*rules)), data_dir)
        elif move < 0.80:
            stamp = os.stat(path)
            path.write_text(policy_text(*rules))
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        if rng.random() < 0.12:
            settle()
        base = data_dir if rng.random() < 0.5 else str(data_dir)
        assert object_permission_store.load_policy(base) == fresh(data_dir), f"step {step}"


def test_loading_from_several_threads_while_the_policy_is_replaced(data_dir):
    stop = threading.Event()
    problems: list[str] = []
    possible = (["notes"], ["notes", "tasks"])

    def reader() -> None:
        while not stop.is_set():
            try:
                seen = collections(data_dir)
            except Exception as exc:  # noqa: BLE001
                problems.append(repr(exc))
                return
            if seen not in possible:
                problems.append(f"impossible policy: {seen}")
                return

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for thread in threads:
        thread.start()
    both = json.loads(policy_text(rule("registered", "notes"), rule("registered", "tasks")))
    one = json.loads(policy_text(rule("registered", "notes")))
    for round_ in range(40):
        object_permission_store.replace_policy(both, data_dir)
        if round_ % 4 == 0:
            time.sleep(0.07)
        object_permission_store.replace_policy(one, data_dir)
    stop.set()
    for thread in threads:
        thread.join()
    assert problems == []
    assert collections(data_dir) == ["notes"]
    settle()
    assert collections(data_dir) == ["notes"]


# --- the next request ----------------------------------------------------------------------------


@pytest.fixture
def served(tmp_path, monkeypatch):
    """A data dir served with enforcement on, where user 7 may read contacts.

    Enforcement is forced on for a policy the readiness check would hold in
    shadow mode (no file, no allow rule): these tests are about which policy
    a request is decided from, and shadow mode allows everything."""
    data_dir = tmp_path / "data"
    write_records(data_dir, "contacts", "id\tname\towner_id\n1\tAlice\t7\n2\tBob\t8\n")
    write_policy(data_dir, rule("registered", "contacts", "read", "create"))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")
    enable_admin_token(monkeypatch)
    settle()
    return data_dir


def read_status() -> int:
    status, _, _ = request("/collections/contacts/records", headers=[("x-dbbasic-user-id", "7")])
    return status


def test_a_deny_written_by_hand_refuses_the_very_next_request(served):
    assert read_status() == 200
    assert read_status() == 200
    write_policy(served, rule("registered", "contacts", "read", effect="deny"),
                 rule("registered", "contacts", "read", "create"))
    assert read_status() == 403
    write_policy(served, rule("registered", "contacts", "read", "create"))
    assert read_status() == 200


def test_a_same_size_allow_to_deny_edit_refuses_the_very_next_request(served):
    """One word changed in place, file size unchanged, no settling."""
    assert read_status() == 200
    path = policy_file(served)
    allowed = path.read_text()
    denied = allowed.replace('"allow"', '"deny" ')
    assert len(denied) == len(allowed) and denied != allowed
    path.write_text(denied)
    assert read_status() == 403
    path.write_text(allowed)
    assert read_status() == 200
    path.write_text(denied)
    assert read_status() == 403


def test_a_policy_changed_through_the_api_decides_the_very_next_request(served):
    assert read_status() == 200
    admin = [("authorization", f"Bearer {TEST_ADMIN_TOKEN}")]
    status, _, payload = request("/permissions/policy", headers=admin)
    assert status == 200
    status, _, _ = request(
        "/permissions/policy", method="PUT", headers=admin,
        body=json.dumps({"policy": {"access_mode": "role_based", "rules": []}}).encode(),
    )
    assert status == 200
    assert read_status() == 403
    status, _, _ = request(
        "/permissions/policy", method="PUT", headers=admin, body=json.dumps({"policy": payload["policy"]}).encode(),
    )
    assert status == 200
    assert read_status() == 200


def test_a_removed_or_unreadable_policy_never_leaves_the_old_rules_in_force(served):
    assert read_status() == 200
    policy_file(served).unlink()
    assert read_status() == 403, "no policy file: the default has no rule that allows this"
    policy_file(served).write_text("{ not json")
    assert read_status() == 503, "a policy that cannot be read must fail the request, not allow it"
    write_policy(served, rule("registered", "contacts", "read", "create"))
    assert read_status() == 200
