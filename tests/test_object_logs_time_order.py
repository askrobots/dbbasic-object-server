"""The default `?logs=true` read is in time order, oldest first.

It used to return storage order: log.tsv first, then the archives oldest to
newest. Once a log had rotated, `limit=N` was neither the oldest nor the
newest N rows, one damaged archive failed every read and the metadata
summary, and a row a writer had not finished came back as an entry with
null fields (ledger logs-1, logs-2, logs-3). These hold the new order, that
`limit` and `offset` mean the same slice of it, and that the damage a log
directory can hold costs a page its damaged rows at most, never the page.
"""

import asyncio
import gzip
import json

import pytest

import object_logs
import object_mcp
import object_metadata
import object_server

OBJECT = "basics_counter"
HEADER = "entry_id\ttimestamp\tlevel\tmessage\n"
ADMIN_TOKEN = "unit-test-only-logs-order-token"
ROUTES = ["/admin/objects/basics_counter", "/objects/basics_counter"]


def rows(start, stop, level="INFO"):
    return "".join(f"e{i}\tt{i:02d}\t{level}\tm{i}\r\n" for i in range(start, stop))


def log_dir(tmp_path):
    path = tmp_path / "data" / "logs" / OBJECT
    path.mkdir(parents=True, exist_ok=True)
    return path


def write_history(tmp_path):
    """e0..e2 (gz), e3..e5 (plain archive), e6..e8 (gz), e9..e11 active."""
    directory = log_dir(tmp_path)
    with gzip.open(directory / "log-20260101-000000.tsv.gz", "wt", newline="") as f:
        f.write(HEADER + rows(0, 3))
    (directory / "log-20260101-010000.tsv").write_text(HEADER + rows(3, 6), newline="")
    with gzip.open(directory / "log-20260101-020000.tsv.gz", "wt", newline="") as f:
        f.write(HEADER + rows(6, 9))
    (directory / "log.tsv").write_text(HEADER + rows(9, 12), newline="")
    return directory


def read(tmp_path, **kwargs):
    return object_logs.read_object_logs(OBJECT, base_dir=tmp_path / "data", **kwargs)


def ids(entries):
    return [entry["entry_id"] for entry in entries]


@pytest.fixture
def small_blocks(monkeypatch):
    monkeypatch.setattr(object_logs, "_TAIL_FIRST_BLOCK", 48)


def test_every_limit_and_offset_is_a_slice_of_the_time_ordered_history(tmp_path, small_blocks):
    write_history(tmp_path)
    history = [f"e{i}" for i in range(12)]

    assert ids(object_logs.get_object_logs(OBJECT, base_dir=tmp_path / "data")) == history
    for limit in range(1, 14):
        for offset in range(0, 14):
            page = read(tmp_path, limit=limit, offset=offset)
            assert ids(page.entries) == history[offset : offset + limit], (limit, offset)
            assert page.has_more is (offset + limit < 12), (limit, offset)


def test_a_first_page_opens_only_the_oldest_archive(tmp_path, monkeypatch):
    write_history(tmp_path)
    opened = []
    real_open = gzip.open

    def counting_open(path, *args, **kwargs):
        opened.append(str(path).rsplit("/", 1)[-1])
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(gzip, "open", counting_open)
    page = read(tmp_path, limit=2)

    assert ids(page.entries) == ["e0", "e1"]
    assert opened == ["log-20260101-000000.tsv.gz"]
    assert page.rotated_files_read == 1


def test_level_filters_before_offset_and_limit_count(tmp_path):
    (log_dir(tmp_path) / "log.tsv").write_text(
        HEADER + rows(0, 2) + rows(2, 3, "ERROR") + rows(3, 5) + rows(5, 7, "ERROR"), newline=""
    )

    assert ids(read(tmp_path, level="ERROR").entries) == ["e2", "e5", "e6"]
    assert ids(read(tmp_path, level="ERROR", limit=1, offset=1).entries) == ["e5"]


@pytest.mark.parametrize("damage", ["not-gzip", "truncated"])
def test_a_damaged_archive_is_skipped_and_named(tmp_path, damage):
    directory = write_history(tmp_path)
    broken = directory / "log-20260101-020000.tsv.gz"
    broken.write_bytes(b"not gzip" if damage == "not-gzip" else broken.read_bytes()[:-12])

    page = read(tmp_path)

    assert ids(page.entries) == [f"e{i}" for i in (0, 1, 2, 3, 4, 5, 9, 10, 11)]
    assert page.unreadable_files == ["log-20260101-020000.tsv.gz"]
    assert ids(object_logs.get_object_logs(OBJECT, base_dir=tmp_path / "data")) == ids(page.entries)


@pytest.mark.parametrize(
    "torn",
    ["e12\tt12\tIN", 'e12\tt12\tINFO\t"he said ', 'e12\tt12\tINFO\t"line one\n'],
    ids=["mid-field", "open-quote", "after-quoted-newline"],
)
def test_a_row_still_being_written_is_not_an_entry(tmp_path, small_blocks, torn):
    """It came back as `{"level": "IN", "message": null}`."""
    (log_dir(tmp_path) / "log.tsv").write_text(HEADER + rows(9, 12) + torn, newline="")

    entries = object_logs.get_object_logs(OBJECT, base_dir=tmp_path / "data")

    assert ids(entries) == ["e9", "e10", "e11"]
    assert all(None not in entry.values() for entry in entries)


def test_a_hand_edited_file_read_whole_still_leaves_out_an_unfinished_last_row(tmp_path):
    (log_dir(tmp_path) / "log.tsv").write_text(
        HEADER + rows(0, 2) + "e2\tonly-two\n" + rows(3, 4) + "e4\tt4\tIN", newline=""
    )

    entries = object_logs.get_object_logs(OBJECT, base_dir=tmp_path / "data")

    assert ids(entries) == ["e0", "e1", "e2", "e3"]
    assert entries[2] == {"entry_id": "e2", "timestamp": "only-two", "level": None, "message": None}


def test_an_archive_removed_by_retention_mid_read_is_skipped(tmp_path, monkeypatch):
    directory = write_history(tmp_path)
    real = object_logs._rotated_log_files

    def listed_then_removed(path):
        files = real(path)
        (directory / "log-20260101-000000.tsv.gz").unlink()
        return files

    monkeypatch.setattr(object_logs, "_rotated_log_files", listed_then_removed)

    assert ids(read(tmp_path).entries) == [f"e{i}" for i in range(3, 12)]


def test_after_a_lock_timeout_a_rotation_in_progress_is_not_read_twice(tmp_path, monkeypatch):
    fcntl = pytest.importorskip("fcntl")
    directory = write_history(tmp_path)
    # The rotation in progress: e9..e11 already copied to a new archive,
    # log.tsv not yet removed.
    with gzip.open(directory / "log-20260101-030000.tsv.gz", "wt", newline="") as f:
        f.write(HEADER + rows(9, 12))
    monkeypatch.setattr(object_logs, "_TAIL_LOCK_WAIT_SECONDS", 0.05)

    with (directory / ".log.tsv.lock").open("a") as rotating_writer:
        fcntl.flock(rotating_writer, fcntl.LOCK_EX)
        try:
            page = read(tmp_path)
        finally:
            fcntl.flock(rotating_writer, fcntl.LOCK_UN)

    assert ids(page.entries) == [f"e{i}" for i in range(12)]


def test_the_metadata_count_survives_a_damaged_archive(tmp_path):
    objects = tmp_path / "objects"
    (objects / "basics").mkdir(parents=True)
    (objects / "basics" / "counter.py").write_text("def GET(request):\n    return {}\n")
    directory = write_history(tmp_path)
    (directory / "log-20260101-000000.tsv.gz").write_bytes(b"not gzip")

    metadata = object_metadata.get_object_metadata(OBJECT, base_dir=tmp_path / "data", roots=[objects])

    assert metadata["log_count"] == 9
    assert metadata["unreadable_log_files"] == ["log-20260101-000000.tsv.gz"]


def test_the_mcp_recent_logs_tool_asks_for_the_newest_entries():
    assert object_mcp.tool_route("get_object_logs", {"object_id": OBJECT, "limit": 7}) == (
        "GET", f"/admin/objects/{OBJECT}", "logs=true&tail=7", b"",
    )


def call(path, query):
    sent = {}

    async def run():
        scope = {
            "type": "http", "method": "GET", "path": path, "query_string": query.encode(),
            "headers": [(b"authorization", f"Token {ADMIN_TOKEN}".encode())],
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


@pytest.fixture
def box(tmp_path, monkeypatch):
    objects = tmp_path / "objects"
    (objects / "basics").mkdir(parents=True)
    (objects / "basics" / "counter.py").write_text("def GET(request):\n    return {}\n")
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)
    return write_history(tmp_path)


@pytest.mark.parametrize("route", ROUTES)
def test_the_default_route_pages_in_time_order_on_both_routes(box, route):
    status, payload = call(route, "logs=true&limit=4&offset=2")

    assert status == 200
    assert payload == {
        "status": "ok", "object_id": OBJECT, "logs": payload["logs"], "count": 4,
    }
    assert ids(payload["logs"]) == ["e2", "e3", "e4", "e5"]


@pytest.mark.parametrize("route", ROUTES)
def test_a_damaged_archive_no_longer_fails_the_default_route_or_metadata(box, route):
    (box / "log-20260101-000000.tsv.gz").write_bytes(b"not gzip")
    (box / "log.tsv").write_text(HEADER + rows(9, 12) + "e12\tt12\tIN", newline="")

    status, payload = call(route, "logs=true")
    meta_status, meta = call(route, "metadata=true")

    assert status == 200
    assert ids(payload["logs"]) == [f"e{i}" for i in range(3, 12)]
    assert payload["unreadable_files"] == ["log-20260101-000000.tsv.gz"]
    assert meta_status == 200
    assert meta["metadata"]["log_count"] == 9


def test_a_metadata_read_waiting_on_the_log_lock_does_not_stall_other_requests(box, monkeypatch):
    """The summary counts the log, and the log read waits for the writer's
    lock while a rotation holds it. Run on the event loop, that wait held up
    every other request on the server for as long as it lasted."""
    fcntl = pytest.importorskip("fcntl")
    objects = box.parents[2] / "objects"
    (objects / "basics" / "other.py").write_text("def GET(request):\n    return {}\n")
    monkeypatch.setattr(object_logs, "_TAIL_LOCK_WAIT_SECONDS", 0.5)
    finished = []

    async def get(path, query, name):
        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        statuses = []

        async def send(message):
            if message["type"] == "http.response.start":
                statuses.append(message["status"])

        scope = {
            "type": "http", "method": "GET", "path": path, "query_string": query.encode(),
            "headers": [(b"authorization", f"Token {ADMIN_TOKEN}".encode())],
            "client": ("127.0.0.1", 12345),
        }
        await object_server.app(scope, receive, send)
        finished.append((name, statuses[0]))

    async def both():
        metadata = asyncio.create_task(get(f"/admin/objects/{OBJECT}", "metadata=true", "metadata"))
        await asyncio.sleep(0.05)  # the metadata read is now waiting on the lock
        await get("/admin/objects/basics_other", "state=true", "other")
        await metadata

    (box / ".log.tsv.lock").touch()
    with (box / ".log.tsv.lock").open("a") as rotating_writer:
        fcntl.flock(rotating_writer, fcntl.LOCK_EX)
        try:
            asyncio.run(both())
        finally:
            fcntl.flock(rotating_writer, fcntl.LOCK_UN)

    assert finished == [("other", 200), ("metadata", 200)]
