# Contributing

DBBASIC Object Server is being extracted from a working private prototype in small, reviewed public commits.

The goal is to keep the public repository useful, testable, and safe while the production runtime is moved here piece by piece.

## Contribution Rules

- Keep commits small enough to review.
- Include focused tests with implementation changes.
- Do not copy large private subsystems into this repository before reviewing them for security and product fit.
- Do not commit secrets, credentials, private URLs, real deployment hostnames, real LAN or cloud IPs, customer data, private object source, local filesystem paths, or deployment-specific station names.
- Use `objects/` for DBBASIC object source. Do not introduce a new public object source root without updating the runtime contract.
- Preserve compatibility with the existing `dbbasic_object_core` runtime while package layout is being decided.
- Treat object execution, permissions, authentication, source loading, state, logs, files, versions, backups, and migrations as security-sensitive.

## Public Placeholder Values

Use safe placeholders in docs, tests, examples, and reports:

- `127.0.0.1` for localhost samples
- `192.0.2.0/24`, `198.51.100.0/24`, or `203.0.113.0/24` for documentation IPs
- `example.com`, `example.net`, or `example.org` for documentation domains
- `.env.example` for configuration shape, never real `.env` values

## Runtime Contract

Before changing daemon behavior, object source lookup, scheduler behavior, queue processing, event delivery, or cleanup behavior, read `docs/runtime-contract.md`.

The public runtime should avoid drifting away from the working private runtime. When a compatibility break is necessary, document it in the same commit as the code and tests.

## Local Checks

Run the tests before committing:

```bash
pytest
```

`pytest` on its own is the reference and stays the same. On a laptop it takes several minutes in one
process, so there is also a parallel runner that gives the same result in about a quarter of the time:

```bash
scripts/test_fast.sh        # one shard per logical CPU, at most 12
scripts/test_fast.sh 6      # or choose the number of shards
```

It splits the test files into groups of about equal time (`scripts/test_fast_weights.tsv`; a file
missing from it is weighted by its test count), runs one `pytest` process per group with its own
`--basetemp` outside the repository, and prints one summary line. It exits non-zero if any shard fails
or if the shards together ran a different number of tests than `pytest --collect-only` selects, so a
shard cannot silently drop a test. Each shard's log is kept in `build/test-fast/`. It needs only bash
and the Python on your `PATH` (set `PYTHON=` to use another interpreter). `pytest-xdist` also works
(`pytest -n auto`) and is about as fast; it is not needed. Regenerate the weights after large changes
with `pytest --junitxml=...` and the per-file sums, or leave them: stale weights cost balance, not tests.

### Other Python versions

CI runs the suite on Python 3.12 (the oldest supported), 3.14 and the free-threaded 3.14t
(`.github/workflows/tests.yml`). A test that passes on your Python can still fail on another one, so
before a push you can run the same thing locally in containers:

```bash
scripts/test_versions.sh                  # Python 3.12 and 3.14, at HEAD
scripts/test_versions.sh 3.14 3.14t       # or name the versions
scripts/test_versions.sh -c main 3.12     # or another commit
scripts/test_versions.sh -j 4 3.12        # or choose the number of shards
```

It tests a commit, not your working tree: it makes its own clean clone of that commit, so an
uncommitted change is never part of the run (it says so when the tree is dirty). For each version one
container makes a new virtual environment, installs the package the way the workflow does (`.[test]`,
then the `exchange` extra), and runs that commit's `scripts/test_fast.sh`, so the same check applies:
the shards together must run exactly the tests a plain `pytest` selects. The number of shards
defaults to Docker's CPU count minus two. Versions run one after another.

It prints one line per version, the `test_fast.sh` summary with the version, commit and total time
added, and exits non-zero if any version failed. Logs are in `build/test-versions/<version>/`
(`run.log`, and `shards/shard-*.log` for each pytest process).

It needs Docker, git and the network (pip runs in the container). The images are named
`ci-py:<version>` and are built from `scripts/ci-image/Dockerfile` the first time a version is used;
a free-threaded version is installed into its image with `uv`. Rebuild one with
`docker rmi ci-py:3.12` and another run. Skip counts differ between versions and from your laptop
(what is installed differs); the pass count for one version at one commit does not.

### The Linux sandbox lane

User objects run behind Landlock, as a separate OS user started by a launcher that runs as root. macOS
has no Landlock and CI runners have no root launcher, so on both the tests of the real thing skip.
Run them before merging anything that touches `object_sandbox.py`, `object_sandbox_launcher.py`,
`object_worker_pool.py`, the `Dockerfile` or `scripts/docker-entrypoint.sh`:

```bash
scripts/test_linux_sandbox.sh          # the sandbox, launcher, fork-server and worker-pool files
scripts/test_linux_sandbox.sh full     # the whole default suite in the same container
scripts/test_linux_sandbox.sh all      # both
```

It needs docker (Docker Desktop or OrbStack on a Mac is enough: the container runs on a Linux
kernel), git and python3, and installs nothing on the host. It builds the project's image from
one commit (`LINUX_SANDBOX_COMMIT`, default `HEAD`; the working tree's uncommitted changes are not
tested), adds a test layer from `tests/linux_sandbox/` (git and pytest at fixed versions), and runs
the tests in a throwaway container through the image's real entrypoint: the launcher as root, the
tests as `dbbasic`, user code as `dbbasic-sandbox`. Each part prints one summary line, logs go to
`build/test-linux-sandbox/`, and the exit status is non-zero if a part failed. In the sandbox part a
skipped test is a failure, because there a skip means the container is not the real setup; on a
kernel that lacks a Landlock feature, `LINUX_SANDBOX_ALLOW_SKIPS=1` lists the skips instead.
`LINUX_SANDBOX_KEEP=1` keeps the two images for a faster next run.

Some tests kill a worker to see what the server does next. Under the real setup the worker belongs
to another user and the tests cannot signal it, so the test image (and only the test image) runs a
small root helper, `tests/linux_sandbox/signal_helper.py`, that sends SIGKILL or SIGSTOP to a
process of the sandbox user when the test user asks. Tests reach it through
`tests/sandbox_signals.py`; without the helper those tests skip.

Run a safety scan before publishing copied code or docs:

```bash
rg -n "192\.168\.|10\.|172\.(1[6-9]|2[0-9]|3[0-1])\.|/Users/|/Volumes/|token|secret|password|api[_-]?key|BEGIN .*PRIVATE|askrobots\.com" .
```

Some hits are expected in policy documents, project metadata, or contact information. Review every hit before pushing.

## Release gate

`pytest` runs on one machine with one Python, a data directory that already has users in it, and
whatever tools that machine happens to have. Two regressions got past it for that reason: a brand-new
server refused to start (every test site already had users), and a node test failed on machines that
have node while the maintainer's machine, which has none, skipped it. Before a push that will be
deployed, and before a tag, run:

```bash
scripts/release_gate.sh          # all stages; or: fresh | upgrade | node
```

It needs only Docker (OrbStack or Docker Desktop). Everything it creates is named `gate-<run>-...`
and removed when it exits; it never touches other containers, volumes or images. Building the images
needs the network once; every test step runs offline. It exits non-zero if any stage fails.

| Stage | What it proves | Roughly |
|---|---|---|
| `fresh` | The current tree builds into an image that starts on an EMPTY data directory with the flags a real box uses (password login, permission enforcement, package installs, an admin token, no override env); anonymous requests to private routes are denied and the admin token works; the one-click installer's starting apps all install. Then the one-click order (starter policy saved first, setup code waiting): only `/health` and `/setup` answer, setup completes, the owner signs in, anonymous still cannot read a private record. | 10 s |
| `upgrade` | An existing box survives the upgrade: the latest tag is built from `git archive`, bootstrapped (a user with a password, every package installed, a record, an object), stopped; the current image then starts on the same data with the same env, every package reinstalls in directory order (the documented deploy loop), and the record, object and sign-in still work. If the previous tag cannot run that bootstrap for its own reasons, the stage says `skipped: <reason>` instead of passing. | 20 s |
| `node` | The `node`-marked tests (`pytest -m node`) run in a Python + nodejs container; it fails if any of them is skipped there. This is what tells you the tests that skip on a machine without node actually pass. | 30 s |

What it does not prove: it runs one Linux image and one Python version (CI covers the Python
matrix), it does not run the whole test suite (run `pytest` too), it does not exercise HTTPS, Caddy,
the systemd path or a real domain, and `upgrade` covers only the previous release, with a small
amount of data, not the migrations a large old data directory might need. Tests that need node
skip with "node not installed" instead of passing silently, so a skipped count that changes between
machines is that, not a failure.

## Push gate

Before a push, one command runs the lanes above that the change needs and says which it skipped:

```bash
scripts/gate.sh                  # gate HEAD against github/main (else origin/main)
scripts/gate.sh --dry-run        # print the plan and stop
scripts/gate.sh --all            # every lane: before a release tag
```

It prints the plan first, every lane with `RUN` or `SKIP` and the reason (a skip is never silent),
runs the lanes (one after another, unless remote runners are configured: see below), and ends with a table (result, exit status, time and log for each
lane) and one line: `GATE: PASS <sha>` or `GATE: FAIL <sha> (lanes: ...)`. It exits 0 only if every
lane it set out to run passed.

| Lane | Runs | When |
|---|---|---|
| `preflight` | `scripts/changelog_check.py` and `scripts/sync_app_docs.py --check`: the bookkeeping, in seconds, so a miss fails the gate at once rather than after the long lanes | always, first |
| `fast` | `scripts/test_fast.sh`: the whole suite, never a selection of tests | always |
| `replay` | `pytest -m conformance tests/test_platform_differential.py` | always |
| `3.12` | `scripts/test_versions.sh 3.12`, the oldest supported Python (it catches newer syntax) | always, except when only documentation changed (`docs/`, any `*.md`, the app-docs seed); `--with 3.12` runs it anyway |
| `release` | `scripts/release_gate.sh all` | always |
| `3.14t` | `scripts/test_versions.sh 3.14t`, free-threaded | the change touches threads, locks, logs, rotation, the worker pool, the sandbox, records storage or the journal |
| `linux` | `scripts/test_linux_sandbox.sh all` | the change touches the sandbox, the launcher, execution, the worker pool, the runtime or the image's entrypoint |
| `replication` | `scripts/test_replication.sh` | the change touches `object_replication*`, `object_records.py`, `object_record_changes.py`, `object_device_tokens.py`, `object_daemon.py`, `object_data_dir_fs.py`, `object_packages.py`, `object_backup.py`, `tests/replication_harness/` or `scripts/test_replication.sh` |

The whole suite always runs because failures turn up in files nobody touched (a test that compares a
whole payload breaks when a key is added somewhere else). The exact paths are in one table,
`scripts/gate_rules.tsv`: a glob, the lanes it turns on, and why. A change to the gate or its rules,
`.github/workflows/tests.yml`, `pyproject.toml`, `scripts/test_fast.sh`, `scripts/test_versions.sh`,
`scripts/ci-image/`, the `Dockerfile` or `tests/conftest.py` runs every lane.
`tests/test_gate_rules.py` checks the table: every glob must match a file that exists (so a rename
fails the suite instead of silently turning a lane off), every top-level module that uses
`threading`, `fcntl` or `flock` must be in the `3.14t` rules (one exception, `object_server.py`,
which changes in almost every commit: its free-threaded run is left to CI, listed in `LEFT_TO_CI`),
and a path with no rule gets only the lanes that always run.

**CI is the backstop.** GitHub runs Python 3.12, 3.14 and 3.14t on every push
(`.github/workflows/tests.yml`). The gate runs 3.12 here and leaves 3.14 (and 3.14t, when no
rule asks for it) to CI, so a green gate is not a green matrix: read the CI result after the push.
CI does not run the `linux`, `replication` or `release` lanes; only the gate does.

| Flag | Meaning |
|---|---|
| `--commit REF` | the commit to gate (default `HEAD`) |
| `--base REF` | what to compare with. Default: the merge-base of the commit and `github/main`, else `origin/main`. With neither ref, or when nothing differs (the commit is already on that main), it stops and asks for `--base` or `--all` instead of choosing lanes from an empty diff |
| `--all` | run every lane |
| `--with LANES` | also run these, comma-separated: `3.14t`, `linux`, `replication` |
| `--keep-going` | run the remaining lanes after a failure (default: stop at the first; the lanes not reached are listed as `NOT-RUN` and the gate fails) |
| `--logs DIR` | where the logs go (default `build/gate/<sha>/`: one `<lane>.log` each, the lanes' own log directories, and `summary.txt`) |
| `--allow-dirty` | run with uncommitted changes in the working tree; without it the gate refuses. The summary says so |
| `--dry-run` | print the plan and stop |
| `--paths-from FILE` | plan for the paths listed in a file (`-` for stdin) instead of a git diff, and stop |
| `--local` | run every lane here, ignoring the runner config |

`preflight`, `fast`, `replay` and `release` test a working tree: this one when the commit is `HEAD`, otherwise a
clean clone of the commit. The container lanes always make their own clean checkout of the commit.
Set `PYTHON=` to choose the interpreter for `fast` and `replay`. The lanes that run here run one
after another: the suite lanes each use every CPU and the Docker lanes share a build cache, so
running them side by side on one machine would make the timings and the flaky-test picture worse
for little gain. It works with the bash 3.2 that macOS ships.

**Remote runners.** The container lanes (`3.12`, `3.14t`, `linux`, `replication`) can run on Linux
machines reached over ssh, beside each other and beside the lanes here, so the gate takes about as
long as its slowest lane instead of the sum. The runners are named in a file outside the repository,
`~/.config/dbbasic/gate-runners` (or the path in `GATE_RUNNERS`); without it every lane runs here,
exactly as above. One line each, `#` for comments:

```
# runner NAME DESTINATION [SSH OPTIONS...]   (NAME: letters, digits, _; options are split on spaces; a leading ~/ is expanded)
runner big   ci@runner-a.example -p 2222 -i ~/.ssh/ci_key -o IdentitiesOnly=yes
runner small ci@runner-b.example -p 2222 -i ~/.ssh/ci_key -o IdentitiesOnly=yes
# lane LANE RUNNER
lane 3.12        big
lane 3.14t       big
lane linux       small
lane replication small
# tmpdir RUNNER DIR: per-lane temp files on that runner (default /dev/shm, a RAM disk)
tmpdir small /dev/shm
# shards RUNNER N: pytest processes per Python-version lane there (default: test_versions.sh's own, at most 12)
shards big 24
```

A runner needs a key that logs in without a prompt (ssh runs with `BatchMode=yes`), and git,
python3 and Docker for that user; `linux` also needs a kernel whose Landlock has every right the
sandbox tests check (the lane fails on a skip). Before the lanes start, the gate copies
`scripts/gate_runner.sh` to each runner, checks git and Docker there, and pushes the commit under
test, and `HEAD` (whose lane scripts drive it, as when the lane runs here), into
`~/gate-runs/repo.git`; so an unpushed commit works. On the runner each lane checks out that commit
and refuses to run unless the checkout's `HEAD` is exactly the full sha. Temp files go to RAM
(`/dev/shm`, and a RAM-disk `/tmp` in the containers): the suite is fsync-heavy, and a runner's disk
may not be.

What the gate guarantees about a remote lane:

- **The result is the runner's.** A lane passes only if ssh exits 0 *and* the runner's last line is
  `gate-runner: <lane> exit 0 at <full sha>`. Any other exit status is the lane's (a test failure
  keeps its code); a lost connection (ssh exit 255, `ServerAliveInterval` notices a dead runner
  within a minute) or a log without that last line fails the lane. Nothing is retried.
- **Never a silent skip.** A runner that cannot be reached, fails the git/Docker check or refuses
  the push, and a config line the gate cannot use (an unknown runner, a lane that cannot run
  remotely, a broken file), send the lane here instead; the plan says so before the lanes start and
  the summary repeats it on a `FALLBACK:` line with the reason.
- **Same logs.** The lane's log streams into `<lane>.log` as it runs; afterwards its own log
  directories (`versions/`, `linux/`, `replication/`) are copied back into the same layout, with the
  runner's paths in the log rewritten to the local ones. The summary row says `(runner NAME)`.
- **The runner is not trusted with this machine.** The log archive is checked whole before anything
  is written (`scripts/gate_take_logs.py`, run with this machine's `python3`): only directories and
  regular files within what the lane writes; a symlink, hard link, device, `..` or any other path
  refuses the archive and fails the lane. What a runner sends is printed without control
  characters. The destination may not start with `-` and is passed after `--`.
- **Stopping.** preflight runs first, alone; the remote lanes start when it is done. Without
  `--keep-going`, the first failure stops the remote lanes still running (`STOPPED` in the summary)
  and starts nothing new; a lane already running here finishes. Stopping the gate (Ctrl-C) stops
  every lane: the runner notices its ssh session went away and stops the lane's process group, whose
  own cleanup removes its containers. `GATE: PASS` and the marker still need every planned lane to
  have passed.
- **Clean runners.** Each run works in `~/gate-runs/run-<id>/` and removes it at the end; a run
  that was killed before it could is pruned by the next one after 12 hours. Only the mirror
  (`~/gate-runs/repo.git`) and Docker's image cache stay.

`--local` ignores the config for one run. `--dry-run` shows where each lane would run without
contacting any runner.

**Pass marker.** When the gate ends with `GATE: PASS <sha>` for a real commit (not `--paths-from`,
and not `--allow-dirty` with a dirty tree) it writes a file named by the full sha, holding the
summary, in `<git common dir>/gate-pass/`. Worktrees share the common dir, so a hook or push script
in any of them can ask whether this exact commit passed: `scripts/gate_passed.sh <sha>` exits 0 only
if the marker exists (a short sha is resolved first). A failed run never writes one. The repository
installs no hook; a local `.git/hooks/pre-push` that refuses an ungated push could be:

```bash
#!/usr/bin/env bash
# refuse to push a commit that has not passed scripts/gate.sh
while read -r local_ref local_sha remote_ref remote_sha; do
  [ "$local_sha" = 0000000000000000000000000000000000000000 ] && continue   # a deletion
  scripts/gate_passed.sh "$local_sha" || { echo "pre-push: $local_sha has not passed the gate" >&2; exit 1; }
done
```

**Heavy-job lock.** The gate and a whole-suite run each use every CPU, so they take turns:
`scripts/heavy_lock.sh <command...>` holds `<git common dir>/gate-lock/` (the holder's pid and
command inside) while the command runs, waits its turn saying who holds it every 30 s, takes over a
lock whose pid is gone, and releases on any exit, signals included. `scripts/gate.sh` takes the same
lock for its whole run (a `--dry-run` does not), unless `HEAVY_LOCK_HELD` names this checkout's lock
(a lock held for another checkout does not count). Agents run `scripts/heavy_lock.sh scripts/test_fast.sh` before handing back, never the bare
script, so their suite never overlaps a gate.

## Running the replication harness

Replication (the journal, followers, promotion, fencing and rejoin; operator's
guide in `docs/replication.md`) is tested against real boxes, because the
failures that matter (a primary killed mid-write, a partition, a box coming
back after its replacement) cannot be shown in one process.

```
scripts/test_replication.sh                # every scenario
scripts/test_replication.sh S6 S7 S8 S9    # the failover story only (name any scenarios)
REPL_HARNESS_WORKTREE=1 scripts/test_replication.sh S1   # build the working tree, uncommitted changes included
```

It needs `docker`, `git` and `python3` on the host and installs nothing. It
builds the project's own image from a clean checkout of one commit
(`REPL_HARNESS_COMMIT`, default `HEAD`), then starts each scenario's boxes: a
server container (two uvicorn workers) and a daemon container on one pair of
named volumes, as `docker-compose.yml` runs a box. Boxes sit on a network made
with `docker network create --internal`, so nothing reaches the internet and no
port is published; the driver talks to a box only through `docker exec`. Every
resource is named `repl-<run>-...` and removed on exit, the image too unless
`REPL_HARNESS_KEEP=1`. One `OK` or `FAIL` line is printed per scenario and the
exit status is non-zero if any failed. Logs go to `build/test-replication/`
(`REPL_HARNESS_LOGS`).

| Scenario | What it proves |
|---|---|
| `H0` | every write path is journalled, then again with a small journal bound so segments are pruned during the run |
| `S1` | steady writes while the follower's daemon pulls: both converge, change logs equal line for line |
| `S2` | a follower down for 300 writes converges without a reseed |
| `S3` | a follower behind the pruned journal gets one `410`, one reseed, and converges |
| `S4` | a partition: pulls are `unreachable`, a write to the follower is `409`, and it converges when healed |
| `S5` | the primary killed in the middle of concurrent writes loses nothing it acknowledged |
| `S6` to `S9` | the failover story: promote, the old primary fenced on its return with an exact set-aside, rejoin, a third box repointed, device tokens and keys across it |
| `S10` | a row edited by hand on the follower is found and nothing is overwritten |
| `S11` | a handler that writes a row and sends mail runs exactly once per write across a promotion |
| `S12` | a wrong key, a key of the wrong scope, and a schema that differs |

`REPL_HARNESS_BUDGET` (default 360 seconds) is the whole run's limit; a run
over it fails. `REPL_HARNESS_OFFLINE=1` builds only from what Docker already
has. The `scripts/test_replication.sh` header lists every variable.

**The gate runs it for you** when the change touches replication: the
`replication` lane (table above) is turned on by `object_replication*`,
`object_records.py`, `object_record_changes.py`, `object_device_tokens.py`,
`object_daemon.py`, `object_packages.py`, `object_backup.py`,
`object_data_dir_fs.py`, `tests/replication_harness/` and the script itself;
`scripts/gate.sh --with replication` forces it. CI does not run it. Check what
the gate will do with `scripts/gate.sh --dry-run`. With replication off, files
must stay byte-identical and writes about as fast.

## Pull Requests

A useful pull request should include:

- a short description of what changed
- the tests that were added or updated
- the local test result
- any runtime-contract or security implications

Docs-only changes do not need new tests, but they should still avoid private deployment details.
