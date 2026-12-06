"""The push gate (scripts/gate.sh) picks the right lanes for a set of paths.

The rules live in scripts/gate_rules.tsv. These tests feed paths to the real
script (`--paths-from -`, which plans and stops) and read the plan it prints,
check the table against the files that exist, and run the gate end to end in
a throwaway repository whose lane scripts are stubs.
"""

import fnmatch
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "scripts" / "gate.sh"
RULES = ROOT / "scripts" / "gate_rules.tsv"

ALWAYS = {"preflight", "fast", "replay", "3.12", "release"}
OPTIONAL = {"3.14t", "linux", "replication"}
EVERYTHING = ALWAYS | OPTIONAL

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")


@pytest.fixture(autouse=True)
def no_runners(monkeypatch):
    """The machine's own runner config (~/.config/dbbasic/gate-runners) must
    not send these stub runs over ssh: every lane runs here."""
    monkeypatch.setenv("GATE_RUNNERS", "")


def plan(paths, *args):
    """The gate's plan for these changed paths: {lane: (RUN|SKIP, reason)}."""
    done = subprocess.run(
        ["bash", str(GATE), "--paths-from", "-", *args],
        input="".join(p + "\n" for p in paths), capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 0, done.stderr
    found = {}
    for line in done.stdout.splitlines():
        m = re.match(r"(RUN|SKIP) (\S+): (.+)", line)
        if m:
            found[m.group(2)] = (m.group(1), m.group(3))
    assert set(found) == EVERYTHING, done.stdout
    return found


def lanes(paths, *args):
    return {lane for lane, (what, _) in plan(paths, *args).items() if what == "RUN"}


def rules():
    out = []
    for line in RULES.read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        assert len(parts) == 3 and all(parts), f"not glob<TAB>lanes<TAB>why: {line!r}"
        out.append((parts[0], set(parts[1].split(",")), parts[2]))
    return out


def repo_files():
    """Tracked files; without git, every file outside the ignored directories."""
    try:
        done = subprocess.run(["git", "-C", str(ROOT), "ls-files"], capture_output=True, text=True, timeout=60)
        if done.returncode == 0 and done.stdout.strip():
            return done.stdout.splitlines()
    except OSError:
        pass
    skip = {".git", "build", "data", "objects", "__pycache__", "packages-private", "bench", "dist"}
    found = []
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in skip and not d.startswith(".venv") and not d.endswith(".egg-info")]
        for name in files:
            found.append(os.path.relpath(os.path.join(base, name), ROOT).replace(os.sep, "/"))
    return found


def lanes_by_table(path):
    """What the table says for one path, worked out here and not by the script."""
    hit = set()
    for glob, rule_lanes, _ in rules():
        if fnmatch.fnmatchcase(path, glob):
            hit |= rule_lanes
    return hit


# ---- the table itself -------------------------------------------------------

def test_every_rule_names_known_lanes():
    for glob, rule_lanes, _ in rules():
        assert rule_lanes <= OPTIONAL | {"all"}, glob


def test_every_glob_matches_an_existing_file():
    # A rename must not silently turn a lane off: the rule that no longer
    # matches anything fails here until the table is fixed.
    files = repo_files()
    dead = [glob for glob, _, _ in rules() if not any(fnmatch.fnmatchcase(f, glob) for f in files)]
    assert dead == []


# Thread or lock users whose 3.14t run is left to CI on purpose: they change
# in almost every commit, so the local gate would always pay for the lane.
LEFT_TO_CI = {"object_server.py"}


def test_every_thread_or_lock_user_is_in_the_free_threaded_lane():
    uses = re.compile(r"^\s*(?:import|from)\s+(?:threading|fcntl|_thread|concurrent)\b|\bflock\(", re.M)
    missing = []
    for path in sorted(ROOT.glob("*.py")):
        if path.name in LEFT_TO_CI:
            continue
        if uses.search(path.read_text(errors="replace")):
            got = lanes_by_table(path.name)
            if not got & {"3.14t", "all"}:
                missing.append(path.name)
    assert missing == [], "add these to scripts/gate_rules.tsv with lane 3.14t"


def test_the_linux_lanes_own_test_files_turn_the_linux_lane_on():
    script = (ROOT / "scripts" / "test_linux_sandbox.sh").read_text()
    block = re.search(r'SANDBOX_FILES="\n(.*?)\n"', script, re.S).group(1).split()
    assert len(block) >= 5
    for path in block:
        assert "linux" in lanes_by_table(path), path


def test_the_plans_replication_paths_turn_the_replication_lane_on():
    for path in ["object_replication_journal.py", "object_records.py", "object_device_tokens.py",
                 "object_daemon.py", "tests/replication_harness/run.py", "scripts/test_replication.sh",
                 "object_record_changes.py", "object_packages.py", "object_backup.py"]:
        assert "replication" in lanes([path]), path


# ---- the script's choices ---------------------------------------------------

def test_ordinary_paths_get_only_the_always_lanes():
    ordinary = ["README.md", "CHANGELOG.md", "docs/README.md", "object_money.py", "object_search.py",
                "http_api_contract.py", "tests/test_object_money.py", "packages/app-docs/dbbasic-package.json",
                "scripts/release_gate.sh", "scripts/test_fast_weights.tsv"]
    for path in ordinary:
        assert (ROOT / path).exists(), path
    found = plan(ordinary)
    assert {lane for lane, (what, _) in found.items() if what == "RUN"} == ALWAYS
    for lane in OPTIONAL:
        assert found[lane][0] == "SKIP" and len(found[lane][1]) > 10   # a skip always says why


def test_a_docs_only_change_skips_the_old_python_lane():
    docs = ["README.md", "CHANGELOG.md", "docs/README.md", "packages/app-docs/seed/doc_pages.tsv"]
    found = plan(docs)
    assert {lane for lane, (what, _) in found.items() if what == "RUN"} == ALWAYS - {"3.12"}
    assert found["3.12"][0] == "SKIP" and "documentation" in found["3.12"][1]
    # One code path among the docs brings it back; so do --with 3.12 and --all.
    assert "3.12" in lanes(docs + ["object_money.py"])
    assert "3.12" in lanes(docs, "--with", "3.12")
    assert "3.12" in lanes(docs, "--all")


def test_a_markdown_name_outside_docs_still_counts_as_docs_but_a_lookalike_does_not():
    assert "3.12" not in lanes(["packages/app-notes/README.md"])
    assert "3.12" in lanes(["docs_helper.py"])
    assert "3.12" in lanes(["packages/app-docs/seed/other.tsv"])


def test_every_existing_file_with_no_rule_gets_only_the_always_lanes():
    # All unmatched files in one call: none of them may turn a lane on.
    unmatched = [f for f in repo_files() if not lanes_by_table(f)]
    assert len(unmatched) > 100
    assert lanes(unmatched) == ALWAYS


def test_the_script_and_the_table_agree_on_every_matched_file():
    # One call per distinct answer, not per file.
    groups = {}
    for f in repo_files():
        got = lanes_by_table(f)
        if got:
            groups.setdefault(frozenset(got), []).append(f)
    assert groups
    for got, files in groups.items():
        want = EVERYTHING if "all" in got else ALWAYS | got
        for f in (files[0], files[-1]):
            assert lanes([f]) == want, f


@pytest.mark.parametrize("path,extra", [
    ("object_logs.py", {"3.14t"}),
    ("object_rate_limit.py", {"3.14t"}),
    # object_server.py changes in almost every commit; its 3.14t run is left
    # to CI (the full matrix runs after every push) so the local gate stays short.
    ("object_server.py", set()),
    ("object_records.py", {"3.14t", "replication"}),
    ("object_device_tokens.py", {"3.14t", "replication"}),
    ("object_replication_journal.py", {"3.14t", "replication"}),
    ("object_daemon.py", {"replication"}),
    ("object_backup.py", {"replication"}),
    ("object_sandbox.py", {"3.14t", "linux"}),
    ("object_sandbox_launcher.py", {"3.14t", "linux"}),
    ("object_worker_pool.py", {"3.14t", "linux"}),
    ("object_execution.py", {"3.14t", "linux"}),
    ("python_object_runtime.py", {"3.14t", "linux"}),
    ("scripts/docker-entrypoint.sh", {"linux"}),
    ("scripts/test_linux_sandbox.sh", {"linux"}),
    ("tests/test_object_sandbox.py", {"3.14t", "linux"}),
    ("tests/linux_sandbox/Dockerfile", {"linux"}),
    ("tests/replication_harness/scenarios.py", {"replication"}),
    ("scripts/test_replication.sh", {"replication"}),
])
def test_a_special_path_turns_on_its_lanes(path, extra):
    assert (ROOT / path).exists()
    assert lanes([path]) == ALWAYS | extra
    assert lanes(["README.md", path, "docs/README.md"]) == ALWAYS | extra


@pytest.mark.parametrize("path", [
    "scripts/gate.sh", "scripts/gate_rules.tsv", "tests/test_gate_rules.py", ".github/workflows/tests.yml",
    "scripts/gate_runner.sh", "scripts/gate_take_logs.py", "tests/test_gate_remote.py",
    "pyproject.toml", "scripts/test_fast.sh", "scripts/test_versions.sh", "scripts/ci-image/Dockerfile",
    "Dockerfile", "tests/conftest.py",
])
def test_a_change_to_the_gate_ci_packaging_or_runners_runs_everything(path):
    assert (ROOT / path).exists()
    found = plan([path])
    assert all(what == "RUN" for what, _ in found.values())
    assert path in found["3.14t"][1]


def test_optional_lanes_need_asking_for():
    assert "linux" not in lanes(["object_money.py"])
    assert lanes(["object_money.py"], "--with", "3.14t") == ALWAYS | {"3.14t"}
    assert lanes(["object_money.py"], "--with", "3.14t,linux") == ALWAYS | {"3.14t", "linux"}
    assert lanes(["object_money.py"], "--all") == EVERYTHING


def test_the_reason_names_the_path_and_the_rule():
    found = plan(["README.md", "object_records.py", "object_logs.py"])
    assert found["3.14t"][0] == "RUN"
    assert "object_records.py matched object_records.py" in found["3.14t"][1]
    assert "1 more" in found["3.14t"][1]
    assert found["linux"] == ("SKIP", "no sandbox, launcher, execution or worker path changed")


def test_a_deleted_or_new_path_still_matches_by_name():
    assert "linux" in lanes(["object_sandbox_gone.py"])
    assert lanes(["a_new_module.py"]) == ALWAYS


def test_bad_arguments_are_refused():
    for args in (["--with", "fast"], ["--with", "release"], ["--with", "3.10"], ["--nope"]):
        done = subprocess.run(["bash", str(GATE), "--paths-from", "-", *args],
                              input="README.md\n", capture_output=True, text=True, timeout=60)
        assert done.returncode == 2, args


# ---- end to end, in a throwaway repository with stub lanes ------------------

STUB = """#!/usr/bin/env bash
echo "stub $(basename "$0") $*"
case " $GATE_STUB_FAIL " in *" $(basename "$0") "*) exit 7;; esac
exit 0
"""


def git(repo, *args):
    done = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.com",
         "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.fixture
def repo(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(GATE, repo / "scripts" / "gate.sh")
    shutil.copy(RULES, repo / "scripts" / "gate_rules.tsv")
    for name in ("heavy_lock.sh", "gate_passed.sh", "gate_runner.sh", "gate_take_logs.py"):
        shutil.copy(ROOT / "scripts" / name, repo / "scripts" / name)
    for name in ("test_fast.sh", "release_gate.sh", "test_versions.sh", "test_linux_sandbox.sh",
                 "test_replication.sh", "python-stub"):
        stub = repo / "scripts" / name
        stub.write_text(STUB)
        stub.chmod(0o755)
    (repo / "README.md").write_text("one\n")
    (repo / ".gitignore").write_text("build/\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "first")
    return repo


def gate(repo, *args, fail=""):
    env = {**os.environ, "PYTHON": str(repo / "scripts" / "python-stub"), "GATE_STUB_FAIL": fail}
    return subprocess.run(["bash", str(repo / "scripts" / "gate.sh"), *args],
                          capture_output=True, text=True, timeout=120, env=env)


def change(repo, path, text="x\n"):
    (repo / path).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"change {path}")
    return git(repo, "rev-parse", "--short", "HEAD")


def test_without_a_remote_main_it_asks_for_a_base(repo):
    change(repo, "README.md", "two\n")
    done = gate(repo, "--dry-run")
    assert done.returncode == 2
    assert "--base" in done.stderr
    assert "RUN" not in done.stdout


def test_the_default_base_is_the_remote_main(repo):
    first = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/remotes/origin/main", first)
    change(repo, "object_records.py")
    done = gate(repo, "--dry-run")
    assert done.returncode == 0, done.stderr
    assert "origin/main" in done.stdout
    assert "RUN replication: object_records.py matched" in done.stdout
    # github/main wins when both exist
    git(repo, "update-ref", "refs/remotes/github/main", git(repo, "rev-parse", "HEAD"))
    change(repo, "README.md", "three\n")
    done = gate(repo, "--dry-run")
    assert "github/main" in done.stdout
    assert "SKIP replication:" in done.stdout


def test_an_empty_diff_is_refused_not_passed(repo):
    done = gate(repo, "--base", "HEAD")
    assert done.returncode == 2
    assert "nothing changed" in done.stderr
    assert "GATE:" not in done.stdout


def test_a_dirty_tree_is_refused_unless_allowed(repo):
    first = git(repo, "rev-parse", "HEAD")
    sha = change(repo, "README.md", "two\n")
    (repo / "README.md").write_text("uncommitted\n")
    done = gate(repo, "--base", first)
    assert done.returncode == 2
    assert "uncommitted" in done.stderr and "GATE:" not in done.stdout
    done = gate(repo, "--base", first, "--allow-dirty")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "uncommitted changes (--allow-dirty)" in done.stdout
    assert done.stdout.rstrip().endswith(f"GATE: PASS {sha}")


def test_a_run_lists_every_lane_and_passes(repo):
    first = git(repo, "rev-parse", "HEAD")
    sha = change(repo, "object_records.py")
    done = gate(repo, "--base", first)
    assert done.returncode == 0, done.stdout + done.stderr
    out = done.stdout
    assert out.rstrip().endswith(f"GATE: PASS {sha}")
    summary = out[out.index("gate summary"):]
    rows = {line.split()[0]: line.split() for line in summary.splitlines()[2:] if line.split()}
    for lane in ("preflight", "fast", "replay", "3.12", "release", "3.14t", "replication"):
        assert rows[lane][1:4] == ["RUN", "PASS", "0"], rows[lane]
        assert Path(rows[lane][5]).is_file()
    for lane in ("linux",):
        assert rows[lane][1] == "SKIP"
    logs = repo / "build" / "gate" / sha
    assert (logs / "summary.txt").read_text().rstrip().endswith(f"GATE: PASS {sha}")
    full = git(repo, "rev-parse", "HEAD")
    assert f"stub test_versions.sh -c {full} 3.12" in (logs / "3.12.log").read_text()
    assert f"stub test_versions.sh -c {full} 3.14t" in (logs / "3.14t.log").read_text()
    assert "stub test_replication.sh H0" in (logs / "replication.log").read_text()
    assert "-m conformance tests/test_platform_differential.py" in (logs / "replay.log").read_text()
    assert "stub release_gate.sh all" in (logs / "release.log").read_text()
    preflight = (logs / "preflight.log").read_text()
    assert "scripts/changelog_check.py --repo" in preflight
    assert "scripts/sync_app_docs.py --check" in preflight
    assert "changelog_check" not in (logs / "release.log").read_text()


def test_a_failure_stops_the_run_and_fails_the_gate(repo, tmp_path):
    first = git(repo, "rev-parse", "HEAD")
    sha = change(repo, "object_records.py")
    done = gate(repo, "--base", first, "--logs", str(tmp_path / "logs"), fail="test_fast.sh")
    assert done.returncode == 1
    assert done.stdout.rstrip().endswith(f"GATE: FAIL {sha} (lanes: fast replay 3.12 release 3.14t replication)")
    assert "NOT-RUN" in done.stdout
    assert (tmp_path / "logs" / "fast.log").is_file()
    assert not (tmp_path / "logs" / "3.12.log").exists()


def test_keep_going_runs_the_rest(repo):
    first = git(repo, "rev-parse", "HEAD")
    sha = change(repo, "object_records.py")
    done = gate(repo, "--base", first, "--keep-going", fail="python-stub test_replication.sh")
    assert done.returncode == 1
    # The preflight lane runs the changelog and docs checks with Python, so the
    # failing Python fails it too.
    assert done.stdout.rstrip().endswith(f"GATE: FAIL {sha} (lanes: preflight replay replication)")
    assert "NOT-RUN" not in done.stdout
    assert re.search(r"^replay\s+RUN\s+FAIL\s+7\s", done.stdout, re.M)
    assert re.search(r"^3\.12\s+RUN\s+PASS\s+0\s", done.stdout, re.M)


def test_an_older_commit_is_gated_from_a_clean_clone(repo):
    first = git(repo, "rev-parse", "HEAD")
    old = change(repo, "object_sandbox.py")
    change(repo, "scripts/test_fast.sh", STUB + "echo newer\n")
    done = gate(repo, "--base", first, "--commit", old)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "clean clone" in done.stdout
    assert done.stdout.rstrip().endswith(f"GATE: PASS {old}")
    assert re.search(r"^linux\s+RUN\s+PASS", done.stdout, re.M)
    assert re.search(r"^replication\s+SKIP", done.stdout, re.M)       # the later runner change is not in this commit
    assert "newer" not in (repo / "build" / "gate" / old / "fast.log").read_text()


# ---- preflight --------------------------------------------------------------

def test_preflight_runs_first_and_a_bookkeeping_miss_fails_the_gate_at_once(repo):
    first = git(repo, "rev-parse", "HEAD")
    sha = change(repo, "object_records.py")
    done = gate(repo, "--base", first, fail="python-stub")
    assert done.returncode == 1
    out = done.stdout
    assert out.rstrip().endswith(f"GATE: FAIL {sha} (lanes: preflight fast replay 3.12 release 3.14t replication)")
    assert out.index("gate: running preflight") < out.index("gate: preflight FAILED")
    assert "gate: running fast" not in out
    assert re.search(r"^preflight\s+RUN\s+FAIL\s+7\s", out, re.M)
    for lane in ("fast", "replay", "3.12", "release", "3.14t", "replication"):
        assert re.search(rf"^{re.escape(lane)}\s+RUN\s+NOT-RUN", out, re.M), lane
    assert not (repo / "build" / "gate" / sha / "fast.log").exists()


def test_preflight_is_the_first_lane_and_always_runs():
    got = plan(["README.md"])
    assert got["preflight"][0] == "RUN" and got["preflight"][1] == "always"
    assert list(got)[0] == "preflight"
    assert "preflight" in lanes(["docs/README.md"])


# ---- the pass marker --------------------------------------------------------

def marker_dir(repo):
    return Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "gate-pass"


def passed(repo, rev):
    return subprocess.run(["bash", str(repo / "scripts" / "gate_passed.sh"), rev],
                          capture_output=True, text=True, timeout=60).returncode


def test_a_pass_writes_a_marker_named_by_the_full_sha_and_the_helper_sees_it(repo):
    first = git(repo, "rev-parse", "HEAD")
    change(repo, "object_records.py")
    full = git(repo, "rev-parse", "HEAD")
    assert passed(repo, full) == 1
    done = gate(repo, "--base", first)
    assert done.returncode == 0, done.stdout + done.stderr
    marker = marker_dir(repo) / full
    assert marker.is_file()
    assert f"GATE: PASS {full[:7]}" in marker.read_text()
    assert passed(repo, full) == 0
    assert passed(repo, full[:7]) == 0          # a short sha is resolved
    assert passed(repo, first) == 1             # another commit has none
    assert passed(repo, "no-such-commit") == 1


def test_the_marker_is_shared_with_other_worktrees(repo, tmp_path):
    first = git(repo, "rev-parse", "HEAD")
    change(repo, "object_records.py")
    other = tmp_path / "other"
    git(repo, "worktree", "add", "-q", "--detach", str(other), "HEAD")
    full = git(repo, "rev-parse", "HEAD")
    assert gate(repo, "--base", first).returncode == 0
    assert passed(other, full) == 0


def test_a_failure_writes_no_marker(repo):
    first = git(repo, "rev-parse", "HEAD")
    change(repo, "object_records.py")
    full = git(repo, "rev-parse", "HEAD")
    assert gate(repo, "--base", first, fail="test_fast.sh").returncode == 1
    assert not (marker_dir(repo) / full).exists()
    assert passed(repo, full) == 1


def test_paths_from_and_a_dirty_allowed_run_write_no_marker(repo):
    first = git(repo, "rev-parse", "HEAD")
    change(repo, "README.md", "two\n")
    full = git(repo, "rev-parse", "HEAD")
    done = subprocess.run(["bash", str(repo / "scripts" / "gate.sh"), "--paths-from", "-"],
                          input="README.md\n", capture_output=True, text=True, timeout=60)
    assert done.returncode == 0
    assert not marker_dir(repo).exists()
    (repo / "README.md").write_text("dirty\n")
    done = gate(repo, "--base", first, "--allow-dirty")
    assert done.returncode == 0, done.stdout + done.stderr
    assert not (marker_dir(repo) / full).exists()


# ---- the heavy-job lock -----------------------------------------------------

def default_sigint():
    """As a terminal starts a command: INT not ignored. Under the gate this
    test runs in a background job, which inherits INT ignored, and bash cannot
    trap a signal that was ignored when it started."""
    import signal
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def heavy(repo, *cmd, timeout=60, **env):
    return subprocess.Popen(["bash", str(repo / "scripts" / "heavy_lock.sh"), *cmd],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, preexec_fn=default_sigint,
                            env={**os.environ, "HEAVY_LOCK_POLL": "0.1", "HEAVY_LOCK_REPORT": "1", **env})


def lock_dir(repo):
    return Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "gate-lock"


def wait_for(path, seconds=20):
    import time
    end = time.time() + seconds
    while time.time() < end:
        if path.exists():
            return True
        time.sleep(0.05)
    return False


def test_a_second_holder_waits_until_the_first_releases(repo, tmp_path):
    started, go = tmp_path / "started", tmp_path / "go"
    first = heavy(repo, "bash", "-c", f'touch {started}; while [ ! -e {go} ]; do sleep 0.05; done; echo one-done')
    assert wait_for(started)
    assert (lock_dir(repo) / "pid").read_text().strip() == str(first.pid)
    second = heavy(repo, "bash", "-c", f'echo two-ran; test -e {go}')
    import time
    time.sleep(1.5)
    assert second.poll() is None                     # still waiting
    go.write_text("")
    out2, err2 = second.communicate(timeout=30)
    out1, _ = first.communicate(timeout=30)
    assert "one-done" in out1
    assert second.returncode == 0 and "two-ran" in out2   # it ran only after the first left
    assert "waiting for the heavy-job lock, held by pid" in err2
    assert not lock_dir(repo).exists()


def test_a_stale_lock_is_taken_over(repo):
    dead = subprocess.Popen(["true"]); dead.wait()
    lock = lock_dir(repo)
    lock.mkdir()
    (lock / "pid").write_text(f"{dead.pid}\n")
    (lock / "command").write_text("old job\n")
    proc = heavy(repo, "echo", "took-over")
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == 0 and "took-over" in out
    assert "stale lock" in err and "old job" in err
    assert not lock.exists()


def test_the_lock_is_released_when_the_command_fails(repo):
    proc = heavy(repo, "bash", "-c", "exit 5")
    proc.communicate(timeout=30)
    assert proc.returncode == 5
    assert not lock_dir(repo).exists()
    again = heavy(repo, "echo", "free")
    assert again.communicate(timeout=30)[0].strip() == "free"


def test_the_lock_is_released_when_the_holder_is_terminated(repo, tmp_path):
    import signal
    started = tmp_path / "started"
    proc = heavy(repo, "bash", "-c", f"touch {started}; exec sleep 60")
    assert wait_for(started)
    assert lock_dir(repo).exists()
    proc.send_signal(signal.SIGTERM)
    proc.communicate(timeout=30)
    assert not lock_dir(repo).exists()


def test_the_gate_holds_the_lock_while_it_runs_and_a_dry_run_does_not(repo, tmp_path):
    first = git(repo, "rev-parse", "HEAD")
    change(repo, "README.md", "two\n")
    lock = lock_dir(repo)
    lock.mkdir()
    (lock / "pid").write_text(f"{os.getpid()}\n")       # held by a live process: this test
    (lock / "command").write_text("someone's suite\n")
    assert gate(repo, "--base", first, "--dry-run").returncode == 0   # no waiting
    env = {**os.environ, "PYTHON": str(repo / "scripts" / "python-stub"), "HEAVY_LOCK_POLL": "0.1", "HEAVY_LOCK_REPORT": "1"}
    proc = subprocess.Popen(["bash", str(repo / "scripts" / "gate.sh"), "--base", first],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    import time
    time.sleep(1.5)
    assert proc.poll() is None                        # waiting behind the other holder
    shutil.rmtree(lock)
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 0, out + err
    assert "someone's suite" in err
    assert not lock.exists()
    # inside the lock already: the gate does not wait for itself
    lock.mkdir()
    (lock / "pid").write_text(f"{os.getpid()}\n")
    done = subprocess.run(["bash", str(repo / "scripts" / "gate.sh"), "--base", first],
                          capture_output=True, text=True, timeout=60, env={**env, "HEAVY_LOCK_HELD": str(lock_dir(repo))})
    assert done.returncode == 0, done.stdout + done.stderr


def test_an_interrupt_stops_the_command_instead_of_waiting_for_it(repo, tmp_path):
    # The command runs in the background of a non-interactive bash, which
    # ignores INT there: passing the INT on did nothing and Ctrl-C waited for
    # the whole gate. It is passed on as TERM.
    import signal
    import time
    started = tmp_path / "started"
    proc = heavy(repo, "bash", "-c", f"trap 'echo got-term; exit 4' TERM; touch {started}; "
                 "for i in $(seq 100); do sleep 0.2; done; echo finished")
    assert wait_for(started)
    t = time.time()
    proc.send_signal(signal.SIGINT)
    out, _ = proc.communicate(timeout=30)
    assert time.time() - t < 5
    assert "got-term" in out and "finished" not in out
    assert proc.returncode == 130
    assert not lock_dir(repo).exists()


def test_an_old_lock_with_no_pid_file_is_taken_over_and_a_fresh_one_is_waited_on(repo):
    import time
    lock = lock_dir(repo)
    lock.mkdir()
    old = time.time() - 60
    os.utime(lock, (old, old))
    proc = heavy(repo, "echo", "took-over")
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == 0 and "took-over" in out
    assert "stale lock" in err and "no pid file" in err
    assert not lock.exists()
    # a lock made just now may be a holder about to write its pid: wait
    lock.mkdir()
    waiter = heavy(repo, "echo", "ran", HEAVY_LOCK_STALE_EMPTY="3")
    time.sleep(1.5)
    assert waiter.poll() is None
    out, err = waiter.communicate(timeout=30)       # becomes stale after 3 s
    assert "ran" in out and "stale lock" in err


def test_holding_another_checkouts_lock_does_not_skip_this_one(repo):
    # The gate runs the fast suite inside its own lock, and these tests make
    # their own repos: a lock held elsewhere must not let this one through.
    lock = lock_dir(repo)
    lock.mkdir()
    (lock / "pid").write_text(f"{os.getpid()}\n")
    (lock / "command").write_text("a gate\n")
    import time
    waiter = heavy(repo, "echo", "ran", HEAVY_LOCK_HELD="/some/other/checkout/.git/gate-lock")
    time.sleep(1.0)
    assert waiter.poll() is None                      # still waiting
    shutil.rmtree(lock)
    out, err = waiter.communicate(timeout=30)
    assert waiter.returncode == 0 and "ran" in out, out + err
    # but holding THIS lock does skip it
    lock.mkdir()
    (lock / "pid").write_text(f"{os.getpid()}\n")
    inside = heavy(repo, "echo", "inside", HEAVY_LOCK_HELD=str(lock))
    out, err = inside.communicate(timeout=10)
    assert inside.returncode == 0 and "inside" in out, out + err
    shutil.rmtree(lock)
