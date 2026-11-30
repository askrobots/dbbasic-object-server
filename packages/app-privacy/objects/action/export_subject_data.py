"""action_export_subject_data -- everything this server holds against one
email address, folded into one JSON document.

POST {email} -> {ok, email, collections: {...}, counts: {...}, searched: [...],
                 unavailable: [...], not_searchable: [...]}

The access/portability half of a subject request, and the half this system
can do honestly. Almost everything a customer gives this server is keyed
by an email address -- orders, invoices, disputes, a clinic's patients --
and the rest hangs off those by id: payments belong to an invoice,
shipments to an order, appointments to a patient. So the export is a fold,
not a search, and it can be complete in a way a keyword search over a
database never is.

## What it folds: the schemas say, not this file

Each installed collection's schema declares its part (docs/package-
authoring.md, "Personal data: the subject export"):

- a field with `"subject": "email"` holds the data subject's email address:
  a row whose value is the subject's address is theirs;
- a field with `"subject": "relation"` is a relation to a record already
  proven to be the subject's: a row pointing at one of those is theirs too
  (followed to a fixpoint, so treatment notes -> appointments -> patients
  works however deep);
- a root `"subject_exempt": "<why>"` says the collection cannot be searched
  for a person, and why; the reason is returned in `not_searchable`.

It used to be a hard-coded list of twelve (collection, field) pairs here.
A package nobody had added to it -- a clinic's `patients`, keyed by email,
and its appointments and treatment notes, keyed to a patient by id -- was
silently missing from the answer, and a missing collection reads as "we
hold nothing else" (bug-reports/2026-11-30-03-21-08). Now the package that owns the
data says what in it is personal, and an installed collection with an
email-like field that declares nothing is named in `not_searchable` as
undeclared rather than skipped in silence. tests/test_privacy.py fails when
a shipped schema has an email-like field and no declaration.

## The property it is judged on: nothing keyed to anybody else

An export that leaks a second customer's order into the first customer's
subject request is not a partial success, it is a data breach performed by
the compliance feature. So relations run only in the safe direction: the
subject's own rows' ids select the rows that point at them, and a row whose
parent is not the subject's is never looked at again. A relation is
followed only where its schema declares `"subject": "relation"`: a pointer
to a shared record (a product, a price list) is never a way in.
tests/test_privacy.py stages two customers and asserts one export contains
nothing of the other's -- that is the test that matters here.

## Admin-executed, always

There is no self-service door. A page that returned somebody's entire
order history to whoever typed their email address would be a lookup
oracle for anyone who knows a customer's address, and the identity check a
real subject request needs -- "prove you are this person" -- is a human
judgement rather than an HTTP parameter. So this refuses anyone who is not
an operator, and the operator runs it after satisfying themselves who they
are talking to.

## What it deliberately does NOT return, and says so

`page_views` and untethered `conversions` rows are keyed by IP address and
by an opaque visitor token with no link to a person. They cannot be
searched for a subject in either direction, and guessing -- "these hits
came from an address that once loaded her invoice" -- would invent a link
this system spent real effort not creating. Their schemas say so
(`subject_exempt`) and the reason is returned rather than the collection
silently omitted, because a silent omission reads as "we hold nothing".

Conversions ARE returned where they are genuinely identifiable: a row
whose `user_id` is this subject's account, or whose provenance names one
of their own orders or invoices.

## There is no erasure here, and that is a decision rather than a gap

Do not add one to this object. Erasure and Doctrine #8 (evidence is never
edited) genuinely conflict: orders, invoices and payments are business
records with statutory retention, and deleting a row an invoice
references does not anonymise a customer, it breaks the ledger. The
resolution the plan argues for is redaction-with-a-tombstone -- the LEDGER
keeps the fact, the CONTACT record loses the identifier, and the tombstone
records that a redaction happened so a later reader knows the gap is
deliberate rather than corruption. That needs a doctrine decision about
which fields are contact and which are evidence, per collection, and how
long each is retained, before any code is written. It is an open decision
for the owner. A `delete_subject_data` written before that decision would
make the choice silently, one collection at a time, in the one place it
can never be undone. The `subject` declarations say what is personal; they
deliberately say nothing about what may be erased.
"""

import json
import os

import object_identity
import object_records
import object_schemas

ACTOR = "action_export_subject_data"
DATA_DIR_ENV = "DBBASIC_DATA_DIR"

SUBJECT_EMAIL = "email"
SUBJECT_RELATION = "relation"

# A field that looks like it holds an email address: named *email*, typed
# email, or one of the recipient names the mail-sending collections use.
# Used only to NAME a collection that declares nothing; it never decides
# what is searched.
EMAIL_LIKE_NAMES = ("sent_to", "to")

# Declarations a shipped schema is owed but does not carry yet, because its
# package is being changed elsewhere at the same time. Applied only while
# the installed schema says nothing about that field, and
# tests/test_privacy.py fails as soon as the shipped schema declares it, so
# an entry cannot outlive its reason. (collection, field, kind)
PENDING_DECLARATIONS = (
    ("carts", "customer_email", SUBJECT_EMAIL),
)

CONVERSIONS = "conversions"


def _base_dir():
    return os.environ.get(DATA_DIR_ENV, "data")


def _rows(collection, base):
    """A collection's rows, or None when they cannot be read.

    None and [] are different answers and the export reports them
    differently: "this server could not look" is not "this person has
    none"."""
    try:
        # access: admin-only object (execute grant role:admin)
        return object_records.read_collection_records(collection, base_dir=base)
    except Exception:
        return None


def _matches(row, field, email):
    return str(row.get(field) or "").strip().lower() == email


def email_like(field):
    name = str(field.get("name") or "")
    return ("email" in name or str(field.get("type") or "") == "email"
            or name in EMAIL_LIKE_NAMES)


def relation_target(field):
    relation = field.get("relation")
    if isinstance(relation, str):
        return relation.strip()
    if isinstance(relation, dict):
        return str(relation.get("collection") or "").strip()
    return ""


def declarations(schemas):
    """What the export folds, read from `schemas` ({name: schema}).

    Returns (email_keyed, linked, exempt, undeclared):
    `email_keyed` {collection: [field, ...]}; `linked` [(collection, field,
    target collection)]; `exempt` [{collection, reason}] from
    `subject_exempt`; `undeclared` [{collection, fields, undeclared, reason}]
    for a collection with an email-like field that declares nothing. Pure,
    so a test can hand it the shipped schemas."""
    pending = {}
    for collection, field_name, kind in PENDING_DECLARATIONS:
        pending.setdefault(collection, {})[field_name] = kind
    email_keyed, linked, exempt, undeclared = {}, [], [], []
    for name in sorted(schemas):
        schema = schemas[name] or {}
        silent = []
        for field in schema.get("fields") or []:
            if not isinstance(field, dict):
                continue
            field_name = str(field.get("name") or "")
            kind = field.get("subject") or pending.get(name, {}).get(field_name)
            if kind == SUBJECT_EMAIL:
                email_keyed.setdefault(name, []).append(field_name)
            elif kind == SUBJECT_RELATION and relation_target(field):
                linked.append((name, field_name, relation_target(field)))
            elif email_like(field):
                silent.append(field_name)
        reason = schema.get("subject_exempt")
        if isinstance(reason, str) and reason.strip():
            exempt.append({"collection": name, "reason": reason.strip()})
        elif silent:
            undeclared.append({
                "collection": name,
                "fields": silent,
                "undeclared": True,
                "reason": (
                    "Holds an email-like field (" + ", ".join(silent) + ") but its "
                    "schema declares no \"subject\" key, so whether its rows are a "
                    "person's is not stated and it was NOT searched. Check it by "
                    "hand, and have its package mark the field \"subject\": "
                    "\"email\" (or the schema \"subject_exempt\" with the reason)."),
            })
    return email_keyed, linked, exempt, undeclared


def _installed_schemas(base):
    """({name: schema} for every collection installed here, [names whose
    schema could not be read]), or (None, None) when the installed
    collections cannot even be listed."""
    try:
        names = [summary["name"] for summary in object_schemas.list_schemas(base_dir=base)]
    except Exception:
        return None, None
    schemas, unreadable = {}, []
    for name in names:
        try:
            schemas[name] = object_schemas.get_schema(name, base_dir=base)
        except Exception:
            unreadable.append(name)
    return schemas, unreadable


def _subject_user_id(base, email):
    """The account id for this email, if this server has one.

    Read from identity rather than guessed, and used only to select
    conversion rows that already name it.
    """
    try:
        users = object_identity.list_users(base_dir=base)
    except Exception:
        return ""
    for user in users:
        if str(user.get("email") or "").strip().lower() == email:
            return str(user.get("user_id") or "")
    return ""


def _identifiable_conversions(base, email, order_ids, invoice_ids):
    """Conversion rows that genuinely name this subject.

    Two ways a row can: it carries their account id, or its provenance
    blob names a record already proven to be theirs
    (`{"source": "orders/ord-1"}`). Nothing is matched by visitor token --
    that token is anonymous by construction and joining it to a person
    here would perform exactly the de-anonymisation the analytics rules
    forbid, inside the feature meant to protect them.
    """
    rows = _rows(CONVERSIONS, base)
    if rows is None:
        return None

    user_id = _subject_user_id(base, email)
    sources = {f"orders/{oid}" for oid in order_ids}
    sources |= {f"invoices/{iid}" for iid in invoice_ids}

    matched = []
    for row in rows:
        row_user = str(row.get("user_id") or "").strip()
        if user_id and row_user == user_id:
            matched.append(row)
            continue
        try:
            metadata = json.loads(str(row.get("metadata") or "") or "{}")
        except (TypeError, ValueError):
            continue
        source = str((metadata or {}).get("source") or "").strip()
        if source and source in sources:
            matched.append(row)
    return matched


def POST(request):
    identity = (request or {}).get("_identity") or {}
    if "admin" not in (identity.get("roles") or []):
        # No self-service door on purpose -- see the module docstring.
        return {"status": 403,
                "error": "Only an operator may export a subject's data. "
                         "Identifying the person asking is a human judgement, "
                         "not an HTTP parameter."}

    email = str((request or {}).get("email") or "").strip().lower()
    if not email:
        return {"status": 400, "error": "email is required"}

    base = _base_dir()
    schemas, unreadable = _installed_schemas(base)
    if schemas is None:
        # Not knowing what is installed is not "nothing is installed".
        return {"status": 503,
                "error": "The installed collections could not be listed, so what "
                         "this server holds about anyone cannot be stated. Nothing "
                         "was exported."}
    email_keyed, linked, exempt, undeclared = declarations(schemas)

    unavailable = set(unreadable)
    rows_by = {}

    def rows_of(collection):
        if collection not in rows_by:
            rows_by[collection] = _rows(collection, base) if collection in schemas else None
            if rows_by[collection] is None:
                unavailable.add(collection)
        return rows_by[collection]

    # Ids proven to belong to this subject, per collection. A row reached by
    # a relation is selected from these and never from the email again, so
    # it can only be reached through a record already established as theirs.
    owned = {}
    for collection, fields in email_keyed.items():
        rows = rows_of(collection)
        if rows is not None:
            owned[collection] = {str(row.get("id") or "") for row in rows
                                 if any(_matches(row, field, email) for field in fields)}
    for collection, _field, target in linked:
        if rows_of(collection) is not None:
            owned.setdefault(collection, set())
        if target not in schemas:
            unavailable.add(target)

    # Follow relations to a fixpoint: appointments from patients, then the
    # treatment notes of those appointments. A pass only ever adds ids and
    # there are finitely many rows, so it ends.
    grew = True
    while grew:
        grew = False
        for collection, field, target in linked:
            rows = rows_by.get(collection)
            parents = owned.get(target, set()) - {""}
            if rows is None or not parents:
                continue
            mine = owned[collection]
            for row in rows:
                row_id = str(row.get("id") or "")
                if (row_id and row_id not in mine
                        and str(row.get(field) or "").strip() in parents):
                    mine.add(row_id)
                    grew = True

    collections = {}
    counts = {}
    for collection in sorted(owned):
        ids = owned[collection] - {""}
        matched = [row for row in rows_by[collection] if str(row.get("id") or "") in ids]
        collections[collection] = matched
        counts[collection] = len(matched)

    if CONVERSIONS in schemas:
        conversions = _identifiable_conversions(
            base, email, owned.get("orders", set()), owned.get("invoices", set()))
        if conversions is None:
            unavailable.add(CONVERSIONS)
        else:
            collections[CONVERSIONS] = conversions
            counts[CONVERSIONS] = len(conversions)

    return {
        "status": 200,
        "ok": True,
        "email": email,
        "collections": collections,
        "counts": counts,
        "total": sum(counts.values()),
        # Every installed collection a declaration made this export look in.
        "searched": sorted(collections),
        # Collections it could NOT look in: one a declaration here points at
        # that this box does not have, or one whose schema or rows could not
        # be read. Kept apart from the ones it read and found nothing in:
        # "we could not look" and "you have none" are different answers to
        # a subject request and only one of them is about them.
        "unavailable": sorted(unavailable),
        # Installed collections this export cannot search for a person, each
        # with the reason: declared by its schema (`subject_exempt`), or
        # holding an email-like field and declaring nothing (`undeclared`).
        "not_searchable": exempt + undeclared,
        # Erasure is deliberately not offered here. See the docstring.
        "erasure": "Not available through this action. Business records have "
                   "a statutory retention period and the redaction design "
                   "that would honour an erasure request without breaking the "
                   "ledger has not been decided yet; write to the contact "
                   "address on /privacy.",
    }
