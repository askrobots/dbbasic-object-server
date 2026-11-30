"""A row that points at a record acts on it: refunds, payments and `relation.requires`.

Found by a simulated-company trial, reproduced here through the real HTTP API
with enforcement on: any registered user could refund any customer's payment.
`POST /collections/refunds/records {"payment_id": <ann's payment>, "amount_cents":
5000, "owner_id": <mallory>}` was 201. The create rule asks only that the new
row's owner_id be the caller's; hook_refunds and its locked check ask only that
the refund fits the payment's headroom; nothing asked whether the caller may act
on the payment. The same shape let anybody record a payment against anybody's
invoice, which moves that invoice's paid and balance amounts.

The fix is the schema's: a relation may declare `"requires": "read" | "update"`,
and the record API then lets a subject write that pointer only if the engine
would let the same subject read (and, for update, update) the target row. These
tests pin both the refund and the payment hole closed and the mechanism's edges:
the parent's owner, an admin and a granted role still get through; a reader who
may not update gets a 403 that says why; a target the writer may not see at all
is answered exactly like one that does not exist.
"""

import json

import pytest

import object_permission_store
import object_permissions
import object_schemas
from scripts.try_package import Sandbox

INVOICES = "/collections/invoices/records"
PAYMENTS = "/collections/payments/records"
REFUNDS = "/collections/refunds/records"


def _grant(box, rule):
    """Append one rule to the sandbox's live policy (an operator's edit)."""
    policy = object_permission_store.load_policy(box.data_dir)
    payload = object_permissions.policy_to_dict(policy)
    payload["rules"].append(rule)
    object_permission_store.replace_policy(payload, base_dir=box.data_dir)


@pytest.fixture
def box():
    with Sandbox(["app-payments"]) as sandbox:
        # ann runs the books: an invoice's status and total are staff fields
        # since app-invoices 0.15.0 (a machine-raised invoice's owner is the
        # customer it bills), so the clerk who issues one holds role:manager.
        sandbox.add_user("ann", roles=["manager"])
        # Since app-payments 0.7.0 no plain registered user may file a refund
        # at all (a payment's owner is the payer), nor since 0.8.0 record a
        # payment. mallory holds a role that files refunds and payments of
        # her own and nothing else, which is the shape the
        # pointer check below has to hold against: a writer allowed to create
        # the row, pointing it at a payment she has nothing to do with.
        sandbox.add_user("mallory", roles=["clerk"])
        sandbox.add_user("carol", roles=["auditor"])
        sandbox.add_user("bea", roles=["bookkeeper"])
        _grant(sandbox, {"effect": "allow", "principal": "role:auditor", "actions": ["read"],
                         "collection": "payments", "reason": "auditors read every payment"})
        _grant(sandbox, {"effect": "allow", "principal": "role:bookkeeper",
                         "actions": ["read", "update"], "collection": "payments",
                         "reason": "bookkeepers work every payment"})
        _grant(sandbox, {"effect": "allow", "principal": "role:auditor", "actions": ["create"],
                         "collection": "refunds", "row_filter": {"owner_id": "$user_id"},
                         "reason": "test: an auditor may file refunds of their own"})
        _grant(sandbox, {"effect": "allow", "principal": "role:clerk", "actions": ["create"],
                         "collection": "refunds", "row_filter": {"owner_id": "$user_id"},
                         "reason": "test: a clerk may file refunds of their own"})
        # Likewise payments (staff-only since app-payments 0.8.0).
        _grant(sandbox, {"effect": "allow", "principal": "role:clerk", "actions": ["create"],
                         "collection": "payments", "row_filter": {"owner_id": "$user_id"},
                         "reason": "test: a clerk may record payments of their own"})
        yield sandbox


def _ann_paid_invoice(box, total=10000):
    status, body = box.call("ann", "POST", INVOICES, {
        "number": "INV-1", "customer_name": "Acme", "status": "sent",
        "total_cents": total, "owner_id": "ann"})
    assert status == 201, body
    invoice_id = body["record"]["id"]
    status, body = box.call("ann", "POST", PAYMENTS, {
        "invoice_id": invoice_id, "amount_cents": total, "received_on": "2026-11-02",
        "owner_id": "ann"})
    assert status == 201, body
    return invoice_id, body["record"]["id"]


def _refund(box, user, payment_id, amount=5000):
    return box.call(user, "POST", REFUNDS, {
        "payment_id": payment_id, "amount_cents": amount, "refunded_on": "2026-11-03",
        "owner_id": user})


def _refunded(box, payment_id):
    status, body = box.call("admin", "GET", f"{PAYMENTS}/{payment_id}")
    assert status == 200, body
    return int(body["record"].get("refunded_cents") or 0)


def test_a_registered_user_cannot_refund_another_customers_payment(box):
    """The reported hole: mallory refunded half of ann's payment and got 201.
    Money left an account she has nothing to do with."""
    _, payment_id = _ann_paid_invoice(box)
    status, body = _refund(box, "mallory", payment_id)
    assert status == 400, body
    assert body["error"] == f"Record field 'payment_id' references a missing record: payments/{payment_id}"
    assert _refunded(box, payment_id) == 0
    status, body = box.call("admin", "GET", f"{REFUNDS}?payment_id={payment_id}")
    assert status == 200 and body["records"] == []


def test_the_refusal_is_the_same_answer_a_missing_payment_gets(box):
    """A payment mallory may not see answers like one that does not exist, so
    the refund form is no oracle for other people's payment ids."""
    _, payment_id = _ann_paid_invoice(box)
    missing = "00000000-0000-4000-8000-000000000000"
    hidden = _refund(box, "mallory", payment_id)
    absent = _refund(box, "mallory", missing)
    assert hidden[0] == absent[0] == 400
    assert hidden[1]["error"].replace(payment_id, "X") == absent[1]["error"].replace(missing, "X")


def test_a_registered_user_cannot_record_a_payment_against_another_users_invoice(box):
    """Same shape one level up: a payment against ann's invoice marks it paid
    (or part paid) whoever recorded it."""
    invoice_id, _ = _ann_paid_invoice(box, total=20000)
    status, body = box.call("mallory", "POST", PAYMENTS, {
        "invoice_id": invoice_id, "amount_cents": 1, "received_on": "2026-11-03",
        "owner_id": "mallory"})
    assert status == 400, body
    assert "references a missing record" in body["error"]
    status, body = box.call("admin", "GET", f"{PAYMENTS}?invoice_id={invoice_id}")
    assert [row["owner_id"] for row in body["records"]] == ["ann"]


def test_the_person_who_recorded_the_payment_still_refunds_it(box):
    """The person who recorded the payment (staff: role:manager since
    app-payments 0.7.0) refunds it, ceiling and all."""
    _, payment_id = _ann_paid_invoice(box)
    status, body = _refund(box, "ann", payment_id, amount=4000)
    assert status == 201, body
    assert _refunded(box, payment_id) == 4000
    status, body = _refund(box, "ann", payment_id, amount=7000)
    assert status == 409, body                                    # the ceiling still holds


def test_an_admin_refunds_any_payment(box):
    _, payment_id = _ann_paid_invoice(box)
    status, body = box.call("admin", "POST", REFUNDS, {
        "payment_id": payment_id, "amount_cents": 100, "refunded_on": "2026-11-03",
        "owner_id": "ann"})
    assert status == 201, body


def test_a_role_that_may_read_the_payment_but_not_update_it_gets_a_403_saying_why(box):
    """carol (auditor) may read every payment and file refunds of her own, but
    may not update the payment, so she may not refund it. She can see it, so
    the answer can say so."""
    _, payment_id = _ann_paid_invoice(box)
    status, body = _refund(box, "carol", payment_id)
    assert status == 403, body
    assert body["code"] == "forbidden" and body["field"] == "payment_id"
    assert "may not update" in body["error"]
    assert _refunded(box, payment_id) == 0


def test_a_role_granted_update_on_payments_may_record_a_payment_and_refund_on_them(box):
    """A grant on the parent is what the check reads: bea's role may update
    every payment, and refunds are hers to file once she may create them."""
    _grant(box, {"effect": "allow", "principal": "role:bookkeeper", "actions": ["create", "read"],
                 "collection": "refunds", "row_filter": {"owner_id": "$user_id"},
                 "reason": "test: bookkeepers file refunds"})
    _, payment_id = _ann_paid_invoice(box)
    status, body = _refund(box, "bea", payment_id, amount=250)
    assert status == 201, body
    assert _refunded(box, payment_id) == 250


def test_the_shipped_schemas_declare_the_requirement():
    """The check is wired by the schema: a refunds.json without `requires` on
    payment_id passes every hook test and reopens the hole."""
    refunds = json.loads(open("packages/app-payments/schemas/refunds.json").read())
    payments = json.loads(open("packages/app-payments/schemas/payments.json").read())
    by_name = {field["name"]: field for field in refunds["fields"]}
    assert by_name["payment_id"]["relation"]["requires"] == "update"
    by_name = {field["name"]: field for field in payments["fields"]}
    assert by_name["invoice_id"]["relation"]["requires"] == "update"


def test_an_unknown_requires_value_is_refused_at_install():
    """A typo ("updtae") would check nothing while reading as if it did."""
    with pytest.raises(ValueError, match="requires"):
        object_schemas._normalize_field(
            {"name": "payment_id", "relation": {"collection": "payments", "requires": "updtae"}},
            schema="refunds")
