"""Is this server still doing its own work?

The agents board answered that for EXTERNAL agents and nobody was asking
it of the box itself. The evidence was already on disk: every scheduled
execution writes a scheduler_runs row (object_id, started_at, ok,
duration_ms, error), so "did the runner pass run in the last minute" has
been answerable all along -- just never surfaced.

So this is a fold, not a new heartbeat, and that is the design decision
worth defending. Adding a writer that stamped "the daemon is alive"
beside a log that already proves it would be a second, WEAKER account of
the same fact: a heartbeat says a process reached the line that writes
heartbeats, while a scheduler_runs row says the actual work ran and
whether it worked.
"""

import pytest

import object_agents

NOW = "2026-07-31T14:00:00Z"


def run(object_id, started_at, *, ok="true", error="", duration_ms="10"):
    return {"object_id": object_id, "started_at": started_at, "ok": ok,
            "error": error, "duration_ms": duration_ms}


def task(object_id, *, schedule="* * * * *", status="active"):
    return {"object_id": object_id, "schedule": schedule, "status": status}


def fold(runs, tasks=None, **kw):
    return object_agents.worker_liveness(runs, tasks=tasks, now=NOW, **kw)


def by_id(result, object_id):
    return next(w for w in result["workers"] if w["object_id"] == object_id)


def test_a_pass_that_just_ran_is_live():
    result = fold([run("system_template_runner", "2026-07-31T13:59:30Z")])
    assert by_id(result, "system_template_runner")["liveness"] == "live"
    assert by_id(result, "system_template_runner")["last_run_ago"]


def test_a_pass_that_stopped_hours_ago_is_lost():
    result = fold([run("system_run_sweeper", "2026-07-31T09:00:00Z")])
    assert by_id(result, "system_run_sweeper")["liveness"] == "lost"


def test_only_the_most_recent_run_decides():
    """The log is append-only and full of history; liveness is about the
    newest row, not the first one found."""
    result = fold([run("p", "2026-07-30T01:00:00Z"),
                   run("p", "2026-07-31T13:59:00Z"),
                   run("p", "2026-07-31T02:00:00Z")])
    assert by_id(result, "p")["liveness"] == "live"


def test_a_task_that_has_never_run_is_visible_at_all():
    """THE case a fold over the run log cannot see by itself: an object
    with no rows is an ABSENCE, and absences are invisible to a fold over
    presences. A pass somebody scheduled that has quietly done nothing
    since the day it was added is the failure most worth catching."""
    result = fold([], tasks=[task("system_never_ran", schedule="0 4 * * *")])
    assert by_id(result, "system_never_ran")["liveness"] == "never"
    assert by_id(result, "system_never_ran")["schedule"] == "0 4 * * *"


def test_a_task_an_operator_switched_off_is_not_a_problem():
    """Same distinction liveness() draws for a paused agent: it is not
    silent, it is off, and rendering it as lost manufactures an alarm out
    of somebody's own decision."""
    result = fold([run("p", "2026-07-30T01:00:00Z")],
                  tasks=[task("p", status="paused")])
    assert by_id(result, "p")["liveness"] == "paused"


def test_a_pass_that_ran_and_threw_is_live_AND_failing():
    """The state a liveness badge alone would render as healthy, and it
    is worse than lost: the daemon is fine, the work is broken."""
    result = fold([run("p", "2026-07-31T13:59:00Z", ok="false",
                       error="boom")])
    row = by_id(result, "p")
    assert row["liveness"] == "live"
    assert row["failing"] is True
    assert row["last_error"] == "boom"
    assert result["failing"] == ["p"]


def test_an_error_string_alone_counts_as_failing():
    """ok can be absent on older rows; an error message is evidence
    enough and must not be shrugged off because a column was blank."""
    row = by_id(fold([run("p", "2026-07-31T13:59:00Z", ok="", error="nope")]), "p")
    assert row["failing"] is True


def test_worst_comes_first_and_failures_outrank_healthy_peers():
    """A board exists to surface what needs attention."""
    result = fold(
        [run("healthy", "2026-07-31T13:59:00Z"),
         run("broken", "2026-07-31T13:59:00Z", ok="false", error="x"),
         run("gone", "2026-07-31T01:00:00Z")],
        tasks=[task("unstarted")])
    order = [w["object_id"] for w in result["workers"]]
    assert order.index("unstarted") < order.index("healthy")
    assert order.index("gone") < order.index("healthy")
    assert order.index("broken") < order.index("healthy")


def test_the_declared_schedule_rides_along_for_context():
    """"lost" means nothing without knowing it was supposed to run
    minutely rather than yearly."""
    result = fold([run("p", "2026-07-31T09:00:00Z")],
                  tasks=[task("p", schedule="*/10 * * * *")])
    assert by_id(result, "p")["schedule"] == "*/10 * * * *"


def test_counts_and_totals_summarize_the_board():
    result = fold([run("a", "2026-07-31T13:59:00Z"),
                   run("b", "2026-07-31T01:00:00Z")],
                  tasks=[task("c")])
    assert result["total"] == 3
    assert result["live"] == 1
    assert result["counts"]["never"] == 1


def test_an_empty_box_folds_to_nothing_rather_than_erroring():
    assert fold([], tasks=[]) == {"workers": [], "counts": {}, "live": 0,
                                  "total": 0, "failing": []}


def test_the_liveness_rule_is_the_SAME_one_agents_use():
    """Two rules that could drift apart is how one board starts lying, so
    a worker and an agent that have both been silent for the same
    interval must get the same verdict."""
    silent = "2026-07-31T13:40:00Z"
    worker = by_id(fold([run("p", silent)]), "p")["liveness"]
    agent = object_agents.liveness({"status": "active", "heartbeat_at": silent},
                                   now=NOW)
    assert worker == agent


# --- timestamp forms: the bug that only real data had -------------------------

def test_an_offset_aware_stamp_is_not_silently_aged():
    """THE live bug, and the quiet half of it.

    The board had only ever seen timestamps the heartbeat action writes,
    which end in `Z`. scheduler_runs writes `+00:00`, and the module's
    lexicographic ISO comparison is WRONG across the two forms: "+"
    (0x2B) sorts below "Z" (0x5A), so the same instant in the offset form
    reads as OLDER. A worker that had just run could be reported stale,
    and no fixture using one format could ever catch it.
    """
    assert "2026-07-31T14:00:00+00:00" < "2026-07-31T14:00:00Z"   # the hazard

    just_ran = object_agents.liveness(
        {"status": "active", "heartbeat_at": "2026-07-31T13:59:00+00:00"},
        now=NOW)
    assert just_ran == "live"


def test_the_two_forms_of_the_same_instant_agree():
    """Agreement is the property, whatever the verdict happens to be --
    30 minutes past a 15-minute window is legitimately `stale`, and both
    spellings of that instant must say so identically."""
    verdicts = {object_agents.liveness(
        {"status": "active", "heartbeat_at": stamp}, now=NOW)
        for stamp in ("2026-07-31T13:30:00Z", "2026-07-31T13:30:00+00:00")}
    assert verdicts == {"stale"}

    fresh = {object_agents.liveness(
        {"status": "active", "heartbeat_at": stamp}, now=NOW)
        for stamp in ("2026-07-31T13:59:00Z", "2026-07-31T13:59:00+00:00")}
    assert fresh == {"live"}


def test_a_real_scheduler_runs_stamp_folds(tmp_path=None):
    """Copied verbatim off the live box, microseconds and all -- the
    shape that produced 'can't subtract offset-naive and offset-aware
    datetimes' on a page that had passed every test."""
    result = fold([run("system_invoice_aging", "2026-07-31T13:59:27.944184+00:00")])
    row = by_id(result, "system_invoice_aging")
    assert row["liveness"] == "live"
    assert row["last_run_ago"].endswith("ago") or row["last_run_ago"] == "just now"


def test_an_odd_fractional_precision_still_parses():
    """Writers emit whatever fractional digits they emit; the stamp still
    parses."""
    assert object_agents.relative_time("2026-07-31T13:00:00.9+00:00", NOW) \
        == "1 hour ago" or "minutes ago" in object_agents.relative_time(
            "2026-07-31T13:00:00.9+00:00", NOW)


def test_an_unparseable_stamp_degrades_rather_than_raising():
    assert object_agents.relative_time("not a date", NOW) == "not a date"
    assert object_agents.liveness(
        {"status": "active", "heartbeat_at": "not a date"}, now=NOW) == "never"


# --- silence only means something against a schedule --------------------------

def test_a_daily_pass_seven_hours_quiet_is_not_lost():
    """THE false alarm the live board produced on its first deploy: ten
    of fourteen passes reported `lost` for the crime of being daily. A
    cron that fires at 06:55 and last ran seven hours ago is not lost, it
    is waiting -- and a board that says otherwise is one an operator
    learns to ignore."""
    result = fold([run("nightly", "2026-07-31T06:55:00Z")],
                  tasks=[task("nightly", schedule="55 6 * * *")])
    assert by_id(result, "nightly")["liveness"] == "live"


def test_a_minutely_pass_ten_minutes_quiet_IS_a_problem():
    """The same silence, the opposite verdict. The schedule is what tells
    them apart, which is the whole point of judging against cadence."""
    result = fold([run("minutely", "2026-07-31T13:50:00Z")],
                  tasks=[task("minutely", schedule="* * * * *")])
    assert by_id(result, "minutely")["liveness"] in ("stale", "lost")


def test_a_daily_pass_genuinely_missing_for_days_is_still_caught():
    """Cadence-relative must not mean unfalsifiable."""
    result = fold([run("nightly", "2026-07-20T06:55:00Z")],
                  tasks=[task("nightly", schedule="55 6 * * *")])
    assert by_id(result, "nightly")["liveness"] == "lost"


def test_a_pass_may_miss_a_firing_or_two_before_anyone_is_told():
    """Cron drift, a long previous pass and a restart are ordinary. A
    board that shouts on the first missed beat is noise."""
    result = fold([run("minutely", "2026-07-31T13:58:00Z")],
                  tasks=[task("minutely", schedule="* * * * *")])
    assert by_id(result, "minutely")["liveness"] == "live"


def test_the_verdict_carries_what_it_was_judged_by():
    """"lost" means nothing without knowing the thing was expected
    minutely rather than monthly -- the same reason a quality score
    states its method."""
    result = fold([run("p", "2026-07-31T13:59:00Z")],
                  tasks=[task("p", schedule="*/10 * * * *")])
    assert by_id(result, "p")["expected_every"] == 600


def test_an_unparseable_schedule_falls_back_to_the_agent_windows():
    """Not to a guess. A schedule nobody can read is a reason to use the
    default, not to invent an interval."""
    assert object_agents.cron_interval_seconds("nonsense") is None
    assert object_agents.worker_windows("nonsense", stale_seconds=900,
                                        lost_seconds=3600) == (900, 3600)


def test_scheduled_work_is_judged_more_tightly_than_an_agent():
    """The first version floored these at the AGENT windows and was wrong
    in the other direction: a minutely pass could go quiet for fifteen
    minutes and still read `live`. The two cases genuinely differ -- an
    agent's beat is best-effort ("reasoning for ten minutes writes
    nothing and is perfectly alive"), while a cron either fired or it did
    not. Scheduled work can be held to a tighter standard, and should
    be."""
    stale, lost = object_agents.worker_windows("* * * * *", stale_seconds=900,
                                               lost_seconds=3600)
    assert stale < 900 and lost < 3600
    assert (stale, lost) == (object_agents.JITTER_STALE_SECONDS,
                             object_agents.JITTER_LOST_SECONDS)


@pytest.mark.parametrize("schedule,expected", [
    ("* * * * *", 60), ("*/10 * * * *", 600), ("5 * * * *", 3600),
    ("55 6 * * *", 86400), ("0 3 * * 1", 604800),
])
def test_cron_cadence_estimates(schedule, expected):
    assert object_agents.cron_interval_seconds(schedule) == expected


def test_z_and_offset_stamps_are_the_same_instant():
    z = object_agents._utc_naive("2026-07-31T13:00:00.123456789Z")
    assert z == object_agents._utc_naive("2026-07-31T13:00:00.123456+00:00")
    assert object_agents._utc_naive("2026-07-31T15:00:00.5+02:00") == object_agents._utc_naive("2026-07-31T13:00:00.500000Z")
    assert object_agents._utc_naive("2026-07-31T13:00:00.5x") is None
