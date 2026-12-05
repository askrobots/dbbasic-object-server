"""The push gate's remote lanes (scripts/gate.sh with a runner config, and
scripts/gate_runner.sh on the runner) never turn a lane that did not run, ran
the wrong commit, or lost its exit status into a pass.

No network: a fake `ssh` first on PATH runs the remote command here, in a
per-destination home directory with a clean environment, the way sshd would.
`git push` goes through the same fake (GIT_SSH_COMMAND), so the commit really
travels into the runner's mirror and the runner script really checks it out.
The fake can also play an unreachable host, a connection lost mid-lane, a
session that exits 0 without the runner's last line, and a runner whose
checkout lands on the wrong commit.
"""

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from test_gate_rules import GATE, ROOT, RULES, default_sigint, git

pytestmark = pytest.mark.skipif(shutil.which("bash") is None or shutil.which("git") is None,
                                reason="bash or git not installed")

# A lane stub that can be told to fail or to take its time.
STUB = """#!/usr/bin/env bash
echo "stub $(basename "$0") $*"
printf 'noise:\033[2J\007:end\n'      # control characters a log may hold
nap="${GATE_STUB_SLEEP:-0}"
[ -n "${GATE_STUB_SLOW:-}" ] && case " $GATE_STUB_SLOW " in *" $(basename "$0") "*) ;; *) nap=0;; esac
sleep "$nap" & sleeper=$!
trap 'kill $sleeper; exit 143' TERM
wait $sleeper
case " ${GATE_STUB_FAIL:-} " in *" $(basename "$0") "*) exit 7;; esac
echo "OK: stub $(basename "$0") done"
exit 0
"""

FAKE_SSH = r"""#!/usr/bin/env bash
# A stand-in for ssh: options, then the destination, then the command.
printf '%s\n' "--- argv" "$@" >> "$FAKE_SSH_LOG.argv"
while [ $# -gt 0 ]; do
  case "$1" in
    --) shift; break;;
    -n) exec < /dev/null; shift;;
    -o|-p|-i|-l|-F) shift 2;;
    -*) shift;;
    *) break;;
  esac
done
dest="$1"; shift
cmd="$*"
echo "$dest $cmd" >> "$FAKE_SSH_LOG"
case "$dest" in
  *unreachable*) echo "ssh: connect to host ${dest#*@} port 22: Operation timed out" >&2; exit 255;;
esac
home="$FAKE_RUNNERS/$dest"; mkdir -p "$home"; cd "$home" || exit 255
path="$FAKE_BIN:/usr/bin:/bin:/usr/sbin:/sbin"
[ -n "${FAKE_TAMPER:-}" ] && path="$FAKE_TAMPER_BIN:$path"
remote() {
  env -i HOME="$home" PATH="$path" GATE_STUB_FAIL="${FAKE_REMOTE_FAIL:-}" \
    GATE_STUB_SLEEP="${FAKE_REMOTE_SLEEP:-0}" bash -c "$cmd"
}
# Killed, this "connection" just goes away, as a real one does: the remote
# command is left running, re-parented, for the runner's watchdog to find.
trap 'exit 255' TERM INT
case "$cmd" in
  *gate_runner.sh\ logs\ *)
    if [ -n "${FAKE_EVIL_TAR:-}" ]; then cat "$FAKE_EVIL_TAR"; exit 0; fi;;
  *gate_runner.sh\ run\ *)
    if [ -n "${FAKE_SSH_DIE:-}" ]; then
      echo "gate-runner: starting"; echo "Connection to ${dest#*@} closed by remote host." >&2; exit 255
    fi
    if [ -n "${FAKE_SSH_TRUNCATE:-}" ]; then
      remote | grep -v '^gate-runner: .* exit '; exit 0
    fi;;
esac
env -i HOME="$home" PATH="$path" GATE_STUB_FAIL="${FAKE_REMOTE_FAIL:-}" \
  GATE_STUB_SLEEP="${FAKE_REMOTE_SLEEP:-0}" bash -c "$cmd" <&0 &      # <&0: keep stdin (git push uses it)
wait $!
"""

# On a tampered runner, `git checkout --detach X` lands on X's parent.
TAMPER_GIT = """#!/usr/bin/env bash
args=(); prev=""
for a in "$@"; do
  [ "$prev" = --detach ] && a="$a~1"
  args+=("$a"); prev="$a"
done
exec "{git}" "${{args[@]}}"
"""


@pytest.fixture
def world(tmp_path):
    """A throwaway repository with stub lanes, a fake ssh, and two fake runners."""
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
    base = git(repo, "rev-parse", "HEAD")
    (repo / "object_records.py").write_text("x\n")           # turns on 3.14t and replication
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "records")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "ssh").write_text(FAKE_SSH)
    (fake_bin / "docker").write_text("#!/bin/sh\nexit 0\n")
    for f in fake_bin.iterdir():
        f.chmod(0o755)
    real_git = shutil.which("git")
    os.symlink(real_git, fake_bin / "git")
    # The runner's PATH is only this directory and the system ones: bring
    # python3 along wherever it lives here (/usr/local/bin in a python image).
    python3 = shutil.which("python3")
    if python3 is None:
        pytest.skip("python3 not installed")
    os.symlink(python3, fake_bin / "python3")
    tamper = tmp_path / "tamper"
    tamper.mkdir()
    (tamper / "git").write_text(TAMPER_GIT.format(git=real_git))
    (tamper / "git").chmod(0o755)

    config = tmp_path / "gate-runners"
    config.write_text("""# made-up hosts: the fake ssh plays them
runner a lab@runner-a.example -p 2222 -i ~/.ssh/lab_key -o IdentitiesOnly=yes
runner b lab@runner-b.example -p 2222
lane 3.12 a
lane 3.14t a
lane replication b
shards a 24
""")
    env = {**os.environ,
           "PATH": f"{fake_bin}:{os.environ['PATH']}",
           "PYTHON": str(repo / "scripts" / "python-stub"),
           "GATE_RUNNERS": str(config), "GATE_STUB_FAIL": "", "GATE_STUB_SLEEP": "0",
           "FAKE_SSH_LOG": str(tmp_path / "ssh.log"), "FAKE_RUNNERS": str(tmp_path / "runners"),
           "FAKE_BIN": str(fake_bin), "FAKE_TAMPER_BIN": str(tamper)}
    for k in ("HEAVY_LOCK_HELD", "FAKE_SSH_DIE", "FAKE_SSH_TRUNCATE", "FAKE_TAMPER",
              "FAKE_REMOTE_FAIL", "FAKE_REMOTE_SLEEP"):
        env.pop(k, None)
    return {"repo": repo, "base": base, "env": env, "config": config, "tmp": tmp_path,
            "sha": git(repo, "rev-parse", "HEAD"), "short": git(repo, "rev-parse", "--short", "HEAD")}


def gate(w, *args, **env):
    return subprocess.run(["bash", str(w["repo"] / "scripts" / "gate.sh"), "--base", w["base"], *args],
                          capture_output=True, text=True, timeout=180, env={**w["env"], **env})


def rows(out):
    summary = out[out.index("gate summary"):]
    return {line.split()[0]: line for line in summary.splitlines()[2:]
            if line.split() and not line.startswith(("GATE:", "FALLBACK:", "NOTE:"))}


def marker(w):
    common = Path(git(w["repo"], "rev-parse", "--path-format=absolute", "--git-common-dir"))
    return common / "gate-pass" / w["sha"]


def runner_dirs(w, dest):
    home = w["tmp"] / "runners" / dest / "gate-runs"
    return sorted(p.name for p in home.glob("run-*")) if home.exists() else []


def ssh_log(w):
    p = w["tmp"] / "ssh.log"
    return p.read_text() if p.exists() else ""


def test_remote_lanes_pass_with_the_runners_exit_status_and_logs(world):
    w = world
    done = gate(w)
    out = done.stdout
    assert done.returncode == 0, out + done.stderr
    assert out.rstrip().endswith(f"GATE: PASS {w['short']}")
    r = rows(out)
    assert re.search(r"RUN\s+PASS\s+0\s.*3\.12\.log \(runner a\)$", r["3.12"]), r["3.12"]
    assert re.search(r"RUN\s+PASS\s+0\s.*3\.14t\.log \(runner a\)$", r["3.14t"]), r["3.14t"]
    assert re.search(r"RUN\s+PASS\s+0\s.*replication\.log \(runner b\)$", r["replication"])
    assert "(runner" not in r["fast"] and "(runner" not in r["preflight"]
    assert "gate: 3.12 runs on runner a" in out
    assert "gate: replication passed in" in out and "on runner b: OK: stub test_replication.sh done" in out
    logs = w["repo"] / "build" / "gate" / w["short"]
    text = (logs / "3.12.log").read_text()
    # The lane ran the commit under test, verified, and said so last.
    assert f"stub test_versions.sh -j 24 -c {w['sha']} 3.12" in text
    assert text.rstrip().splitlines()[-1] == f"gate-runner: 3.12 exit 0 at {w['sha']}"
    assert "stub test_replication.sh H0" in (logs / "replication.log").read_text()
    # The commit reached the runners through git, and the run directories are gone.
    assert "git-receive-pack 'gate-runs/repo.git'" in ssh_log(w)
    assert runner_dirs(w, "lab@runner-a.example") == [] and runner_dirs(w, "lab@runner-b.example") == []
    assert marker(w).is_file()


def test_a_remote_failure_keeps_its_exit_status_and_writes_no_marker(world):
    w = world
    done = gate(w, "--keep-going", FAKE_REMOTE_FAIL="test_versions.sh")
    out = done.stdout
    assert done.returncode == 1
    assert out.rstrip().endswith(f"GATE: FAIL {w['short']} (lanes: 3.12 3.14t)")
    r = rows(out)
    assert re.search(r"RUN\s+FAIL\s+7\s", r["3.12"]) and re.search(r"RUN\s+FAIL\s+7\s", r["3.14t"])
    assert re.search(r"RUN\s+PASS\s+0\s", r["replication"])
    assert "gate: 3.12 FAILED (exit 7)" in out and "on runner a" in out
    assert not marker(w).exists()


def test_the_runner_refuses_a_checkout_that_is_not_the_commit(world):
    w = world
    done = gate(w, "--keep-going", FAKE_TAMPER="1")
    out = done.stdout
    assert done.returncode == 1
    for lane in ("3.12", "3.14t", "replication"):
        assert re.search(r"RUN\s+FAIL\s+3\s", rows(out)[lane]), rows(out)[lane]
    text = (w["repo"] / "build" / "gate" / w["short"] / "3.12.log").read_text()
    assert f"REFUSED: the checkout's HEAD is {git(w['repo'], 'rev-parse', 'HEAD~1')}, not {w['sha']}" in text
    assert "stub test_versions.sh" not in text                   # the lane never ran
    assert not marker(w).exists()


def test_an_unreachable_runner_sends_its_lanes_here_and_says_why(world):
    w = world
    w["config"].write_text(w["config"].read_text().replace("lab@runner-b.example", "lab@unreachable.example"))
    done = gate(w)
    out = done.stdout
    assert done.returncode == 0, out + done.stderr
    r = rows(out)
    assert r["replication"].rstrip().endswith("replication.log")     # here: no runner named
    assert "(runner a)" in r["3.12"]
    assert re.search(r"^FALLBACK: replication ran here, not on a runner: runner b \(lab@unreachable.example\) "
                     r"could not be used: .*Operation timed out \(ssh exit 255\)$", out, re.M), out
    assert "gate: FALLBACK: replication runs here" in out
    # It really ran here: the local stub's output, with the commit and no runner report.
    text = (w["repo"] / "build" / "gate" / w["short"] / "replication.log").read_text()
    assert "stub test_replication.sh H0" in text and "gate-runner:" not in text
    assert out.rstrip().endswith(f"GATE: PASS {w['short']}")


def test_a_runner_lost_mid_lane_fails_the_lane_never_passes_it(world):
    w = world
    done = gate(w, "--keep-going", FAKE_SSH_DIE="1")
    out = done.stdout
    assert done.returncode == 1
    assert out.rstrip().endswith(f"GATE: FAIL {w['short']} (lanes: 3.12 3.14t replication)")
    assert re.search(r"RUN\s+FAIL\s+255\s", rows(out)["3.12"])
    assert "lost the connection to runner a (ssh exit 255) before the lane finished" in out
    assert not marker(w).exists()


def test_ssh_exit_0_without_the_runners_last_line_is_not_a_pass(world):
    w = world
    done = gate(w, "--keep-going", FAKE_SSH_TRUNCATE="1")
    out = done.stdout
    assert done.returncode == 1
    assert re.search(r"RUN\s+FAIL\s+1\s", rows(out)["replication"])
    assert "ssh exited 0, but the runner's last line was not" in out
    assert not marker(w).exists()


def test_a_local_failure_stops_the_remote_lanes_and_keep_going_lets_them_finish(world):
    w = world
    done = gate(w, GATE_STUB_FAIL="test_fast.sh", FAKE_REMOTE_SLEEP="20")
    out = done.stdout
    assert done.returncode == 1
    r = rows(out)
    assert re.search(r"RUN\s+FAIL\s+7\s", r["fast"])
    for lane in ("3.12", "3.14t", "replication"):
        assert re.search(r"RUN\s+STOPPED\s", r[lane]), r[lane]
    for lane in ("replay", "release"):
        assert re.search(r"RUN\s+NOT-RUN\s", r[lane]), r[lane]
    assert out.rstrip().endswith(f"GATE: FAIL {w['short']} (lanes: fast replay 3.12 release 3.14t replication)")
    assert runner_dirs(w, "lab@runner-a.example") == []
    assert not marker(w).exists()

    done = gate(w, "--keep-going", GATE_STUB_FAIL="test_fast.sh", FAKE_REMOTE_SLEEP="1")
    out = done.stdout
    assert out.rstrip().endswith(f"GATE: FAIL {w['short']} (lanes: fast)")
    for lane in ("3.12", "3.14t", "replication", "replay", "release"):
        assert re.search(r"RUN\s+PASS\s+0\s", rows(out)[lane]), lane


def test_a_remote_failure_stops_the_rest(world):
    w = world
    done = gate(w, FAKE_REMOTE_FAIL="test_replication.sh", FAKE_REMOTE_SLEEP="0")
    out = done.stdout
    assert done.returncode == 1
    assert re.search(r"RUN\s+FAIL\s+7\s", rows(out)["replication"])
    assert "PASS" not in out.splitlines()[-1]
    assert not marker(w).exists()


def test_remote_lanes_run_beside_each_other_and_the_local_lanes(world):
    w = world
    start = time.time()
    done = gate(w, FAKE_REMOTE_SLEEP="4")
    assert done.returncode == 0, done.stdout + done.stderr
    # Three remote lanes of 4 s each, one after another, would take 12 s.
    assert time.time() - start < 11
    assert done.stdout.index("gate: running 3.12 on runner a") < done.stdout.index("gate: fast passed")


def test_a_broken_config_or_a_lane_that_cannot_go_runs_here_with_the_reason(world):
    w = world
    w["config"].write_text("runner a lab@runner-a.example\nlane 3.12 a\nlane 3.14t c\nlane fast a\n")
    done = gate(w, "--dry-run")
    out = done.stdout
    assert done.returncode == 0
    assert "gate: 3.12 would run on runner a" in out
    assert re.search(r"FALLBACK: 3\.14t would run here, not on a runner: .*line 3: no runner named c", out)
    assert re.search(r"FALLBACK: fast would run here, not on a runner: .*line 4: only 3\.12 3\.14t linux "
                     r"replication can run on a runner", out)
    assert ssh_log(w) == ""                                        # a dry run contacts nobody

    w["config"].write_text("runner a lab@runner-a.example\nlane 3.12 a\nnonsense here\n")
    done = gate(w)
    out = done.stdout
    assert done.returncode == 0, out + done.stderr
    assert re.search(r"^FALLBACK: 3\.12 ran here, not on a runner: the runner config is broken: .*line 3: "
                     r"unknown keyword 'nonsense'", out, re.M), out
    assert "(runner" not in out
    assert ssh_log(w) == ""


def test_local_flag_and_no_config_run_everything_here(world):
    w = world
    done = gate(w, "--local")
    assert done.returncode == 0
    assert "on runner" not in done.stdout and "(runner" not in done.stdout and ssh_log(w) == ""
    done = gate(w, GATE_RUNNERS=str(w["tmp"] / "no-such-file"))
    assert done.returncode == 0
    assert "on runner" not in done.stdout and "(runner" not in done.stdout
    assert "FALLBACK" not in done.stdout and ssh_log(w) == ""


def test_an_older_commit_is_checked_out_on_the_runner_with_heads_lane_scripts(world):
    w = world
    old_full = w["sha"]
    (w["repo"] / "scripts" / "test_versions.sh").write_text(STUB.replace("stub ", "newer-stub "))
    git(w["repo"], "commit", "-q", "-am", "newer versions runner")
    head = git(w["repo"], "rev-parse", "HEAD")
    done = gate(w, "--commit", old_full)
    out = done.stdout
    assert done.returncode == 0, out + done.stderr
    text = (w["repo"] / "build" / "gate" / w["short"] / "3.12.log").read_text()
    assert f"lane scripts from {head}, testing {old_full}" in text
    assert f"newer-stub test_versions.sh -j 24 -c {old_full} 3.12" in text
    assert text.rstrip().splitlines()[-1] == f"gate-runner: 3.12 exit 0 at {old_full}"


@pytest.mark.skipif(shutil.which("pgrep") is None, reason="pgrep not installed (the gate finds a lane's processes with it)")
def test_stopping_the_gate_stops_every_lane_here_and_on_the_runners(world):
    import signal
    w = world
    env = {**w["env"], "GATE_STUB_SLEEP": "60", "GATE_STUB_SLOW": "test_fast.sh", "FAKE_REMOTE_SLEEP": "60"}
    proc = subprocess.Popen(["bash", str(w["repo"] / "scripts" / "gate.sh"), "--base", w["base"]],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                            preexec_fn=default_sigint)
    logs = w["repo"] / "build" / "gate" / w["short"]
    end = time.time() + 60
    while time.time() < end:
        ready = [p for p in (logs / "fast.log", logs / "3.12.log", logs / "replication.log")
                 if p.exists() and "stub" in p.read_text()]
        if len(ready) == 3:
            break
        time.sleep(0.2)
    else:
        proc.kill()
        pytest.fail("the lanes never started")
    t = time.time()
    proc.send_signal(signal.SIGINT)                  # Ctrl-C
    out, err = proc.communicate(timeout=60)
    assert time.time() - t < 15, out + err
    assert proc.returncode != 0 and "GATE: PASS" not in out
    left = ""
    end = time.time() + 10                           # the runner's watchdog polls every second
    while time.time() < end:
        left = subprocess.run(["pgrep", "-fl", str(w["tmp"])], capture_output=True, text=True).stdout
        if not left.strip():
            break
        time.sleep(0.5)
    assert left.strip() == "", left
    assert runner_dirs(w, "lab@runner-a.example") == [] and runner_dirs(w, "lab@runner-b.example") == []
    assert not marker(w).exists()


# ---- what a runner sends is not trusted ---------------------------------------

def _evil_tar(path, kind, victim):
    import io
    import tarfile
    with tarfile.open(path, "w") as tar:
        def add_dir(name):
            info = tarfile.TarInfo(name)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            tar.addfile(info)
        def add_file(name, data=b"x\n"):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        add_dir("./versions")
        add_dir("./versions/3.12")
        add_file("./versions/3.12/run.log")
        if kind == "symlink":            # the reviewer's case: a name the gate writes next
            info = tarfile.TarInfo("./3.12.log.tmp")
            info.type = tarfile.SYMTYPE
            info.linkname = str(victim)
            tar.addfile(info)
        elif kind == "symlink-inside":   # a link even within the lane's own directory
            info = tarfile.TarInfo("./versions/3.12/shards")
            info.type = tarfile.SYMTYPE
            info.linkname = str(victim.parent)
            tar.addfile(info)
        elif kind == "hardlink":
            info = tarfile.TarInfo("./versions/3.12/hard")
            info.type = tarfile.LNKTYPE
            info.linkname = str(victim)
            tar.addfile(info)
        elif kind == "outside":
            add_file("./summary.txt", b"GATE: PASS forged\n")
        elif kind == "dotdot":
            add_file("./versions/3.12/../../../victim.txt", b"overwritten\n")


@pytest.mark.parametrize("kind,reason", [
    ("symlink", "'./3.12.log.tmp' is a symlink"),
    ("symlink-inside", "'./versions/3.12/shards' is a symlink"),
    ("hardlink", "is a hard link"),
    ("outside", "'./summary.txt' is not within versions/3.12/"),
    ("dotdot", "is outside the log directory"),
])
def test_a_runner_cannot_write_outside_its_logs_and_its_lane_fails(world, kind, reason):
    w = world
    victim = w["tmp"] / "victim.txt"
    victim.write_text("precious\n")
    archive = w["tmp"] / "evil.tar"
    _evil_tar(archive, kind, victim)
    done = gate(w, "--keep-going", FAKE_EVIL_TAR=str(archive))
    out = done.stdout
    assert victim.read_text() == "precious\n"
    assert done.returncode == 1
    assert re.search(r"RUN\s+FAIL\s+1\s", rows(out)["3.12"]), rows(out)["3.12"]
    assert f"refused the runner's log archive: " in out and reason in out, out
    logs = w["repo"] / "build" / "gate" / w["short"]
    assert not (logs / "3.12.log.tmp").is_symlink() and not (logs / "versions" / "3.12" / "run.log").exists()
    assert "GATE: PASS forged" not in (logs / "summary.txt").read_text()
    assert out.rstrip().splitlines()[-1].startswith(f"GATE: FAIL {w['short']}")
    assert not marker(w).exists()


def test_a_well_formed_archive_lands_in_the_local_layout(world):
    w = world
    w["config"].write_text("runner a lab@runner-a.example\nlane 3.12 a\n")   # the archive is 3.12's
    archive = w["tmp"] / "good.tar"
    _evil_tar(archive, "none", w["tmp"] / "unused")
    done = gate(w, FAKE_EVIL_TAR=str(archive))
    assert done.returncode == 0, done.stdout + done.stderr
    assert (w["repo"] / "build" / "gate" / w["short"] / "versions" / "3.12" / "run.log").read_text() == "x\n"


def test_control_characters_from_a_lane_are_not_printed(world):
    w = world
    done = gate(w, "--keep-going", FAKE_REMOTE_FAIL="test_versions.sh", GATE_STUB_FAIL="test_fast.sh")
    assert "noise:[2J:end" in done.stdout                       # the line is shown, ESC and BEL gone...
    assert "\x1b" not in done.stdout and "\x07" not in done.stdout   # ...without its escapes
    text = (w["repo"] / "build" / "gate" / w["short"] / "3.12.log").read_text()
    assert "\x1b[2J" in text                                    # the log itself is left as it came


def test_runner_names_that_would_collide_and_option_like_destinations_are_refused(world):
    w = world
    for line, why in [
        ("runner ci-a lab@runner-a.example", "a runner name is letters, digits and _ (got: ci-a)"),
        ("runner a -oProxyCommand=touch$IFS/tmp/x", "the destination may not start with -"),
    ]:
        w["config"].write_text(line + "\nlane 3.12 a\nlane 3.12 ci_a\n" if "ci-a" in line else line + "\nlane 3.12 a\n")
        done = gate(w, "--dry-run")
        assert done.returncode == 0
        assert re.search(r"FALLBACK: 3\.12 would run here, not on a runner: the runner config is broken: .*"
                         + re.escape(why), done.stdout), done.stdout


def test_the_push_and_ssh_get_the_same_words_and_the_destination_comes_after_dashdash(world):
    w = world
    w["config"].write_text("runner a lab@runner-a.example -o SetEnv=X=a;b$HOME -i ~/.ssh/k\nlane 3.12 a\n")
    done = gate(w)
    assert done.returncode == 0, done.stdout + done.stderr
    calls = (w["tmp"] / "ssh.log.argv").read_text().split("--- argv\n")[1:]
    push = [c.splitlines() for c in calls if "git-receive-pack" in c]
    plain = [c.splitlines() for c in calls if "gate_runner.sh run" in c]
    assert push and plain
    home_key = os.path.join(os.environ["HOME"], ".ssh/k")
    for argv in push + plain:
        assert "SetEnv=X=a;b$HOME" in argv and home_key in argv, argv   # not split, not expanded
    assert plain[0][plain[0].index("lab@runner-a.example") - 1] == "--"
    # Only this run's refs are pushed: nothing shared that two gates could fight over.
    refs = subprocess.run(["git", "-C", str(w["tmp"] / "runners" / "lab@runner-a.example" / "gate-runs" / "repo.git"),
                           "for-each-ref", "--format=%(refname)"], capture_output=True, text=True).stdout
    assert "refs/gate/last" not in refs
