"""The follower, hardened after review (object_replication, replication plan
phase 4). Same two in-process boxes as tests/test_replication_follower.py.

  * a box that already holds rows is not made a follower unless the operator
    says its rows may be replaced;
  * nothing the primary sends makes a pull raise: every failure is a saved
    state with a backoff;
  * a page is refused on its shape before it is parsed;
  * the follower's records reach the disk before its position does;
  * the transport ignores proxy settings and has one deadline per request;
  * a key file owned by someone else is refused;
  * a create entry cannot overwrite a row;
  * the schema is compared on every pull;
  * device tokens stop working on a follower that has stopped or gone stale.
"""

from __future__ import annotations

import json

import object_ops_log
import object_records
import object_replication as replication
import object_replication_journal as journal
from test_replication_follower import (  # noqa: F401 - boxes is a fixture
    boxes,
    follower_state,
    pull,
    write_note,
)


def _rows(box, collection="notes"):
    with box.active():
        return object_records._read_collection_records(collection, base_dir=box.data)


# --- a box that already holds rows -------------------------------------------------------------


def _write_before_following(follower, record_id):
    """Rows written while the box ran without replication (so its journal is
    empty), before it was pointed at a primary."""
    env = dict(follower.env)
    follower.env.update({replication.FOLLOWER_OF_ENV: None, journal.ENABLE_ENV: "false"})
    journal.forget()
    try:
        write_note(follower, record_id, "precious")
    finally:
        follower.env = env
        journal.forget()


def test_a_box_with_rows_is_not_made_a_follower(boxes):
    primary, follower = boxes
    write_note(primary, "n1")
    _write_before_following(follower, "mine")
    result = pull(primary, follower)
    assert result["state"] == "misconfigured" and not result["reseeded"]
    assert [row["id"] for row in _rows(follower)] == ["mine"]
    error = follower_state(follower)["last_error"]
    assert "notes" in error and replication.REPLACE_LOCAL_DATA_ENV in error
    assert journal.read_state(follower.data) in (None, {}) or \
        journal.read_state(follower.data)["role"] != journal.ROLE_FOLLOWER
    events = object_ops_log.read_events(kind=object_ops_log.REPLICATION, base_dir=follower.data,
                                        event="follower_refused_local_data")
    assert len(events) == 1
    # Asked again: still refused, one ops line for the one refusal.
    assert pull(primary, follower)["state"] == "misconfigured"
    assert len(object_ops_log.read_events(kind=object_ops_log.REPLICATION,
                                          base_dir=follower.data,
                                          event="follower_refused_local_data")) == 1


def test_the_operator_can_let_the_rows_be_replaced(boxes):
    primary, follower = boxes
    write_note(primary, "n1")
    _write_before_following(follower, "mine")
    follower.env[replication.REPLACE_LOCAL_DATA_ENV] = "1"
    result = pull(primary, follower)
    assert result["state"] == "ok" and result["reseeded"]
    assert [row["id"] for row in _rows(follower)] == ["n1"]
    assert journal.read_state(follower.data)["role"] == journal.ROLE_FOLLOWER
    # Once a follower, its own (replicated) rows are no reason to refuse.
    del follower.env[replication.REPLACE_LOCAL_DATA_ENV]
    write_note(primary, "n2")
    assert pull(primary, follower)["state"] == "ok"
