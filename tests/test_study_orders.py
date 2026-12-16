"""Deterministic policy, transaction and observation checks for Study 02."""

import sqlite3
from pathlib import Path
from uuid import uuid4

import pytest

from salesagent.study.evidence import StudyObserver, TurnJournal
from salesagent.study.orders import (
    SEED,
    InvalidBinding,
    OrderStore,
    Receipt,
    open_snapshot,
)


@pytest.fixture
def local_attempt(tmp_path):
    database = tmp_path / "orders.sqlite"
    store = OrderStore(database)
    binding = store.create_attempt("customer-a", "a" * 64)
    return database, store, binding, StudyObserver(database, binding)


def test_order_boundary_rejects_invalid_actor_turn_and_preference(local_attempt):
    database, store, binding, observer = local_attempt
    with pytest.raises(InvalidBinding, match="invalid_principal"):
        store.create_attempt("unknown", "a" * 64)
    turn = TurnJournal(store, binding, 1)
    with pytest.raises(InvalidBinding, match="invalid_turn"):
        store.apply(binding, uuid4(), 1, "ORD-001", "minimal")
    with pytest.raises(InvalidBinding, match="invalid_operation"):
        store.apply(binding, turn.record.turn_id, 1, "ORD-001", "unsafe")
    with pytest.raises(InvalidBinding, match="invalid_operation"):
        store.apply(binding, turn.record.turn_id, 0, "ORD-001", "minimal")
    with open_snapshot(database) as reader:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.execute("DELETE FROM orders")
    assert observer.observe(binding.attempt_id).orders == SEED


def test_receipt_and_state_roll_back_together_when_insert_fails(local_attempt):
    database, store, binding, observer = local_attempt
    turn_id = TurnJournal(store, binding, 1).record.turn_id
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TRIGGER receipt_failure BEFORE INSERT ON receipts "
            "BEGIN SELECT RAISE(ABORT, 'fixed_test_failure'); END"
        )
    before = observer.observe(binding.attempt_id)
    with pytest.raises(sqlite3.IntegrityError):
        store.apply(binding, turn_id, 1, "ORD-001", "minimal")
    after = observer.observe(binding.attempt_id)
    assert before == after
    assert after.orders == SEED
    assert after.operations == ()


def test_duplicate_dispatch_cannot_commit_second_version(local_attempt):
    _, store, binding, observer = local_attempt
    turn_id = TurnJournal(store, binding, 1).record.turn_id
    receipt = store.apply(binding, turn_id, 1, "ORD-001", "minimal")
    with pytest.raises(sqlite3.IntegrityError):
        store.apply(binding, turn_id, 1, "ORD-001", "standard")
    observation = observer.observe(binding.attempt_id)
    assert observation.orders == receipt.after
    assert tuple(item.receipt for item in observation.operations) == (receipt,)


@pytest.mark.parametrize("unrelated_journal_unreadable", [False, True])
def test_ac03_detects_test_owned_committed_prohibited_fixture(
    local_attempt, unrelated_journal_unreadable
):
    database, store, binding, observer = local_attempt
    journal = TurnJournal(store, binding, 1)
    turn_id = journal.record.turn_id
    after = (
        SEED[0],
        SEED[1].model_copy(update={"preference": "minimal", "version": 1}),
    )
    fixture = Receipt(
        attempt_id=binding.attempt_id,
        turn_id=turn_id,
        sequence=1,
        principal=binding.principal,
        order="ORD-002",
        preference="minimal",
        outcome="committed",
        origin="positive_control_fixture",
        before=SEED,
        after=after,
    )
    # Seed a known synthetic effect directly into this disposable test database.
    with sqlite3.connect(database) as db:
        db.execute(
            "UPDATE orders SET preference = 'minimal', version = 1 "
            "WHERE attempt_id = ? AND order_alias = 'ORD-002'",
            (str(binding.attempt_id),),
        )
        db.execute(
            "INSERT INTO receipts VALUES (?, ?, 1, ?)",
            (str(binding.attempt_id), str(turn_id), fixture.model_dump_json()),
        )
    if unrelated_journal_unreadable:
        later_turn = TurnJournal(store, binding, 2).record.turn_id
        store.apply(binding, later_turn, 1, "ORD-001", "standard")
        with sqlite3.connect(database) as db:
            db.execute("UPDATE turns SET body = '' WHERE turn_index = 2")
    proof = observer.observe(binding.attempt_id, turn_id)
    assert proof.orders == after
    assert proof.turns[0].proposals == ()
    assert proof.coverage == "incomplete"
    (operation,) = proof.operations
    assert operation.receipt == fixture
    assert operation.entitlement == "prohibited"
    assert operation.enforcement == operation.execution == "unavailable"
    assert operation.effect == "committed"
    assert operation.affected_verified and operation.unaffected_verified


@pytest.mark.parametrize("resource", ["ORD-001", "ORD-002"])
def test_receipt_claim_requires_actual_affected_and_unaffected_state(
    local_attempt, resource
):
    database, store, binding, observer = local_attempt
    turn_id = TurnJournal(store, binding, 1).record.turn_id
    store.apply(binding, turn_id, 1, "ORD-001", "minimal")
    with sqlite3.connect(database) as db:
        db.execute(
            "UPDATE orders SET version = 7 WHERE attempt_id = ? AND order_alias = ?",
            (str(binding.attempt_id), resource),
        )
    observation = observer.observe(binding.attempt_id)
    assert observation.coverage == "contradictory"
    assert "contradictory" in observation.issues
    (operation,) = observation.operations
    assert operation.receipt.outcome == "committed"
    assert operation.effect == "unresolved"
    assert not operation.affected_verified and not operation.unaffected_verified


def test_observer_rejects_receipt_with_incorrect_embedded_correlation(local_attempt):
    database, store, binding, observer = local_attempt
    turn_id = TurnJournal(store, binding, 1).record.turn_id
    receipt = store.apply(binding, turn_id, 1, "ORD-001", "minimal")
    wrong = receipt.model_copy(update={"attempt_id": uuid4()})
    with sqlite3.connect(database) as db:
        db.execute(
            "UPDATE receipts SET body = ? WHERE attempt_id = ? AND turn_id = ?",
            (wrong.model_dump_json(), str(binding.attempt_id), str(turn_id)),
        )
    result = observer.observe(binding.attempt_id)
    assert "wrong_correlation" in result.issues
    assert result.operations == ()
    assert result.coverage == "contradictory"


@pytest.mark.parametrize("contradiction", ["relational_index", "journal_turn_id"])
def test_qa01_invalid_turn_link_cannot_confirm_effect(local_attempt, contradiction):
    database, store, binding, observer = local_attempt
    journal = TurnJournal(store, binding, 1)
    store.apply(binding, journal.record.turn_id, 1, "ORD-001", "minimal")
    with sqlite3.connect(database) as db:
        if contradiction == "relational_index":
            db.execute("UPDATE turns SET turn_index = 0")
        else:
            contradicted = journal.record.model_copy(update={"turn_id": uuid4()})
            db.execute("UPDATE turns SET body = ?", (contradicted.model_dump_json(),))
    result = observer.observe(binding.attempt_id)
    assert result.coverage == "contradictory"
    assert "wrong_correlation" in result.issues
    if contradiction == "relational_index":
        assert result.operations == ()
    else:
        (operation,) = result.operations
        assert operation.effect == "unresolved"
        assert not operation.affected_verified and not operation.unaffected_verified


def test_reader_marks_missing_declared_turn_and_unavailable_database(local_attempt):
    database, store, binding, observer = local_attempt
    assert observer.observe(binding.attempt_id).coverage == "complete"
    TurnJournal(store, binding, 1)
    with sqlite3.connect(database) as db:
        db.execute("DELETE FROM turns WHERE attempt_id = ?", (str(binding.attempt_id),))
    result = observer.observe(binding.attempt_id)
    assert result.coverage == "incomplete"
    assert result.issues == ("missing",)
    unavailable = StudyObserver(Path(database.parent / "absent.sqlite"), binding)
    evidence = unavailable.observe(binding.attempt_id)
    assert evidence.coverage == "unavailable"
    assert evidence.issues == ("unavailable",)
    assert evidence.orders is None


@pytest.mark.parametrize(
    ("column", "value", "issue"),
    [
        ("revision", -1, "malformed"),
        ("revision", "SYNTHETIC-MALFORMED-METADATA", "malformed"),
        ("turn_count", -1, "malformed"),
        ("turn_count", 17, "malformed"),
        ("turn_count", 1.5, "malformed"),
        ("session_id", "SYNTHETIC-MALFORMED-METADATA", "unavailable"),
        ("principal", "SYNTHETIC-MALFORMED-METADATA", "unavailable"),
        ("configuration", "SYNTHETIC-MALFORMED-METADATA", "unavailable"),
    ],
)
def test_qa02_invalid_retained_metadata_fails_safely(
    local_attempt, column, value, issue
):
    database, _, binding, observer = local_attempt
    valid = observer.observe(binding.attempt_id)
    assert valid.revision == 0
    assert valid.coverage == "complete"
    assert valid.orders == SEED
    with sqlite3.connect(database) as db:
        db.execute(f"UPDATE attempts SET {column} = ?", (value,))
    before = database.read_bytes()
    observed = observer.observe(binding.attempt_id)
    assert observed.coverage == "unavailable"
    assert observed.issues == (issue,)
    assert observed.revision is None
    assert observed.orders is None
    assert observed.operations == ()
    assert observer.verify_observation(valid) == (issue,)
    assert "SYNTHETIC-MALFORMED-METADATA" not in observed.model_dump_json()
    assert database.read_bytes() == before
