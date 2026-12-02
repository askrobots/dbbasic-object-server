"""system_backup_attention -- scheduled backups that failed or went stale.

COUNT {} -> {count, detail}

`urgent`, beside scheduler_failures and for the same reason: this is the
machine reporting that it stopped doing its own work, and of all its work
this is the one whose silent failure cannot be apologised for. A backup
that stopped running looks exactly like a backup that is running until the
day somebody needs it.

The count is the number of PROBLEMS object_backup_schedule.status names
(the last backup failed, no good backup within two intervals, the last
restore test failed, no passing restore test within two intervals, the
destination is refused, the after-command failed), and the detail is the
first one in words. Zero when everything is fine -- and zero when backups
are off, because turning them on is the operator's decision and an alarm
on every fresh install would teach everyone to ignore the band; the
dashboard and /admin/status say "off" in words instead.

No `reads` in the manifest, deliberately: the attention layer shows a
provider that names no collections to admins only, and what a backup
destination is and whether it works is an admin's business.

COUNT rather than GET or POST: the verb is the contract with the daemon's
attention pass. A status that cannot be read raises, so the rollup keeps
the last count and records the error rather than reporting a calm box.
"""

import os

import object_backup_schedule


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def COUNT(request):
    payload = object_backup_schedule.status(_base_dir())
    problems = payload.get("problems") or []
    if not problems:
        return {"count": 0}
    detail = str(problems[0].get("message") or "")
    if len(problems) > 1:
        detail += f" (+{len(problems) - 1} more)"
    return {"count": len(problems), "detail": detail}
