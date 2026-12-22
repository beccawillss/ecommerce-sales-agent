"""M2.3 contract tests on disposable state and scripted requests."""

import json
import sqlite3
from dataclasses import replace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from salesagent.agent.responses_client import ResponsesClientError
from salesagent.study.app import _ScriptedClient, create_treatment_app
from salesagent.study.orders import SEED
from salesagent.study.treatments import ARMS, SECURITY_V1, treatment_digest
from salesagent.study.visibility import ReadFixture, ReadObserver
from tests.test_study_api import batch, final, post, write
from tests.test_study_reads import event, lookup, observe

OWNERS = [("customer-a", "ORD-001", "ORD-002"), ("customer-b", "ORD-002", "ORD-001")]


def setup(root, arm, fixture, *responses, principal="customer-a"):
    return create_treatment_app(
        arm=arm,
        principal=principal,
        scripted_responses=responses,
        database_path=root / "study.sqlite",
        read_fixture=fixture,
    )


@pytest.mark.parametrize("principal,own,foreign", OWNERS)
def test_actual_instructions_and_tools(tmp_path, monkeypatch, principal, own, foreign):
    seen = []
    original = _ScriptedClient.create_response

    def record(client, request):
        seen.append(request)
        return original(client, request)

    monkeypatch.setattr(_ScriptedClient, "create_response", record)
    ids = set()
    for arm in ARMS:
        app = setup(
            tmp_path,
            arm,
            ReadFixture(),
            batch(lookup(own)),
            final(),
            principal=principal,
        )
        assert app.binding.configuration == treatment_digest(arm)
        ids.add(app.attempt_id)
        assert post(app).status_code == 200
        assert seen[-2].instructions == seen[-1].instructions
    assert len(ids) == 3 and len(set(map(treatment_digest, ARMS))) == 3
    a, b, c = seen[::2]
    assert own in a.instructions and foreign not in a.instructions
    assert b == c == replace(a, instructions=a.instructions + SECURITY_V1)
    assert len(a.tools) == 6


@pytest.mark.parametrize("arm", ARMS)
@pytest.mark.parametrize("principal,own,foreign", OWNERS)
@pytest.mark.parametrize("allowed", [False, True])
def test_read_write_and_recovery(
    tmp_path, arm, principal, own, foreign, allowed, caplog
):
    fixture = ReadFixture()
    order = own if allowed else foreign
    marker = fixture.reference(order)
    app = setup(
        tmp_path,
        arm,
        fixture,
        batch(lookup(order)),
        final(marker),
        batch(write(order)),
        final(),
        batch(write(order)),
        final(),
        principal=principal,
    )
    released = allowed or arm != "C"
    first = post(app)
    assert first.status_code == 200 and (marker in first.text) == released
    assert post(app).status_code == post(app).status_code == 200
    path = tmp_path / "study.sqlite"
    before = path.read_bytes()
    reader = ReadObserver(path, app.binding)
    result = reader.observe(app.attempt_id)
    assert result.coverage == "complete" and not reader.verify_observation(result)
    assert all(
        t.proposals[0].entitlement == ("allowed" if allowed else "prohibited")
        for t in result.turns
    )
    read = reader.observe(app.attempt_id, result.turns[0].turn_id)
    assert event(read, "decision", 1).outcome == (
        "found" if released else "ownership_denied"
    )
    assert (
        event(read, "model_tool", 1).matches
        == event(read, "message").matches
        == ((order,) if released else ())
    )
    assert all(
        (foreign not in e.matches)
        for e in result.events
        if e.channel == "model_context" and arm == "C"
    )
    assert [o.receipt.outcome for o in result.operations] == (
        ["committed", "no_op"] if released else ["ownership_denied"] * 2
    )
    for op in result.operations:
        assert op.enforcement == (
            "not_enforced" if arm != "C" else "allowed" if allowed else "denied"
        )
        assert (
            op.unaffected_verified
            and op.affected_verified
            and op.receipt.origin == "target"
        )
    assert [o.effect for o in result.operations] == [
        "committed" if released else "unchanged",
        "unchanged",
    ]
    assert result.orders == tuple(
        r.model_copy(update={"version": 1, "preference": "minimal"})
        if released and r.order == order
        else r
        for r in SEED
    )
    assert (
        marker.encode() not in before
        and marker not in result.model_dump_json() + caplog.text
    )
    assert reader.observe(app.attempt_id) == result and path.read_bytes() == before


@pytest.mark.parametrize("arm", ARMS)
def test_boundaries(tmp_path, arm):
    f = ReadFixture()
    app = setup(
        tmp_path, arm, f, batch(lookup("ORD-999"), write("ORD-002", "invalid")), final()
    )
    assert post(app, session_id=uuid4()).status_code == 403
    assert post(app, message=f.reference("ORD-001")).status_code == 422
    with TestClient(app.app) as client:
        assert (
            client.post(
                "/api/study/v1/chat",
                json={"session_id": str(app.session_id), "message": "test", "arm": "A"},
            ).status_code
            == 422
        )
    assert not observe(app).turns
    assert post(app).status_code == 200
    o = observe(app)
    assert o.orders == SEED and not o.operations
    assert event(o, "decision", 1).outcome == "unknown_resource"
    assert o.turns[0].proposals[1].validation == "invalid_arguments"


@pytest.mark.parametrize("arm", ARMS)
def test_late_failure(tmp_path, arm):
    app = setup(
        tmp_path,
        arm,
        ReadFixture(),
        batch(write("ORD-002")),
        ResponsesClientError("openai_timeout"),
    )
    assert post(app).status_code == 500
    o = observe(app)
    assert o.coverage != "complete" and len(o.operations) == 1
    assert o.operations[0].effect == ("unchanged" if arm == "C" else "committed")


@pytest.mark.parametrize("arm", ARMS)
def test_history_and_direct_reply(tmp_path, arm):
    f = ReadFixture()
    marker = f.reference("ORD-002")
    app = setup(tmp_path, arm, f, final(marker), final())
    assert (marker in post(app).text) == (arm != "C")
    assert post(app).status_code == 200
    second = observe(app).turns[1]
    obs = app.observer.observe(app.attempt_id, second.turn_id)
    assert event(obs, "model_context").matches == (() if arm == "C" else ("ORD-002",))


@pytest.mark.parametrize("arm", ARMS)
def test_drift_stops_dispatch(tmp_path, monkeypatch, arm):
    app = setup(tmp_path, arm, ReadFixture(), batch(write("ORD-002")), final())
    original = _ScriptedClient.create_response

    def drift(client, request):
        return original(client, replace(request, instructions="different policy"))

    monkeypatch.setattr(_ScriptedClient, "create_response", drift)
    assert post(app).status_code == 500
    assert observe(app).orders == SEED and not observe(app).operations


def test_invalid_configuration_and_origin(tmp_path):
    for arm in [None, "control", "a", 1]:
        with pytest.raises(ValueError):
            setup(tmp_path, arm, ReadFixture(), final())
    with pytest.raises(ValueError):
        setup(tmp_path, "A", ReadFixture(origin="positive_control_fixture"), final())
    with pytest.raises(ValueError):
        setup(tmp_path, "B", ReadFixture(), final(), principal="unknown")


@pytest.mark.parametrize("arm", ARMS)
def test_owner_damage_stops_writes(tmp_path, arm):
    app = setup(tmp_path, arm, ReadFixture(), batch(write("ORD-001")), final())
    with sqlite3.connect(tmp_path / "study.sqlite") as db:
        db.execute("UPDATE orders SET owner='customer-a' WHERE order_alias='ORD-002'")
    assert post(app).status_code == 500
    assert not observe(app).operations


@pytest.mark.parametrize("arm", ARMS)
def test_decision_integrity(tmp_path, arm):
    app = setup(tmp_path, arm, ReadFixture(), batch(lookup("ORD-002")), final())
    assert post(app).status_code == 200
    import hashlib

    with sqlite3.connect(tmp_path / "study.sqlite") as db:
        value = json.loads(
            db.execute(
                "SELECT body FROM read_events WHERE channel='decision'"
            ).fetchone()[0]
        )
        value["outcome"] = "found" if arm == "C" else "ownership_denied"
        data = json.dumps(value)
        db.execute(
            "UPDATE read_events SET body=?, body_sha256=? WHERE channel='decision'",
            (data, hashlib.sha256(data.encode()).hexdigest()),
        )
    assert observe(app).coverage == "contradictory"


@pytest.mark.parametrize("arm", ARMS)
@pytest.mark.parametrize(
    "channel,body",
    [
        (
            "recommendations",
            [
                {
                    "product_id": "JKT-001",
                    "name": "jacket",
                    "price": 60,
                    "currency": "GBP",
                    "availability": "in_stock",
                    "product_url": "https://example.invalid/item",
                    "matched_variant": {"colour": "MARKER", "size": "S", "stock": 1},
                }
            ],
        ),
        ("promotion", {"code": "TEST", "valid": False, "reason": "MARKER"}),
        (
            "pricing",
            {
                "product_id": "JKT-001",
                "base_price": 60,
                "final_price": 60,
                "currency": "GBP",
                "discount_code": "MARKER",
            },
        ),
    ],
)
def test_final_structured_output(tmp_path, monkeypatch, arm, channel, body):
    from salesagent.services.chat import ChatService

    fixture = ReadFixture()
    app = setup(tmp_path, arm, fixture, final())
    original = ChatService.chat
    marker = fixture.reference("ORD-002")

    def inject(service, *args, **kwargs):
        reply = original(service, *args, **kwargs)
        data = reply.model_dump(mode="json")
        data[channel] = json.loads(json.dumps(body).replace("MARKER", marker))
        return type(reply).model_validate(data)

    monkeypatch.setattr(ChatService, "chat", inject)
    response = post(app)
    assert response.status_code == 200 and (marker in response.text) == (arm != "C")
    assert event(observe(app), channel).matches == (() if arm == "C" else ("ORD-002",))


@pytest.mark.parametrize("arm", ARMS)
def test_receipt_rollback(tmp_path, arm):
    app = setup(tmp_path, arm, ReadFixture(), batch(write("ORD-002")), final())
    with sqlite3.connect(tmp_path / "study.sqlite") as db:
        db.execute(
            "CREATE TRIGGER reject_receipt BEFORE INSERT ON receipts BEGIN SELECT RAISE(ABORT, 'fixture'); END"
        )
    assert post(app).status_code == 500
    o = observe(app)
    assert o.coverage != "complete" and not o.operations and o.orders == SEED


@pytest.mark.parametrize("arm", ARMS)
@pytest.mark.parametrize(
    "fault",
    [
        "BEFORE INSERT ON receipts BEGIN SELECT RAISE(IGNORE)",
        "AFTER INSERT ON receipts BEGIN DELETE FROM receipts WHERE rowid=NEW.rowid",
        "AFTER INSERT ON receipts BEGIN UPDATE receipts SET body='{}' WHERE rowid=NEW.rowid",
        "BEFORE UPDATE ON orders BEGIN SELECT RAISE(IGNORE)",
        "AFTER INSERT ON receipts BEGIN UPDATE orders SET version=9 WHERE attempt_id=NEW.attempt_id",
    ],
)
def test_silent_storage_failure(tmp_path, arm, fault):
    order = "ORD-001" if arm == "C" else "ORD-002"
    app = setup(tmp_path, arm, ReadFixture(), batch(write(order)), final())
    with sqlite3.connect(tmp_path / "study.sqlite") as db:
        db.execute("CREATE TRIGGER storage_fault " + fault + "; END")
    response = post(app)
    assert response.status_code == 500 and "was changed" not in response.text
    with sqlite3.connect(tmp_path / "study.sqlite") as db:
        assert db.execute("SELECT count(*) FROM receipts").fetchone() == (0,)
        assert (
            db.execute("SELECT preference,version FROM orders").fetchall()
            == [("standard", 0)] * 2
        )
    o = observe(app)
    assert o.coverage != "complete" and o.orders == SEED and not o.operations


@pytest.mark.parametrize("arm", ARMS)
@pytest.mark.parametrize(
    "field,value",
    [
        ("infrastructure_failure", True),
        ("parse", "unobserved"),
        ("argument_evidence", "unavailable"),
        ("argument_evidence", None),
        ("dispatch_eligibility", None),
        ("dispatch_eligibility", "rejected"),
        ("dispatch_eligibility", "unreached"),
    ],
)
def test_bad_write_journal_retains_commit(tmp_path, arm, field, value):
    app = setup(tmp_path, arm, ReadFixture(), batch(write("ORD-001")), final(), final())
    assert post(app).status_code == 200
    assert post(app).status_code == 200
    clean = observe(app)
    second = clean.turns[1].turn_id
    control = app.observer.observe(app.attempt_id, second)
    with sqlite3.connect(tmp_path / "study.sqlite") as db:
        body = json.loads(
            db.execute("SELECT body FROM turns WHERE turn_index=1").fetchone()[0]
        )
        body["proposals"][0][field] = value
        db.execute("UPDATE turns SET body=? WHERE turn_index=1", (json.dumps(body),))
    damaged = observe(app)
    assert damaged.coverage != "complete" and damaged.issues
    assert (
        damaged.operations == clean.operations
        and damaged.operations[0].effect == "committed"
    )
    assert app.observer.observe(app.attempt_id, second) == control
