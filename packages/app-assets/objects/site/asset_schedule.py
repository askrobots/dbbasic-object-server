"""site_asset_schedule -- one fixed asset and its depreciation schedule.

GET /assets/{asset_id}: the register entry, the book schedule month by
month (what the schedule says beside what is already on the books), the
improvements and repairs with the decision recorded on each, the disposal
with its gain or loss, and the tax schedule labelled for what it is (shown,
never booked; not MACRS; ask your accountant).

Computed server-side for the same reason site_trial_balance is: a schedule
is a fold over several collections and the books, not one record's detail.
The read is gated by object_access exactly as GET /collections/fixed_assets
/records/{id} would be (missing and refused are one 404). The rows are
read through object_records (object_assets.asset_overview), so the gate
above is the only thing standing between a viewer and somebody else's
register -- do not remove it.

Money is formatted for display only; every stored amount is integer cents.
"""

import os

import object_access
import object_assets


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _esc(value):
    return (str(value if value is not None else "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;").replace("'", "&#39;"))


def _money(cents):
    cents = int(cents or 0)
    sign = "-" if cents < 0 else ""
    return f"{sign}{abs(cents) // 100:,}.{abs(cents) % 100:02d}"


_STYLE = """
table.sch { width: 100%; border-collapse: collapse; margin: .5rem 0 1.5rem; }
table.sch th, table.sch td { text-align: left; padding: .3rem .5rem; border-bottom: 1px solid var(--line, #38384a); }
table.sch td.num, table.sch th.num { text-align: right; font-variant-numeric: tabular-nums; }
.note { opacity: .8; font-size: .9em; }
dl.facts { display: grid; grid-template-columns: max-content 1fr; gap: .2rem 1rem; }
"""


def _page(title, body, user_id):
    who = f"signed in as <strong>{_esc(user_id)}</strong>" if user_id else '<a href="/login">sign in</a>'
    return {"content_type": "text/html; charset=utf-8", "body": f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(title)}</title><link rel="stylesheet" href="/style"><style>{_STYLE}</style></head>
<body><div class="wrap">
<header class="app"><h1><a href="/">DBBASIC</a></h1><div class="who">{who}</div></header>
{body}
</div><script src="/nav"></script></body></html>"""}


def GET(request):
    identity = request.get("_identity") or {}
    user_id = identity.get("user_id") or ""
    asset_id = str(request.get("asset_id") or "").strip()
    if not user_id:
        return _page("Fixed asset", f'<p class="hint"><a href="/login?next=/assets/{_esc(asset_id)}">Sign in</a> '
                                    "to see this asset.</p>", "")
    base = _base_dir()
    access = object_access.Access(identity, base_dir=base)
    asset = access.get("fixed_assets", asset_id)
    if not asset:
        return {"status": 404, "content_type": "text/html; charset=utf-8",
                "body": "<p>Asset not found.</p>"}
    try:
        view = object_assets.asset_overview(base, asset)
    except object_assets.BooksUnavailable as exc:
        return _page("Fixed asset", f"<p>The books could not be read: {_esc(exc)}</p>", user_id)

    book = view["book"]
    facts = "".join(f"<dt>{_esc(label)}</dt><dd>{_esc(value)}</dd>" for label, value in (
        ("Status", asset.get("status")), ("Cost basis", _money(asset.get("cost_cents"))),
        ("Placed in service", asset.get("placed_in_service_on")),
        ("Location", asset.get("location")), ("Custodian", asset.get("custodian")),
        ("Book method", f"{asset.get('book_method')} over {asset.get('book_life_months') or '-'} months, "
                        f"salvage {_money(asset.get('book_salvage_cents'))}"),
        ("Booked depreciation", _money(view["booked_total_cents"]))))

    book_rows = "".join(
        f"<tr><td>{_esc(r['month'])}</td><td class=num>{_money(r['amount_cents'])}</td>"
        f"<td class=num>{_money(r['accumulated_cents'])}</td><td class=num>{_money(r['cost_basis_cents'])}</td>"
        f"<td class=num>{_money(r['net_book_value_cents'])}</td>"
        f"<td class=num>{_money(r['booked_cents']) if r['booked_cents'] else ''}</td></tr>"
        for r in book["rows"]) or '<tr><td colspan="6" class="hint">No depreciation (method none, or not in service).</td></tr>'

    work_rows = "".join(
        f"<tr><td>{_esc(w.get('performed_on'))}</td><td>{_esc(w.get('treatment'))}</td>"
        f"<td>{_esc(w.get('basis'))}</td><td>{_esc(w.get('description'))}</td>"
        f"<td>{_esc(w.get('reason'))}</td><td class=num>{_money(w.get('amount_cents'))}</td>"
        f"<td>{_esc(w.get('status') or 'not yet booked')}</td></tr>"
        for w in view["work"]) or '<tr><td colspan="7" class="hint">None recorded.</td></tr>'

    disposal = view["disposal"]
    if disposal:
        disposal_html = "<dl class=facts>" + "".join(
            f"<dt>{_esc(label)}</dt><dd>{_esc(value)}</dd>" for label, value in (
                ("Kind", disposal.get("kind")), ("Date", disposal.get("disposed_on")),
                ("Proceeds", _money(disposal.get("proceeds_cents"))),
                ("Insurance recovery", _money(disposal.get("insurance_recovery_cents"))),
                ("Net book value", _money(disposal.get("net_book_value_cents"))
                 if disposal.get("status") == "posted" else "computed when booked"),
                ("Gain (loss)", _money(disposal.get("gain_loss_cents"))
                 if disposal.get("status") == "posted" else "computed when booked"),
                ("Evidence", disposal.get("evidence_refs")))) + "</dl>"
    else:
        disposal_html = '<p class="hint">In service.</p>'

    tax = view["tax"]
    tax_rows = "".join(f"<tr><td>{_esc(r['year'])}</td><td class=num>{_money(r['amount_cents'])}</td>"
                       f"<td>{_esc(r['basis_note'])}</td></tr>" for r in tax["rows"]) \
        or '<tr><td colspan="3" class="hint">Nothing entered.</td></tr>'

    name = asset.get("name") or asset_id
    body = f"""
<div class="breadcrumb"><a href="/">Home</a> / <a href="/assets">Fixed Assets</a> / {_esc(name)}</div>
<div class="pagehead"><h1>{_esc(name)}</h1> <a href="/assets/{_esc(asset_id)}/edit">Edit</a></div>
<dl class="facts">{facts}</dl>
<h2>Book depreciation</h2>
<p class="note">Full-month convention: the month placed in service counts, the month of disposal does not.
"On the books" is what has been posted; a month is booked after it ends.</p>
<table class="sch"><thead><tr><th>Month</th><th class=num>Depreciation</th><th class=num>Accumulated</th>
<th class=num>Cost basis</th><th class=num>Net book value</th><th class=num>On the books</th></tr></thead>
<tbody>{book_rows}</tbody></table>
<h2>Improvements and repairs</h2>
<table class="sch"><thead><tr><th>Date</th><th>Treatment</th><th>Rule of thumb</th><th>What</th>
<th>Reason</th><th class=num>Amount</th><th>Booked</th></tr></thead><tbody>{work_rows}</tbody></table>
<h2>Disposal</h2>
{disposal_html}
<h2>Tax depreciation ({_esc(tax['method'])})</h2>
<p class="note">{_esc(tax['note'])}</p>
<table class="sch"><thead><tr><th>Year</th><th class=num>Amount</th><th>Basis</th></tr></thead>
<tbody>{tax_rows}</tbody></table>
"""
    return _page(f"{name} -- fixed asset", body, user_id)
