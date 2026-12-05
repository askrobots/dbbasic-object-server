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

ALWAYS = {"fast", "replay", "3.12", "release"}
OPTIONAL = {"3.14t", "linux", "replication"}
EVERYTHING = ALWAYS | OPTIONAL

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")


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
    for lane in ("fast", "replay", "3.12", "release", "3.14t", "replication"):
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
    release = (logs / "release.log").read_text()
    assert "stub release_gate.sh all" in release
    assert "scripts/changelog_check.py --repo" in release
    assert "scripts/sync_app_docs.py --check" in release


def test_a_failure_stops_the_run_and_fails_the_gate(repo, tmp_path):
    first = git(repo, "rev-parse", "HEAD")
    sha = change(repo, "object_records.py")
    done = gate(repo, "--base", first, "--logs", str(tmp_path / "logs"), fail="python-stub")
    assert done.returncode == 1
    assert done.stdout.rstrip().endswith(f"GATE: FAIL {sha} (lanes: replay 3.12 release 3.14t replication)")
    assert "NOT-RUN" in done.stdout
    assert (tmp_path / "logs" / "fast.log").is_file()
    assert not (tmp_path / "logs" / "3.12.log").exists()


def test_keep_going_runs_the_rest(repo):
    first = git(repo, "rev-parse", "HEAD")
    sha = change(repo, "object_records.py")
    done = gate(repo, "--base", first, "--keep-going", fail="python-stub test_replication.sh")
    assert done.returncode == 1
    # The release lane runs the changelog and docs checks with Python, so the
    # failing Python fails it too.
    assert done.stdout.rstrip().endswith(f"GATE: FAIL {sha} (lanes: replay release replication)")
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
