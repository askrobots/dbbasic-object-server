"""action_buy_label -- put a tracking number and a label on a parcel,
whichever way this shop actually gets one.

POST {shipment_id, tracking_number?, carrier?, label_base64?,
      label_content_type?, label_filename?}

ONE VERB, BOTH DIRECTIONS. A return label is this action against an INBOUND
shipment; there is deliberately no action_buy_return_label. A return label
is the same purchase with the addresses the other way round, and a second
verb would be a second place for the credentials, the refusals, the file
handling and the stamping to drift -- which in practice means the return
half quietly rots, because it is used a tenth as often as the outbound half.

UNCONFIGURED IS A 409 THAT NAMES THE SETTING, never a broken button and
never a fake success. Same posture as action_stripe_checkout, and for the
same reason: the shop can see the button, so the button owes them a sentence
they can act on. `missing_settings` carries the same fact as a list, for a
client that wants to render the fix rather than the prose.

The whole flow works with no carrier at all -- that is the design, not a
consolation. With carrier.provider=manual the operator walks to the counter,
buys the postage, and brings back a tracking number (and, if they were
handed one, the label PDF). This action records both. It buys nothing and
says it bought nothing. What it gets in exchange for going through the
connector interface anyway is that the day a real adapter is installed, the
tracking number arrives on the same field, the label lands in the same file,
the manifest prints the same row and nothing downstream is rewritten.

THE LABEL FILE IS EVIDENCE (docs/logic-decisions.md #8), stored exactly the
way a scanned receipt is: bytes through object_user_files, a `files` row so
it can actually be opened at /api/files/{id}, and the id stamped on the
shipment. A re-bought label gets a NEW file id rather than overwriting the
old bytes -- the first label was really printed and may really be on a box,
and evidence is not edited to agree with the current plan.

A PAID LABEL IS BOUGHT ONCE. With any carrier but `manual`, a shipment that
already has a label is refused unless the request says `replace: true`,
and the purchase is CLAIMED on the shipment (shipments.label_purchase, a
compare-and-set) before the carrier is called, so two clicks that both read
a label-less shipment cannot both buy. A connector that raises (or answers
nonsense) after a paid call may already have been charged, so that outcome
is recorded as `unknown` on the shipment and answered with a 502 that says
to check with the carrier; the next click is refused until somebody passes
`replace`. Nothing retries a paid call on its own (AGENTS.md). A connector
that answers ok=false or skip said no, so its claim is simply released.

A failure to store the FILE does not lose the TRACKING NUMBER. The number is
the thing a customer will be given and the thing the poll needs; the PDF is
a convenience the operator can re-upload. Refusing the whole action because
a file write failed would be the paperwork throwing away the fact to protect
the attachment.
"""

import base64
import os
from datetime import datetime, timezone
from pathlib import Path

import object_access
import object_connectors
import object_ids
import object_packages
import object_records
import object_user_files

ACTOR = "action_buy_label"

# A shipping label is a few hundred kilobytes of PDF. The cap is here to
# refuse an accident, not to price a service.
MAX_BYTES = 10 * 1024 * 1024

# Journeys that are over. Buying a label for one of these is somebody on the
# wrong record, and stamping a new tracking number onto a delivered parcel
# would rewrite what the customer was told last week.
FINISHED = {"delivered", "returned_to_sender", "lost", "received",
            "dispositioned", "expired"}


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _text(value):
    return str(value if value is not None else "").strip()


def _setting(base, key, default=""):
    """Duplicated on purpose, same as every other package that reads
    app_settings (docs/logic-decisions.md #4)."""
    try:
        # access: box configuration
        for row in object_records.read_collection_records("app_settings",
                                                          base_dir=base):
            if row.get("key") == key and _text(row.get("value")):
                return _text(row["value"])
    except Exception:
        pass
    return default


# --- the carrier boundary -----------------------------------------------------
#
# A deliberate second copy of the pair in system_tracking_poll, named in both
# files: objects on this platform cannot import one another (a sibling is
# executed, not imported), and #4 says the third occurrence is the one that
# earns the extraction.

def _carrier_declaration():
    """The connector declaration that owns `shipments` on this box, resolved
    through object_packages.iter_connectors -- the existing mechanism, which
    escape-checks the module path and lets a private overlay win."""
    packages = os.environ.get("DBBASIC_PACKAGES_DIR", object_packages.PACKAGES_DIR)
    private = (os.environ.get("DBBASIC_PRIVATE_PACKAGES_DIR")
               or str(Path(packages).parent / "packages-private"))
    roots = ([private] if Path(private).is_dir() else []) + [packages]
    for root in roots:
        for declaration in object_packages.iter_connectors(root=root):
            if declaration["collection"] == "shipments":
                return declaration
    return None


def _carrier(base, entry):
    """(function, provider, problem, missing) -- the configured carrier's
    `entry`, or the honest reason there is not one plus the settings whose
    absence caused it."""
    provider = _setting(base, "carrier.provider", "none").lower() or "none"
    if provider == "none":
        return None, provider, (
            "No carrier is configured on this server, so there is no label to "
            "buy. Set app_settings carrier.provider to `manual` and pass the "
            "tracking number from the post office counter (with the label PDF "
            "if you were handed one), or set it to an installed carrier "
            "adapter's name. Until then the shipment still works: type the "
            "tracking number on it and print the packing slip."
        ), ["carrier.provider"]

    declaration = _carrier_declaration()
    if declaration is None:
        return None, provider, (
            f"app_settings carrier.provider is {provider!r}, but no installed "
            f"package declares a connector for the shipments collection. "
            f"Install the carrier adapter package, or set carrier.provider to "
            f"`manual`."
        ), ["carrier.provider"]
    try:
        function = object_connectors.load_connector(declaration["module"], entry)
    except object_connectors.ConnectorLoadError as exc:
        return None, provider, (
            f"The carrier connector for {provider!r} could not be loaded: "
            f"{str(exc)[:200]}"
        ), []

    # The module's own name for itself, read off the loaded function's
    # globals: load_connector deliberately keeps the module out of
    # sys.modules, and a second loader to read one constant would be a
    # second loader.
    declared = _text(function.__globals__.get("PROVIDER"))
    if declared and declared.lower() != provider:
        return None, provider, (
            f"app_settings carrier.provider is {provider!r}, but the connector "
            f"installed for shipments answers to {declared!r}. Nothing was "
            f"bought: using a carrier the shop did not configure is worse than "
            f"a refusal."
        ), ["carrier.provider"]
    return function, provider, "", []


def _store_label(base, shipment, outcome, *, access):
    """Bytes to disk, a `files` row so somebody can open them, and the id.

    Returns (file_id, url, error). The `files` row is best-effort: a
    deployment without app-files installed still gets the bytes and the
    stamp, and says so, because a label held and unopenable beats a label
    refused.
    """
    content = outcome.get("label_bytes")
    if not content:
        return "", "", ""
    if not isinstance(content, (bytes, bytearray)):
        return "", "", "the carrier returned a label that was not bytes"

    owner = _text(shipment.get("owner_id")) or "shipping"
    # A NEW id per label, never a rewrite of the last one: the previous label
    # may be on a box somewhere, and evidence is not edited (#8).
    file_id = f"label-{object_ids.new_uuid4()}"
    try:
        size = object_user_files.save_file(owner, file_id, bytes(content),
                                           base_dir=base)
    except Exception as exc:                          # noqa: BLE001
        return "", "", f"the label could not be stored: {str(exc)[:160]}"

    try:
        # access: label file stored for the shipment read through Access above
        object_records.create_collection_record(
            "files",
            {
                "id": file_id,
                "filename": (_text(outcome.get("label_filename"))
                             or f"label-{shipment['id'][:8]}.pdf"),
                "content_type": (_text(outcome.get("label_content_type"))
                                 or "application/pdf"),
                "size": str(size),
                "description": (f"Shipping label for shipment "
                                f"{shipment['id']}"),
                "parent_collection": "shipments",
                "parent_id": shipment["id"],
                "owner_id": owner,
            },
            base_dir=base, actor=ACTOR, row_check=access.row_check("create", "files"))
    except object_access.MUST_ESCAPE:
        raise
    except Exception as exc:                          # noqa: BLE001
        return file_id, "", (f"the label bytes were stored but no files record "
                             f"could be written ({str(exc)[:120]}), so it will "
                             f"not open at /api/files")
    return file_id, f"/api/files/{file_id}", ""


MANUAL_PROVIDER = "manual"
PURCHASE_PENDING = "pending"
PURCHASE_UNKNOWN = "unknown"


def _truthy(value):
    return _text(value).lower() in ("true", "1", "yes", "on")


def _claim_tail(claim):
    """`<attempt id> <started at>` of a `pending ...` claim."""
    return claim.split(" ", 1)[1] if " " in claim else claim


def _claim_the_purchase(base, shipment, provider, *, replace, access):
    """Before a PAID carrier is called: refuse a shipment that already has a
    label, or whose last purchase is pending or of unknown outcome, unless
    the caller says `replace`; then claim the purchase on the shipment as a
    compare-and-set. Returns (claim, None) or ("", refusal).

    buy_label used to have no guard at all, so a double click bought (and
    the shop was billed for) a second label. A guard on the stored label
    alone is not enough: two clicks that read the shipment before either
    label lands both pass it. So the claim -- shipments.label_purchase set
    to `pending <attempt> <time>` with expected_rev -- is what lets exactly
    one of them call the carrier. The manual carrier buys nothing, and its
    re-buy is deliberate (an operator retyping a number), so it is never
    guarded.
    """
    shipment_id = _text(shipment.get("id"))
    state = _text(shipment.get("label_purchase"))
    has_label = bool(_text(shipment.get("tracking_number"))
                     or _text(shipment.get("label_file_id")))
    if not replace:
        if state.startswith(PURCHASE_PENDING):
            return "", {"status": 409, "provider": provider,
                        "label_purchase": state,
                        "error": ("A label purchase for this shipment is "
                                  "already in progress (or was interrupted). "
                                  "Check with the carrier whether it went "
                                  "through; pass replace=true to buy another "
                                  "anyway.")}
        if state.startswith(PURCHASE_UNKNOWN):
            return "", {"status": 409, "provider": provider,
                        "label_purchase": state,
                        "error": (f"The last label purchase for this shipment "
                                  f"ended with an unknown outcome and may have "
                                  f"been charged. Check with the carrier "
                                  f"({provider}) first; pass replace=true to buy "
                                  f"another anyway.")}
        if has_label:
            return "", {"status": 409, "provider": provider,
                        "tracking_number": _text(shipment.get("tracking_number")),
                        "label_file_id": _text(shipment.get("label_file_id")),
                        "error": ("This shipment already has a label from a paid "
                                  "carrier, so another would be a second "
                                  "purchase. Pass replace=true if the first one "
                                  "really has to be replaced (and void it with "
                                  "the carrier).")}
    claim = (f"{PURCHASE_PENDING} {object_ids.new_uuid4()} "
             f"{datetime.now(timezone.utc).isoformat(timespec='seconds')}")
    try:
        object_records.update_collection_record(
            "shipments", shipment_id, {"label_purchase": claim},
            base_dir=base, actor=ACTOR, preserve_read_only=True,
            expected_rev=object_records.compute_record_rev(shipment),
            row_check=access.row_check("update", "shipments"))
    except object_records.VersionConflictError:
        return "", {"status": 409, "provider": provider,
                    "error": ("This shipment changed while the label was being "
                              "bought -- most likely another click is buying "
                              "it right now. Reload it before buying again.")}
    return claim, None


def _settle_the_claim(base, shipment_id, claim, value, *, access):
    """Replace our own claim with `value` ("" releases it). Only if the
    shipment still carries OUR claim; anything else is somebody else's
    attempt and is left alone."""
    if not claim:
        return
    try:
        current = object_records.get_collection_record("shipments", shipment_id,
                                                       base_dir=base)
        if _text(current.get("label_purchase")) != claim:
            return
        # access: claim clear (same row and field this request claimed)
        object_records.update_collection_record(
            "shipments", shipment_id, {"label_purchase": value},
            base_dir=base, actor=ACTOR, preserve_read_only=True,
            expected_rev=object_records.compute_record_rev(current))
    except Exception:                                  # noqa: BLE001
        pass


def POST(request):
    base = _base_dir()
    shipment_id = _text(request.get("shipment_id"))
    if not shipment_id:
        return {"status": 400, "error": "shipment_id is required"}

    # Only someone the shipments API would let UPDATE this parcel may put a
    # label on it. The stamp below is a trusted server-side write, so this
    # object is the only gate: it used to let any signed-in user overwrite
    # the tracking number on anybody's parcel, and -- with a paid carrier
    # configured -- spend the shop's postage account on it. Refused reads
    # exactly like missing.
    access = object_access.Access(request.get("_identity"), base_dir=base)
    try:
        shipment = access.get("shipments", shipment_id, action="update")
    except Exception:
        shipment = None
    if not shipment:
        return {"status": 404, "error": f"No such shipment: {shipment_id}"}

    status = _text(shipment.get("status"))
    if status in FINISHED:
        return {"status": 409,
                "error": (f"This shipment is {status}: its journey is over, so "
                          f"a new label would only overwrite what the customer "
                          f"was already told. Raise a new shipment if goods "
                          f"have to move again.")}

    inbound = _text(shipment.get("direction")) == "inbound"

    label_bytes = None
    raw = request.get("label_base64")
    if raw:
        try:
            label_bytes = base64.b64decode(_text(raw), validate=True)
        except Exception:
            return {"status": 400, "error": "label_base64 is not valid base64."}
        if len(label_bytes) > MAX_BYTES:
            return {"status": 413,
                    "error": (f"That label is larger than the "
                              f"{MAX_BYTES // (1024 * 1024)}MB cap.")}

    buy, provider, problem, missing = _carrier(base, "buy_label")
    if problem:
        return {"status": 409, "error": problem, "provider": provider,
                "missing_settings": missing,
                "note": ("the manual path still works with no carrier at all: "
                         "type the tracking number onto the shipment and print "
                         "the packing slip")}

    paid = provider != MANUAL_PROVIDER
    # The label's files row and the shipment's stamp are asked of the
    # caller's require rules before anything is bought: a refusal after a
    # paid purchase would leave a charged label nobody recorded.
    if not (access.within_requires("create", "files", {
                "parent_collection": "shipments", "parent_id": shipment_id,
                "owner_id": _text(shipment.get("owner_id")) or "shipping",
                "content_type": "application/pdf"})
            and access.within_requires("update", "shipments", shipment)):
        return {"status": 403, "error": ("A required condition keeps you from recording a label "
                                         "on this shipment. Nothing was bought.")}
    claim = ""
    if paid:
        claim, refusal = _claim_the_purchase(base, shipment, provider,
                                             replace=_truthy(request.get("replace")), access=access)
        if refusal:
            return refusal

    unknown = ""
    try:
        outcome = buy(shipment, base_dir=base,
                      tracking_number=_text(request.get("tracking_number")),
                      label_bytes=label_bytes,
                      label_content_type=_text(request.get("label_content_type")),
                      label_filename=_text(request.get("label_filename")))
        if not isinstance(outcome, dict):
            unknown = (f"the carrier connector returned "
                       f"{type(outcome).__name__}, expected a dict")
    except Exception as exc:                          # noqa: BLE001
        unknown = f"the carrier connector raised: {str(exc)[:200]}"

    if unknown:
        if paid:
            # The paid call may have gone through before the failure: an
            # exception after the carrier accepted the order looks exactly
            # like one before it. So the attempt is RECORDED on the
            # shipment and the next click is refused until somebody has
            # checked with the carrier (AGENTS.md: never auto-retry a paid,
            # non-idempotent call -- a retry is a person's decision).
            _settle_the_claim(base, shipment_id, claim,
                              f"{PURCHASE_UNKNOWN} {_claim_tail(claim)}", access=access)
            return {"status": 502, "provider": provider,
                    "outcome": "unknown",
                    "error": (f"{unknown}. The label purchase may have gone "
                              f"through and been charged: check with the "
                              f"carrier ({provider}) before buying again. Do "
                              f"not retry blindly -- this shipment now refuses "
                              f"another purchase until you pass replace=true.")}
        outcome = {"ok": False, "error": unknown}

    if outcome.get("skip"):
        # The connector declined rather than failed -- the host is not ready.
        _settle_the_claim(base, shipment_id, claim, "", access=access)
        return {"status": 409, "provider": provider,
                "error": _text(outcome.get("reason")) or
                         "the carrier connector declined to sell a label."}
    if not outcome.get("ok"):
        # `permanent` means the request as posed can never work (a missing
        # tracking number, an address the carrier will not accept), which is
        # the caller's to fix -- 400. Anything else is the provider having a
        # bad minute, which is 502 and worth retrying, the same split
        # action_stripe_checkout makes. Either way the CONNECTOR said no, so
        # nothing was bought and the claim is released.
        _settle_the_claim(base, shipment_id, claim, "", access=access)
        return {"status": 400 if outcome.get("permanent") else 502,
                "provider": provider,
                "error": _text(outcome.get("error")) or
                         "the carrier could not produce a label."}

    tracking_number = _text(outcome.get("tracking_number"))
    file_id, url, file_error = _store_label(base, shipment, outcome, access=access)

    update = {}
    if tracking_number:
        update["tracking_number"] = tracking_number
    if file_id:
        update["label_file_id"] = file_id
    carrier = _text(outcome.get("carrier")) or _text(request.get("carrier"))
    if carrier:
        update["carrier"] = carrier
    if claim:
        # Bought: the label on the shipment is now what refuses a second
        # purchase, so the claim is cleared with the same write.
        update["label_purchase"] = ""
    if update:
        object_records.update_collection_record(
            "shipments", shipment_id, update, base_dir=base, actor=ACTOR,
            preserve_read_only=True, row_check=access.row_check("update", "shipments"))

    return {
        "ok": True,
        "shipment_id": shipment_id,
        "direction": "inbound" if inbound else "outbound",
        "kind": "return label" if inbound else "shipping label",
        "provider": provider,
        "tracking_number": tracking_number,
        "label_file_id": file_id,
        "label_url": url,
        "carrier": carrier or _text(shipment.get("carrier")),
        "status_of_shipment": status,
        "bought_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "slip_path": f"/shipments/{shipment_id}/slip",
        # The status ladder is not this action's business: a label on the
        # bench is not a parcel out of the door, and moving it would let a
        # printer jam look like a handover.
        "note": (_text(outcome.get("note"))
                 or "label recorded; the shipment's status is unchanged"),
        **({"label_error": file_error} if file_error else {}),
    }
