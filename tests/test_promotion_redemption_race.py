"""A promotion's caps are enforced inside the write lock, not before it.

Found by simulation: 20 concurrent guest checkouts against a
max_redemptions=1 code all got the discount.  The gate in checkout is a
read; between it and the redemption write any number of shoppers pass it.
The cap and the per-customer limit are now a schema `locked_checks` entry
(hook_promotion_redemptions.LOCKED_CHECK), so every writer meets them.
"""

import threading

import pytest

import object_promotions
import object_records
from test_promotions import (cart_items_for, checkout_as, product,
                             promotion, rows, setup_env, stock_in)


def _baskets(data_dir, count, *, emails):
    product(data_dir, "p1", "Enamel Mug", 10000)
    stock_in(data_dir, "p1", 100)
    for i in range(count):
        token = f"race-session-token-{i:02d}-abcdefghij"
        cart_items_for(data_dir, f"rc{i}", token, f"ri{i}")
    return [(f"race-session-token-{i:02d}-abcdefghij", emails(i))
            for i in range(count)]


def _stampede(objects_root, baskets):
    start = threading.Barrier(len(baskets))
    answers = [None] * len(baskets)

    def go(i, token, email):
        start.wait()
        answers[i] = checkout_as(objects_root, token, email,
                                 promo_code="SPRING20")

    threads = [threading.Thread(target=go, args=(i, t, e))
               for i, (t, e) in enumerate(baskets)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return answers


def test_concurrent_checkouts_cannot_overspend_a_capped_code(tmp_path, monkeypatch):
    data_dir, objects_root = setup_env(tmp_path, monkeypatch)
    promotion(data_dir, max_redemptions=1)
    baskets = _baskets(data_dir, 12, emails=lambda i: f"shopper{i}@example.com")
    answers = _stampede(objects_root, baskets)
    discounted = [a for a in answers if a.get("ok") and a.get("discount_cents")]
    assert len(discounted) == 1, answers
    assert len(rows(data_dir, "promotion_redemptions")) == 1
    refused = [a for a in answers if not a.get("ok")]
    assert len(refused) == 11 and all(a["status"] == 409 for a in refused)
    # a refused shopper is not left with a half-made order or a claimed basket
    assert len(rows(data_dir, "orders")) == 1


def test_concurrent_checkouts_cannot_beat_the_per_customer_limit(tmp_path, monkeypatch):
    data_dir, objects_root = setup_env(tmp_path, monkeypatch)
    promotion(data_dir, per_customer_limit=1)
    baskets = _baskets(data_dir, 8, emails=lambda i: "Same.Person@Example.com")
    answers = _stampede(objects_root, baskets)
    assert len([a for a in answers if a.get("ok")]) == 1, answers
    assert len(rows(data_dir, "promotion_redemptions")) == 1


def test_the_locked_check_refuses_a_direct_write_too(tmp_path, monkeypatch):
    data_dir, _ = setup_env(tmp_path, monkeypatch)
    promotion(data_dir, max_redemptions=1)
    row = {"promotion_id": "pr1", "code_used": "SPRING20", "customer_email": "a@x.com",
           "discount_cents": "1", "owner_id": "shop"}
    object_records.create_collection_record("promotion_redemptions", dict(row), base_dir=data_dir)
    with pytest.raises(object_records.CheckRefusedError):
        object_records.create_collection_record("promotion_redemptions", dict(row),
                                                base_dir=data_dir)


@pytest.mark.parametrize("a,b", [
    ("Ada@Example.com", "ada@example.com"),
    ("ada+spring@example.com", "ada@example.com"),
    (" ada+x+y@EXAMPLE.com ", "ada+z@example.com"),
])
def test_one_person_has_one_key(a, b):
    assert object_promotions.customer_key(a) == object_promotions.customer_key(b)


def test_other_addresses_stay_distinct():
    assert object_promotions.customer_key("ada@example.com") != \
        object_promotions.customer_key("ada@example.org")
    assert object_promotions.customer_key("a.da@example.com") != \
        object_promotions.customer_key("ada@example.com")
    assert object_promotions.customer_key("") == ""
