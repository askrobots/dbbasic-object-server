See [`AGENTS.md`](AGENTS.md).

It is the entry point for any AI agent working on this repository — the
doctrine, the traps that fail silently, the refusals that are decisions
rather than gaps, and where to read next. Kept in one file under the
cross-tool name so every agent finds the same guidance.

## Testing and pushing

The doctrine stays in AGENTS.md; this is the routine.

1. **While working:** run the tests for what you touched, e.g.
   `python -m pytest -q tests/test_<area>.py`. Every behaviour fix gets a
   test that fails without it: break the fix and watch it fail.
2. **Before every push, run the gate** and read its last line as its own step:
   ```
   PYTHON=.venv/bin/python scripts/gate.sh            # gates HEAD against github/main
   PYTHON=.venv/bin/python scripts/gate.sh --dry-run  # the plan only: each lane RUN or SKIP, and why
   ```
   It always runs the changelog and docs-sync checks first (seconds), then the whole fast
   suite, the conformance replay, the release checks and Python 3.12
   (the oldest supported version, which catches newer syntax; skipped when only
   documentation changed). It adds the free-threaded 3.14t, Linux sandbox and replication
   harness lanes when the change touches their files (`scripts/gate_rules.tsv`).
   `--all` runs everything; use it before a release tag. With runners named in
   `~/.config/dbbasic/gate-runners`, the container lanes run on Linux machines over ssh, side by
   side (CONTRIBUTING.md, "Remote runners"); a runner it cannot use is never skipped: its lanes
   run here and the summary says why. `--local` runs everything here. Push only on
   `GATE: PASS <sha>` (it also leaves a marker that `scripts/gate_passed.sh <sha>` checks, and
   holds `scripts/heavy_lock.sh`; run your own whole suite as
   `scripts/heavy_lock.sh scripts/test_fast.sh`). Never chain a push after the tail of a log. Set `PYTHON`
   to an interpreter that has the test extras (`pip install -e ".[test]"`).
   The gate refuses a working tree with uncommitted or untracked files; run it
   from a clean `git worktree` at the commit rather than passing `--allow-dirty`.
   Code may use Python 3.12 features (e.g. `tomllib`, `TaskGroup`/`ExceptionGroup`,
   PEP 695 generics, `itertools.batched`, full ISO `fromisoformat`), not newer;
   `tests/test_python_312_compatible.py` guards it.
3. **CI is the backstop.** GitHub runs 3.12, 3.14 and 3.14t after every push.
   Before the next push, check the previous one is green. A failing run names
   its failing tests as public annotations on the job.
4. **Changes that need more than the gate:**
   - **Security:** permissions, identity, tokens, the sandbox, anything a user
     can send. Get an independent review that sees the code, not the author's
     conclusions, and reproduce each finding before fixing it.
   - **Concurrency, locking or crash windows:** reproduce them. Two bugs here
     were dismissed as theoretical and then reproduced in a dozen lines.
   - **Replication:** `scripts/test_replication.sh` runs Docker boxes on an
     internal network. With replication off, files must stay byte-identical
     and writes about as fast.
5. **Bookkeeping the gate enforces** (in its preflight lane): every commit since the newest tag is
   cited by short hash in CHANGELOG.md (`scripts/changelog_check.py`). After a
   docs change, run `scripts/sync_app_docs.py`; `--check` must pass.
