"""system_backups -- the scheduled-backup page an admin lands on from the
urgent attention badge.

Shows object_backup_schedule.status in words: is it on, where it writes,
the last good backup (when, how big, how long, how much was new), the last
restore test (when, which snapshot, what it checked, what differed), and
every problem. Two buttons call the admin API (POST
/admin/backups/scheduled/run and /test) with the visitor's own session, so
the page itself holds no power the visitor does not.

Identity posture: public execute like every page object; anonymous and
non-admin visitors get a prompt and no data.
"""

import html
import os
from datetime import datetime, timezone

import object_backup_schedule


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _esc(value):
    return html.escape(str(value if value is not None else ""))


def _age(stamp):
    text = str(stamp or "").replace("Z", "+00:00")
    if not text:
        return "never"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return _esc(stamp)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    seconds = max(0, int((datetime.now(timezone.utc) - moment).total_seconds()))
    if seconds < 3600:
        ago = f"{seconds // 60}m ago"
    elif seconds < 172800:
        ago = f"{seconds // 3600}h ago"
    else:
        ago = f"{seconds // 86400}d ago"
    return f"{_esc(text[:19].replace('T', ' '))} UTC ({ago})"


def _mb(value):
    try:
        return f"{int(value) / (1024 * 1024):.1f} MB"
    except (TypeError, ValueError):
        return "&mdash;"


_SCRIPT = """
document.addEventListener('click', async (e) => {
  const btn = e.target.closest('button[data-path]');
  if (!btn) return;
  btn.disabled = true;
  const resp = await fetch(btn.dataset.path, {method: 'POST'});
  let body = {};
  try { body = await resp.json(); } catch (err) {}
  if (!resp.ok) { alert(body.error || ('Failed: ' + resp.status)); btn.disabled = false; return; }
  document.getElementById('note').textContent =
    'Started. This page reloads every 15 seconds; the result appears below when it finishes.';
});
setTimeout(() => location.reload(), 15000);
"""


def _page(body):
    return {
        "content_type": "text/html; charset=utf-8",
        "body": f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Backups</title>
<link rel="stylesheet" href="/style">
<style>
.wrap {{ max-width: 900px; margin: 0 auto; padding: 1.25rem; }}
table {{ width: 100%; border-collapse: collapse; }}
th, td {{ text-align: left; padding: 0.45rem 0.6rem; border-bottom: 1px solid var(--line, #333); vertical-align: top; }}
th {{ width: 30%; font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted, #999); }}
.muted {{ color: var(--muted, #999); }}
.ok {{ color: var(--positive, #52d273); }}
.bad {{ color: var(--danger, #ff6b6b); }}
.warn {{ color: var(--warning, #f1b747); }}
h2 {{ font-size: 0.85rem; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted, #999); margin: 1.5rem 0 0.5rem; }}
button {{ cursor: pointer; margin-right: 0.5rem; }}
</style>
</head>
<body>
<script src="/nav"></script>
<div class="wrap">
<h1>Backups</h1>
{body}
</div>
</body>
</html>""",
    }


def _rows(pairs):
    return "".join(f"<tr><th>{label}</th><td>{value}</td></tr>" for label, value in pairs)


def GET(request):
    identity = request.get("_identity") or {}
    if "admin" not in (identity.get("roles") or []):
        prompt = ('<a href="/login?next=/backups">Sign in</a> with an admin account to see '
                  "the backup status." if not identity.get("user_id") else
                  "You are signed in, but the backup page needs an admin role.")
        return _page(f'<p class="muted">{prompt}</p>')

    status = object_backup_schedule.status(_base_dir())
    if not status.get("enabled"):
        return _page(
            '<p class="warn">Scheduled backups are <strong>off</strong>. Nothing is copied '
            "off this box. Set <code>"
            f"{_esc(object_backup_schedule.DESTINATION_ENV)}</code> to a mounted disk, an NFS "
            "share or a folder another tool syncs away, and restart the daemon. See "
            "<code>docs/scheduled-backups.md</code> in the server's source.</p>")

    problems = status.get("problems") or []
    verdict = ('<p class="ok"><strong>Healthy.</strong> The last backup completed and its '
               "restore test passed.</p>" if status.get("healthy") else
               '<p class="bad"><strong>Needs attention.</strong></p><ul>' + "".join(
                   f'<li class="bad">{_esc(p.get("message"))}</li>' for p in problems) + "</ul>")
    warnings = "".join(f'<p class="warn">{_esc(w)}</p>' for w in status.get("warnings") or [])
    running = status.get("running") or {}
    running_line = (f'<p class="muted">Running now: {_esc(running.get("kind"))} since '
                    f'{_age(running.get("started_at"))}</p>' if running else "")

    good = status.get("last_good_backup") or {}
    last = status.get("last_backup") or {}
    test = status.get("last_restore_test") or {}
    checked = test.get("checked") or {}
    backup_rows = _rows([
        ("Destination", f"<code>{_esc(status.get('destination'))}</code>"),
        ("Interval / keep", f"every {_esc(status.get('interval_seconds'))}s, "
                            f"keep {_esc(status.get('keep'))} snapshots"),
        ("Last good backup", f"{_esc(good.get('name')) or '&mdash;'}<br>"
                             f"<span class=muted>{_age(good.get('finished_at'))}</span>"),
        ("Size", f"{_mb(good.get('bytes'))} in {_esc(good.get('files'))} files "
                 f"({_esc(good.get('linked'))} linked, {_esc(good.get('copied'))} copied, "
                 f"{_mb(good.get('copied_bytes'))} written)" if good else "&mdash;"),
        ("Duration", f"{_esc(good.get('total_seconds'))}s" if good else "&mdash;"),
        ("Last attempt", ('<span class=ok>ok</span>' if last.get("ok") else
                          f'<span class=bad>failed: {_esc(last.get("error"))}</span>')
                         + f" <span class=muted>{_age(last.get('started_at'))}</span>"
                         if last else "never"),
    ])
    test_rows = _rows([
        ("Result", ('<span class=ok>passed</span>' if test.get("ok") else
                    '<span class=bad>FAILED</span>') if test else "never run"),
        ("Snapshot", _esc(test.get("snapshot")) or "&mdash;"),
        ("When", _age(test.get("tested_at"))),
        ("Checked", f"{_esc(checked.get('files'))} files, {_esc(checked.get('collections'))} "
                    f"collections, {_esc(checked.get('records'))} records, "
                    f"{_esc(checked.get('schemas'))} schemas" if checked else "&mdash;"),
        ("Differences", "<br>".join(_esc(e) for e in test.get("errors") or []) or "none"),
        ("Warnings", "<br>".join(_esc(w) for w in test.get("warnings") or []) or "none"),
    ])
    body = f"""{verdict}{warnings}{running_line}
<p><button data-path="/admin/backups/scheduled/run">Back up now</button>
<button data-path="/admin/backups/scheduled/test">Test the newest backup now</button></p>
<p class="muted" id="note"></p>
<h2>Backups</h2>
<table><tbody>{backup_rows}</tbody></table>
<h2>Restore test</h2>
<table><tbody>{test_rows}</tbody></table>
<script>{_SCRIPT}</script>"""
    return _page(body)
