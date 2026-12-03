"""A record's `_rev` says "this row changed" and nothing about what it holds.

Through the HTTP app with enforcement on. Before the fix the `_rev` a GET, a
list's `revs` and an update's answer carried was an unkeyed sha256 of the
whole stored row, hidden fields included, so a caller who could see every
other field of a row hashed each candidate value of a hidden one (a salary
band A/B/C) and compared: the rev answered which one it was. The rev is now
an HMAC under a key only the box holds (object_records.client_record_rev).
"""

import asyncio
import json
import os
import stat

import pytest

import object_backup
import object_records
from scripts.try_package import Sandbox, _asgi
from tests.test_field_visibility_leaks import OWN_ROWS, RECORDS, SUPPORT, _package

BANDS = ("A", "B", "C")


@pytest.fixture()
def box(tmp_path):
    with Sandbox(["tickets"], packages_dir=_package(tmp_path, [OWN_ROWS, SUPPORT])) as box:
        box.add_user("ann")
        box.add_user("sam", roles=["support"])
        yield box


def _ticket(box, band, title="same title"):
    status, body = box.call("ann", "POST", RECORDS, {"title": title, "salary_band": band})
    assert status == 201, body
    return body["record"]["id"]


def _stored(box, record_id):
    return object_records.get_collection_record("tickets", record_id, base_dir=box.data_dir)


def _guesses(box, record_id):
    """What the attacker computes: every field of the row as stored (they
    see all but the band), with each candidate band in turn, hashed the way
    the rev used to be."""
    row = _stored(box, record_id)
    return {band: object_records.compute_record_rev({**row, "salary_band": band}) for band in BANDS}


def _put(box, user, path, body, if_match=None):
    headers = box.headers(user) + ([("if-match", if_match)] if if_match is not None else [])
    status, raw = asyncio.run(_asgi(path, "PUT", "", json.dumps(body).encode(), headers))
    return status, json.loads(raw)


def _restart():
    """A new process: nothing cached in memory, only what is on disk."""
    object_records._REV_KEYS.clear()


# 1. the offline guess -----------------------------------------------------

def test_the_rev_a_get_gives_cannot_be_matched_by_guessing_a_hidden_field(box):
    record_id = _ticket(box, "B")
    status, body = box.call("sam", "GET", f"{RECORDS}/{record_id}")
    assert status == 200 and "salary_band" not in body["record"]
    assert body["_rev"] not in _guesses(box, record_id).values()


def test_the_revs_a_list_gives_cannot_be_matched_by_guessing_a_hidden_field(box):
    record_id = _ticket(box, "C")
    status, body = box.call("sam", "GET", RECORDS)
    assert status == 200
    assert body["revs"][record_id] not in _guesses(box, record_id).values()


def test_the_rev_an_update_answers_with_cannot_be_matched_either(box):
    record_id = _ticket(box, "A")
    status, body = box.call("ann", "PUT", f"{RECORDS}/{record_id}", {"title": "renamed"})
    assert status == 200, body
    assert body["_rev"] not in _guesses(box, record_id).values()


def test_an_unkeyed_fingerprint_is_not_accepted_as_if_match(box):
    """Or a guess could be tested by whether the write 409s. It is also what
    a client holding a rev from before the upgrade sees: one 409, then the
    re-read gives a rev that works."""
    record_id = _ticket(box, "A")
    path = f"{RECORDS}/{record_id}"
    unkeyed = object_records.compute_record_rev(_stored(box, record_id))
    status, body = _put(box, "ann", path, {"title": "x"}, if_match=unkeyed)
    assert (status, body["code"]) == (409, "conflict")
    assert _stored(box, record_id)["title"] == "same title"


# 2. rows and time ---------------------------------------------------------

def test_rows_with_identical_visible_content_do_not_say_whether_hidden_fields_match(box):
    same_a, also_a, b = _ticket(box, "A"), _ticket(box, "A"), _ticket(box, "B")
    status, body = box.call("sam", "GET", RECORDS)
    assert status == 200
    visible = {r["id"]: {k: v for k, v in r.items() if k != "id"} for r in body["records"]}
    assert visible[same_a] == visible[also_a] == visible[b]
    revs = body["revs"]
    # Every rev is its own: equal hidden content and unequal hidden content
    # look the same (different) from outside.
    assert len({revs[same_a], revs[also_a], revs[b]}) == 3


def test_a_hidden_field_change_is_a_change_to_the_row(box):
    """Deliberate: a rev ignoring hidden fields would let a partial update
    proceed over a change its writer never saw. What it reveals is "this row
    changed", which the 409 itself would say anyway."""
    record_id = _ticket(box, "A")
    path = f"{RECORDS}/{record_id}"
    held = box.call("ann", "GET", path)[1]["_rev"]
    assert box.call("admin", "PUT", path, {"salary_band": "B"})[0] == 200
    assert box.call("ann", "GET", path)[1]["_rev"] != held
    status, body = _put(box, "ann", path, {"title": "x"}, if_match=held)
    assert (status, body["code"]) == (409, "conflict")


# 3. If-Match keeps working -------------------------------------------------

def test_if_match_round_trips_from_a_get_a_list_and_an_update_answer(box):
    record_id = _ticket(box, "A")
    path = f"{RECORDS}/{record_id}"
    rev = box.call("ann", "GET", path)[1]["_rev"]
    assert box.call("ann", "GET", RECORDS)[1]["revs"][record_id] == rev

    status, body = _put(box, "ann", path, {"title": "one"}, if_match=rev)
    assert status == 200, body
    status, body = _put(box, "ann", path, {"title": "two"}, if_match=body["_rev"])
    assert status == 200, body
    # The body channel the MCP bridge uses, too.
    status, body = box.call("ann", "PUT", path, {"title": "three", "expected_rev": body["_rev"]})
    assert status == 200, body
    status, body = _put(box, "ann", path, {"title": "four"}, if_match=rev)
    assert (status, body["code"]) == (409, "conflict")
    assert _stored(box, record_id)["title"] == "three"


def test_a_held_rev_survives_a_restart(box):
    record_id = _ticket(box, "A")
    path = f"{RECORDS}/{record_id}"
    rev = box.call("ann", "GET", path)[1]["_rev"]
    _restart()
    assert box.call("ann", "GET", path)[1]["_rev"] == rev
    _restart()
    status, body = _put(box, "ann", path, {"title": "after restart"}, if_match=rev)
    assert status == 200, body


# 4. the key ---------------------------------------------------------------

def test_the_key_is_private_shared_by_workers_and_outside_every_backup(box):
    record_id = _ticket(box, "A")
    assert box.call("ann", "GET", f"{RECORDS}/{record_id}")[0] == 200  # first rev makes the key
    path = box.data_dir / object_records.REV_KEY_DIR / object_records.REV_KEY_FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    key = object_records._record_rev_key(box.data_dir)
    _restart()  # a second worker process reads the file, never makes its own
    assert object_records._record_rev_key(box.data_dir) == key
    assert [p.name for p in path.parent.iterdir()] == [object_records.REV_KEY_FILE]
    assert object_records.REV_KEY_DIR not in object_backup.RUNTIME_DATA_DIRS
    assert not any(f.startswith(object_records.REV_KEY_DIR + "/") for f in object_backup.RUNTIME_DATA_FILES)


def test_a_worker_that_loses_the_race_to_make_the_key_uses_the_winners(tmp_path, monkeypatch):
    """Two workers both find no key and both make one: the second link
    fails, and that worker reads the file the first one put in place."""
    winner = "ab" * 32
    real_link = os.link

    def link_after_another_worker(src, dst):
        with open(dst, "x") as other:  # the other worker got there first
            other.write(winner)
        return real_link(src, dst)

    monkeypatch.setattr(os, "link", link_after_another_worker)
    assert object_records._record_rev_key(tmp_path) == bytes.fromhex(winner)
    assert sorted(os.listdir(tmp_path / object_records.REV_KEY_DIR)) == [object_records.REV_KEY_FILE]


def test_a_damaged_key_refuses_rather_than_guessing(tmp_path):
    folder = tmp_path / object_records.REV_KEY_DIR
    folder.mkdir()
    (folder / object_records.REV_KEY_FILE).write_text("not a key")
    with pytest.raises(RuntimeError, match="damaged"):
        object_records.client_record_rev("tickets", {"id": "t1"}, base_dir=tmp_path)
