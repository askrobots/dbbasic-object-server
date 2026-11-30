"""Pre-write hook and locked check for mileage_logs: the miles an auditor can follow.

A mileage log replaces a receipt, so it has to be as hard to fudge as one.
The ways a log goes wrong are few and specific, and each has one place:

- An end reading at or below the start, or miles that do not match the two
  readings: a typo that would pay for miles nobody drove. Refused.
- Two trips claiming the same stretch of odometer: either a duplicate
  entry or one invented trip. Ranges are half-open per vehicle -- a trip
  may start at the reading the previous one ended on -- and a rejected log
  occupies nothing, so a corrected trip can be logged again. Refused.
- Approving your own trip. Refused, as for expenses (the hook knows who is
  writing; a check never does).
- Paying this year's trip at a rate somebody remembers. The rate is the
  operator's row for the trip's calendar year (mileage_rates), stamped on
  the log at approval with the reimbursement it produces
  (docs/logic-decisions.md #1); a year with no row is refused by name,
  because a guessed rate is a wrong payment that looks right.

Placement. The odometer, overlap and rate rules are facts about the data,
so they are a LOCKED_CHECK (inside the write lock, for every writer: HTTP,
imports, the daemon): two overlapping trips submitted at the same moment
cannot both land, which a hook -- advisory, before the lock -- could not
promise. The check reads this collection (the other trips on the vehicle);
every write to mileage_logs takes the check's lock, so those rows hold
still while it decides. BEFORE_WRITE does what only a hook can: fill the
miles from the readings and the stamps from the rate table so the person
does not have to, and refuse self-approval. Both call
object_expense_rules, so the early answer and the locked one agree.

What creates the reimbursement is a REACTION (#6): system_mileage_expenses,
after the approval has landed.
"""

import os
from datetime import datetime, timezone

import object_collections
import object_expense_rules as rules
import object_records


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _vehicle(base, vehicle_id):
    try:
        return object_records.get_collection_record("vehicles", vehicle_id, base_dir=base)
    except (object_records.RecordNotFoundError, object_collections.CollectionNotFoundError):
        return None


def _rates(base):
    try:
        return object_records.read_collection_records("mileage_rates", base_dir=base)
    except object_collections.CollectionNotFoundError:
        return []


def _approving(record, existing):
    now = rules.text(record.get("status"))
    was = rules.text((existing or {}).get("status"))
    return now == "approved" and (existing is None or was != "approved")


def expected_stamps(record, base):
    """(stamps, None) or (None, refusal): the rate year, the rate and the
    reimbursement approving this log must carry. Raises when the rate table
    or the vehicle cannot be read (a check then answers 503)."""
    trip_date = rules.text(record.get("trip_date"))
    year = trip_date[:4]
    row = rules.rate_for_year(_rates(base), year)
    if row is None:
        return None, {"error": (f"There is no mileage rate for {year}. Add the year's rate "
                                "(mileage_rates, with its source) before approving trips in it."),
                      "status": 409}
    rate = rules.whole(row.get("rate_hundredths_cent"), field="rate_hundredths_cent")
    vehicle = _vehicle(base, rules.text(record.get("vehicle_id")))
    if vehicle is None:
        return None, {"error": "The vehicle this trip names does not exist.", "status": 409}
    miles = rules.whole(record.get("miles"), field="miles")
    owed = (rules.mileage_reimbursement(miles, rate)
            if rules.text(vehicle.get("ownership")) != "business" else 0)
    return {"rate_year": year, "rate_hundredths_cent": str(rate),
            "reimbursement_cents": str(owed)}, None


def _changed(record, existing, names):
    if existing is None:
        return True
    return any(rules.text(record.get(n)) != rules.text(existing.get(n)) for n in names)


def LOCKED_CHECK(request):
    """mileage_rules: readings, overlap and the approval's stamps, for every writer."""
    record = request.get("record") or {}
    existing = request.get("existing") if request.get("action") == "update" else None
    base = request.get("base_dir") or _base_dir()

    try:
        from_odometer = rules.odometer_miles(record.get("start_odometer"), record.get("end_odometer"))
    except ValueError as exc:
        return {"error": f"Odometer: {exc}.", "status": 409}
    if from_odometer is not None and rules.text(record.get("miles")) != str(from_odometer):
        return {"error": (f"The readings say {from_odometer} miles but the log says "
                          f"{rules.text(record.get('miles')) or 'none'}."), "status": 409}

    if (from_odometer is not None and rules.text(record.get("status")) != "rejected"
            and _changed(record, existing, ("vehicle_id", "start_odometer", "end_odometer", "status"))):
        others = object_records.read_collection_records_where(
            "mileage_logs", "vehicle_id", rules.text(record.get("vehicle_id")), base_dir=base)
        clash = rules.overlapping_log(record, others)
        if clash is not None:
            return {"error": (f"Odometer {record.get('start_odometer')}-{record.get('end_odometer')} "
                              f"overlaps the trip on {clash.get('trip_date')} "
                              f"({clash.get('start_odometer')}-{clash.get('end_odometer')}) in the "
                              "same vehicle. Two trips cannot have used the same miles."),
                    "status": 409}

    if _approving(record, existing):
        wanted, refusal = expected_stamps(record, base)
        if refusal:
            return refusal
        for name, value in wanted.items():
            if rules.text(record.get(name)) != value:
                return {"error": (f"Approving this trip stamps {name} {value} from the "
                                  f"{wanted['rate_year']} mileage rate; the write carries "
                                  f"{rules.text(record.get(name)) or 'nothing'}."), "status": 409}
    return None


def BEFORE_WRITE(request):
    action = request.get("action")
    if action not in ("create", "update"):
        return None                     # a delete: locked_when and the rules decide
    record = dict(request.get("record") or {})
    existing = request.get("existing") if action == "update" else None
    subject = request.get("subject") or {}
    actor = rules.text(subject.get("user_id"))
    base = _base_dir()
    changed = False

    try:
        miles = rules.odometer_miles(record.get("start_odometer"), record.get("end_odometer"))
    except ValueError as exc:
        return {"error": f"Odometer: {exc}.", "status": 400}
    if miles is not None and _changed(record, existing, ("start_odometer", "end_odometer")) \
            and rules.text(record.get("miles")) != str(miles):
        record["miles"] = str(miles)
        changed = True

    if _approving(record, existing):
        owner = rules.text(record.get("owner_id"))
        if actor and owner and actor == owner:
            return {"error": ("Mileage is approved by somebody other than the person who "
                              "drove it."), "status": 403}
        try:
            wanted, refusal = expected_stamps(record, base)
        except ValueError as exc:
            return {"error": f"This trip cannot be priced: {exc}.", "status": 409}
        except Exception:
            return {"error": "The mileage rates are unreadable; refusing to price this trip.",
                    "status": 503}
        if refusal:
            return refusal
        record.update(wanted)
        record["approved_by"] = actor
        record["approved_at"] = datetime.now(timezone.utc).isoformat()
        changed = True

    return {"record": record} if changed else None


