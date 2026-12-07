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
would answer for the same subject under the active policy, with two
deliberate differences, both towards refusing:

- **No identity is anonymous.** ``request["_identity"]`` is set by the
  server on every HTTP execution and cannot be supplied by the client (the
  server overwrites it). A request without one is an in-process call, and
  an in-process caller that wants authority says so with an explicit
  identity (``{"user_id": "system", "roles": ["admin"]}``) rather than
  getting it by omission. Objects that forward a request to another object
  forward ``_identity`` with it (site_return_form does).
- **An unreadable or invalid policy refuses everything**, admins included:
  without the policy there is no way to know who the admin roles are.

Project and record-share grants ARE resolved, by the same function the
server uses (``with_grants`` below): ``_identity`` carries only the four
fields, so Access reads the subject's ``project_access``, ``projects`` and
``record_shares`` rows itself, and a rule that matches through
``$accessible_projects`` or ``$shared_records`` matches here exactly as it
does for the record API. Until 2026-12-02 they were not, so a project
member or a sharee the API allowed was refused here, and an object that
writes a request's pointer could not ask ``relation_refusal`` without
refusing them too.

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

``can`` and ``get`` do not redact fields (rule ``fields`` / ``denied_fields``,
schema field permissions): an object renders the fields it chooses. An
object that renders or forwards a field a rule hides must ask ``readable``,
which answers with the row cut down to what the subject may read, or None.

What was rejected: sixteen hand-written owner checks (the existing ones
already disagreed with each other about admins and about unowned rows --
site_kitchen shows an order with a blank owner to everybody, the orders
API shows it to nobody); and routing objects through the HTTP API in
process (an object would need a credential to present, and the policy
answer is the same function either way).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterable, Mapping

import object_collections
import object_field_permissions
import object_permission_store
import object_permissions
import object_records
import object_schemas

READ = object_permissions.READ
UPDATE = object_permissions.UPDATE
CREATE = object_permissions.CREATE
DELETE = object_permissions.DELETE


PERMISSION_ENFORCEMENT_ENV = "DBBASIC_ENABLE_PERMISSION_ENFORCEMENT"
TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def enforcement_enabled() -> bool:
    """Is the permission policy enforced? THE answer the server gives
    (`/permissions/status` mode "enforced"): object_server's
    `_permission_enforcement_enabled` is this function. A process that is not
    the server (the daemon) reads the same setting through here. Audit-only
    and off are both False: the record API then serves every row and field,
    so a derived view (notification, feed, history) is not narrower."""
    return os.environ.get(PERMISSION_ENFORCEMENT_ENV, "").strip().lower() in TRUE_VALUES


def apply_read_decision(
    record: Mapping[str, Any],
    decision: object_permissions.PermissionDecision,
    *,
    collection: str,
    subject: object_permissions.PermissionSubject,
    policy: object_permissions.PermissionPolicy,
    base_dir: Path | str,
) -> dict[str, Any]:
    """``record`` cut down to the fields ``decision`` (an allowed READ) lets
    ``subject`` see: the matched rule's ``fields`` allow-list and
    ``denied_fields``, then the schema's per-field permissions. The record
    API's redaction (object_server._apply_record_field_policy) is this
    function, so there is one implementation of field visibility. Which
    lists the decision carries is the engine's (under dron-1, every granting
    rule's, combined); the test of a field against them is
    object_permissions.rule_allows_field."""
    filtered = object_permissions.apply_rule_field_lists(record, decision)
    return object_field_permissions.redact_record(
        collection, filtered, subject=subject, policy=policy, base_dir=base_dir)


def access_for_user(user_id: str, *, base_dir: Path | str) -> "Access | None":
    """An Access for a stored user, as the server would see them when they
    sign in; None when the user is unknown, not active, or the identity
    store cannot be read (a caller that cannot say who someone is must not
    show them anything)."""
    import object_identity
    try:
        user = object_identity.get_user(str(user_id), base_dir=base_dir)
    except (LookupError, OSError, ValueError, TypeError):
        return None
    if user.get("status") != "active":
        return None
    return Access({"user_id": user.get("user_id"), "account_id": user.get("account_id"),
                   "roles": user.get("roles"), "subscriptions": user.get("subscriptions")},
                  base_dir=base_dir)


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


PROJECT_ACCESS_COLLECTION = "project_access"
PROJECTS_COLLECTION = "projects"
RECORD_SHARES_COLLECTION = "record_shares"


def _rows_where_or_empty(collection: str, field: str, value: Any, *,
                         base_dir: Path | str) -> list[dict[str, str]]:
    """The rows of ``collection`` whose ``field`` equals ``value``, read
    fresh (object_records.read_collection_records_where: the current
    stat-checked snapshot, never a cache of its own). A collection that is
    not installed or cannot be read grants nothing."""
    try:
        return object_records.read_collection_records_where(
            collection, field, value, base_dir=base_dir)
    except (
        object_collections.CollectionNotFoundError,
        object_collections.InvalidCollectionNameError,
        OSError,
        ValueError,
    ):
        return []


def with_accessible_projects(
    subject: object_permissions.PermissionSubject, *, base_dir: Path | str,
) -> object_permissions.PermissionSubject:
    """Resolve the subject's project grants and ownership before checks run.

    Grants live in the plain ``project_access`` records collection
    (project_id, user_id, permission), so sharing is data: browseable,
    audited, and versioned like every other record. Rules opt in with the
    ``$accessible_projects`` row-filter value; ``$owned_projects``
    resolves from the projects collection's owner_id, which is what lets
    "owners may share their own projects" stay a plain row filter.
    ``$writable_projects`` narrows accessible grants to rows whose
    ``permission`` is ``"write"``, for rules and transition guards that
    need more than read-only membership.

    The one implementation: the server resolves every request's subject
    with it (object_server._with_accessible_projects) and so does Access.
    """
    if subject.user_id is None:
        return subject

    access_rows = [
        record
        for record in _rows_where_or_empty(PROJECT_ACCESS_COLLECTION, "user_id", subject.user_id,
                                           base_dir=base_dir)
        if record.get("project_id")
    ]
    project_ids = [record["project_id"] for record in access_rows]
    writable_project_ids = [
        record["project_id"] for record in access_rows if record.get("permission") == "write"
    ]
    owned_project_ids = [
        record["id"]
        for record in _rows_where_or_empty(PROJECTS_COLLECTION, "owner_id", subject.user_id,
                                           base_dir=base_dir)
        if record.get("id")
    ]
    if not project_ids and not owned_project_ids:
        return subject
    return subject.with_projects(
        dict.fromkeys(project_ids),
        dict.fromkeys(owned_project_ids),
        dict.fromkeys(writable_project_ids),
    )


def with_shared_records(
    subject: object_permissions.PermissionSubject, *, base_dir: Path | str,
) -> object_permissions.PermissionSubject:
    """Resolve the subject's per-collection record shares before checks run.

    The generic sibling of ``with_accessible_projects``: grants live in the
    plain ``record_shares`` collection (collection, record_id, user_id,
    permission), written only by the owner-checked /api/share endpoint. A rule
    opts a collection into sharing with a ``{"id": "$shared_records"}`` row
    filter (or ``$writable_shared_records`` for write). Keyed by collection so
    the collection-aware resolver returns only this collection's shared ids.
    """
    if subject.user_id is None:
        return subject
    shared: dict[str, list[str]] = {}
    writable: dict[str, list[str]] = {}
    for row in _rows_where_or_empty(RECORD_SHARES_COLLECTION, "user_id", subject.user_id,
                                    base_dir=base_dir):
        coll, rid = row.get("collection"), row.get("record_id")
        if not coll or not rid:
            continue
        shared.setdefault(coll, []).append(rid)
        if row.get("permission") == "write":
            writable.setdefault(coll, []).append(rid)
    if not shared:
        return subject
    return subject.with_shares(
        {k: list(dict.fromkeys(v)) for k, v in shared.items()},
        {k: list(dict.fromkeys(v)) for k, v in writable.items()},
    )


def with_grants(
    subject: object_permissions.PermissionSubject, *, base_dir: Path | str,
) -> object_permissions.PermissionSubject:
    """The subject with its project grants and record shares resolved: what
    the server checks every request with, and what Access checks with."""
    return with_shared_records(with_accessible_projects(subject, base_dir=base_dir),
                               base_dir=base_dir)


class PolicyUnreadableError(RuntimeError):
    """The permission policy cannot be read, so a require fence cannot be
    applied. Raised by Access.fenced, within_requires and row_check rather
    than answering "no rows": a fold over nothing reads as "nothing to bill",
    "no timer running", "nothing pending", which is a wrong answer, not a
    refusal. The server answers an object that ends in it 503."""

    def __init__(self, message: str = ("The permission policy cannot be read, so this cannot be "
                                       "answered safely. Nothing was read or written.")):
        super().__init__(message)


class EvidenceFencedError(RuntimeError):
    """A gate (a ceiling, a limit, an "already done" check, a capacity, a
    number allocation, a balance) must sum every row of its evidence, and a
    require rule fences some of those rows from the caller. Summing only the
    rows the caller may see would let money or goods out twice, so the gate
    refuses instead (Access.refuse_if_fenced). The server answers 403."""

    def __init__(self, message: str = ("A required condition hides records this decision depends "
                                       "on, so nothing was done.")):
        super().__init__(message)


# What a package object must never swallow in a broad except: a fence it
# could not apply, a write storage refused, and gate evidence it may not see.
# Every touched file re-raises these first (tests/test_object_access_guard.py).
MUST_ESCAPE = (PolicyUnreadableError, EvidenceFencedError, object_records.RowRefusedError)


class Access:
    """One subject and the active policy, loaded once per request."""

    def __init__(self, identity: Mapping[str, Any] | None, *, base_dir: Path | str):
        self.base_dir = base_dir
        self.subject = with_grants(subject_from_identity(identity), base_dir=base_dir)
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

    def readable(self, collection: str, record: Mapping[str, Any] | None) -> dict[str, Any] | None:
        """``record`` as this subject may read it: None when the row itself
        is refused (or the policy or schema cannot be read), else a copy
        with every field a rule or the schema hides from them removed. What
        a notification, feed entry or history line may be built from."""
        if self.policy is None or not isinstance(record, Mapping):
            return None
        try:
            decision = object_permissions.check_permission(
                self.subject, READ, policy=self.policy,
                collection=collection, record=record)
            if not decision.allowed:
                return None
            return apply_read_decision(
                record, decision, collection=collection, subject=self.subject,
                policy=self.policy, base_dir=self.base_dir)
        except (TypeError, ValueError, OSError):
            return None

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

    def within_requires(self, action: str, collection: str, record: Mapping[str, Any] | None) -> bool:
        """Does ``record`` meet every require rule that fences this subject
        doing ``action`` on ``collection``? The engine's require step alone
        (object_permissions.failing_require), for the one shape ``can`` does
        not cover: code whose own check is stricter than the rules (the
        caller's own rows, a role-only object) and so never asks ``can``,
        and a write that must hold the fence on the row AFTER its change.
        Not a grant: True says only that no require refuses the row. An
        admin role is always True. With permissions not enforced this is True
        for every row and the policy is not consulted, as for the record API;
        enforced, a policy that cannot be read raises PolicyUnreadableError."""
        if not isinstance(record, Mapping):
            return False
        if not self.fences_apply:
            return True
        if self.policy is None:
            raise PolicyUnreadableError()
        try:
            return object_permissions.failing_require(
                self.subject, action, policy=self.policy, collection=collection, record=record) is None
        except (TypeError, ValueError):
            return False

    def fenced(self, collection: str, rows: Iterable[Mapping[str, Any]], action: str = READ) -> list:
        """The rows that meet every require rule fencing this subject (see
        ``within_requires``), in their order: what an owner-scoped fold or
        a role-only object must pass the rows it read through before using
        them. Every row when the policy holds no require (the common case,
        asked once, not per row), and every row with permissions not
        enforced. Enforced, a policy that cannot be read raises
        PolicyUnreadableError: an unreadable policy is not "no rows".

        Only for rows shown to the caller or copied into what the caller
        gets. A read that is EVIDENCE for a gate (a ceiling, a limit, an
        "already done" check, a capacity, a number, a balance) must not be
        fenced: it reads every row and calls ``refuse_if_fenced``."""
        rows = list(rows)
        if not self.fences_apply:
            return rows
        if self.policy is None:
            raise PolicyUnreadableError()
        if not object_permissions.has_require_rules(self.policy) or self.is_admin:
            return rows
        return [row for row in rows if self.within_requires(action, collection, row)]

    @property
    def fences_apply(self) -> bool:
        """Do require fences apply at all? Only with permissions enforced:
        off, every fence, row check and evidence check is a no-op that never
        consults the policy, so a box without enforcement behaves as it did
        before require rules existed, whatever its policy file holds."""
        return enforcement_enabled()

    def refuse_if_fenced(self, collection: str, rows: Iterable[Mapping[str, Any]],
                         action: str = READ) -> None:
        """For a gate's evidence, read UNFENCED: raise EvidenceFencedError
        when a require rule fences any of ``rows`` (the rows the gate sums or
        checks) from this subject. The gate then refuses (the server answers
        403) instead of deciding on part of its evidence::

            # access: gate evidence (unfenced; refuses if any row is fenced)
            entries = object_records.read_collection_records("wallet_entries", base_dir=base)
            mine = [e for e in entries if e.get("generated_from") in markers]
            access.refuse_if_fenced("wallet_entries", mine)
        """
        rows = list(rows)
        if rows and len(self.fenced(collection, rows, action)) != len(rows):
            raise EvidenceFencedError()

    def fenced_row(self, collection: str, row: Mapping[str, Any], action: str = READ):
        """``row`` when it meets every require rule fencing this subject
        (``within_requires``); otherwise object_records.RecordNotFoundError,
        as for a missing row, so a ``get_collection_record`` an object made
        under an exemption is fenced where it is read::

            order = access.fenced_row("orders", object_records.get_collection_record(
                "orders", order_id, base_dir=base))
        """
        if not self.within_requires(action, collection, row):
            raise object_records.RecordNotFoundError(f"Record not found: {collection}")
        return row

    def row_check(self, action: str, collection: str):
        """A ``row_check`` for object_records.create_collection_record /
        update_collection_record: the require rules, asked of the row
        exactly as storage would write it (after defaults and computed
        fields), under the write lock. A row they refuse raises
        object_records.RowRefusedError and nothing is written. None (nothing
        to ask) when the policy holds no require or the subject is an
        admin; PolicyUnreadableError, before anything is written, when the
        policy cannot be read; None with permissions not enforced. Pass it
        on every write an object makes for a person, so a
        write cannot move a row out of a fence its gate checked it was in::

            object_records.update_collection_record(
                "scans", scan_id, changes, base_dir=base,
                row_check=access.row_check("update", "scans"))
        """
        if not self.fences_apply:
            return None
        if self.policy is None:
            raise PolicyUnreadableError()
        if not object_permissions.has_require_rules(self.policy) or self.is_admin:
            return None

        def check(row: Mapping[str, Any]) -> str | None:
            if self.within_requires(action, collection, row):
                return None
            return (f"This {collection} row would be outside a required condition for you, "
                    "so it cannot be written. Nothing was written.")
        return check

    def transition_guards(self) -> dict[str, Any]:
        """The keyword arguments that make object_records.update_collection_record
        judge a schema's transition guards (``when`` and, DRON A6,
        ``principal``) for this subject, as the record API's PUT does::

            object_records.update_collection_record(
                "tasks", task_id, {"status": "approved"}, base_dir=base,
                row_check=access.row_check("update", "tasks"),
                **access.transition_guards())

        A write that does not pass them is a trusted, storage-level move:
        the transitions map is checked, its guards are not (as for the
        daemon, imports and every package object written before A6). No
        identity is anonymous here as everywhere in Access, so a request
        without ``_identity`` meets only ``public`` guards and a ``when``
        on ``$user_id`` never holds for it. Unlike the require fences this
        does not depend on enforcement: the record API judges guards in
        every mode, and so does this. An unreadable policy gives the
        subject only the roles its identity carries (fewer, never more)."""
        return {"transition_subject": self.subject, "transition_policy": self.policy}

    def relation_refusal(self, collection: str, record: Mapping[str, Any],
                         existing: Mapping[str, Any] | None = None):
        """The record API's answer to a write of ``record`` that points a
        relation at a record this subject may not act on: ``(status,
        body)``, or None when every declared pointer is allowed.

        Asked by an object about to write a row through ``object_records``
        with pointers it took from the request, so the row points only
        where ``POST /collections/{collection}/records`` would have let the
        same subject point it. See ``relation_refusal`` below.

        Unlike the record API, a missing target is refused here too, with
        the same answer as one the subject may not read: the object has not
        yet written anything (bytes, a file) that relation validation would
        leave behind, and a missing id and a hidden one stay one answer.
        """
        return relation_refusal(collection, record, subject=self.subject,
                                policy=self.policy, base_dir=self.base_dir,
                                existing=existing, refuse_missing=True)


def relation_requirements(collection: str, *, base_dir: Path | str) -> list[tuple[str, str, str]]:
    """(field, target collection, action) for every relation the schema says
    the writer must be allowed to act on: ``"relation": {"collection": ...,
    "requires": "read" | "update"}`` (docs/permissions-model.md, "Pointing at
    a record you may not act on"). Empty for a collection with no schema."""
    try:
        schema = object_schemas.get_schema(collection, base_dir=base_dir)
    except (object_schemas.InvalidSchemaNameError, object_schemas.SchemaNotFoundError):
        return []
    fields = schema.get("fields") if isinstance(schema, dict) else None
    required = []
    for field in fields if isinstance(fields, list) else []:
        if not isinstance(field, dict) or not isinstance(field.get("name"), str):
            continue
        relation = field.get("relation")
        if not isinstance(relation, dict):
            continue
        action = relation.get("requires")
        target = relation.get("collection")
        if isinstance(action, str) and action and isinstance(target, str) and target:
            required.append((field["name"], target, action))
    return required


def relation_refusal(
    collection: str,
    record: Mapping[str, Any],
    *,
    subject: object_permissions.PermissionSubject,
    policy: object_permissions.PermissionPolicy | None,
    base_dir: Path | str,
    existing: Mapping[str, Any] | None = None,
    refuse_missing: bool = False,
):
    """Refuse a write that points a relation at a record ``subject`` may not
    act on: ``(status, body)``, or None to let it through.

    The one implementation of ``relation.requires``, for the record API
    (object_server, which sends what this returns) and for every object
    that writes such a row itself (``Access.relation_refusal``). The rules
    decide who may write THIS row; this decides whether the writer may touch
    the row it points at. Each relation that declares ``requires`` and has a
    value is checked on create, and on update only when the value changes
    (a row may keep pointing where it was allowed to point). The target is
    read under the same policy for the same subject: the write goes ahead
    only if the engine lets the subject ``read`` it and, for ``update``,
    ``update`` it.

    Fails closed: a target that cannot be read is 503, a policy that cannot
    be evaluated 500 (and one that could not be loaded, None, 503). A target the subject may not even read is answered
    exactly like a missing one (the 400 relation validation gives), so this
    is no oracle for which ids exist. A missing target is left to that
    validation, unless ``refuse_missing``, when it gets that same 400 here.
    """
    for name, target, action in relation_requirements(collection, base_dir=base_dir):
        raw = record.get(name)
        value = "" if raw is None else str(raw)
        if not value.strip():
            continue
        if existing is not None and value == ("" if existing.get(name) is None else str(existing.get(name))):
            continue
        if policy is None:
            return 503, {"status": "error",
                         "error": (f"The permission policy is unreadable, so whether you may "
                                   f"point '{name}' at {target}/{value} cannot be checked. "
                                   "Nothing was written.")}
        missing = (400, {"status": "error",
                         "error": f"Record field '{name}' references a missing record: {target}/{value}"})
        try:
            parent = object_records.get_collection_record(target, value, base_dir=base_dir)
        except (
            object_collections.CollectionNotFoundError,
            object_collections.InvalidCollectionNameError,
            object_records.RecordNotFoundError,
            object_records.InvalidRecordIdError,
        ):
            if refuse_missing:
                return missing
            continue  # relation validation in object_records answers a missing target
        except Exception:
            return 503, {"status": "error",
                         "error": (f"{target} could not be read, so whether you may point "
                                   f"'{name}' at {target}/{value} cannot be checked. Nothing "
                                   "was written.")}
        try:
            readable = object_permissions.check_permission(
                subject, object_permissions.READ, policy=policy, collection=target, record=parent
            ).allowed
            allowed = readable and (
                action == object_permissions.READ
                or object_permissions.check_permission(
                    subject, action, policy=policy, collection=target, record=parent
                ).allowed
            )
        except ValueError as exc:
            return 500, {"status": "error", "error": f"Permission policy is invalid: {exc}"}
        if not readable:
            return missing
        if not allowed:
            return 403, {"status": "error",
                         "error": (f"Record field '{name}' points at {target}/{value}, which you "
                                   f"may not {action}. A {collection} row acts on the record it "
                                   f"points at, so only someone allowed to {action} that record "
                                   "may write one."),
                         "code": "forbidden",
                         "field": name}
    return None
