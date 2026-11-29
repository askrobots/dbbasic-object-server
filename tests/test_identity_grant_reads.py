"""Identity resolution reads one user's grant rows, fresh, without copying everyone's.

A signed-in request resolves its subject two to five times, and each time
read all of project_access, projects and record_shares -- copying every row
of every user -- to keep the three or four that belong to this one. It now
asks object_records.read_collection_records_where for just those rows.

That function is not a cache and not an index: it tests every row of the
current records snapshot on every call. So the claims here are (1) it
returns exactly what filtering the full read returns, and (2) a grant given
or taken away, by any writer, is in force on the very next resolution.
"""

import json
from pathlib import Path

import pytest

import object_collections
import object_permissions
import object_records
import object_server
from test_object_server import request, write_records


def full_then_filter(collection, field, value, data_dir):
    """The oracle: what callers did before."""
    return [
        record
        for record in object_records.read_collection_records(collection, base_dir=data_dir, roots=[])
        if record.get(field) == value
    ]


def where(collection, field, value, data_dir):
    return object_records.read_collection_records_where(collection, field, value, base_dir=data_dir, roots=[])


ACCESS = (
    "id\tproject_id\tuser_id\tpermission\n"
    "a1\tp1\tu7\tread\n"
    "a2\tp2\tu8\twrite\n"
    "a3\tp3\tu7\twrite\n"
    "a4\t\tu7\tread\n"
    "a5\tp1\tu7\tread\n"
    "a6\tp9\t\tread\n"
)
PROJECTS = "id\tname\towner_id\np1\tOne\tu8\np2\tTwo\tu7\np3\tThree\tu9\n\tNameless\tu7\np5\tFive\tu7\n"
SHARES = (
    "id\tcollection\trecord_id\tuser_id\tpermission\n"
    "s1\tnotes\tn1\tu7\tread\n"
    "s2\tnotes\tn2\tu7\twrite\n"
    "s3\ttasks\tt1\tu8\twrite\n"
    "s4\t\tn3\tu7\tread\n"
    "s5\tnotes\tn1\tu7\tread\n"
)


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    write_records(data_dir, "project_access", ACCESS)
    write_records(data_dir, "projects", PROJECTS)
    write_records(data_dir, "record_shares", SHARES)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")
    return data_dir


def resolved(user_id: str) -> object_permissions.PermissionSubject:
    subject = object_permissions.PermissionSubject(user_id=user_id)
    return object_server._with_shared_records(object_server._with_accessible_projects(subject))


def reference(user_id: str, data_dir: Path) -> object_permissions.PermissionSubject:
    """The resolution as it was written before, over full reads."""
    subject = object_permissions.PermissionSubject(user_id=user_id)

    def rows(collection):
        try:
            return object_records.read_collection_records(collection, base_dir=data_dir)
        except (LookupError, OSError, ValueError):
            return []

    access = [r for r in rows("project_access") if r.get("user_id") == user_id and r.get("project_id")]
    project_ids = [r["project_id"] for r in access]
    writable = [r["project_id"] for r in access if r.get("permission") == "write"]
    owned = [r["id"] for r in rows("projects") if r.get("owner_id") == user_id and r.get("id")]
    if project_ids or owned:
        subject = subject.with_projects(dict.fromkeys(project_ids), dict.fromkeys(owned), dict.fromkeys(writable))
    shared: dict[str, list[str]] = {}
    writable_shared: dict[str, list[str]] = {}
    for row in rows("record_shares"):
        if row.get("user_id") != user_id or not row.get("collection") or not row.get("record_id"):
            continue
        shared.setdefault(row["collection"], []).append(row["record_id"])
        if row.get("permission") == "write":
            writable_shared.setdefault(row["collection"], []).append(row["record_id"])
    if shared:
        subject = subject.with_shares(
            {k: list(dict.fromkeys(v)) for k, v in shared.items()},
            {k: list(dict.fromkeys(v)) for k, v in writable_shared.items()},
        )
    return subject


# --- the storage function ---------------------------------------------------------------------


@pytest.mark.parametrize("collection,field,value", [
    ("project_access", "user_id", "u7"),
    ("project_access", "user_id", "u8"),
    ("project_access", "user_id", "nobody"),
    ("project_access", "user_id", ""),
    ("project_access", "user_id", None),
    ("project_access", "permission", "write"),
    ("project_access", "no_such_field", "x"),
    ("project_access", "no_such_field", None),
    ("projects", "owner_id", "u7"),
    ("record_shares", "user_id", "u7"),
])
def test_where_returns_what_filtering_the_full_read_returns(data_dir, collection, field, value):
    assert where(collection, field, value, data_dir) == full_then_filter(collection, field, value, data_dir)


def test_where_keeps_file_order_and_hands_out_copies(data_dir):
    rows = where("project_access", "user_id", "u7", data_dir)
    assert [r["id"] for r in rows] == ["a1", "a3", "a4", "a5"]
    rows[0]["user_id"] = "tampered"
    rows[0]["project_id"] = "tampered"
    assert where("project_access", "user_id", "u7", data_dir) == full_then_filter(
        "project_access", "user_id", "u7", data_dir
    )
    assert [r["id"] for r in where("project_access", "user_id", "u7", data_dir)] == ["a1", "a3", "a4", "a5"]


def test_where_on_a_field_stored_in_the_extra_column_sees_the_surfaced_value(tmp_path):
    """A `store: extra` field is not a column: its value is inside the JSON
    `extra` cell and only exists on the surfaced copy."""
    data_dir = tmp_path / "data"
    (data_dir / "schemas").mkdir(parents=True)
    (data_dir / "schemas" / "grants.json").write_text(json.dumps({"fields": [
        {"name": "id"}, {"name": "user_id", "store": "extra"}, {"name": "extra"},
    ]}))
    write_records(data_dir, "grants", (
        "id\textra\tuser_id\n"
        'g1\t{"user_id": "u7"}\tstale-column\n'
        'g2\t{"user_id": "u8"}\tu7\n'
        "g3\t\tu7\n"
    ))
    assert [r["id"] for r in where("grants", "user_id", "u7", data_dir)] == ["g1"]
    assert where("grants", "user_id", "u7", data_dir) == full_then_filter("grants", "user_id", "u7", data_dir)
    assert where("grants", "user_id", "", data_dir) == full_then_filter("grants", "user_id", "", data_dir)
    assert where("grants", "id", "g2", data_dir) == full_then_filter("grants", "id", "g2", data_dir)


def test_where_raises_what_the_full_read_raises(tmp_path):
    data_dir = tmp_path / "data"
    with pytest.raises(object_collections.CollectionNotFoundError):
        where("nothing_here", "user_id", "u7", data_dir)
    with pytest.raises(object_collections.InvalidCollectionNameError):
        where("bad!name", "user_id", "u7", data_dir)
    (data_dir / "schemas").mkdir(parents=True)
    (data_dir / "schemas" / "empty_one.json").write_text(json.dumps({"fields": [{"name": "id"}]}))
    assert where("empty_one", "user_id", "u7", data_dir) == full_then_filter("empty_one", "user_id", "u7", data_dir) == []
    (data_dir / "schemas" / "broken.json").write_text("{ not json")
    write_records(data_dir, "broken", "id\tuser_id\nb1\tu7\n")
    with pytest.raises(ValueError):
        full_then_filter("broken", "user_id", "u7", data_dir)
    with pytest.raises(ValueError):
        where("broken", "user_id", "u7", data_dir)


def test_where_answers_from_the_field_index_and_still_matches_the_full_read(data_dir, monkeypatch):
    """The common case is answered from the cached entry's field index, not
    by testing every row; and the index can only make it cheaper."""
    tested = []
    real = object_records._build_field_buckets

    def counting(records, field):
        tested.append(field)
        return real(records, field)

    monkeypatch.setattr(object_records, "_build_field_buckets", counting)
    for value in ("u7", "u8", "u9", "nobody", ""):
        assert where("project_access", "user_id", value, data_dir) == full_then_filter(
            "project_access", "user_id", value, data_dir
        )
    assert tested == ["user_id"], "built once for this entry, then reused"
    path = data_dir / "collections" / "project_access" / "records.tsv"
    path.write_text(path.read_text() + "a8\tp7\tu7\tread\n")
    assert [r["id"] for r in where("project_access", "user_id", "u7", data_dir)] == ["a1", "a3", "a4", "a5", "a8"]
    assert tested == ["user_id", "user_id"], "a changed file is a new entry with a new index"


def test_where_without_an_index_tests_every_row(data_dir, monkeypatch):
    """Too large to cache, or a value that is not a string: no index, the
    same answer."""
    monkeypatch.setenv(object_records.RECORDS_CACHE_MAX_ROWS_ENV, "2")
    object_records._RECORDS_CACHE.clear()
    assert where("project_access", "user_id", "u7", data_dir) == full_then_filter(
        "project_access", "user_id", "u7", data_dir
    )
    monkeypatch.delenv(object_records.RECORDS_CACHE_MAX_ROWS_ENV)
    assert where("project_access", "user_id", 7, data_dir) == full_then_filter("project_access", "user_id", 7, data_dir) == []


def test_where_on_id_with_duplicate_ids_returns_every_row(tmp_path):
    """id_index is first-occurrence-wins; a hand-edited file with a repeated
    id must still return both rows."""
    data_dir = tmp_path / "data"
    write_records(data_dir, "dupes", "id\tuser_id\nd1\tu7\nd2\tu8\nd1\tu9\n\tu7\n")
    assert [r["user_id"] for r in where("dupes", "id", "d1", data_dir)] == ["u7", "u9"]
    assert where("dupes", "id", "", data_dir) == full_then_filter("dupes", "id", "", data_dir)
    assert where("dupes", "id", "d1", data_dir) == full_then_filter("dupes", "id", "d1", data_dir)


# --- the resolved subject ------------------------------------------------------------------------


@pytest.mark.parametrize("user_id", ["u7", "u8", "u9", "nobody", ""])
def test_the_resolved_subject_is_the_one_full_reads_gave(data_dir, user_id):
    assert resolved(user_id) == reference(user_id, data_dir)


def test_the_resolved_subject_names_exactly_this_users_grants(data_dir):
    subject = resolved("u7")
    assert list(subject.project_ids) == ["p1", "p3"]
    assert list(subject.writable_project_ids) == ["p3"]
    assert list(subject.owned_project_ids) == ["p2", "p5"]
    assert dict(subject.shared_records) == {"notes": ("n1", "n2")}
    assert dict(subject.writable_shared_records) == {"notes": ("n2",)}


def test_a_subject_with_no_grants_and_missing_collections_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path / "data"))
    subject = object_permissions.PermissionSubject(user_id="u7")
    assert object_server._with_shared_records(object_server._with_accessible_projects(subject)) is subject
    anonymous = object_permissions.PermissionSubject.anonymous()
    assert object_server._with_shared_records(object_server._with_accessible_projects(anonymous)) is anonymous


def test_resolution_does_not_copy_the_whole_of_any_grant_collection(data_dir, monkeypatch):
    """The cost this replaces. If resolution goes back to the full read,
    this fails."""
    def full_read(*args, **kwargs):
        raise AssertionError("identity resolution must not copy every row of a collection")

    monkeypatch.setattr(object_records, "read_collection_records", full_read)
    assert list(resolved("u7").project_ids) == ["p1", "p3"]


def test_a_grant_written_by_another_process_is_in_force_on_the_next_resolution(data_dir):
    assert "p4" not in resolved("u7").project_ids
    path = data_dir / "collections" / "project_access" / "records.tsv"
    with path.open("a") as handle:
        handle.write("a7\tp4\tu7\twrite\n")
    subject = resolved("u7")
    assert "p4" in subject.project_ids and "p4" in subject.writable_project_ids
    assert subject == reference("u7", data_dir)


def test_a_grant_removed_by_hand_is_gone_on_the_next_resolution(data_dir):
    """The direction that matters most: access taken away must be taken
    away at once, including by an edit that keeps the file the same size."""
    assert "p3" in resolved("u7").writable_project_ids
    path = data_dir / "collections" / "project_access" / "records.tsv"
    text = path.read_text()
    path.write_text(text.replace("a3\tp3\tu7\twrite\n", "a3\tp3\tu8\twrite\n"))  # same size
    subject = resolved("u7")
    assert "p3" not in subject.project_ids and "p3" not in subject.writable_project_ids
    assert "p3" in resolved("u8").project_ids
    path.write_text(text.replace("a1\tp1\tu7\tread\n", ""))
    assert list(resolved("u7").project_ids) == ["p3", "p1"]  # a5 still grants p1
    path.unlink()
    assert list(resolved("u7").project_ids) == []
    assert resolved("u7") == reference("u7", data_dir)


def test_grants_changed_through_the_record_api_are_in_force_on_the_next_resolution(data_dir):
    object_records.create_collection_record(
        "project_access", {"id": "a9", "project_id": "p8", "user_id": "u7", "permission": "read"}, base_dir=data_dir
    )
    assert "p8" in resolved("u7").project_ids
    object_records.update_collection_record("project_access", "a9", {"permission": "write"}, base_dir=data_dir)
    assert "p8" in resolved("u7").writable_project_ids
    object_records.delete_collection_record("project_access", "a9", base_dir=data_dir)
    assert "p8" not in resolved("u7").project_ids

    object_records.create_collection_record("projects", {"id": "p6", "name": "Six", "owner_id": "u7"}, base_dir=data_dir)
    assert "p6" in resolved("u7").owned_project_ids
    object_records.update_collection_record("projects", "p6", {"owner_id": "u8"}, base_dir=data_dir)
    assert "p6" not in resolved("u7").owned_project_ids and "p6" in resolved("u8").owned_project_ids

    object_records.create_collection_record(
        "record_shares", {"id": "s9", "collection": "tasks", "record_id": "t9", "user_id": "u7", "permission": "write"},
        base_dir=data_dir,
    )
    assert resolved("u7") == reference("u7", data_dir)
    assert "t9" in resolved("u7").shared_records["tasks"]
    object_records.delete_collection_record("record_shares", "s9", base_dir=data_dir)
    assert "tasks" not in resolved("u7").shared_records


def test_the_identity_endpoint_follows_a_grant_given_and_taken_away(data_dir):
    def project_ids():
        status, _, payload = request("/identity", headers=[("x-dbbasic-user-id", "u7")])
        assert status == 200
        return payload["subject"].get("project_ids", [])

    assert project_ids() == ["p1", "p3"]
    path = data_dir / "collections" / "project_access" / "records.tsv"
    original = path.read_text()
    path.write_text(original + "a7\tp4\tu7\tread\n")
    assert project_ids() == ["p1", "p3", "p4"]
    path.write_text(original)
    assert project_ids() == ["p1", "p3"]
