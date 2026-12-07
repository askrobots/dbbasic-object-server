"""TSV-backed collection records.

Collection records are the simple data surface Scroll can point generated
tables and forms at. Records live in
``data/collections/{collection}/records.tsv``.
"""

from __future__ import annotations

import csv
import difflib
import hashlib
import hmac
import io
import json
import math
import os
import re
import stat
import sys
import threading
import time
from array import array
from collections import OrderedDict
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import object_collections
import object_computed
import object_correlation
import object_ids
import object_permissions
import object_record_changes
import object_replication
import object_replication_journal
import object_schemas
from object_versions import DEFAULT_DATA_DIR

COLLECTIONS_DIR = "collections"
RECORDS_FILE = "records.tsv"
DEFAULT_RECORD_LIMIT = 100
MAX_RECORD_LIMIT = 1000
EXTRA_FIELD = "extra"

# Maximum bytes for a single TSV field value. Python's csv module defaults
# csv.field_size_limit() to 128 KiB; a single record field can legitimately
# exceed that (a long article body, a big template JSON, the embedded-items
# array of plan/vocabulary/66). Left unraised, a cell over 128 KiB is a
# silent data-loss bug: a classic-mode read raises an uncaught csv.Error,
# and an APPEND-mode read returns an EMPTY collection (the oversize row trips
# the torn-tail-tolerant `except csv.Error: break` in _parse_append_body,
# discarding every row from that point on). We raise the PARSE ceiling here
# and enforce the SAME ceiling on WRITE (_check_field_sizes, called from
# create/update) so no row is ever persisted that cannot be read back. 16 MiB
# matches the platform's max request body -- a field cannot exceed the
# request that wrote it. Per-surface limits (e.g. the 256 KiB line-items cap)
# are stricter and enforced above this hard floor.
MAX_TSV_FIELD_BYTES = 16 * 1024 * 1024
csv.field_size_limit(MAX_TSV_FIELD_BYTES)

_RECORD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")

# Append-only storage (docs/append-only-storage-design.md). `OP_FIELD` is
# an INTERNAL, file-layer-only column: when present, it is always the
# first column of the physical header, and it never appears in a schema,
# an API response, or a record returned by any public function in this
# module -- it is stripped during parse-fold and only ever written by the
# append/rewrite helpers below. `OP_UPSERT` ("") marks a row that sets/
# replaces a record; `OP_DELETE` ("del") marks a tombstone.
OP_FIELD = "_op"
OP_UPSERT = ""
OP_DELETE = "del"

# Threshold (physical row count) above which a collection becomes eligible
# for auto-compaction: see _maybe_flag_auto_compact.
APPEND_COMPACT_MIN_ROWS_ENV = "DBBASIC_APPEND_COMPACT_MIN_ROWS"
_DEFAULT_APPEND_COMPACT_MIN_ROWS = 10_000

# id -> byte-offset sidecar (docs/append-only-storage-design.md item 4).
# Lives next to records.tsv as a dotfile so it is invisible to every glob
# this codebase uses to enumerate a collection's real content
# (iter_record_collections' `*/records.tsv` glob, object_collections' same
# pattern) and to backup (object_backup._should_skip drops any path with a
# dotfile part) -- both were checked, not just assumed. Format (text,
# greppable, torn-tail-tolerant like the data file itself):
#   line 1 (header): "oidx1\t<data_ino>" -- the records.tsv inode this
#     sidecar describes. No byte count lives in the header (a header
#     rewrite-in-place would itself need the same torn-tail care as a data
#     row, for no real benefit): "how much of the file is indexed" is
#     instead DERIVED from the body, as the row_end_offset of the last
#     complete data line -- see _load_oidx_body.
#   subsequent lines: "<row_start_offset>\t<row_end_offset>\t<op>\t<id>",
#     one per indexed PHYSICAL row of records.tsv (op "" or "del", exactly
#     like OP_UPSERT/OP_DELETE). No CSV quoting is used or needed here:
#     unlike a record's own field values, `id` is restricted to
#     _RECORD_ID_RE (no tabs/newlines possible) and the offsets/op are
#     plain digits/literals, so a bare tab-split is always unambiguous.
# The sidecar is 100% disposable and NEVER required for correctness: any
# reader unable to make sense of it (missing, corrupt, inode mismatch,
# torn tail beyond what a catch-up scan can resolve) rebuilds it with one
# sequential scan of records.tsv rather than raising -- see _load_oidx.
OIDX_FILE = ".records.oidx"
OIDX_HEADER_TAG = "oidx1"

OIDX_CACHE_MAX_ENTRIES_ENV = "DBBASIC_OIDX_CACHE_MAX_ENTRIES"
_DEFAULT_OIDX_CACHE_MAX_ENTRIES = 2

# Env knobs for the records cache below. Read at call time (not cached in a
# module global) via _records_cache_max_entries()/_records_cache_max_rows()
# so tests can monkeypatch os.environ and see the change take effect on the
# next cache operation without reimporting the module.
RECORDS_CACHE_MAX_ENTRIES_ENV = "DBBASIC_RECORDS_CACHE_MAX_ENTRIES"
RECORDS_CACHE_MAX_ROWS_ENV = "DBBASIC_RECORDS_CACHE_MAX_ROWS"
_DEFAULT_RECORDS_CACHE_MAX_ENTRIES = 64
_DEFAULT_RECORDS_CACHE_MAX_ROWS = 500_000

# Module-level cache for parsed records.tsv files, keyed by the resolved
# file path. An OrderedDict bounded to DBBASIC_RECORDS_CACHE_MAX_ENTRIES
# entries (default 64): every cache hit calls move_to_end() so the dict
# stays ordered oldest-to-newest by use, and storing a new entry evicts the
# oldest (popitem(last=False)) once the dict exceeds capacity -- see
# _store_records_cache. Without a bound, a long-running server that touches
# many collections over its lifetime (e.g. a no-downtime game server) would
# pin every collection it has ever parsed in RAM forever; the LRU keeps
# only the most-recently-used entries resident.
#
# A second knob, DBBASIC_RECORDS_CACHE_MAX_ROWS (default 500_000), bounds
# the cache by size rather than recency: a collection whose parse produces
# more rows than this is still returned to its caller normally, but is
# never stored in (or left in) the cache. Without this, reading one huge
# collection once would occupy a full LRU slot and could evict many small,
# hot collections just to make room for something that will likely never
# be reused whole. _cache_entry and _refresh_records_cache both apply this
# threshold before writing to _RECORDS_CACHE; _cache_entry additionally
# drops any stale entry already cached for a path that has since grown
# past the threshold, so an oversized collection never lingers there under
# an old signature.
#
# Value is (stat_signature, fields, records, id_index, covered_bytes):
#   - stat_signature = (st_mtime_ns, st_size, st_ino). A CLASSIC-mode write
#     goes through an atomic tempfile-then-replace, so a new inode backs the
#     path after each write; including st_ino means a same-tick mtime
#     collision (coarse clocks/filesystems) still isn't mistaken for
#     "unchanged" as long as the replace produced a different inode, which
#     is the common case for both our own writes and any other well-behaved
#     writer using the same replace pattern.
#       APPEND-mode writes (docs/append-only-storage-design.md) are the
#     deliberate exception: a fast append opens the SAME inode in "a" mode
#     and writes one more line, so st_ino is unchanged and only st_mtime_ns
#     / st_size move. That's still sufficient to invalidate a stale cache
#     entry (the signature tuple as a whole changes), it just means "same
#     inode" is no longer proof of "unchanged content" the way it was
#     before this feature -- st_size growing is what a reader actually
#     relies on to notice a completed append. A torn tail (a final physical
#     line with no trailing newline, from a write interrupted mid-append)
#     is never cached as data: the append-mode parser drops it, and the
#     next append's self-heal (_repair_torn_tail) removes it from disk
#     before adding a new line, so it can never resurface as a stale-but-
#     plausible cached row either.
#   - fields/records mirror exactly what a fresh parse of that exact file
#     content would produce (see _refresh_records_cache: written rows are
#     projected to the full field set before caching, matching what
#     csv.DictWriter/csv.reader would round-trip). For an append-mode file
#     this means the FOLDED (last-wins-by-id, tombstones removed, `_op`
#     stripped) view -- see _parse_append_body/_fold_append_rows -- never
#     the raw physical rows; everything below this cache (get, list,
#     window-copy, extra-field surfacing) operates on folded records with
#     zero changes, exactly as it does for a classic-mode file.
#   - id_index maps record id -> index into `records`, first-occurrence-wins
#     (matching the original linear scan's behavior on hand-edited files
#     with duplicate ids). For append mode this is built from the already-
#     deduplicated folded records, so in practice every live id maps to
#     exactly one position.
#   - covered_bytes is the byte offset (from 0) that this entry's fold
#     already accounts for, and always a committed row boundary -- equal
#     to the file's size at the stat this entry was built from
#     (signature[1]) for every entry produced by a full parse of a file
#     that ends on a committed row, or by a full rewrite (_cache_entry's
#     full-parse branch, _refresh_records_cache, _refresh_records_cache_
#     after_append). A full parse of a file with a torn tail stores where
#     the torn row starts instead (_cache_entry explains why: the size
#     pointed into the next writer's row once the tail was repaired). It exists so _cache_entry's INCREMENTAL branch
#     (docs/append-only-storage-design.md Sidecars, bullet 2: "cache
#     entries remember the byte offset they consumed; when a stat
#     signature changes by growth alone, parse only the tail delta") can
#     tell how much of a GROWN append-mode file is already folded into
#     `records`, so only the new bytes need parsing -- see
#     _try_incremental_cache_entry. A CLASSIC-mode entry carries this
#     field too (harmless: it's just the file's size at cache time,
#     unused by anything) since a classic rewrite always produces a new
#     inode, which alone rules out the incremental branch regardless of
#     covered_bytes. An entry ends up with covered_bytes < signature[1]
#     exactly when the file ended in a torn (uncommitted) row: that
#     fragment's bytes are left out of both `records` and covered_bytes,
#     by the incremental fold (its tail delta ended torn) and by a full
#     parse alike (_drop_torn_tail); a later append still compares
#     against this same covered_bytes to find its own delta.
#
# ALIASING SAFETY: the `records` list and its dicts stored here are shared,
# mutable module state. Nothing in this module may mutate them in place.
# Every function that hands a record or records list back across the
# public API must copy first (see _read_collection_records,
# get_collection_record, list_collection_records). Internal callers that
# need to build on cached data for a write (create/update/delete) read
# `_cache_entry`'s tuple directly -- fine as long as they only ever READ
# from `records_ref`/`id_index_ref` (e.g. an O(1) duplicate/lookup check)
# or capture them in a closure that builds a fresh, independent copy on
# demand (see each function's `build_folded_records`, and _persist_write's
# `folded_records_fn`, which calls it only on a full-rewrite path -- never
# on the fast-append path, which is what keeps a steady-state append O(1)
# instead of paying an eager O(n) copy on every single write).
#
# CONCURRENCY (readers hold no lock; writers hold _records_file_lock only
# around their own read-modify-write): a reader's path is stat -> dict.get
# -> compare signature -> return (falling through to parse+store on a
# miss). A writer's path builds a complete new (signature, fields, records,
# id_index) tuple off to the side and installs it with a single dict
# assignment (see _store_records_cache). That assignment is one atomic
# store under the GIL, so a concurrent reader's dict.get() always observes
# either the entry from before the write or the entry from after it in
# full -- never a torn mix of old fields with new records, or similar.
#
# The only reachable skew is an old signature serving newer content: a
# reader stats the file (capturing the OLD signature), a writer's replace()
# lands, and only then does the reader open+parse the file via its own
# fresh fd. Because replace() is atomic and that fd is opened after the
# stat, the fd sees either the pre- or post-write content in full, never a
# mix -- so if it lands on the post-write content, what the reader parses
# is complete and correct, it's just paired with a signature it captured a
# moment too early. That mismatch means this parse won't be stored under a
# key matching what's already cached, so it simply fails every future
# signature comparison and self-heals with one extra reparse next time
# (typically immediately, since the writer's own _refresh_records_cache
# call installs the current signature right after the write completes).
# The reverse -- a new signature paired with old content -- is structurally
# impossible: content is always read at or after the stat that produced
# its signature, never before.
#   That holds for entries built by READING. An append-mode fast append
# builds its entry without reading: prior entry + this row, stamped with
# the post-append signature. That is the reverse case unless the prior
# entry was current up to the byte where the row landed, which is exactly
# what _refresh_records_cache_after_append now checks (start_offset). It
# did not, and after another process's append this process cached "their
# rows missing" under a signature that said "current".
#
# Cross-process coherence relies on every writer in this codebase using the
# same temp-file + atomic-rename pattern, so a fresh inode backs every
# write (st_ino is part of the signature): this module's own
# _write_collection_records (below), object_packages.py's package-install
# writer (~line 1022, os.replace), and object_backup.py's restore writer
# (~line 607, Path.replace) were all checked and write via a temp path
# followed by an atomic replace, never an in-place open("w").
#
# FIELD INDEX (row-filter pushdown; see read_collection_records_for_plan).
# Every entry also carries `field_index`: {field: {value: positions}}, the
# id_index idea for the other fields a permission rule compares by
# equality (owner_id, project_id, is_public, ...). It starts empty and is
# filled lazily, one field at a time, by the first reader that asks.
#   - It is an ATTRIBUTE of the entry (_RecordsCacheEntry, a tuple
#     subclass), not a sixth element and not a second dict keyed by path.
#     Not a sixth element because the entry is unpacked as five values in
#     several places, tests included. Not a side dict because that is a
#     second cache with its own invalidation to get wrong: it would need a
#     hook at every place an entry is replaced, popped (five sites) or
#     LRU-evicted, and a missed hook pins a stale copy of up to
#     DBBASIC_RECORDS_CACHE_MAX_ROWS rows. As an attribute the index lives
#     and dies with the one entry whose `records` list it describes: every
#     write installs a NEW entry (nothing cached is mutated in place -- the
#     ALIASING SAFETY note), so a new records list always starts with an
#     empty index, and there is no invalidation code at all.
#   - Unlike id_index it is never carried over to the next entry, not even
#     by the incremental paths: an update can move a row between buckets
#     and a delete shifts every later position. The first planned read
#     after a write rebuilds the fields it needs (measured: 0.3-0.9 ms per
#     field per 10,000 rows; 3 ms for the five fields the notes rules use).
#   - Positions are only ever applied to the list of the SAME entry: the
#     reader takes (records, id_index) from _cache_entry, then accepts the
#     index only from an entry whose records list IS that list. A
#     concurrent write in between means "no index for this request", never
#     "old positions into new rows".
#   - Memory: one unsigned 4-byte position per row per indexed field, plus
#     a dict slot and an array header (~120 bytes) per DISTINCT value of
#     that field. Measured: 4 bytes/row for a boolean, 17 bytes/row for an
#     owner with ten rows each, 122 bytes/row when every value is distinct
#     (which is why `id` reuses id_index instead: _IdIndexBuckets); 40
#     bytes/row in all for the five fields the notes rules use. Only fields
#     a permission rule (or the owner keys) actually looks up are ever
#     built, only for collections in this cache, so it is bounded by the
#     same two knobs as the cache itself.
_RECORDS_CACHE: "OrderedDict[str, _RecordsCacheEntry]" = OrderedDict()


class _RecordsCacheEntry(tuple):
    """One _RECORDS_CACHE value: (stat_signature, fields, records, id_index,
    covered_bytes), plus the lazily filled `field_index` attribute. See the
    block comment above."""

    field_index: dict[str, Any]

    def __new__(cls, values: tuple) -> "_RecordsCacheEntry":
        entry = super().__new__(cls, values)
        entry.field_index = {}
        return entry


# Serializes lazy field-index builds so that N readers arriving at a cold
# index build it once, not N times. Never held across IO or while taking
# any other lock; the result is installed with one dict assignment, so a
# reader that does not take the lock sees a field's buckets whole or not at
# all.
_FIELD_INDEX_LOCK = threading.Lock()

# Observability-only counter: incremented once per successful tail-delta
# incremental fold in _cache_entry (see _try_incremental_cache_entry).
# Never read by any runtime code path -- it exists purely so tests can
# assert the incremental path actually ran (rather than a full re-parse)
# without needing to monkeypatch internals just to observe that.
_INCREMENTAL_CACHE_FOLDS = 0

# In-memory mirror of the on-disk id->offset sidecar (see OIDX_FILE above),
# keyed by resolved records.tsv path. Value is (data_ino, covered_bytes,
# id->row_start_offset): `covered_bytes` is how much of the file (from
# byte 0) this dict accounts for -- see _load_oidx, the sole reader AND
# writer of this dict. A DELIBERATELY SEPARATE, much smaller LRU than
# _RECORDS_CACHE (default 2 entries, not 64): the two caches serve
# opposite size regimes -- _RECORDS_CACHE holds fully-parsed records and
# is capped by ROW COUNT (never stores anything over
# DBBASIC_RECORDS_CACHE_MAX_ROWS), while this sidecar is only ever
# consulted for collections ABOVE that same threshold (see
# _fast_record_lookup: it's tried only on a _RECORDS_CACHE miss), so an
# entry here is exactly the case _RECORDS_CACHE refuses to hold. A plain
# {id: int} dict is far lighter per row than a full record dict, but at
# millions of rows it is still tens of MB (roughly 80-120MB at 1M ids per
# the design doc) -- sharing _RECORDS_CACHE's 64-entry budget would let a
# few huge collections' sidecars alone occupy gigabytes. Bounded instead
# by DBBASIC_OIDX_CACHE_MAX_ENTRIES (default 2): a server touching more
# than a couple of huge append collections concurrently pays a reload
# (still just a sidecar-body read, not a records.tsv fold) rather than
# holding every one of them resident forever.
_OIDX_CACHE: "OrderedDict[str, tuple[int, int, dict[str, int]]]" = OrderedDict()

# Collections (by resolved records.tsv path) flagged during a parse/fold as
# having enough superseded+deleted rows to be worth compacting -- see
# _maybe_flag_auto_compact. Consulted (and cleared) by _persist_write on
# that collection's NEXT write, which performs a compacting rewrite instead
# of a plain append. Never acted on from a read path: setting membership
# here is the only thing a read ever does, and it is not a disk write.
_PENDING_COMPACTION: set[str] = set()

# UNIQUE INDEX: who holds each key of each schema `unique` constraint (see
# _check_unique_constraints, the only reader). Keyed by resolved records.tsv
# path; the value is
#   (stat_signature, constraints_fingerprint, [ {key: holder} per constraint ])
# where a holder is the record id, or a tuple of ids when the collection
# already held duplicates before the constraint was declared.
#
# Why not _RecordsCacheEntry.field_index, which is the same idea. That index
# is positional and is deliberately never carried from one cache entry to
# the next, so the first lookup after every write rebuilds it from every
# row. Fine for a list request; for a check that runs ON every write it is
# an O(n) scan per write, which turns an O(1) append into O(n) and a bulk
# load into O(n^2). This one is keyed by id, so a write moves one key and
# nothing shifts: it is built once and then kept current by the writes
# themselves.
#
# Why it can be trusted. It is only read and only changed while holding the
# collection's _records_file_lock, and it is only believed when its
# stat_signature is the file's signature at that moment -- the same test
# _RECORDS_CACHE uses. After this process's own write it is updated with
# that one change and re-stamped with the new signature. Anything else that
# touches the file (another process, compaction, prune, a restore) leaves a
# signature this stamp does not match, and the next write rebuilds from the
# records. There is no invalidation code: a stale index is one whose stamp
# is wrong.
#
# Cost. One dict entry per row that has a key, per constraint; only for
# collections whose schema declares `unique`; at most
# DBBASIC_RECORDS_CACHE_MAX_ENTRIES collections, least recently written
# first out. Unlike _RECORDS_CACHE there is no row ceiling: a collection too
# large to cache is exactly where a rebuild per write would hurt most (it is
# a full fold of the file), so its keys are held here even though its
# records are not. A build is O(rows); with several processes writing one
# collection in turn, each rebuilds after the other's write.
_UNIQUE_INDEX: "OrderedDict[str, tuple[tuple[int, int, int], str, list[dict[Any, Any]]]]" = OrderedDict()

# Guards the OrderedDict itself (insert, reorder, evict) across threads
# writing DIFFERENT collections. The maps inside an entry are protected by
# that collection's file lock instead. Never held across IO.
_UNIQUE_INDEX_LOCK = threading.Lock()

# LOCKED CHECKS (schema `locked_checks`; see _run_locked_checks and
# docs/validation-and-logic.md "Locked checks"). Per-thread lock state:
#   held        {check lock file path: open file} -- the named check
#               locks this thread holds, re-entrant (a rollup refresh nested
#               in a write asks again for a lock its outer write took);
#   file_depth  how many collection file locks (_records_file_lock) this
#               thread holds right now -- a check lock is never WAITED for
#               while this is non-zero (CheckLockOrderError instead);
#   in_check    the name of the locked check running on this thread, or
#               None. While set, nothing may write (LockedCheckWriteError).
_LOCK_STATE = threading.local()
CHECK_LOCKS_DIR = ".locks"
CHECK_LOCK_TIMEOUT_ENV = "DBBASIC_CHECK_LOCK_TIMEOUT_SECONDS"
_DEFAULT_CHECK_LOCK_TIMEOUT_SECONDS = 30.0
# Loaded check modules: {source path: (stat signature, module)}. A module is
# kept while its file keeps the stat it was loaded under (an upgrade or an
# override replaces the file and the next write loads the new one).
_CHECK_MODULES: dict[str, tuple[tuple[int, int, int, int], Any]] = {}
_CHECK_MODULES_LOCK = threading.Lock()

_INTEGER_TYPES = {"int", "integer"}
_FLOAT_TYPES = {"float", "number", "currency"}
_BOOLEAN_TYPES = {"bool", "boolean"}
_TRUE_VALUES = {"true", "1", "yes", "on"}
_FALSE_VALUES = {"false", "0", "no", "off"}


class InvalidRecordIdError(ValueError):
    """Raised when a record id is not safe for routes or lookup."""


class RecordNotFoundError(LookupError):
    """Raised when a record cannot be found in a collection."""


class DuplicateRecordIdError(ValueError):
    """Raised when a create would reuse an existing record id."""


class InvalidRecordPayloadError(ValueError):
    """Raised when a record write payload is not usable."""


class RowRefusedError(ValueError):
    """Raised when a write's ``row_check`` refuses the row as it would be
    stored (after defaults, computed fields and canonical values). Nothing
    is written. The record API answers it 403: it is the permission
    engine's answer about the final row (a require rule it does not meet),
    which a hook or a computed field may have changed after the gates."""


class TransitionNotAllowedError(InvalidRecordPayloadError):
    """Raised when a transition's value is valid but its guard denies the subject.

    Subclasses InvalidRecordPayloadError so callers that don't distinguish
    the two keep working (still a 400-shaped payload error); callers that
    plumb a subject into update_collection_record (see
    _validate_field_transitions) can catch this specifically to report a
    permission-style 403 instead.
    """


class VersionConflictError(Exception):
    """Raised when an update's ``expected_rev`` precondition does not match
    the record's current content (63 optimistic concurrency,
    plan/vocabulary/63-concurrency-spec.md). Deliberately NOT a subclass of
    InvalidRecordPayloadError/ValueError so the generic write-error clauses
    that map to 400 never swallow it -- the server maps it to a distinct
    409, mirroring how TransitionNotAllowedError maps to 403.
    """


class RecordChangedError(VersionConflictError):
    """Raised when the row under the write lock is not the row the caller's
    gates judged (``judged_rev``). The record API decides permission, the
    owner change, field permissions, relation ``requires`` and the pre-write
    hook on a row read BEFORE the lock (they read policy, other collections
    and run package code, none of which belongs under a collection's file
    lock). A writer that changes the row in between would otherwise have the
    request land on a row nobody judged: an edit allowed on Ann's row
    written after the row was given to Bob. A VersionConflictError, so it is
    the same retryable ``409 conflict``: read the row again and retry, and
    the gates then judge the row as it is.
    """


class UniqueConstraintError(ValueError):
    """Raised when a create or update would give a second record a key that
    a schema ``unique`` constraint says only one record may hold.

    Raised from inside the write lock, before anything is written. A
    ValueError, like DuplicateRecordIdError (the same kind of refusal, about
    a declared key instead of the id), so a writer that treats any refused
    write alike keeps working; the server catches it first and answers 409.

    A storage-level writer that must be idempotent (a handler replaying an
    event, a scheduled top-up) catches this and treats it as "already
    done" -- ``existing_id`` is the record that holds the key. That id is
    for trusted callers: the HTTP response does not carry it, because the
    caller may not be allowed to read that record.
    """

    def __init__(
        self,
        message: str,
        *,
        collection: str,
        fields: list[str],
        scope: list[str],
        existing_id: str,
    ) -> None:
        super().__init__(message)
        self.collection = collection
        self.fields = list(fields)
        self.scope = list(scope)
        self.existing_id = existing_id


class RecordLockedError(ValueError):
    """Raised when an update or delete is refused by a schema ``locked_when``
    rule: the stored record is in a state the schema declares settled.

    Raised from inside the write lock, before anything is written. A
    ValueError for the same reason UniqueConstraintError is one; the server
    catches it first and answers 409. ``action`` is "update" or "delete";
    ``fields`` are the frozen fields the update tried to change (empty for
    a delete); ``when`` is the rule's condition.
    """

    def __init__(
        self,
        message: str,
        *,
        collection: str,
        record_id: str,
        action: str,
        fields: list[str],
        when: dict[str, list[str]],
    ) -> None:
        super().__init__(message)
        self.collection = collection
        self.record_id = record_id
        self.action = action
        self.fields = list(fields)
        self.when = {name: list(values) for name, values in when.items()}


class CheckRefusedError(ValueError):
    """Raised when a schema ``locked_checks`` entry refuses a write, or
    cannot decide it.

    Raised from inside the write lock (and the check's named lock), before
    anything is written. A ValueError for the same reason
    UniqueConstraintError is one; the server catches it first and answers
    with ``status``:

    - 409 ``check_refused``: the check said no (``status`` may be another
      4xx the check chose);
    - 503 ``check_unavailable``: the check could not decide -- it said so
      (a read it could not make), it raised, its object is not installed,
      or its lock could not be had in time. Retrying may succeed;
    - 500 ``check_failed``: the check answered outside its contract or tried
      to write.

    ``check`` is the entry's name. In every case nothing was written.
    """

    def __init__(
        self,
        message: str,
        *,
        collection: str,
        check: str,
        status: int = 409,
        code: str = "check_refused",
    ) -> None:
        super().__init__(message)
        self.collection = collection
        self.check = check
        self.status = status
        self.code = code


class CheckLockOrderError(RuntimeError):
    """A write asked for a check lock it would have to take while already
    holding a collection's file lock. Locks are only ever taken check locks
    first, in sorted order, then file locks; waiting the other way round is
    how two writers deadlock, so this refuses instead of waiting. Only a
    write nested inside another (a rollup refresh) can get here, and only
    when the schemas changed between the outer write planning its locks and
    the inner one running; the rollup refresh is best-effort and skips."""


class LockedCheckWriteError(RuntimeError):
    """A locked check (or something it called) tried to write. A check runs
    holding locks other writers wait on; it reads, decides and returns."""


# 63: the wire name for the content fingerprint. ETag-shaped -- opaque to
# callers, compared for equality only, never parsed, never a schema field.
REV_FIELD = "_rev"


def compute_record_rev(record: Mapping[str, Any]) -> str:
    """Return an opaque content fingerprint of a record's field values.

    SERVER-SIDE ONLY: unkeyed, so anyone holding it can test a guess of any
    field in the row. Never hand it to a caller who may not read the whole
    row; a client gets client_record_rev. Package code may use it for its
    own compare-and-set (``expected_rev``) and the record API for
    ``judged_rev``.

    The version signal for optimistic concurrency (63): a deterministic
    hash of the record's current fields, computed for free from the
    surfaced/projected row already in hand on every read and, inside the
    write lock, from the freshly-read row at update time -- no stored
    column, no migration, works retroactively on every record. Excludes
    REV_FIELD itself so echoing a read's ``_rev`` back into a full-record
    round-trip never changes the fingerprint. Sorted keys + a stable JSON
    encoding so serialization noise (key order, whitespace) never makes two
    logically-identical records disagree. ``default=str`` keeps mixed-type
    surfaced values (extra-blob JSON: ints, lists) hashable deterministically.
    """
    payload = json.dumps(
        {k: v for k, v in record.items() if k != REV_FIELD},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# The `_rev` a CLIENT is given is not compute_record_rev. That one is an
# unkeyed hash of the whole stored row, hidden fields included, so a caller
# who could see every other field of a row could hash each candidate value
# of a hidden one (a salary band A/B/C, a status) and compare: the rev was an
# oracle for the field it was meant to say nothing about. The client rev is
# an HMAC over the same full row (and the collection), keyed with a secret
# only this box holds, so nobody outside can compute or test one. It still
# changes whenever any stored field changes -- hidden ones included -- so an
# If-Match still means "the row I read is the row on disk", exactly as
# strict as before. compute_record_rev stays what the server's own checks
# (`judged_rev`, storage-level `expected_rev`) compare; it never leaves the
# server.
REV_KEY_DIR = "record_rev"
REV_KEY_FILE = "secret.key"
_REV_KEY_DOMAIN = b"dbbasic-record-rev-v1\x00"
_REV_KEYS: dict[str, bytes] = {}
_REV_KEYS_LOCK = threading.Lock()


def _record_rev_key(base_dir: Path | str) -> bytes:
    """This box's revision key: 32 random bytes in
    ``<data dir>/record_rev/secret.key`` (0600 in a 0700 directory), made on
    first use and read from the file ever after, so a restart and every
    worker process sharing the data dir agree. Outside every directory a
    backup copies, like the exchange signing key. Made under a temporary
    name and linked into place, so two workers racing to make it both end
    up reading the one that won, and nobody reads a half-written file."""
    folder = Path(base_dir) / REV_KEY_DIR
    cache_key = str(folder.absolute())
    cached = _REV_KEYS.get(cache_key)
    if cached is not None:
        return cached
    with _REV_KEYS_LOCK:
        cached = _REV_KEYS.get(cache_key)
        if cached is not None:
            return cached
        path = folder / REV_KEY_FILE
        if not path.exists():
            folder.mkdir(parents=True, exist_ok=True)
            os.chmod(folder, 0o700)
            temp = folder / f".{REV_KEY_FILE}.{os.getpid()}.{os.urandom(4).hex()}"
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, os.urandom(32).hex().encode("ascii"))
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                os.link(temp, path)
            except FileExistsError:
                pass  # another worker made it first: use theirs
            finally:
                temp.unlink(missing_ok=True)
        text = path.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[0-9a-f]{64}", text):
            # Fail closed: a damaged key would otherwise mean revs nobody
            # can check, or a key an outsider could guess.
            raise RuntimeError(f"The record revision key {path} is damaged; "
                               f"delete it and restart (every held _rev then 409s once).")
        key = bytes.fromhex(text)
        _REV_KEYS[cache_key] = key
        return key


def client_record_rev(
    collection: str, record: Mapping[str, Any], *, base_dir: Path | str = DEFAULT_DATA_DIR
) -> str:
    """The opaque ``_rev`` a caller is given for a row (GET, a list's
    ``revs``, an update's answer) and sends back as ``If-Match``.

    Over the full stored row like compute_record_rev (same inputs, REV_FIELD
    excluded), plus the collection, keyed with this box's secret
    (_record_rev_key). It reveals that a row changed and nothing about what
    it holds: it cannot be recomputed from a guess, and two rows never share
    one (the id and collection are in it)."""
    payload = json.dumps(
        [collection, {k: v for k, v in record.items() if k != REV_FIELD}],
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    return hmac.new(_record_rev_key(base_dir), _REV_KEY_DOMAIN + payload.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def _client_rev_matches(
    collection: str, record: Mapping[str, Any], given: str, *, base_dir: Path | str
) -> bool:
    return hmac.compare_digest(
        client_record_rev(collection, record, base_dir=base_dir).encode("ascii"),
        given.encode("utf-8", "surrogatepass"))


def _refuse_unjudged_row(
    collection: str, record_id: str, locked: Mapping[str, Any], judged_rev: str | None
) -> None:
    """Raise RecordChangedError when the row read under the write lock is not
    the row (by compute_record_rev) the caller's gates judged."""
    if judged_rev is not None and compute_record_rev(locked) != judged_rev:
        raise RecordChangedError(
            f"Record {collection}/{record_id} changed while this request was being "
            f"checked; read it again and retry."
        )


def validate_record_id(record_id: str) -> bool:
    """Return True when a record id is route-safe."""
    if not isinstance(record_id, str):
        return False
    return bool(_RECORD_ID_RE.fullmatch(record_id))


def normalize_record_payload(payload: dict[str, Any], *, require_id: bool = False) -> dict[str, str]:
    """Return a TSV-safe record payload with scalar values converted to strings."""
    return _normalize_record_payload(payload, require_id=require_id)


def list_collection_records(
    collection: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
    limit: int = DEFAULT_RECORD_LIMIT,
    offset: int = 0,
    where: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a paginated record list for one collection.

    Copies only the window (records[offset:offset + limit]) rather than
    the whole collection first: callers of a paginated list only ever
    consume a small page, and copying every record before slicing it away
    (the straightforward implementation) dominates cost on large
    collections for a window that is thrown away 99% copied. `total` is
    computed from the cache's own record count, not from the copied
    window.

    `where` (plan/vocabulary/58-query-filter-spec.md) is an optional
    normalized field filter, evaluated with `filter_records` -- see there
    for the shape. It is purely a field filter with no permission
    awareness of its own: callers that also need row-level permission
    filtering (object_server's HTTP/MCP surfaces) apply that FIRST and
    pass only the already-permitted records through the same evaluator
    (`filter_records`), so a field filter can only narrow what a caller
    already decided is readable, never widen it -- this function's own
    `where` follows the identical narrow-only contract, just without a
    row filter of its own to narrow. When `where` is given, the windowing
    optimization above no longer applies (a filtered window can't be
    known without first testing every row), so the whole collection is
    read and filtered before slicing -- same O(rows) cost as any other
    full-collection read (see 58's Storage section).
    """
    _ensure_collection_known(collection, base_dir=base_dir, roots=roots)
    _validate_page(limit=limit, offset=offset)

    records_ref = _cached_records_ref(collection, base_dir=base_dir)
    extra_names = _extra_field_names(collection, base_dir=base_dir, roots=roots)

    if where:
        matching = [
            _surface_extra(dict(record), extra_names=extra_names)
            for record in records_ref
            if object_permissions.record_matches_filter(
                record, where, object_permissions.PermissionSubject.anonymous()
            )
        ]
        total = len(matching)
        window = matching[offset:offset + limit]
        return _build_records_payload(collection, window, total=total, limit=limit, offset=offset)

    total = len(records_ref)
    # Copy + surface only the window's records: entries in `records_ref`
    # are the module cache's own dicts (see _RECORDS_CACHE ALIASING
    # SAFETY above) and _surface_extra mutates its argument in place, so
    # each must be copied before use -- but only the rows inside the
    # window, never the rest of the collection.
    window = [
        _surface_extra(dict(record), extra_names=extra_names)
        for record in records_ref[offset:offset + limit]
    ]
    return _build_records_payload(collection, window, total=total, limit=limit, offset=offset)


def filter_records(
    records: Iterable[Mapping[str, Any]],
    where: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Return the subset of `records` matching a normalized field filter.

    Pure and in-memory: no read, no schema/permission awareness of its
    own. Reuses `object_permissions.record_matches_filter` -- the same
    flat-condition evaluator that backs guarded transitions and
    permission row filters -- so there is exactly one filter evaluator in
    the codebase (plan/vocabulary/58-query-filter-spec.md).

    Callers that also apply a permission row filter MUST do so first and
    pass only its output here: this function can only remove rows from
    what it is given, never add any back, so "row filter's output is
    this function's input" is what structurally guarantees a field
    filter can narrow the readable set but never widen it (58's
    Permissions Posture).
    """
    if not where:
        return [dict(record) for record in records]
    anonymous = object_permissions.PermissionSubject.anonymous()
    return [
        dict(record)
        for record in records
        if object_permissions.record_matches_filter(record, where, anonymous)
    ]


_ORDERED_FILTER_OPERATORS = frozenset({"gte", "lte", "gt", "lt"})
_ORDERED_FILTERABLE_TYPES = _INTEGER_TYPES | _FLOAT_TYPES | {"date", "datetime", "timestamp"}


def normalize_filter_value(field: dict[str, Any] | None, op: str, value: str) -> str:
    """Validate one query-filter condition's value against a schema field
    and return its canonical stored-string form.

    `field` is the schema field definition (or None for a schemaless/
    derived collection, which has no type to validate against and is
    treated as permissive -- consistent with every other schema-optional
    check in this module). Raises InvalidRecordPayloadError -- the same
    exception schema validation already raises -- naming the field on a
    bad type, or on an ordered operator (gte/lte/gt/lt) against a field
    type that doesn't support ordered comparison (58 restricts those to
    date/datetime/integer/number fields). Reuses `_validate_field_type`,
    the same per-type parser create/update already validates against, so
    there is exactly one value-type validator, not a second one for
    filters.

    A boolean field's value is normalized to "true"/"false" -- the same
    canonical form `_canonicalize_schema_values` stores on write -- so an
    `eq`/`ne` filter written as `?is_public=1` still string-matches a
    stored "true" rather than silently never matching.
    """
    if field is None:
        return value

    name = field.get("name", "")
    field_type = str(field.get("type") or "text").lower()
    if op in _ORDERED_FILTER_OPERATORS and field_type not in _ORDERED_FILTERABLE_TYPES:
        raise InvalidRecordPayloadError(
            f"Record field '{name}' does not support operator '{op}' "
            f"(only date, datetime, integer, and number fields support "
            f"ordered comparison)"
        )
    _validate_field_type(field, value)
    if field_type in _BOOLEAN_TYPES:
        return "true" if _parse_boolean(value, field_name=name) else "false"
    return value


def read_collection_records(
    collection: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> list[dict[str, str]]:
    """Return all records for one known collection."""
    _ensure_collection_known(collection, base_dir=base_dir, roots=roots)
    records = _read_collection_records(collection, base_dir=base_dir)
    extra_names = _extra_field_names(collection, base_dir=base_dir, roots=roots)
    return [_surface_extra(record, extra_names=extra_names) for record in records]


def read_collection_records_head(
    collection: str,
    limit: int,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> tuple[list[dict[str, str]], bool]:
    """The first ``limit`` records of a known collection, and whether more
    follow. For a bounded report (object_policy_diff's combining switch
    report): only those rows are copied and surfaced. The file itself is
    read through the shared records cache, as every reader reads it -- an
    append-mode file folds later updates into earlier rows, so its first N
    lines are not its first N records."""
    _ensure_collection_known(collection, base_dir=base_dir, roots=roots)
    records = _cached_records_ref(collection, base_dir=base_dir)
    extra_names = _extra_field_names(collection, base_dir=base_dir, roots=roots)
    head = [_surface_extra(dict(record), extra_names=extra_names) for record in records[:max(limit, 0)]]
    return head, len(records) > limit


def read_collection_records_where(
    collection: str,
    field: str,
    value: Any,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> list[dict[str, str]]:
    """Return the records whose `field` equals `value`, in file order:
    exactly `[r for r in read_collection_records(...) if r.get(field) ==
    value]`, without copying (or even looking at) every other row.

    For a caller that wants one user's handful of rows out of a collection
    that grows with the number of users. The server resolves a signed-in
    user's project grants, owned projects and record shares this way two to
    five times per request, and read_collection_records copied the whole of
    all three collections each time (about 1.5 ms of a 1.8 ms record read
    at 1,000 users).

    Not a cache of its own. The rows come from the current records snapshot
    and the candidates from that same entry's field index (see FIELD INDEX
    and _plan_snapshot: one _cache_entry call, positions only ever applied
    to the list they were computed from), so a file changed on disk by any
    writer is seen on the very next call, exactly as by
    read_collection_records. Every candidate is tested again with `==`, so
    the index can only make the answer cheaper, never different. Without an
    index (a collection too large to cache, a value that is not a string,
    or a `store: extra` field, whose value exists only on the surfaced
    copy) every row is tested, as before. Same calls in the same order as
    read_collection_records, so the same errors at the same points.
    """
    groups = (((((field, (value,)),),),) if type(value) is str else None)
    records_ref, extra_names, positions = _plan_snapshot(
        collection, groups, base_dir=base_dir, roots=roots
    )
    if field in extra_names:
        surfaced = (_surface_extra(dict(record), extra_names=extra_names) for record in records_ref)
        return [record for record in surfaced if record.get(field) == value]
    candidates = records_ref if positions is None else [records_ref[p] for p in positions]
    # `records_ref` is the module cache's own list of its own dicts (ALIASING
    # SAFETY above): read here, copied before anything leaves.
    return [
        _surface_extra(dict(record), extra_names=extra_names)
        for record in candidates
        if record.get(field) == value
    ]


def read_collection_records_for_plan(
    collection: str,
    groups: Sequence[Sequence[Sequence[tuple[str, Any]]]] | None,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> tuple[list[dict[str, str]], bool]:
    """Return the records a row-filter plan asks for, in file order.

    `groups` is `object_permissions.RowFilterPlan.groups`: equality lookups
    whose rows are a superset of what a subject may read. Returns
    `(records, narrowed)`:

    - `narrowed` True: `records` are exactly the candidate rows, copied and
      surfaced the way read_collection_records returns them, in the order
      they have in the collection. The caller still runs the permission
      engine on each one; this only decides which rows it has to look at.
    - `narrowed` False: `records` is every row -- exactly what
      read_collection_records returns -- because `groups` is None (the
      planner's own fallback), the collection is too large to be in
      _RECORDS_CACHE (over DBBASIC_RECORDS_CACHE_MAX_ROWS, so there is no
      index), some rule's every lookup is on a field that cannot be indexed
      (a `store: extra` field), or anything went wrong while resolving the
      lookups.

    Raises exactly what read_collection_records raises, at the same points.
    """
    records_ref, extra_names, positions = _plan_snapshot(
        collection, groups, base_dir=base_dir, roots=roots
    )
    # Copy before surfacing: `records_ref` is the module cache's own list of
    # its own dicts (ALIASING SAFETY above) and _surface_extra mutates.
    if positions is None:
        return [
            _surface_extra(dict(record), extra_names=extra_names) for record in records_ref
        ], False
    return [
        _surface_extra(dict(records_ref[position]), extra_names=extra_names)
        for position in positions
    ], True


def read_collection_records_and_candidates(
    collection: str,
    groups: Sequence[Sequence[Sequence[tuple[str, Any]]]] | None,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> tuple[list[dict[str, str]], list[int] | None]:
    """Return EVERY record (exactly what read_collection_records returns)
    plus the plan's candidate positions into that same list, or None where
    read_collection_records_for_plan would not have narrowed.

    For a caller that wants to compare the full scan with the index
    (object_server's shadow mode): both views come from the one snapshot,
    so a write landing between "read all" and "read candidates" cannot
    show up as a difference that is not there.
    """
    records_ref, extra_names, positions = _plan_snapshot(
        collection, groups, base_dir=base_dir, roots=roots
    )
    return [
        _surface_extra(dict(record), extra_names=extra_names) for record in records_ref
    ], positions


def _plan_snapshot(
    collection: str,
    groups: Sequence[Sequence[Sequence[tuple[str, Any]]]] | None,
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> tuple[list[dict[str, str]], set[str], list[int] | None]:
    """(cached records list, extra field names, candidate positions | None).

    ONE SNAPSHOT. The rows and the index come from a single _cache_entry
    call: positions are computed from, and only ever applied to, the
    records list returned here. The alternative -- read the rows, then ask
    for an index a moment later -- pairs positions from a newer entry with
    an older list after a concurrent write. The engine would still refuse
    anything not allowed, but rows would go missing for that request.

    Same calls in the same order as read_collection_records, so the same
    errors surface at the same points. The returned list is the module
    cache's own: callers copy (see the two public readers above).
    """
    _ensure_collection_known(collection, base_dir=base_dir, roots=roots)
    path = collection_records_file(collection, base_dir=base_dir)
    _fields, records_ref, id_index_ref = _cache_entry(collection, path)
    extra_names = _extra_field_names(collection, base_dir=base_dir, roots=roots)

    positions: list[int] | None = None
    if groups is not None:
        try:
            lookup = _field_index_lookup(path, records_ref, id_index_ref, extra_names)
            if lookup is not None:
                positions = candidate_positions(groups, lookup)
        except Exception:  # noqa: BLE001 - an index problem must never change a response
            positions = None
    return records_ref, extra_names, positions


def candidate_positions(
    groups: Sequence[Sequence[Sequence[tuple[str, Any]]]],
    buckets_for: Callable[[str], Any],
) -> list[int] | None:
    """Resolve a row-filter plan against per-field buckets.

    `buckets_for(field)` returns that field's `{value: positions}` mapping
    (anything with `.get`), or None when the field cannot be indexed.
    Returns the ascending positions of every candidate row, or None when
    the plan cannot be narrowed (some group has no option whose every field
    is indexable): the caller then looks at every row.

    Per group, the option with the fewest rows is used -- each option alone
    is a superset of what the group can allow (see RowFilterPlan), so this
    choice affects cost only, never the result. Ascending order is what
    keeps a narrowed list in the collection's own row order.
    """
    chosen: list[Sequence[int]] = []
    for group in groups:
        best: list[Sequence[int]] | None = None
        best_size = 0
        for option in group:
            lists: list[Sequence[int]] | None = []
            for field, values in option:
                buckets = buckets_for(field)
                if buckets is None:
                    lists = None
                    break
                for value in values:
                    found = buckets.get(value)
                    if found:
                        lists.append(found)
            if lists is None:
                continue
            size = sum(len(found) for found in lists)
            if best is None or size < best_size:
                best, best_size = lists, size
        if best is None:
            return None
        chosen.extend(best)

    positions: set[int] = set()
    for found in chosen:
        positions.update(found)
    return sorted(positions)


def collection_records_payload(
    collection: str,
    records: list[dict[str, str]],
    *,
    limit: int = DEFAULT_RECORD_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    """Return the standard paginated record-list payload shape.

    Takes a full records list and slices the window out of it here --
    unlike list_collection_records, which slices before copying. This
    public entry point's contract is "you already have the full list";
    callers (e.g. object_server's search/permission-filtered list paths)
    rely on that.
    """
    _validate_page(limit=limit, offset=offset)
    total = len(records)
    window = records[offset:offset + limit]
    return _build_records_payload(collection, window, total=total, limit=limit, offset=offset)


def _build_records_payload(
    collection: str,
    window: list[dict[str, str]],
    *,
    total: int,
    limit: int,
    offset: int,
) -> dict[str, Any]:
    return {
        "collection": collection,
        "records": window,
        "count": len(window),
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(window) < total,
    }


def get_collection_record(
    collection: str,
    record_id: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> dict[str, Any]:
    """Return one record by its ``id`` column."""
    _ensure_collection_known(collection, base_dir=base_dir, roots=roots)
    if not validate_record_id(record_id):
        raise InvalidRecordIdError(f"Invalid record id: {record_id}")

    extra_names = _extra_field_names(collection, base_dir=base_dir, roots=roots)
    path = collection_records_file(collection, base_dir=base_dir)
    # _fast_record_lookup tries the warm cache, then (append mode, over
    # the cache's row threshold) the id->offset sidecar, before falling
    # back to a full fold -- see its docstring. `existing_row`, when
    # returned, is always already a fresh, independent copy.
    _, exists, existing_row, _, _ = _fast_record_lookup(
        collection, path, record_id, need_row=True
    )
    if not exists:
        raise RecordNotFoundError(f"Record not found: {collection}/{record_id}")

    return _surface_extra(existing_row, extra_names=extra_names)


def _run_row_check(row_check: Callable[[Mapping[str, Any]], str | None] | None,
                   row: Mapping[str, Any]) -> None:
    """``row_check`` (a create's or update's) on the row exactly as it would
    be stored, after defaults, computed fields and canonical values: a
    refusal message raises RowRefusedError and nothing is written. The
    record API passes one so a require rule is judged on the final row, not
    only on the row its gates saw before the pre-write hook ran."""
    if row_check is None:
        return
    refusal = row_check(dict(row))
    if refusal is not None:
        raise RowRefusedError(refusal)


def create_collection_record(
    collection: str,
    record: dict[str, Any],
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
    actor: str | None = None,
    preserve_read_only: bool = False,
    allow_computed_submission: bool = False,
    record_changes: bool = True,
    row_check: Callable[[Mapping[str, Any]], str | None] | None = None,
    transition_subject: object_permissions.PermissionSubject | None = None,
    transition_policy: object_permissions.PermissionPolicy | None = None,
) -> dict[str, str]:
    """Append one record to a collection TSV and return the stored row.

    ``transition_subject`` / ``transition_policy``: as on update. With a
    subject, a state field created anywhere but its default is judged as
    the move default -> value (_validate_create_transitions); without one
    (a trusted, storage-level create) it may start in any value its enum
    allows.

    `record_changes=False` skips the change-log entry, and exists for
    exactly one caller shape: a full recompute writing DERIVED rows. A
    rollup target's history is not "who did what" -- it is the source
    collection plus the definition, both of which are still there, so the
    log adds nothing anyone could audit while costing one entry per row
    per pass, forever. One such log reached 944MB describing a collection
    of 1818 rows, and the activity feed that reads every log stopped
    finishing. Do NOT reach for this to make an ordinary write quieter:
    a write nobody can trace is the thing the log exists to prevent.

    Every successful write is durably attributed here (universal
    attribution -- every mutation, on every path, emits a record change).
    ``actor`` identifies who/what caused the write; callers that omit it
    are logged as ``"unattributed"`` rather than silently skipped, so gaps
    stay visible instead of disappearing. See object_record_changes for
    the append itself and its recursion note.

    ``preserve_read_only``: an ordinary write (client-submitted payload)
    may never set a ``read_only`` field (e.g. a schema's ``created_at``) --
    the server owns it, per ``_apply_auto_created_at``. A bulk loader
    replaying another system's history (object_import.py) legitimately
    needs to carry that system's own ``created_at`` through instead of
    stamping "now", which is exactly what a hand-typed form must never be
    able to do. Setting this narrows, not removes, the read-only
    protection: a genuinely ``computed`` field (a server-derived formula,
    not just a field the client shouldn't touch) still rejects a
    client-submitted value regardless of this flag -- see
    ``_validate_record_against_schema``. Trusted, explicit, opt-in callers
    only; never wired to an HTTP request payload.

    ``allow_computed_submission`` is the narrower sibling ``preserve_read_only``
    deliberately does not grant: a field marked ``computed`` (e.g. a rollup
    target's metric columns, ``plan/vocabulary/14-rollup-spec.md``) is meant
    to hold a server-derived formula's result, and no HTTP-facing caller
    should ever be able to write one directly. The one legitimate writer is
    the block that owns the derivation itself (the rollup daemon pass
    writing its own computed metric columns into its own target row) --
    trusted, explicit, opt-in, same posture as ``preserve_read_only``, never
    wired to a request payload.
    """
    _refuse_write_in_check(collection)
    # A follower holds this collection read-only (object_replication).
    object_replication.refuse_follower_write(collection)
    _ensure_collection_known(collection, base_dir=base_dir, roots=roots)
    extra_names = _extra_field_names(collection, base_dir=base_dir, roots=roots)
    clean = _normalize_record_payload(record, require_id=True)
    record_id = clean["id"]
    if not validate_record_id(record_id):
        raise InvalidRecordIdError(f"Invalid record id: {record_id}")
    submitted_fields = frozenset(clean)
    clean = _apply_schema_defaults(collection, clean, base_dir=base_dir, roots=roots)
    _check_field_storable(clean)
    clean = _apply_auto_created_at(collection, clean, submitted_fields, base_dir=base_dir, roots=roots)
    clean = _apply_computed_fields(collection, clean, base_dir=base_dir, roots=roots)
    _validate_record_against_schema(
        collection,
        clean,
        submitted_fields=submitted_fields,
        base_dir=base_dir,
        roots=roots,
        allow_read_only_submission=preserve_read_only,
        allow_computed_submission=allow_computed_submission,
    )
    clean = _canonicalize_schema_values(collection, clean, base_dir=base_dir, roots=roots)
    # Before the locked checks, as an update orders it (map, then row_check,
    # then locked_checks): a refused move is the map's answer.
    _validate_create_transitions(collection, clean, base_dir=base_dir, roots=roots,
                                subject=transition_subject, policy=transition_policy)
    final_row = dict(clean)  # as row_check judges it: before extra fields go to the blob
    clean = _route_extra(clean, existing_blob={}, extra_names=extra_names)

    path = collection_records_file(collection, base_dir=base_dir)
    checks, check_locks, rollup_parents = _write_checks_plan(
        collection, base_dir=base_dir, roots=roots)
    with _check_locks(check_locks, base_dir=base_dir, collection=collection), \
            _records_file_lock(path):
        _journal_settle(collection, path, base_dir=base_dir, roots=roots)
        # _fast_record_lookup resolves the duplicate check via the
        # cheapest source available: warm cache, then (append mode, over
        # threshold) the id->offset sidecar -- neither of which needs a
        # full fold or a copy of every existing record. `records_ref`/
        # `id_index_ref` are the module cache's own uncopied objects when
        # sourced from the cache (or a forced full fold below) -- fine to
        # read (the O(1) duplicate check already happened above) or
        # capture in a closure that builds a fresh copy lazily, only if a
        # full rewrite turns out to be needed (see _persist_write's
        # folded_records_fn). Skipping an eager copy of every existing
        # record is what keeps a fast-append create O(1) rather than
        # O(n): an `any(row.get("id") == ... for row in records)` linear
        # scan plus a full deep-copy of every existing record were,
        # together, the dominant cost of a "fast" append in an earlier
        # version of this function -- and, before the sidecar, the O(n)
        # fold itself was the dominant cost above the cache's row
        # threshold.
        #
        # In append mode, "exists" reflects the last-wins-by-id folded
        # view either way (a deleted id is absent, so a create can reuse
        # it -- resurrection), same as classic mode's index, which never
        # indexes a stale/removed row.
        fields, exists, _, records_ref, id_index_ref = _fast_record_lookup(
            collection, path, record_id, need_row=False
        )
        if exists:
            raise DuplicateRecordIdError(f"Record already exists: {collection}/{record_id}")
        # The caller's require rules on the row exactly as it will be
        # stored, under the lock like every other check of this write.
        _run_row_check(row_check, final_row)

        # Schema `unique` constraints: checked here, under the lock, against
        # the rows as they are now -- the one place a duplicate check is
        # atomic with the write it guards. Raises before anything is written.
        unique_index = _check_unique_constraints(
            collection, path, record_id=record_id, old_row=None, new_row=clean,
            records_ref=records_ref, base_dir=base_dir, roots=roots,
        )
        # Schema `locked_checks`: called here, holding their check locks and
        # this file lock, so what they read cannot move before the append.
        if checks:
            _run_locked_checks(
                checks, collection, "create", existing=None,
                record=_surface_extra(dict(clean), extra_names=extra_names),
                base_dir=base_dir, roots=roots,
            )

        merged_fields = _merge_fields(fields, clean)

        def build_folded_records() -> list[dict[str, str]]:
            if records_ref is not None:
                records = [dict(existing) for existing in records_ref]
            else:
                # Sidecar-sourced lookup: no full record list was ever
                # built. Only reached on a rare full-rewrite path (new
                # field / pending auto-compaction / mode transition), so
                # paying one full fold here -- unavoidable, a full
                # rewrite needs the complete record set -- doesn't
                # regress the fast steady-state append this whole path
                # exists to keep O(1).
                _, full_records, _ = _cache_entry(collection, path)
                records = [dict(existing) for existing in full_records]
            records.append(clean)
            return records

        journal_items, change_entry = _journal_record_items(
            collection, action="create", record_id=record_id, before=None,
            after=lambda: _project_record(clean, merged_fields), fields=merged_fields,
            record_changes=record_changes, actor=actor,
            change_rows=lambda after: (None, _surface_extra(dict(after), extra_names=extra_names)),
        )
        with _journalled_write(collection, path, base_dir=base_dir, roots=roots,
                               items=journal_items):
            _persist_write(
                collection,
                path,
                base_dir=base_dir,
                roots=roots,
                prior_fields=fields,
                merged_fields=merged_fields,
                folded_records_fn=build_folded_records,
                delta_row=clean,
                delta_op=OP_UPSERT,
                delta_id=record_id,
            )
        _commit_unique_index(unique_index, path, record_id=record_id, old_row=None, new_row=clean)
        result = _surface_extra(_project_record(clean, merged_fields), extra_names=extra_names)
        if change_entry is not None:
            object_record_changes.write_record_change(change_entry, base_dir=base_dir)
        elif record_changes:
            object_record_changes.append_record_change(
                collection=collection,
                record_id=record_id,
                action="create",
                before=None,
                after=result,
                actor=actor or "unattributed",
                correlation_id=object_correlation.current_correlation_id(),
                base_dir=base_dir,
            )
        _recompute_rollups_for_source(collection, [result], base_dir=base_dir, roots=roots,
                                      parents=rollup_parents)
        return result


def update_collection_record(
    collection: str,
    record_id: str,
    changes: dict[str, Any],
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
    actor: str | None = None,
    transition_subject: object_permissions.PermissionSubject | None = None,
    transition_policy: object_permissions.PermissionPolicy | None = None,
    preserve_read_only: bool = False,
    allow_computed_submission: bool = False,
    expected_rev: str | None = None,
    record_changes: bool = True,
    judged_rev: str | None = None,
    expected_client_rev: str | None = None,
    row_check: Callable[[Mapping[str, Any]], str | None] | None = None,
    operator: bool = False,
) -> dict[str, str]:
    """Update one existing record by id and return the stored row.

    See create_collection_record for the attribution contract: every
    successful update is durably attributed, defaulting to
    ``"unattributed"`` when the caller doesn't identify itself.

    ``transition_subject`` is optional and only affects schema-declared
    transition guards (see _validate_field_transitions). The HTTP update
    path resolves the request subject once permissions have already run
    and passes it through here; direct library callers (daemon, CLI,
    tests) that don't pass one are trusted callers -- guarded moves are
    still checked for validity, just not for who is making them.
    ``transition_policy`` is the policy a guard's ``principal`` (DRON A6)
    reads the subject's policy-assigned roles from; without one only the
    roles the subject carries count (fewer roles, never more).

    ``preserve_read_only``/``allow_computed_submission`` mirror
    create_collection_record's own flags, same "trusted, explicit, opt-in,
    never wired to a request payload" posture -- an update needs them too,
    e.g. the rollup daemon pass (plan/vocabulary/14-rollup-spec.md) stamping
    a definition's read-only ``last_computed_at`` and a target row's
    computed metric columns on every recompute.

    ``expected_rev`` is 63's optimistic-concurrency precondition
    (plan/vocabulary/63-concurrency-spec.md): when supplied, the freshly-read
    row's compute_record_rev is compared against it INSIDE the write lock,
    before any validation or write; a mismatch raises VersionConflictError
    and nothing is written. ``None`` (the default) means last-write-wins,
    exactly as before -- the precondition is opt-in per write, never
    mandatory. Because the check runs after the lock is held and reads the
    same post-lock row every writer serializes behind, two racing updates
    to the same record resolve as "first wins, second sees the changed row
    and 409s" rather than a silent clobber -- see the spec's worked example.

    ``expected_client_rev`` is the same precondition for a rev a CLIENT
    sent (``If-Match``): compared, at the same point, against
    client_record_rev of the row under the lock. The record API passes a
    client's value here and never as ``expected_rev``, so an unkeyed guess
    can never be tested by whether a write 409s.

    ``judged_rev`` is the server's own precondition, always on when given
    and independent of the concurrency flag: the compute_record_rev of the
    row a caller's permission gates were decided on, before this lock. A
    row under the lock that differs raises RecordChangedError and nothing
    is written (see that class).
    """
    _refuse_write_in_check(collection)
    # A follower holds this collection read-only (object_replication).
    object_replication.refuse_follower_write(collection)
    _ensure_collection_known(collection, base_dir=base_dir, roots=roots)
    if not validate_record_id(record_id):
        raise InvalidRecordIdError(f"Invalid record id: {record_id}")
    extra_names = _extra_field_names(collection, base_dir=base_dir, roots=roots)

    clean = _normalize_record_payload(changes, require_id=False)
    if "id" in clean and clean["id"] != record_id:
        raise InvalidRecordPayloadError("Record id cannot be changed")
    submitted_fields = frozenset(clean)

    path = collection_records_file(collection, base_dir=base_dir)
    checks, check_locks, rollup_parents = _write_checks_plan(
        collection, base_dir=base_dir, roots=roots)
    with _check_locks(check_locks, base_dir=base_dir, collection=collection), \
            _records_file_lock(path):
        _journal_settle(collection, path, base_dir=base_dir, roots=roots)
        # See the matching comment in create_collection_record: this
        # resolves via warm cache, then (append mode, over threshold) the
        # id->offset sidecar, before a full fold -- see
        # _fast_record_lookup. `existing_row` is always already a fresh,
        # independent copy. When sourced from the cache (or a forced full
        # fold below), id_index_ref is first-occurrence-wins
        # (_build_id_index), same as the linear scan this replaces, so
        # this changes nothing about WHICH row a duplicate-id file
        # resolves to.
        fields, exists, existing_row, records_ref, id_index_ref = _fast_record_lookup(
            collection, path, record_id, need_row=True
        )
        if not exists:
            raise RecordNotFoundError(f"Record not found: {collection}/{record_id}")

        existing_blob = _parse_extra_blob(existing_row.get(EXTRA_FIELD))
        existing = _surface_extra(existing_row, extra_names=extra_names)

        # 63: the precondition, checked against the row just read under the
        # lock (the freshest possible state -- not the caller's earlier
        # pre-lock read, which may be stale by now). `existing` is the same
        # surfaced representation get_collection_record returns and the read
        # side fingerprints, so the two `_rev` values are computed over
        # identical inputs. Runs before any validation/write: a mismatch is
        # a clean no-op.
        if expected_rev is not None and compute_record_rev(existing) != expected_rev:
            raise VersionConflictError(
                f"Record {collection}/{record_id} has changed since it was read "
                f"(expected _rev {expected_rev!r})."
            )
        if expected_client_rev is not None and not _client_rev_matches(
                collection, existing, expected_client_rev, base_dir=base_dir):
            raise VersionConflictError(
                f"Record {collection}/{record_id} has changed since it was read "
                f"(expected _rev {expected_client_rev!r})."
            )
        _refuse_unjudged_row(collection, record_id, existing, judged_rev)

        updated = dict(existing)
        updated.update(clean)
        updated["id"] = record_id
        updated = _apply_computed_fields(collection, updated, base_dir=base_dir, roots=roots)
        _validate_record_against_schema(
            collection,
            updated,
            submitted_fields=submitted_fields,
            base_dir=base_dir,
            roots=roots,
            allow_read_only_submission=preserve_read_only,
            allow_computed_submission=allow_computed_submission,
            existing=existing,
        )
        _check_field_storable(updated)
        # Canonical first (DRON A6 review, LOW-1): a move is judged on the
        # value it will store, so "yes" on a boolean is the move to "true"
        # and meets that move's guard, not an unguarded "yes" entry.
        updated = _canonicalize_schema_values(
            collection, updated, base_dir=base_dir, roots=roots
        )
        _validate_field_transitions(
            collection,
            existing,
            updated,
            base_dir=base_dir,
            roots=roots,
            subject=transition_subject,
            policy=transition_policy,
            operator=operator,
        )
        _run_row_check(row_check, updated)
        # Schema `locked_when`: judged here, against the row just read under
        # the lock, not against whatever an earlier gate read. Before
        # _route_extra, while a `store: extra` field is still a top-level
        # value that can be compared like any other.
        lock_rules = _record_lock_rules(collection, base_dir=base_dir, roots=roots)
        if lock_rules:
            _check_record_locks(
                lock_rules, collection, record_id, existing, updated,
                submitted=submitted_fields, base_dir=base_dir, roots=roots,
            )
        updated = _route_extra(updated, existing_blob=existing_blob, extra_names=extra_names)
        # See the matching comment in create_collection_record. An update
        # that leaves a record's own key alone is never refused, so rows that
        # were duplicates before a constraint was declared stay editable.
        unique_index = _check_unique_constraints(
            collection, path, record_id=record_id, old_row=existing_row, new_row=updated,
            records_ref=records_ref, base_dir=base_dir, roots=roots,
        )
        # See the matching comment in create_collection_record. `existing`
        # is the row read under this lock, not a hook's earlier read.
        if checks:
            _run_locked_checks(
                checks, collection, "update", existing=existing,
                record=_surface_extra(dict(updated), extra_names=extra_names),
                base_dir=base_dir, roots=roots,
            )
        merged_fields = _merge_fields(fields, updated)

        def build_folded_records() -> list[dict[str, str]]:
            if records_ref is not None:
                records = [dict(existing_row) for existing_row in records_ref]
                records[id_index_ref[record_id]] = updated
            else:
                # Sidecar-sourced lookup -- see the matching comment in
                # create_collection_record's build_folded_records.
                _, full_records, full_id_index = _cache_entry(collection, path)
                records = [dict(existing_row) for existing_row in full_records]
                records[full_id_index[record_id]] = updated
            return records

        journal_items, change_entry = _journal_record_items(
            collection, action="update", record_id=record_id,
            before=lambda: _project_record(existing_row, fields),
            after=lambda: _project_record(updated, merged_fields), fields=merged_fields,
            record_changes=record_changes, actor=actor,
            change_rows=lambda after: (existing,
                                       _surface_extra(dict(after), extra_names=extra_names)),
        )
        with _journalled_write(collection, path, base_dir=base_dir, roots=roots,
                               items=journal_items):
            _persist_write(
                collection,
                path,
                base_dir=base_dir,
                roots=roots,
                prior_fields=fields,
                merged_fields=merged_fields,
                folded_records_fn=build_folded_records,
                delta_row=updated,
                delta_op=OP_UPSERT,
                delta_id=record_id,
            )
        _commit_unique_index(
            unique_index, path, record_id=record_id, old_row=existing_row, new_row=updated
        )
        result = _surface_extra(_project_record(updated, merged_fields), extra_names=extra_names)
        if change_entry is not None:
            object_record_changes.write_record_change(change_entry, base_dir=base_dir)
        elif record_changes:
            object_record_changes.append_record_change(
                collection=collection,
                record_id=record_id,
                action="update",
                before=existing,
                after=result,
                actor=actor or "unattributed",
                correlation_id=object_correlation.current_correlation_id(),
                base_dir=base_dir,
            )
        _recompute_rollups_for_source(
            collection, [existing, result], base_dir=base_dir, roots=roots,
            parents=rollup_parents,
        )
        return result


def delete_collection_record(
    collection: str,
    record_id: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
    actor: str | None = None,
    record_changes: bool = True,
    judged_rev: str | None = None,
) -> dict[str, str]:
    """Delete one existing record by id and return the removed row.

    See create_collection_record for the attribution contract: every
    successful delete is durably attributed, defaulting to
    ``"unattributed"`` when the caller doesn't identify itself.
    ``judged_rev``: as update_collection_record's.
    """
    _refuse_write_in_check(collection)
    # A follower holds this collection read-only (object_replication).
    object_replication.refuse_follower_write(collection)
    _ensure_collection_known(collection, base_dir=base_dir, roots=roots)
    if not validate_record_id(record_id):
        raise InvalidRecordIdError(f"Invalid record id: {record_id}")

    path = collection_records_file(collection, base_dir=base_dir)
    checks, check_locks, rollup_parents = _write_checks_plan(
        collection, base_dir=base_dir, roots=roots)
    with _check_locks(check_locks, base_dir=base_dir, collection=collection), \
            _records_file_lock(path):
        _journal_settle(collection, path, base_dir=base_dir, roots=roots)
        # See the matching comment in create_collection_record.
        # `existing_row` is already a fresh, independent copy -- safe to
        # hand back across the API as-is.
        fields, exists, existing_row, records_ref, id_index_ref = _fast_record_lookup(
            collection, path, record_id, need_row=True
        )
        if not exists:
            raise RecordNotFoundError(f"Record not found: {collection}/{record_id}")

        removed = existing_row
        if judged_rev is not None:
            _refuse_unjudged_row(
                collection, record_id,
                _surface_extra(dict(removed), extra_names=_extra_field_names(
                    collection, base_dir=base_dir, roots=roots)),
                judged_rev,
            )
        # Schema `locked_when`: a settled record is not removed either. See
        # the matching comment in update_collection_record.
        lock_rules = _record_lock_rules(collection, base_dir=base_dir, roots=roots)
        if lock_rules:
            _check_record_locks(
                lock_rules, collection, record_id,
                _surface_extra(
                    dict(removed),
                    extra_names=_extra_field_names(collection, base_dir=base_dir, roots=roots),
                ),
                None, submitted=frozenset(), base_dir=base_dir, roots=roots,
            )
        # A delete cannot violate a `unique` constraint, but it frees a key:
        # if this collection's unique index is current it is kept current
        # (None when there are no constraints, or no current index to keep).
        unique_index = _check_unique_constraints(
            collection, path, record_id=record_id, old_row=removed, new_row=None,
            records_ref=records_ref, base_dir=base_dir, roots=roots,
        )
        if checks:
            surfaced = _surface_extra(
                dict(removed),
                extra_names=_extra_field_names(collection, base_dir=base_dir, roots=roots),
            )
            _run_locked_checks(
                checks, collection, "delete", existing=surfaced, record=surfaced,
                base_dir=base_dir, roots=roots,
            )

        def build_folded_records() -> list[dict[str, str]]:
            if records_ref is not None:
                records = [dict(existing_row) for existing_row in records_ref]
                records.pop(id_index_ref[record_id])
            else:
                # Sidecar-sourced lookup -- see the matching comment in
                # create_collection_record's build_folded_records.
                _, full_records, full_id_index = _cache_entry(collection, path)
                records = [dict(existing_row) for existing_row in full_records]
                records.pop(full_id_index[record_id])
            return records

        journal_items, change_entry = _journal_record_items(
            collection, action="delete", record_id=record_id,
            before=lambda: _project_record(removed, fields), after=None, fields=fields,
            record_changes=record_changes, actor=actor,
            change_rows=lambda _after: (_project_record(removed, fields), None),
        )
        with _journalled_write(collection, path, base_dir=base_dir, roots=roots,
                               items=journal_items):
            _persist_write(
                collection,
                path,
                base_dir=base_dir,
                roots=roots,
                prior_fields=fields,
                merged_fields=fields,
                folded_records_fn=build_folded_records,
                delta_row=None,
                delta_op=OP_DELETE,
                delta_id=record_id,
            )
        _commit_unique_index(unique_index, path, record_id=record_id, old_row=removed, new_row=None)
        result = _project_record(removed, fields)
        if change_entry is not None:
            object_record_changes.write_record_change(change_entry, base_dir=base_dir)
        elif record_changes:
            object_record_changes.append_record_change(
                collection=collection,
                record_id=record_id,
                action="delete",
                before=result,
                after=None,
                actor=actor or "unattributed",
                correlation_id=object_correlation.current_correlation_id(),
                base_dir=base_dir,
            )
        _recompute_rollups_for_source(collection, [result], base_dir=base_dir, roots=roots,
                                      parents=rollup_parents)
        return result


def find_unique_violations(
    collection: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> list[dict[str, Any]]:
    """List the keys of the collection's schema `unique` constraints that
    more than one record already holds.

    Declaring a constraint over existing data does not clean it: rows that
    were duplicates stay, and only NEW holders of a key are refused (see
    _check_unique_constraints). This is the report to run before declaring
    one, or after, to see what a person still has to merge or delete. Each
    entry is {"fields", "scope", "values": {field: compared value}, "ids":
    [record ids, in row order]}; `values` are as compared (trimmed, and
    case-folded where the constraint says ignore_case), not as stored.
    Read-only, takes no lock, [] when there is nothing to report.
    """
    _ensure_collection_known(collection, base_dir=base_dir, roots=roots)
    constraints = _unique_constraints(collection, base_dir=base_dir, roots=roots)
    if not constraints:
        return []
    records = _cached_records_ref(collection, base_dir=base_dir)
    violations: list[dict[str, Any]] = []
    for constraint in constraints:
        names = [*constraint["fields"], *(constraint.get("scope") or [])]
        for key, held in _build_unique_map(constraint, records).items():
            if not isinstance(held, tuple):
                continue
            parts = key if isinstance(key, tuple) else (key,)
            violations.append({
                "fields": list(constraint["fields"]),
                "scope": list(constraint.get("scope") or []),
                "values": dict(zip(names, parts)),
                "ids": list(held),
            })
    return violations


def compact_collection(
    collection: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> dict[str, Any]:
    """Fold an append-mode collection's records file to its live rows only.

    Rewrites atomically via the same _write_collection_records path a
    plain write uses (temp file + replace), under the collection's file
    lock, keeping the `_op` column (every row becomes an upsert). Callable
    directly (this function), via POST /admin/collections/{collection}/
    compact (object_server.py), or automatically: Auto-compaction
    (_maybe_flag_auto_compact) causes a collection's next ordinary write
    to perform this same rewrite instead of a plain append, and the
    daemon's process_compactions (object_daemon.py) polls append_
    collection_stats and compacts any collection over its bloat/row
    thresholds on a timer (see docs/append-only-storage-design.md
    Compaction: "run on a schedule or when the superseded-row ratio
    passes a threshold — never inline in a request"). This function can
    also be called directly at any time, including on a classic-mode or
    never-written collection, where it is a correctly-reported no-op.

    Returns {"rows_before", "rows_after", "bytes_before", "bytes_after"}
    (row counts are physical rows on disk before/after; for a collection
    not currently in append physical format, before == after).
    """
    # Physical only, but a follower's files are the primary's to change.
    object_replication.refuse_follower_write(collection)
    _ensure_collection_known(collection, base_dir=base_dir, roots=roots)
    path = collection_records_file(collection, base_dir=base_dir)

    with _records_file_lock(path):
        _journal_settle(collection, path, base_dir=base_dir, roots=roots)
        try:
            bytes_before = path.stat().st_size
        except OSError:
            bytes_before = 0

        physical_header = _physical_header(path)
        if not physical_header or physical_header[0] != OP_FIELD:
            rows_before = len(_read_collection_records(collection, base_dir=base_dir))
            return {
                "rows_before": rows_before,
                "rows_after": rows_before,
                "bytes_before": bytes_before,
                "bytes_after": bytes_before,
            }

        with path.open(newline="") as handle:
            text = handle.read()
        folded_records, physical_row_count = _parse_append_body(collection, text, physical_header)
        logical_fields = physical_header[1:]

        # Same rows, stored again: no journal entry (replication plan, row 9).
        with object_replication_journal.physical_only(collection):
            _write_collection_records(
                collection, path, physical_header, folded_records, cache_fields=logical_fields
            )
        _PENDING_COMPACTION.discard(str(path.resolve(strict=False)))
        _discard_oidx(path)

        bytes_after = path.stat().st_size
        return {
            "rows_before": physical_row_count,
            "rows_after": len(folded_records),
            "bytes_before": bytes_before,
            "bytes_after": bytes_after,
        }


def prune_collection_records(
    collection: str,
    *,
    keep_newer_than: str,
    timestamp_field: str = "created_at",
    keep_last: int | None = None,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> dict[str, Any]:
    """Retention / rotation: drop rows whose ``timestamp_field`` is strictly
    older than ``keep_newer_than`` (an ISO-8601 string), rewriting the file to
    only the kept rows in ONE atomic pass (temp + replace, under the file lock)
    -- the same rewrite path compaction uses.

    This is the tool for high-volume append-mode event logs (page_views) where
    id-fold compaction cannot help: every row is a distinct event, nothing is
    superseded, so the only way to bound the file is to age rows out. A row with
    a missing or unparseable timestamp is KEPT (never delete data we can't
    date). Only meaningful for append-format collections; a classic-mode or
    never-written collection is a correctly-reported no-op.

    ``keep_last`` additionally caps the row COUNT, keeping the newest N after
    the time filter. Time alone does not bound a log: a retention window says
    how far back to look, not how much can arrive inside it, so a traffic
    spike (or a bot storm) can fill a disk without aging a single row out.
    Small machines need the second bound, and a bound nobody set is a bound
    that fails on the worst day rather than an ordinary one.

    Returns ``{"rows_before", "rows_after", "removed", "pruned"}``.

    A collection whose schema declares ``locked_when`` is refused
    (ValueError), before anything is read or written. The rewrite removes
    rows without passing each through delete_collection_record, so the
    lock check never ran: pointed at such a collection, this aged a posted
    or approved record out like a page view. Its one caller is the
    page_views retention pass (object_daemon.process_analytics_retention),
    and a collection that can hold settled records is not a log; "nobody
    is exempt" (_check_record_locks) has no retention exception.

    For the same reason a collection that a schema's ``locked_checks``
    guards, or reads, is refused: removing a refund's payment, or an
    invoice's line, by retention would move a ceiling no check was asked
    about.
    """
    _refuse_write_in_check(collection)
    # A follower holds this collection read-only (object_replication).
    object_replication.refuse_follower_write(collection)
    _ensure_collection_known(collection, base_dir=base_dir, roots=roots)
    if _record_lock_rules(collection, base_dir=base_dir, roots=roots):
        raise ValueError(
            f"{collection} declares locked_when, so its records can be settled; "
            f"retention does not remove records from it"
        )
    check_locks, _parents = _write_plan(collection, base_dir=base_dir, roots=roots)
    if check_locks or _locked_check_specs(collection, base_dir=base_dir, roots=roots):
        raise ValueError(
            f"{collection} is guarded or read by a locked check "
            f"({', '.join(check_locks) or collection}); retention does not remove records from it"
        )
    path = collection_records_file(collection, base_dir=base_dir)

    with _records_file_lock(path):
        _journal_settle(collection, path, base_dir=base_dir, roots=roots)
        physical_header = _physical_header(path)
        if not physical_header or physical_header[0] != OP_FIELD:
            live = len(_read_collection_records(collection, base_dir=base_dir))
            return {"rows_before": live, "rows_after": live, "removed": 0, "pruned": False}

        with path.open(newline="") as handle:
            text = handle.read()
        folded_records, _physical_row_count = _parse_append_body(collection, text, physical_header)
        logical_fields = physical_header[1:]

        cutoff = str(keep_newer_than)

        def _keep(record: dict[str, str]) -> bool:
            stamp = str(record.get(timestamp_field) or "")
            return True if not stamp else stamp >= cutoff

        kept = [record for record in folded_records if _keep(record)]
        if keep_last is not None and keep_last >= 0 and len(kept) > keep_last:
            # Newest N. The append log is written in arrival order, so the tail
            # IS the newest -- no sort, which matters because this runs against
            # the largest file the server owns.
            kept = kept[len(kept) - keep_last:]
        removed = len(folded_records) - len(kept)
        if removed == 0:
            return {
                "rows_before": len(folded_records),
                "rows_after": len(folded_records),
                "removed": 0,
                "pruned": False,
            }

        journal_items = None
        removed_rows: dict[str, dict[str, str]] = {}
        if object_replication_journal.is_replicated(collection):
            kept_ids = {record.get("id") for record in kept}
            removed_rows = {
                str(record.get("id")): _project_record(record, logical_fields)
                for record in folded_records if record.get("id") not in kept_ids
            }
            journal_items = _journal_prune_items(removed_rows, logical_fields)
        with _journalled_write(collection, path, base_dir=base_dir, roots=roots,
                               items=journal_items):
            _write_collection_records(
                collection, path, physical_header, kept, cache_fields=logical_fields
            )
        _PENDING_COMPACTION.discard(str(path.resolve(strict=False)))
        _discard_oidx(path)
        return {
            "rows_before": len(folded_records),
            "rows_after": len(kept),
            "removed": removed,
            "pruned": True,
        }


def append_collection_stats(
    collection: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
    allow_fold: bool = True,
) -> dict[str, Any] | None:
    """Return compaction-observability stats for one collection, or None
    when it is not currently in append storage mode (docs/storage-modes.md
    "Compaction").

    Returns:
        {"collection", "storage": "append", "physical_rows", "live_rows",
         "dead_rows", "bloat_ratio" (dead_rows / max(live_rows, 1), rounded
         3dp), "file_bytes", "sidecar_present", "compaction_flagged"}

    Cheapest-source-first, same doctrine as _fast_record_lookup's point-op
    resolution (docs/append-only-storage-design.md Sidecars), tried in
    order and combined -- either can answer `live_rows`, but only the
    sidecar can answer `physical_rows` short of a fold:

      1. A warm _RECORDS_CACHE hit (_peek_records_cache) answers
         `live_rows` for free -- it's already the folded record count, no
         I/O at all.
      2. The id->offset sidecar (.records.oidx), read directly via
         _load_oidx_body -- a "pure line-count read" as opposed to a
         records.tsv parse: one line per physical row was written when
         that row was appended (OIDX_FILE's format), so the sidecar's own
         body length IS `physical_rows` without touching records.tsv at
         all, and the same read's last-wins fold gives `live_rows` too
         (used only when tier 1 didn't already answer it). Deliberately
         narrower than the hot-path loader _load_oidx: this never triggers
         a catch-up scan or a from-scratch rebuild when the sidecar is
         stale or missing (`covered_bytes` short of the file's current
         size, wrong header inode, or absent) -- an observability call
         should never be the reason records.tsv gets scanned; it just
         doesn't answer from this tier, and falls through to tier 3 (or
         the estimated shortcut below) instead.
      3. Neither tier answered both numbers: a full fold via
         _parse_append_body -- the same O(file) cost compact_collection
         itself pays to read the file (docs/storage-modes.md: "cold reads
         of an append file cost ~1.6x a classic parse"). This is the ONLY
         expensive path in this function, and only runs when `allow_fold`
         is True (the default for direct/CLI callers, and for the daemon's
         polling pass, where an occasional full fold is an acceptable
         cost against an interval timer). Callers that must never pay it
         -- GET /admin/storage (object_server.py), which must stay O(1)
         regardless of any one collection's cache/sidecar state -- pass
         allow_fold=False and get an {"estimated": True, "physical_rows":
         None, "live_rows": None, "dead_rows": None, "bloat_ratio": None}
         entry instead (still with a real, cheap `file_bytes` from the
         initial stat).

    A collection whose records.tsv doesn't exist yet (schema declared
    "append" but never written) short-circuits to an honest all-zero
    result before any of the above -- that check (`path.exists()`, done as
    part of the initial stat) is itself O(1), so it's never worth
    representing as "estimated".
    """
    _ensure_collection_known(collection, base_dir=base_dir, roots=roots)
    mode = _collection_storage_mode(collection, base_dir=base_dir, roots=roots)
    if mode != object_schemas.STORAGE_APPEND:
        return None

    path = collection_records_file(collection, base_dir=base_dir)
    try:
        st = path.stat()
        file_bytes = st.st_size
        data_ino: int | None = st.st_ino
    except OSError:
        file_bytes = 0
        data_ino = None

    cache_key = str(path.resolve(strict=False))
    sidecar_path = _oidx_path(path)
    sidecar_present = sidecar_path.exists()
    compaction_flagged = cache_key in _PENDING_COMPACTION

    if data_ino is None:
        # No records.tsv at all -- a schema can declare "append" storage
        # before its collection is ever written. Nothing to fold, sidecar
        # or otherwise; report honest zeros rather than routing this
        # through the fold/estimate machinery below.
        return {
            "collection": collection,
            "storage": object_schemas.STORAGE_APPEND,
            "physical_rows": 0,
            "live_rows": 0,
            "dead_rows": 0,
            "bloat_ratio": 0.0,
            "file_bytes": 0,
            "sidecar_present": sidecar_present,
            "compaction_flagged": compaction_flagged,
        }

    live_rows: int | None = None
    physical_rows: int | None = None

    peeked = _peek_records_cache(path)
    if peeked is not None:
        live_rows = len(peeked[1])

    if sidecar_present:
        header_ino = _read_oidx_header(sidecar_path)
        if header_ino == data_ino:
            loaded = _load_oidx_body(sidecar_path)
            if loaded is not None:
                body_dict, body_covered, body_physical = loaded
                covered = (
                    body_covered if body_covered is not None else _records_header_length(path)
                )
                if covered == file_bytes:
                    physical_rows = body_physical
                    if live_rows is None:
                        live_rows = len(body_dict)

    if physical_rows is None or live_rows is None:
        if not allow_fold:
            return {
                "collection": collection,
                "storage": object_schemas.STORAGE_APPEND,
                "physical_rows": None,
                "live_rows": None,
                "dead_rows": None,
                "bloat_ratio": None,
                "file_bytes": file_bytes,
                "sidecar_present": sidecar_present,
                "compaction_flagged": compaction_flagged,
                "estimated": True,
            }

        physical_header = _physical_header(path)
        if not physical_header or physical_header[0] != OP_FIELD:
            # Exists on disk but never written in append physical format
            # (e.g. an empty file) -- nothing to fold.
            physical_rows = 0
            live_rows = 0
        else:
            with path.open(newline="") as handle:
                text = handle.read()
            folded_records, physical_row_count = _parse_append_body(collection, text, physical_header)
            physical_rows = physical_row_count
            live_rows = len(folded_records)

    dead_rows = max(physical_rows - live_rows, 0)
    bloat_ratio = round(dead_rows / max(live_rows, 1), 3)
    return {
        "collection": collection,
        "storage": object_schemas.STORAGE_APPEND,
        "physical_rows": physical_rows,
        "live_rows": live_rows,
        "dead_rows": dead_rows,
        "bloat_ratio": bloat_ratio,
        "file_bytes": file_bytes,
        "sidecar_present": sidecar_present,
        "compaction_flagged": compaction_flagged,
    }


def list_append_collection_stats(
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
    allow_fold: bool = True,
) -> list[dict[str, Any]]:
    """Return append_collection_stats() for every collection whose schema
    currently declares "storage": "append", sorted by collection name.

    Discovery (object_schemas.list_append_storage_collections) is cheap
    regardless of how many collections exist on disk: it globs the schemas
    directory and loads each manual schema through the same mtime/size-
    keyed cache every other schema read in this codebase already goes
    through, never touching records.tsv. A collection whose schema
    disappears between that listing and its own stats call (a benign race
    under concurrent schema edits) is skipped rather than raising -- same
    tolerance _ensure_collection_known's callers generally apply to
    concurrent schema/collection changes.
    """
    names = object_schemas.list_append_storage_collections(base_dir=base_dir)
    stats: list[dict[str, Any]] = []
    for name in names:
        try:
            entry = append_collection_stats(
                name, base_dir=base_dir, roots=roots, allow_fold=allow_fold
            )
        except (
            object_collections.InvalidCollectionNameError,
            object_collections.CollectionNotFoundError,
        ):
            continue
        if entry is not None:
            stats.append(entry)
    return stats


def collection_records_file(collection: str, base_dir: Path | str = DEFAULT_DATA_DIR) -> Path:
    """Return the validated TSV file path for a collection."""
    if not object_collections.validate_collection_name(collection):
        raise object_collections.InvalidCollectionNameError(
            f"Invalid collection name: {collection}"
        )

    root = Path(base_dir) / COLLECTIONS_DIR
    path = root / collection / RECORDS_FILE
    if _no_link_below_root(path):
        return path
    resolved_root = root.resolve(strict=False)
    resolved_path = path.resolve(strict=False)

    try:
        resolved_path.relative_to(resolved_root)
    except ValueError as exc:
        raise object_collections.InvalidCollectionNameError(
            f"Collection path escapes collection directory: {collection}"
        ) from exc

    return path


def _no_link_below_root(path: Path) -> bool:
    """True when `root/<collection>/records.tsv` provably resolves inside
    `root`, by two lstat()s instead of two Path.resolve()s.

    The name is one validated component (no slash, no dot), so the only way
    the path can leave the collections directory is a symlink at the
    collection directory or at the records file; whatever `root` itself is
    (a link, missing, relative) is resolved identically on both sides of
    the check below. So: neither of the two is a link, and each one is
    either missing or (for the directory) a real directory, means the
    check would pass. Anything else -- a link, a collection "directory"
    that is a file, an lstat that fails for any reason but "not there" --
    returns False and the full resolve check runs, unchanged. Not a cache:
    asked again on every call, so a link created later is seen at once.

    Each resolve() walked every component of the absolute path with one
    lstat per component; the record read of every request does this four
    to six times (each identity resolution alone reads three collections).
    """
    try:
        st = os.lstat(path.parent)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return not stat.S_ISLNK(st.st_mode)


def collection_has_records(collection: str, base_dir: Path | str = DEFAULT_DATA_DIR) -> bool:
    """Return True when a collection has a records TSV file."""
    try:
        path = collection_records_file(collection, base_dir=base_dir)
    except object_collections.InvalidCollectionNameError:
        return False
    return path.is_file()


def iter_record_collections(base_dir: Path | str = DEFAULT_DATA_DIR) -> list[str]:
    """Return collection names with a ``records.tsv`` file."""
    root = Path(base_dir) / COLLECTIONS_DIR
    if not root.exists() or not root.is_dir():
        return []

    names = []
    for path in sorted(root.glob(f"*/{RECORDS_FILE}"), key=lambda item: item.as_posix()):
        name = path.parent.name
        if object_collections.validate_collection_name(name):
            names.append(name)
    return names


def _ensure_collection_known(
    collection: str,
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> None:
    if not object_collections.validate_collection_name(collection):
        raise object_collections.InvalidCollectionNameError(
            f"Invalid collection name: {collection}"
        )

    if collection_has_records(collection, base_dir=base_dir):
        return

    try:
        object_schemas.get_schema(collection, base_dir=base_dir, roots=roots)
        return
    except object_schemas.SchemaNotFoundError:
        pass

    raise object_collections.CollectionNotFoundError(f"Collection not found: {collection}")


def _cached_records_ref(
    collection: str,
    *,
    base_dir: Path | str,
) -> list[dict[str, str]]:
    """Return the module cache's own records list for a collection.

    Callers must not mutate the returned list or its dicts in place, and
    must copy before handing anything derived from it back across the
    public API -- see the _RECORDS_CACHE ALIASING SAFETY note above.
    """
    path = collection_records_file(collection, base_dir=base_dir)
    _, records, _ = _cache_entry(collection, path)
    return records


def _read_collection_records(
    collection: str,
    *,
    base_dir: Path | str,
) -> list[dict[str, str]]:
    records = _cached_records_ref(collection, base_dir=base_dir)
    # Copy: `records` is the module cache's own list of its own dicts.
    return [dict(record) for record in records]


def _stat_signature(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def _build_id_index(records: list[dict[str, str]]) -> dict[str, int]:
    index: dict[str, int] = {}
    for position, record in enumerate(records):
        record_id = record.get("id")
        if record_id and record_id not in index:
            index[record_id] = position
    return index


def _build_field_buckets(
    records: Sequence[Mapping[str, Any]], field: str
) -> dict[str, "array[int]"]:
    """{str(value): ascending positions} for one field of one records list.

    The id_index idea for a field whose values repeat. Keys are stringified
    exactly as the permission engine stringifies a field before comparing
    it (str(); cached rows only ever hold strings, the general case is for
    the pure callers and tests). A row whose field is missing or None is in
    NO bucket: no equality or membership condition can match it
    (object_permissions._condition_matches), so nothing ever looks it up --
    and an empty string is an ordinary value with its own bucket.

    Positions are stored as unsigned 4-byte ints (array("I")): a list of
    Python ints costs about ten times that per row.
    """
    built: dict[str, "array[int]"] = {}
    for position, record in enumerate(records):
        value = record.get(field)
        if value is None:
            continue
        key = value if type(value) is str else str(value)
        bucket = built.get(key)
        if bucket is None:
            built[key] = array("I", (position,))
        else:
            bucket.append(position)
    return built


class _IdIndexBuckets:
    """`id_index` presented as buckets, for a collection whose ids are all
    present and unique: every id's bucket is its one position, which is
    exactly what id_index already holds -- no second copy, no build.

    Only valid under that condition (see _field_index_lookup): id_index is
    first-occurrence-wins and skips blank ids, so in a hand-edited file
    with duplicate ids it would silently omit the second row.
    """

    __slots__ = ("_id_index",)

    def __init__(self, id_index: Mapping[str, int]) -> None:
        self._id_index = id_index

    def get(self, value: str, default: Any = None) -> Any:
        position = self._id_index.get(value)
        return default if position is None else (position,)


def _field_index_lookup(
    path: Path,
    records: list[dict[str, str]],
    id_index: Mapping[str, int],
    extra_names: set[str],
) -> Callable[[str], Any] | None:
    """Return `buckets_for(field)` over `records`, or None when `records` is
    not the list of the current _RECORDS_CACHE entry (the collection is too
    large to cache, or a write replaced the entry since `records` was
    taken) -- in which case there is no index and the caller reads every
    row.

    `records` and `id_index` must be what ONE _cache_entry call returned.
    The identity check is the whole invalidation scheme: the index is an
    attribute of the entry, and an entry's records list never changes.

    A `store: extra` field is refused (buckets_for returns None): its value
    lives inside the JSON `extra` column and is surfaced onto the row only
    on the way out, so the cached column of that name -- if one exists at
    all -- is not what the permission engine compares.
    """
    entry = _RECORDS_CACHE.get(str(path.resolve(strict=False)))
    if entry is None or entry[2] is not records:
        return None
    field_index = getattr(entry, "field_index", None)
    if field_index is None:
        return None
    ids_exact = len(id_index) == len(records)

    def buckets_for(field: str) -> Any:
        if field in extra_names:
            return None
        if field == "id" and ids_exact:
            return _IdIndexBuckets(id_index)
        found = field_index.get(field)
        if found is None:
            with _FIELD_INDEX_LOCK:
                found = field_index.get(field)
                if found is None:
                    found = _build_field_buckets(records, field)
                    field_index[field] = found  # one assignment: whole or absent
        return found

    return buckets_for


def _record_lock_rules(
    collection: str,
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> list[dict[str, Any]]:
    """The collection's schema `locked_when` rules, canonical form (see
    object_schemas._normalize_locked_when). [] for a collection with no
    schema; a schema that cannot be loaded raises."""
    try:
        schema = object_schemas.get_schema(collection, base_dir=base_dir, roots=roots)
    except object_schemas.SchemaNotFoundError:
        return []
    return schema.get("locked_when") or []


def _check_record_locks(
    rules: list[dict[str, Any]],
    collection: str,
    record_id: str,
    existing: Mapping[str, Any],
    updated: Mapping[str, Any] | None,
    *,
    submitted: Iterable[str],
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> None:
    """Refuse an update or delete of a record a `locked_when` rule freezes.

    MUST be called holding the collection's _records_file_lock, with
    `existing` the row read under that lock (surfaced, i.e. `store: extra`
    fields at the top level). `updated` is the row as it would be stored,
    in the same surfaced form, or None for a delete; `submitted` is the
    field names this write actually sent.

    Why here and not in a hook, where the first three of these rules
    lived. A hook is handed the record as it was read BEFORE the lock. An
    edit that overlaps an approval is checked against the draft, passes,
    and is then written onto the approved row -- the hours somebody
    approved are no longer the hours on file, and nothing refused
    anything. The hook also never ran on delete, and never runs for
    storage-level writers. This check reads the state the write will
    actually land on, for every writer.

    Rules:
    - A rule applies when the STORED row matches `when`. The row the write
      would produce is irrelevant: the write that moves a draft to approved
      may change anything, and a write that moves an approved row back to
      draft is still a write to an approved row -- it may touch only the
      `except` fields, so unlocking and editing take two writes. (Were it
      judged by the outcome, having `status` in `except` would let one
      request un-approve, rewrite and re-approve.)
    - A change is a SUBMITTED field whose value would differ. A field sent
      back unchanged is not a change (a form posts everything it shows).
      A field not sent cannot be an edit, whatever recomputation or
      canonicalization does to it.
    - A rule is an allow-list (`except`: everything else is frozen) or a
      deny-list (`fields`: only these are frozen), never both.
    - Computed and read-only fields are never frozen. A client cannot
      submit either; what changes them is the server (a rollup recomputed
      on a posted journal, a trusted writer's stamp), and that is not
      somebody editing settled data.
    - Every matching rule applies; each can only restrict.
    - Nobody is exempt. The rule is about the record, not the caller, and
      there is deliberately no bypass argument: a way round a gate gets
      used. A settled record is corrected by a compensating record, or
      unlocked by a transition out of the state if the schema allows one.
    """
    matching = [
        rule
        for rule in rules
        if all(
            ("" if existing.get(name) is None else str(existing.get(name))) in values
            for name, values in rule["when"].items()
        )
    ]
    if not matching:
        return

    def state(rule: Mapping[str, Any]) -> str:
        return " and ".join(
            f"{name} is {str(existing.get(name) or '') or 'blank'}" for name in rule["when"]
        )

    if updated is None:
        for rule in matching:
            if not rule.get("allow_delete"):
                raise RecordLockedError(
                    rule.get("message")
                    or f"This {collection} record cannot be deleted while {state(rule)}.",
                    collection=collection,
                    record_id=record_id,
                    action="delete",
                    fields=[],
                    when=rule["when"],
                )
        return

    server_owned = {
        field["name"]
        for field in _schema_fields(collection, base_dir=base_dir, roots=roots)
        if _is_computed_or_read_only(field)
    }
    changed = sorted(
        name
        for name in submitted
        if name != "id"
        and name not in server_owned
        and ("" if existing.get(name) is None else str(existing.get(name)))
        != ("" if updated.get(name) is None else str(updated.get(name)))
    )
    if not changed:
        return
    for rule in matching:
        if "fields" in rule:
            frozen = [name for name in changed if name in rule["fields"]]
        else:
            frozen = [name for name in changed if name not in rule["except"]]
        if frozen:
            raise RecordLockedError(
                rule.get("message")
                or (
                    f"This {collection} record is locked while {state(rule)}: "
                    f"{', '.join(frozen)} cannot be changed."
                ),
                collection=collection,
                record_id=record_id,
                action="update",
                fields=frozen,
                when=rule["when"],
            )


def _unique_constraints(
    collection: str,
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> list[dict[str, Any]]:
    """The collection's schema `unique` constraints, canonical form (see
    object_schemas._normalize_unique). [] for a collection with no schema.
    A schema that cannot be loaded raises: an unreadable constraint is not
    an absent one."""
    try:
        schema = object_schemas.get_schema(collection, base_dir=base_dir, roots=roots)
    except object_schemas.SchemaNotFoundError:
        return []
    return schema.get("unique") or []


def _unique_key(constraint: Mapping[str, Any], row: Mapping[str, Any]) -> Any:
    """The key `row` holds under `constraint`, or None when it holds none.

    - Every value is compared TRIMMED. "evt-1" and "evt-1 " are one key:
      the second is what a duplicate looks like when it arrives by paste.
    - A blank `fields` value means the row has no key and is exempt. Most
      wallets have no gift-card code; a bank line from a CSV has no bank
      transaction id. Uniqueness is a property of the keys that exist.
    - A blank `scope` value is an ordinary value. Scope is who the key
      belongs to (owner_id, bank_account_id); treating "no owner" as exempt
      would let every admin-token write, which is not owner-stamped,
      duplicate freely.
    - `ignore_case` folds the `fields` values (not the scope, which is an
      id). upper() then casefold(): a code is compared with upper() where
      it is redeemed (object_promotions.normalize_code, hook_wallets), and
      casefold() alone keeps dotless i apart from i where upper() does not,
      so folding with only one of them would let through a pair the other
      treats as the same code.
    """
    fold = constraint.get("ignore_case")
    parts: list[str] = []
    for name in constraint["fields"]:
        value = row.get(name)
        text = "" if value is None else str(value).strip()
        if not text:
            return None
        parts.append(text.upper().casefold() if fold else text)
    for name in constraint.get("scope") or ():
        value = row.get(name)
        parts.append("" if value is None else str(value).strip())
    return parts[0] if len(parts) == 1 else tuple(parts)


def _unique_map_add(holders: dict[Any, Any], key: Any, record_id: str) -> None:
    held = holders.get(key)
    if held is None:
        holders[key] = record_id
    elif isinstance(held, tuple):
        if record_id not in held:
            holders[key] = held + (record_id,)
    elif held != record_id:
        holders[key] = (held, record_id)


def _unique_map_discard(holders: dict[Any, Any], key: Any, record_id: str) -> None:
    held = holders.get(key)
    if held is None:
        return
    if not isinstance(held, tuple):
        if held == record_id:
            del holders[key]
        return
    rest = tuple(holder for holder in held if holder != record_id)
    if not rest:
        del holders[key]
    else:
        holders[key] = rest[0] if len(rest) == 1 else rest


def _build_unique_map(
    constraint: Mapping[str, Any], records: Iterable[Mapping[str, Any]]
) -> dict[Any, Any]:
    """{key: holder} for one constraint over one records list. A holder is a
    record id; where the data already holds duplicates (the constraint was
    declared over existing rows) it is a tuple of every id, in row order,
    so that deleting one of them does not free a key another still holds."""
    holders: dict[Any, Any] = {}
    for record in records:
        key = _unique_key(constraint, record)
        if key is not None:
            _unique_map_add(holders, key, record.get("id") or "")
    return holders


def _check_unique_constraints(
    collection: str,
    path: Path,
    *,
    record_id: str,
    old_row: Mapping[str, Any] | None,
    new_row: Mapping[str, Any] | None,
    records_ref: list[dict[str, str]] | None,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> tuple[str, str, list[dict[str, Any]], list[dict[Any, Any]]] | None:
    """Refuse a write that would give `new_row` a key another record holds.

    MUST be called holding `path`'s _records_file_lock, after the row to be
    written is final and before _persist_write. That placement is the whole
    feature: a duplicate check anywhere earlier (a pre-write hook, a
    handler's own "have I done this already?" read) is a read followed by a
    write with a gap between them, and two writers in that gap both find
    nothing and both write. This is how one usage event was billed twice,
    one wallet top-up credited twice and one settings key configured twice.
    Under the lock, the second writer sees the first one's row.

    `old_row` is the stored row (update, delete) or None (create);
    `new_row` is the row about to be stored, or None (delete). Raises
    UniqueConstraintError; otherwise returns what _commit_unique_index
    needs to keep the index current once the write has landed, or None when
    there is nothing to keep (no constraints; or no current index and a
    write that takes no key, which is no reason to build one).

    Rules, beyond _unique_key's:
    - An update is checked only for a key it CHANGES. A record keeping its
      own key cannot create a violation, and refusing it would freeze any
      row that was already a duplicate when the constraint was declared.
    - Existing duplicates are left alone -- the platform does not pick a
      winner among rows it did not write (find_unique_violations lists
      them) -- but no further holder of that key is admitted.

    `records_ref` is _fast_record_lookup's records list when it had one
    (the warm cache: an index build costs no parse). When it did not (an
    append collection resolved through the id->offset sidecar, i.e. too
    large to cache or cold) a build folds the file once, via _cache_entry.
    See the _UNIQUE_INDEX block comment for why that happens once and not
    on every write.
    """
    constraints = _unique_constraints(collection, base_dir=base_dir, roots=roots)
    if not constraints:
        return None

    # The keys this write would newly take: (position of constraint, key).
    taking: list[tuple[int, Any]] = []
    if new_row is not None:
        for position, constraint in enumerate(constraints):
            key = _unique_key(constraint, new_row)
            if key is None:
                continue
            if old_row is not None and key == _unique_key(constraint, old_row):
                continue
            taking.append((position, key))

    cache_key = str(path.resolve(strict=False))
    fingerprint = json.dumps(constraints, sort_keys=True)
    signature = _stat_signature(path)
    with _UNIQUE_INDEX_LOCK:
        cached = _UNIQUE_INDEX.get(cache_key)
    if (
        cached is not None
        and signature is not None
        and cached[0] == signature
        and cached[1] == fingerprint
    ):
        maps = cached[2]
    elif not taking:
        # Nothing to check, and no current index to keep current: do not
        # build one for a delete, or for an update that moves no key (a
        # status flip, a rollup recompute). The next write that takes a key
        # builds it.
        return None
    else:
        if records_ref is None:
            # Parsed directly, NOT through _cache_entry: that would also
            # install the rows in _RECORDS_CACHE, and a warm records cache
            # makes every later append copy the whole list and id index
            # (_refresh_records_cache_after_append) where the sidecar path
            # this lookup came through is O(1). Measured at 100k rows: 1.2ms
            # per append cold, 3.4ms once warmed. Declaring a constraint
            # must not move a collection between those regimes.
            records_ref = _parse_records_file(collection, path)[1] if path.is_file() else []
        maps = [_build_unique_map(constraint, records_ref) for constraint in constraints]
        if signature is not None:
            # Stored now, not only after the write: a refused write changes
            # nothing, and a burst of refused duplicates (a retry storm is
            # exactly when this matters) must not rebuild on every attempt.
            _store_unique_index(cache_key, signature, fingerprint, maps)

    for position, key in taking:
        held = maps[position].get(key)
        if held is None:
            continue
        others = [
            holder
            for holder in (held if isinstance(held, tuple) else (held,))
            if holder != record_id
        ]
        if others:
            constraint = constraints[position]
            raise UniqueConstraintError(
                _unique_violation_message(collection, constraint),
                collection=collection,
                fields=constraint["fields"],
                scope=constraint.get("scope") or [],
                existing_id=others[0],
            )
    return cache_key, fingerprint, constraints, maps


def _commit_unique_index(
    pending: tuple[str, str, list[dict[str, Any]], list[dict[Any, Any]]] | None,
    path: Path,
    *,
    record_id: str,
    old_row: Mapping[str, Any] | None,
    new_row: Mapping[str, Any] | None,
) -> None:
    """Apply one landed write to the unique index and re-stamp it.

    Called under the same lock as _check_unique_constraints, immediately
    after _persist_write returns -- so the file now is exactly the file the
    index described plus this one change, and the new stat signature is
    this process's own write. If _persist_write raised, this is never
    reached: the maps are untouched and still carry the old stamp, which
    still matches the file only if the write changed nothing.
    """
    if pending is None:
        return
    cache_key, fingerprint, constraints, maps = pending
    for constraint, holders in zip(constraints, maps):
        old_key = _unique_key(constraint, old_row) if old_row is not None else None
        new_key = _unique_key(constraint, new_row) if new_row is not None else None
        if old_key == new_key:
            continue
        if old_key is not None:
            _unique_map_discard(holders, old_key, record_id)
        if new_key is not None:
            _unique_map_add(holders, new_key, record_id)

    signature = _stat_signature(path)
    if signature is None:
        with _UNIQUE_INDEX_LOCK:
            _UNIQUE_INDEX.pop(cache_key, None)
        return
    _store_unique_index(cache_key, signature, fingerprint, maps)


def _store_unique_index(
    cache_key: str,
    signature: tuple[int, int, int],
    fingerprint: str,
    maps: list[dict[Any, Any]],
) -> None:
    with _UNIQUE_INDEX_LOCK:
        _UNIQUE_INDEX[cache_key] = (signature, fingerprint, maps)
        _UNIQUE_INDEX.move_to_end(cache_key)
        max_entries = _records_cache_max_entries()
        while len(_UNIQUE_INDEX) > max_entries:
            _UNIQUE_INDEX.popitem(last=False)


def _unique_violation_message(collection: str, constraint: Mapping[str, Any]) -> str:
    """The schema's own `message` when it gives one, else a sentence that
    names the fields. Never the conflicting record or its values: the
    caller may not be allowed to read that record."""
    message = constraint.get("message")
    if message:
        return str(message)
    fields = constraint["fields"]
    scope = constraint.get("scope") or []
    what = " + ".join(fields)
    within = f" for the same {' + '.join(scope)}" if scope else ""
    verb = "is" if len(fields) == 1 else "are"
    return (
        f"Another {collection} record already has this {what}{within}; "
        f"{what} {verb} unique in {collection}."
    )


def _env_int(name: str, default: int) -> int:
    """Read an int env var, falling back to `default` when unset or unparseable."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _records_cache_max_entries() -> int:
    return _env_int(RECORDS_CACHE_MAX_ENTRIES_ENV, _DEFAULT_RECORDS_CACHE_MAX_ENTRIES)


def _records_cache_max_rows() -> int:
    return _env_int(RECORDS_CACHE_MAX_ROWS_ENV, _DEFAULT_RECORDS_CACHE_MAX_ROWS)


def _oidx_cache_max_entries() -> int:
    return _env_int(OIDX_CACHE_MAX_ENTRIES_ENV, _DEFAULT_OIDX_CACHE_MAX_ENTRIES)


def _store_records_cache(
    cache_key: str,
    signature: tuple[int, int, int],
    fields: list[str],
    records: list[dict[str, str]],
    id_index: dict[str, int],
    covered_bytes: int,
) -> None:
    """Insert/refresh one entry as most-recently-used, then evict over capacity.

    Eviction is pure LRU by entry count: once the dict exceeds
    DBBASIC_RECORDS_CACHE_MAX_ENTRIES, the oldest (least-recently-used)
    entries are dropped first via OrderedDict.popitem(last=False).

    `covered_bytes` is normally just `signature[1]` (every caller except
    the two torn-tail cases -- _try_incremental_cache_entry's and
    _cache_entry's full parse of a torn file -- passes exactly that) --
    see the _RECORDS_CACHE block comment above for what it means and the
    one case where it differs.
    """
    _RECORDS_CACHE[cache_key] = _RecordsCacheEntry(
        (signature, fields, records, id_index, covered_bytes)
    )
    _RECORDS_CACHE.move_to_end(cache_key)
    max_entries = _records_cache_max_entries()
    while len(_RECORDS_CACHE) > max_entries:
        _RECORDS_CACHE.popitem(last=False)


def _peek_records_cache(
    path: Path,
) -> tuple[list[str], list[dict[str, str]], dict[str, int]] | None:
    """Return a warm _RECORDS_CACHE hit for `path`, or None on any miss.

    Never parses: this is the "is there already a fully-folded view of
    this file sitting in memory" check used to decide, in
    _fast_record_lookup, whether a point op can skip both a full fold AND
    the sidecar (cache hit -- the common case for any collection at or
    under DBBASIC_RECORDS_CACHE_MAX_ROWS once warm) or must try the
    cheaper-than-a-fold sidecar path next (a miss -- cold cache, an
    evicted LRU entry, or a collection that has never fit under the row
    threshold and so is never stored here at all; see _cache_entry, this
    function's parsing counterpart, which _fast_record_lookup and every
    non-fast-path caller fall back to when neither a cache hit nor the
    sidecar can answer).
    """
    cache_key = str(path.resolve(strict=False))
    signature = _stat_signature(path)
    if signature is None:
        return None
    cached = _RECORDS_CACHE.get(cache_key)
    if cached is not None and cached[0] == signature:
        _RECORDS_CACHE.move_to_end(cache_key)
        return cached[1], cached[2], cached[3]
    return None


def _cache_entry(
    collection: str,
    path: Path,
) -> tuple[list[str], list[dict[str, str]], dict[str, int]]:
    """Return (fields, records, id_index) for path's current content.

    Serves from the module cache when the file's stat signature matches
    (moving the entry to most-recently-used); otherwise parses fresh and,
    when the file exists and its row count is within
    DBBASIC_RECORDS_CACHE_MAX_ROWS, stores the result for next time (a
    collection over that threshold is returned normally but left out of
    the cache -- see the _RECORDS_CACHE block comment above). The returned
    fields/records/id_index are the CACHED objects -- see the
    _RECORDS_CACHE docstring above. Callers within this module must copy
    before handing anything back across the public API.

    On a peek miss, tries one more thing before paying a full parse: if a
    STALE entry is sitting in _RECORDS_CACHE for this exact path and the
    file has purely grown in place (same inode, size beyond what that
    entry covered) on an append-mode file, _try_incremental_cache_entry
    folds only the new tail bytes onto the stale entry instead -- O(new
    rows), not O(file). See that function for the full precondition list
    and fallback rules; anything it can't handle falls through to the
    ordinary full parse below, unchanged.

    Absent that, this is the O(n) fold path: a full parse of the whole
    file whenever there's no warm cache hit. _fast_record_lookup (get/
    create/update/delete's shared point-op resolver) tries
    _peek_records_cache and then the id->offset sidecar FIRST specifically
    to avoid paying this on every write to a collection too large to fit
    in _RECORDS_CACHE; this function remains the correctness fallback for
    everything else (list, read_collection_records, a cold/small
    collection's first touch, and any point op the sidecar can't answer
    authoritatively).
    """
    if not path.exists():
        return ["id"], [], {}
    if not path.is_file():
        raise ValueError(f"Collection records path is not a file: {collection}")

    peeked = _peek_records_cache(path)
    if peeked is not None:
        return peeked

    cache_key = str(path.resolve(strict=False))
    signature = _stat_signature(path)

    incremental = _try_incremental_cache_entry(path, cache_key, signature)
    if incremental is not None:
        return incremental

    # covered_bytes is where the NEXT incremental fold starts parsing, so it
    # must be a committed row boundary. The file's size is one only when
    # the file ends on a committed row. With a torn tail on disk (a writer
    # died mid-append) the parse drops the fragment, and the size points
    # past it: the next writer -- usually another process -- truncates the
    # fragment in place (_repair_torn_tail, same inode) and appends, the
    # file grows past that size, and a fold starting there began partway
    # into the new row. Its remainder, read as a row, shifted every column
    # left: the new record was missing and one named after its value took
    # its place (tests/test_append_cache_torn_tail.py). So a torn parse
    # records where the fragment starts, which is exactly where the repair
    # truncates to (the same quote-aware _committed_prefix_len).
    torn_covered: list[int] = []
    fields, records = _parse_records_file(collection, path, torn_covered=torn_covered)
    id_index = _build_id_index(records)
    if signature is not None:
        covered = torn_covered[0] if torn_covered else signature[1]
        if len(records) <= _records_cache_max_rows():
            _store_records_cache(cache_key, signature, fields, records, id_index, covered)
        else:
            # Too large to cache: don't pin it, and drop any stale entry
            # left over from before this collection grew past the
            # threshold, so it doesn't linger under an old signature.
            _RECORDS_CACHE.pop(cache_key, None)
    return fields, records, id_index


def _try_incremental_cache_entry(
    path: Path,
    cache_key: str,
    signature: tuple[int, int, int] | None,
) -> tuple[list[str], list[dict[str, str]], dict[str, int]] | None:
    """Attempt the tail-delta incremental fold for an append-mode file that
    grew in place since it was last cached (docs/append-only-storage-
    design.md Sidecars, bullet 2: "when a stat signature changes by
    growth alone, parse only the tail delta"). Returns the fresh (fields,
    records, id_index) on success, or None when the fast path doesn't
    apply -- _cache_entry then falls back to its ordinary full parse,
    unchanged.

    This is what makes a WARM cache stay O(delta) instead of O(file) when
    the growth happened outside this process's own write path (another
    process's writer, the CLI, a sibling pool worker, or this process's
    cache having gone cold and been rebuilt from a stat mismatch) -- the
    in-process fast-append path (_refresh_records_cache_after_append)
    already keeps this process's OWN writes O(1); this covers the gap
    where the growth was observed on a read instead.

    Preconditions, ALL required (anything off -> None, no partial work is
    trusted):
      - a stat signature could be taken (file still exists, readable)
      - a PRIOR entry is warm in _RECORDS_CACHE for this exact path (a
        cold/evicted/never-cached collection has nothing to build on --
        the ordinary full parse is the only option)
      - same inode as the prior entry's signature -- a classic-mode
        rewrite, and an append-mode compaction/transition/new-field
        rewrite, all produce a fresh inode via temp+replace
        (_write_collection_records), so this alone rules out every case
        except an in-place append-mode growth
      - the new size is strictly greater than the prior entry's
        covered_bytes -- pure growth, nothing rewritten in place
      - the file's CURRENT physical header is append-format (`_op` first
        column) and its logical fields match the prior entry's fields
        exactly (a header/field change under the same inode should be
        impossible given the point above, but this stays defensive
        rather than trusting that unconditionally)

    On success, parses only the new bytes (_append_tail_delta_records,
    the shared torn-tail-tolerant tail reader also used by the id->offset
    sidecar's catch-up scan -- see _scan_append_tail) and folds them onto
    the PRIOR entry's records/id_index -- never mutating the prior
    entry's own list/dict in place (a fresh list/dict is always built;
    other code in this same event-loop turn may still hold references to
    the prior entry's objects, same rule as every other cache-installing
    function in this module).

    A tombstone (`_op == "del"`) ANYWHERE in the delta bails out (returns
    None, falling back to the full fold) rather than special-casing
    position shifts: a delete removes a slot and shifts every later
    position down by one (see _fold_append_rows), which this cheap
    replace-or-append merge does not model. Deletes are the rare case for
    the append-shaped workloads this exists for (game-server state,
    impression logs, price history), so this is an accepted, documented
    trade, not a gap -- correctness always wins over speed here. A
    blank-id row in the delta (only reachable via a hand-edited file --
    see _fold_append_rows) bails out for the same reason: its fold
    position depends on the FULL row history, which an incremental merge
    doesn't have.

    The row-count cache threshold (DBBASIC_RECORDS_CACHE_MAX_ROWS) is
    still honored: a successful merge that grows the collection past it
    is still returned to the caller (correct, and far cheaper than a
    full parse either way), but is evicted rather than (re)cached -- the
    same rule _cache_entry's full-parse branch applies just above.
    """
    if signature is None:
        return None

    prior = _RECORDS_CACHE.get(cache_key)
    if prior is None:
        return None
    old_signature, old_fields, old_records, old_id_index, old_covered = prior

    if old_signature[2] != signature[2]:
        return None  # different inode: not an in-place append
    if signature[1] <= old_covered:
        return None  # no growth beyond what's already folded

    physical_header = _physical_header(path)
    if not physical_header or physical_header[0] != OP_FIELD:
        return None  # not (or no longer) append-physical
    if physical_header[1:] != old_fields:
        return None  # defensive: header shouldn't change under the same inode

    delta_rows, new_covered = _append_tail_delta_records(path, physical_header, old_covered)
    if not delta_rows:
        return None  # nothing complete to fold yet (e.g. a torn tail only)

    if any(
        row.get(OP_FIELD, OP_UPSERT) == OP_DELETE or not row.get("id")
        for row in delta_rows
    ):
        return None  # tombstone or blank id: fall back to a full fold

    new_records = list(old_records)
    new_id_index = dict(old_id_index)
    for row in delta_rows:
        record_id = row["id"]
        clean = {key: value for key, value in row.items() if key != OP_FIELD}
        idx = new_id_index.get(record_id)
        if idx is not None:
            new_records[idx] = clean
        else:
            new_id_index[record_id] = len(new_records)
            new_records.append(clean)

    global _INCREMENTAL_CACHE_FOLDS
    _INCREMENTAL_CACHE_FOLDS += 1

    if len(new_records) <= _records_cache_max_rows():
        _store_records_cache(cache_key, signature, old_fields, new_records, new_id_index, new_covered)
    else:
        _RECORDS_CACHE.pop(cache_key, None)
    return old_fields, new_records, new_id_index


def _parse_records_file(
    collection: str, path: Path, *, torn_covered: list[int] | None = None
) -> tuple[list[str], list[dict[str, str]]]:
    """Parse one records.tsv file into (fields, records).

    ``torn_covered``: when given and the file is append-physical with a
    torn tail, the byte length of its committed prefix (where the torn
    row starts) is appended to it. _cache_entry stores that as the entry's
    covered_bytes; see the comment there for why the file's size is wrong.

    Uses csv.reader rather than csv.DictReader: csv.reader is the same
    C-accelerated tokenizer DictReader wraps, but skips DictReader's
    per-row dict-construction overhead (zip + restkey/restval handling) in
    favor of a direct index walk here. Using csv.reader (not a naive
    line.split("\t")) is required for correctness, not just speed: a value
    written by csv.DictWriter's default QUOTE_MINIMAL may legitimately
    contain a quoted tab or embedded newline, and only real CSV/TSV parsing
    reconstructs that value correctly.

    Dispatches on the physical header (docs/append-only-storage-design.md):
    a file whose first column is `_op` is in append-only physical format
    and is parsed+folded by _parse_append_body; every other file is parsed
    by the original classic-mode routine, unchanged. This dispatch is by
    the FILE's own header, not the collection's current schema `storage`
    setting -- a collection that just switched storage modes keeps reading
    correctly until its next write physically transitions the file (see
    _persist_write), and a collection that switched back to classic still
    reads correctly (via the append path) until its next write compacts
    the `_op` column away.
    """
    with path.open(newline="") as handle:
        reader = csv.reader(handle, delimiter="\t")
        try:
            header = next(reader)
        except StopIteration:
            header = None
    _validate_header(collection, header)
    physical_fields = list(header)

    if physical_fields and physical_fields[0] == OP_FIELD:
        with path.open(newline="") as handle:
            text = handle.read()
        committed = _drop_torn_tail(text)
        if torn_covered is not None and len(committed) != len(text):
            torn_covered.append(len(committed.encode("utf-8")))
        folded_records, physical_row_count = _parse_append_body(
            collection, committed, physical_fields, committed=True)
        _maybe_flag_auto_compact(
            path, physical_row_count=physical_row_count, live_row_count=len(folded_records)
        )
        return physical_fields[1:], folded_records

    return physical_fields, _parse_classic_records(collection, path, physical_fields)


def _parse_classic_records(
    collection: str, path: Path, fields: list[str]
) -> list[dict[str, str]]:
    """Parse the data rows of a classic-mode (no `_op` column) file.

    Replicates csv.DictReader's exact semantics for short/long rows and
    blank-line skipping -- see the block comment above _RECORDS_CACHE and
    the tests in tests/test_object_records.py for the specific cases this
    was checked against on the pre-change code. Unchanged from before
    append-only storage existed: a strict parse, no torn-tail tolerance.
    """
    field_count = len(fields)
    with path.open(newline="") as handle:
        reader = csv.reader(handle, delimiter="\t")
        next(reader, None)  # header, already parsed/validated by the caller

        records: list[dict[str, str]] = []
        row_number = 1  # the header is row 1; DictReader's enumerate started data rows at 2
        for row in reader:
            # csv.DictReader's __next__ silently skips rows the underlying
            # csv.reader returns as [] (blank physical lines) rather than
            # emitting a record for them; replicate that here so row_number
            # (used only in the error message below) still lines up with
            # DictReader's numbering of *emitted* rows, not physical lines.
            if not row:
                continue
            row_number += 1
            if len(row) > field_count:
                # Mirrors DictReader putting overflow values under the
                # `None` restkey, which the pre-change code detected via
                # `None in row`.
                raise ValueError(
                    f"Collection records file has extra fields on row {row_number}: {collection}"
                )
            # Mirrors DictReader's restval=None for a short row, which the
            # pre-change code then normalized to "" (`value if value is not
            # None else ""`) -- do that normalization directly here.
            record = {
                fields[i]: (row[i] if i < len(row) else "")
                for i in range(field_count)
            }
            records.append(record)

    return records


def _committed_prefix_len(text: str) -> int:
    """Char length of the prefix of `text` ending at the last CSV ROW
    TERMINATOR -- a "\\n" seen OUTSIDE a quoted field.

    QUOTE-AWARE, single O(len) forward pass tracking csv quote state: a "\\n"
    INSIDE a quoted field (a multi-line cell) is field content, never a row
    boundary. "" inside a quoted field is an escaped quote (stays quoted),
    matching csv QUOTE_MINIMAL/QUOTE_ALL. Everything after the last real
    terminator is an incomplete (torn) trailing row -- an interrupted write --
    and is excluded. This can only ever trim a torn TAIL, never bisect a
    committed row.
    """
    # Whether a position is inside a quoted field is just "has an odd number
    # of '"' gone by": a quote toggles the state, and an escaped "" inside a
    # field is two toggles, which cancels. So instead of walking every
    # character in Python (this runs over the WHOLE file on every append-mode
    # write that finds no warm sidecar -- ~270ms at 100k rows), look for the
    # last "\n" with str.rfind and decide quoted-or-not from a quote COUNT,
    # both at C speed. Quotes are counted once per segment, so the whole scan
    # stays O(len) even for a file that is mostly newlines inside quotes.
    # Identical result to the character loop this replaced (checked against
    # it on 300k random strings and on the repo's torn-tail suites).
    total_quotes = text.count('"')
    tail_quotes = 0                  # quotes in text[end:]
    end = len(text)
    while True:
        i = text.rfind("\n", 0, end)
        if i < 0:
            return 0
        tail_quotes += text.count('"', i + 1, end)
        if (total_quotes - tail_quotes) % 2 == 0:   # not inside a quoted field
            return i + 1
        end = i


# Public alias. `_committed_prefix_len` is the one correct answer to "where
# does the last complete CSV row end", and it is needed in more than one
# module: object_backup_index parses records.tsv out of a backup archive on
# the restore path and must reach the same verdict.
#
# It is exported rather than copied because the copy is what went wrong.
# object_backup_index kept its own `_drop_torn_tail` with a docstring saying
# it "mirrors object_records._drop_torn_tail" -- and when this module's copy
# was upgraded to be quote-aware, the mirror was not, silently, for months.
# Two implementations of one invariant drift; one implementation cannot.
committed_prefix_len = _committed_prefix_len


def _drop_torn_tail(text: str) -> str:
    """Return `text` truncated to the end of its last COMPLETE csv row.

    QUOTE-AWARE. This was previously a quote-BLIND check ("ends with \\n", else
    rfind the last \\n) which mistook a "\\n" INSIDE a quoted multi-line field
    for a row boundary -- silently resurrecting a torn multi-line row and, in
    append mode, cascading to swallow later writes (the torn-write durability
    characterization mapped this to ~97% of a multi-line row's write window).
    A row is committed only when a row-terminating "\\n" (outside any quoted
    field) follows it; anything after the last such terminator is an
    interrupted write and is dropped.

    Fast path: a text containing no '"' at all has no quoted fields, so every
    "\\n" is a row terminator and the cheap check is exact -- this keeps
    collections whose cells never need quoting (no tab/quote/newline in any
    value) on the original O(1)/rfind path. Only text with quoting pays the
    O(len) quote-aware scan, and that path is already parsing the same text.
    """
    if text == "":
        return text
    if '"' not in text:
        if text.endswith("\n"):
            return text
        cut = text.rfind("\n")
        return text[: cut + 1] if cut >= 0 else ""
    return text[:_committed_prefix_len(text)]


def _parse_append_body(
    collection: str, text: str, physical_fields: list[str], *, committed: bool = False
) -> tuple[list[dict[str, str]], int]:
    """Parse+fold an append-mode file's body. Returns (folded_records, physical_row_count).

    Torn-tail tolerant: a trailing unterminated line is dropped first
    (_drop_torn_tail); a row that still fails to parse (e.g. a value with
    an embedded newline whose closing quote never arrived, so its
    apparent line boundary landed mid-field) stops consumption at that
    point rather than raising -- everything after an unparseable point is,
    by construction, either that same torn write or unreachable. This
    differs from classic mode, which keeps raising on malformed content
    (see _parse_classic_records): append mode's contract is specifically
    that in-flight writes are tolerated, not silently-corrupt files.
    """
    field_count = len(physical_fields)
    # `committed`: the caller already cut `text` to its committed prefix
    # (_parse_records_file, which needs that length) -- the quote-aware cut
    # is a full scan, so it is not paid twice.
    reader = csv.reader(io.StringIO(text if committed else _drop_torn_tail(text)),
                        delimiter="\t")
    next(reader, None)  # header, already parsed/validated by the caller

    physical_rows: list[dict[str, str]] = []
    while True:
        try:
            row = next(reader)
        except StopIteration:
            break
        except csv.Error:
            break
        if not row:
            continue
        if len(row) > field_count:
            raise ValueError(
                f"Collection records file has extra fields: {collection}"
            )
        record = {
            physical_fields[i]: (row[i] if i < len(row) else "")
            for i in range(field_count)
        }
        physical_rows.append(record)

    return _fold_append_rows(physical_rows), len(physical_rows)


def _fold_append_rows(physical_rows: list[dict[str, str]]) -> list[dict[str, str]]:
    """Fold physical append-mode rows into live records, last-wins per id.

    An id's position in the returned list is where it was inserted since
    it was last live: an upsert for an id already present updates it in
    place (same position, matching classic mode's update-in-place); an
    upsert for a not-currently-live id inserts at the current end
    (matching classic mode's create-appends); a delete (`_op == "del"`)
    removes the id's slot entirely (matching classic mode's delete
    popping the row) -- so a later upsert for that same id is a fresh
    insertion at the end, not a return to its old position. Built with an
    OrderedDict so this falls out of normal dict semantics rather than
    needing to be modeled by hand; this is what gives append mode the
    same list order as classic mode for the same operation sequence (see
    the equivalence tests in tests/test_object_records.py). `_op` is
    stripped from every folded record.

    Rows with a blank/missing id (only reachable via a hand-edited file --
    every write path in this module requires a valid id) cannot be
    last-wins folded against each other for lack of a key; each is kept as
    its own entry and appended after the id-keyed records, which does not
    preserve their original interleaving with id-keyed rows. This is a
    documented limitation of a pre-existing edge case, not a behavior this
    feature needs to support: normalize_record_payload never lets a create
    omit its id, and update always operates on an already-valid id.
    """
    folded: "OrderedDict[str, dict[str, str]]" = OrderedDict()
    blank_id_rows: list[dict[str, str]] = []
    blank_counter = 0
    for row in physical_rows:
        op = row.get(OP_FIELD, OP_UPSERT)
        record_id = row.get("id", "")
        clean = {key: value for key, value in row.items() if key != OP_FIELD}
        if not record_id:
            if op == OP_DELETE:
                continue
            blank_id_rows.append((f"__blank__{blank_counter}", clean))
            blank_counter += 1
            continue
        if op == OP_DELETE:
            folded.pop(record_id, None)
            continue
        folded[record_id] = clean

    return list(folded.values()) + [record for _, record in blank_id_rows]


def _scan_append_tail(
    path: Path, physical_fields: list[str], start_byte: int
) -> tuple[list[tuple[int, int, dict[str, str]]], int]:
    """Read and parse complete physical rows of an append-mode file from
    `start_byte` to EOF, returning (rows, covered_bytes) where each row is
    (row_start_offset, row_end_offset, physical_record) -- `physical_record`
    keyed by every column in `physical_fields`, `_op` included, exactly
    like a row from _parse_append_body before folding. `covered_bytes` is
    the byte offset up to which parsing is authoritative (>= start_byte,
    equal to it when nothing new/complete was found). `start_byte` must
    land exactly on a row boundary -- every offset any caller ever hands
    back here (a prior scan/cache entry's covered_bytes, or the
    records-header length) always does, since it is always either 0 or a
    previous row's end.

    Torn-tail tolerant exactly like _parse_append_body: a trailing
    unterminated physical line is dropped first (_drop_torn_tail), and a
    row that still fails to parse (or reports more fields than the header
    -- real corruption, not a torn write) stops consumption at that point
    rather than raising. NEVER raises: this is the shared low-level scan
    behind two callers that both need "read complete new rows appended
    since an earlier point, without re-reading or re-folding the whole
    file" -- the id->offset sidecar's incremental catch-up
    (_scan_append_rows_for_offsets, which projects each row down to just
    its (op, id) for the offset index) and the records-cache's tail-delta
    incremental fold (_append_tail_delta_records, which keeps every field
    since it must produce real records). Neither caller may raise either,
    so this doesn't.

    Byte offsets are computed by decoding `path`'s bytes from `start_byte`
    once, then, after each row csv.reader consumes, converting the
    now-consumed prefix of that decoded text back to its exact byte
    length (`str.encode` on the newly consumed slice only, not the whole
    prefix each time, so total work stays O(scanned bytes) instead of
    O(scanned bytes squared)). `start_byte` itself is always a byte
    offset immediately after a "\\n", which is a single ASCII byte and
    therefore never a UTF-8 continuation byte -- so slicing raw bytes from
    there and decoding is always safe.
    """
    try:
        with path.open("rb") as handle:
            handle.seek(start_byte)
            raw = handle.read()
    except OSError:
        return [], start_byte
    if not raw:
        return [], start_byte

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return [], start_byte
    text = _drop_torn_tail(text)
    if not text:
        return [], start_byte

    field_count = len(physical_fields)
    stream = io.StringIO(text)
    reader = csv.reader(stream, delimiter="\t")
    rows: list[tuple[int, int, dict[str, str]]] = []
    prev_char = 0
    byte_cursor = start_byte
    while True:
        try:
            row = next(reader)
        except StopIteration:
            break
        except csv.Error:
            break
        cur_char = stream.tell()
        row_bytes = len(text[prev_char:cur_char].encode("utf-8"))
        prev_char = cur_char
        row_start = byte_cursor
        row_end = byte_cursor + row_bytes
        byte_cursor = row_end
        if not row:
            continue
        if len(row) > field_count:
            break
        record = {
            physical_fields[i]: (row[i] if i < len(row) else "")
            for i in range(field_count)
        }
        rows.append((row_start, row_end, record))

    return rows, byte_cursor


def _append_tail_delta_records(
    path: Path, physical_fields: list[str], start_byte: int
) -> tuple[list[dict[str, str]], int]:
    """Parse complete physical rows appended to an append-mode file since
    `start_byte`, returning (physical_rows, covered_bytes) -- a thin
    projection of _scan_append_tail down to just the row dicts (`_op`
    included, unfolded), for _try_incremental_cache_entry's tail-delta
    fold. See _scan_append_tail for the shared torn-tail-tolerant scan
    this builds on: never raises, stops at the first row it can't make
    sense of.
    """
    scanned, covered_bytes = _scan_append_tail(path, physical_fields, start_byte)
    return [record for _, _, record in scanned], covered_bytes


def _append_compact_min_rows() -> int:
    return _env_int(APPEND_COMPACT_MIN_ROWS_ENV, _DEFAULT_APPEND_COMPACT_MIN_ROWS)


def append_compact_min_rows() -> int:
    """Public read of DBBASIC_APPEND_COMPACT_MIN_ROWS (default 10_000).

    Exists so callers outside this module (object_daemon.py's
    process_compactions) can apply the exact same physical-row-count floor
    _maybe_flag_auto_compact uses for its own auto-compaction trigger,
    without duplicating the env var's default value.
    """
    return _append_compact_min_rows()


def _maybe_flag_auto_compact(path: Path, *, physical_row_count: int, live_row_count: int) -> None:
    """Flag a collection for compaction on its NEXT WRITE.

    Never compacts here -- this runs from the read/parse path, and reads
    must stay read-only (docs/append-only-storage-design.md Compaction).
    Triggers when the physical file is at least DBBASIC_APPEND_COMPACT_
    MIN_ROWS rows (so a small collection's ordinary churn never matters)
    AND superseded-or-deleted rows outnumber live rows.
    """
    if physical_row_count <= _append_compact_min_rows():
        return
    stale_row_count = physical_row_count - live_row_count
    if stale_row_count > live_row_count:
        _PENDING_COMPACTION.add(str(path.resolve(strict=False)))


def _physical_header(path: Path) -> list[str] | None:
    """Return the raw on-disk header (leading `_op` included, if present).

    None when the file doesn't exist or is empty. Cheap: reads only the
    first physical line, not the whole file.
    """
    if not path.exists():
        return None
    with path.open(newline="") as handle:
        reader = csv.reader(handle, delimiter="\t")
        try:
            return next(reader)
        except StopIteration:
            return None


def stored_field_names(collection: str, *, base_dir: Path | str = DEFAULT_DATA_DIR) -> list[str]:
    """The columns the collection's records file holds today, from its header
    line alone (no row is read); [] when there is no file yet. The storage
    column `_op` is not a field and is left out."""
    header = _physical_header(collection_records_file(collection, base_dir=base_dir))
    return [name for name in header or [] if name != OP_FIELD]


def _write_collection_records(
    collection: str,
    path: Path,
    fields: list[str],
    records: list[dict[str, str]],
    *,
    cache_fields: list[str] | None = None,
) -> None:
    """Rewrite the whole records file atomically (temp file + replace).

    `fields` is the PHYSICAL header to write -- for an append-mode full
    rewrite (transition-in, compaction, or the new-field-fallback rewrite;
    see _persist_write) this includes a leading `_op` column, which every
    record in `records` implicitly projects to "" (upsert) since none of
    them carry an `_op` key (docs/append-only-storage-design.md).
    `cache_fields`, when given, is the LOGICAL field list (without `_op`)
    to store in the module cache instead of `fields` -- callers writing an
    append-format file must pass this, or `_op` would leak into the cache
    and, from there, into API responses (get/list/create/update all
    return cache-derived data). Classic-mode callers omit it and the
    written `fields` doubles as the cache's fields, exactly as before this
    parameter existed.
    """
    # The replication tripwire: a replicated collection is only written by a
    # path that journalled the change (object_replication_journal).
    object_replication_journal.assert_covered(collection)
    # The second line on a follower: only an applied entry gets past.
    object_replication.refuse_follower_write(collection)
    if "id" not in fields:
        fields = ["id", *fields]

    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with temp_path.open("w", newline="") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=fields,
                delimiter="\t",
                lineterminator="\n",
                extrasaction="ignore",
                quoting=(csv.QUOTE_ALL if _rows_need_full_quoting(records) else csv.QUOTE_MINIMAL),
            )
            writer.writeheader()
            for record in records:
                writer.writerow(_project_record(record, fields))
            if object_replication_journal.is_applying(collection):
                # A follower's rows reach the disk before its position does
                # (object_replication, "Order of a record and its position").
                handle.flush()
                os.fsync(handle.fileno())
        temp_path.replace(path)
    finally:
        if temp_path.exists():
            temp_path.unlink()

    _refresh_records_cache(collection, path, cache_fields if cache_fields is not None else fields, records)


def _refresh_records_cache(
    collection: str,
    path: Path,
    fields: list[str],
    records: list[dict[str, str]],
) -> None:
    """Populate the module cache with the content just written to `path`.

    Called immediately after the atomic replace above, under the caller's
    _records_file_lock, so this process's view of the file is authoritative
    right now. Storing the new content (rather than merely invalidating)
    means the next read for this collection -- often the same request,
    returning its own write -- skips re-parsing the file it just wrote.

    If the post-write stat can't be trusted (the file vanished, or some
    other OSError), skip caching entirely rather than caching something
    stale or guessed: the next reader will just parse fresh, same as
    before this change existed.

    Honors the same DBBASIC_RECORDS_CACHE_MAX_ROWS threshold as
    _cache_entry: a write that grows a collection past the threshold is
    not cached (and any stale smaller-collection entry under this key is
    dropped), so a single giant write can't occupy an LRU slot.
    """
    signature = _stat_signature(path)
    if signature is None:
        return

    cache_key = str(path.resolve(strict=False))
    if len(records) > _records_cache_max_rows():
        _RECORDS_CACHE.pop(cache_key, None)
        return

    # Project every record to the full field set before caching, so a
    # cache hit yields exactly what a fresh parse of this file would
    # yield (same as what was just written: `_project_record` fills any
    # field missing from a given record with "", matching how
    # csv.DictWriter/extrasaction wrote that row).
    cached_records = [_project_record(record, fields) for record in records]
    id_index = _build_id_index(cached_records)
    _store_records_cache(cache_key, signature, list(fields), cached_records, id_index, signature[1])


def _refresh_records_cache_after_append(
    collection: str,
    path: Path,
    fields: list[str],
    delta_op: str,
    delta_id: str,
    projected_row: dict[str, str],
    *,
    start_offset: int,
) -> bool:
    """Incrementally update the cache after a fast append. Returns True if
    it did (the caller then skips the full _refresh_records_cache rebuild).

    `start_offset` is the byte offset at which this append's row begins
    (what _append_records_rows returned). The prior entry is only built on
    when it covers the file exactly up to that offset, on the same inode --
    i.e. when it described the file as it stood just before this append.
    If ANOTHER PROCESS appended in between, the prior entry stops short of
    `start_offset`, and deriving the new entry from it would produce a
    list that is missing their rows yet carries the file's current
    signature: a stale entry that passes its own freshness check. That
    shipped. Their record then did not exist in this process -- not in a
    list, not by id -- and the duplicate-id check passed for it, so a
    create with their id was accepted and (append mode folds a repeated id
    as an update) overwrote their record. _update_oidx_after_append, the
    sidecar's twin of this function, has always had this check.
      A prior entry that stops short is left exactly as it is: its old
    signature no longer matches, so the next read goes to
    _try_incremental_cache_entry, which folds everything after its
    covered_bytes -- their rows and this one -- which is what that function
    is for. A prior entry that claims to cover PAST `start_offset` (it was
    parsed while a torn tail was on disk, since truncated) describes bytes
    that are gone, and is dropped.

    The entire point of the fast-append path is O(1) disk work -- calling
    the general _refresh_records_cache after every append would silently
    reintroduce an O(n) cost per write, just moved from disk I/O to cache
    bookkeeping (a full re-projection of every record plus a full
    id_index rebuild). This instead derives the new cache entry from the
    PRIOR entry plus this one delta:

      - create (an id not already in the index): `old_records + [row]`
        and `dict(old_id_index)` plus one new key -- still technically
        O(n) (a fresh list/dict must be built; nothing cached is ever
        mutated in place, see the ALIASING SAFETY note on
        _RECORDS_CACHE), but as bulk C-level copies (list concat, dict
        copy) rather than a Python-level per-record rebuild.
      - update (an id already in the index -- always at the SAME
        position, since _fold_append_rows updates in place): `list(
        old_records)` with one element replaced; the id_index is REUSED
        UNCHANGED (no copy at all), since no id's position moved.
      - delete: a genuine O(n) Python-level index rebuild (removing a
        position means every later position shifts down by one) -- the
        one case this doesn't make cheap. Deletes are the rare case for
        the append-shaped workloads this feature targets (game-server
        state, impression logs, price history), so this is an accepted,
        documented trade rather than a gap.

    Returns False when there is no usable prior entry to build on -- cold
    cache, evicted, over the row-count cache threshold, or (defensively)
    a fields mismatch. The caller (_persist_write's fast-append branch)
    does NOT force a full rebuild in that case (an earlier version of
    this code did, via folded_records_fn() + _refresh_records_cache --
    exactly the O(n)-per-write cost the id->offset sidecar, docs/append-
    only-storage-design.md item 4, exists to eliminate for a collection
    too large to be a "usable prior entry" in the first place). A False
    return simply leaves _RECORDS_CACHE as it was: the next reader either
    hits the sidecar (if the file is append-physical and over threshold)
    or pays one full fold on a genuine cold/small-collection miss, same
    as any other cache miss elsewhere in this module.
    """
    signature = _stat_signature(path)
    if signature is None:
        return True  # nothing to cache either way; nothing left to do

    cache_key = str(path.resolve(strict=False))
    prior = _RECORDS_CACHE.get(cache_key)
    if prior is None or prior[1] != fields:
        return False

    prior_signature, _prior_fields, old_records, old_id_index, prior_covered = prior
    if prior_covered != start_offset or prior_signature[2] != signature[2]:
        if prior_covered > start_offset:
            _RECORDS_CACHE.pop(cache_key, None)
        return False
    if len(old_records) > _records_cache_max_rows():
        _RECORDS_CACHE.pop(cache_key, None)
        return True

    if delta_op == OP_DELETE:
        idx = old_id_index.get(delta_id)
        if idx is None:
            return False
        new_records = old_records[:idx] + old_records[idx + 1:]
        new_id_index = {
            key: (value if value < idx else value - 1)
            for key, value in old_id_index.items()
            if key != delta_id
        }
    else:
        idx = old_id_index.get(delta_id)
        if idx is not None:
            new_records = list(old_records)
            new_records[idx] = projected_row
            new_id_index = old_id_index
        else:
            new_records = old_records + [projected_row]
            new_id_index = dict(old_id_index)
            new_id_index[delta_id] = len(old_records)

    if len(new_records) > _records_cache_max_rows():
        _RECORDS_CACHE.pop(cache_key, None)
        return True

    # This process just performed the append that produced `signature`, so
    # it authoritatively covers the whole current file, same as any other
    # fully-covering entry (see the covered_bytes bullet in the
    # _RECORDS_CACHE block comment above).
    _store_records_cache(cache_key, signature, list(fields), new_records, new_id_index, signature[1])
    return True


def _repair_torn_tail_lines(path: Path) -> None:
    """Trim a torn trailing LINE from a line-oriented file (the sidecar).

    Backward rfind(b"\n") -- quote-BLIND, and correct HERE, for exactly one
    reason: an idx line can never contain a literal tab or newline inside a
    field (ids are restricted to _RECORD_ID_RE; offsets and op are plain
    digits/literals), so "the file ends with \n" really is a complete
    completeness signal for the sidecar.

    It is NOT correct for records.tsv, whose quoted cells may hold
    newlines. That distinction is why this is now a separate function: the
    data file's repair below is quote-aware and costs a scan, and pointing
    the sidecar at it would spend that scan on every append to buy nothing.
    Do not "unify" these; they were one function once, and the shared body
    was wrong for one caller and slow for the other.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size == 0:
        return

    with path.open("rb+") as handle:
        handle.seek(size - 1)
        if handle.read(1) == b"\n":
            return

        window = 8192
        read_from = size
        while read_from > 0:
            read_from = max(0, read_from - window)
            handle.seek(read_from)
            chunk = handle.read(size - read_from)
            idx = chunk.rfind(b"\n")
            if idx >= 0:
                handle.truncate(read_from + idx + 1)
                return
            window *= 2
        handle.truncate(0)


def _repair_torn_tail(path: Path) -> None:
    """Ensure records.tsv ends at a committed CSV row boundary before an
    append lands. QUOTE-AWARE -- substrate bug #2's write side, fixed.

    A write interrupted mid-row leaves a fragment; appending after it
    would concatenate the next row onto the fragment -- and if the
    fragment holds an unclosed quoted field, silently swallow that next
    row. The previous body found "the last row boundary" with
    rfind(b"\n"), which mistakes a newline INSIDE a quoted multi-line
    field for a boundary; worse, its fast path returned immediately
    whenever the file's last byte was "\n" -- including a newline inside
    an unclosed quote -- so the very case that needed repair was the case
    it skipped. Exposure was ~97% of a multi-line row's write window.

    ## Why the first fix was reverted, and what this one does differently

    The 2026-07-20 attempt gated correctness on _RECORDS_CACHE's
    covered_bytes. That value lives ONLY in process memory -- the on-disk
    sidecar header records just the inode -- so the gate read state the
    test harness happened to share: under pytest one interpreter runs the
    whole suite and the cache was warm from other tests' files; standalone
    it was cold every time. "Fails in pytest, passes standalone" was never
    a race; it was a correctness decision delegated to a cache. And a torn
    tail only exists after a process DIED, which is exactly when no cache
    exists.

    So the rule here, stated so nobody re-learns it: **a cache may only
    ever SKIP this repair, never choose where it truncates.**

    ## How it works

    1. SKIP (sound): a warm _OIDX_CACHE entry, inode-matched, whose
       covered_bytes equals the file's size right now. Every covered value
       in that cache is a genuine committed row boundary (from
       _scan_append_tail, which excludes torn tails, or from this
       process's own completed append), so EOF landing exactly on one
       proves the file is clean. _RECORDS_CACHE is deliberately NOT
       consulted -- see the inline comment for why its covered_bytes lies
       about exactly the files that need repair, which is the probable
       mechanism of the original revert.
    2. ANCHOR (cheap): the same sidecar-cache covered, when it is short of
       EOF, is a boundary to scan forward from instead of from zero.
       Append-mode files only ever grow in place (any rewrite is an atomic
       rename and changes the inode), and a correct repair never truncates
       below the last committed boundary, so bytes before a recorded
       boundary are stable under a matching inode.
    3. SCAN: decode the tail with errors="surrogateescape" and take
       _committed_prefix_len -- THE quote-aware answer, the same single
       implementation the read path and object_backup_index use, because a
       second copy of this logic is how the backup module silently carried
       the bug for months. The char prefix is re-encoded to recover the
       exact byte length (surrogateescape round-trips arbitrary bytes).
    4. Truncate to the last committed boundary found. With no anchor this
       is a full O(n) scan -- paid on the first append after a restart,
       which is the one moment a torn tail can actually exist.

    Deliberately NOT trusted: the on-disk sidecar's row_end offsets. They
    would be a durable anchor, but files damaged by the OLD repair may
    carry sidecar offsets that no longer sit on real boundaries, and
    anchoring the fix to state the bug may have corrupted would rebuild
    the bug. Process-local anchors are attested by this process's own
    reads and writes.

    The three strict-xfail acceptance tests that held this behaviour map
    the trigger surface; they were rewritten into regression guards when
    this landed.
    """
    signature = _stat_signature(path)
    if signature is None:
        return
    size = signature[1]
    if size == 0:
        return

    cache_key = str(path.resolve(strict=False))
    anchor = 0

    # ONLY the sidecar cache. _RECORDS_CACHE is deliberately not consulted,
    # and the reason is the probable mechanism of the original revert: a
    # FULL parse stores covered_bytes = signature[1] -- the whole file size
    # -- even when that parse dropped a torn tail (the read fold "accounts
    # for" the torn bytes by knowing they are torn). So on precisely the
    # file that needs repair, a warm records-cache entry reports
    # covered == size and looks like proof of a clean boundary. Warm cache
    # -> skip -> regression; cold cache -> scan -> correct. Under pytest
    # the cache is warm; standalone it is cold. That is the whole
    # "fails in pytest, passes standalone".
    #
    # _OIDX_CACHE's covered comes from _scan_append_tail, which returns the
    # offset up to which parsing is AUTHORITATIVE -- torn tails excluded --
    # or from handle.tell() after this process's own completed append.
    # Every value in it is a genuine committed row boundary.
    oidx = _OIDX_CACHE.get(cache_key)
    if oidx is not None:
        oidx_ino, oidx_covered, _offsets = oidx
        if oidx_ino == signature[2] and 0 < oidx_covered <= size:
            if oidx_covered == size:
                return              # EOF sits exactly on a recorded boundary
            anchor = oidx_covered

    with path.open("rb+") as handle:
        handle.seek(anchor)
        data = handle.read(size - anchor)
        text = data.decode("utf-8", errors="surrogateescape")
        keep_chars = _committed_prefix_len(text)
        committed = anchor + len(
            text[:keep_chars].encode("utf-8", errors="surrogateescape")
        )
        if committed < size:
            handle.truncate(committed)


def _append_records_rows(
    path: Path,
    physical_fields: list[str],
    rows: list[dict[str, str]],
) -> list[tuple[int, int]]:
    """Append one or more pre-built physical rows to an append-format file.

    Each row in `rows` must already carry an `_op` key (OP_UPSERT or
    OP_DELETE). Self-heals a torn tail first (_repair_torn_tail) so the
    new row(s) always land as clean, complete physical lines, then writes
    via csv.writer (not DictWriter -- rows are already fully projected)
    on a text-mode "a" handle, flushing once at the end. Same dialect as
    _write_collection_records: tab-delimited, "\\n" line terminator,
    QUOTE_MINIMAL.

    Returns the (row_start_offset, row_end_offset) byte span written for
    each row, in order -- _persist_write hands these straight to the id
    sidecar (_update_oidx_after_append) so it never has to re-derive them
    with a separate stat or scan. `handle.tell()` on a text-mode stream is
    only reliably a byte offset when nothing has been read from it in
    this session (reading with a stateful decoder can return an opaque
    cookie instead); a pure sequential-write "a" session like this one
    never reads, so it's exact here -- verified empirically (UTF-8,
    non-ASCII content, mid-stream tell() calls all matched the file's
    actual byte length).
    """
    # The replication tripwire (see _write_collection_records). The path is
    # always <data>/collections/<collection>/records.tsv.
    object_replication_journal.assert_covered(path.parent.name)
    object_replication.refuse_follower_write(path.parent.name)
    _repair_torn_tail(path)
    offsets: list[tuple[int, int]] = []
    with path.open("a", newline="") as handle:
        writer = csv.writer(
            handle, delimiter="\t", lineterminator="\n",
            quoting=(csv.QUOTE_ALL if _rows_need_full_quoting(rows) else csv.QUOTE_MINIMAL),
        )
        if handle.tell() == 0:
            # The file has no committed content -- most likely the repair
            # above found a TORN HEADER (intact bytes, no terminating
            # newline: external truncation clipping exactly the trailing
            # byte) and correctly truncated to zero. Appending a bare data
            # row here would leave a headerless file every subsequent read
            # rejects with an uncaught ValueError, having REPORTED SUCCESS
            # for this write -- the torn-header finding in
            # tests/test_durability_torn_write_characterization.py. The
            # header is fully determined by physical_fields, so restore it
            # rather than manufacturing a poisoned file.
            csv.writer(handle, delimiter="\t", lineterminator="\n").writerow(
                physical_fields
            )
        for row in rows:
            start = handle.tell()
            projected = _project_record(row, physical_fields)
            writer.writerow([projected[field] for field in physical_fields])
            offsets.append((start, handle.tell()))
        handle.flush()
    return offsets


# ---------------------------------------------------------------------------
# id -> byte-offset sidecar (docs/append-only-storage-design.md item 4).
#
# SCOPE: every function below is reached only from append-physical code
# paths -- _fast_record_lookup only looks past a _peek_records_cache miss
# into the sidecar when `_physical_header(path)[0] == OP_FIELD`, and
# _persist_write/_write_collection_records only call _update_oidx_after_
# append/_discard_oidx on the append-mode branches. A collection that has
# never been append-mode (no schema ever set "storage": "append") never
# executes a line past that header check: its _physical_header is a plain
# ["id", ...] with no leading `_op`, so the guard is false every time.
# ---------------------------------------------------------------------------


def _oidx_path(records_path: Path) -> Path:
    return records_path.with_name(OIDX_FILE)


def _store_oidx_cache(
    cache_key: str,
    data_ino: int,
    covered_bytes: int,
    id_offsets: dict[str, int],
) -> None:
    _OIDX_CACHE[cache_key] = (data_ino, covered_bytes, id_offsets)
    _OIDX_CACHE.move_to_end(cache_key)
    max_entries = _oidx_cache_max_entries()
    while len(_OIDX_CACHE) > max_entries:
        _OIDX_CACHE.popitem(last=False)


def _records_header_length(path: Path) -> int:
    """Byte length of records.tsv's own physical header line (newline
    included), or 0 if the file is empty/missing. Reads only the first
    physical line -- cheap regardless of file size."""
    try:
        with path.open("rb") as handle:
            return len(handle.readline())
    except OSError:
        return 0


def _scan_append_rows_for_offsets(
    path: Path,
    physical_fields: list[str],
    start_byte: int,
) -> tuple[list[tuple[int, int, str, str]], int, int]:
    """Scan records.tsv from `start_byte` to EOF for complete physical
    rows, returning (entries, covered_bytes, row_count).

    `entries` is one (row_start, row_end, op, id) per row found with a
    non-empty id (blank-id rows -- reachable only via a hand-edited file,
    see _fold_append_rows -- can't be looked up by id, so are simply never
    indexed, though they DO count towards `row_count`, matching
    _parse_append_body's physical_row_count exactly); `covered_bytes` is
    the byte offset up to which scanning is authoritative (>= start_byte,
    equal to it when nothing new/complete was found). `start_byte` must
    land exactly on a row boundary -- every offset this module ever hands
    back here (a prior scan's covered_bytes, or the records-header
    length) always does, since it is always either 0 or a previous
    row_end.

    Torn-tail tolerant exactly like _parse_append_body: a trailing
    unterminated physical line is dropped first (_drop_torn_tail), and a
    row that still fails to parse (or reports more fields than the header
    -- a real corruption, not a torn write) stops consumption at that
    point rather than raising. This function must NEVER raise: it is the
    sidecar's own scan, and the sidecar is never allowed to be less
    tolerant than the reader it exists to speed up (any row it can't
    make sense of just isn't indexed yet -- the caller's `coherent` flag,
    derived from comparing covered_bytes to the file's actual size,
    reports that honestly rather than guessing).

    Delegates the actual scan to _scan_append_tail (shared with the
    records-cache's tail-delta incremental fold, _append_tail_delta_
    records) and projects each full physical row down to just (op, id)
    plus its byte span -- all this function's callers need.
    """
    scanned, covered_bytes = _scan_append_tail(path, physical_fields, start_byte)
    entries: list[tuple[int, int, str, str]] = []
    row_count = 0
    for row_start, row_end, record in scanned:
        row_count += 1
        record_id = record.get("id", "")
        if not record_id:
            continue
        op = record.get(OP_FIELD, OP_UPSERT)
        entries.append((row_start, row_end, op, record_id))

    return entries, covered_bytes, row_count


def _fold_oidx_entries(
    entries: list[tuple[int, int, str, str]],
    *,
    base: dict[str, int] | None = None,
) -> dict[str, int]:
    """Fold sidecar entries last-wins into {id: row_start_offset},
    dropping deleted ids -- the same rule _fold_append_rows applies to
    full rows, applied here to bare offsets.

    Mutates and returns `base` directly when given, rather than copying
    it first: every call site's `base` is either freshly built moments
    earlier with nothing else referencing it (_load_oidx_body's return),
    or is _OIDX_CACHE's own entry being brought up to date in a catch-up
    that is about to replace that same cache slot anyway (see the
    matching note on _update_oidx_after_append for why this dict is safe
    to mutate in place: it's never exposed outside this module). A copy
    here would be a one-time-per-catch-up cost rather than a per-write
    one, so it's lower-stakes than the bug that note describes -- but
    there's no reason to pay even that when nothing needs the old
    version preserved.
    """
    result = base if base is not None else {}
    for row_start, _row_end, op, record_id in entries:
        if op == OP_DELETE:
            result.pop(record_id, None)
        else:
            result[record_id] = row_start
    return result


def _write_oidx_file(
    oidx_path: Path, data_ino: int, entries: list[tuple[int, int, str, str]]
) -> None:
    """Write a fresh sidecar from scratch (REBUILD), atomically (temp file
    + replace) so a concurrent reader never observes a half-written file
    mid-rebuild -- unlike the steady-state append path
    (_append_oidx_lines), which is cheap specifically because it skips
    this."""
    oidx_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = oidx_path.with_name(f".{oidx_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with temp_path.open("w", newline="") as handle:
            handle.write(f"{OIDX_HEADER_TAG}\t{data_ino}\n")
            handle.writelines(
                f"{row_start}\t{row_end}\t{op}\t{record_id}\n"
                for row_start, row_end, op, record_id in entries
            )
        temp_path.replace(oidx_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _append_oidx_lines(
    oidx_path: Path, data_ino: int, entries: list[tuple[int, int, str, str]]
) -> None:
    """Append idx lines to an existing sidecar whose header ino the
    caller has already confirmed matches `data_ino`. Self-heals a torn
    idx tail first (same helper the data file uses -- the format needs no
    CSV awareness to repair: an idx line can never contain a literal tab
    or newline inside a field, since ids are restricted to _RECORD_ID_RE
    and offsets/op are plain digits/literals, so "does the file end with
    \\n" is exactly as reliable a completeness signal here as it is for
    records.tsv)."""
    if not entries:
        return
    _repair_torn_tail_lines(oidx_path)
    with oidx_path.open("a", newline="") as handle:
        handle.writelines(
            f"{row_start}\t{row_end}\t{op}\t{record_id}\n"
            for row_start, row_end, op, record_id in entries
        )
        handle.flush()


def _read_oidx_header(oidx_path: Path) -> int | None:
    """Return the data_ino recorded in the sidecar's header line, or None
    when the file is missing, empty, or its header doesn't parse (all
    treated identically by the caller: rebuild)."""
    try:
        with oidx_path.open("r", newline="") as handle:
            first_line = handle.readline()
    except (OSError, UnicodeDecodeError, ValueError):
        # A sidecar corrupted with non-UTF-8 bytes must read as "header
        # does not parse" -> rebuild, per _load_oidx's own contract
        # ("100% best-effort and NEVER raises"). Catching only OSError
        # here let a garbage sidecar crash every read of the collection
        # instead of self-healing -- the atomicity characterization's
        # sidecar finding.
        return None
    parts = first_line.rstrip("\n").split("\t")
    if len(parts) != 2 or parts[0] != OIDX_HEADER_TAG:
        return None
    try:
        return int(parts[1])
    except ValueError:
        return None


def _load_oidx_body(
    oidx_path: Path,
) -> tuple[dict[str, int], int | None, int] | None:
    """Parse a sidecar's data lines (everything after the header) into
    ({id: offset}, covered_bytes, indexed_row_count). Returns None when the
    file can't be trusted at all (missing, or a data line doesn't have
    exactly the 4 expected columns / non-integer offsets -- genuine
    corruption, not a torn write, so this doesn't try to salvage a prefix:
    the caller rebuilds instead of guessing).

    covered_bytes is None when there are no data lines yet (a header-only
    sidecar, e.g. right after this collection's very first indexed
    write): the caller supplies the real baseline in that case
    (_records_header_length), since a brand-new sidecar covers exactly
    the data file's own header bytes, not zero.

    indexed_row_count is the number of body lines parsed -- one per
    PHYSICAL row of records.tsv this sidecar has indexed (create, update,
    and delete rows all count; only the blank-id rows
    _scan_append_rows_for_offsets never indexes are excluded, per that
    function's docstring). Exists for object_records.append_collection_
    stats' cheap physical-row-count path (a "pure line-count read of the
    sidecar", avoiding a full fold of records.tsv) -- no other caller
    needs it, so it costs this function nothing beyond incrementing a
    counter already being iterated for the fold below.

    A torn last line (the file doesn't end with "\\n") is dropped, same
    rule as everywhere else: an idx line, like a data row, is only
    trustworthy once its own newline lands.
    """
    try:
        text = oidx_path.read_text()
    except OSError:
        return None
    lines = text.split("\n")
    if not lines or not lines[0].startswith(f"{OIDX_HEADER_TAG}\t"):
        return None

    body_lines = lines[1:]
    if body_lines and body_lines[-1] == "":
        body_lines = body_lines[:-1]  # file ends with \n -- drop the trailing empty split
    elif body_lines:
        body_lines = body_lines[:-1]  # torn last line -- drop it, unindexed

    result: dict[str, int] = {}
    covered_bytes: int | None = None
    indexed_row_count = 0
    for line in body_lines:
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) != 4:
            return None
        try:
            row_start = int(parts[0])
            row_end = int(parts[1])
        except ValueError:
            return None
        op, record_id = parts[2], parts[3]
        if op == OP_DELETE:
            result.pop(record_id, None)
        else:
            result[record_id] = row_start
        covered_bytes = row_end
        indexed_row_count += 1

    return result, covered_bytes, indexed_row_count


def _oidx_get_row(
    path: Path, physical_fields: list[str], offset: int
) -> dict[str, str] | None:
    """Seek to `offset` in records.tsv and parse exactly the one physical
    row starting there, returning the LOGICAL record (id + fields, `_op`
    stripped) -- or None if the row can't be read/parsed cleanly, which
    the caller treats as "sidecar inconclusive, fall back to a full
    fold" rather than as "record missing"."""
    # Read the full LOGICAL row via csv, not a raw readline(). A row whose
    # value contains an embedded newline (a quoted field spanning several
    # physical lines -- e.g. multi-line text, or pretty-printed JSON) must be
    # consumed to its real row terminator; a readline() would stop at the
    # first '\n' byte and silently return a truncated (often unparseable)
    # value. csv.reader over the file from `offset` handles the quoted-field
    # continuation exactly as the full-fold path (_parse_append_body) does,
    # keeping the by-id read consistent with it. Any read/parse trouble ->
    # None, so the caller falls back to a full fold rather than trusting a
    # partial row.
    try:
        handle = path.open("rb")
    except OSError:
        return None
    try:
        handle.seek(offset)
        text = io.TextIOWrapper(handle, encoding="utf-8", newline="")
        row = next(csv.reader(text, delimiter="\t"))
    except (OSError, UnicodeDecodeError, StopIteration, csv.Error):
        return None
    finally:
        handle.close()
    field_count = len(physical_fields)
    if not row or len(row) > field_count:
        return None
    record = {
        physical_fields[i]: (row[i] if i < len(row) else "")
        for i in range(field_count)
    }
    return {key: value for key, value in record.items() if key != OP_FIELD}


def _load_oidx(path: Path) -> tuple[dict[str, int], bool]:
    """Return ({id: row_start_offset}, coherent) for `path`'s CURRENT
    append-mode content, using and maintaining the on-disk sidecar plus
    the small in-memory _OIDX_CACHE LRU.

    `coherent` is True exactly when the returned dict accounts for every
    byte of the file as observed by this call's own stat -- i.e. it is
    safe to treat "id not in the dict" as proof the id doesn't currently
    exist. False means only a best-effort snapshot could be produced
    (normally: a torn tail at EOF from a write that crashed before
    self-healing) and callers must not treat an absence -- or, to be
    conservative, even a presence -- as authoritative; see
    _fast_record_lookup, the only caller, which falls all the way back to
    a full fold whenever this is False.

    100% best-effort and NEVER raises: any inconsistency (missing sidecar,
    corrupt sidecar, inode mismatch, a data file that shrank under a
    stable inode -- e.g. a torn-tail repair truncation) triggers a
    rebuild (one sequential scan of records.tsv) rather than propagating
    an error, per docs/append-only-storage-design.md: the sidecar is
    "never required for correctness."
    """
    try:
        st = path.stat()
    except OSError:
        return {}, False
    data_ino = st.st_ino
    data_size = st.st_size
    cache_key = str(path.resolve(strict=False))

    cached = _OIDX_CACHE.get(cache_key)
    if cached is not None:
        cached_ino, cached_covered, cached_dict = cached
        if cached_ino == data_ino and cached_covered <= data_size:
            if cached_covered == data_size:
                _OIDX_CACHE.move_to_end(cache_key)
                return cached_dict, True
            physical_fields = _physical_header(path)
            if physical_fields and physical_fields[0] == OP_FIELD:
                entries, new_covered, _row_count = _scan_append_rows_for_offsets(
                    path, physical_fields, cached_covered
                )
                new_dict = _fold_oidx_entries(entries, base=cached_dict)
                _append_oidx_lines(_oidx_path(path), data_ino, entries)
                _store_oidx_cache(cache_key, data_ino, new_covered, new_dict)
                return new_dict, new_covered == data_size
        # ino mismatch, or the file shrank under a stable inode: this
        # in-memory snapshot can't be trusted as a base -- drop it and
        # fall through to the on-disk / rebuild path below.
        _OIDX_CACHE.pop(cache_key, None)

    physical_fields = _physical_header(path)
    if not physical_fields or physical_fields[0] != OP_FIELD:
        return {}, False

    oidx_path = _oidx_path(path)
    header_ino = _read_oidx_header(oidx_path)
    if header_ino == data_ino:
        loaded = _load_oidx_body(oidx_path)
        if loaded is not None:
            body_dict, body_covered, _body_row_count = loaded
            covered = body_covered if body_covered is not None else _records_header_length(path)
            if covered <= data_size:
                if covered < data_size:
                    entries, covered, _row_count = _scan_append_rows_for_offsets(
                        path, physical_fields, covered
                    )
                    body_dict = _fold_oidx_entries(entries, base=body_dict)
                    _append_oidx_lines(oidx_path, data_ino, entries)
                _store_oidx_cache(cache_key, data_ino, covered, body_dict)
                return body_dict, covered == data_size
            # covered > data_size: the data file shrank under a stable
            # ino -- fall through to a full rebuild rather than trust a
            # sidecar that claims to know about bytes no longer there.

    # REBUILD: a full sequential scan of records.tsv from its own header,
    # functionally equivalent to the classic full-fold parse this branch
    # replaces for an over-threshold collection -- so, like that parse
    # (_parse_records_file -> _maybe_flag_auto_compact), it's also the
    # right place to (re-)evaluate auto-compaction. Incremental catch-up
    # above deliberately does NOT re-flag: this is a documented, narrower
    # trigger window than the pre-sidecar behavior (every full fold used
    # to re-check on every cold read) -- a collection gets an accurate
    # check whenever its sidecar needs rebuilding (first use past the
    # cache threshold, or any time compaction/a mode switch/corruption
    # invalidates it) but not on every subsequent catch-up scan. Flagging
    # on every catch-up too would need a persisted running physical-row
    # count in the sidecar itself; not worth the format complexity for a
    # threshold heuristic that self-corrects the next time a rebuild does
    # happen.
    header_bytes = _records_header_length(path)
    entries, covered, row_count = _scan_append_rows_for_offsets(path, physical_fields, header_bytes)
    fresh_dict = _fold_oidx_entries(entries)
    _write_oidx_file(oidx_path, data_ino, entries)
    _store_oidx_cache(cache_key, data_ino, covered, fresh_dict)
    if covered == data_size:
        _maybe_flag_auto_compact(path, physical_row_count=row_count, live_row_count=len(fresh_dict))
    return fresh_dict, covered == data_size


def _discard_oidx(path: Path) -> None:
    """Drop any sidecar tracking (in-memory and on-disk) for `path` --
    called after a full rewrite of an append-physical file (compaction, a
    mode-transition rewrite in either direction, or the new-field
    fallback rewrite): the rewrite gives the file a new inode via
    temp+rename, which would make any existing sidecar's header ino stale
    even without this (the next _load_oidx would detect the mismatch and
    rebuild on its own) -- this just does it eagerly so a compacted or
    mode-switched collection's directory doesn't carry a permanently
    orphaned `.records.oidx` around
    (docs/append-only-storage-design.md Sidecars: "delete or rebuild
    sidecar after the rewrite"). Never called for a collection with no
    append-mode history -- see the SCOPE note above this section -- so a
    purely classic collection's write path never reaches here. Best-
    effort: an unlink failure is not a correctness problem, so this never
    raises.
    """
    cache_key = str(path.resolve(strict=False))
    _OIDX_CACHE.pop(cache_key, None)
    try:
        _oidx_path(path).unlink()
    except OSError:
        pass


def _update_oidx_after_append(
    path: Path,
    rows: list[dict[str, str]],
    offsets: list[tuple[int, int]],
) -> None:
    """Keep the sidecar in sync with a fast append, in O(1): appends
    matching idx line(s) to the on-disk sidecar and updates the in-memory
    _OIDX_CACHE entry -- but ONLY when that entry is already warm for
    this path. When it isn't, this does nothing at all: a write must
    never pay to build or maintain a sidecar nobody is currently reading
    through (see _load_oidx, which lazily builds/catches-up on the next
    point op that actually needs it -- "Sidecar builds lazily on first
    over-threshold op").

    `offsets` are exactly what _append_records_rows just returned for
    `rows` (same order, same length) -- no re-derivation (stat or scan)
    needed to keep this O(1) regardless of collection size.

    Mutates `cached_dict` IN PLACE rather than copying it first, UNLIKE
    _refresh_records_cache_after_append's equivalent step for
    _RECORDS_CACHE (which always copies, even on its "fast" path -- see
    that function's docstring). That copy is safe there because
    _RECORDS_CACHE's records/id_index are handed across the public API
    (get/list return values, directly or via one more copy) and so must
    never be mutated out from under an earlier caller -- and it's AFFORD-
    ABLE there because _RECORDS_CACHE only ever holds collections at or
    under DBBASIC_RECORDS_CACHE_MAX_ROWS. Neither holds for this dict: it
    is never exposed outside this module (every public entry point that
    might have sourced data from it -- get/create/update/delete via
    _fast_record_lookup -- only ever calls dict.get() on it and returns a
    freshly-parsed ROW, never the dict itself), and it exists specifically
    FOR collections too large for a copy to be the cheap operation it is
    for _RECORDS_CACHE (a 1M-entry dict copy alone was measured to add
    ~35-40ms to every single write here -- see the sidecar benchmark
    report -- reintroducing real per-write cost in exactly the size
    regime this feature exists to make O(1) again). A concurrent
    lock-free reader's dict.get() racing this mutation is benign under
    the GIL (each op is atomic; a race can only return a value from
    just-before or just-after the write, never corrupt memory or raise)
    -- the same class of eventual-consistency already documented and
    accepted for _RECORDS_CACHE's own CONCURRENCY note above.
    """
    cache_key = str(path.resolve(strict=False))
    cached = _OIDX_CACHE.get(cache_key)
    if cached is None:
        return
    cached_ino, cached_covered, cached_dict = cached
    if cached_covered != offsets[0][0]:
        # The cached view doesn't start exactly where this append starts
        # (should not happen -- writes are serialized under the caller's
        # file lock and this cache is only ever advanced by this same
        # process's own writes/reads) -- rather than risk recording wrong
        # offsets, drop it; the next _load_oidx call resyncs or rebuilds.
        _OIDX_CACHE.pop(cache_key, None)
        return

    entries: list[tuple[int, int, str, str]] = []
    for row, (start, end) in zip(rows, offsets, strict=True):
        op = row.get(OP_FIELD, OP_UPSERT)
        record_id = row.get("id", "")
        entries.append((start, end, op, record_id))
        if op == OP_DELETE:
            cached_dict.pop(record_id, None)
        else:
            cached_dict[record_id] = start

    _append_oidx_lines(_oidx_path(path), cached_ino, entries)
    _store_oidx_cache(cache_key, cached_ino, offsets[-1][1], cached_dict)


def _fast_record_lookup(
    collection: str,
    path: Path,
    record_id: str,
    *,
    need_row: bool,
) -> tuple[
    list[str],
    bool,
    dict[str, str] | None,
    list[dict[str, str]] | None,
    dict[str, int] | None,
]:
    """Resolve (fields, exists, existing_row, records_ref, id_index_ref)
    for one record id -- the shared point-op resolver behind get/create/
    update/delete, in increasing order of cost:

      1. A warm _RECORDS_CACHE hit (_peek_records_cache) -- the ordinary
         fast path for any collection at or under
         DBBASIC_RECORDS_CACHE_MAX_ROWS once touched once. records_ref/
         id_index_ref are the module cache's own objects (never mutate --
         see the _RECORDS_CACHE ALIASING SAFETY note).
      2. On a miss, if the file is append-physical: the id->offset
         sidecar (_load_oidx). Answers in O(1) without ever folding the
         file -- this is the whole point of the sidecar (docs/append-
         only-storage-design.md item 4): a collection too large for
         _RECORDS_CACHE no longer pays an O(n) fold on every write.
         Trusted only when _load_oidx reports `coherent` -- otherwise
         (a torn tail at EOF from an unfinished write) this falls all the
         way through to step 3 rather than risk a wrong answer.
         records_ref/id_index_ref are None in this case: the fast-append
         write path this enables never needs the full record list (see
         _persist_write's folded_records_fn, which forces its own full
         fold via _cache_entry lazily, only if a rare full-rewrite path
         is chosen instead of a fast append).
      3. _cache_entry -- the original full fold, unchanged, used for
         classic-mode files, a genuinely cold/small collection's first
         touch, and any sidecar-inconclusive case above.

    fields is always the LOGICAL field list (no `_op`). `existing_row`,
    when requested via need_row and the id exists, is always a fresh,
    independent copy safe to hand across the public API or mutate.
    """
    cached = _peek_records_cache(path)
    if cached is not None:
        fields, records_ref, id_index_ref = cached
        index = id_index_ref.get(record_id)
        existing_row = dict(records_ref[index]) if (need_row and index is not None) else None
        return fields, index is not None, existing_row, records_ref, id_index_ref

    physical_header = _physical_header(path)
    if physical_header and physical_header[0] == OP_FIELD:
        id_offsets, coherent = _load_oidx(path)
        if coherent:
            offset = id_offsets.get(record_id)
            if offset is None:
                return physical_header[1:], False, None, None, None
            if not need_row:
                return physical_header[1:], True, None, None, None
            row = _oidx_get_row(path, physical_header, offset)
            if row is not None:
                return physical_header[1:], True, row, None, None
            # Row unreadable at its recorded offset despite a coherent
            # sidecar -- shouldn't happen; be conservative and fall
            # through to the authoritative full fold below.

    fields, records_ref, id_index_ref = _cache_entry(collection, path)
    index = id_index_ref.get(record_id)
    existing_row = dict(records_ref[index]) if (need_row and index is not None) else None
    return fields, index is not None, existing_row, records_ref, id_index_ref


def _collection_storage_mode(
    collection: str,
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> str:
    """Return a collection's storage mode from its schema's `storage` key.

    Defaults to classic when the schema has no `storage` key, is derived
    (no manual schema file), or doesn't exist yet -- see
    object_schemas.normalize_schema, which validates the key at schema-
    write time, so any value reaching here is already known-good, but this
    stays defensive rather than trusting that unconditionally.
    """
    try:
        schema = object_schemas.get_schema(collection, base_dir=base_dir, roots=roots)
    except object_schemas.SchemaNotFoundError:
        return object_schemas.STORAGE_CLASSIC
    mode = schema.get("storage", object_schemas.STORAGE_CLASSIC)
    return mode if mode in object_schemas.VALID_STORAGE_MODES else object_schemas.STORAGE_CLASSIC


def _persist_write(
    collection: str,
    path: Path,
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
    prior_fields: list[str],
    merged_fields: list[str],
    folded_records_fn,
    delta_row: dict[str, str] | None,
    delta_op: str,
    delta_id: str,
) -> None:
    """Persist one create/update/delete, choosing the write strategy.

    `folded_records_fn` is a zero-argument callable that builds the FULL
    folded record set after this op (a fresh, safe-to-mutate copy -- see
    the callers in create/update/delete_collection_record). It is called
    LAZILY, only on a full-rewrite path, and never on the fast-append
    path: the whole point of a fast append is O(1) work, and building
    that full copy is an O(n) cost callers can otherwise skip entirely
    (see _refresh_records_cache_after_append, which updates the cache
    from its own prior entry plus this one delta instead). `delta_row`/
    `delta_op`/`delta_id` describe just this one op's row, used only by
    the fast-append path. Chooses among (see
    docs/append-only-storage-design.md and the Decisions this module's
    implementation is bound by):

      - FAST APPEND: storage is "append", the file is already physically
        in append format, this write doesn't introduce a field the
        current header lacks, and no auto-compaction is pending for this
        collection -- append one row, then update whichever of
        _RECORDS_CACHE / the id->offset sidecar (docs/append-only-
        storage-design.md item 4) is already warm for this path, in O(1),
        via _refresh_records_cache_after_append / _update_oidx_after_
        append. Neither is FORCED warm here: a collection too large for
        _RECORDS_CACHE (the case the sidecar exists for) is left
        uncached by design, and a sidecar nobody has read through yet is
        left unbuilt (see _update_oidx_after_append) -- either would mean
        paying the exact O(n) fold-per-write cost this branch exists to
        avoid, just moved from "on every write" to "on every write that
        happens to miss the cache," which is most of them for a
        write-hot, over-threshold collection.
      - TRANSITION-IN: storage is "append" but the file isn't (yet) in
        append format (including a brand new collection) -- one full
        rewrite that adds the `_op` header column, applying this op in
        the same pass.
      - NEW-FIELD FALLBACK / AUTO-COMPACT: storage is "append", the file
        is already append-format, but this write needs a header column
        the file doesn't have yet, or a prior read flagged this
        collection for compaction -- a full rewrite that folds current
        content, applies this op, and (in the new-field case) extends the
        header. Still `_op`-columned.
      - COMPACT-TO-CLASSIC: storage is "classic" but the file is still
        physically in append format (opt-out just happened) -- one full
        rewrite that folds current content, applies this op, and drops
        the `_op` column.
      - CLASSIC: storage is "classic" and the file already is (or never
        was anything but) classic format -- the original full-rewrite
        behavior, completely unchanged.
    """
    desired_mode = _collection_storage_mode(collection, base_dir=base_dir, roots=roots)
    physical_header = _physical_header(path)
    file_is_append_physical = bool(physical_header) and physical_header[0] == OP_FIELD
    cache_key = str(path.resolve(strict=False))
    new_field_introduced = merged_fields != prior_fields
    pending_compaction = cache_key in _PENDING_COMPACTION

    if (
        desired_mode == object_schemas.STORAGE_APPEND
        and file_is_append_physical
        and not new_field_introduced
        and not pending_compaction
    ):
        physical_fields = [OP_FIELD, *merged_fields]
        row = dict(delta_row) if delta_row is not None else {}
        row["id"] = delta_id
        row[OP_FIELD] = delta_op
        offsets = _append_records_rows(path, physical_fields, [row])
        projected_row = _project_record(row, merged_fields)
        _refresh_records_cache_after_append(
            collection, path, merged_fields, delta_op, delta_id, projected_row,
            start_offset=offsets[0][0],
        )
        _update_oidx_after_append(path, [row], offsets)
        return

    if file_is_append_physical:
        _discard_oidx(path)
    # folded_records_fn() is called BEFORE the discard below (not after,
    # as it may look more natural) because, on the sidecar-sourced lookup
    # path, it can itself force a fresh full fold (_cache_entry ->
    # _parse_records_file), which re-evaluates and can re-set auto-compact
    # flagging for this same cache_key from the PRE-write content. This
    # write is about to make that stale regardless of what it flagged
    # (append: compacting; classic/transition: rewriting from scratch
    # either way), so the discard must be the last word.
    folded_records = folded_records_fn()
    _PENDING_COMPACTION.discard(cache_key)
    if desired_mode == object_schemas.STORAGE_APPEND:
        physical_fields = [OP_FIELD, *merged_fields]
        _write_collection_records(
            collection, path, physical_fields, folded_records, cache_fields=merged_fields
        )
    else:
        _write_collection_records(collection, path, merged_fields, folded_records)


# --- the replication journal (object_replication_journal) ---------------------------
#
# A write to a replicated collection, inside its records file lock:
#   1. _journal_settle: the collection's newest batch that this process has not
#      seen settle is checked against the file. Rows still at an entry's
#      before_rev get a compensating entry (the writer died, or its data write
#      raised, between its append and its data); the entry is NEVER applied: no
#      caller was told it succeeded. Before anything is read for the write.
#   2. the gates run as always; a refused write appends nothing.
#   3. _journalled_write appends the entry (journal first), then the data is
#      written inside it. If the data write raises, the same settle runs at once.
# With the feature off every helper here returns at its first line.


def _journal_settle(collection: str, path: Path, *, base_dir: Path | str,
                    roots: Iterable[Path] | None, force: bool = False) -> str:
    """Settle the collection's newest unsettled batch. Records lock held.
    ``force``: even when this process does not journal the collection (a
    prune checkpointing what the journal holds).

    If appending a compensation fails, this raises and nothing is marked
    settled: the write is refused and the next settle tries again."""
    if not force and not object_replication_journal.is_replicated(collection):
        return "off"
    entry = object_replication_journal.newest_unsettled(base_dir, collection)
    # A restore that died part way is finished here too, not only at the
    # next server start (newest_unsettled has just read state.json).
    if object_replication_journal.finish_restore_if_flagged(base_dir):
        entry = object_replication_journal.newest_unsettled(base_dir, collection)
    if entry is None:
        return "none"
    outcome = _settle_journal_batch(collection, path, entry, base_dir=base_dir)
    if outcome != "diverged":
        # A divergence stays unsettled: every settle reports it again until
        # a person mends the row (or a newer write supersedes the batch).
        object_replication_journal.mark_settled(base_dir, collection, entry["seq"])
    return outcome


def journal_checkpoint(collection: str, *, base_dir: Path | str = DEFAULT_DATA_DIR,
                       roots: Iterable[Path] | None = None) -> dict[str, Any] | None:
    """object_replication_journal.checkpoint_stream: settle, then write a
    checkpoint, both under the records lock (so nothing for the collection
    is appended between). Whether or not this process journals it."""
    if not object_replication_journal.enabled():
        return None
    path = collection_records_file(collection, base_dir=base_dir)
    with _records_file_lock(path):
        outcome = _journal_settle(collection, path, base_dir=base_dir, roots=roots, force=True)
        if outcome == "diverged":
            # Never checkpoint over a divergence: it would hide it from every
            # later settle. It stays reported, and its segment stays.
            raise object_replication_journal.JournalDivergedError(
                f"{collection}: the newest journal batch matches neither side of the file; "
                "not checkpointed (see the replication ops events)")
        return object_replication_journal.write_checkpoint(base_dir, collection)


def journal_settle_tail(collection: str, *, base_dir: Path | str = DEFAULT_DATA_DIR,
                        roots: Iterable[Path] | None = None) -> str:
    """object_replication_journal.settle_tail: settle under the records lock."""
    if not object_replication_journal.is_replicated(collection):
        return "off"
    path = collection_records_file(collection, base_dir=base_dir)
    with _records_file_lock(path):
        return _journal_settle(collection, path, base_dir=base_dir, roots=roots)


class ReplicationSnapshotTooLargeError(Exception):
    """The records file is already bigger than the largest snapshot allowed."""


def replication_snapshot(collection: str, *, base_dir: Path | str = DEFAULT_DATA_DIR,
                         roots: Iterable[Path] | None = None,
                         max_file_bytes: int | None = None) -> dict[str, Any]:
    """Every row of a replicated collection, exactly as of one journal entry:
    {"epoch", "seq", "chain", "fields", "records"} (GET /replication/snapshot).

    Taken under the records file lock, which every writer of the collection
    holds from before its journal entry until after its data is written. So
    while this holds it no write is half done: the journal head read here
    (``seq``, and ``chain``, the hash of entry ``seq``) and the rows read
    next describe the same moment. Entries above ``seq`` for OTHER streams
    may be appended meanwhile; none for this one can.

    The newest batch is settled first, as a writer would: a write that died
    between its entry and its data (never acknowledged) is compensated
    before the head is read, so a reader that seeds from this and then pulls
    from ``seq`` never meets a compensation for a row it was not given.
    JournalDivergedError when the file matches neither side of that batch:
    nobody is seeded from a state the journal cannot explain.

    Rows are projected to the header (every field present, "" for empty),
    sorted by id. A read: no gate, no permission filter, no reaction; the
    caller has already decided who may ask (a replication key's scope).
    Lock order: the records lock, then the journal lock, as for a write.

    What it costs the writers, since anyone holding a key can ask:
    ``max_file_bytes`` refuses (ReplicationSnapshotTooLargeError) before the
    lock is taken or a row is read when the records file is already bigger
    than the answer may be. A row is longer as JSON than as a TSV line, so
    such a file cannot give an answer under the limit; an append-mode file
    also holds superseded rows, and compacting it may bring it under. And
    the file is parsed BEFORE the lock (as any reader does), so under the
    lock the rows usually come from the cache, or from the few bytes
    written since, rather than from a cold parse with every writer waiting."""
    path = collection_records_file(collection, base_dir=base_dir)
    try:
        size = os.stat(path).st_size
    except OSError:
        size = 0
    if max_file_bytes is not None and size > max_file_bytes:
        raise ReplicationSnapshotTooLargeError(collection)
    if size:
        _cache_entry(collection, path)  # warm, outside the lock
    with _records_file_lock(path):
        if _journal_settle(collection, path, base_dir=base_dir, roots=roots) == "diverged":
            raise object_replication_journal.JournalDivergedError(
                f"{collection}: the newest journal batch matches neither side of the file; "
                "no snapshot (see the replication ops events)")
        head = object_replication_journal.bounds(base_dir)
        fields: list[str] = []
        rows: list[dict[str, str]] = []
        if path.exists():
            cached_fields, records, _index = _cache_entry(collection, path)
            fields = list(cached_fields)
            rows = [_project_record(row, fields) for row in records]
    rows.sort(key=lambda row: str(row.get("id", "")))
    return {"epoch": head["epoch"], "seq": head["head_seq"], "chain": head["head_hash"],
            "fields": fields, "records": rows}


def replication_digest(collection: str, *, base_dir: Path | str = DEFAULT_DATA_DIR,
                       roots: Iterable[Path] | None = None,
                       settle: bool = True) -> dict[str, Any]:
    """{"seq", "count", "hash"}: object_replication_journal.collection_digest
    of the collection with the journal head at that moment, both under the
    records file lock (GET /replication/digest). ``settle`` (the primary):
    the newest batch is settled first, as replication_snapshot does. A
    divergence there does not stop a digest: it describes the file as it
    is, and a reader comparing it is how the divergence gets noticed."""
    path = collection_records_file(collection, base_dir=base_dir)
    with _records_file_lock(path):
        if settle:
            _journal_settle(collection, path, base_dir=base_dir, roots=roots)
        head = object_replication_journal.bounds(base_dir)
        digest = object_replication_journal.collection_digest(base_dir, collection)
    return {"seq": head["head_seq"], "count": digest["count"], "hash": digest["hash"]}


def _journal_local_rev(collection: str, path: Path, record_id: str) -> str:
    """compute_record_rev of the stored row (projected to the header), or
    "" when there is no such row. Records lock held."""
    fields, exists, row, _records, _index = _fast_record_lookup(
        collection, path, record_id, need_row=True)
    if not exists or row is None:
        return ""
    return object_replication_journal.row_rev(_project_record(row, fields))


def _settle_journal_batch(collection: str, path: Path, entry: Mapping[str, Any], *,
                          base_dir: Path | str) -> str:
    """Undo what never landed of the batch ``entry`` belongs to, or (when
    ``entry`` is a compensation) of the batch it compensates: every row of
    that original batch is checked, so a compensation that was itself cut
    short is finished. Reads across segments. Returns "current",
    "compensated" or "diverged"."""
    journal = object_replication_journal
    original, done = journal.batch_to_settle(base_dir, collection, dict(entry))
    compensations: list[dict[str, Any]] = []
    outcome = "current"
    for item in original:
        kind, body = item.get("kind"), item.get("body") or {}
        if kind == journal.KIND_RECORD:
            if (item["seq"], str(body.get("id"))) in done:
                continue
            have = _journal_local_rev(collection, path, body["id"])
            if have == body.get("after_rev", ""):
                continue
            if have == body.get("before_rev", ""):
                compensations.append(journal.compensating_body(body, item["seq"]))
                continue
            _report_journal_divergence(collection, item, body["id"], have, base_dir=base_dir)
            outcome = "diverged"
        elif kind == journal.KIND_PRUNE:
            for record_id, before_rev in body.get("removed") or []:
                if (item["seq"], str(record_id)) in done:
                    continue
                have = _journal_local_rev(collection, path, record_id)
                if have == "":
                    continue
                if have != before_rev:
                    _report_journal_divergence(collection, item, record_id, have,
                                               base_dir=base_dir)
                    outcome = "diverged"
                    continue
                # Undoing a prune re-adds the row, which a prune entry does
                # not carry: the file still holds it, so read it.
                fields, _exists, row, _r, _i = _fast_record_lookup(
                    collection, path, record_id, need_row=True)
                compensations.append(_prune_undo_body(
                    record_id, _project_record(row or {}, fields), fields, item["seq"]))
    if compensations:
        if len(compensations) > 1:
            for index, body in enumerate(compensations):
                body["part"] = [index, len(compensations)]
        written = journal.append(base_dir, [(collection, journal.KIND_RECORD, body)
                                            for body in compensations])
        if outcome != "diverged":
            journal.mark_settled(base_dir, collection, written[-1]["seq"])
        if outcome == "current":
            outcome = "compensated"
    return outcome


def _prune_undo_body(record_id: str, row: dict[str, str], fields: list[str],
                     seq: int) -> dict[str, Any]:
    return {
        "action": "create", "id": record_id, "before": None, "after": row,
        "before_rev": "", "after_rev": object_replication_journal.row_rev(row),
        "fields": list(fields),
        "change": None, "compensates": seq,
    }


def _report_journal_divergence(collection: str, entry: Mapping[str, Any], record_id: str,
                               local_rev: str, *, base_dir: Path | str) -> None:
    """The file holds neither side of a journalled change: nothing is
    written; an ops event and a line on stderr say so."""
    object_replication_journal.report_divergence(base_dir, collection, dict(entry), record_id,
                                                 local_rev)


def _journal_record_items(
    collection: str,
    *,
    action: str,
    record_id: str,
    before: Callable[[], dict[str, str]] | None,
    after: Callable[[], dict[str, str]] | None,
    fields: list[str],
    record_changes: bool,
    actor: str | None,
    change_rows: Callable[[dict[str, str] | None], tuple[Any, Any]],
) -> tuple[list[tuple[str, dict[str, Any]]] | None, dict[str, Any] | None]:
    """(journal items, the change-log entry to write after the data) for one
    record write; (None, None) when the collection is not replicated. The
    change entry is built here so the journal can carry it, and written by
    the caller exactly where it always was."""
    if not object_replication_journal.is_replicated(collection):
        return None, None
    before_row = before() if before is not None else None
    after_row = after() if after is not None else None
    change = None
    if record_changes:
        change_before, change_after = change_rows(after_row)
        change = object_record_changes.build_record_change(
            collection=collection, record_id=record_id, action=action,
            before=change_before, after=change_after, actor=actor or "unattributed",
            correlation_id=object_correlation.current_correlation_id(),
        )
    body = object_replication_journal.record_body(
        action=action, record_id=record_id, before=before_row, after=after_row,
        fields=fields, change=change,
    )
    return [(object_replication_journal.KIND_RECORD, body)], change


def _journal_prune_items(removed_rows: Mapping[str, dict[str, str]],
                         fields: list[str]) -> list[tuple[str, dict[str, Any]]]:
    ids = sorted(removed_rows)
    chunk = object_replication_journal.PRUNE_CHUNK
    return [
        (object_replication_journal.KIND_PRUNE, {
            "removed": [[record_id, object_replication_journal.row_rev(removed_rows[record_id])]
                        for record_id in ids[start:start + chunk]],
            "fields": list(fields),
        })
        for start in range(0, len(ids), chunk)
    ]


def write_seed_file_journalled(
    collection: str,
    content: bytes,
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
    actor: str,
    write_bytes: Callable[[Path, bytes], None],
) -> bool:
    """A package seed's byte-for-byte copy into a REPLICATED collection that
    has no records file (replication plan, row 10). Under the records file
    lock: the seed is parsed, one journal create per row is appended, then
    ``write_bytes`` lands the file, then one change-log create per row is
    written (what object_packages._attribute_seed_records does for an
    unreplicated seed). Returns False, writing nothing, when the collection
    has a records file by now; ValueError for a seed with a repeated id."""
    path = collection_records_file(collection, base_dir=base_dir)
    with _records_file_lock(path):
        _journal_settle(collection, path, base_dir=base_dir, roots=roots)
        if path.exists():
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        staging = path.with_name(f".{path.name}.seed.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            staging.write_bytes(content)
            fields, rows = _parse_records_file(collection, staging)
        finally:
            staging.unlink(missing_ok=True)
        seen: set[str] = set()
        for row in rows:
            if row.get("id") in seen:
                raise ValueError(f"seed for replicated collection {collection} repeats id "
                                 f"{row.get('id')!r}")
            seen.add(str(row.get("id")))
        extra_names = _extra_field_names(collection, base_dir=base_dir, roots=roots)
        items: list[tuple[str, dict[str, Any]]] = []
        changes: list[dict[str, Any]] = []
        for row in rows:
            stored = _project_record(row, fields)
            change = object_record_changes.build_record_change(
                collection=collection, record_id=stored["id"], action="create", before=None,
                after=_surface_extra(dict(stored), extra_names=extra_names), actor=actor,
            )
            changes.append(change)
            items.append((object_replication_journal.KIND_RECORD,
                          object_replication_journal.record_body(
                              action="create", record_id=stored["id"], before=None,
                              after=stored, fields=fields, change=change)))
        with _journalled_write(collection, path, base_dir=base_dir, roots=roots,
                               items=items):
            write_bytes(path, content)
        for change in changes:
            object_record_changes.write_record_change(change, base_dir=base_dir)
    return True


# --- a follower's writers (object_replication) ---------------------------------------
#
# The only writes a follower takes to a collection it follows: the primary's
# journal entries, and a snapshot when it reseeds. STORAGE LEVEL, ON PURPOSE:
# they run no schema validation, no defaults, no computed fields, no
# transitions, no unique / locked_when / locked_checks, no hook, no rollup, no
# change event and no handler. The primary ran every gate before it journalled
# the row, and its reactions (a rollup parent's update) arrive as entries of
# their own; running them again here would write rows the primary never wrote.
# Each runs under the records file lock, inside journal.applying(collection),
# the one cover object_replication.refuse_follower_write lets through.


def _apply_rewrite(collection: str, path: Path, fields: list[str],
                   rows: list[dict[str, str]], *, base_dir: Path | str,
                   roots: Iterable[Path] | None) -> None:
    """Rewrite ``path`` whole, in the physical format the collection's
    schema asks for. Records lock held, inside applying."""
    _discard_oidx(path)
    _PENDING_COMPACTION.discard(str(path.resolve(strict=False)))
    if _collection_storage_mode(collection, base_dir=base_dir,
                                roots=roots) == object_schemas.STORAGE_APPEND:
        _write_collection_records(collection, path, [OP_FIELD, *fields], rows,
                                  cache_fields=list(fields))
    else:
        _write_collection_records(collection, path, list(fields), rows)


def apply_replicated_record(
    collection: str,
    record_id: str,
    *,
    after: dict[str, str] | None,
    fields: list[str],
    before_rev: str,
    after_rev: str,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
    check_only: bool = False,
) -> tuple[str, str]:
    """Store one record entry from the primary (object_replication.apply_entry).

    ``check_only`` writes nothing and answers "present", "absent" (the row
    still has ``before_rev``) or "diverged": a promotion asks whether the
    entry a follower was storing when it stopped got stored.

    Returns (outcome, the stored row's rev before): "present" when the row
    already has ``after_rev``, "applied" when it had ``before_rev`` and now
    holds ``after`` (or is gone when ``after`` is None), "diverged" (nothing
    written) when it has neither. See the block comment above: no gate, no
    reaction. The header keeps this box's columns and adds the entry's new
    ones, so an entry that brings no new field is a fast append in an
    append-mode collection."""
    path = collection_records_file(collection, base_dir=base_dir)
    with _records_file_lock(path):
        local_fields, exists, row, records_ref, id_index_ref = _fast_record_lookup(
            collection, path, record_id, need_row=True)
        local = _project_record(row, local_fields) if exists and row is not None else None
        local_rev = object_replication_journal.row_rev(local)
        if local_rev == after_rev:
            return "present", local_rev
        if local_rev != before_rev:
            return "diverged", local_rev
        if check_only:
            return "absent", local_rev
        prior = list(local_fields)
        merged = prior + [name for name in fields if name not in prior] if prior else list(fields)

        def build_folded_records() -> list[dict[str, str]]:
            if records_ref is not None and id_index_ref is not None:
                records, index = [dict(item) for item in records_ref], id_index_ref
            else:
                _f, full, index = _cache_entry(collection, path)
                records = [dict(item) for item in full]
            position = index.get(record_id)
            if after is None:
                if position is not None:
                    records.pop(position)
            elif position is None:
                records.append(dict(after))
            else:
                records[position] = dict(after)
            return records

        with object_replication_journal.applying(collection):
            _persist_write(
                collection, path, base_dir=base_dir, roots=roots,
                prior_fields=prior, merged_fields=merged,
                folded_records_fn=build_folded_records,
                delta_row=None if after is None else dict(after),
                delta_op=OP_DELETE if after is None else OP_UPSERT,
                delta_id=record_id,
            )
        return "applied", local_rev


def apply_replicated_prune(
    collection: str,
    removed: list[tuple[str, str]],
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
    check_only: bool = False,
) -> tuple[str, tuple[str, str, str] | None]:
    """Store one prune entry: remove each listed row whose rev matches, in
    one rewrite. A listed row this box does not hold is fine. A row with
    another rev is a divergence: ("diverged", (id, expected rev, local
    rev)) and nothing is written. Otherwise ("applied" or "present", None).
    No gate and no reaction (block comment above)."""
    path = collection_records_file(collection, base_dir=base_dir)
    with _records_file_lock(path):
        if not path.exists():
            return "present", None
        fields, records, index = _cache_entry(collection, path)
        gone: set[str] = set()
        for record_id, expected in removed:
            position = index.get(record_id)
            if position is None:
                continue
            have = object_replication_journal.row_rev(_project_record(records[position], fields))
            if have != expected:
                return "diverged", (record_id, expected, have)
            gone.add(record_id)
        if not gone:
            return "present", None
        if check_only:
            return "absent", None
        kept = [dict(item) for item in records if item.get("id") not in gone]
        with object_replication_journal.applying(collection):
            _apply_rewrite(collection, path, list(fields), kept, base_dir=base_dir, roots=roots)
        return "applied", None


def replace_replicated_collection(
    collection: str,
    fields: list[str],
    records: list[dict[str, str]],
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> None:
    """A follower's reseed: the collection becomes exactly the primary's
    snapshot, in one atomic rewrite under its lock. No gate and no reaction
    (block comment above); the change log is left as it is."""
    path = collection_records_file(collection, base_dir=base_dir)
    with _records_file_lock(path):
        with object_replication_journal.applying(collection):
            _apply_rewrite(collection, path, list(fields), [dict(row) for row in records],
                           base_dir=base_dir, roots=roots)


@contextmanager
def _journalled_write(collection: str, path: Path, *, base_dir: Path | str,
                      roots: Iterable[Path] | None,
                      items: list[tuple[str, dict[str, Any]]] | None):
    """Append ``items`` (journal first), then run the data write inside.
    ``items`` None: not replicated, nothing happens. Records lock held."""
    if items is None:
        yield None
        return
    if not items:
        # Replicated, but nothing changes (a prune that removes nothing).
        with object_replication_journal.recording(collection):
            yield []
        return
    journal = object_replication_journal
    if len(items) > 1:
        for index, (_kind, body) in enumerate(items):
            body["part"] = [index, len(items)]
    entries = journal.append(base_dir, [(collection, kind, body) for kind, body in items])
    try:
        # One data write per append: a batch's rows go down in one write.
        with journal.recording(collection):
            yield entries
    except BaseException:
        try:
            # The data write raised: undo whatever of it did not land.
            _settle_journal_batch(collection, path, entries[-1], base_dir=base_dir)
            journal.mark_settled(base_dir, collection, entries[-1]["seq"])
        except Exception as exc:  # noqa: BLE001 - the data write's error is the one to raise
            print(f"[dbbasic] replication: could not settle entry {entries[-1]['seq']} after "
                  f"a failed write to {collection} ({exc}); the next write settles it",
                  file=sys.stderr, flush=True)
        raise
    journal.mark_settled(base_dir, collection, entries[-1]["seq"])


@contextmanager
def _records_file_lock(records_file: Path):
    """Use a best-effort advisory lock for collection record mutations."""
    # Lock order: never after the replication journal lock.
    object_replication_journal.refuse_while_holding_journal_lock("a records file lock")
    lock_path = records_file.with_name(f".{records_file.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with lock_path.open("a") as lock_file:
        try:
            import fcntl
        except ImportError:
            fcntl = None

        if fcntl is not None:
            fcntl.flock(lock_file, fcntl.LOCK_EX)

        _LOCK_STATE.file_depth = getattr(_LOCK_STATE, "file_depth", 0) + 1
        try:
            yield
        finally:
            _LOCK_STATE.file_depth -= 1
            if fcntl is not None:
                fcntl.flock(lock_file, fcntl.LOCK_UN)


# --- locked checks ---------------------------------------------------------------
#
# A schema's `locked_checks` names read-only functions that decide a write
# from rows in OTHER collections (a sum against a ceiling). A pre-write hook
# can make that decision only before the write lock, so it is advisory: a
# writer that lands between the hook's read and the write -- or one that
# never reaches a hook at all -- is not seen. A locked check is called by
# create/update/delete_collection_record themselves, so every writer meets
# it, and it is called holding two things:
#
#   1. the CHECK LOCK named by the entry (`lock`), a flock on
#      <data>/.locks/<lock>.lock. Every write to the declaring collection AND
#      to every collection in `reads` takes that lock first, so nothing the
#      check reads can change between its read and the write it decides.
#   2. the declaring collection's own file lock, as every write does.
#
# Lock order, which is what makes this deadlock-free: a write takes ALL the
# check locks it will need, in sorted order, before it takes any file lock,
# and never waits for a check lock while holding a file lock. "All it will
# need" is the locks covering the collection written plus those covering the
# collections its rollups refresh (the only writes nested inside a write), so
# a nested write finds its locks already held (re-entrant per thread). A
# thread waiting for a check lock therefore holds only check locks that sort
# before it and no file lock; a thread waiting for a file lock holds every
# check lock it will take. No cycle can form across check locks (sorted), or
# between a check lock and a file lock (check locks always first). File lock
# waits among themselves are the pre-existing child -> rollup-parent order,
# unchanged. The same holds across processes: flock is per open file.


def in_locked_check() -> str | None:
    """The name of the locked check running on this thread, or None.
    Anything that would write or run another object asks this first."""
    return getattr(_LOCK_STATE, "in_check", None)


def _refuse_write_in_check(collection: str) -> None:
    running = in_locked_check()
    if running is not None:
        raise LockedCheckWriteError(
            f"Locked check {running!r} tried to write {collection}; a check only reads."
        )


def _check_lock_timeout() -> float:
    raw = os.environ.get(CHECK_LOCK_TIMEOUT_ENV)
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = 0.0
        if value > 0:
            return value
    return _DEFAULT_CHECK_LOCK_TIMEOUT_SECONDS


def _check_lock_path(base_dir: Path | str, name: str) -> str:
    return str((Path(base_dir) / CHECK_LOCKS_DIR / f"{name}.lock").resolve(strict=False))


@contextmanager
def _check_locks(names: Iterable[str], *, base_dir: Path | str, collection: str):
    """Hold the named check locks for the duration: the ones this thread
    does not hold yet are taken in sorted order. See the block comment
    above for the order rule this enforces."""
    held: dict[str, Any] = getattr(_LOCK_STATE, "held", None)
    if held is None:
        held = _LOCK_STATE.held = {}
    wanted = sorted({_check_lock_path(base_dir, name): name for name in names}.items())
    missing = [(path, name) for path, name in wanted if path not in held]
    if missing:
        object_replication_journal.refuse_while_holding_journal_lock("a check lock")
        if getattr(_LOCK_STATE, "file_depth", 0):
            raise CheckLockOrderError(
                f"A write to {collection} needs check lock(s) "
                f"{', '.join(name for _, name in missing)} while a collection file lock is "
                "held; refusing rather than risk a deadlock."
            )
        if held and missing[0][0] < max(held):
            raise CheckLockOrderError(
                f"A write to {collection} needs check lock {missing[0][1]} out of order."
            )
    acquired: list[str] = []
    try:
        for path, name in missing:
            held[path] = _acquire_check_lock(path, name, collection=collection)
            acquired.append(path)
        yield
    finally:
        # Only what this frame took: a lock an outer write holds stays held.
        for path in reversed(acquired):
            _release_check_lock(held.pop(path))


def _acquire_check_lock(path: str, name: str, *, collection: str):
    try:
        import fcntl
    except ImportError:  # no flock on this platform: file locks are best-effort too
        fcntl = None
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    lock_file = open(path, "a")
    if fcntl is None:
        return lock_file
    deadline = time.monotonic() + _check_lock_timeout()
    pause = 0.0005
    try:
        while True:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return lock_file
            except BlockingIOError:
                pass
            if time.monotonic() >= deadline:
                raise CheckRefusedError(
                    f"The {name} lock that writes to {collection} wait on was not free in "
                    f"{_check_lock_timeout():g}s. Nothing was written; try again.",
                    collection=collection, check=name, status=503, code="check_unavailable",
                )
            time.sleep(pause)
            pause = min(pause * 2, 0.005)
    except BaseException:
        lock_file.close()
        raise


def _release_check_lock(lock_file) -> None:
    try:
        import fcntl
        fcntl.flock(lock_file, fcntl.LOCK_UN)
    except ImportError:
        pass
    finally:
        lock_file.close()


def _locked_check_specs(
    collection: str, *, base_dir: Path | str, roots: Iterable[Path] | None
) -> list[dict[str, Any]]:
    try:
        schema = object_schemas.get_schema(collection, base_dir=base_dir, roots=roots)
    except object_schemas.SchemaNotFoundError:
        return []
    return list(schema.get("locked_checks") or [])


def _build_check_lock_index(
    base_dir: Path | str, roots: Iterable[Path] | None
) -> dict[str, tuple[str, ...]]:
    """{collection: sorted check lock names a write to it must take}: the
    locks of every check declared ON it and every check that READS it.

    A schema file that does not load contributes no lock. That is safe, not
    lenient: a lock exists to hold a collection still for the checked
    writes of the schema that declares it, and that schema's collection
    cannot be written at all while its schema does not load (every write
    reads it first). Refusing every OTHER write on the box because one
    unrelated schema file is mid-edit would be an outage, not a gate."""
    schema_dir = Path(base_dir) / "schemas"
    names = sorted(path.stem for path in schema_dir.glob("*.json"))
    covered: dict[str, set[str]] = {}
    for name in names:
        if not object_schemas.validate_schema_name(name):
            continue
        try:
            checks = _locked_check_specs(name, base_dir=base_dir, roots=roots)
        except Exception:  # noqa: BLE001 -- see the docstring
            continue
        for check in checks:
            for member in (name, *check["reads"]):
                covered.setdefault(member, set()).add(check["lock"])
    return {member: tuple(sorted(locks)) for member, locks in covered.items()}


def _write_plan(
    collection: str, *, base_dir: Path | str, roots: Iterable[Path] | None
) -> tuple[tuple[str, ...], list[tuple[str, list[dict[str, Any]]]]]:
    """(the check locks a write to `collection` takes, its rollup parents).

    One look at the schemas per write, shared by the lock plan and the
    rollup refresh. The locks include those of the rollup parents, because
    the refresh writes them while this write's file lock is held (see the
    lock-order note above)."""
    indexes = _schema_write_indexes(base_dir, roots)
    if indexes is None:
        lock_index = _build_check_lock_index(base_dir, roots)
        # The scan skips a schema that does not load, as the lock index
        # does, so the parents planned here are the ones the refresh writes
        # and their locks are taken. It raises nothing a schema file can
        # cause; anything else leaves the refresh to look again.
        try:
            parents = _scan_rollup_parents_for_source(collection, base_dir=base_dir, roots=roots)
        except Exception:  # noqa: BLE001
            return tuple(sorted(lock_index.get(collection, ()))), None
    else:
        rollup_index, lock_index = indexes
        parents = [
            (parent, list(specs))
            for parent, specs in rollup_index.get(collection, ())
            if parent != collection
        ]
    locks = set(lock_index.get(collection, ()))
    for parent, _specs in parents:
        locks.update(lock_index.get(parent, ()))
    return tuple(sorted(locks)), parents


def _write_checks_plan(
    collection: str, *, base_dir: Path | str, roots: Iterable[Path] | None
) -> tuple[list[dict[str, Any]], tuple[str, ...], list[tuple[str, list[dict[str, Any]]]]]:
    """(this collection's locked checks, every check lock the write takes,
    its rollup parents) -- planned before any lock is taken."""
    checks = _locked_check_specs(collection, base_dir=base_dir, roots=roots)
    locks, parents = _write_plan(collection, base_dir=base_dir, roots=roots)
    if checks:
        locks = tuple(sorted(set(locks) | {check["lock"] for check in checks}))
    return checks, locks, parents


def _check_selected(spec: Mapping[str, Any], action: str,
                    existing: Mapping[str, Any] | None, record: Mapping[str, Any] | None) -> bool:
    on = spec["on"]
    if action != "update":
        return bool(on[action])
    update = on["update"]
    if update is False:
        return False
    before = existing or {}
    after = record or {}
    names = (set(before) | set(after)) if update is True else update
    return any(str(before.get(name, "") or "") != str(after.get(name, "") or "") for name in names)


def _load_check_function(spec: Mapping[str, Any], *, roots: Iterable[Path] | None):
    """The check's function, from its installed object; None when the object
    or the function is not there (the caller refuses: a declared gate that
    is missing is not 'no gate')."""
    import object_namespace          # lazy: object_namespace is above this layer
    import python_object_runtime

    path = object_namespace.resolve_object_id(spec["object"], roots)
    if path is None:
        return None
    try:
        info = os.stat(path)
    except OSError:
        return None
    signature = (info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino)
    key = str(path)
    cached = _CHECK_MODULES.get(key)
    if cached is not None and cached[0] == signature:
        module = cached[1]
    else:
        module = python_object_runtime._load_module(Path(path), spec["object"])
        with _CHECK_MODULES_LOCK:
            if len(_CHECK_MODULES) >= 64:
                _CHECK_MODULES.clear()
            _CHECK_MODULES[key] = (signature, module)
    function = getattr(module, spec["function"], None)
    return function if callable(function) else None


def _run_locked_checks(
    specs: list[dict[str, Any]],
    collection: str,
    action: str,
    *,
    existing: Mapping[str, Any] | None,
    record: Mapping[str, Any] | None,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> None:
    """Call every selected locked check; raise CheckRefusedError on the
    first that does not allow the write.

    MUST be called holding every check lock in `specs` and the collection's
    file lock, after everything else that can refuse the write and before
    anything is written. `existing` is the row read under the file lock
    (surfaced), `record` the row that would be stored (surfaced); for a
    delete, `record` is the row being removed.

    The contract a check function is held to (CHECK(request)):
      request = {collection, action, record, existing, check, reads, base_dir}
      returns None or {} to allow; {"error": str, "status": 4xx or 503} to
      refuse. It may read any collection through object_records (the
      `reads` it declared are the ones held still); it may not write or run
      another object (LockedCheckWriteError, answered 500). An exception is
      'could not decide' (503); any other answer is a broken check (500).
    """
    for spec in specs:
        if not _check_selected(spec, action, existing, record):
            continue
        name = spec["name"]

        def refuse(message: str, status: int, code: str) -> CheckRefusedError:
            return CheckRefusedError(message, collection=collection, check=name,
                                     status=status, code=code)

        try:
            function = _load_check_function(spec, roots=roots)
        except Exception as exc:  # noqa: BLE001 -- a check that does not load is closed
            raise refuse(f"The {name} check on {collection} could not be loaded "
                         f"({type(exc).__name__}); nothing was written.", 503,
                         "check_unavailable") from exc
        if function is None:
            raise refuse(f"The {name} check on {collection} ({spec['object']}."
                         f"{spec['function']}) is not installed; nothing was written.", 503,
                         "check_unavailable")
        request = {
            "collection": collection,
            "action": action,
            "record": dict(record) if record is not None else None,
            "existing": dict(existing) if existing is not None else None,
            "check": name,
            "reads": list(spec["reads"]),
            "base_dir": os.fspath(base_dir),
        }
        previous = getattr(_LOCK_STATE, "in_check", None)
        _LOCK_STATE.in_check = name
        try:
            answer = function(request)
        except LockedCheckWriteError as exc:
            raise refuse(f"The {name} check on {collection} tried to write; nothing was "
                         "written.", 500, "check_failed") from exc
        except Exception as exc:  # noqa: BLE001 -- could not decide: closed
            raise refuse(f"The {name} check on {collection} could not decide "
                         f"({type(exc).__name__}: {str(exc)[:160]}); nothing was written.",
                         503, "check_unavailable") from exc
        finally:
            _LOCK_STATE.in_check = previous
        if answer is None or answer == {}:
            continue
        if isinstance(answer, Mapping) and isinstance(answer.get("error"), str) \
                and answer["error"].strip() and set(answer) <= {"error", "status"}:
            status = answer.get("status", 409)
            if status == 503:
                raise refuse(answer["error"], 503, "check_unavailable")
            if isinstance(status, int) and not isinstance(status, bool) and 400 <= status < 500:
                raise refuse(answer["error"], status, "check_refused")
        raise refuse(f"The {name} check on {collection} answered outside its contract; "
                     "nothing was written.", 500, "check_failed")


def _validate_header(collection: str, fields: list[str] | None) -> None:
    if not fields:
        raise ValueError(f"Collection records file is missing a header: {collection}")

    clean = [field.strip() for field in fields]
    if any(not field for field in clean):
        raise ValueError(f"Collection records file has an empty field name: {collection}")
    if clean != fields:
        raise ValueError(f"Collection records file has whitespace in field names: {collection}")
    if len(set(clean)) != len(clean):
        raise ValueError(f"Collection records file has duplicate field names: {collection}")
    if "id" not in clean:
        raise ValueError(f"Collection records file must include an id column: {collection}")


def _normalize_record_payload(payload: dict[str, Any], *, require_id: bool) -> dict[str, str]:
    if not isinstance(payload, dict):
        raise InvalidRecordPayloadError("Record payload must be an object")
    generate_id = require_id and (
        "id" not in payload
        or payload.get("id") is None
        or payload.get("id") == ""
    )

    clean: dict[str, str] = {}
    for key, value in payload.items():
        if not isinstance(key, str) or not key:
            raise InvalidRecordPayloadError("Record field names must be non-empty strings")
        if key.strip() != key:
            raise InvalidRecordPayloadError(f"Record field name has whitespace: {key!r}")
        if "\t" in key or "\n" in key or "\r" in key:
            raise InvalidRecordPayloadError(f"Record field name is not TSV-safe: {key!r}")
        if key == OP_FIELD:
            raise InvalidRecordPayloadError(
                f"Record field name is reserved for internal storage use: {key!r}"
            )
        if key == EXTRA_FIELD:
            clean[key] = _normalize_extra_value(value)
            continue
        if value is None:
            clean[key] = ""
        elif isinstance(value, (str, int, float, bool)):
            clean[key] = str(value)
        else:
            raise InvalidRecordPayloadError(
                f"Record field value must be scalar or null: {key}"
            )

    if generate_id:
        clean["id"] = object_ids.new_uuid4()
    elif require_id and "id" not in clean:
        raise InvalidRecordPayloadError("Record payload must include an id")

    return clean


def _normalize_extra_value(value: Any) -> str:
    """Return a TSV-safe JSON-object string for the ``extra`` field.

    Unlike other record fields (scalar or null only), ``extra`` may be
    submitted as a dict (serialized here) or as a JSON string that must
    already parse to an object. Anything else is rejected.
    """
    if isinstance(value, dict):
        return json.dumps(value, sort_keys=True)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise InvalidRecordPayloadError(
                "Record field 'extra' must be a JSON object"
            ) from exc
        if not isinstance(parsed, dict):
            raise InvalidRecordPayloadError("Record field 'extra' must be a JSON object")
        return value
    raise InvalidRecordPayloadError(
        "Record field 'extra' must be an object or a JSON object string"
    )


def _apply_auto_created_at(
    collection: str,
    record: dict[str, str],
    submitted_fields: frozenset[str],
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> dict[str, str]:
    """Server-set ``created_at`` on create when the schema declares it.

    A schema field named ``created_at`` (date/datetime) is filled with the
    current UTC time on create, unless the client supplied it. Because the
    server fills it (not the client), it can be ``read_only`` — clients can
    neither omit it nor spoof it — which is what lets generated lists show
    a trustworthy relative timestamp.
    """
    if "created_at" in submitted_fields:
        return record
    for field in _schema_fields(collection, base_dir=base_dir, roots=roots):
        if field.get("name") != "created_at":
            continue
        field_type = str(field.get("type") or "").lower()
        now = datetime.now(timezone.utc)
        if field_type == "date":
            value = now.date().isoformat()
        elif field_type in {"datetime", "timestamp"}:
            value = now.isoformat().replace("+00:00", "Z")
        else:
            return record
        clean = dict(record)
        clean["created_at"] = value
        return clean
    return record


def _apply_schema_defaults(
    collection: str,
    record: dict[str, str],
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> dict[str, str]:
    fields = _schema_fields(collection, base_dir=base_dir, roots=roots)
    if not fields:
        return record

    clean = dict(record)
    for field in fields:
        name = field["name"]
        if name in clean and clean[name] != "":
            continue
        # A read_only field still takes its schema default: read_only stops
        # the CLIENT from setting the value, and the default is the server's
        # own value (a new dns_names row starts in state "new"). Only a
        # computed field is skipped, because its formula fills it.
        if _is_computed_field(field):
            continue
        if "default" not in field:
            continue
        clean[name] = _schema_scalar_to_string(field["default"], field_name=name)
    return clean


# ---------------------------------------------------------------------------
# Formula & rollup fields (plan/formula-rollup-spec.md): derived values,
# MATERIALIZED at this storage layer so every writer (HTTP, daemon, seeds,
# imports) keeps them consistent and every surface reads plain stored values.
# Formulas recompute on writes of the record itself; rollups recompute on
# writes/deletes in the source collection (single-hop, thread-local guarded).
# A broken formula stores "" and never fails the write -- derived values are
# non-authoritative, the opposite posture of pre-write hooks.
# ---------------------------------------------------------------------------

_ROLLUP_LOCAL = threading.local()


def _apply_computed_fields(
    collection: str,
    record: dict[str, str],
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> dict[str, str]:
    """Recompute this record's own derived values: rollups first (so a parent
    created/edited after its children exist is immediately correct), then
    formulas (which may reference the fresh rollup values)."""
    fields = _schema_fields(collection, base_dir=base_dir, roots=roots)
    if not fields:
        return record
    rollups = object_computed.rollup_fields(fields)
    formulas = object_computed.formula_fields(fields)
    if not rollups and not formulas:
        return record
    out = dict(record)
    # The rollup pass below (_recompute_rollups_for_source) has just computed
    # these rollups for this very parent and is writing them in this update:
    # reading every child again to compute the same values a second time
    # doubled the cost of each child write (review of fix/formula-bounds,
    # MED-1). The values are already in `record`; formulas still see them.
    fresh = getattr(_ROLLUP_LOCAL, "fresh", None)
    skip: frozenset[str] = frozenset()
    if fresh is not None and fresh[0] == (collection, str(out.get("id", ""))):
        skip = fresh[1]
    for field in rollups:
        if field["name"] in skip:
            continue
        spec = field["rollup"]
        try:
            children = [
                row
                for row in read_collection_records(
                    spec["collection"], base_dir=base_dir, roots=roots
                )
                if row.get(spec["fk_field"]) == out.get("id")
            ]
        except (object_collections.CollectionNotFoundError, OSError, ValueError):
            continue
        out[field["name"]] = object_computed.compute_rollup(spec, children)
    return object_computed.apply_formulas(fields, out)


# Which schemas roll up which collection, one index per schemas directory:
# {schemas dir: (signature, {source collection: ((parent, (field, ...)), ...)})}.
# See _rollup_parent_index for the signature and for when an index is kept.
_ROLLUP_PARENTS_CACHE: dict[str, tuple[tuple, tuple[dict[str, Any], dict[str, tuple[str, ...]]]]] = {}
_ROLLUP_PARENTS_CACHE_LOCK = threading.Lock()
_ROLLUP_PARENTS_CACHE_MAX_DIRS = 32
# A schema file (or the schemas directory) changed more recently than this
# when the index was built is not cached: a second change inside the
# filesystem's timestamp granularity would leave the same stat behind. The
# margin object_identity's session cache uses.
_ROLLUP_PARENTS_RACY_NS = 50_000_000


def _rollup_parents_for_source(
    source_collection: str,
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> list[tuple[str, list[dict[str, Any]]]]:
    """(parent_collection, rollup_fields) pairs whose rollups aggregate the
    given source collection. Declared schemas only (the schemas dir); a
    collection cannot roll up itself (v1 loop guard).

    Every write asks this, and answering it meant loading every schema (102
    on a 57-package install, about 8 ms) to find the two or three that
    declare a rollup. The answer for every source collection at once is
    built on the first ask and kept while the schemas directory and every
    schema file in it still have the stat they had (_rollup_parent_index).
    When no index can be vouched for -- a schema file that does not load, a
    symlink, a file changed a moment ago -- this falls back to the scan,
    which skips a schema that does not load (see its docstring).
    """
    index = _rollup_parent_index(base_dir, roots)
    if index is None:
        return _scan_rollup_parents_for_source(source_collection, base_dir=base_dir, roots=roots)
    return [
        (parent, list(specs))
        for parent, specs in index.get(source_collection, ())
        if parent != source_collection
    ]


def _rollup_parent_index(
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> dict[str, tuple[tuple[str, tuple[Any, ...]], ...]] | None:
    indexes = _schema_write_indexes(base_dir, roots)
    return None if indexes is None else indexes[0]


def _schema_write_indexes(
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> tuple[dict[str, tuple[tuple[str, tuple[Any, ...]], ...]], dict[str, tuple[str, ...]]] | None:
    """(rollup parents by source collection, check locks by collection) --
    the two facts every write needs from ALL the schemas -- kept for this
    schemas directory and rebuilt when the disk moved; None when there is
    nothing safe to keep (the caller scans).

    Nothing tells this process that a schema changed: the API, the package
    installer, the daemon, another worker and an operator's editor all write
    these files. So every call stats the directory and every schema file
    again (about a hundred stats, a fraction of a millisecond) and rebuilds
    on any difference:

    - the directory's stat changes when a schema file is created, deleted
      or renamed (and its ctime when its mtime is set back by a restore);
    - a file's (mtime, ctime, size, inode, device) changes when it is
      edited in place or replaced. ctime is there because mtime can be set;
      inode because an atomic replace inside one timestamp tick keeps the
      mtime and can keep the size.

    Stats are taken BEFORE the files are read, so a write landing during
    the build leaves a signature older than the index and the next call
    rebuilds. An index is not kept at all when a stat cannot vouch for it:
    anything changed within _ROLLUP_PARENTS_RACY_NS of the build, an entry
    that is not a regular file (a symlink's target changes without touching
    it), or any schema that fails to load (errors are never cached).
    """
    try:
        directory = os.path.join(os.fspath(base_dir), "schemas")
    except TypeError:
        return None
    cached = _ROLLUP_PARENTS_CACHE.get(directory)
    if cached is not None and _schemas_signature_holds(cached[0]):
        return cached[1]

    signature = _schemas_signature(directory)
    built_at = time.time_ns()
    index: tuple[Any, Any] | None = None
    if signature is not None and _schemas_signature_settled(signature, built_at):
        try:
            index = (_build_rollup_parent_index(base_dir, roots),
                     _build_check_lock_index(base_dir, roots))
        except Exception:  # noqa: BLE001 - the scan the caller falls back to raises it
            index = None
    with _ROLLUP_PARENTS_CACHE_LOCK:
        if index is None:
            _ROLLUP_PARENTS_CACHE.pop(directory, None)
        else:
            if (
                directory not in _ROLLUP_PARENTS_CACHE
                and len(_ROLLUP_PARENTS_CACHE) >= _ROLLUP_PARENTS_CACHE_MAX_DIRS
            ):
                _ROLLUP_PARENTS_CACHE.clear()
            _ROLLUP_PARENTS_CACHE[directory] = (signature, index)
    return index


def _build_rollup_parent_index(
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> dict[str, tuple[tuple[str, tuple[Any, ...]], ...]]:
    """One pass of the scan below for every source collection at once:
    the same names in the same order, the same fields in schema order."""
    schema_dir = Path(base_dir) / "schemas"
    names = sorted(path.stem for path in schema_dir.glob("*.json"))
    found: dict[str, list[tuple[str, tuple[Any, ...]]]] = {}
    for name in names:
        fields = _schema_fields(name, base_dir=base_dir, roots=roots)
        by_source: dict[str, list[Any]] = {}
        for field in object_computed.rollup_fields(fields):
            source = field["rollup"]["collection"]
            if isinstance(source, str):  # only a str can equal a collection name
                by_source.setdefault(source, []).append(field)
        for source, specs in by_source.items():
            found.setdefault(source, []).append((name, tuple(specs)))
    return {source: tuple(parents) for source, parents in found.items()}


def _schemas_signature(directory: str) -> tuple | None:
    """((directory, stat), (file, stat), ...) for the schemas directory and
    every `*.json` entry in it, or None when an entry is not a regular file
    or the directory cannot be read. A missing directory has a signature
    too: (directory, None) and no files."""
    try:
        info = os.stat(directory)
    except OSError:
        return ((directory, None),)
    entries: list[tuple] = [
        (directory, (info.st_mtime_ns, info.st_ctime_ns, info.st_ino, info.st_dev, info.st_mode))
    ]
    try:
        names = sorted(name for name in os.listdir(directory) if name.endswith(".json"))
    except OSError:
        return None
    for name in names:
        path = os.path.join(directory, name)
        found = _schema_file_stat(path)
        if found is None:
            return None
        entries.append((path, found))
    return tuple(entries)


def _schema_file_stat(path: str) -> tuple[int, int, int, int, int] | None:
    """(mtime_ns, ctime_ns, size, inode, device) of a regular file; None
    for anything else, a symlink included (lstat does not follow)."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if (info.st_mode & 0o170000) != 0o100000:
        return None
    return (info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino, info.st_dev)


def _schemas_signature_holds(signature: tuple) -> bool:
    directory, recorded = signature[0]
    try:
        info = os.stat(directory)
    except OSError:
        return recorded is None and len(signature) == 1
    if recorded != (info.st_mtime_ns, info.st_ctime_ns, info.st_ino, info.st_dev, info.st_mode):
        return False
    for path, expected in signature[1:]:
        if _schema_file_stat(path) != expected:
            return False
    return True


def _schemas_signature_settled(signature: tuple, built_at_ns: int) -> bool:
    for _path, recorded in signature:
        if recorded is not None and built_at_ns - max(recorded[0], recorded[1]) < _ROLLUP_PARENTS_RACY_NS:
            return False
    return True


def _scan_rollup_parents_for_source(
    source_collection: str,
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> list[tuple[str, list[dict[str, Any]]]]:
    """The uncached answer: load every schema and keep the ones that roll
    up `source_collection`.

    A schema file that does not load (invalid JSON, a name outside the
    schema-name rules, anything get_schema raises) is skipped, as the
    check-lock index skips it. This is asked after the write it serves has
    landed, so raising here told the caller a written row was refused
    (bug report 2026-11-29 11:07). A rollup the broken file declares cannot
    be honoured while it does not load -- nobody can read it -- and writes to
    that file's own collection are refused before anything is written. Its
    parent rows are brought current by the next write to one of their
    children once the file is fixed, or by recompute_computed_fields."""
    parents: list[tuple[str, list[dict[str, Any]]]] = []
    schema_dir = Path(base_dir) / "schemas"
    try:
        names = sorted(path.stem for path in schema_dir.glob("*.json"))
    except OSError:
        return parents
    for name in names:
        if name == source_collection or not object_schemas.validate_schema_name(name):
            continue
        try:
            fields = _schema_fields(name, base_dir=base_dir, roots=roots)
        except Exception:  # noqa: BLE001 -- see the docstring
            continue
        specs = [
            field
            for field in object_computed.rollup_fields(fields)
            if field["rollup"]["collection"] == source_collection
        ]
        if specs:
            parents.append((name, specs))
    return parents


def _recompute_rollups_for_source(
    source_collection: str,
    affected_rows: list[dict[str, str] | None],
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
    parents: list[tuple[str, list[dict[str, Any]]]] | None = None,
) -> None:
    """After a write/delete in source_collection, bring affected parents'
    rollup fields current. Single-hop: the parent update this performs never
    triggers further rollup scans (thread-local guard). Best-effort by design:
    a failed parent refresh must never fail the child's own write.

    `parents` is the write's own _write_plan answer when it has one: the
    same parents its check locks were planned for."""
    if getattr(_ROLLUP_LOCAL, "active", False):
        return
    if parents is None:
        try:
            parents = _rollup_parents_for_source(source_collection, base_dir=base_dir, roots=roots)
        except Exception:  # noqa: BLE001 -- the write has landed; never report it refused
            return
    if not parents:
        return
    _ROLLUP_LOCAL.active = True
    try:
        for parent_collection, specs in parents:
            fk_values: set[str] = set()
            for field in specs:
                fk_field = field["rollup"]["fk_field"]
                for row in affected_rows:
                    if row and row.get(fk_field):
                        fk_values.add(str(row[fk_field]))
            if not fk_values:
                continue
            try:
                source_rows = read_collection_records(
                    source_collection, base_dir=base_dir, roots=roots
                )
            except (object_collections.CollectionNotFoundError, OSError, ValueError):
                continue
            for parent_id in sorted(fk_values):
                try:
                    parent = get_collection_record(
                        parent_collection, parent_id, base_dir=base_dir, roots=roots
                    )
                except (RecordNotFoundError, object_collections.CollectionNotFoundError,
                        InvalidRecordIdError, OSError, ValueError):
                    continue
                changes: dict[str, str] = {}
                for field in specs:
                    spec = field["rollup"]
                    children = [
                        row for row in source_rows if row.get(spec["fk_field"]) == parent_id
                    ]
                    changes[field["name"]] = object_computed.compute_rollup(spec, children)
                if all(str(parent.get(k, "")) == v for k, v in changes.items()):
                    continue
                # Tell this update's _apply_computed_fields that these
                # rollups are already current (it would read every child again).
                _ROLLUP_LOCAL.fresh = ((parent_collection, parent_id), frozenset(changes))
                try:
                    update_collection_record(
                        parent_collection,
                        parent_id,
                        changes,
                        base_dir=base_dir,
                        roots=roots,
                        actor="system:rollup",
                        allow_computed_submission=True,
                    )
                except Exception:
                    continue
                finally:
                    _ROLLUP_LOCAL.fresh = None
    finally:
        _ROLLUP_LOCAL.active = False
        _ROLLUP_LOCAL.fresh = None


def recompute_computed_fields(
    collection: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    roots: Iterable[Path] | None = None,
) -> int:
    """Backfill/refresh every derived value in a collection; returns how many
    records changed. For definition changes and first adoption -- called
    explicitly (install migration, admin action, cron), never automatically in
    a runtime loop (docs: no runtime object rewriting; same spirit for data)."""
    fields = _schema_fields(collection, base_dir=base_dir, roots=roots)
    computed_names = {
        field["name"]
        for field in object_computed.rollup_fields(fields)
        + object_computed.formula_fields(fields)
    }
    if not computed_names:
        return 0
    changed = 0
    for row in read_collection_records(collection, base_dir=base_dir, roots=roots):
        desired = _apply_computed_fields(collection, dict(row), base_dir=base_dir, roots=roots)
        delta = {
            name: desired.get(name, "")
            for name in computed_names
            if str(row.get(name, "")) != str(desired.get(name, ""))
        }
        if not delta:
            continue
        update_collection_record(
            collection,
            row["id"],
            delta,
            base_dir=base_dir,
            roots=roots,
            actor="system:recompute",
            allow_computed_submission=True,
        )
        changed += 1
    return changed


# A guard principal judged with no policy: the subject's own roles only.
_NO_POLICY = object_permissions.PermissionPolicy()


def _transitions_have_guard(transitions: Mapping[str, Any]) -> bool:
    """Does any entry of the map carry a guard (a ``when`` or a ``principal``)?"""
    for entries in transitions.values():
        for entry in entries if isinstance(entries, list) else ():
            if isinstance(entry, Mapping) and (entry.get("when") or entry.get("principal")):
                return True
    return False


def _validate_create_transitions(
    collection: str,
    record: Mapping[str, str],
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
    subject: object_permissions.PermissionSubject | None,
    policy: object_permissions.PermissionPolicy | None = None,
) -> None:
    """Judge a create that starts a state field off its default as the move
    default -> value (docs/dron-write-semantics.md, S27).

    Without this a guard was stepped round by creating the row already in
    the guarded state. For a caller with a ``subject`` (the record API's
    POST for anyone but the admin token; a package object passing
    ``**access.transition_guards()``), each state field (one with
    ``transitions``) whose value is neither blank nor its default must be a
    move the map lists from the default, with its ``when`` met against the
    incoming row (the state field at its default) and its ``principal``
    met by the caller. ``owner`` matches only when the new row would be the
    caller's: some owner key (owner_id, user_id, created_by) names them and
    none names anyone else; otherwise nobody owns it yet. A value equal to
    the default, or not sent, is no move. A field with NO default starts
    blank and is judged as a move out of blank: the map's ``""`` key lists
    those moves if it has one; without one any value may be started
    except one that only guarded moves lead to (refused for a subject: it
    would step round every guard on the way). With no subject (trusted
    creates) nothing is judged.
    """
    if subject is None:
        return
    fields = _schema_fields(collection, base_dir=base_dir, roots=roots)
    start = dict(record)
    mapped = False
    for field in fields:
        if not isinstance(field.get("transitions"), dict):
            continue
        mapped = True
        default = field.get("default")
        start[field["name"]] = ("" if default is None or _is_empty(str(default))
                                else object_schemas._canonical_state(
                                    str(default), str(field.get("type") or "text")))
    if not mapped:
        return
    named = [str(record.get(key) or "").strip() for key in object_permissions.OWNER_KEYS]
    named = [owner for owner in named if owner]
    owner_record = dict(start)
    if not named or any(owner != subject.user_id for owner in named):
        for key in object_permissions.OWNER_KEYS:
            owner_record[key] = ""
    _validate_field_transitions(
        collection, start, dict(record), base_dir=base_dir, roots=roots,
        subject=subject, policy=policy, owner_record=owner_record)


def _validate_field_transitions(
    collection: str,
    existing: dict[str, str],
    updated: dict[str, str],
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
    subject: object_permissions.PermissionSubject | None = None,
    policy: object_permissions.PermissionPolicy | None = None,
    owner_record: Mapping[str, Any] | None = None,
    operator: bool = False,
) -> None:
    """Enforce declared value transitions on update.

    ``owner_record`` is for _validate_create_transitions: ``existing`` is
    then the row at its defaults, and an ``owner`` principal reads
    ``owner_record`` (the row as it would be owned) instead of ``existing``.

    A BLANK stored value, for a subject (create from a field with no default,
    and update of a row stored blank), is judged the same way in both:
    - the map's ``""`` key lists the moves out of blank, guards and all;
    - without one, a field whose map carries NO guard lets blank move
      anywhere, as it always did;
    - without one, a field whose map carries a guard moves from its
      DEFAULT, when it has one (an old row stored blank before the default
      existed is read as sitting at the default); with no default it
      refuses any non-blank start (403, "list the allowed starts under
      \"\""). A schema like that is refused at save and install
      (object_schemas), so this is for one already stored.
    ``operator`` (the admin token) and a trusted write (no subject) skip it.

    A field may declare which values each current value can move to. Each
    list entry is either a plain string, allowed for any caller who may
    update the record, or a guarded object:

        {"name": "status", "type": "enum", "enum": [...],
         "transitions": {
             "open": ["assigned", {"to": "cancelled", "when": {"owner_id": "$user_id"}}],
             ...
         }}

    A guarded move is allowed only once every ``when`` clause matches the
    record's CURRENT stored values (``existing``, before this update)
    against the resolved subject variable or literal -- the same closed
    set and matching rules row filters use (see
    object_permissions.record_matches_filter).

    This is deliberately data plus one check — not a state machine
    framework: no hooks, no side effects, no transition callbacks. A
    current value missing from the map cannot change; an empty existing
    value may move anywhere.

    A guarded entry may also name a ``principal`` (DRON A6), in the
    permission rules' grammar (role:<name>, registered, owner, user:<id>,
    account:<id>, subscription:<plan>, public): the move is then allowed
    only when the principal matches the subject AND every ``when`` clause
    holds. It is a guard, not a grant, so nothing widens it: ``owner`` is
    the STORED row's owner keys (owner_id, user_id, created_by) under both
    combining modes, with no owner fallback and no user-object ownership;
    an admin role matches only a guard naming that role, exactly as an
    admin is held to ``when`` (the admin token is ``user:admin`` holding
    ``role:admin``); an anonymous subject matches only ``public``. The
    principal is judged by object_permissions.principal_matches, the
    rules' own test, with ``policy`` supplying policy-assigned roles.
    A move whose entry names a principal is listed once (the loader
    refuses it otherwise, object_schemas._refuse_ambiguous_principal_moves),
    so "the first entry that holds" here is THE entry for it.

    Guards are enforced only when ``subject`` is supplied. The HTTP update
    path resolves and plumbs the request subject once permissions have
    already run (see update_collection_record); direct library callers
    with no subject -- daemon, CLI, tests -- are trusted callers: a
    guarded move is still checked for validity (its "to" is in the list)
    but the "when" clause is not enforced.
    """
    fields = _schema_fields(collection, base_dir=base_dir, roots=roots)
    for field in fields:
        transitions = field.get("transitions")
        if not isinstance(transitions, dict):
            continue
        name = field["name"]
        old_value = existing.get(name, "")
        new_value = updated.get(name, "")
        if old_value == new_value:
            continue
        if _is_empty(old_value):
            if subject is None or operator or _is_empty(new_value):
                continue
            if "" in transitions:
                old_value = ""
            elif not _transitions_have_guard(transitions):
                continue
            else:
                default = field.get("default")
                if default is None or _is_empty(str(default)):
                    raise TransitionNotAllowedError(
                        f"Record field '{name}' cannot start at '{new_value}' for this "
                        "subject: its transitions carry a guard and name no default or "
                        "start (list the allowed starts under \"\" in the transitions map)"
                    )
                old_value = object_schemas._canonical_state(
                    str(default), str(field.get("type") or "text"))
                if old_value == new_value:
                    continue

        entries = transitions.get(old_value)
        entries = entries if isinstance(entries, list) else []

        allowed_values: list[str] = []
        move_is_valid = False
        guard_failed = False
        for entry in entries:
            if isinstance(entry, str):
                to_value, when = entry, None
            elif isinstance(entry, dict):
                to_value, when = str(entry.get("to", "")), entry.get("when") or {}
            else:
                continue

            if to_value and to_value not in allowed_values:
                allowed_values.append(to_value)
            if to_value != new_value:
                continue

            principal = entry.get("principal") if isinstance(entry, dict) else None
            if subject is None or (when is None and principal is None):
                move_is_valid = True
            elif (principal is None or object_permissions.principal_matches(
                    principal, subject, policy or _NO_POLICY,
                    record=existing if owner_record is None else owner_record)) and (
                    not when or object_permissions.record_matches_filter(existing, when, subject)):
                move_is_valid = True
            else:
                guard_failed = True

        if move_is_valid:
            continue

        options = ", ".join(allowed_values) if allowed_values else "none"
        if guard_failed:
            raise TransitionNotAllowedError(
                f"Record field '{name}' cannot move from '{old_value}' to "
                f"'{new_value}' for this subject (allowed: {options})"
            )
        raise InvalidRecordPayloadError(
            f"Record field '{name}' cannot move from '{old_value}' to "
            f"'{new_value}' (allowed: {options})"
        )


def _canonicalize_schema_values(
    collection: str,
    record: dict[str, str],
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> dict[str, str]:
    """Store schema-typed values in one canonical form.

    Boolean fields accept several spellings on input ("True", "1", "yes")
    but must be stored as "true"/"false" so permission row filters like
    {"is_public": "true"} match by string comparison. Runs after
    validation, so every value here is known to parse.
    """
    fields = _schema_fields(collection, base_dir=base_dir, roots=roots)
    if not fields:
        return record

    clean = dict(record)
    for field in fields:
        name = field["name"]
        value = clean.get(name)
        if _is_empty(value):
            continue
        field_type = str(field.get("type") or "text").lower()
        if field_type in _BOOLEAN_TYPES:
            clean[name] = "true" if _parse_boolean(value, field_name=name) else "false"
    return clean


def _validate_record_against_schema(
    collection: str,
    record: dict[str, str],
    *,
    submitted_fields: frozenset[str],
    base_dir: Path | str,
    roots: Iterable[Path] | None,
    allow_read_only_submission: bool = False,
    allow_computed_submission: bool = False,
    existing: Mapping[str, Any] | None = None,
) -> None:
    """``existing`` is the stored row on an update (None on a create). It
    decides one thing: a date bound relative to today is asked only of a
    value this write changes (_validate_date_bounds).

    A trusted loader (``allow_read_only_submission``, the caller's
    ``preserve_read_only``) is not asked the bounds relative to today
    either: it replays another system's history, whose dates were written
    on another day, the same reason it may carry a `created_at`. Fixed-day
    bounds and every other rule still apply to it. No HTTP request payload
    is ever written with that flag."""
    fields = _schema_fields(collection, base_dir=base_dir, roots=roots)
    if not fields:
        return
    _refuse_undeclared_fields(collection, fields, submitted_fields, base_dir=base_dir, roots=roots)

    for field in fields:
        name = field["name"]
        value = record.get(name, "")

        if name in submitted_fields and _is_computed_or_read_only(field):
            is_computed = _is_computed_field(field)
            permitted = (
                (allow_computed_submission and is_computed)
                or (allow_read_only_submission and not is_computed)
            )
            if not permitted:
                raise InvalidRecordPayloadError(
                    f"Record field '{name}' is computed or read-only and cannot be written"
                )

        if _field_is_required(field) and not _is_computed_or_read_only(field) and _is_empty(value):
            raise InvalidRecordPayloadError(f"Record field '{name}' is required")

        if _is_empty(value):
            continue

        _validate_field_type(field, value)
        _validate_field_enum(field, value)
        _validate_field_rules(
            field, value,
            value_is_new=not allow_read_only_submission and (
                existing is None or str(existing.get(name) or "") != value),
        )
        _validate_field_relation(field, value, base_dir=base_dir)

    _check_required_when(fields, record, collection=collection, base_dir=base_dir, roots=roots)


def _refuse_undeclared_fields(
    collection: str,
    fields: list[dict[str, Any]],
    submitted_fields: frozenset[str],
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> None:
    """Schema `additional_fields: "refuse"`: a create or update that names a
    field the schema does not declare is refused, for every writer.

    Opt-in. Without the key a schema is loose, as it always was: a field it
    does not declare is stored, unchecked, as a new column on every row.
    Packages, imports and tests rely on that (object_schemas says "records
    accept undeclared columns"), so refusing by default would break boxes
    that work. A collection that takes writes from people it does not trust
    with its shape (a customer sent `"is_admin": true` with an order, and it
    was stored) declares the key. Only the keys this write SENT are judged:
    columns already stored are left alone, and an update that does not name
    them goes through."""
    try:
        schema = object_schemas.get_schema(collection, base_dir=base_dir, roots=roots)
    except object_schemas.SchemaNotFoundError:
        return
    if schema.get("additional_fields") != object_schemas.ADDITIONAL_FIELDS_REFUSE:
        return
    declared = {field["name"] for field in fields} | {"id"}
    undeclared = sorted(submitted_fields - declared)
    if not undeclared:
        return
    name = undeclared[0]
    close = difflib.get_close_matches(name, sorted(declared), n=1, cutoff=0.6)
    raise InvalidRecordPayloadError(
        f"Record field '{name}' is not a field of {collection}, and its schema refuses "
        f'undeclared fields ("additional_fields": "refuse")'
        + (f"; did you mean '{close[0]}'?" if close else ""))


def _check_field_storable(record: dict[str, Any]) -> None:
    """Reject a write whose any field value cannot be safely stored in the
    canonical plain-text TSV substrate, surfacing every case as a clean
    InvalidRecordPayloadError (a 4xx) rather than letting a raw stdlib
    _csv.Error or UnicodeEncodeError escape the public API. Three unstorable
    classes:

    - **Too large** (> MAX_TSV_FIELD_BYTES): without this, an oversize cell
      silently empties an append-mode collection on read.
    - **NUL (0x00)**: Python's csv writer literally cannot represent a NUL
      under QUOTE_ALL/MINIMAL ("need to escape, but no escapechar set"), and a
      NUL corrupts the text tooling the plain-text-durability guarantee rests
      on -- it is not text. Legitimate JSON escapes NUL to \\u0000, so real
      structured data never carries a raw one.
    - **Unencodable UTF-8** (a lone surrogate, e.g. from bad input or
      json.dumps(ensure_ascii=False) over broken data): can't be written at
      all.

    Enforced on create/update (the entry points for new/changed data);
    internal rewrites (compaction, transition) don't pass here -- they only
    re-serialize data that already passed this gate. Iterates the record's own
    values, so it guards schemaless collections and the packed `extra` blob
    too.
    """
    for name, value in record.items():
        if value is None:
            continue
        text = str(value)
        if "\x00" in text:
            raise InvalidRecordPayloadError(
                f"Record field '{name}' contains a NUL byte, which cannot be "
                f"stored in the plain-text substrate (JSON encodes NUL as "
                f"\\u0000)"
            )
        try:
            size = len(text.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise InvalidRecordPayloadError(
                f"Record field '{name}' is not valid UTF-8 (unencodable "
                f"surrogate) and cannot be stored: {exc}"
            ) from exc
        if size > MAX_TSV_FIELD_BYTES:
            raise InvalidRecordPayloadError(
                f"Record field '{name}' is {size} bytes, exceeding the "
                f"{MAX_TSV_FIELD_BYTES}-byte per-field maximum"
            )


# A bare carriage return -- "\r" NOT immediately followed by "\n". csv's
# QUOTE_MINIMAL does not quote a field for a lone CR (it quotes only for the
# delimiter, the quotechar, and "\n"), but csv.reader treats a bare CR in an
# UNQUOTED field as a row terminator -- silently splitting one row into two
# (and, in append mode, hiding every later record from the fold path). "\r\n"
# and lone "\n" are already handled by QUOTE_MINIMAL (both contain "\n").
_BARE_CR_RE = re.compile(r"\r(?!\n)")


def _rows_need_full_quoting(rows: Iterable[dict[str, Any]]) -> bool:
    """True if any field value in `rows` contains a bare CR (see _BARE_CR_RE).

    When it does, that write uses csv.QUOTE_ALL so every field is quoted and
    the CR round-trips intact; the overwhelming common case (no bare CR) stays
    QUOTE_MINIMAL and byte-identical to before. This keeps the compact
    plain-text format for normal data while making a lone CR lossless instead
    of silently corrupting -- no format change for anyone who never stores a
    bare CR. Readers parse quoted and unquoted rows alike, so a file may mix
    both. Note: values destined for the packed `extra` JSON blob have their CR
    escaped by json.dumps, so scanning raw values here only ever OVER-detects
    (a harmless extra-quoted write), never misses a CR that reaches a column.
    """
    for row in rows:
        for value in row.values():
            if value is None:
                continue
            text = str(value)
            if "\r" in text and _BARE_CR_RE.search(text):
                return True
    return False


def _schema_fields(
    collection: str,
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> list[dict[str, Any]]:
    try:
        schema = object_schemas.get_schema(collection, base_dir=base_dir, roots=roots)
    except object_schemas.SchemaNotFoundError:
        return []
    fields = schema.get("fields", [])
    if not isinstance(fields, list):
        return []
    return [field for field in fields if isinstance(field, dict) and "name" in field]


def _field_is_required(field: dict[str, Any]) -> bool:
    validation = field.get("validation") if isinstance(field.get("validation"), dict) else {}
    return bool(field.get("required") or validation.get("required") or validation.get("not_null"))


def _is_computed_or_read_only(field: dict[str, Any]) -> bool:
    field_type = str(field.get("type", "")).lower()
    return bool(
        field_type == "computed"
        or field.get("computed")
        or field.get("read_only")
        or field.get("readonly")
        or field.get("readOnly")
    )


def _is_computed_field(field: dict[str, Any]) -> bool:
    """Return True for a server-derived formula field, as opposed to a
    field that is merely ``read_only`` (client can't set it, but nothing
    computes its value -- see ``preserve_read_only`` on
    ``create_collection_record``)."""
    field_type = str(field.get("type", "")).lower()
    return bool(field_type == "computed" or field.get("computed"))


def _is_empty(value: str | None) -> bool:
    return value is None or value == ""


def _schema_scalar_to_string(value: Any, *, field_name: str) -> str:
    if value is None:
        return ""
    if isinstance(value, (str, int, float, bool)):
        return str(value)
    raise InvalidRecordPayloadError(f"Schema default for '{field_name}' must be scalar or null")


def _validate_field_type(field: dict[str, Any], value: str) -> None:
    name = field["name"]
    field_type = str(field.get("type") or "text").lower()
    if field_type in _INTEGER_TYPES:
        _parse_integer(value, field_name=name)
    elif field_type in _FLOAT_TYPES:
        _parse_float(value, field_name=name)
    elif field_type in _BOOLEAN_TYPES:
        _parse_boolean(value, field_name=name)
    elif field_type == "date":
        _parse_date(value, field_name=name)
    elif field_type in {"datetime", "timestamp"}:
        _parse_datetime(value, field_name=name)
    elif field_type == "enum":
        _validate_field_enum(field, value, required=True)


def _validate_field_enum(field: dict[str, Any], value: str, *, required: bool = False) -> None:
    enum_payload = field.get("enum")
    validation = field.get("validation") if isinstance(field.get("validation"), dict) else {}
    if enum_payload is None:
        enum_payload = validation.get("choices", validation.get("in"))
    values = _enum_values(enum_payload)
    if not values:
        if required:
            raise InvalidRecordPayloadError(f"Record field '{field['name']}' enum has no values")
        return
    if value not in values:
        allowed = ", ".join(values)
        raise InvalidRecordPayloadError(
            f"Record field '{field['name']}' must be one of: {allowed}"
        )


def _enum_values(enum_payload: Any) -> list[str]:
    if enum_payload is None:
        return []
    if isinstance(enum_payload, dict):
        enum_payload = enum_payload.get("values")
    if not isinstance(enum_payload, list):
        return []
    values = []
    for item in enum_payload:
        if isinstance(item, (str, int, float, bool)):
            values.append(str(item))
    return values


def _validate_field_relation(
    field: dict[str, Any],
    value: str,
    *,
    base_dir: Path | str,
) -> None:
    """Require relation values to be existing record ids in the target collection.

    A relation is a validated pointer plus a display hint — deliberately not
    an association framework: no joins, no lazy loading, no cascades.
    """
    relation = field.get("relation")
    if relation is None:
        return

    name = field["name"]
    if isinstance(relation, str):
        target = relation
    elif isinstance(relation, dict):
        target = relation.get("collection")
    else:
        raise InvalidRecordPayloadError(
            f"Record field '{name}' relation must be a collection name or object"
        )

    if not isinstance(target, str) or not object_collections.validate_collection_name(target):
        raise InvalidRecordPayloadError(
            f"Record field '{name}' relation has an invalid collection"
        )

    try:
        get_collection_record(target, value, base_dir=base_dir)
    except (object_collections.CollectionNotFoundError, RecordNotFoundError) as exc:
        raise InvalidRecordPayloadError(
            f"Record field '{name}' references a missing record: {target}/{value}"
        ) from exc
    except InvalidRecordIdError as exc:
        raise InvalidRecordPayloadError(
            f"Record field '{name}' relation value is not a valid record id"
        ) from exc


def _validate_field_rules(field: dict[str, Any], value: str, *, value_is_new: bool = True) -> None:
    """``value_is_new`` is False for an update that leaves the field's
    stored value as it was, and for a trusted loader replaying history
    (preserve_read_only, the importer); it switches off only the date
    bounds relative to today, see _validate_date_bounds. A caller that does
    not say is held to every rule."""
    validation = field.get("validation")
    if not isinstance(validation, dict):
        return

    name = field["name"]
    if "min_length" in validation and len(value) < _rule_int(validation["min_length"], name, "min_length"):
        raise InvalidRecordPayloadError(f"Record field '{name}' is shorter than min_length")
    if "max_length" in validation and len(value) > _rule_int(validation["max_length"], name, "max_length"):
        raise InvalidRecordPayloadError(f"Record field '{name}' is longer than max_length")

    pattern = validation.get("pattern", validation.get("regex"))
    if pattern is not None:
        if not isinstance(pattern, str):
            raise InvalidRecordPayloadError(f"Record field '{name}' validation pattern must be a string")
        try:
            matches = object_schemas.pattern_matches(pattern, value)
        except re.error as exc:
            raise InvalidRecordPayloadError(
                f"Record field '{name}' validation pattern is invalid"
            ) from exc
        if not matches:
            raise InvalidRecordPayloadError(f"Record field '{name}' does not match pattern")

    if str(field.get("type") or "text").lower() in object_schemas.DATE_FIELD_TYPES:
        _validate_date_bounds(field, value, validation, value_is_new=value_is_new)
    else:
        if "min" in validation:
            if _parse_float(value, field_name=name) < _rule_float(validation["min"], name, "min"):
                raise InvalidRecordPayloadError(f"Record field '{name}' is below min")
        if "max" in validation:
            if _parse_float(value, field_name=name) > _rule_float(validation["max"], name, "max"):
                raise InvalidRecordPayloadError(f"Record field '{name}' is above max")
    # Strict bounds, compared exactly (Decimal, not float): "greater than
    # zero" must refuse 0 and must admit 0.0000001. Declared strictly at
    # schema load (object_schemas._normalize_validation_declarations).
    if "exclusive_min" in validation:
        if _exact_number(value, name) <= _exact_bound(validation["exclusive_min"], name, "exclusive_min"):
            raise InvalidRecordPayloadError(
                f"Record field '{name}' must be greater than {validation['exclusive_min']}"
            )
    if "exclusive_max" in validation:
        if _exact_number(value, name) >= _exact_bound(validation["exclusive_max"], name, "exclusive_max"):
            raise InvalidRecordPayloadError(
                f"Record field '{name}' must be less than {validation['exclusive_max']}"
            )


def _today_utc() -> date:
    """The day a date bound calls "today": the server clock's UTC date. No
    box has a timezone setting, and `created_at` is stamped in UTC too."""
    return datetime.now(timezone.utc).date()


def _validate_date_bounds(
    field: dict[str, Any],
    value: str,
    validation: dict[str, Any],
    *,
    value_is_new: bool,
) -> None:
    """`validation.min` / `max` on a date, datetime or timestamp field
    (the grammar and its reasons are above object_schemas.parse_date_bound).

    Both bounds are inclusive whole days. A datetime is compared by its UTC
    calendar day; a value with no offset is read as UTC.

    A bound relative to today is asked only when ``value_is_new``: every
    create, and an update whose stored value differs from the one it would
    store, by a writer that is not a trusted loader (preserve_read_only and
    the importer carry dates written on another day; they are still held to
    fixed bounds). A pickup date that has since passed was in bounds when it was
    written, so editing the order's other fields, or sending the whole row
    back unchanged, is not refused for it; moving the date, even to another
    past day, is. A fixed bound cannot be outgrown, and is asked always.

    A bound that is not the grammar refuses the write (a stored schema the
    load check never saw): a gate that cannot be read does not pass.
    """
    name = field["name"]
    day: date | None = None
    for key in ("min", "max"):
        if key not in validation:
            continue
        bound = object_schemas.parse_date_bound(validation[key])
        if bound is None:
            raise InvalidRecordPayloadError(
                f"Record field '{name}' validation {key} must be a day (YYYY-MM-DD), "
                "today, today+N or today-N"
            )
        kind, what = bound
        if kind == "today":
            if not value_is_new:
                continue
            limit = _today_utc() + timedelta(days=what)
            shown = f"{limit.isoformat()} ({validation[key]}, UTC)"
        else:
            limit = what
            shown = limit.isoformat()
        if day is None:
            day = _value_day(field, value)
        if key == "min" and day < limit:
            raise InvalidRecordPayloadError(f"Record field '{name}' must be on or after {shown}")
        if key == "max" and day > limit:
            raise InvalidRecordPayloadError(f"Record field '{name}' must be on or before {shown}")


def _value_day(field: dict[str, Any], value: str) -> date:
    name = field["name"]
    if str(field.get("type") or "").lower() == "date":
        return _parse_date(value, field_name=name)
    moment = _parse_datetime(value, field_name=name)
    if moment.tzinfo is not None:
        try:
            moment = moment.astimezone(timezone.utc)
        except OverflowError as exc:
            # 9999-12-31T23:00:00-05:00 has no UTC day in the calendar.
            raise InvalidRecordPayloadError(
                f"Record field '{name}' is not a datetime that can be compared with its "
                "bounds (its UTC day is outside the calendar)"
            ) from exc
    return moment.date()


def _exact_number(value: str, name: str) -> Decimal:
    """The stored text as an exact Decimal, after the same checks `min`
    makes (a number, finite)."""
    number = _parse_float(value, field_name=name)
    try:
        return Decimal(value.strip())
    except InvalidOperation:
        return Decimal(repr(number))  # float() reads forms Decimal does not


def _exact_bound(value: Any, name: str, rule_name: str) -> Decimal:
    _rule_float(value, name, rule_name)
    return Decimal(str(value).strip())


def _required_when_conditions(field: dict[str, Any]) -> dict[str, list[str]] | None:
    validation = field.get("validation")
    if not isinstance(validation, dict):
        return None
    conditions = validation.get("required_when")
    if not isinstance(conditions, dict) or not conditions:
        return None
    return {
        key: [wanted] if isinstance(wanted, str) else list(wanted)
        for key, wanted in conditions.items()
    }


def _check_required_when(
    fields: list[dict[str, Any]],
    record: dict[str, str],
    *,
    collection: str,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> None:
    """Refuse a record that matches a field's ``validation.required_when``
    and leaves the field blank.

    Judged on the record as it will be STORED (an update's merged row, booleans
    in their canonical "true"/"false"), so the write that sets the condition
    must also set the field, and a write that blanks the field while the
    condition holds is refused. Blank means empty or only whitespace.
    """
    declared = [(field, _required_when_conditions(field)) for field in fields]
    declared = [(field, when) for field, when in declared if when]
    if not declared:
        return
    stored = _canonicalize_schema_values(collection, record, base_dir=base_dir, roots=roots)
    for field, when in declared:
        if str(stored.get(field["name"]) or "").strip():
            continue
        if all(str(stored.get(other) or "") in wanted for other, wanted in when.items()):
            condition = " and ".join(
                f"{other} is {wanted[0]}" if len(wanted) == 1
                else f"{other} is one of {', '.join(wanted)}"
                for other, wanted in when.items()
            )
            raise InvalidRecordPayloadError(
                f"Record field '{field['name']}' is required when {condition}"
            )


def _parse_integer(value: str, *, field_name: str) -> int:
    try:
        if value.strip() != value or not re.fullmatch(r"[+-]?\d+", value):
            raise ValueError
        return int(value)
    except ValueError as exc:
        raise InvalidRecordPayloadError(f"Record field '{field_name}' must be an integer") from exc


def _parse_float(value: str, *, field_name: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise InvalidRecordPayloadError(f"Record field '{field_name}' must be a number") from exc
    if not math.isfinite(number):
        raise InvalidRecordPayloadError(f"Record field '{field_name}' must be a finite number")
    return number


def _parse_boolean(value: str, *, field_name: str) -> bool:
    text = value.lower()
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    raise InvalidRecordPayloadError(f"Record field '{field_name}' must be a boolean")


def _parse_date(value: str, *, field_name: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise InvalidRecordPayloadError(f"Record field '{field_name}' must be a date") from exc


def _parse_datetime(value: str, *, field_name: str) -> datetime:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InvalidRecordPayloadError(f"Record field '{field_name}' must be a datetime") from exc


def _rule_int(value: Any, field_name: str, rule_name: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise InvalidRecordPayloadError(
            f"Record field '{field_name}' validation {rule_name} must be an integer"
        ) from exc


def _rule_float(value: Any, field_name: str, rule_name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise InvalidRecordPayloadError(
            f"Record field '{field_name}' validation {rule_name} must be a number"
        ) from exc
    if not math.isfinite(number):
        raise InvalidRecordPayloadError(
            f"Record field '{field_name}' validation {rule_name} must be finite"
        )
    return number


def _extra_field_names(
    collection: str,
    *,
    base_dir: Path | str,
    roots: Iterable[Path] | None,
) -> set[str]:
    """Return the names of schema fields whose value lives inside ``extra``."""
    fields = _schema_fields(collection, base_dir=base_dir, roots=roots)
    return {field["name"] for field in fields if field.get("store") == EXTRA_FIELD}


def _parse_extra_blob(value: str | None) -> dict[str, Any]:
    """Parse an ``extra`` TSV cell into a dict, tolerating missing/invalid data."""
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _route_extra(
    record: dict[str, str],
    *,
    existing_blob: dict[str, Any],
    extra_names: set[str],
) -> dict[str, str]:
    """Fold ``extra`` and any ``store: extra`` view fields into one JSON blob.

    Pure: builds on ``existing_blob`` (so a partial update never wipes
    untouched blob keys), shallow-merges any client-submitted ``extra``
    object into it, then pulls each declared view field out of the
    top-level record and into the blob. The record keeps a single
    ``extra`` TSV column holding the serialized blob (or no column at all
    when the blob is empty), never the view field's own column.
    """
    blob = dict(existing_blob)
    if EXTRA_FIELD in record:
        blob.update(_parse_extra_blob(record.pop(EXTRA_FIELD)))
    for name in extra_names:
        if name in record:
            blob[name] = record.pop(name)

    if blob:
        serialized = json.dumps(blob, sort_keys=True)
        if "\t" in serialized or "\n" in serialized or "\r" in serialized:
            raise InvalidRecordPayloadError("Record field 'extra' is not TSV-safe")
        record[EXTRA_FIELD] = serialized
    else:
        record.pop(EXTRA_FIELD, None)
    return record


def _surface_extra(record: dict[str, str], *, extra_names: set[str]) -> dict[str, str]:
    """Expose each declared ``store: extra`` view field at the top level.

    Pure: ``record["extra"]`` is left as-is (still the raw JSON string) so
    undeclared blob data stays reachable. A no-op when there are no view
    fields and no ``extra`` column.
    """
    if not extra_names:
        return record
    blob = _parse_extra_blob(record.get(EXTRA_FIELD))
    for name in extra_names:
        record[name] = str(blob.get(name, ""))
    return record


def _merge_fields(existing_fields: list[str], record: dict[str, str]) -> list[str]:
    fields = list(existing_fields) if existing_fields else ["id"]
    if "id" not in fields:
        fields.insert(0, "id")
    for field in record:
        if field not in fields:
            fields.append(field)
    return fields


def _project_record(record: dict[str, str], fields: list[str]) -> dict[str, str]:
    return {field: record.get(field, "") for field in fields}


def _validate_page(*, limit: int, offset: int) -> None:
    if limit < 1:
        raise ValueError("Record limit must be at least 1")
    if limit > MAX_RECORD_LIMIT:
        raise ValueError(f"Record limit must be at most {MAX_RECORD_LIMIT}")
    if offset < 0:
        raise ValueError("Record offset must be at least 0")
