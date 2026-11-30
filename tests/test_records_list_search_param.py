"""`GET /collections/<c>/records?search=ann` answers 400, and that is correct.

Every list-route query parameter other than `limit` / `offset` is a field
filter (`field=value`, `field.op=value`), so `search` is an unknown field. A
newcomer who guessed `search` was left with "Unknown filter field 'search'"
and no way to learn that text search is `GET /api/search?q=...`. The refusal
now says so. `q` and `sort` are reserved on this route and ignored: they must
not 400, and they must not pretend to search.
"""

import json

import object_server
from test_object_server import auth_headers, enable_admin_token, request, write_records


def stage(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    write_records(data_dir, "contacts", "id\tname\tstatus\nc1\tAda\thot\nc2\tBob\tcold\n")
    schema_file = data_dir / "schemas" / "contacts.json"
    schema_file.parent.mkdir(parents=True, exist_ok=True)
    schema_file.write_text(
        json.dumps({"fields": [{"name": "id"}, {"name": "name"}, {"name": "status"}]})
    )
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data_dir))
    enable_admin_token(monkeypatch)


def test_a_search_parameter_is_a_filter_error_that_says_where_search_is(tmp_path, monkeypatch):
    stage(tmp_path, monkeypatch)

    status, _, payload = request(
        "/collections/contacts/records", query_string="search=ada", headers=auth_headers())

    assert status == 400
    assert payload["code"] == "invalid_filter"
    assert payload["param"] == "search"
    for expected in ("field=value", "field.op=value", "name, status", "/api/search?q=",
                     "collections=contacts"):
        assert expected in payload["error"], payload["error"]


def test_q_and_sort_are_reserved_and_ignored_on_the_records_route(tmp_path, monkeypatch):
    stage(tmp_path, monkeypatch)

    status, _, payload = request(
        "/collections/contacts/records", query_string="q=ada&sort=name", headers=auth_headers())

    assert status == 200
    assert payload["total"] == 2  # not a search, and not an error


def test_a_field_filter_narrows_the_list(tmp_path, monkeypatch):
    stage(tmp_path, monkeypatch)

    status, _, payload = request(
        "/collections/contacts/records", query_string="name=Ada", headers=auth_headers())

    assert (status, [r["id"] for r in payload["records"]]) == (200, ["c1"])
