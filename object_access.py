"""The permission engine, asked from inside an object.

A page or action that reads a record with ``object_records`` gets the raw
row: no rule, no row filter, no owner check. The generic collection API
asks ``object_permissions.check_permission`` about every row it returns;
an object that reads storage directly is the ONLY gate in front of what it
shows or changes, and on 2026-11-28 sixteen of them were found showing or
changing other users' records (bug-reports/2026-11-28-*-no-owner-check,
*-exposes-any-order, ...). Every one of them already had the answer one
call away -- the same policy file the API enforces -- and had instead
either no check or a hand-written ``owner_id == user_id`` that disagreed
with the API about admins, roles assigned in the policy, and unowned rows.

So this is that call, and nothing else::

    access = object_access.Access(request.get("_identity"), base_dir=base)
    order = access.get("orders", order_id)          # None: missing OR refused
    if order is None:
        return not_found()
    lines = access.visible("order_lines", rows)     # the rows the API would list
    if not access.can("update", "scans", scan):     # before a write
        return {"status": 404, ...}

It answers exactly what ``GET /collections/{c}/records/{id}`` (or the PUT)
would answer for the same subject under the active policy, with three
deliberate differences, all towards refusing:

- **No identity is anonymous.** ``request["_identity"]`` is set by the
  server on every HTTP execution and cannot be supplied by the client (the
  server overwrites it). A request without one is an in-process call, and
  an in-process caller that wants authority says so with an explicit
  identity (``{"user_id": "system", "roles": ["admin"]}``) rather than
  getting it by omission. Objects that forward a request to another object
  forward ``_identity`` with it (site_return_form does).
- **An unreadable or invalid policy refuses everything**, admins included:
  without the policy there is no way to know who the admin roles are.
- **Project and record-share grants are not resolved.** The server folds
  ``project_access`` / ``record_shares`` into the subject before it checks;
  ``_identity`` does not carry them, so a rule that only matches through
  ``$accessible_projects`` or ``$shared_records`` does not match here and a
  sharee is refused. None of the collections these objects gate use those
  rules today. Resolve them here (not in each object) if one ever does.

And one difference that goes the OTHER way, for ``update`` and ``delete``.
The record API asks twice: once at the collection level with no record
(so a missing id cannot be told from a forbidden one), then with the
record. ``can(action, collection, record)`` asks only the second. Where a
collection has NO rule for the action, the API's first question is a 403,
while the engine, shown the record, falls through to the owner fallback
and says yes to whoever ``owner_id`` / ``user_id`` / ``created_by`` names.
So "this package grants no update" did not mean ``can("update", ...)`` was
false for the owner (measured on template_runs, wallet_entries and 27
others, 2026-11-28). A collection that must be read-only to its owners
ships an ``owner_fallback`` rule that says so
(object_permissions._owner_fallback_opt_out, docs/permissions-model.md
"Ownership"); a gate must not infer it from the absence of a grant.

``get`` answers None for a missing record and for a refused one alike, so
an object using it cannot become an existence oracle by accident: a 404
for "no such scan" and a 403 for "someone else's scan" tells a prober
which ids are real.

Field-level redaction (rule ``fields`` / ``denied_fields``, schema field
permissions) is NOT applied: an object renders the fields it chooses. An
object that renders a field a rule hides must check that itself.

What was rejected: sixteen hand-written owner checks (the existing ones
already disagreed with each other about admins and about unowned rows --
site_kitchen shows an order with a blank owner to everybody, the orders
API shows it to nobody); and routing objects through the HTTP API in
process (an object would need a credential to present, and the policy
answer is the same function either way).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Mapping

import object_collections
import object_permission_store
import object_permissions
import object_records

READ = object_permissions.READ
UPDATE = object_permissions.UPDATE
CREATE = object_permissions.CREATE
DELETE = object_permissions.DELETE


def subject_from_identity(identity: Mapping[str, Any] | None) -> object_permissions.PermissionSubject:
    """The subject the server described in ``request["_identity"]``.

    Only the four fields the server sets are read; anything else in the
    mapping (a test's ``is_admin``, a client's guess) is ignored. A malformed
    identity is anonymous.
    """
    if not isinstance(identity, Mapping):
        return object_permissions.PermissionSubject.anonymous()

    def _names(value):
        # A list, as the server sends it. A bare string is not split into
        # characters, and anything else is no roles at all.
        return [str(item) for item in value] if isinstance(value, (list, tuple)) else []

    try:
        return object_permissions.subject_from_dict({
            "user_id": identity.get("user_id") or None,
            "account_id": identity.get("account_id") or None,
            "roles": _names(identity.get("roles")),
            "subscriptions": _names(identity.get("subscriptions")),
        })
    except (TypeError, ValueError):
        return object_permissions.PermissionSubject.anonymous()


class Access:
    """One subject and the active policy, loaded once per request."""

    def __init__(self, identity: Mapping[str, Any] | None, *, base_dir: Path | str):
        self.base_dir = base_dir
        self.subject = subject_from_identity(identity)
        try:
            self.policy: object_permissions.PermissionPolicy | None = (
                object_permission_store.load_policy(base_dir))
        except (OSError, ValueError, TypeError):
            self.policy = None

    @property
    def user_id(self) -> str:
        return self.subject.user_id or ""

    @property
    def signed_in(self) -> bool:
        return self.subject.is_authenticated

    @property
    def is_admin(self) -> bool:
        return self.policy is not None and object_permissions.subject_has_admin_role(
            self.subject, self.policy)

    def can(self, action: str, collection: str, record: Mapping[str, Any] | None) -> bool:
        """May this subject do ``action`` to this record of ``collection``?

        ``record=None`` is the collection-level question; with a row filter
        in play the engine answers "allowed, subject to the filter", so a
        caller that has the record must pass it.
        """
        if self.policy is None:
            return False
        try:
            decision = object_permissions.check_permission(
                self.subject, action, policy=self.policy,
                collection=collection, record=record)
        except (TypeError, ValueError):
            return False
        return decision.allowed

    def reads_every_row(self, collection: str) -> bool:
        """May this subject read every row of ``collection``, whole?

        The question for a number computed over all of them (a code
        attention provider's count). False whenever it cannot be proved:
        see object_permissions.subject_reads_every_row.
        """
        try:
            return object_permissions.subject_reads_every_row(
                self.subject, collection, policy=self.policy)
        except (TypeError, ValueError):
            return False

    def get(self, collection: str, record_id: str, action: str = READ) -> dict[str, Any] | None:
        """The record, or None when it is missing OR this subject may not
        ``action`` it -- the same answer for both on purpose.

        Storage errors other than "no such record" propagate: an unreadable
        collection is not the same fact as an empty one, and the caller
        decides how to refuse.
        """
        if not record_id:
            return None
        try:
            record = object_records.get_collection_record(
                collection, record_id, base_dir=self.base_dir)
        except (object_records.RecordNotFoundError,
                object_records.InvalidRecordIdError,
                object_collections.CollectionNotFoundError):
            return None
        if not record or not self.can(action, collection, record):
            return None
        return record

    def visible(self, collection: str, rows: Iterable[Mapping[str, Any]],
                action: str = READ) -> list:
        """The rows this subject may ``action``, in their original order.

        An admin is decided before any rule is read, so for one the answer
        is every row without asking the engine row by row (a 20,000-row
        page_views fold should not cost 20,000 calls to learn that).
        """
        if self.is_admin:
            return list(rows)
        return [row for row in rows if self.can(action, collection, row)]
