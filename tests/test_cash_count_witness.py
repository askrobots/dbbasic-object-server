"""A named witness is a claim until that person confirms it.

`witnessed_by` used to be any text, so a closer could pocket cash, type a
colleague's name, and the books showed a witnessed shortage that wrongly
implicated the colleague. The accepted rule: the witness is a real active
user other than the counter; the count is recorded and its variance booked
at once, but it stays "named, not confirmed" -- assurance weak, a
second-attestor requirement unmet -- until the named user confirms the same
figure from their own sign-in (action_confirm_count).
"""

import json
import pathlib

import pytest

import object_access
import object_attention
import object_execution
import object_identity
import object_records
from test_cash_counts import (BANKING_OBJECTS, RUNTIME, TILL, add_user, book_cash, count,
                              counts, make_till, setup_env)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
MANIFEST = REPO_ROOT / "packages" / "app-banking" / "dbbasic-package.json"


def confirm(payload, *, user, roles=(), auth_method=None, method="POST"):
    identity = {"user_id": user, "roles": list(roles)}
    if auth_method:
        identity["auth_method"] = auth_method
    return object_execution.execute_object(
        RUNTIME,
        object_execution.ObjectExecutionRequest(
            "action_confirm_count", method=method,
            payload={"_identity": identity, **payload}),
        roots=[BANKING_OBJECTS]).result


@pytest.fixture
def box(tmp_path, monkeypatch):
    data_dir = setup_env(tmp_path, monkeypatch)
    make_till(data_dir, requires_witness=True)
    book_cash(data_dir, 20000)
    add_user(data_dir, "dan", display_name="Dan Counter", email="dan@example.test")
    add_user(data_dir, "pat", display_name="Pat Witness")
    add_user(data_dir, "sam")
    return data_dir


def short_count(data_dir, witness="pat"):
    result = count({"value_account_id": TILL, "counted_minor": 19750,
                    "counted_on": "2026-07-31", "witnessed_by": witness})
    assert result["status"] == 200, result
    return result


def books(data_dir):
    return (object_records.read_collection_records("fin_journals", base_dir=data_dir),
            object_records.read_collection_records("fin_journal_lines", base_dir=data_dir))


# --- naming the witness ------------------------------------------------------

def test_unknown_or_inactive_witness_is_refused_alike(box):
    add_user(box, "lee", status="disabled")
    unknown = count({"value_account_id": TILL, "counted_minor": 19750, "witnessed_by": "nobody"})
    inactive = count({"value_account_id": TILL, "counted_minor": 19750, "witnessed_by": "lee"})
    by_name = count({"value_account_id": TILL, "counted_minor": 19750,
                     "witnessed_by": "Pat Witness"})       # a display name is not looked up
    assert unknown["status"] == inactive["status"] == by_name["status"] == 409
    # One answer: it does not say which users exist or what state they are in.
    assert unknown["error"] == inactive["error"] == by_name["error"]
    assert counts(box) == []
    assert books(box)[0] == [books(box)[0][0]]               # only the opening float


@pytest.mark.parametrize("named", ["dan", "Dan Counter", "dan counter", "DAN@example.test"])
def test_the_counter_cannot_name_themself_by_id_or_name(box, named):
    result = count({"value_account_id": TILL, "counted_minor": 19750, "witnessed_by": named})
    unknown = count({"value_account_id": TILL, "counted_minor": 19750, "witnessed_by": "nobody"})
    assert result["status"] == 409 and result["error"] == unknown["error"]
    assert counts(box) == []


def test_the_counters_own_name_is_refused_even_when_it_is_somebody_elses_id(box):
    # dan goes by "pat" on screen, and pat is also another user's id: typing
    # your own name is refused even when it resolves to somebody else.
    object_identity.set_user_status("dan", "active", display_name="pat", base_dir=box)
    result = count({"value_account_id": TILL, "counted_minor": 19750, "witnessed_by": "pat"})
    assert result["status"] == 409 and counts(box) == []


def test_a_user_from_another_identity_account_is_refused(box):
    add_user(box, "outsider", account_id="acct-other")
    result = object_execution.execute_object(
        RUNTIME,
        object_execution.ObjectExecutionRequest(
            "action_record_count", method="POST",
            payload={"_identity": {"user_id": "dan", "account_id": "acct-shop"},
                     "value_account_id": TILL, "counted_minor": 19750,
                     "witnessed_by": "outsider"}),
        roots=[BANKING_OBJECTS]).result
    assert result["status"] == 409 and counts(box) == []


def test_a_named_only_count_is_weak_and_the_requirement_unmet(box):
    result = short_count(box)
    assert result["assurance"] == "weak"
    assert result["witness"] == {"user_id": "pat", "status": "named",
                                 "second_attestor_required": True,
                                 "second_attestor_met": False}
    assert "has not confirmed" in result["witness_note"]
    # The count is recorded and the shortage booked at once all the same.
    row = counts(box)[0]
    assert row["witness_status"] == "named" and row["journal_id"] == result["journal"]["journal_id"]
    assert result["journal"]["posted"] is True


# --- confirming --------------------------------------------------------------

def test_the_counter_cannot_confirm_their_own_count(box):
    cid = short_count(box)["count_id"]
    refused = confirm({"count_id": cid, "counted_minor": 19750}, user="dan")
    assert refused["status"] == 403
    assert counts(box)[0]["witness_status"] == "named"


def test_a_third_user_cannot_confirm(box):
    cid = short_count(box)["count_id"]
    refused = confirm({"count_id": cid, "counted_minor": 19750}, user="sam")
    missing = confirm({"count_id": "no-such-count", "counted_minor": 19750}, user="sam")
    assert refused["status"] == 404 and refused == missing   # a stranger learns nothing
    assert counts(box)[0]["witness_status"] == "named"


def test_an_admin_cannot_confirm_on_the_witnesss_behalf(box):
    cid = short_count(box)["count_id"]
    as_admin = confirm({"count_id": cid, "counted_minor": 19750}, user="ops", roles=["admin"])
    assert as_admin["status"] == 404
    # The admin token is nobody's sign-in, even if a user called "admin" were named.
    token = confirm({"count_id": cid, "counted_minor": 19750}, user="pat",
                    roles=["admin"], auth_method="admin_token")
    assert token["status"] == 403
    assert counts(box)[0]["witness_status"] == "named"


def test_a_wrong_figure_does_not_confirm_and_is_recorded(box):
    cid = short_count(box)["count_id"]
    disputed = confirm({"count_id": cid, "counted_minor": 20000}, user="pat")
    assert disputed["status"] == 409 and disputed["witness_status"] == "disputed"
    assert disputed["assurance"] == "weak"
    assert "19750" not in json.dumps(disputed)               # the recorded figure is not told
    row = counts(box)[0]
    assert row["witness_status"] == "disputed"
    assert row["witness_stated_minor"] == "20000" and row["witness_answered_at"]
    # Once only: the right figure afterwards does not turn a dispute into a confirmation.
    again = confirm({"count_id": cid, "counted_minor": 19750}, user="pat")
    assert again["status"] == 409 and counts(box)[0]["witness_status"] == "disputed"


def test_the_named_witness_confirms_once_and_lifts_it_to_medium(box):
    cid = short_count(box)["count_id"]
    before = books(box)
    confirmed = confirm({"count_id": cid, "counted_minor": 19750}, user="pat")
    assert confirmed["status"] == 200
    assert confirmed["witness_status"] == "confirmed" and confirmed["assurance"] == "medium"
    row = counts(box)[0]
    assert row["witness_status"] == "confirmed" and row["witness_stated_minor"] == "19750"
    # The variance journal is exactly what it was: confirming books nothing.
    assert books(box) == before
    again = confirm({"count_id": cid, "counted_minor": 19750}, user="pat")
    assert again["status"] == 409
    assert books(box) == before


def test_the_witness_lists_what_waits_for_them_without_the_figure(box):
    cid = short_count(box)["count_id"]
    mine = confirm({}, user="pat", method="GET")
    assert mine["status"] == 200
    assert [c["count_id"] for c in mine["counts"]] == [cid]
    assert mine["counts"][0]["account_name"] == "Front Register"
    assert mine["counts"][0]["counted_by"] == "dan"
    assert "19750" not in json.dumps(mine) and "20000" not in json.dumps(mine)
    assert confirm({}, user="sam", method="GET")["counts"] == []
    confirm({"count_id": cid, "counted_minor": 19750}, user="pat")
    assert confirm({}, user="pat", method="GET")["counts"] == []


# --- the fields only the server writes ---------------------------------------

@pytest.mark.parametrize("field,value", [("witness_status", "confirmed"),
                                         ("witness_stated_minor", "19750"),
                                         ("witness_answered_at", "2026-07-31T00:00:00+00:00"),
                                         ("witnessed_by", "pat")])
def test_the_record_api_cannot_set_the_witness_fields(box, field, value):
    cid = short_count(box)["count_id"]
    with pytest.raises(object_records.InvalidRecordPayloadError):
        object_records.create_collection_record(
            "value_account_counts",
            {"value_account_id": TILL, "counted_on": "2026-07-31", "counted_minor": "1",
             "owner_id": "dan", field: value}, base_dir=box, actor="dan")
    with pytest.raises(object_records.InvalidRecordPayloadError):
        object_records.update_collection_record(
            "value_account_counts", cid, {field: value}, base_dir=box, actor="dan")
    assert counts(box)[0]["witness_status"] == "named"


# --- accounts with no witness ------------------------------------------------

def test_an_account_without_a_witness_requirement_counts_as_before(tmp_path, monkeypatch):
    data_dir = setup_env(tmp_path, monkeypatch)
    make_till(data_dir)
    book_cash(data_dir, 20000)
    result = count({"value_account_id": TILL, "counted_minor": 19750})
    assert result["status"] == 200 and result["assurance"] == "weak"
    assert "witness" not in result and "witness_note" not in result
    assert result["journal"]["posted"] is True
    row = counts(data_dir)[0]
    assert row["witnessed_by"] == "" and row["witness_status"] == ""


# --- the owner sees it -------------------------------------------------------

def test_the_owner_is_shown_counts_awaiting_and_disputed(box):
    declared = {e["id"]: e for e in json.loads(MANIFEST.read_text())["attention"]}

    def shown(attention_id, user):
        entry = declared[attention_id]
        declaration = {"collection": entry["collection"],
                       "where": object_attention.parse_where(entry["where"]), "detail": []}
        access = object_access.Access({"user_id": user}, base_dir=box)
        return object_attention.count(declaration, access, base_dir=box)["count"]

    first = short_count(box)["count_id"]
    book_cash(box, 100, jid="j-more", on="2026-07-01")
    short_count(box)
    assert shown("counts_awaiting_witness", "dan") == 2
    assert shown("counts_awaiting_witness", "sam") == 0     # not his counts
    confirm({"count_id": first, "counted_minor": 1}, user="pat")
    assert shown("counts_awaiting_witness", "dan") == 1
    assert shown("counts_witness_disputed", "dan") == 1
