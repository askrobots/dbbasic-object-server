"""DBBASIC_DEVICE_NAME_OWNERSHIP=dns_names: the DNS app's dns_names collection
decides who may manage a device name and whether a device token still works.

Why it matters: first-issuer ownership lets any signed-in user claim a free
name, and a token outlives the name it was issued for. With the mode on, a
name is manageable only by the row's owner, a token stops working the moment
its row is deleted or reassigned, and every doubt (an unreadable collection)
refuses. The tests use their own small stand-in for the dns_names schema; only
the field names (`fqdn`, `owner_id`) are the DNS app's contract.
"""

import json

import pytest

import object_device_tokens
import object_identity
import object_ops_log
import object_records
import object_schemas
import object_server
from test_device_tokens import basic, bearer, box, issue, issued_token, probe  # noqa: F401 (box is a fixture)
from test_object_server import auth_headers, create_identity_session, raw_request

MODE = object_server.DEVICE_NAME_OWNERSHIP_ENV
NAME = "den.example.net"
REFUSAL = (404, b'{"status": "error", "error": "No such device name"}')


@pytest.fixture(autouse=True)
def _mode(box, monkeypatch):  # noqa: F811
    monkeypatch.setenv(MODE, "dns_names")
    object_server._DNS_NAMES_UNREADABLE_LOGGED.clear()
    object_schemas.replace_schema(
        "dns_names",
        {"fields": [{"name": "id"}, {"name": "fqdn", "type": "text"}, {"name": "owner_id", "type": "text"}],
         "unique": [{"fields": ["fqdn"]}]},
        base_dir=box,
    )
    for user in ("alice", "bob"):
        object_identity.create_user({"user_id": user}, base_dir=box)
    return box


def add_row(box, fqdn=NAME, owner=""):
    return object_records.create_collection_record("dns_names", {"fqdn": fqdn, "owner_id": owner}, base_dir=box)


def set_owner(box, row, owner):
    object_records.update_collection_record("dns_names", row["id"], {"owner_id": owner}, base_dir=box)


def user(name):
    return bearer(create_identity_session({"user_id": name})[0])


def raw(path, method="GET", name=None, headers=None):
    body = json.dumps({"name": name}).encode() if method == "POST" else b""
    status, _, payload = raw_request(
        path, method=method, body=body,
        headers=(headers if headers is not None else auth_headers()) + [("content-type", "application/json")],
    )
    return status, payload


def events(box, event):
    return object_ops_log.read_events(base_dir=box, limit=50, event=event)


# ---- management -----------------------------------------------------------

def test_the_owner_issues_lists_and_revokes_without_the_user_issue_setting(box):
    add_row(box, owner="alice")
    alice = user("alice")
    status, payload = issue(NAME, alice)
    assert status == 201 and payload["owner_user_id"] == "alice"
    listed = raw("/admin/device-tokens", headers=alice)
    assert listed[0] == 200 and NAME in listed[1].decode()
    assert raw(f"/admin/device-tokens/{NAME}", "DELETE", headers=alice)[0] == 200
    assert object_device_tokens.list_tokens(base_dir=box) == []


def test_every_other_case_is_one_identical_refusal_on_issue_and_revoke(box):
    add_row(box, "mine.example.net", owner="alice")
    add_row(box, "bobs.example.net", owner="bob")
    add_row(box, "free.example.net", owner="")
    issued_token("bobs.example.net")  # an active token exists for the revoke case
    alice = user("alice")
    cases = ["bobs.example.net", "free.example.net", "nowhere.example.net", "not a name", "x", "", "ünï.example"]
    issued = [raw("/admin/device-tokens", "POST", name, alice) for name in cases]
    revoked = [raw(f"/admin/device-tokens/{name or '-'}", "DELETE", headers=alice) for name in cases]
    assert set(issued) == {REFUSAL}, issued
    assert set(revoked) == {REFUSAL}, revoked
    # the owner's own name with no token to revoke is the same bytes too
    assert raw("/admin/device-tokens/mine.example.net", "DELETE", headers=alice) == REFUSAL
    # nothing was issued to alice, and bob's token is untouched
    assert [t["name"] for t in object_device_tokens.list_tokens(base_dir=box)] == ["bobs.example.net"]


def test_a_user_lists_only_names_whose_row_they_own(box):
    add_row(box, "mine.example.net", owner="alice")
    add_row(box, "bobs.example.net", owner="bob")
    add_row(box, "free.example.net", owner="")
    for name in ("mine.example.net", "bobs.example.net", "free.example.net"):
        issued_token(name)
    status, payload = raw("/admin/device-tokens", headers=user("alice"))
    assert status == 200
    assert [t["name"] for t in json.loads(payload)["device_tokens"]] == ["mine.example.net"]


def test_the_admin_needs_the_row_to_issue_but_not_to_list_or_revoke(box):
    add_row(box, "bystander.example.net", owner="bob")  # a healthy, non-empty collection
    status, _, payload = object_server_issue_admin("nowhere.example.net")
    assert status == 404 and "dns_names" in payload["error"] and "Create it" in payload["error"]
    row = add_row(box, owner="")
    assert issue(NAME)[0] == 201  # admin may issue for an unassigned row
    object_records.delete_collection_record("dns_names", row["id"], base_dir=box)
    assert raw("/admin/device-tokens")[0] == 200
    assert raw(f"/admin/device-tokens/{NAME}", "DELETE")[0] == 200  # cleanup stays possible
    # a malformed name is still the admin's 400, with its reason
    assert issue("x")[0] == 400


def object_server_issue_admin(name):
    from test_object_server import request
    return request(
        "/admin/device-tokens", method="POST", body=json.dumps({"name": name}).encode(),
        headers=auth_headers() + [("content-type", "application/json")],
    )


def test_a_user_cannot_issue_without_the_row_even_with_the_old_setting_on(box, monkeypatch):
    monkeypatch.setenv(object_server.DEVICE_TOKENS_USER_ISSUE_ENV, "true")
    add_row(box, "bystander.example.net", owner="bob")
    assert raw("/admin/device-tokens", "POST", "free.example.net", user("alice")) == REFUSAL


def test_the_per_user_cap_still_applies(box, monkeypatch):
    monkeypatch.setenv(object_server.DEVICE_TOKENS_PER_USER_ENV, "1")
    add_row(box, "one.example.net", owner="alice")
    add_row(box, "two.example.net", owner="alice")
    alice = user("alice")
    assert issue("one.example.net", alice)[0] == 201
    assert issue("one.example.net", alice)[0] == 201  # rotation
    assert issue("two.example.net", alice)[0] == 409


def test_names_are_compared_normalised(box):
    add_row(box, NAME, owner="alice")
    assert issue("  Den.Example.NET. ", user("alice"))[0] == 201


# ---- authentication --------------------------------------------------------

def test_deleting_the_row_ends_the_token_and_marks_it_revoked(box):
    row = add_row(box, owner="alice")
    token = issue(NAME, user("alice"))[1]["token"]
    assert probe(bearer(token))[0] == 200
    object_records.delete_collection_record("dns_names", row["id"], base_dir=box)
    status, _, payload = probe(bearer(token))
    assert status == 401 and payload["code"] == "device_token_invalid"
    assert [r.active for r in object_device_tokens.read_rows(base_dir=box)] == [False]
    revoked = events(box, "device_token_revoked")
    assert [e["label"].split()[0] for e in revoked] == ["reason=dns_names_row_gone"]
    assert events(box, "device_token_refused")  # counted like a revoked token
    # even a row that comes back does not revive it
    add_row(box, owner="alice")
    assert probe(bearer(token))[0] == 401


def test_changing_the_owner_ends_a_user_issued_token_only(box):
    row = add_row(box, owner="alice")
    users_token = issue(NAME, user("alice"))[1]["token"]
    assert probe(basic(users_token))[0] == 200
    set_owner(box, row, "bob")
    assert probe(basic(users_token))[0] == 401
    assert [e["label"].split()[0] for e in events(box, "device_token_revoked")] == [
        "reason=dns_names_owner_changed"]
    assert not object_device_tokens.read_rows(base_dir=box)[0].active


def test_an_unassigned_row_ends_a_user_issued_token(box):
    row = add_row(box, owner="alice")
    token = issue(NAME, user("alice"))[1]["token"]
    set_owner(box, row, "")
    assert probe(bearer(token))[0] == 401


def test_an_admin_issued_token_survives_the_owner_being_assigned_and_changed(box):
    row = add_row(box, owner="")
    token = issue(NAME)[1]["token"]
    assert probe(bearer(token))[0] == 200
    set_owner(box, row, "alice")
    assert probe(bearer(token))[0] == 200
    set_owner(box, row, "bob")
    assert probe(bearer(token))[0] == 200
    assert object_device_tokens.read_rows(base_dir=box)[0].active


def test_a_token_a_user_issues_for_a_name_the_admin_first_issued_still_follows_the_owner(box):
    # First-issuer inheritance must not hand a user's token the admin's immunity.
    row = add_row(box, owner="")
    issue(NAME)
    set_owner(box, row, "alice")
    token = issue(NAME, user("alice"))[1]["token"]
    assert object_device_tokens.read_rows(base_dir=box)[-1].owner_user_id == "alice"
    set_owner(box, row, "bob")
    assert probe(bearer(token))[0] == 401


def test_an_unreadable_dns_names_refuses_and_does_not_revoke(box, monkeypatch):
    add_row(box, owner="alice")
    token = issue(NAME, user("alice"))[1]["token"]

    def broken(*args, **kwargs):
        raise OSError("disk on fire /secret/path")

    with monkeypatch.context() as broken_read:
        broken_read.setattr(object_records, "read_collection_records_where", broken)
        status, _, payload = probe(bearer(token))
    assert status == 503 and "device_token_invalid" not in json.dumps(payload)
    assert object_device_tokens.read_rows(base_dir=box)[0].active  # not marked revoked
    unreadable = events(box, "dns_names_unreadable")
    assert unreadable and "secret" not in json.dumps(unreadable)
    assert probe(bearer(token))[0] == 200  # healthy again: the token still works


def test_a_missing_collection_refuses_everything_and_revokes_nothing(box):
    add_row(box, owner="alice")
    alice = user("alice")
    token = issue(NAME, alice)[1]["token"]
    import shutil
    shutil.rmtree(box / "collections" / "dns_names")
    (box / "schemas" / "dns_names.json").unlink()
    assert probe(bearer(token))[0] == 503
    assert object_device_tokens.read_rows(base_dir=box)[0].active
    for call in (
        lambda: raw("/admin/device-tokens", "POST", NAME, alice),
        lambda: raw(f"/admin/device-tokens/{NAME}", "DELETE", headers=alice),
        lambda: raw("/admin/device-tokens", headers=alice),
    ):
        assert call()[0] == 503
    assert object_device_tokens.read_rows(base_dir=box)[0].active


def test_the_entry_check_costs_one_dns_names_lookup_per_request(box, monkeypatch):
    add_row(box, owner="alice")
    token = issue(NAME, user("alice"))[1]["token"]
    real = object_records.read_collection_records_where
    calls = []
    monkeypatch.setattr(object_records, "read_collection_records_where",
                        lambda *a, **k: calls.append(a) or real(*a, **k))
    assert probe(bearer(token))[0] == 200
    assert len(calls) == 1 and calls[0][:3] == ("dns_names", "fqdn", NAME)


# ---- the sweep -------------------------------------------------------------

def test_the_sweep_revokes_orphans_and_changed_owners_and_is_idempotent(box, monkeypatch):
    monkeypatch.delenv(MODE)  # tokens issued the old way, before the mode
    for name, owner in (("kept.example.net", "alice"), ("moved.example.net", "alice"),
                        ("orphan.example.net", "alice"), ("admins.example.net", None),
                        ("adminorphan.example.net", None), ("k1.example.net", None),
                        ("k2.example.net", None), ("k3.example.net", None)):
        object_device_tokens.issue_token(name, owner, base_dir=box)
    monkeypatch.setenv(MODE, "dns_names")
    add_row(box, "kept.example.net", owner="alice")
    add_row(box, "moved.example.net", owner="bob")
    add_row(box, "admins.example.net", owner="bob")
    for kept in ("k1", "k2", "k3"):
        add_row(box, f"{kept}.example.net", owner="")
    assert object_server._sweep_device_tokens_for_dns_names() == 3
    active = {r.name for r in object_device_tokens.read_rows(base_dir=box) if r.active}
    assert active == {"kept.example.net", "admins.example.net", "k1.example.net", "k2.example.net",
                      "k3.example.net"}
    labels = sorted(e["label"].split()[0] for e in events(box, "device_token_revoked"))
    assert labels == ["reason=dns_names_owner_changed", "reason=dns_names_row_gone", "reason=dns_names_row_gone"]
    assert object_server._sweep_device_tokens_for_dns_names() == 0
    assert len(events(box, "device_token_revoked")) == 3


def test_the_sweep_runs_at_startup_and_revokes_nothing_when_dns_names_is_unreadable(box, monkeypatch):
    import asyncio
    monkeypatch.delenv(MODE)
    object_device_tokens.issue_token("orphan.example.net", "alice", base_dir=box)
    monkeypatch.setenv(MODE, "dns_names")
    monkeypatch.setenv(object_server.DEVICE_NAME_SWEEP_FORCE_ENV, "true")  # the breaker has its own tests
    add_row(box, "bystander.example.net", owner="bob")
    with monkeypatch.context() as broken_read:
        broken_read.setattr(object_records, "read_collection_records_where",
                            lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
        assert object_server._sweep_device_tokens_for_dns_names() == 0
    assert object_device_tokens.read_rows(base_dir=box)[0].active

    async def startup():
        sent = []
        messages = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])

        async def receive():
            return next(messages)

        async def send(message):
            sent.append(message["type"])

        await object_server._handle_lifespan(receive, send)
        return sent

    assert "lifespan.startup.complete" in asyncio.run(startup())
    assert not object_device_tokens.read_rows(base_dir=box)[0].active


def test_a_mode_value_nobody_understands_is_on_and_refuses_startup(monkeypatch):
    monkeypatch.setenv(MODE, "dsn_names")
    assert object_server._device_name_ownership_dns() is True
    assert "not understood" in object_server._device_name_ownership_setting_refusal()


# ---- mode off, and secrets -------------------------------------------------

def test_with_the_mode_off_first_issuer_and_no_dns_names_are_exactly_as_before(box, monkeypatch):
    monkeypatch.delenv(MODE)
    monkeypatch.setenv(object_server.DEVICE_TOKENS_USER_ISSUE_ENV, "true")
    token = issue("free.example.net", user("alice"))[1]["token"]  # no dns_names row at all
    assert probe(bearer(token))[0] == 200
    assert issue("free.example.net", user("bob"))[0] == 403
    assert object_server._sweep_device_tokens_for_dns_names() == 0


def test_no_raw_token_reaches_any_log_or_ops_event(box, capsys):
    row = add_row(box, owner="alice")
    token = issue(NAME, user("alice"))[1]["token"]
    probe(bearer(token))
    object_records.delete_collection_record("dns_names", row["id"], base_dir=box)
    probe(bearer(token))
    object_server._sweep_device_tokens_for_dns_names()
    seen = capsys.readouterr()
    assert token not in seen.out and token not in seen.err
    for path in box.rglob("*"):
        if path.is_file():
            assert token.encode() not in path.read_bytes(), path


# ---- review findings: a damaged dns_names is "unreadable", never "row gone" --

def records_file(box):
    return object_records.collection_records_file("dns_names", base_dir=box)


def active_names(box):
    return [r.name for r in object_device_tokens.read_rows(base_dir=box) if r.active]


def damage_missing_file(box):
    path = records_file(box)
    path.rename(str(path) + ".moved")


def damage_unbalanced_quote(box):
    path = records_file(box)
    lines = path.read_text().splitlines()
    path.write_text(lines[0] + '\n"broken\tline\n' + "\n".join(lines[1:]) + "\n")


def damage_header_without_fqdn(box):
    path = records_file(box)
    path.write_text(path.read_text().replace("fqdn", "hostname", 1))


def damage_header_without_owner_id(box):
    path = records_file(box)
    path.write_text(path.read_text().replace("owner_id", "owner", 1))


def damage_row_swallowed(box):
    # a line the parser folds away without a quote: row count != line count
    path = records_file(box)
    path.write_text(path.read_text() + "\n   \nstray line without tabs\n")


DAMAGE = [damage_missing_file, damage_unbalanced_quote, damage_header_without_fqdn]


@pytest.mark.parametrize("damage", DAMAGE)
def test_a_damaged_dns_names_never_revokes_in_the_sweep_or_on_a_request(box, damage):
    add_row(box, owner="")
    add_row(box, "other.example.net", owner="bob")
    token = issued_token(NAME)
    damage(box)
    assert object_server._sweep_device_tokens_for_dns_names() == 0
    assert probe(bearer(token))[0] == 503
    assert NAME in active_names(box)
    assert events(box, "device_token_revoked") == []


def test_a_lost_owner_column_revokes_nothing_and_grants_no_user(box):
    """No owner_id column reads as "nobody owns anything yet" (a fresh box
    looks exactly like that). So an admin-issued token still works, nothing
    is revoked by the sweep or a request, and no signed-in user may manage the
    name; a user-issued token is refused instead (see
    test_a_vanished_owner_column_never_revokes_a_users_token)."""
    add_row(box, owner="")
    add_row(box, "other.example.net", owner="bob")
    token = issued_token(NAME)
    damage_header_without_owner_id(box)
    assert object_server._sweep_device_tokens_for_dns_names() == 0
    assert probe(bearer(token))[0] == 200
    assert NAME in active_names(box)
    assert events(box, "device_token_revoked") == []
    assert raw("/admin/device-tokens", "POST", "other.example.net", user("bob")) == REFUSAL


def test_a_stray_line_in_dns_names_is_unreadable_not_row_gone(box):
    add_row(box, owner="")
    add_row(box, "other.example.net", owner="bob")
    token = issued_token(NAME)
    damage_row_swallowed(box)
    # the named row still reads fine; losing a different one must not look healthy
    row = object_records.read_collection_records_where("dns_names", "fqdn", NAME, base_dir=box)[0]
    object_records.delete_collection_record("dns_names", row["id"], base_dir=box)
    damage_row_swallowed(box)
    assert probe(bearer(token))[0] == 503
    assert NAME in active_names(box)


def test_the_sweep_holds_when_dns_names_is_empty_or_it_would_revoke_most_tokens(box, monkeypatch):
    monkeypatch.delenv(MODE)
    for name in ("a.example.net", "b.example.net", "c.example.net"):
        object_device_tokens.issue_token(name, "alice", base_dir=box)
    monkeypatch.setenv(MODE, "dns_names")
    add_row(box, "a.example.net", owner="alice")
    object_records.delete_collection_record(
        "dns_names", object_records.read_collection_records("dns_names", base_dir=box)[0]["id"], base_dir=box)
    # empty collection, healthy file: held
    assert object_server._sweep_device_tokens_for_dns_names() == 0
    assert len(active_names(box)) == 3
    add_row(box, "a.example.net", owner="alice")  # b and c would go: 2 of 3, more than half
    assert object_server._sweep_device_tokens_for_dns_names() == 0
    assert len(active_names(box)) == 3
    held = events(box, "device_token_sweep_held")
    assert len(held) == 2 and "would_revoke=2 active=3" in held[0]["label"] + held[1]["label"]
    monkeypatch.setenv(object_server.DEVICE_NAME_SWEEP_FORCE_ENV, "true")
    assert object_server._sweep_device_tokens_for_dns_names() == 2
    assert active_names(box) == ["a.example.net"]


def test_a_user_revoke_does_the_same_lookup_for_a_name_with_and_without_token_history(box, monkeypatch):
    add_row(box, "has.example.net", owner="bob")
    issued_token("has.example.net")
    alice = user("alice")
    seen = []
    real = object_records.read_collection_records_where
    monkeypatch.setattr(object_records, "read_collection_records_where",
                        lambda *a, **k: seen.append(a[2]) or real(*a, **k))
    for name in ("has.example.net", "never.example.net"):
        assert raw(f"/admin/device-tokens/{name}", "DELETE", headers=alice) == REFUSAL
    assert seen[0] == "has.example.net" and "never.example.net" in seen


def test_a_user_revoke_during_an_outage_answers_alike_for_every_name(box):
    add_row(box, "has.example.net", owner="bob")
    issued_token("has.example.net")
    alice = user("alice")
    path = records_file(box)
    path.rename(str(path) + ".x")
    answers = {raw(f"/admin/device-tokens/{n}", "DELETE", headers=alice)
               for n in ("has.example.net", "never.example.net")}
    assert len(answers) == 1 and answers.pop()[0] == 503


def test_a_user_never_sees_a_token_another_user_issued_before_the_name_moved(box):
    row = add_row(box, owner="bob")
    assert issue(NAME, user("bob"))[0] == 201
    set_owner(box, row, "alice")
    status, payload = raw("/admin/device-tokens", headers=user("alice"))
    assert status == 200 and b"bob" not in payload and json.loads(payload)["device_tokens"] == []


def test_a_token_is_tied_to_the_row_not_the_fqdn(box):
    row = add_row(box, owner="")
    token = issue(NAME)[1]["token"]
    assert object_device_tokens.read_rows(base_dir=box)[0].dns_row_id == row["id"]
    object_records.delete_collection_record("dns_names", row["id"], base_dir=box)
    add_row(box, "other.example.net", owner="bob")  # keep the collection non-empty and healthy
    add_row(box, owner="mallory")  # same fqdn, new row, new owner
    assert probe(bearer(token))[0] == 401
    assert [e["label"].split()[0] for e in events(box, "device_token_revoked")] == ["reason=dns_names_row_gone"]
    assert not object_device_tokens.read_rows(base_dir=box)[0].active


# ---- no owner_id column yet (reported by the DNS session, 2026-12-05) -----

def _drop_owner_column(box):
    """The records file only carries columns some row has used: rewrite it as
    one written before any row had an owner_id."""
    path = object_records.collection_records_file("dns_names", base_dir=box)
    lines = path.read_text(encoding="utf-8").split("\n")
    header = lines[0].split("\t")
    keep = [i for i, name in enumerate(header) if name != "owner_id"]
    path.write_text(
        "\n".join("\t".join(cells[i] for i in keep if i < len(cells)) if line else line
                  for line in lines for cells in [line.split("\t")]),
        encoding="utf-8",
    )
    assert "owner_id" not in object_records.stored_field_names("dns_names", base_dir=box)


def test_names_nobody_owns_yet_work_before_the_owner_column_exists(box):
    """A fresh box whose names are all admin-held has no owner_id column at
    all. That is not damage: the admin issues, and the device authenticates."""
    object_records.create_collection_record("dns_names", {"fqdn": NAME}, base_dir=box)
    if "owner_id" in object_records.stored_field_names("dns_names", base_dir=box):
        _drop_owner_column(box)
    status, payload = issue(NAME)
    assert status == 201, payload
    assert probe(bearer(payload["token"]))[0] == 200
    # a signed-in user still owns nothing
    assert raw("/admin/device-tokens", "POST", NAME, user("alice")) == REFUSAL
    assert object_device_tokens.list_tokens(base_dir=box)[0]["name"] == NAME


def test_a_vanished_owner_column_never_revokes_a_users_token(box):
    """A user-issued token means some row once had an owner, so the column
    disappearing is damage, not a change of owner: the device is refused
    (503) and the token is NOT revoked."""
    add_row(box, owner="alice")
    add_row(box, "bystander.example.net", owner="bob")
    status, payload = issue(NAME, user("alice"))
    assert status == 201, payload
    token = payload["token"]
    _drop_owner_column(box)
    assert probe(bearer(token))[0] == 503
    active = [r for r in object_device_tokens.read_rows(base_dir=box) if r.active]
    assert [r.name for r in active] == [NAME]
    assert events(box, "device_token_revoked") == []
