"""`?logs=true&tail=N` and `offset` on both log routes.

`GET /admin/objects/{id}?logs=true` and `GET /objects/{id}?logs=true` read
the same log through one handler. The Scroll client could not reach an
object's recent entries through either (the handler passed only `limit`,
capped at 1000, to an oldest-first reader). These hold the new parameters
on both route forms, keep the default answer exactly what current clients
get, and check that a new parameter opens nothing the route's own gate
(the admin token on one, the object's `logs` permission on the other) did
not already open.
"""

import asyncio
import gzip
import json

import pytest

import http_api_contract
import object_server

ADMIN_TOKEN = "unit-test-only-logs-tail-token"
ADMIN = {"authorization": f"Token {ADMIN_TOKEN}"}
HEADER = "entry_id\ttimestamp\tlevel\tmessage\n"
ROUTES = ["/admin/objects/basics_counter", "/objects/basics_counter"]


def call(path, query="", headers=None):
    sent = {}

    async def run():
        scope = {
            "type": "http",
            "method": "GET",
            "path": path,
            "query_string": query.encode(),
            "headers": [(b"accept", b"application/json")]
            + [(k.encode(), v.encode()) for k, v in (headers or {}).items()],
            "client": ("127.0.0.1", 12345),
        }

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                sent["status"] = message["status"]
            elif message["type"] == "http.response.body":
                sent["body"] = sent.get("body", b"") + message.get("body", b"")

        await object_server.app(scope, receive, send)

    asyncio.run(run())
    return sent["status"], json.loads(sent["body"])


def rows(start, stop):
    return "".join(f"e{i}\t2026-01-01T00:00:{i:02d}\tINFO\tm{i}\r\n" for i in range(start, stop))


@pytest.fixture
def box(tmp_path, monkeypatch):
    objects = tmp_path / "objects"
    data = tmp_path / "data"
    (objects / "basics").mkdir(parents=True)
    (objects / "basics" / "counter.py").write_text("def GET(request):\n    return {}\n")
    logs = data / "logs" / "basics_counter"
    logs.mkdir(parents=True)
    with gzip.open(logs / "log-20260101-000000.tsv.gz", "wt", newline="") as f:
        f.write(HEADER + rows(0, 5))
    (logs / "log.tsv").write_text(HEADER + rows(5, 8), newline="")
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data))
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)
    return data


def ids(payload):
    return [entry["entry_id"] for entry in payload["logs"]]


@pytest.mark.parametrize("route", ROUTES)
def test_tail_returns_the_newest_entries_across_rotation_on_both_routes(box, route):
    status, payload = call(route, "logs=true&tail=4", ADMIN)

    assert status == 200, payload
    assert payload == {
        "status": "ok",
        "object_id": "basics_counter",
        "logs": payload["logs"],
        "count": 4,
        "order": "oldest_first",
        "tail": 4,
        "offset": 0,
        "has_more": True,
        "next_offset": 4,
        "newest_entry_id": "e7",
        "newest_timestamp": "2026-01-01T00:00:07",
    }
    assert ids(payload) == ["e4", "e5", "e6", "e7"]
    assert set(payload) == http_api_contract.required_response_fields("logs_tail")
    assert payload["logs"][-1] == {
        "entry_id": "e7", "timestamp": "2026-01-01T00:00:07", "level": "INFO", "message": "m7",
    }


@pytest.mark.parametrize("route", ROUTES)
def test_tail_offset_pages_backwards_to_the_oldest_on_both_routes(box, route):
    status, page = call(route, "logs=true&tail=4&offset=4", ADMIN)
    _, beyond = call(route, "logs=true&tail=4&offset=8", ADMIN)

    assert status == 200
    assert ids(page) == ["e0", "e1", "e2", "e3"]
    assert page["has_more"] is False and page["next_offset"] is None
    assert ids(beyond) == [] and beyond["newest_entry_id"] == "e7"


@pytest.mark.parametrize("route", ROUTES)
def test_offset_now_reaches_the_oldest_first_reader_on_both_routes(box, route):
    """The reader always took offset; the route dropped it, so `limit` alone
    could never get past the first 1000 entries."""
    status, payload = call(route, "logs=true&limit=2&offset=1", ADMIN)

    assert status == 200
    assert payload == {
        "status": "ok",
        "object_id": "basics_counter",
        "logs": payload["logs"],
        "count": 2,
    }
    # Time order: the archive (e0..e4), then the active file (e5..e7).
    assert ids(payload) == ["e1", "e2"]


@pytest.mark.parametrize("route", ROUTES)
def test_the_default_answer_is_in_time_order_with_the_same_keys_on_both_routes(box, route):
    """No tail, no offset: the same keys as always, and the entries in time
    order -- the archive before the active file. It used to be storage
    order (e5, e6, e7, e0, ...), which after a rotation was neither the
    oldest nor the newest rows."""
    status, payload = call(route, "logs=true&limit=100", ADMIN)

    assert status == 200
    assert set(payload) == {"status", "object_id", "logs", "count"}
    assert ids(payload) == ["e0", "e1", "e2", "e3", "e4", "e5", "e6", "e7"]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    "query,error",
    [
        ("logs=true&tail=0", "Query parameter 'tail' must be at least 1"),
        ("logs=true&tail=1001", "Query parameter 'tail' must be at most 1000"),
        ("logs=true&tail=ten", "Query parameter 'tail' must be an integer"),
        ("logs=true&tail=5&offset=-1", "Query parameter 'offset' must be at least 0"),
        ("logs=true&tail=5&offset=x", "Query parameter 'offset' must be an integer"),
        ("logs=true&tail=5&offset=10000001", "Query parameter 'offset' must be at most 10000000"),
        ("logs=true&tail=5&limit=5", "Query parameters 'tail' and 'limit' cannot be combined"),
        ("logs=true&offset=-1", "Query parameter 'offset' must be at least 0"),
        ("logs=true&offset=10000001", "Query parameter 'offset' must be at most 10000000"),
    ],
)
def test_out_of_range_tail_and_offset_are_refused_on_both_routes(box, route, query, error):
    status, payload = call(route, query, ADMIN)

    assert status == 400
    assert payload == {"status": "error", "error": error}


@pytest.mark.parametrize("route", ROUTES)
def test_tail_on_a_missing_object_is_404_on_both_routes(box, route):
    status, payload = call(route.replace("basics_counter", "missing_object"), "logs=true&tail=5", ADMIN)

    assert status == 404
    assert payload == {"status": "error", "error": "Object source not found: missing_object"}


def test_tail_on_an_invalid_object_id_is_400(box):
    status, payload = call("/objects/bad.id", "logs=true&tail=5", ADMIN)

    assert status == 400
    assert payload["status"] == "error"


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("headers", [{}, {"authorization": "Token wrong-token"}])
def test_tail_is_refused_exactly_as_plain_logs_is_without_the_right_credentials(box, route, headers):
    plain = call(route, "logs=true", headers)
    tailed = call(route, "logs=true&tail=5&offset=1", headers)

    assert plain[0] in (401, 403, 404)
    assert tailed == plain
    assert "logs" not in tailed[1]


# A user object: its logs are the owner's (permission action `logs`), not
# the object's callers', and tail must not change who that is.

@pytest.fixture
def user_box(tmp_path, monkeypatch):
    objects = tmp_path / "objects"
    data = tmp_path / "data"
    (objects / "users" / "1").mkdir(parents=True)
    (objects / "users" / "1" / "book.py").write_text("def GET(request):\n    return {'ok': 1}\n")
    logs = data / "logs" / "u_1_book"
    logs.mkdir(parents=True)
    (logs / "log.tsv").write_text(HEADER + rows(0, 3), newline="")
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data))
    monkeypatch.setenv("DBBASIC_USER_CODE_ISOLATION", "unsafe-dev")
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")
    return data


def test_the_owner_reads_their_objects_tail(user_box):
    status, payload = call("/objects/u_1_book", "logs=true&tail=2", {"x-dbbasic-user-id": "1"})

    assert status == 200, payload
    assert ids(payload) == ["e1", "e2"]


@pytest.mark.parametrize("headers", [{"x-dbbasic-user-id": "2"}, {}])
def test_anyone_else_gets_for_tail_what_they_get_for_plain_logs(user_box, headers):
    plain = call("/objects/u_1_book", "logs=true", headers)
    tailed = call("/objects/u_1_book", "logs=true&tail=2", headers)

    assert plain[0] in (401, 403, 404)
    for answer in (plain, tailed):
        answer[1].pop("correlation_id", None)
    assert tailed == plain
    assert "logs" not in tailed[1]


def test_the_admin_route_ignores_a_user_header_without_the_token(user_box):
    plain = call("/admin/objects/u_1_book", "logs=true", {"x-dbbasic-user-id": "1"})
    tailed = call("/admin/objects/u_1_book", "logs=true&tail=2", {"x-dbbasic-user-id": "1"})

    assert plain[0] in (401, 403)
    assert tailed == plain
