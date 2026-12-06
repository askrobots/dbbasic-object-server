"""tail_object_logs: the newest entries, without reading the whole history.

The Scroll client reported that `?logs=true&limit=N` could never show an
object's recent runs: the only reader returned entries in storage order and
the route capped limit at 1000, so an object that had run 60,000 times
showed the same old page forever, and every poll decompressed every rotated
file. These tests hold the newest-first reader to the claims a log viewer
depends on: the page is the newest entries in order, paging backwards
neither repeats nor skips across rotated files, the files it does not need
are not opened, and the damage a real log directory can hold (a row being
written, a hand edit, a broken archive, a rotation in the middle of the
read) costs at most speed, never a wrong page.
"""

import gzip
import random
import shutil
import threading

import pytest

import object_logs

OBJECT = "basics_counter"
HEADER = "entry_id\ttimestamp\tlevel\tmessage\n"


def log_dir(tmp_path):
    path = tmp_path / "data" / "logs" / OBJECT
    path.mkdir(parents=True, exist_ok=True)
    return path


def rows(start, stop, level="INFO"):
    return "".join(
        f"e{i}\t2026-01-01T00:00:{i:02d}\t{level}\tm{i}\r\n" for i in range(start, stop)
    )


def write_rotated_history(tmp_path, *, compressed=True):
    """e0..e9 in two archives, e10..e12 in the active file."""
    directory = log_dir(tmp_path)
    for name, start, stop in (("log-20260101-000000", 0, 5), ("log-20260101-010000", 5, 10)):
        if compressed:
            with gzip.open(directory / f"{name}.tsv.gz", "wt", newline="") as f:
                f.write(HEADER + rows(start, stop))
        else:
            (directory / f"{name}.tsv").write_text(HEADER + rows(start, stop), newline="")
    (directory / "log.tsv").write_text(HEADER + rows(10, 13), newline="")
    return directory


def ids(result):
    return [entry["entry_id"] for entry in result.entries]


def tail(tmp_path, **kwargs):
    return object_logs.tail_object_logs(OBJECT, base_dir=tmp_path / "data", **kwargs)


@pytest.fixture
def small_blocks(monkeypatch):
    """Force the backward reader through many block boundaries."""
    monkeypatch.setattr(object_logs, "_TAIL_FIRST_BLOCK", 48)


@pytest.fixture
def gzip_opens(monkeypatch):
    opened = []
    real_open = gzip.open

    def counting_open(path, *args, **kwargs):
        opened.append(str(path).rsplit("/", 1)[-1])
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(gzip, "open", counting_open)
    return opened


def test_tail_returns_the_newest_entries_oldest_to_newest(tmp_path):
    write_rotated_history(tmp_path)

    result = tail(tmp_path, tail=2)

    assert ids(result) == ["e11", "e12"]
    assert result.newest_entry_id == "e12"
    assert result.newest_timestamp == "2026-01-01T00:00:12"
    assert result.has_more is True


@pytest.mark.parametrize("compressed", [True, False])
def test_every_page_and_offset_matches_the_chronological_history(tmp_path, small_blocks, compressed):
    """Across both rotation boundaries, with blocks smaller than a row, every
    (tail, offset) pair is exactly a slice of the history read in time order.
    A pager that repeats or skips at a file boundary shows a run twice or
    loses one, and nobody notices."""
    write_rotated_history(tmp_path, compressed=compressed)
    history = [f"e{i}" for i in range(13)]
    newest_first = history[::-1]

    for size in range(1, 15):
        for offset in range(0, 15):
            result = tail(tmp_path, tail=size, offset=offset)
            expected = newest_first[offset : offset + size][::-1]
            assert ids(result) == expected, (size, offset)
            assert result.has_more is (offset + size < len(history)), (size, offset)
            assert result.newest_entry_id == "e12"


def test_a_tail_the_active_file_holds_opens_no_archive(tmp_path, gzip_opens):
    write_rotated_history(tmp_path)
    gzip_opens.clear()

    result = tail(tmp_path, tail=2)

    assert ids(result) == ["e11", "e12"]
    assert gzip_opens == []
    assert result.rotated_files_read == 0


def test_archives_are_opened_newest_first_and_only_as_far_as_needed(tmp_path, gzip_opens):
    write_rotated_history(tmp_path)
    gzip_opens.clear()

    result = tail(tmp_path, tail=5)

    assert ids(result) == ["e8", "e9", "e10", "e11", "e12"]
    assert gzip_opens == ["log-20260101-010000.tsv.gz"]
    assert result.rotated_files_read == 1


def test_offset_pages_backwards_from_the_newest(tmp_path):
    write_rotated_history(tmp_path)

    first = tail(tmp_path, tail=4)
    second = tail(tmp_path, tail=4, offset=4)
    last = tail(tmp_path, tail=4, offset=12)
    beyond = tail(tmp_path, tail=4, offset=13)

    assert ids(first) == ["e9", "e10", "e11", "e12"]
    assert ids(second) == ["e5", "e6", "e7", "e8"]
    assert ids(last) == ["e0"] and last.has_more is False
    assert ids(beyond) == [] and beyond.has_more is False
    assert beyond.newest_entry_id == "e12"


def test_level_filter_counts_matching_entries_only(tmp_path):
    directory = log_dir(tmp_path)
    (directory / "log.tsv").write_text(
        HEADER + rows(0, 3) + rows(3, 4, "ERROR") + rows(4, 8) + rows(8, 9, "ERROR"),
        newline="",
    )

    result = tail(tmp_path, tail=5, level="ERROR")

    assert ids(result) == ["e3", "e8"]
    assert result.newest_entry_id == "e8"
    assert result.has_more is False


def test_no_log_at_all_is_an_empty_page(tmp_path):
    result = tail(tmp_path, tail=10)

    assert result.entries == [] and result.has_more is False
    assert result.newest_entry_id is None and result.newest_timestamp is None


def test_entries_match_the_oldest_first_reader_exactly(tmp_path, small_blocks):
    """Same dicts, same strings: the tail is a different order of reading,
    not a different decoding, including written-by-the-writer quoting."""
    for i in range(6):
        object_logs.append_object_log(
            OBJECT, "INFO", f'line {i}\nsecond "quoted" line\ttab', base_dir=tmp_path / "data", n=str(i)
        )

    everything = object_logs.get_object_logs(OBJECT, base_dir=tmp_path / "data")
    result = tail(tmp_path, tail=6)

    assert result.entries == everything
    assert result.entries[0]["message"] == 'line 0\nsecond "quoted" line\ttab'


def test_quoted_newlines_are_split_from_the_end_not_by_reading_the_file_whole(
        tmp_path, small_blocks, monkeypatch):
    """The whole-file fallback would also get these right, slowly; this
    holds the quote counting itself to the job, so a multi-line message (a
    traceback, say) does not quietly turn every poll back into a full read."""
    for i in range(8):
        object_logs.append_object_log(
            OBJECT, "ERROR", f'Traceback {i}\n  File "x.py"\nValueError: "{i}"', base_dir=tmp_path / "data"
        )

    def no_whole_file_read(*args, **kwargs):
        raise AssertionError("the active file was read whole")

    monkeypatch.setattr(object_logs.csv, "DictReader", no_whole_file_read)
    result = tail(tmp_path, tail=3)

    assert [entry["message"] for entry in result.entries] == [
        f'Traceback {i}\n  File "x.py"\nValueError: "{i}"' for i in (5, 6, 7)
    ]


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
def test_mixed_line_endings_split_into_the_same_records(tmp_path, small_blocks, ending):
    directory = log_dir(tmp_path)
    (directory / "log.tsv").write_bytes(
        (HEADER + "e0\tt0\tINFO\tm0\r\n" + f"e1\tt1\tINFO\tm1{ending}" + "e2\tt2\tINFO\tm2\n").encode()
    )

    result = tail(tmp_path, tail=3)

    assert ids(result) == ["e0", "e1", "e2"]
    assert [entry["message"] for entry in result.entries] == ["m0", "m1", "m2"]


def test_a_row_still_being_written_is_left_out(tmp_path, small_blocks):
    """A reader that did not get the writer's lock can see half a row. It is
    the newest; showing it would show a truncated message as if it were the
    record, so the page ends at the last whole row."""
    directory = log_dir(tmp_path)
    (directory / "log.tsv").write_text(HEADER + rows(0, 4) + "e4\t2026-01-01T00:00:04\tIN", newline="")

    result = tail(tmp_path, tail=2)

    assert ids(result) == ["e2", "e3"]
    assert result.newest_entry_id == "e3"


def test_a_row_cut_inside_a_quoted_newline_is_left_out(tmp_path, small_blocks):
    """The hard torn write: the cut lands just after a newline inside a
    quoted message, so the file ends in a line break that is not a record
    end. Counting quotes from the end with the wrong assumption would split
    every record wrongly; the reader notices and takes the other one."""
    directory = log_dir(tmp_path)
    (directory / "log.tsv").write_text(
        HEADER
        + 'e0\tt0\tINFO\t"a\nb"\r\n'
        + rows(1, 3)
        + 'e3\tt3\tINFO\t"half\n',
        newline="",
    )

    result = tail(tmp_path, tail=3)

    assert ids(result) == ["e0", "e1", "e2"]
    assert result.entries[0]["message"] == "a\nb"


@pytest.mark.parametrize("with_archive", [False, True])
def test_a_row_cut_inside_a_quoted_field_with_no_line_break_after_it_is_left_out(
        tmp_path, small_blocks, with_archive):
    """The cut lands after a quoted field opened and before any line break,
    so no line break in the file has an even number of quotes after it.
    That once read as "the whole file is one unfinished row": the page came
    back empty, or the archive's rows were served as the newest and the
    active file's complete rows vanished."""
    directory = log_dir(tmp_path)
    if with_archive:
        with gzip.open(directory / "log-20260101-000000.tsv.gz", "wt", newline="") as f:
            f.write(HEADER + rows(0, 3))
    (directory / "log.tsv").write_text(
        HEADER + rows(3, 6) + 'e6\tt6\tINFO\t"he said ', newline=""
    )

    result = tail(tmp_path, tail=3)

    assert ids(result) == ["e3", "e4", "e5"]
    assert result.newest_entry_id == "e5"
    assert result.has_more is with_archive


ADVERSARIAL = ['"', '""', "a\tb", "x\ny", '"\n"', '\t"\r\n9\tt\tINFO\tFAKE\r\n"', 'q"\n', "\r\n", "plain"]


def test_any_cut_through_the_last_row_serves_exactly_the_complete_rows(tmp_path, small_blocks):
    """Property: wherever a crash or an unlocked read cuts the row being
    appended, the tail is the complete rows before it, as the oldest-first
    reader reads them -- never an empty page, never an invented row."""
    rnd = random.Random(20261206)
    for trial in range(300):
        data = tmp_path / f"t{trial}"
        for i in range(rnd.randint(1, 6)):
            message = "".join(rnd.choice(ADVERSARIAL) for _ in range(rnd.randint(0, 4))) + f"#{i}"
            object_logs.append_object_log(OBJECT, "INFO", message, base_dir=data, max_log_bytes=0)
        complete = object_logs.get_object_logs(OBJECT, base_dir=data)
        path = data / "logs" / OBJECT / "log.tsv"
        before = path.stat().st_size
        message = "".join(rnd.choice(ADVERSARIAL) for _ in range(rnd.randint(1, 5)))
        object_logs.append_object_log(OBJECT, "INFO", message, base_dir=data, max_log_bytes=0)
        written = path.read_bytes()
        # At least its \r\n goes: a cut leaving only the \r is a whole row.
        path.write_bytes(written[: rnd.randint(before, len(written) - 2)])

        result = object_logs.tail_object_logs(OBJECT, base_dir=data, tail=10)

        assert result.entries == complete[-10:], (trial, written[before:])
        # The oldest-first read splits the same way: no half row, no nulls.
        assert object_logs.get_object_logs(OBJECT, base_dir=data) == complete, (trial, written[before:])


def test_a_complete_last_row_without_a_line_break_waits_for_one(tmp_path):
    """Only a hand edit leaves this; the reader cannot tell it from a row
    still being written, so it is left out (get_object_logs keeps it)."""
    (log_dir(tmp_path) / "log.tsv").write_text(HEADER + rows(0, 2) + "e2\tt2\tINFO\tm2", newline="")

    assert ids(tail(tmp_path, tail=5)) == ["e0", "e1"]


def test_a_hand_edited_row_falls_back_to_reading_that_file_whole(tmp_path, small_blocks):
    """A row with the wrong number of fields is something the writer never
    produces. The reader stops splitting from the end and reads the file the
    way get_object_logs does, so the entries are the ones it has always
    shown -- not a guess."""
    directory = log_dir(tmp_path)
    (directory / "log.tsv").write_text(
        HEADER + rows(0, 2) + "e2\tonly-two-fields\n" + rows(3, 5), newline=""
    )

    result = tail(tmp_path, tail=5)
    old = object_logs.get_object_logs(OBJECT, base_dir=tmp_path / "data")

    assert result.entries == old
    assert ids(result) == ["e0", "e1", "e2", "e3", "e4"]


@pytest.mark.parametrize("damage", ["not-gzip", "truncated"])
def test_a_broken_archive_is_skipped_and_named_not_fatal(tmp_path, damage):
    """One damaged archive used to make every log read of the object fail.
    The newer entries are still served, older archives are still read, and
    the response names the file that could not be."""
    directory = write_rotated_history(tmp_path)
    broken = directory / "log-20260101-010000.tsv.gz"
    if damage == "not-gzip":
        broken.write_bytes(b"this is not gzip data at all")
    else:
        broken.write_bytes(broken.read_bytes()[:-12])

    result = tail(tmp_path, tail=6)

    assert ids(result) == ["e2", "e3", "e4", "e10", "e11", "e12"]
    assert result.unreadable_files == ["log-20260101-010000.tsv.gz"]


def test_an_archive_removed_by_retention_mid_read_ends_the_history(tmp_path, monkeypatch):
    directory = write_rotated_history(tmp_path)
    real = object_logs._rotated_log_files

    def listed_then_removed(path):
        files = real(path)
        (directory / "log-20260101-000000.tsv.gz").unlink()
        return files

    monkeypatch.setattr(object_logs, "_rotated_log_files", listed_then_removed)

    result = tail(tmp_path, tail=20)

    assert ids(result) == [f"e{i}" for i in range(5, 13)]
    assert result.has_more is False
    assert result.unreadable_files == []


def test_a_rotation_between_opening_and_listing_neither_repeats_nor_drops(tmp_path, monkeypatch):
    """The reader opens log.tsv and then lists the archives. If a rotation
    lands between the two, the open file and the new archive hold the same
    rows and both were read: every entry twice. The snapshot is taken under
    the writer's lock, so the rotation waits for it. This starts a real
    rotating append at exactly that moment and gives it time to finish."""
    data = tmp_path / "data"
    for i in range(4):
        object_logs.append_object_log(OBJECT, "INFO", f"m{i}", base_dir=data, max_log_bytes=10_000)
    real = object_logs._rotated_log_files
    writers = []
    reader_thread = threading.current_thread()

    def rotate_now(path):
        # Only the reader's listing is the moment to rotate at. The writer's
        # own retention cleanup lists archives too; while this patch was
        # still installed it started a second writer, and m4 was appended twice.
        if threading.current_thread() is not reader_thread:
            return real(path)
        writer = threading.Thread(
            target=object_logs.append_object_log,
            args=(OBJECT, "INFO", "m4"),
            kwargs={"base_dir": data, "max_log_bytes": 1},
        )
        writer.start()
        writer.join(timeout=0.5)
        writers.append(writer)
        return real(path)

    monkeypatch.setattr(object_logs, "_rotated_log_files", rotate_now)
    result = tail(tmp_path, tail=20)
    monkeypatch.setattr(object_logs, "_rotated_log_files", real)
    for writer in writers:
        writer.join(timeout=5)

    messages = [entry["message"] for entry in result.entries]
    assert messages in (["m0", "m1", "m2", "m3"], ["m0", "m1", "m2", "m3", "m4"])
    after = tail(tmp_path, tail=20)
    assert [entry["message"] for entry in after.entries] == ["m0", "m1", "m2", "m3", "m4"]
    assert len(writers) == 1


def test_a_lock_held_forever_delays_the_read_but_does_not_stop_it(tmp_path, monkeypatch):
    fcntl = pytest.importorskip("fcntl")
    write_rotated_history(tmp_path)
    lock = log_dir(tmp_path) / ".log.tsv.lock"
    lock.touch()
    monkeypatch.setattr(object_logs, "_TAIL_LOCK_WAIT_SECONDS", 0.05)

    with lock.open("a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        try:
            result = tail(tmp_path, tail=2)
        finally:
            fcntl.flock(holder, fcntl.LOCK_UN)

    assert ids(result) == ["e11", "e12"]


def test_when_the_lock_wait_runs_out_mid_rotation_rows_are_not_served_twice(tmp_path, monkeypatch):
    """A rotation holding the lock past the wait: its archive is written and
    log.tsv not yet unlinked, so the reader, going on without the lock, sees
    the same rows in both. The newest archive's rows the active file already
    gave are dropped by entry_id."""
    fcntl = pytest.importorskip("fcntl")
    data = tmp_path / "data"
    for i in range(3):
        object_logs.append_object_log(OBJECT, "INFO", f"m{i}", base_dir=data)
    active = log_dir(tmp_path) / "log.tsv"
    with active.open("rb") as source, gzip.open(active.with_name("log-20261206-000000-000000.tsv.gz"), "wb") as target:
        shutil.copyfileobj(source, target)
    monkeypatch.setattr(object_logs, "_TAIL_LOCK_WAIT_SECONDS", 0.05)

    with active.with_name(".log.tsv.lock").open("a") as rotating_writer:
        fcntl.flock(rotating_writer, fcntl.LOCK_EX)
        try:
            result = tail(tmp_path, tail=10)
        finally:
            fcntl.flock(rotating_writer, fcntl.LOCK_UN)

    assert [entry["message"] for entry in result.entries] == ["m0", "m1", "m2"]
    assert result.has_more is False


def test_after_a_lock_timeout_the_repeated_rows_do_not_shorten_the_page(tmp_path, monkeypatch):
    """The newest archive repeats the active file's rows mid-rotation and
    they are dropped; the reader asks that archive for that many more rows,
    or a page reaching past them comes back short and says nothing older."""
    fcntl = pytest.importorskip("fcntl")
    directory = log_dir(tmp_path)
    with gzip.open(directory / "log-20260101-000000.tsv.gz", "wt", newline="") as f:
        f.write(HEADER + rows(0, 6))  # e0..e2 older, e3..e5 the rotation in progress
    (directory / "log.tsv").write_text(HEADER + rows(3, 6), newline="")
    (directory / ".log.tsv.lock").touch()
    monkeypatch.setattr(object_logs, "_TAIL_LOCK_WAIT_SECONDS", 0.05)

    with (directory / ".log.tsv.lock").open("a") as rotating_writer:
        fcntl.flock(rotating_writer, fcntl.LOCK_EX)
        try:
            result = tail(tmp_path, tail=5)
        finally:
            fcntl.flock(rotating_writer, fcntl.LOCK_UN)

    assert ids(result) == ["e1", "e2", "e3", "e4", "e5"]
    assert result.has_more is True


@pytest.mark.parametrize("kwargs", [{"tail": 0}, {"tail": 1, "offset": -1}])
def test_tail_rejects_out_of_range_arguments(tmp_path, kwargs):
    with pytest.raises(ValueError):
        tail(tmp_path, **kwargs)
