# Replication: a second box that can take over

This is the operator's guide to warm-standby replication: how to set up a
primary and a follower, how to tell that they agree, and what to do, step by
step, when the primary is lost. The wire formats (every route, status code and
JSON field) are in [http-api-contract.md](http-api-contract.md#replication);
this page does not repeat them, it tells you which ones to look at and when.

Everything here is off unless `DBBASIC_ENABLE_REPLICATION=true`. With it off,
nothing in this page exists: no routes, no journal, no change to any file.

## What it is, and what it is not

Version 1 is deliberately small:

- **One primary.** One box takes writes to the replicated collections.
- **Read-only followers.** Any number of other boxes copy those collections by
  pulling the primary's journal over HTTPS. A follower answers reads. Every
  write to a replicated collection on a follower is refused with `409`
  (`follower_read_only`) naming the primary.
- **Promotion by a person.** When the primary is lost, you promote a follower
  with a command. **Nothing promotes a box by itself, and nothing fails over
  automatically.** Two boxes that each decided the other was gone would both
  take writes, and the data they took could not be merged. A person decides
  that the old primary is gone; the software then makes the consequences safe.
- **Nothing is silently lost.** Writes the old primary took that never reached
  the new one are copied aside, byte for byte, for a person to re-enter.

It is not a cluster, not multi-master, not a load balancer and not a backup.
A follower copies mistakes as faithfully as it copies data: a row deleted on
the primary is deleted on the follower a moment later. Keep your
[backups](backup-restore.md).

What replicates is a list of **collections you name**
(`DBBASIC_REPLICATION_COLLECTIONS`), and optionally the device-token store
(`@device_tokens`). Schemas, installed packages, object source and settings do
**not** replicate: install the same packages on every box (see
[Setting up a follower](#setting-up-a-follower)).

## Concepts

| Term | Meaning |
|---|---|
| **Journal** | A numbered, hash-chained log of every change to a replicated collection, kept in `<data dir>/replication/journal/`. The primary writes each entry *before* the data. |
| **Seq** | An entry's number. Counts up by one with no gaps, across all collections. |
| **Epoch** | The journal's generation. It goes up when history stops being continuous: a promotion, `leave`, or a restore from backup. A position is the pair `(epoch, seq)`. A follower at a different epoch from its primary always re-copies (reseeds). |
| **Segments** | The journal is a series of files. Whole old segments are deleted once the journal passes `DBBASIC_REPLICATION_JOURNAL_MAX_BYTES`. |
| **Cursor** | A follower's position (epoch, seq and the hash of its last entry), in `replication/follower.json`. It asks the primary for "what comes after this". A cursor the primary has pruned away (or from another epoch) is answered `410`. |
| **Snapshot / reseed** | A whole copy of one collection. A follower takes one of each followed collection when it starts, and again after a `410` or after you ask. A snapshot is capped at 64 MiB per collection in v1. |
| **Digest** | A fingerprint of each collection. The follower's daemon compares its own with the primary's every `DBBASIC_REPLICATION_DIGEST_INTERVAL_SECONDS` (default 300) and finds a row that changed behind the server's back. |
| **Floor** | After a reseed, a collection's snapshot can already include entries past the follower's position. The follower keeps one floor per collection (the seq its snapshot was taken at) and ignores older entries for it. When such a follower is promoted, the new primary reports them as `epoch_floors` so the old primary can leave them out of its set-aside. |
| **Fencing** | Telling an old primary it has been replaced. A fenced box takes no write to a replicated collection (`409`, code `not_primary`, naming the new primary), accepts no device token and runs no reaction. It still starts, so clients are told where to go. |
| **Set-aside** | The old primary's *unreplicated tail*: exactly the journal entries after the point the new primary started from, copied byte for byte to `replication/set-aside/epoch-<E>-<first>-<last>.jsonl` (`<E>` is the old primary's epoch). Nothing is merged or applied. |
| **Held file** | Entries the new primary already holds from a snapshot (the floors), kept apart from the set-aside in `epoch-<E>-<first>-<last>.held.jsonl`. They are never dropped. |
| **Exact** | The set-aside is `exact` when it can be shown to be exactly the tail: the old journal reaches back to the fork and its entry there carries the new epoch's `epoch_chain`. A set-aside that is not exact lists its `problems`. |
| **Rejoin** | Making the fenced old primary (or another follower) follow the new primary. Its old journal is moved to `replication/retired/`, never deleted, and its first pull reseeds. |
| **Held row reactions** | On a freshly promoted box, mail, connectors and timed transitions wait until you release them, because a "sent" mark the old primary wrote may not have arrived. |

## Setting up a primary

1. **Turn it on, and name what replicates.** In the environment of **both the
   server and the daemon** (use one env file for both, as
   [docker-deployment.md](docker-deployment.md) does):

   ```
   DBBASIC_ENABLE_REPLICATION=true
   DBBASIC_REPLICATION_COLLECTIONS=orders,customers,@device_tokens
   ```

   Names are collection names (letters, digits, underscores) or
   `@device_tokens`. A name that does not exist yet is a warning, with a
   did-you-mean, in the logs and in `GET /admin/ops` under
   `replication.warnings`.

2. **Keep the data directory on a local disk.** With replication on, the
   server and daemon refuse to start on a network filesystem
   ([durability-and-recovery.md](durability-and-recovery.md#keep-the-data-directory-on-a-local-disk)).

3. **Run the daemon.** On the primary it prunes the journal and runs the peer
   probe (below). Without it the box answers requests but the journal is never
   pruned.

4. **Check it.** As admin:

   ```
   curl -s -H "Authorization: Token $ADMIN_TOKEN" https://primary.example/admin/replication
   ```

   On a primary, look for `"role": "primary"`, an `epoch` (1 on a new box), a
   `head_seq` that moves as you write, `"split_primary": null`, and
   `"row_reactions": "running"`.

### Environment variables

Replication settings are read in one place, by the server, the daemon and the
command-line tools that write the data directory. A value that is not valid
stops them at startup with a message naming the setting, the value and what is
allowed. Boolean settings take `true`/`false` (also `1`, `0`, `yes`, `no`,
`on`, `off`); a misspelling is refused, not read as off.

| Variable | Used on | Default | Meaning |
|---|---|---|---|
| `DBBASIC_ENABLE_REPLICATION` | every box | off | The master switch. |
| `DBBASIC_REPLICATION_COLLECTIONS` | every box | none (at least one when on) | What replicates. A follower names the same collections as the primary. |
| `DBBASIC_REPLICATION_SEGMENT_BYTES` | primary | 8388608 | Size at which a journal segment is sealed. At least 1024. |
| `DBBASIC_REPLICATION_JOURNAL_MAX_BYTES` | primary | 268435456 | Journal size kept before the oldest whole segments are pruned. At least 1024 and at least twice the segment size. A follower that falls behind the oldest kept entry reseeds. |
| `DBBASIC_REPLICATION_PRUNE_INTERVAL_SECONDS` | primary | 60 | How often the daemon prunes. 1 to 86400. |
| `DBBASIC_REPLICATION_FSYNC` | primary | off | fsync each journal entry before its data is written, so a power cut cannot leave the data ahead of the journal. Costs one fsync per journalled write. |
| `DBBASIC_REPLICATION_KEY_FAILURE_LIMIT` | primary | 20 | Failed `drk_` attempts per client address before further failures are answered `429`. |
| `DBBASIC_REPLICATION_KEY_FAILURE_WINDOW_SECONDS` | primary | 900 | The window those failures are counted in. |
| `DBBASIC_FOLLOWER_OF` | follower | unset | The primary's base URL. Setting it makes the box a follower. `https://` unless `DBBASIC_REPLICATION_ALLOW_HTTP=true`; no user name, query or fragment. |
| `DBBASIC_FOLLOWER_KEY_FILE` | follower | unset | Absolute path of a file holding the replication key the primary issued, and nothing else. Must be a regular file owned by the server's user, mode `0600`. Read again on every pull. |
| `DBBASIC_FOLLOWER_REPLACE_LOCAL_DATA` | follower | unset | `1` lets the first reseed replace rows the box already holds in a followed collection. Unset, such a box is not made a follower. |
| `DBBASIC_FOLLOWER_TOKEN_STALE_SECONDS` | follower | 900 | How long after its last good pull a follower of `@device_tokens` still lets device tokens authenticate. A value that is not a whole number of at least 1 is read as the default. |
| `DBBASIC_REPLICATION_DIGEST_INTERVAL_SECONDS` | follower | 300 | How often the follower's daemon compares digests (minimum 1). |
| `DBBASIC_REPLICATION_ALLOW_HTTP` | every box | off | Allow `http://` for `DBBASIC_FOLLOWER_OF`, the peers, and the URLs given to `fence` and `rejoin`. For a network you trust: the key goes with every request. The CLI reads it from its own environment, so set it there too. |
| `DBBASIC_REPLICATION_PEERS` | primary | unset | Comma-separated base URLs of the other boxes, for the peer probe. |
| `DBBASIC_REPLICATION_PEER_KEY_FILE` | primary | unset (required when peers are set) | Absolute path of an owner-only file holding a replication key the peers issued. |
| `DBBASIC_REPLICATION_NO_PEERS_OK` | primary | off | `true` quiets the warning a primary with followers and no peers gives. For a box you fence by hand. |
| `DBBASIC_REPLICATION_PROBE_SECONDS` | primary | 15 | Seconds between the daemon's probes of the peers (minimum 1). |

## Replication keys (`drk_`)

A follower authenticates with a replication key, `Authorization: Bearer
drk_<32 characters>`. A key reads only, only on the four `/replication/`
routes, and only the collections it names; presented anywhere else it is `401`
`replication_key_invalid`. The full rules are in
[http-api-contract.md](http-api-contract.md#replication-keys). The box stores
only a SHA-256 of the key, in `identity/replication_keys.tsv`. **Keys are
per box and do not replicate**, so a new primary holds none of the old one's
keys (see [Promotion](#promoting-a-follower-the-runbook)).

**Issue** (admin token; the key is shown once):

```
curl -s -X POST -H "Authorization: Token $ADMIN_TOKEN" -H "Content-Type: application/json" \
     https://primary.example/admin/replication/keys \
     -d '{"name": "second-box", "collections": ["orders", "customers", "@device_tokens"]}'
```

The answer (`201`) carries `key_id` (`rk_...`) and `key` (`drk_...`). Name every
collection the follower follows; the key may also name `@device_tokens`. If a
name is not in `DBBASIC_REPLICATION_COLLECTIONS` the answer adds
`"not_replicated": [...]`: the key reads nothing of those until the setting
names them.

**Store it on the follower** without putting it on a command line or in
shell history, owner-only, owned by the user the server runs as:

```
( umask 077; cat > /path/to/follower.key )     # paste the key, end with Ctrl-D
```

**List:** `GET /admin/replication/keys` (every key, revoked ones too, never the
key itself; `last_used_at` updates at most hourly).

**Rotate:** issue a new key, write it to the follower's key file (write a
temporary file and rename it over the old one), then revoke the old key. The
follower reads the file on every pull, so no restart is needed.

**Revoke:** `DELETE /admin/replication/keys/<key_id>`. The key is `401` on its
next request. Its follower goes `unauthorized`, keeps its data and tries again
once a minute. Revoke a key whenever a follower box is retired or its disk is
lost.

## Setting up a follower

(For two boxes in Docker Compose, with every command, see
[docker-deployment.md](docker-deployment.md#replication-two-boxes).)

1. **Install the same packages and schemas as the primary.** Schemas do not
   replicate. Each pull compares the primary's schema fingerprint for every
   followed collection with the follower's own; a difference stops the pull as
   `schema_mismatch` before any row is stored. Do this **before the follower's
   daemon first starts**: if it started first, it stops as `schema_mismatch`
   (its `last_error` names the collection), and after you install the schemas
   you must ask for a reseed ([Monitoring](#monitoring)).
2. **Make sure the followed collections are empty** (and the device-token
   store, if you follow `@device_tokens`). The first pull replaces them. A box
   that already holds rows is not made a follower: its pull ends
   `misconfigured` naming the collections and writes a
   `follower_refused_local_data` row to the `replication` ops log. Move the
   data away, or set `DBBASIC_FOLLOWER_REPLACE_LOCAL_DATA=1` to let it be
   replaced.
3. **Issue a key on the primary** and store it on the follower (above).
4. **Set the environment** on the follower's server and daemon: the same
   `DBBASIC_ENABLE_REPLICATION` and `DBBASIC_REPLICATION_COLLECTIONS`, plus
   `DBBASIC_FOLLOWER_OF=https://primary.example` and
   `DBBASIC_FOLLOWER_KEY_FILE=/path/to/follower.key`.
5. **Start the server and the daemon.** The daemon does the pulling: a
   follower with no daemon never copies anything, and its server says so at
   start (`Reactions NOT RUNNING (daemon_not_running)`). On a follower the
   daemon runs only its heartbeat, the pull, the digest pass and the
   rate-limit cleanup: no scheduled task, handler, email, rollup, retention,
   compaction or backup, because those already ran on the primary and their
   results arrive with the copy. Its banner and `GET /daemon/status` say
   `follower: reactions off`.
6. **Check it.** `GET /admin/replication` on the follower should show
   `"role": "follower"`, `"state": "ok"`, `lag_entries` 0 and a `seq` equal to
   `primary_head_seq`. Compare fingerprints of both boxes with the admin token
   (the digest route answers on either box):

   ```
   curl -s -H "Authorization: Token $ADMIN_TOKEN" https://primary.example/replication/digest
   curl -s -H "Authorization: Token $ADMIN_TOKEN" https://follower.example/replication/digest
   ```

   Compare each collection's `count` and `hash`; they must be equal when both
   boxes have caught up. (A follower's own `seq` in this answer is not the
   primary's, and a follower's `epoch` here can lag behind the one
   `/admin/replication` shows after a rejoin; do not compare those.) The
   follower's daemon makes the same comparison on its own every
   `DBBASIC_REPLICATION_DIGEST_INTERVAL_SECONDS` and stops on a difference.

To test a write, you need the collection's required fields:
`GET /admin/schemas/<collection>` lists its fields and which are required (an
order needs a `number` and a `customer_name`, for example). To find the
collection names to replicate, `GET /admin/schemas` lists every installed
schema.

A follower is read-only for what it follows; collections it does not follow
take writes as usual. A device token still authenticates on a follower of
`@device_tokens`, but see [Device tokens](#device-tokens-and-replication).

## Monitoring

Read `GET /admin/replication` (admin only). On a follower:

| Field | What to watch |
|---|---|
| `state` | `ok` is the only healthy value. See the list of states in [Running a follower](http-api-contract.md#running-a-follower). `diverged` and `schema_mismatch` need a person; `unauthorized` means the key was revoked or is wrong; `unreachable` and `not_primary` retry with backoff; `misconfigured` is yours to fix. |
| `lag_entries` | The primary's head at the last good pull, minus this box's position. |
| `lag_seconds` | `0` when the last pull caught up and the state is `ok`; otherwise the seconds since the last pull that did. It keeps growing while the primary cannot be reached. |
| `seconds_since_last_ok` | How old the last good pull is. Alert on this rather than on `lag_entries` alone. |
| `divergence` / `schema_mismatch` | Set while the pull is stopped: the entry, collection, row id and both revs. |
| `last_digest` | What the last digest pass compared, skipped, or found different. |

`GET /admin/ops` carries the same object under `replication` on a follower.
Events are in the ops log: `GET /admin/ops?kind=replication`.

**Divergence** means the follower's copy no longer matches the primary's: a
row edited by hand on the follower, a damaged disk, or an entry that did not
fit. The follower stops, **overwrites nothing**, and records what differs. Look
at the row on both boxes. When you know which is right, ask for a reseed, which
replaces the followed collections with the primary's copy at the next pull. There
is no command-line subcommand for it; run it on the follower with the
follower's environment set (inside the container for a Docker box):

```
python -c "import object_replication; object_replication.request_reseed('<data dir>')"
```

If a pull or digest pass is running it raises `FollowerBusyError`: ask again.
The divergence stays in the ops log.

**Attention items.** These appear for admins in the `app-nav` package's
attention list (they need its `attention_counts` collection; without it
nothing is written, and the ops log and `/admin/replication` are the only
signs):

| Item id | Raised when | Cleared when |
|---|---|---|
| `replication_follower` (urgent) | a follower's pull is stopped (`diverged` or `schema_mismatch`) | the pull is `ok` again |
| `replication_row_reactions_held` (urgent) | a promoted box is holding mail, connectors and timed transitions | you release them, or the box is fenced or rejoins |
| `replication_fenced` | this box is fenced | it rejoins |
| `replication_no_peers` (urgent) | a primary has followers (active replication keys) and no `DBBASIC_REPLICATION_PEERS`; or its probe cannot run or has stopped; or a newer primary holds its writes (`newer_primary_seen`) | peers are set and the probe works, the keys are revoked, `DBBASIC_REPLICATION_NO_PEERS_OK=true`, or the hold ends (fenced, or `confirm-primary`) |
| `replication_split_primary` ("Replication: two primaries") | a probe found a peer that is primary of the **same** epoch | a probe no longer finds it |

**`split_primary`.** If two boxes are both primary of the same epoch, neither
is fenced (nothing can say which is right). `GET /admin/replication` shows
`split_primary` (not `null`), the ops log has a `split_primary` event, and the
attention item is raised. Stop one of them, then fence it by hand and rejoin it
([below](#fencing)).

**The peer probe** (a primary's second line of defence) is shown on a primary
and on a fenced box, by `GET /admin/replication` and by `python -m
object_replication status`, as a `probe` block:

| Field | Meaning |
|---|---|
| `configured` | `DBBASIC_REPLICATION_PEERS` is set (`false`: nothing can fence this box) |
| `peers`, `interval_seconds` | who it asks and how often |
| `last_run_at` | when the last probe ran (in the daemon); `null` when none has |
| `last_result` | the worst of the peers' outcomes: `fenced`, `newer_primary` (writes held, below), `key_unreadable`, `auth_refused` (`401` or `403`), `unreachable`, `refused` (an answer that is not a status), `split_primary` (a primary of the same epoch) or `answered` (every peer gave its status); `null` before the first probe |
| `last_peers` | what each peer said: an `outcome` (one of the values above), its `role` and `epoch` when known, and a `detail` |
| `problem` | when the probe cannot do its job: the peer and what failed. It also says when the probe has **stopped**: no record newer than three probe intervals (or none at all once the daemon has had that long), or one that cannot be read. The text ends "is the daemon running?" |

A healthy primary with peers shows `last_result: "answered"` and a recent
`last_run_at`. Anything else in `last_result` means this box would **not** be
fenced by its peer today; a `problem` that ends "is the daemon running?" means
the daemon, which runs the probe, is not (start it, or `docker compose up -d`
its service).

**A newer primary that cannot fence this box holds its writes
(`newer_primary_seen`).** When a configured peer answers, over the URL you
configured and with this box's key, that it is the primary of a **higher** epoch,
but cannot fence this box (it gave no `epoch_started_after_seq`, or its fence was
refused), that is certain evidence of a second primary, and it is the one probe
outcome that fails closed. `state.json` records `newer_primary_seen` and then:

- every journalled write (a write to a replicated collection) is refused with
  `409`, `"code": "newer_primary_seen"`, naming the peer and its `epoch`;
  writes to collections that are not replicated are still taken;
- reactions stop;
- nothing else may move the box's epoch or its replicated data: a restore (the
  route answers `409 newer_primary_seen`; the CLI refuses before it changes a
  file), an epoch marker, and `leave` are refused;
- an urgent attention item (`replication_no_peers`) and the banner say why.

It ends in one of two ways, and **you** choose (see runbook step 6, below): the
box is fenced (by hand, or by a later probe that can fence it), or a person who
knows this box is the primary runs `confirm-primary`. An unreachable peer, a
refused key, or a peer at the same or a lower epoch never hold writes. A primary that has followers (active replication keys)
but no peers shows `no_peers_warning`, a banner at every start, and the urgent
attention item `replication_no_peers`; it still takes writes, because a restart
after a promotion looks the same as a healthy restart. A box you fence by hand
on purpose sets `DBBASIC_REPLICATION_NO_PEERS_OK=true` to quiet that warning
(it does not silence a probe that is configured but cannot run).

**On the primary** `/admin/replication` shows `head_seq`, `oldest_seq`,
`journal_bytes` and `split_primary`. A journal that keeps growing past
`DBBASIC_REPLICATION_JOURNAL_MAX_BYTES` means the prune could not settle an
old segment; the daemon's ops events (`journal_pruned`) say what it deleted.

## The command-line tool

Every act below is `python -m object_replication <command> --base-dir <data
dir>`, where the data directory is `DBBASIC_DATA_DIR` (`/data/state` in the
Docker image). It works with the box's server down. In a container, run it
inside the container as the server's user (see
[docker-deployment.md](docker-deployment.md#replication-two-boxes)). Run
`python -m object_replication --help`, and `<command> --help`, for the flags;
what follows is what this page was written against.

| Command | Flags | What it does |
|---|---|---|
| `status` | `--base-dir` | Prints what `replication/state.json` and `follower.json` say, as JSON. The only command that explains an unreadable `state.json`. |
| `promote` | `--base-dir`, `--expected-epoch N`, `--primary-is-stopped`, `--force` | Makes this follower the primary of the next epoch. |
| `fence` | `--base-dir`, `--epoch`, `--primary`, `--started-after-seq`, `--chain` (optional), `--floors` (required) | Fences this old primary by hand. |
| `rejoin` | `--base-dir`, `--primary`, `--force` | Makes this fenced box (or a follower) follow the new primary. |
| `release-reactions` | `--base-dir`, `--set-aside-checked` | Starts mail, connectors and timed transitions on a promoted box. |
| `confirm-primary` | `--base-dir`, `--yes` | Drops the `newer_primary_seen` hold on a box that you know is the primary. Prints `writes resume` (or `nothing was held`). |
| `leave` | `--base-dir`, `--yes` | Leaves replication: makes this box a standalone primary. |

`promote`, `fence` and `rejoin` are also routes (`POST /admin/replication/promote`,
`/fence`, `/rejoin`, admin token, same-origin only). **`release-reactions`,
`confirm-primary`, `status`, `leave` and the reseed have no route**: they are CLI (or, for the
reseed, Python) only.

Exit codes: `0` done; `2` refused (the reason is printed to stderr); `1` for
`leave` or `confirm-primary` without `--yes`, and `release-reactions` without
`--set-aside-checked`.

## Promoting a follower: the runbook

Read it through once before you need it. Steps 1 to 9 are the ones to do when
the primary is lost; each says what you should see. **Step 6 is the dangerous
one.**

**Before you start, know what you are doing.** Promotion is for a primary that
is gone: crashed, burnt, unreachable and staying that way. If the primary is
merely slow, wait. If the *network between the boxes* is down but the primary
is up and serving clients, **do not promote**: you would have two primaries.

1. **Stop the old primary, or cut it off from every client.** Stop its server
   and daemon, or block it at the proxy or firewall. The promote command asks
   you to confirm this and cannot check it. Keep it down: a service manager
   that restarts it (a Docker `restart: unless-stopped` after a host reboot, a
   systemd unit) would bring it back as a live primary. Disable that, or go
   straight to step 6 on the old box's disk.

2. **Read the follower's epoch and state.**

   ```
   python -m object_replication status --base-dir /data/state
   ```

   Output is JSON. Look at `state.role` (`follower`), `follower.epoch` and
   `follower.state`. **Use `follower.epoch`** for `--expected-epoch` (it is the
   `epoch` that `GET /admin/replication` shows): on a box that was rejoined
   earlier, `state.epoch` and the `epoch` of `/replication/status` can still
   show the older epoch it was fenced in. A follower is promoted without
   `--force` only when `follower.state` is `ok`, `unreachable` or
   `unauthorized` (`unreachable` is the normal one when the primary has just
   died). `GET /admin/replication` on the follower shows the same, with lag.

3. **Promote.** Promotion needs the follower's *pull* to be still, not its
   server: the command takes the pull lock, waiting up to 30 seconds for a pull
   under way to finish, and does not look at the server at all. The server of a
   promoted follower goes on refusing writes until it is restarted without
   `DBBASIC_FOLLOWER_OF`, so the cleanest order is: **stop the follower's
   server and daemon, promote (the command works with the server down), then
   start them with the new environment (step 4)**. In Docker that is the `run`
   form in [docker-deployment.md](docker-deployment.md#replication-two-boxes).

   ```
   python -m object_replication promote --base-dir /data/state \
       --expected-epoch 1 --primary-is-stopped
   ```

   `--expected-epoch` is the epoch from step 2: a guard against promoting the
   wrong box or acting on stale information. On success it prints:

   ```
   promoted: primary of epoch 2, continuing after entry 3 (chain 26273abac6f9...). Next:
     1. unset DBBASIC_FOLLOWER_OF (and DBBASIC_FOLLOWER_KEY_FILE) for this box's server and daemon
     2. restart its server and daemon: they take writes and run reactions from then on
     3. point the public name at this box
     4. mail, connectors and timed transitions stay held: ...
     5. if the old primary comes back, it is fenced by its peer probe (or run `python -m object_replication fence` there); then rejoin it as a follower of this box
   ```

   (The chain is a 64-hex-character hash; the epoch and entry numbers are
   yours.) Write down the epoch, the entry number and the chain: you will need
   them to fence by hand. The same answer comes from
   `POST /admin/replication/promote` with `{"expected_epoch": 1,
   "primary_is_stopped": true}`.

   If the clock of the old primary ran ahead of this box's, a first line is
   added saying that handlers and notifications for changes made here in that
   many seconds will not run (see [Limits](#limits)).

   From this moment the box takes no writes until step 4, and runs nothing. A
   crash part way leaves it that way; run `promote` again to finish.

4. **Unset `DBBASIC_FOLLOWER_OF` and `DBBASIC_FOLLOWER_KEY_FILE`** for the
   box's server and daemon, and **restart both**. (In Docker a restart is not
   enough: the container keeps the environment it was created with. Edit the
   compose file and recreate the services, `docker compose up -d
   --force-recreate <server> <daemon>`.) Until you do, the server
   refuses to start naming the conflict (the environment still says follower,
   `state.json` says primary). After the restart:

   ```
   curl -s -H "Authorization: Token $ADMIN_TOKEN" https://new-primary.example/replication/status
   ```

   should show `"role": "primary"`, the new `epoch`, `epoch_started_after_seq`,
   an `epoch_chain` that matches what `promote` printed, and `epoch_floors`
   (usually `{}`). Keep this output: it is what the old primary is fenced with.

5. **Point clients at it** (the public name, the proxy). A write now succeeds
   here.

6. **Fence the old primary before it can start again.**

   > **WARNING: do not start the old primary again with its original
   > environment.** A box that was the primary comes back as a **live primary
   > at the old epoch, taking writes beside the new one**, unless something
   > tells it otherwise. Nothing on the old box knows it was replaced: it only
   > finds out when it is fenced. Those writes are not merged, they end up in
   > its set-aside, and clients that still reach it will believe they were
   > saved. Do it in this order, **while the old box is still off the network
   > or stopped**:

   a. Fence it by hand, offline (the command works with the box's server and
      daemon stopped), with the values you saved from step 4:

      ```
      python -m object_replication fence --base-dir /data/state \
          --epoch 2 --primary https://new-primary.example \
          --started-after-seq 3 --chain 26273abac6f9... --floors '{}'
      ```

      Expected output: `fenced by https://new-primary.example (epoch 2); set
      aside N entr(y/ies) in set-aside/epoch-1-<first>-<last>.jsonl`. (With
      nothing unreplicated, `N` is 0 and the file is `None`.) If the old box
      is gone for good, skip this step.
   b. **Prove it**, still offline:

      ```
      python -m object_replication status --base-dir /data/state
      ```

      The `state` must say `"role": "fenced"`, with `fenced_by` naming the new
      primary and `set_aside.exact` `true`.
   c. Give it the peer settings too ([Fencing](#fencing)). This is a second line
      of defence only. **The offline fence you proved in (b) is the protection.**
      The probe fences a box only when the peer answers and the key file is
      readable; a probe that cannot reach the peer, or cannot read its key
      file, changes nothing and the box stays a live primary. See
      [Monitoring](#monitoring) for how to read the `probe` block and tell
      whether it has run.
   d. Only now start its server and daemon, and **confirm**:

      ```
      curl -s -H "Authorization: Token $ADMIN_TOKEN" https://old-primary.example/admin/replication
      ```

      shows `"role": "fenced"` and a `fenced_by` naming the new primary, and a
      write to it is refused with `409` and `"code": "not_primary"`. If it shows
      `"role": "primary"`, stop it again at once.

   **If the box starts as a primary and shows `newer_primary_seen`** (a banner,
   `GET /admin/replication`, a `409` with `"code": "newer_primary_seen"` on a
   write, and the `replication_no_peers` attention item), the probe found the
   peer answering as the primary of a higher epoch and could not fence the box.
   Its replicated writes are held. Do this, in order:

   1. **Do not run `confirm-primary` yet.** Find out which box is right: read
      the peer's `GET /replication/status` (its `role`, `epoch` and
      `epoch_started_after_seq`).
   2. **If the peer is the real primary** (the normal case after a promotion):
      fence this box by hand with that status (step 6a), then prove it (6b).
      The hold ends because the box is fenced. Then rejoin it ([Rejoin](#rejoin)).
   3. **Only if this box is the real primary** and the peer is wrong (a
      misconfigured `DBBASIC_REPLICATION_PEERS`, the wrong URL, a box that was
      itself promoted by mistake): run
      `python -m object_replication confirm-primary --base-dir /data/state --yes`.
      It prints `writes resume`. **This lasts only until the next probe while the
      peer still answers as a newer primary.** The lasting fix is to remove or
      correct that peer in `DBBASIC_REPLICATION_PEERS`, or to fence this box if
      the peer is right.

   **If `GET /admin/replication` shows a probe `problem` ending "is the daemon
   running?"**, the probe has stopped, so nothing is watching for a newer
   primary. Start the daemon.

7. **Release the held reactions** when you have checked them (below). Until
   then queued mail is not sent; `GET /admin/replication` shows
   `"row_reactions": "held"` and there is an urgent attention item.

8. **Issue replication keys on the new primary** for every box that will follow
   it. Keys do not replicate: the old primary's keys are on the old primary.

9. **Rejoin the old primary**, and re-enter what it set aside
   ([What was set aside](#what-was-set-aside-and-what-to-do-with-it),
   [Rejoin](#rejoin)). Any *other* follower is repointed with `rejoin` too.

### What promotion does for you

- **A write is promoted whole or not at all.** One write can be several
  entries (a device-token rotation, a multi-row seed or import, a prune in
  chunks). A follower that lost its primary part way through one undoes the
  part it stored when promoted, so the new epoch starts before that write and
  the old primary sets the whole write aside. It keeps what it needs for this
  in `replication/open-batch.jsonl` while the write is open.
- **Reactions are at most once.** The change-dispatch and notification cursors
  are set past every change the box copied, and scheduled tasks are moved on
  from now (an overdue one-time task is paused, not run), so nothing the old
  primary already ran runs again. A change the old primary wrote but never
  dispatched before it died is not dispatched on the new one either.
- **It refuses what it cannot do safely**, in the next section.

### Why a promotion is refused

Refusals print `promote refused: <reason>` (exit 2) and change nothing. Over
HTTP they are `409` with a `code`.

| `code` | Meaning | What to do |
|---|---|---|
| `confirmation_required` | no `--primary-is-stopped` | Stop or cut off the old primary, then say so. |
| `not_follower` | the box is not a follower (a primary, or fenced) | You are on the wrong box. |
| `epoch_differs` | `--expected-epoch` is not this follower's epoch | Read the epoch again from `status`. |
| `no_position` | no complete copy: no position, or a reseed is under way (even with `--force`) | Wait for the reseed, or promote a different follower. |
| `primary_elsewhere` | the follower's primary says it was replaced (state `not_primary`): another box was most likely promoted already, and promoting this one too would make two primaries of one epoch | Rejoin this box to the new primary. `--force` only if you know no other box was promoted. |
| `not_promotable` | the follower's state is not `ok`, `unreachable` or `unauthorized` (for example `diverged`, `schema_mismatch`, `rejected`, `local_error`, `misconfigured`): its copy may not be the primary's | Look first. `--force` promotes anyway. |
| `pending_entry` | the entry the follower was storing when it stopped cannot be checked | Look first; `--force` promotes anyway. |
| `split_batch` | a write the follower stored only part of could not be undone (its row changed since, or the machine crashed before the note was synced) | Look first. `--force` keeps the part stored; the old primary's set-aside then says the batch was split. |
| `busy` | a pull is running and did not finish in 30 seconds | Stop the daemon, try again. |
| `replication_state` | `state.json` is damaged or unusable | See [An unreadable state.json](#an-unreadable-statejson). |

`--force` is for after you have looked. Its help text says "a follower that is
diverged"; it covers every refusal marked above, not only divergence.

## Fencing

An old primary that comes back with no one telling it is a second primary.
It is **fenced** in either of two ways. Both end in the same state.

**By the peer probe (a second line of defence: it works only when the peer
answers).** Give the old primary the URL of the new one
and a key the new one issued:

```
DBBASIC_REPLICATION_PEERS=https://new-primary.example
DBBASIC_REPLICATION_PEER_KEY_FILE=/data/state/peer.key
DBBASIC_REPLICATION_PROBE_SECONDS=15
DBBASIC_REPLICATION_ALLOW_HTTP=true      # only if a peer URL is http://
```

The key file is owner-only and owned by the user the server runs as, like the
follower's:

```
( umask 077; cat > /data/state/peer.key )     # paste the peer's key, Ctrl-D
```

A primary with these asks each peer's `GET /replication/status`, once at start
(before it serves its first request) and then from its daemon every
`DBBASIC_REPLICATION_PROBE_SECONDS`. A peer that answers that it is the primary
of a **higher** epoch fences this box. A peer that cannot be reached changes
nothing (this is the partition case, and the reason promotion is a person's
act). A peer that is a primary of the **same** epoch is reported as
`split_primary`, never fenced. A request that merely *mentions* a higher epoch
never fences a box by itself; it only asks for a probe. The probe's key must be
one the *peer* issued, so prepare it while everything is healthy: on the
follower, issue a key that names every replicated collection (a key that can
read nothing gets a status without the fence's details), store it on the
primary as `DBBASIC_REPLICATION_PEER_KEY_FILE`, and name the follower's URL in
the primary's `DBBASIC_REPLICATION_PEERS`. A follower can issue keys; its own
peers setting does nothing until it is promoted. After a promotion, do the same
the other way round for the next failover.

**By hand**, when the old primary cannot reach the new one. Take the values
from the new primary's `GET /replication/status` (step 4 above):

```
python -m object_replication fence --base-dir /data/state \
    --epoch 2 --primary https://new-primary.example \
    --started-after-seq 3 --chain 26273abac6f9... --floors '{}'
```

`--floors` is required (`'{}'` when the status shows none). On success:

```
fenced by https://new-primary.example (epoch 2); set aside 3 entr(y/ies) in set-aside/epoch-1-4-6.jsonl
```

and, when the copy is not exact, `; NOT EXACT: <problems>`. Running it again is
harmless (it prints the same). Over HTTP: `POST /admin/replication/fence` with
`epoch`, `primary`, `started_after_seq`, `chain` and `floors`.

A fenced box:

- answers every write to a replicated collection with `409`, `"code":
  "not_primary"`, naming the new primary;
- accepts no device token and runs no reaction (a daemon sending mail stops at
  the next message);
- still starts, read-only, so clients are told where to go; refuses package
  installs;
- shows `"role": "fenced"`, `fenced_by` and `set_aside` on
  `GET /admin/replication`, and raises the `replication_fenced` attention item.

### Floors: confirmed and unconfirmed

After a reseed, a follower's snapshot of a collection can already hold entries
past the follower's position. If that follower is promoted, the new primary
reports `epoch_floors` (`{collection: seq}`) in `GET /replication/status`. The
old primary keeps the entries the new one already holds **apart** from its
set-aside (`held_by_new_primary` counts them, `held_file` names the file).
Nothing is dropped.

Whether the set-aside may then call itself `exact` depends on whether the
floors are the new primary's own:

- **Confirmed:** the probe read them from the new primary's status, or you
  typed them and the fence could ask the new primary (it is one of
  `DBBASIC_REPLICATION_PEERS` and answered) and they matched. `fenced_by` then
  has `floors_confirmed: true`.
- **Unconfirmed:** typed by hand and the new primary could not be asked. The
  held file is still written, but the set-aside is **not exact**, and `rejoin`
  waits for you.
- **Wrong:** typed by hand, the new primary is a configured peer that answers,
  and the floors differ from its status: the fence is refused,
  `floors_differ`, before anything changes. Copy them from the status.
- **Ignored:** a floor above the old primary's last write, or for a collection
  with no entry in its tail, is not used (the first makes the set-aside not
  exact; the second leaves nothing out and is harmless). A new primary whose
  status shows malformed floors still fences the old box, without floors (not
  exact), and logs `peer_floors_malformed`.

## What was set aside, and what to do with it

Open `GET /admin/replication` on the fenced box (or `state.json` through
`status`). The `set_aside` object says:

| Field | Meaning |
|---|---|
| `count`, `first_seq`, `last_seq`, `seqs` | The entries set aside. |
| `file` | Relative to `replication/`, e.g. `set-aside/epoch-1-4-6.jsonl`. One JSON journal entry per line, exactly as written. |
| `streams` | How many entries per collection. |
| `exact` | See [Concepts](#concepts). `true` means exactly the tail, no more, no less. |
| `problems` | When not exact, why (for example: the new primary's starting entry is no longer in this journal, no `chain` was given, the new primary started inside one write, or entries were pruned before the fence). |
| `held_by_new_primary`, `held_file` | Entries kept apart because the new primary already holds them. |
| `device_token_revocations` | Names of device tokens revoked in the tail. **Those tokens still work on the new primary** until you revoke them there. |

Nothing re-enters automatically. Each line's `body` has the row's `before` and
`after`: re-submit what is still wanted **through the new primary's normal write
API**, by hand or by script. Entries for `@device_tokens` are hashes, never raw
tokens; re-issue or revoke on the new primary.

**If the set-aside is not exact**, read `problems`, compare `held_file` and the
set-aside with the new primary's rows, and decide. A `rejoin` refuses it
(`set_aside_not_exact`) unless you pass `--force` ([Rejoin](#rejoin)).

## Releasing the held reactions

A promoted box holds back mail, connectors and timed transitions. They act on a
row's *state* (`queued` mail is sent), and a `sent` mark the old primary wrote
may be in its unreplicated tail: sent once there, it would go out twice here.

1. Compare the queued mail on the new primary with the old primary's mail log or
   its set-aside (rows of the mail collection with a `sent` mark).
2. Mark what was already sent.
3. Release:

   ```
   python -m object_replication release-reactions --base-dir /data/state --set-aside-checked
   ```

   Prints `row reactions running on epoch 2`. It only rewrites `state.json`, so
   it works with the server up or down; the daemon asks before each pass whether
   the box may still react, so it takes effect without a restart. Without `--set-aside-checked` it
   prints why you must look first and exits 1. It is refused on a box that is
   not a promoted primary (`only a promoted primary holds its row reactions`).
   Releasing twice is harmless. The attention item goes.

The daemon's start-up banner line `Reactions: NOT ALL RUNNING` is not about
this hold and is not changed by releasing it. It is printed once at start and
lists, on the lines under it, what cannot run on the box (typically
`handlers_inert`: packages declare event handlers and neither
`DBBASIC_ENABLE_EVENT_HANDLERS` nor `DBBASIC_ENABLE_CHANGE_DISPATCH` is set).
The banner does not know about held row reactions; `GET /admin/replication`
(`row_reactions`) and the attention item are what show the hold.

If the old primary is gone for good and you cannot compare, you may release
anyway; the risk is a message sent twice, and only for mail the old primary had
handed over just before it died.

## Rejoin

Rejoining makes the fenced old primary (or any other follower) follow the new
primary.

1. Read the set-aside and act on it ([above](#what-was-set-aside-and-what-to-do-with-it)).
2. On the new primary, issue a replication key for this box.
3. On this box, with its server and daemon stopped:

   ```
   python -m object_replication rejoin --base-dir /data/state --primary https://new-primary.example
   ```

   Prints `rejoined: a follower of https://new-primary.example. Next:` and
   steps. The box's old journal is moved to `replication/retired/`, never
   deleted. The set-aside file stays. Over HTTP: `POST
   /admin/replication/rejoin` with `{"primary": "..."}` (`202`).
   Both the server **and** the daemon of this box must be stopped (the command
   refuses with `busy` while a pull runs). `DBBASIC_REPLICATION_ALLOW_HTTP=true`
   must be in the environment of the command too when the new primary's URL is
   `http://`. In Docker, run it in a throwaway container on the box's volumes:
   `docker compose run --rm --no-deps -T -u dbbasic --entrypoint python
   <service> -m object_replication rejoin --base-dir /data/state --primary
   <url>` (the service's environment, ALLOW_HTTP included, applies). Store the
   key from step 2 in the box's key file the same way as for a first follower,
   for example `/data/state/follower.key`.
4. Set `DBBASIC_FOLLOWER_OF` to the new primary and `DBBASIC_FOLLOWER_KEY_FILE`
   to the new key; remove `DBBASIC_REPLICATION_PEERS` and
   `DBBASIC_REPLICATION_PEER_KEY_FILE` (only a primary probes); start the server and daemon. **A rejoined box
   does not pull, and refuses to start, until its settings name the primary it
   was rejoined to.** Its first pull is answered `410` and **reseeds every
   followed collection**: it replaces its rows with the new primary's. This is
   why you read the set-aside first.

**`DBBASIC_FOLLOWER_REPLACE_LOCAL_DATA` is not needed to rejoin.** That setting
lets a box that has never been a follower replace rows it already holds. A box
that was rejoined has `follower` in its `state.json` already (`rejoin` wrote it),
so its first pull replaces its rows without it; the set-aside and, when it was
not exact, the `retired/data-epoch-...` copy are what keep your only copy of
anything.

**Another follower** of the old primary is moved the same way: `rejoin` with the
new URL, the new key, restart. Anything it took from the old primary after the
fork does not survive its reseed.

**When `--force` is needed, and what it costs.** `rejoin` refuses a set-aside
that is not exact (`set_aside_not_exact`): some of the box's writes may be in no
set-aside (pruned entries, a fork before the start), and their only copy is the
rows the reseed will replace. With `--force`, before anything is replaced, it
copies every replicated collection's files and the device-token store to
`replication/retired/data-epoch-<E>-<time>/` and tells you so. The cost is disk
space and the work of comparing that copy with the new primary by hand. Look
first.

`leave` is **not** a way to rejoin, and refuses a fenced box: it would make it a
primary again beside the one that replaced it.

## Device tokens and replication

See [device-tokens.md](device-tokens.md#tokens-across-promotion). In short:
name `@device_tokens` in `DBBASIC_REPLICATION_COLLECTIONS` and issues and
revokes replicate; a follower never trusts a stale copy, answering `503` until
a good pull (limit: `DBBASIC_FOLLOWER_TOKEN_STALE_SECONDS`); a revocation in an
old primary's set-aside is named so you can repeat it.

## Leaving replication

To turn a follower (or a promoted box) into a plain standalone box on purpose:

1. Stop its server **and daemon** (it is refused while the daemon's heartbeat is
   under 60 seconds old, or while a pull or digest pass holds the box's pull
   lock; a server is not detected).
2. ```
   python -m object_replication leave --base-dir /data/state --yes
   ```
   Without `--yes` it only says what it would do and exits 1. It rewrites
   `state.json` to a primary that follows no one, starts a new epoch, and writes
   a `left_replication` row to the ops log. It prints
   `left replication: was <role>, now a primary in epoch N. Unset
   DBBASIC_FOLLOWER_OF before starting it.`
3. Unset `DBBASIC_FOLLOWER_OF` and `DBBASIC_FOLLOWER_KEY_FILE`, then start it.

Switching replication *off* on a follower without doing this does not make it a
primary: it refuses to start, since it would take writes to collections it only
copies and rerun every reaction. A fenced box cannot `leave`.

## Failure cases

| What you see | Why, and what to do |
|---|---|
| Server or daemon refuses to start saying a promotion or a rejoin "did not finish" | The act stopped part way (a crash). Run the same `promote` (or `rejoin`) again: it finishes. |
| Server or daemon refuses to start naming `state.json` and `DBBASIC_FOLLOWER_OF` | `state.json` decides the role; the environment must agree with it. A promoted box still configured as a follower, a follower with no `DBBASIC_FOLLOWER_OF`, a rejoined box configured for another primary: change the environment as the message says. The environment never overrides the state file. |
| The same refusal the other way round: no `DBBASIC_FOLLOWER_OF`, but `state.json` says follower or fenced | Same rule (the code calls this a role conflict). Do not edit `state.json` to silence it: set `DBBASIC_FOLLOWER_OF` again, or run `leave` (a follower) or `rejoin` (a fenced box). |
| `promote` refused `split_batch` | See the refusal table. |
| `promote` refused `primary_elsewhere` | Another box was most likely promoted already. Rejoin this one to it. |
| `fence` refused `floors_differ` | Copy `epoch_floors` from the new primary's `/replication/status`. |
| `rejoin` refused `set_aside_not_exact` | Read `set_aside.problems`; compare; `--force` if you accept the cost above. |
| `rejoin` refused `not_fenced` | The box is not fenced and not a follower to repoint: a primary is fenced first (by the new primary's epoch), then rejoins. |
| `busy` from `rejoin` | A pull runs on this box; stop the daemon. |
| Follower `state` is `unauthorized` | The key was revoked or is wrong. Issue a new one and write it to the key file. |
| Follower `state` is `misconfigured` | The key file cannot be used (not a regular file, wrong owner, not mode `0600`, not a `drk_` key), or the box already held rows. The message names the file. |
| Follower `diverged` / `schema_mismatch` | See [Monitoring](#monitoring). |
| A write is refused `409 newer_primary_seen` | A peer answered that it is the primary of a higher epoch and could not fence this box. See the three steps under runbook step 6: find out which box is right, fence this one if the peer is, `confirm-primary` only if this one is. |
| Two primaries of one epoch (`split_primary`) | Stop one, fence it by hand, rejoin it. |
| A client gets `409 follower_read_only` | It is writing to a follower. Write to the primary named in the answer. |
| A client gets `409 not_primary` from a fenced box | It is writing to the old primary. Point it at the new one. |

### An unreadable state.json

If `replication/state.json` cannot be read, the box cannot tell what it is. The
server and daemon refuse to start, writes to replicated collections are
refused, installing a package is refused, and **`leave` cannot read it either**,
so it cannot help. `promote` and `leave` print only that the file cannot be
read; **`status` prints the repair**:

```
python -m object_replication status --base-dir /data/state
```

The file is JSON: `{"format": 1, "role": "primary" | "follower" | "fenced",
"epoch": N, "epoch_started_after_seq": S}`, a follower adding `"primary":
"<its primary's URL>"`. `N` is the epoch of the newest entry in
`replication/journal/` and `S` the `started_after_seq` of the newest entry of
kind `epoch` (0 when there is none; a follower with no journal: `N` 1, `S` 0).
**Never lower an epoch.** Stop the server and daemon, repair it by hand, and
start the box again. If you cannot tell which role the box had, find out from the other boxes'
`status` before you edit, rather than guessing.

## Limits

- **No automatic failover**, by design. Recovery time is how long it takes a
  person to notice and run the steps above.
- **Clock skew.** Reaction cursors are timestamps. If the old primary's clock
  ran ahead of the new primary's, the new box's own changes made in that gap are
  not dispatched to handlers or notifications. The promotion says so (`next
  steps` in its answer, `reaction_cursor_ahead_seconds`, and a
  `reaction_cursor_ahead` ops event). Keep both boxes on NTP; if it happens,
  correct the clocks and re-run what matters by hand.
- **A message already handed to the mail server** when a fence lands is sent,
  and its `sent` mark is refused. The daemon asks before each pass and each
  message whether the box may still react, so a fenced box stops at the next
  one, but that one message may be delivered by both boxes.
- **Reactions are at most once across a promotion, never exactly once.** What
  the old primary dispatched is not dispatched again; what it wrote but never
  dispatched before dying is not dispatched either. A schedule it was about to
  run is skipped once.
- **The replication journal is flushed, not fsynced**, unless
  `DBBASIC_REPLICATION_FSYNC=true`. After a power cut a follower can be ahead of
  the primary; that is reported (`follower_ahead`), not repaired.
- **A snapshot is capped at 64 MiB** per collection; seed a larger one from a
  backup.
- **Schemas and packages do not replicate.** Install the same packages on every
  box; until you do, the follower stops with `schema_mismatch`.
- **A different epoch always means a reseed**, including for a third follower
  whose history is a clean prefix of the new primary's.
- **An isolated old primary keeps taking writes** until it can see its peer.
  Those writes end up in the set-aside. Cut it off from clients when you
  promote.
- **Not multi-master.** Writes to the old primary after the fork are never
  merged.

## Testing it

The repository has a replication harness: real boxes in Docker, faults applied
from outside, including the whole failover story above. See
CONTRIBUTING.md, "Running the replication harness".
