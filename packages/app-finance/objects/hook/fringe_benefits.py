"""hook_fringe_benefits -- the one rule the register's fields cannot declare.

A benefit's period must not end before it starts. Two fields compared
with each other is beyond `validation` (a bound is a constant), so it is a
locked check on the record's own fields (docs/package-authoring.md, "What
can't be declared"): no `reads`, one flock round trip, and it holds for
every writer -- an import of last year's register as much as the form.
Dates are YYYY-MM-DD strings, which the schema has already validated, and
compare in date order.
"""


def LOCKED_CHECK(request):
    record = request.get("record") or {}
    start = str(record.get("period_start") or "").strip()
    end = str(record.get("period_end") or "").strip()
    if start and end and end < start:
        return {"error": f"The period ends ({end}) before it starts ({start}).", "status": 409}
    return None


def BEFORE_WRITE(request):
    """The same answer early, for the API: the check decides it again inside
    the lock for every writer. No position on a delete."""
    if request.get("action") not in ("create", "update"):
        return None
    return LOCKED_CHECK(request)
