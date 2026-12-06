"""action_resolve_run -- a person decides a run the machine refused to.

POST {run_id, decision: "charge" | "refund", note?}

`needs_review` is the one state this system creates deliberately and
cannot leave on its own. A run submitted to a provider whose outcome was
never learned has money genuinely undecided: releasing the hold gives
away what we may already have paid, charging bills a customer for work
that may never have arrived. The sweeper stops there on purpose.

Stopping without a way to continue is not a design, it is an abandoned
queue -- so this is the other half. It is the ONLY hand that moves a run
out of needs_review, and it is a person's.

## Why the two decisions are not symmetric

**refund** is the ordinary failure settlement, unchanged: release the
hold, charge nothing. The operator has decided the customer should not
pay, whatever it cost us. That cost is already recorded on the run
(provider_cost_cents), so eating it is a visible number rather than a
silent one.

**charge** is the debit-plus-release that a successful run gets
(debit first: see object_template_runs, "The money model"). The
operator has confirmed the work arrived. Note what this does NOT do: it
never re-runs anything and never contacts the provider. This verb settles
money against a job whose fate somebody has established by other means --
looking in the provider's dashboard, or at the file that landed.

## What it refuses

Only a run actually in `needs_review`. A terminal run is already settled
and re-settling it is the double-charge the provenance markers exist to
prevent (they would no-op it, but a verb that silently does nothing is
worse than one that says why). And a run still `running` is not yours to
decide -- the provider may still answer, and polling is cheaper and more
truthful than a guess.

Settlement stays idempotent by the same release/charge markers everything
else uses, so a double-submitted decision writes money once.

## The claim

The markers keep the MONEY to one settlement; they did not keep the run
to one decision. Two overlapping submits both read needs_review, the
second found the first one's money already written, skipped its own, and
still went on to write the run: the same decision twice answered 200
twice and stamped a second "Resolved by", and a refund overlapping a
charge died on the transition guard (succeeded -> failed) as an
unhandled error. So the run is claimed (template_runs.action_claim,
object_claims) before its status and the ledger are read, the way every
other action that composes several writes from one row does. A second
submit meanwhile is answered 409 in_progress with nothing written; one
after the first has finished finds the run no longer in needs_review.
The status is written, and the claim cleared, in one write at the end.
"""

import os

import object_access
import object_claims
import object_collections
import object_records
import object_template_runs
import object_wallet

ACTOR = "action_resolve_run"
RUNS = "template_runs"
DECISIONS = ("charge", "refund")


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _text(value):
    return str(value if value is not None else "").strip()


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def POST(request):
    request = request or {}
    base = _base_dir()

    identity = request.get("_identity") or {}
    user_id = _text(identity.get("user_id"))
    if not user_id:
        return {"status": 401,
                "error": "Resolving a run decides who pays for it, so it "
                         "requires an account."}

    run_id = _text(request.get("run_id"))
    if not run_id:
        return {"status": 400, "error": "run_id is required."}

    decision = _text(request.get("decision")).lower()
    if decision not in DECISIONS:
        return {"status": 400,
                "error": (f"decision must be one of {', '.join(DECISIONS)}. "
                          f"'charge' settles the run as delivered (release "
                          f"the hold and debit the stamped price); "
                          f"'refund' settles it as not delivered (release "
                          f"the hold, charge nothing).")}

    try:
        run = object_records.get_collection_record(RUNS, run_id, base_dir=base)
    except (object_records.RecordNotFoundError,
            object_records.InvalidRecordIdError,
            object_collections.CollectionNotFoundError):
        return {"status": 404, "error": f"There is no run {run_id!r}."}
    except Exception as exc:
        # Unreadable is not missing: "there is no run" told somebody whose
        # money a parked run holds that it did not exist.
        return {"status": 503,
                "error": (f"Run {run_id} could not be read right now "
                          f"({str(exc)[:120]}), so nothing was decided. Try "
                          f"again in a moment.")}
    if run is None:
        return {"status": 404, "error": f"There is no run {run_id!r}."}

    # Owner or admin. A run's money is its owner's money. Asked of the
    # permission engine (whoever may read the run through the
    # template_runs API: its owner, an admin role in the policy), so the
    # answer cannot drift from the API's. The registered execute grant
    # that lets an owner reach this line at all is in rules.json.
    access = object_access.Access(identity, base_dir=base)
    if not access.can("read", RUNS, run):
        return {"status": 403,
                "error": "Only the run's owner or an admin can resolve it."}

    # THE CLAIM, before the status and the ledger are read (module
    # docstring, "The claim"). Only the request holding it decides.
    try:
        claim, run = object_claims.take(RUNS, run_id, base_dir=base, actor=ACTOR)
    except object_claims.Busy:
        return object_claims.busy_answer("run", run_id)
    except object_records.RecordNotFoundError:
        return {"status": 404, "error": f"There is no run {run_id!r}."}
    except Exception as exc:
        return {"status": 503,
                "error": (f"Run {run_id} cannot be claimed right now "
                          f"({str(exc)[:120]}), so nothing was decided. Try "
                          f"again in a moment.")}
    try:
        return _resolve(request, base, run, run_id, decision, user_id, access)
    finally:
        object_claims.release(RUNS, run_id, claim, base_dir=base, actor=ACTOR)


def _resolve(request, base, run, run_id, decision, user_id, access):
    """Everything after the claim: read, decide, write."""
    status = _text(run.get("status"))
    if status != object_template_runs.NEEDS_REVIEW_STATUS:
        return {"status": 409,
                "error": (f"Run {run_id} is {status!r}, not "
                          f"{object_template_runs.NEEDS_REVIEW_STATUS!r}. Only "
                          f"a run the machine refused to decide is yours to "
                          f"decide: a terminal run is already settled, and a "
                          f"running one may still be answered by the provider "
                          f"-- polling is cheaper and more truthful than a "
                          f"guess.")}

    succeeded = decision == "charge"
    note = _text(request.get("note"))
    resolution = (f"Resolved by {user_id} as {decision} on {_now()}."
                  + (f" {note}" if note else ""))
    changes = {"status": "succeeded" if succeeded else "failed",
               "error": (_text(run.get("error")) + "\n\n" + resolution)[:2000],
               "finished_at": _now(), "action_claim": ""}
    # The run before and after the decision must both be inside every
    # require rule the caller is held to, asked BEFORE any money moves: the
    # status write below checks the final row again (row_check), but a
    # refusal there would come after the ledger was written.
    if not (access.within_requires("update", RUNS, run)
            and access.within_requires("update", RUNS, {**run, **changes})):
        return {"status": 403, "error": ("A required condition keeps you from deciding this run. "
                                         "Nothing was written.")}

    # Money first, then status -- the same ordering the runner uses, and
    # for the same reason: a crash between them leaves money correct and
    # a status the next pass can see is behind, rather than the reverse.
    #
    # An unreadable ledger is NOT an empty one. Read as empty, the
    # already-settled check cannot see a release that is already there, and
    # the run is released and charged a second time -- exactly the crash
    # (money written, status not yet) the markers exist to survive. Refuse
    # and write nothing; the decision can simply be made again.
    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        entries = object_records.read_collection_records("wallet_entries", base_dir=base)
    except Exception as exc:
        return {"status": 503,
                "error": (f"The wallet ledger could not be read "
                          f"({str(exc)[:160]}), so whether run {run_id} is "
                          f"already settled is unknown. Nothing was written; "
                          f"try again once the ledger is readable.")}
    # The run's own entries (hold, charge, release) are the idempotency
    # markers: one hidden from the caller refuses rather than settling the
    # run a second time.
    access.refuse_if_fenced("wallet_entries", [
        row for row in entries
        if _text(row.get("generated_from")).startswith(f"template_run/{run_id}/")])
    if object_template_runs.already_settled(run_id, entries):
        settled = "already settled"
    else:
        # The charge is a debit: written first, claiming the balance
        # (object_wallet), then the release -- each at most once by its
        # marker, so a double-submitted decision writes money once.
        written = object_template_runs.settlement(run, succeeded=succeeded)
        # A charge decision that died after its debit and is now decided
        # the other way: the refund undoes that charge too.
        reversal = (None if succeeded
                    else object_template_runs.charge_reversal(run, entries))
        if reversal and written:
            written.append(reversal)
        object_wallet.write_each_once(written, base_dir=base, actor=user_id)
        settled = "settled" if written else "nothing to settle (free run)"

    object_records.update_collection_record(
        RUNS, run_id, changes,
        base_dir=base, actor=user_id, preserve_read_only=True,
        row_check=access.row_check("update", RUNS))

    return {"status": 200, "ok": True, "run_id": run_id,
            "decision": decision, "settlement": settled,
            "resolved_by": user_id}
