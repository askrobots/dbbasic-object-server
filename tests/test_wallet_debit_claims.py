"""Every writer that takes money out of a wallet claims the balance it read.

wallet_entries declares (wallet_id, spend_seq) unique, and checkout's
gift-card debit used it: the debit names the next number in the wallet's
spend sequence from the rows it summed, so of two debits that read the same
balance only one lands and the other re-reads. The template runner's
writers did not. hook_wallet_entries is asked before the write lock, so two
holds placed at the same moment both passed it, and a wallet with room for
one run paid for four.

And a success settles as a debit plus the release of its hold. Written
release first, the hold's money was back on the balance for the length of
one write, and a hold placed in that window spent it a second time: the
wallet went below zero once the debit landed. The debit is now written
first, so the balance only ever under-states what is free.

Debits go through object_wallet.append_debit, which claims the sequence
number, asks the caller's gate on every attempt and re-reads on a lost
claim. No network: the runs here use the echo handler, and an autouse
fixture refuses sockets and urllib.
"""

from __future__ import annotations

import socket
import urllib.request

import pytest

import object_records
import test_commerce_action_races as tcr
import test_template_runner as ttr


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a test in this file tried to reach the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", refuse)


data_dir = ttr.data_dir          # the runner's fixture: both packages, one root


def entries(data_dir):
    return object_records.read_collection_records("wallet_entries",
                                                  base_dir=data_dir)


@pytest.mark.parametrize("round_", range(3))
def test_racing_runs_cannot_hold_more_than_the_wallet_has(data_dir, monkeypatch,
                                                          round_):
    """Four clicks on Run for a 50-cent template against a 120-cent wallet:
    every one read 120 before any hold landed (the gate sums the ledger,
    and the sleep sits after that read). Two may be held; never four."""
    ttr.seed_template(data_dir)
    ttr.seed_wallet(data_dir, 120)
    tcr.widen(monkeypatch, "wallet_entries", 0.03)

    results = tcr.race(4, lambda i: ttr.queue(data_dir))

    assert ttr.balance(data_dir) >= 0, f"wallet at {ttr.balance(data_dir)}"
    held = [r for r in results if r.get("ok")]
    assert len(held) == 2, results
    assert all(r.get("ok") or r.get("status") == 402 for r in results), results
    runs = object_records.read_collection_records("template_runs", base_dir=data_dir)
    assert len(runs) == 2
    seqs = [e["spend_seq"] for e in entries(data_dir) if e["kind"] == "hold"]
    assert len(set(seqs)) == len(seqs) == 2 and all(seqs), seqs


def _hold_inside_the_settlement(data_dir, monkeypatch, settle):
    """Run `settle()` and, just before it writes the run's charge, queue a
    second run against the same wallet -- the click that lands while a
    finished run is being settled. (Release-first wrote the release
    before this point; debit-first writes nothing before it.)"""
    real = object_records.create_collection_record
    seen = []

    def interleaved(collection, record, *a, **k):
        if (collection == "wallet_entries" and not seen
                and str(record.get("generated_from", "")).endswith("/charge")):
            seen.append(record.get("kind"))
            seen.append(ttr.queue(data_dir))
        return real(collection, record, *a, **k)

    monkeypatch.setattr(object_records, "create_collection_record", interleaved)
    result = settle()
    monkeypatch.setattr(object_records, "create_collection_record", real)
    assert seen, "the settlement wrote nothing"
    return result, seen[1]


def test_a_hold_placed_while_a_run_settles_cannot_spend_its_money_twice(
        data_dir, monkeypatch):
    """A 50-cent wallet, one 50-cent run held and executed. While it is
    settled a second run is queued. Release-then-debit put the 50 back on
    the balance for one write, the second hold took it, and the debit then
    took the wallet to -50."""
    ttr.seed_template(data_dir)
    ttr.seed_wallet(data_dir, 50)
    assert ttr.queue(data_dir)["ok"]
    assert ttr.balance(data_dir) == 0

    _result, second = _hold_inside_the_settlement(
        data_dir, monkeypatch, lambda: ttr.run_object("system_template_runner", {}))

    assert ttr.balance(data_dir) >= 0, f"wallet at {ttr.balance(data_dir)}"
    assert second.get("status") == 402, second
    assert ttr.balance(data_dir) == 0
    kinds = sorted(e["kind"] for e in entries(data_dir))
    assert kinds == ["debit", "hold", "release", "topup"], kinds


def test_a_charge_decided_by_hand_cannot_be_spent_twice_either(
        data_dir, monkeypatch):
    """action_resolve_run's charge is the same release-plus-debit."""
    import test_resolve_run as trr
    ttr.seed_template(data_dir)
    ttr.seed_wallet(data_dir, 50)
    object_records.create_collection_record(
        "wallet_entries",
        {"wallet_id": "w1", "amount_minor": "-50", "kind": "hold",
         "generated_from": "template_run/r1/hold", "owner_id": "dan"},
        base_dir=data_dir)
    object_records.create_collection_record(
        "template_runs",
        {"id": "r1", "template_id": "t1", "template_name": "Greeting",
         "handler": "echo", "status": "needs_review", "price_cents": "50",
         "wallet_id": "w1", "owner_id": "dan", "provider_job_id": "job-1"},
        base_dir=data_dir)

    result, second = _hold_inside_the_settlement(
        data_dir, monkeypatch,
        lambda: trr.resolve({"run_id": "r1", "decision": "charge"}))

    assert result["ok"], result
    assert second.get("status") == 402, second
    assert ttr.balance(data_dir) == 0, f"wallet at {ttr.balance(data_dir)}"


def test_a_settlement_that_died_after_the_debit_is_repaired_by_the_sweeper(
        data_dir, monkeypatch):
    """Debit first means a crash can leave the charge without its release
    (and without the run's status, so its output was never recorded): the
    wallet is short by the hold, visibly, until the sweeper writes the run
    off. The sweeper releases the hold and reverses the charge -- the
    customer has nothing to show for it -- once, however often it runs."""
    ttr.seed_template(data_dir)
    ttr.seed_wallet(data_dir, 200)
    assert ttr.queue(data_dir)["ok"]
    real = object_records.create_collection_record

    def crash_on_release(collection, record, *a, **k):
        if collection == "wallet_entries" and record.get("kind") == "release":
            raise OSError("worker killed before the release")
        return real(collection, record, *a, **k)

    monkeypatch.setattr(object_records, "create_collection_record", crash_on_release)
    ttr.run_object("system_template_runner", {})
    monkeypatch.setattr(object_records, "create_collection_record", real)
    assert ttr.balance(data_dir) == 100           # hold and debit, no release
    run = object_records.read_collection_records("template_runs", base_dir=data_dir)[0]
    assert run["status"] == "claimed"

    later = {"now": "2099-01-01T00:00:00Z"}       # long past any heartbeat
    swept = ttr.run_object("system_run_sweeper", later)
    assert run["id"] in swept["runs"] and run["id"] in swept["holds_released"]
    assert ttr.balance(data_dir) == 200, "hold released and the charge reversed"
    ttr.run_object("system_run_sweeper", later)
    assert ttr.balance(data_dir) == 200
    kinds = sorted(e["kind"] for e in entries(data_dir))
    assert kinds == ["adjustment", "debit", "hold", "release", "topup"], kinds


def test_a_successful_run_whose_release_failed_keeps_its_charge(data_dir):
    """The other half: a run that ended `succeeded` is charged, and the
    sweeper only hands back its hold."""
    import object_template_runs
    run = {"id": "r9", "status": "succeeded", "price_cents": "50",
           "wallet_id": "w1", "owner_id": "dan"}
    charge = {"generated_from": "template_run/r9/charge", "amount_minor": "-50",
              "wallet_id": "w1"}
    assert object_template_runs.charge_reversal(run, [charge]) is None
    reversal = object_template_runs.charge_reversal({**run, "status": "abandoned"},
                                                    [charge])
    assert reversal["amount_minor"] == "50" and reversal["kind"] == "adjustment"
    assert reversal["generated_from"] == "template_run/r9/charge_reversal"
