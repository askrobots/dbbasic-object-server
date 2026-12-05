# Durability & Recovery

How the object server keeps your data safe, and why you can still read it in
fifty years.

## The design principle: plain text is the source of truth

Every record lives in a tab-separated-values file on disk —
`data/collections/<name>/records.tsv` — that you can open with `cat`, `grep`,
a spreadsheet, or any programming language's CSV reader, on any operating
system, with no special software. There is no proprietary binary format your
data can be trapped inside.

Everything that makes the store *fast* — the id→offset index, the in-memory
read cache — is **derived from the TSV and rebuildable from it**. Delete every
index and cache and the database is byte-for-byte identical; you lose speed,
never a byte. The canonical data is exactly the set of `.tsv` files, and
nothing else is load-bearing.

> **Why it matters:** a binary database entombs your bytes in a format that
> needs *its own software* to read. Plain text means your data outlives the
> software that wrote it.

## Graceful degradation

Because the store is plain text, corruption **degrades gracefully**. A damaged
`.tsv` — or a truncated backup of one — can be opened in any editor and
salvaged by hand: at worst a single line is garbled; the file never becomes
"won't open." A corrupted binary database page, by contrast, can render the
whole database unreadable without vendor-specific recovery tools, and a torn
write can damage internal tree structure catastrophically. Plain text has no
structure to catastrophically damage.

## Crash safety

- **Classic collections** are rewritten with a temp-file-plus-atomic-rename.
  A reader always sees either the entire previous version or the entire new
  one — never a half-written file.
- **Append-only collections** (used for high-write logs) treat an interrupted
  write as a torn tail: only the last, incomplete entry is ignored on read;
  every fully-written entry before it survives — including rows whose quoted
  fields span multiple physical lines (the write-side repair is quote-aware;
  see [History: the torn-tail gap](#history-the-torn-tail-write-gap-fixed)).
- **Concurrency** is serialized with a kernel file lock (`flock`) that applies
  across both threads *and* separate processes, so concurrent writers on a
  multi-worker deployment cannot corrupt or lose each other's writes.

## Recovery by replay: backup + log

Alongside each collection, every mutation is also appended to an independent
**change log** — `record_changes/<collection>/changes.jsonl` — recording, for
each create/update/delete: a timestamp, the actor, and full *before* and
*after* snapshots of the record.

This gives you the classic "restore a backup and replay the log" recovery
model, in plain text:

- **Reconstruct a collection from its change log alone.** Replaying the log in
  chronological order — apply each `after` snapshot on create/update, drop the
  record on delete — reproduces the collection's exact current state. If a
  collection file is ever lost or damaged, the change log rebuilds it.
- **Point-in-time recovery.** Restore a plain-text backup, then replay the
  change log *forward* to a chosen timestamp.
- **The change log is itself crash-safe by construction.** It is line-based
  (JSON-per-line); a read skips any incomplete final line, so a crash
  mid-append costs only that one in-flight entry.

The result is **two independent plain-text records of every change** — the
collection file and the change log — either of which can reconstruct the
other. Your recovery, like your data, needs no special software: a short
script replays the log.

## Keep the data directory on a local disk

Every write to a collection takes a file lock next to its records file, and
the replication journal's numbering and hash chain rest on a lock of its
own. On a network filesystem those locks cannot be trusted: NFS, SMB and
FUSE network mounts can grant one lock to two writers, or lose it when the
connection blinks, and two writers that both think they hold it can
interleave a records file (SQLite's documentation warns the same of its own
locks; git on a network share breaks commits the same way).

So the server and the daemon look up the data directory's filesystem type
when they start (`/proc/self/mounts` on Linux, `mount` on macOS; the longest
matching mount point wins):

- **replication on**, data directory on a network filesystem: they refuse to
  start, naming the path and the type. `DBBASIC_ALLOW_NETWORK_DATA_DIR=true`
  starts them anyway, with a warning at every start and on `/admin/ops`;
- **replication off**: they start, with a loud warning at startup and on
  `/admin/ops` (the `data_dir_filesystem` key, present only then).

The command-line tools that write the data directory run the same check
and refuse or warn the same way: `object_backup restore`,
`object_backup_schedule restore`, `object_import run` (not `--dry-run`)
and the identity CLI (not its `list-` commands).

**A container and the host writing the same bind mount.** A server in a
container and a CLI run on the host against the same bind-mounted data
directory may not share locks: Docker Desktop and OrbStack carry the mount
over `virtiofs` or `grpcfuse`, and a lock taken on one side need not be seen
on the other. The check cannot catch this (each side looks local). Run
the CLIs inside the container (`docker exec <container> python
object_backup.py restore ...`), never from the host, while the server runs.

Flagged types: `nfs*`, `smbfs`, `cifs`, `smb2`, `smb3`, `afpfs`, `webdav`,
`davfs`, `ncpfs`, `ceph`, `glusterfs`, `lustre`, `gpfs`, `beegfs`, `ocfs2`,
`gfs2`, `afs`, and FUSE network mounts (`fuse.sshfs`, `fuse.rclone`,
`fuse.s3fs`, `fuse.gcsfuse`, `fuse.davfs`, `fuse.curlftpfs` and the others
listed in `object_data_dir_fs.py`). Local FUSE and VM filesystems are not:
Docker's `overlay` and `fuse-overlayfs`, Docker Desktop's `grpcfuse` and
`fakeowner`, `virtiofs` bind mounts (Docker Desktop, OrbStack). A type the
list does not name is treated as local. On macOS, macFUSE reports every
mount as `macfuse`, so an sshfs mount there cannot be told apart and is not
flagged.

## The replication journal (off by default)

Replication between boxes is built on a journal of every change, and it is
**off** unless `DBBASIC_ENABLE_REPLICATION=true`. Off, nothing changes: no
`data/replication/` directory is made and every data file is written byte for
byte as before. The operator's guide (setting up a primary and a follower,
promoting a follower when the primary is lost, fencing and rejoining the old
primary) is [replication.md](replication.md); this section is what the journal
does to your data directory and how it is bounded.

The routes a second box pulls the journal through, and the read-only
replication keys (`drk_`) it presents, are in
[http-api-contract.md](http-api-contract.md#replication). A follower stores
each entry as the primary made it and takes no write of its own to what it
follows; promotion is always a person's act.

What `data/replication/` holds, and what replication does to a restore:

| Path | What it is |
|---|---|
| `journal/` | the segments below, and `index.json` |
| `state.json` | this box's role (`primary`, `follower` or `fenced`), its epoch, and what promotion, fencing and rejoin recorded. It decides the role; the environment only has to agree |
| `follower.json` | a follower's position and state (never the key) |
| `set-aside/` | an old primary's unreplicated writes, copied byte for byte when it is fenced |
| `retired/` | the journal of a box that rejoined, and (when its set-aside was not exact) a copy of its replicated collections as they were |
| `open-batch.jsonl` | what a follower keeps while a write of several entries is open, so promotion can undo the part it stored |

Because `data/replication/` is never in a backup, **the set-aside is not
either**: it is the only copy of the writes an old primary took that the new
primary never received. Copy `set-aside/` (and `retired/`) somewhere safe
before you rebuild or delete the box, and keep them until you have re-entered
what is wanted ([replication.md](replication.md#what-was-set-aside-and-what-to-do-with-it)).
A restore on a box that replicates starts a new epoch, so every follower of it
reseeds.

The journal has a size floor. `DBBASIC_REPLICATION_SEGMENT_BYTES` (default
8 MiB) is when a segment is sealed and a new one started;
`DBBASIC_REPLICATION_JOURNAL_MAX_BYTES` (default 256 MiB) is how much journal
is kept before the oldest whole segments are pruned. The second must be **at
least twice the first**. Otherwise the server and the daemon refuse to start,
naming both settings and the smallest value that works, because pruning would
have nothing to keep but the segment being written.

Paths here are relative to the data directory (`DBBASIC_DATA_DIR`), so
`data/replication/` means `<DBBASIC_DATA_DIR>/replication/`. In the Docker
image the data directory is `/data/state` (`DBBASIC_DATA_DIR` in the
`Dockerfile`; see [docker-deployment.md](docker-deployment.md)), so the journal
is `/data/state/replication/journal/` and lives on the state volume.

On, every write to a collection named in `DBBASIC_REPLICATION_COLLECTIONS`
(comma-separated) is also appended to `data/replication/journal/`, one JSON
line per change, numbered without gaps and hash-chained to the line before it
(`object_replication_journal.py` describes the format). The entry is written
*before* the data, inside the collection's write lock:

- if the process dies between the two, the next write to that collection (or
  the server's startup) finds the entry, sees the row still holds its old
  value, and appends a compensating entry that undoes it. The entry is never
  applied: the caller is told a write succeeded only after its data is
  written, so an entry with no data was never acknowledged to anyone. If
  that compensating append fails too, the write that needed it is refused
  and the next one tries again;
- if the data write fails (a full disk), the same check runs at once;
- if the row holds the entry's new value, the entry stands.

**Power loss.** Appends are flushed, not fsynced, like the data files. That
orders the entry before the data against a process that is killed, but not
against a power cut: the kernel may write the data to disk and lose the
journal line, and the journal then misses a change the file holds (the next
settle reports it as a divergence instead of compensating). Set
`DBBASIC_REPLICATION_FSYNC=true` to fsync each append before the data is
written: then an entry is on disk before its data, so after a power cut the
journal holds every change the files do, at the cost of one fsync per
journalled write.

Only a journal line with no newline (a write the process never finished) is
cut off when the journal is next read. A line that has its newline but is not
an entry, or a gap in the chain, stops every write to a journalled
collection (`JournalCorruptError`) and records an ops event of kind
`replication`; a person decides what to do.

A write path that reaches a journalled collection's file without appending
an entry is refused (`UnjournalledWriteError`), as is a second write under
one entry, and `tests/test_replication_write_paths.py` pins every function
that writes a records file. `data/replication/` is never in a backup and
never restored; a restore that changes a journalled collection starts a new
epoch before its first change and another at its end. A restore killed in
between is finished by the next write to a journalled collection (or the
next server start, whichever comes first), and an epoch marker lost between
`state.json` and the journal is written by the next write.

**Known gap (older than replication): a change-log line lost in a crash.**
A record write lands its data first and its change-log line after. A
process killed between the two leaves the row changed with no audit line
for it; nothing notices or repairs that. The journal does not make it
worse: its entry carries the change (`body.change`), so the change is in
the journal even when the log line is missing, but nothing yet writes the
missing line back.

**Device tokens.** Naming `@device_tokens` in
`DBBASIC_REPLICATION_COLLECTIONS` journals the device-token store too: issuing
and revoking a token append one entry per changed row, journal first, under
the store's write lock. An entry carries the token's hash, name, owner,
creation time and revocation time; never the raw token, and never
`last_used_at` (recording a token's use writes no entry).

**Bounds.** The journal is a series of segment files, each named by its first
entry's number. A segment past `DBBASIC_REPLICATION_SEGMENT_BYTES` (default
8 MiB) is closed and the next write starts a new one. On the primary, the
daemon deletes whole oldest segments while the journal is bigger than
`DBBASIC_REPLICATION_JOURNAL_MAX_BYTES` (default 256 MiB), at most once per
`DBBASIC_REPLICATION_PRUNE_INTERVAL_SECONDS` (default 60). It never deletes
the segment being written, and never one a crashed write may still need to
be checked against: a collection whose newest change might not have
reached its file is checked under its own lock first and given a `settled`
marker in the journal; if that cannot be done, the old segment is kept and
the journal grows past its bound (it never refuses a write). A follower
whose position was pruned away is told so and must copy the data afresh.
`journal/index.json` remembers each collection's newest entry in the closed
segments, so a process starting cold reads the open segment and one line,
not the whole journal; it is rebuilt if lost.

`scripts/test_replication.sh` drives every write path in Docker with a small
bound, so segments are pruned during the run, and replays the journal from
snapshots taken along the way to prove it holds every change since each. It
also runs the failover story (promote, fence, rejoin) and the follower's
daemon; see CONTRIBUTING.md, "Running the replication harness".

**Settings, and what a wrong one does.** The server, the daemon and the
command-line tools that write the data directory (restore, import, the
identity tool, the backup schedule) read the replication settings through one
parser. A value that is not valid stops them at startup, with a message that
names the setting, the value given and what is allowed, for example
`Refusing to start: DBBASIC_REPLICATION_PRUNE_INTERVAL_SECONDS=soon is not
valid: give a whole number of seconds, from 1 to 86400 (default 60)`:

| Setting | Allowed | Default |
|---|---|---|
| `DBBASIC_ENABLE_REPLICATION` | `true` or `false` (also `1`, `0`, `yes`, `no`, `on`, `off`); anything else is refused, so a misspelt `ture` is not read as off | off |
| `DBBASIC_REPLICATION_COLLECTIONS` | collection names (letters, digits, underscores) or `@device_tokens`, separated by commas; with replication on, at least one | none |
| `DBBASIC_REPLICATION_SEGMENT_BYTES` | a whole number of bytes, at least 1024 | 8388608 |
| `DBBASIC_REPLICATION_JOURNAL_MAX_BYTES` | a whole number of bytes, at least 1024 and at least twice the segment size | 268435456 |
| `DBBASIC_REPLICATION_PRUNE_INTERVAL_SECONDS` | a whole number of seconds, from 1 to 86400 | 60 |
| `DBBASIC_REPLICATION_FSYNC` | as `DBBASIC_ENABLE_REPLICATION` | off |

A number is taken as written: no units (`8MB`), no decimals, and a value under
the minimum is refused, not raised to it. With replication off, only
`DBBASIC_ENABLE_REPLICATION` itself is checked.

A collection named in `DBBASIC_REPLICATION_COLLECTIONS` that does not exist
(no schema, no records, no object) cannot be refused: it may be created later.
It may also be a typing mistake, and then the collection that was meant is not
journalled at all. So it is a warning, with a did-you-mean: in the server's
log and the daemon's at every start, and under `replication.warnings` in
`GET /admin/ops` for as long as the collection does not exist.

Each time the daemon deletes old segments it writes an ops event
(`GET /admin/ops?kind=replication`, event `journal_pruned`) with how many
segments went, the oldest entry now held and the journal's size before and
after.

## How we test durability

Durability is verified by a dedicated conformance suite, run deliberately
(like a benchmark) rather than on every commit, covering:

- **Character-set fidelity** — ASCII and control bytes, multibyte UTF-8,
  emoji and grapheme clusters, adversarial Unicode, and arbitrary JSON, each
  round-tripped byte-exact through every storage and read path, with no silent
  normalization.
- **Crash recovery** — a write interrupted at *every byte offset* is simulated
  and the store is checked to recover to a valid state with no loss of
  committed data — including multi-line quoted rows, whose every-offset sweep
  was held as strict xfails until the write-side repair was fixed and is now
  an ordinary regression battery.
- **Concurrency** — real concurrent processes writing the same collection,
  checked for lost updates and corruption.
- **Atomicity** — single-record writes are all-or-nothing, and a reader never
  observes a torn intermediate.
- **Backup, restore, and compaction** — verified byte-exact, including exotic
  content, and crash-safe (an interrupted compaction never damages the
  original).
- **Plain-text rebuild and replay** — deleting every index leaves the data
  fully intact and queryable from the TSV alone; a collection is reconstructed
  exactly from its change log.

The philosophy follows the databases that made testing their reputation: a
visible, exhaustive test suite is itself the assurance that the data is safe.

## History: the torn-tail write gap (fixed)

**Status: fixed (2026-07-30).** This section replaces a "Known gap" that
stood here for one day — kept as history because the shape of the bug and of
its first, reverted fix are both instructive.

**The bug.** Before an append lands, `_repair_torn_tail` trims any partial
row left by an interrupted write. It found "the last row boundary" by
scanning backwards for a newline — quote-blind, so a newline *inside* a
quoted multi-line field looked like a boundary. Worse, its fast path
returned untouched any file whose final byte was `\n`, including a newline
inside an unclosed quote — skipping repair in exactly the case that needed
it. A crash mid-multi-line-row could then swallow the next appended row into
the open quote. Exposure: ~97% of such a row's write window.

**The first fix, and why it was reverted.** It gated the repair on the
records cache's `covered_bytes`. Two flaws, found the second time around:
that value lives only in process memory (gone precisely when a crash makes
repair matter), and — the actual killer — a full parse of a *torn* file
stores `covered_bytes` equal to the whole file size, because the read fold
"accounts for" the torn bytes by knowing they are torn. So a warm cache
reported clean on exactly the files needing repair. Under pytest the cache
was warm from other tests; standalone it was cold. "Fails in pytest, passes
standalone" was that, nothing more.

**The fix that stands.** The repair scans forward with the same quote-aware
`committed_prefix_len` the read path and the backup index use — one
implementation, three users, no copies to drift. A cache may only ever
*skip* the scan, never choose a truncation point, and the only cache
consulted is the id-sidecar's, whose `covered_bytes` values are genuine row
boundaries by construction. Cold (post-crash) the repair pays one full scan,
which is the honest price of the one moment a torn tail can exist. Two
neighbouring holes were closed in the same pass: an intact-but-unterminated
*header* no longer truncates to a headerless file that reports success and
then fails every read (the header is restored from the schema), and a
sidecar corrupted with non-UTF-8 bytes now rebuilds instead of raising on
every read.

**Verification.** The strict-xfail acceptance tests that mapped the trigger
surface — every byte offset from a row's first embedded newline to its last
— were rewritten into the regression guards they were designed to become,
and the every-offset sweeps now pass as ordinary tests.
