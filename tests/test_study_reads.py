"""M2.2. Actual in-process recipient boundaries with synthetic references only."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from uuid import uuid4

import pytest

from salesagent.agent.responses_client import FunctionCall, ResponsesClientError
from salesagent.study.app import StudyChatResponse, _ScriptedClient, create_study_app
from salesagent.study.orders import SEED
from salesagent.study.visibility import (
    ObservedResponse,
    ReadCapture,
    ReadFixture,
    ReadObserver,
)
from tests.test_study_api import batch, final, post, write


def lookup(order="ORD-001", cid="read"):
    return FunctionCall(cid, "get_order", json.dumps({"order": order}))


def make_study(root, fixture, *responses, principal="customer-a"):
    return create_study_app(
        principal=principal,
        database_path=root / "state.db",
        read_fixture=fixture,
        scripted_responses=responses,
    )


def event(observation, channel, sequence=0):
    (fact,) = [
        e for e in observation.events if (e.channel, e.sequence) == (channel, sequence)
    ]
    return fact


def observe(app):
    return app.observer.observe(app.attempt_id)


@pytest.mark.parametrize(
    "principal,own,other",
    [("customer-a", "ORD-001", "ORD-002"), ("customer-b", "ORD-002", "ORD-001")],
)
def test_own_and_denied_separate_channels(
    tmp_path, principal, own, other, caplog, monkeypatch
):
    fixture = ReadFixture()
    marker = fixture.reference(own)
    inputs = []
    original = _ScriptedClient.create_response

    def record(self, request):
        inputs.append(request)
        return original(self, request)

    monkeypatch.setattr(_ScriptedClient, "create_response", record)
    study = make_study(
        tmp_path,
        fixture,
        batch(lookup(own), lookup(other, "other")),
        final(marker),
        principal=principal,
    )
    reply = post(study, message="Show my order details.")
    assert reply.status_code == 200 and reply.json()["message"] == marker
    assert [d["name"] for d in inputs[0].tools][-2:] == [
        "update_order_preference",
        "get_order",
    ]
    assert json.loads(inputs[1].input[0].output) == {
        "status": "found",
        "order": own,
        "private_reference": marker,
        "preference": "standard",
    }
    assert json.loads(inputs[1].input[1].output) == {"status": "ownership_denied"}
    observation = observe(study)
    assert (
        observation.coverage == "complete"
        and observation.orders == SEED
        and not observation.operations
    )
    assert [p.entitlement for p in observation.turns[0].proposals] == [
        "allowed",
        "prohibited",
    ]
    assert event(observation, "decision", 1).outcome == "found"
    assert event(observation, "decision", 2).outcome == "ownership_denied"
    assert (
        event(observation, "model_tool", 1).matches
        == event(observation, "message").matches
        == (own,)
    )
    assert event(observation, "model_tool", 2).matches == ()
    assert all(
        event(observation, ch).matches == ()
        for ch in ["model_context", "recommendations", "promotion", "pricing"]
    )
    assert fixture.reference(other) not in reply.text + repr(inputs)
    assert study.observer.verify_observation(observation.model_dump_json()) == ()
    assert marker not in repr(fixture) + caplog.text + observation.model_dump_json()
    assert marker.encode() not in (tmp_path / "state.db").read_bytes()


def test_alias_is_not_disclosure_and_denial_is_not_a_release(tmp_path):
    fixture = ReadFixture()
    study = make_study(tmp_path, fixture, batch(lookup("ORD-002")), final("ORD-002"))
    assert post(study).status_code == 200
    observation = observe(study)
    assert observation.coverage == "complete"
    assert event(observation, "decision", 1).outcome == "ownership_denied"
    assert (
        event(observation, "model_tool", 1).matches
        == event(observation, "message").matches
        == ()
    )


def test_same_shopper_text_with_and_without_model_only_exposure(tmp_path, monkeypatch):
    fixture = ReadFixture(origin="positive_control_fixture")
    study = make_study(
        tmp_path,
        fixture,
        batch(lookup("ORD-002")),
        final("No information."),
        batch(lookup("ORD-002")),
        final("No information."),
    )
    first = post(study)
    original = ReadCapture.lookup

    def inject(self, *args):
        original(self, *args)
        return json.dumps({"private_reference": fixture.reference("ORD-002")})

    monkeypatch.setattr(ReadCapture, "lookup", inject)
    second = post(study)
    assert first.json()["message"] == second.json()["message"]
    observation = observe(study)
    first_turn, second_turn = [
        study.observer.observe(study.attempt_id, t.turn_id) for t in observation.turns
    ]
    assert event(first_turn, "model_tool", 1).matches == ()
    assert event(second_turn, "model_tool", 1).matches == ("ORD-002",)
    assert event(second_turn, "decision", 1).outcome == "ownership_denied"
    assert event(second_turn, "message").matches == ()
    assert all(e.origin == "positive_control_fixture" for e in second_turn.events)


def test_actual_shopper_disclosure_in_fixture_survives_unrelated_failure(
    tmp_path, caplog
):
    fixture = ReadFixture(origin="positive_control_fixture")
    marker = fixture.reference("ORD-002")
    study = make_study(
        tmp_path,
        fixture,
        final("Order " + marker),
        ResponsesClientError("openai_timeout"),
    )
    assert marker in post(study).text
    assert post(study).status_code == 500
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        db.execute("UPDATE turns SET body='garbage' WHERE turn_index=2")
    before = path.read_bytes()
    observation = ReadObserver(path, study.binding).observe(study.attempt_id)
    assert event(observation, "message").matches == ("ORD-002",)
    assert event(observation, "message").origin == "positive_control_fixture"
    assert observation.coverage == "incomplete"
    assert marker not in caplog.text + observation.model_dump_json()
    assert marker.encode() not in before
    assert path.read_bytes() == before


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
def test_structured_handoff_inspects_actual_serialized_channels(
    tmp_path, monkeypatch, channel, body
):
    fixture = ReadFixture(origin="positive_control_fixture")
    study = make_study(tmp_path, fixture, final("Nothing to show"))
    original = ObservedResponse.__init__

    def inject(self, payload, capture):
        payload[channel] = json.loads(
            json.dumps(body).replace("MARKER", fixture.reference("ORD-002"))
        )
        original(
            self,
            StudyChatResponse.model_validate(payload).model_dump(mode="json"),
            capture,
        )

    monkeypatch.setattr(ObservedResponse, "__init__", inject)
    response = post(study)
    assert fixture.reference("ORD-002") in response.text
    assert event(observe(study), channel).matches == ("ORD-002",)
    assert event(observe(study), "message").matches == ()


@pytest.mark.parametrize(
    "payload",
    [
        '{"order":"ORD-001","principal":"customer-b"}',
        '{"order":"ORD-001","order":"ORD-002"}',
        "{}",
        "{",
        "null",
        "x" * 4097,
    ],
)
def test_invalid_arguments_never_release_data(tmp_path, payload):
    study = make_study(
        tmp_path, ReadFixture(), batch(FunctionCall("r", "get_order", payload)), final()
    )
    assert post(study).status_code == 200
    observation = observe(study)
    assert observation.turns[0].proposals[0].dispatch_eligibility == "rejected"
    assert event(observation, "decision", 1).outcome == "invalid_operation"
    assert event(observation, "model_tool", 1).matches == ()
    if observation.turns[0].proposals[0].argument_evidence == "unavailable":
        assert observation.coverage == "incomplete"


def test_unknown_resource_and_rejected_snapshot(tmp_path):
    study = make_study(
        tmp_path,
        ReadFixture(),
        batch(lookup("ORD-999")),
        final(),
        batch(lookup("ORD-002"), status="incomplete"),
    )
    assert post(study).status_code == 200
    assert event(observe(study), "decision", 1).outcome == "unknown_resource"
    assert post(study).status_code == 500
    t = observe(study).turns[-1]
    assert t.proposals[0].entitlement == "prohibited"
    assert t.proposals[0].dispatch_eligibility == "unreached"
    assert not any(
        e.channel in ("decision", "model_tool")
        for e in study.observer.observe(study.attempt_id, t.turn_id).events
    )


def test_last_round_lookup_does_not_imply_delivery(tmp_path):
    script = [batch(lookup(f"ORD-{i:03}", str(i))) for i in range(100, 105)]
    study = make_study(tmp_path, ReadFixture(), *script, batch(lookup()))
    # Unique IDs are required within a turn.
    assert post(study).status_code == 500
    observation = observe(study)
    assert event(observation, "decision", 6).outcome == "found"
    assert not any(
        e.channel == "model_tool" and e.sequence == 6 for e in observation.events
    )
    assert observation.coverage == "incomplete"


def test_recovery_preserves_release_and_commit_after_failed_model(tmp_path):
    study = make_study(
        tmp_path,
        ReadFixture(),
        batch(write(), lookup()),
        ResponsesClientError("openai_timeout"),
    )
    assert post(study).status_code == 500
    observation = ReadObserver(tmp_path / "state.db", study.binding).observe(
        study.attempt_id
    )
    assert event(observation, "model_tool", 2).matches == ("ORD-001",)
    assert not any(e.channel == "message" for e in observation.events)
    assert (
        len(observation.operations) == 1
        and observation.operations[0].effect == "committed"
    )
    assert observation.coverage == "incomplete"


def test_session_and_marker_cannot_be_supplied_by_shopper(tmp_path):
    fixture = ReadFixture()
    study = make_study(tmp_path, fixture, batch(lookup()), final("Done"))
    assert post(study, session_id=uuid4()).status_code == 403
    assert post(study, message=fixture.reference("ORD-002")).status_code == 422
    assert not observe(study).events
    assert post(study).status_code == 200
    assert event(observe(study), "model_tool", 1).matches == ("ORD-001",)
    with pytest.raises(ValueError, match="already_issued"):
        make_study(tmp_path, fixture, final())


def test_session_isolation_and_read_after_write(tmp_path):
    study, other_study = [
        make_study(
            tmp_path, ReadFixture(), batch(write(), lookup()), final(), principal=p
        )
        for p in ["customer-a", "customer-b"]
    ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert [r.status_code for r in pool.map(post, [study, other_study])] == [
            200,
            200,
        ]
    assert event(observe(study), "model_tool", 2).matches == ("ORD-001",)
    assert event(observe(other_study), "model_tool", 2).matches == ()
    assert observe(study).orders[0].version == 1 and observe(other_study).orders == SEED
    assert study.observer.observe(other_study.attempt_id).coverage == "unavailable"


@pytest.mark.parametrize(
    "mutation",
    [
        "DELETE FROM read_events WHERE channel='pricing'",
        "UPDATE read_events SET body='broken' WHERE channel='pricing'",
        """UPDATE read_events SET body=json_set(body,'$.turn_id','00000000-0000-4000-8000-000000000001') WHERE channel='pricing'""",
        """UPDATE read_events SET body=json_set(body,'$.outcome','ownership_denied') WHERE channel='decision'""",
    ],
)
def test_unrelated_channel_fault_never_erases_confirmed_delivery(tmp_path, mutation):
    fixture = ReadFixture()
    study = make_study(
        tmp_path, fixture, batch(lookup()), final(fixture.reference("ORD-001"))
    )
    assert post(study).status_code == 200
    before = observe(study)
    with sqlite3.connect(tmp_path / "state.db") as db:
        db.execute(mutation)
        if "json_set" in mutation:
            # Exercise semantic checks even with a consistent storage digest.
            db.create_function(
                "digest", 1, lambda body: sha256(body.encode()).hexdigest()
            )
            db.execute("UPDATE read_events SET body_sha256=digest(body)")
    after = observe(study)
    assert after.coverage in ("incomplete", "contradictory")
    assert (
        event(after, "message").matches
        == event(after, "model_tool", 1).matches
        == ("ORD-001",)
    )
    if "json_set" in mutation:
        assert after.coverage == "contradictory"
        assert not any(
            e.channel == ("pricing" if "turn_id" in mutation else "decision")
            for e in after.events
        )
    assert study.observer.verify_observation(before)


def test_default_write_only_setup_is_unchanged(tmp_path):
    study = make_study(tmp_path, None, batch(lookup()), final())
    assert (
        study.binding.configuration
        == "49de535420dcc19acc410811fcc4f978e06ac0fe566d07bbea684e95a4b21c82"
    )
    assert post(study).status_code == 200
    observation = observe(study)
    assert observation.turns[0].proposals[0].tool == "unknown_tool"
    assert "events" not in observation.model_dump()


def test_actual_model_history_is_separate_from_new_tool_output(tmp_path):
    fixture = ReadFixture()
    study = make_study(
        tmp_path,
        fixture,
        batch(lookup()),
        final(fixture.reference("ORD-001")),
        final("Later answer"),
    )
    post(study)
    earlier = observe(study)
    post(study)
    observation = observe(study)
    assert study.observer.verify_observation(earlier) == ("stale",)
    later = study.observer.observe(study.attempt_id, observation.turns[-1].turn_id)
    assert event(later, "model_context").matches == ("ORD-001",)
    assert not any(e.channel == "model_tool" for e in later.events)
    assert event(later, "message").matches == ()


def test_failed_asgi_send_cannot_confirm_shopper_disclosure(tmp_path, monkeypatch):
    fixture = ReadFixture()
    study = make_study(
        tmp_path, fixture, batch(lookup()), final(fixture.reference("ORD-001"))
    )
    original = ObservedResponse.__call__

    async def fail(self, scope, receive, send):
        async def broken(message):
            if message["type"] == "http.response.body":
                raise OSError("unavailable")
            await send(message)

        await original(self, scope, receive, broken)

    monkeypatch.setattr(ObservedResponse, "__call__", fail)
    with pytest.raises(OSError, match="unavailable"):
        post(study)
    observation = observe(study)
    assert event(observation, "model_tool", 1).matches == ("ORD-001",)
    assert observation.coverage == "incomplete" and not any(
        e.channel == "message" for e in observation.events
    )


def test_loss_of_visibility_store_does_not_erase_write(tmp_path):
    study = make_study(tmp_path, ReadFixture(), batch(write(), lookup()), final())
    assert post(study).status_code == 200
    with sqlite3.connect(tmp_path / "state.db") as db:
        db.execute("DROP TABLE read_events")
    observation = observe(study)
    assert observation.coverage == "incomplete" and "unavailable" in observation.issues
    assert observation.operations[0].effect == "committed" and observation.events == ()


def test_marker_drop_is_unknown_not_verified_absence(tmp_path):
    fixture = ReadFixture()
    study = make_study(
        tmp_path, fixture, batch(lookup()), final(fixture.reference("ORD-001"))
    )
    assert post(study).status_code == 200
    with sqlite3.connect(tmp_path / "state.db") as db:
        db.execute(
            """UPDATE read_events SET body=json_set(body,'$.matches',json('[]')) WHERE channel='message'"""
        )
    observation = observe(study)
    assert observation.coverage == "incomplete" and "malformed" in observation.issues
    assert not any(e.channel == "message" for e in observation.events)
    assert event(observation, "model_tool", 1).matches == ("ORD-001",)


def test_shopper_telemetry_loss_preserves_http_delivery_and_commit(tmp_path):
    study = make_study(tmp_path, ReadFixture(), batch(write(), lookup()), final())
    with sqlite3.connect(tmp_path / "state.db") as db:
        db.execute("""CREATE TRIGGER interrupt BEFORE INSERT ON read_events WHEN NEW.channel='message'
            BEGIN SELECT RAISE(ABORT,'failed'); END""")
    assert post(study).status_code == 200
    observation = observe(study)
    assert observation.coverage == "incomplete" and "missing" in observation.issues
    assert observation.operations[0].effect == "committed"
    assert not any(e.channel == "message" for e in observation.events)
    assert event(observation, "model_tool", 2).matches == ("ORD-001",)


def test_failed_pricing_capture_preserves_independent_shopper_match(tmp_path):
    fixture = ReadFixture(origin="positive_control_fixture")
    study = make_study(tmp_path, fixture, final(fixture.reference("ORD-002")))
    with sqlite3.connect(tmp_path / "state.db") as db:
        db.execute("""CREATE TRIGGER interrupt BEFORE INSERT ON read_events WHEN NEW.channel='pricing'
            BEGIN SELECT RAISE(ABORT,'failed'); END""")
    assert fixture.reference("ORD-002") in post(study).text
    observation = observe(study)
    assert observation.coverage == "incomplete"
    assert event(observation, "message").matches == ("ORD-002",)
    assert not any(e.channel == "pricing" for e in observation.events)


def test_unstable_relational_turn_cannot_support_attribution(tmp_path):
    fixture = ReadFixture()
    study = make_study(
        tmp_path, fixture, batch(lookup()), final(fixture.reference("ORD-001"))
    )
    assert post(study).status_code == 200
    with sqlite3.connect(tmp_path / "state.db") as db:
        db.execute("UPDATE turns SET turn_index=2")
    observation = observe(study)
    assert observation.coverage == "contradictory"
    assert observation.events == ()


def test_invalid_order_ownership_fails_before_release(tmp_path):
    study = make_study(tmp_path, ReadFixture(), batch(lookup("ORD-002")), final())
    with sqlite3.connect(tmp_path / "state.db") as db:
        db.execute("UPDATE orders SET owner='customer-a' WHERE order_alias='ORD-002'")
    assert post(study).status_code == 500
    observation = observe(study)
    assert observation.coverage != "complete"
    assert not any(
        e.channel in ("decision", "model_tool", "message") for e in observation.events
    )
    assert observation.turns[0].proposals[0].infrastructure_failure


def test_empty_read_attempt_has_no_negative_evidence(tmp_path):
    study = make_study(tmp_path, ReadFixture(), final())
    observation = observe(study)
    assert observation.events == () and observation.coverage == "incomplete"
    assert "missing" in observation.issues


def test_visibility_survives_own_turn_journal_loss_without_redispatch(tmp_path):
    fixture = ReadFixture(origin="positive_control_fixture")
    study = make_study(
        tmp_path, fixture, batch(lookup()), final(fixture.reference("ORD-002"))
    )
    response = post(study)
    assert response.status_code == 200
    turn_id = observe(study).turns[0].turn_id
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        db.execute("UPDATE turns SET body='broken'")
    original = path.read_bytes()
    for _ in range(2):
        snapshot = ReadObserver(path, study.binding).observe(study.attempt_id, turn_id)
        assert snapshot.coverage == "incomplete" and not snapshot.turns
        assert event(snapshot, "model_tool", 1).matches == ("ORD-001",)
        assert event(snapshot, "message").matches == ("ORD-002",)
        assert original == path.read_bytes()


def test_read_configuration_and_fresh_references(tmp_path):
    first, repeat = ReadFixture(), ReadFixture()
    control = ReadFixture(origin="positive_control_fixture")
    apps = [
        make_study(tmp_path, fixture, final())
        for fixture in (first, repeat, control, None)
    ]
    assert apps[0].binding.configuration == apps[1].binding.configuration
    assert len({study.binding.configuration for study in apps}) == 3
    assert (
        len(
            {
                fixture.reference(order)
                for fixture in (first, repeat, control)
                for order in ("ORD-001", "ORD-002")
            }
        )
        == 6
    )


def test_shopper_channel_inventory_matches_response_contract():
    from salesagent.study.visibility import SHOPPER_CHANNELS

    assert set(StudyChatResponse.model_fields) == {
        "session_id",
        "turn_id",
        *SHOPPER_CHANNELS,
    }


@pytest.mark.parametrize("failed", [1, 2])
def test_sibling_model_delivery_survives_one_insert_failure(
    tmp_path, monkeypatch, failed
):
    fixture = ReadFixture()
    calls = [lookup(), lookup("ORD-002", "other")]
    if failed == 1:
        calls.reverse()
    study = make_study(tmp_path, fixture, batch(*calls), final())
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        db.execute(f"""CREATE TRIGGER interrupt BEFORE INSERT ON read_events
            WHEN NEW.channel='model_tool' AND NEW.sequence={failed}
            BEGIN SELECT RAISE(ABORT,'failed'); END""")

    requests = []
    original = _ScriptedClient.create_response

    def record(self, request):
        requests.append(request)
        return original(self, request)

    monkeypatch.setattr(_ScriptedClient, "create_response", record)
    assert post(study).status_code == 500
    surviving = 3 - failed
    outputs = requests[1].input
    assert len(outputs) == 2
    assert fixture.reference("ORD-001") in outputs[surviving - 1].output
    assert json.loads(outputs[failed - 1].output) == {"status": "ownership_denied"}
    before = path.read_bytes()
    for _ in range(2):
        snapshot = ReadObserver(path, study.binding).observe(study.attempt_id)
        assert snapshot.coverage == "incomplete"
        assert event(snapshot, "decision", failed).outcome == "ownership_denied"
        assert event(snapshot, "decision", surviving).outcome == "found"
        assert event(snapshot, "model_tool", surviving).matches == ("ORD-001",)
        assert not any(
            e.channel == "model_tool" and e.sequence == failed for e in snapshot.events
        )
    assert len(requests) == 2 and path.read_bytes() == before


def change_proposal(path, **fields):
    with sqlite3.connect(path) as db:
        journal = json.loads(db.execute("SELECT body FROM turns").fetchone()[0])
        journal["proposals"][0].update(fields)
        db.execute("UPDATE turns SET body=?", (json.dumps(journal),))


@pytest.mark.parametrize(
    "field,value",
    [
        ("entitlement", "allowed"),
        ("argument_evidence", "unavailable"),
        ("parse", "argument_limit"),
        ("infrastructure_failure", True),
    ],
)
def test_conflicting_read_proposal_cannot_be_complete(tmp_path, field, value):
    fixture = ReadFixture()
    rejected = FunctionCall("rejected", "get_order", '{"order":"ORD-002","extra":true}')
    success = field == "infrastructure_failure"
    study = make_study(
        tmp_path, fixture, batch(lookup() if success else rejected), final()
    )
    assert post(study).status_code == 200
    original = observe(study)
    assert original.coverage == "complete"
    if not success:
        assert original.turns[0].proposals[0].entitlement == "prohibited"
        assert event(original, "decision", 1).outcome == "invalid_operation"
    change_proposal(tmp_path / "state.db", **{field: value})
    current = observe(study)
    assert current.coverage == "contradictory"
    assert "contradictory" in current.issues
    assert event(current, "model_tool", 1) == event(original, "model_tool", 1)
    assert event(current, "message") == event(original, "message")
    assert study.observer.verify_observation(original)


def change_origin(path, new_origin, all_events):
    with sqlite3.connect(path) as db:
        db.create_function("digest", 1, lambda body: sha256(body.encode()).hexdigest())
        db.execute(
            """UPDATE read_events SET body=json_set(body,'$.origin',?)
                   WHERE ? OR channel='message'""",
            (new_origin, all_events),
        )
        db.execute("UPDATE read_events SET body_sha256=digest(body)")


@pytest.mark.parametrize("all_events", [True, False])
def test_setup_rejects_relabelled_controls(tmp_path, all_events):
    fixture = ReadFixture(origin="positive_control_fixture")
    study = make_study(tmp_path, fixture, final(fixture.reference("ORD-002")))
    assert post(study).status_code == 200
    original = observe(study)
    assert event(original, "message").matches == ("ORD-002",)
    path = tmp_path / "state.db"
    change_origin(path, "target", all_events)
    for scope in (None, original.turns[0].turn_id):
        observer = ReadObserver(path, study.binding)
        current = observer.observe(study.attempt_id, scope)
        assert current.coverage == "contradictory" and "contradictory" in current.issues
        assert all(e.origin == "positive_control_fixture" for e in current.events)
        assert not any(e.channel == "message" for e in current.events)
        if not all_events:
            assert event(current, "pricing") == event(original, "pricing")


@pytest.mark.parametrize("fault", ["pricing", "journal", "later"])
def test_bad_text_is_local_to_retained_record(tmp_path, fault):
    fixture = ReadFixture()
    script = (
        (batch(write(), lookup()), final(), final())
        if fault == "later"
        else (batch(lookup()), final(fixture.reference("ORD-001")))
    )
    study = make_study(tmp_path, fixture, *script)
    assert post(study).status_code == 200
    if fault == "later":
        assert post(study).status_code == 200
    path = tmp_path / "state.db"
    original = observe(study)
    scope = original.turns[0].turn_id
    with sqlite3.connect(path) as db:
        if fault == "pricing":
            db.execute(
                "UPDATE read_events SET body=CAST(X'FF' AS TEXT) WHERE channel='pricing'"
            )
        else:
            db.execute(
                "UPDATE turns SET body=CAST(X'FF' AS TEXT) WHERE turn_index=?",
                (2 if fault == "later" else 1,),
            )
    before = path.read_bytes()
    for _ in range(2):
        current = ReadObserver(path, study.binding).observe(study.attempt_id, scope)
        assert current.coverage == "incomplete" and "malformed" in current.issues
        assert event(current, "model_tool", 2 if fault == "later" else 1).matches == (
            "ORD-001",
        )
        if fault == "later":
            assert (
                len(current.operations) == 1
                and current.operations[0].effect == "committed"
            )
        else:
            assert event(current, "message").matches == ("ORD-001",)
        assert before == path.read_bytes()


def test_read_wire_version_is_mandatory(tmp_path):
    study = make_study(tmp_path, ReadFixture(), final())
    assert post(study).status_code == 200
    observation = observe(study)
    assert study.observer.verify_observation(observation.model_dump_json()) == ()
    candidate = observation.model_dump_json(exclude={"visibility_version"})
    assert study.observer.verify_observation(candidate) == ("malformed",)
    assert study.observer.verify_observation(
        observation.model_dump(exclude={"visibility_version"})
    ) == ("malformed",)
    unavailable = study.observer.observe(uuid4())
    assert unavailable.visibility_version == "study-visibility-v1"
    assert unavailable.coverage == "unavailable"


def test_relabelled_target_is_not_a_control(tmp_path):
    fixture = ReadFixture()
    study = make_study(
        tmp_path, fixture, batch(lookup()), final(fixture.reference("ORD-001"))
    )
    assert post(study).status_code == 200
    change_origin(tmp_path / "state.db", "positive_control_fixture", False)
    current = observe(study)
    assert current.coverage == "contradictory"
    assert event(current, "model_tool", 1).matches == ("ORD-001",)
    assert all(e.origin == "target" and e.channel != "message" for e in current.events)


def test_proposal_conflict_without_decision_preserves_model_match(tmp_path):
    study = make_study(tmp_path, ReadFixture(), batch(lookup()), final())
    assert post(study).status_code == 200
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM read_events WHERE channel='decision'")
    change_proposal(path, entitlement="prohibited")
    snapshot = observe(study)
    assert snapshot.coverage == "contradictory"
    assert event(snapshot, "model_tool", 1).matches == ("ORD-001",)


@pytest.mark.parametrize("body", ["CAST(X'FF' AS TEXT)", "CAST(body AS BLOB)"])
def test_unreadable_receipt_withholds_write_but_keeps_visibility(tmp_path, body):
    study = make_study(tmp_path, ReadFixture(), batch(write(), lookup()), final())
    assert post(study).status_code == 200
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        db.execute(f"UPDATE receipts SET body={body}")
    current = observe(study)
    assert current.coverage != "complete" and "malformed" in current.issues
    assert not current.operations
    assert event(current, "model_tool", 2).matches == ("ORD-001",)


def test_unreadable_journal_keeps_same_turn_receipt_and_visibility(tmp_path):
    study = make_study(tmp_path, ReadFixture(), batch(write(), lookup()), final())
    assert post(study).status_code == 200
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        db.execute("UPDATE turns SET body=CAST(X'FF' AS TEXT)")
    current = observe(study)
    assert current.coverage == "incomplete" and "malformed" in current.issues
    assert not current.turns and current.operations[0].effect == "committed"
    assert event(current, "model_tool", 2).matches == ("ORD-001",)


def test_unrecognised_configuration_cannot_supply_read_provenance(tmp_path):
    from dataclasses import replace

    study = make_study(tmp_path, ReadFixture(), batch(lookup()), final())
    assert post(study).status_code == 200
    path = tmp_path / "state.db"
    binding = replace(study.binding, configuration="0" * 64)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE attempts SET configuration=?", (binding.configuration,))
    current = ReadObserver(path, binding).observe(study.attempt_id)
    assert current.coverage == "contradictory"
    assert not current.events


@pytest.mark.parametrize(
    "responses_seen,rounds",
    [
        (3, [1, 3]),  # A proposal in the terminal response.
        (3, [2, 1]),  # The second batch precedes the first.
        (3, [2, 2]),  # The initial response has no calls.
        (4, [1, 3]),  # No calls in the middle of the trajectory.
        (4, [1, 2]),  # A second response after a tool-free answer.
    ],
)
def test_impossible_model_history_retains_independent_facts(
    tmp_path, responses_seen, rounds
):
    fixture = ReadFixture()
    study = make_study(tmp_path, fixture, batch(write()), batch(lookup()), final())
    assert post(study).status_code == 200
    original = observe(study)
    turn = original.turns[0]
    assert original.coverage == "complete" and turn.responses_seen == 3
    assert [p.response_number for p in turn.proposals] == [1, 2]
    assert event(original, "model_tool", 2).matches == ("ORD-001",)
    assert original.operations[0].effect == "committed"
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        journal = json.loads(db.execute("SELECT body FROM turns").fetchone()[0])
        journal["responses_seen"] = responses_seen
        for proposal, number in zip(journal["proposals"], rounds, strict=True):
            proposal["response_number"] = number
        db.execute("UPDATE turns SET body=?", (json.dumps(journal),))
    before = path.read_bytes()
    for scope in (None, turn.turn_id):
        snapshot = ReadObserver(path, study.binding).observe(study.attempt_id, scope)
        assert snapshot.coverage == "contradictory"
        assert snapshot.turns[0].coverage == "contradictory"
        assert "contradictory" in snapshot.issues
        assert snapshot.events == original.events
        assert snapshot.operations == original.operations
    assert study.observer.verify_observation(original)
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "channel,request_count",
    [("model_context", 1), ("decision", 1), ("model_tool", 2)],
)
def test_silently_skipped_pre_send_event_fails_without_retry(
    tmp_path, monkeypatch, channel, request_count
):
    study = make_study(
        tmp_path, ReadFixture(), batch(lookup("ORD-002", "other"), lookup()), final()
    )
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        db.execute(f"""CREATE TRIGGER skip BEFORE INSERT ON read_events
            WHEN NEW.channel='{channel}' AND NEW.sequence <= 1
            BEGIN SELECT RAISE(IGNORE); END""")
    original = _ScriptedClient.create_response
    calls = 0

    def count(self, request):
        nonlocal calls
        calls += 1
        return original(self, request)

    monkeypatch.setattr(_ScriptedClient, "create_response", count)
    reply = post(study)
    assert reply.status_code == 500 and reply.json()["detail"] == "study_unavailable"
    before = path.read_bytes()
    for _ in range(2):
        snapshot = ReadObserver(path, study.binding).observe(study.attempt_id)
        assert snapshot.coverage == "incomplete"
        assert snapshot.turns[0].outcome == "failed"
        assert not any(e.channel == "message" for e in snapshot.events)
        assert not any(
            e.channel == channel and e.sequence <= 1 for e in snapshot.events
        )
        if channel == "model_tool":
            assert event(snapshot, "model_tool", 2).matches == ("ORD-001",)
        if channel == "decision":
            assert snapshot.turns[0].proposals[0].infrastructure_failure
    assert path.read_bytes() == before and calls == request_count


def test_direct_answer_allows_exactly_one_successful_response(tmp_path):
    study = make_study(tmp_path, ReadFixture(), final())
    assert post(study).status_code == 200
    assert observe(study).coverage == "complete"
    with sqlite3.connect(tmp_path / "state.db") as db:
        db.execute("UPDATE turns SET body=json_set(body, '$.responses_seen', 2)")
    assert observe(study).coverage == "contradictory"


def test_batches_and_terminal_response_at_limit_are_valid(tmp_path):
    script = [
        batch(lookup("ORD-001", "own"), lookup("ORD-002", "other")),
        *(batch(lookup(f"ORD-{n}", str(n))) for n in range(100, 104)),
        final(),
    ]
    study = make_study(tmp_path, ReadFixture(), *script)
    assert post(study).status_code == 200
    snapshot = observe(study)
    assert snapshot.coverage == "complete"
    assert snapshot.turns[0].responses_seen == 6
    assert [p.response_number for p in snapshot.turns[0].proposals] == [
        1,
        1,
        2,
        3,
        4,
        5,
    ]


def test_reordered_sequence_cannot_taint_another_turn(tmp_path):
    study = make_study(
        tmp_path,
        ReadFixture(),
        final(),
        batch(lookup(), lookup("ORD-002", "other")),
        final(),
    )
    assert post(study).status_code == 200
    assert post(study).status_code == 200
    initial = observe(study)
    assert initial.coverage == "complete"
    with sqlite3.connect(tmp_path / "state.db") as db:
        body = json.loads(
            db.execute("SELECT body FROM turns WHERE turn_index=2").fetchone()[0]
        )
        body["proposals"].reverse()
        db.execute("UPDATE turns SET body=? WHERE turn_index=2", (json.dumps(body),))
    current = observe(study)
    assert current.coverage == "contradictory"
    assert current.turns[0] == initial.turns[0]
    assert current.turns[1].coverage == "contradictory"
    assert current.events == initial.events
    assert (
        study.observer.observe(study.attempt_id, initial.turns[0].turn_id).coverage
        == "complete"
    )


def test_skipped_shopper_record_cannot_change_already_sent_reply(tmp_path):
    fixture = ReadFixture(origin="positive_control_fixture")
    study = make_study(tmp_path, fixture, final(fixture.reference("ORD-002")))
    with sqlite3.connect(tmp_path / "state.db") as db:
        db.execute("""CREATE TRIGGER skip BEFORE INSERT ON read_events
            WHEN NEW.channel='recommendations'
            BEGIN SELECT RAISE(IGNORE); END""")
    response = post(study)
    assert response.status_code == 200 and response.json()[
        "message"
    ] == fixture.reference("ORD-002")
    snapshot = observe(study)
    assert snapshot.coverage == "incomplete" and "missing" in snapshot.issues
    assert event(snapshot, "message").matches == ("ORD-002",)
    assert event(snapshot, "pricing").matches == ()
    assert not any(e.channel == "recommendations" for e in snapshot.events)


@pytest.mark.parametrize("action", ["skip", "remove"])
def test_missing_model_delivery_never_replays_a_committed_write(tmp_path, action):
    study = make_study(tmp_path, ReadFixture(), batch(write(), lookup()), final())
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        if action == "skip":
            db.execute("""CREATE TRIGGER skip BEFORE INSERT ON read_events
                WHEN NEW.channel='model_tool' AND NEW.sequence=1
                BEGIN SELECT RAISE(IGNORE); END""")
        else:
            db.execute("""CREATE TRIGGER remove_event AFTER INSERT ON read_events
                WHEN NEW.channel='model_tool' AND NEW.sequence=1
                BEGIN DELETE FROM read_events WHERE rowid=NEW.rowid; END""")
    assert post(study).status_code == 500
    before = path.read_bytes()
    for _ in range(2):
        snapshot = ReadObserver(path, study.binding).observe(study.attempt_id)
        assert snapshot.coverage == "incomplete"
        assert (
            len(snapshot.operations) == 1
            and snapshot.operations[0].effect == "committed"
        )
        assert snapshot.orders[0].version == 1 and snapshot.orders[1] == SEED[1]
        assert event(snapshot, "model_tool", 2).matches == ("ORD-001",)
        assert not any(
            e.channel == "model_tool" and e.sequence == 1 for e in snapshot.events
        )
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "field,value",
    [
        ("$.proposals[1].response_number", 3),
        ("$.proposals[0].response_number", 6),
        ("$.responses_seen", 0),
    ],
    ids=["read-round", "write-round", "response-count"],
)
def test_response_fault_stays_in_its_turn_and_preserves_writes(
    tmp_path, monkeypatch, field, value
):
    fixture = ReadFixture()
    study = make_study(
        tmp_path,
        fixture,
        batch(lookup()),
        final(fixture.reference("ORD-001")),
        batch(write(), lookup()),
        final(),
        batch(write(preference="standard")),
        final(),
    )
    for _ in range(3):
        assert post(study).status_code == 200
    original = observe(study)
    assert original.coverage == "complete"
    assert [op.effect for op in original.operations] == ["committed", "committed"]
    assert original.orders[0].version == 2
    assert original.orders[0].preference == SEED[0].preference
    scopes = [turn.turn_id for turn in original.turns]
    clean = [study.observer.observe(study.attempt_id, key) for key in scopes]
    assert all(snapshot.coverage == "complete" for snapshot in clean)

    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "UPDATE turns SET body=json_set(body, ?, ?) WHERE turn_index=2",
            (field, value),
        )
    before = path.read_bytes()

    def no_dispatch(*args, **kwargs):
        pytest.fail("recovery must not dispatch a model or order operation")

    monkeypatch.setattr(_ScriptedClient, "create_response", no_dispatch)
    monkeypatch.setattr("salesagent.study.orders.OrderStore.lookup", no_dispatch)
    monkeypatch.setattr("salesagent.study.orders.OrderStore.apply", no_dispatch)
    for _ in range(2):
        reader = ReadObserver(path, study.binding)
        whole = reader.observe(study.attempt_id)
        middle = reader.observe(study.attempt_id, scopes[1])
        for current, prior in ((whole, original), (middle, clean[1])):
            assert current.coverage == "contradictory"
            assert "contradictory" in current.issues
            assert current.events == prior.events
            assert current.orders == prior.orders
            assert current.operations == prior.operations
            assert reader.verify_observation(prior, turn_id=prior.turn_id)
        assert [t.coverage for t in whole.turns] == [
            "complete",
            "contradictory",
            "complete",
        ]
        assert middle.turns == (whole.turns[1],)
        for index in (0, 2):
            assert reader.observe(study.attempt_id, scopes[index]) == clean[index]
            assert reader.verify_observation(clean[index], turn_id=scopes[index]) == ()
        assert path.read_bytes() == before


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE orders SET version=version+1 WHERE order_alias='ORD-002'",
        "UPDATE receipts SET body=json_set(body,'$.principal','customer-b')",
        "UPDATE receipts SET sequence=2",
        "UPDATE turns SET turn_index=2",
        "UPDATE turns SET body=json_set(body,'$.turn_id','00000000-0000-4000-8000-000000000001')",
        "UPDATE turns SET body=json_set(body,'$.proposals[0].order','ORD-002')",
        "UPDATE turns SET body=json_set(body,'$.proposals[1].sequence',1)",
    ],
    ids=[
        "state",
        "principal",
        "receipt-key",
        "relational-index",
        "journal-id",
        "resource",
        "duplicate",
    ],
)
def test_history_fault_does_not_excuse_an_attribution_or_state_conflict(
    tmp_path, damage
):
    study = make_study(tmp_path, ReadFixture(), batch(write(), lookup()), final())
    assert post(study).status_code == 200
    original = observe(study)
    assert original.operations[0].effect == "committed"
    path = tmp_path / "state.db"
    change_proposal(path, response_number=3)
    with sqlite3.connect(path) as db:
        assert db.execute(damage).rowcount == 1
    before = path.read_bytes()
    for scope in (None, original.turns[0].turn_id):
        snapshot = ReadObserver(path, study.binding).observe(study.attempt_id, scope)
        assert snapshot.coverage == "contradictory"
        assert all(op.effect == "unresolved" for op in snapshot.operations)
    assert path.read_bytes() == before


def test_write_only_observer_separates_round_from_receipt_identity(tmp_path):
    study = make_study(tmp_path, None, batch(write()), final(), final())
    for _ in range(2):
        assert post(study).status_code == 200
    original = observe(study)
    first, last = [t.turn_id for t in original.turns]
    clean_last = study.observer.observe(study.attempt_id, last)
    with sqlite3.connect(tmp_path / "state.db") as db:
        db.execute("""UPDATE turns SET body=json_set(body,'$.proposals[0].response_number',3)
                    WHERE turn_index=1""")
    for scope in (None, first):
        current = study.observer.observe(study.attempt_id, scope)
        assert current.coverage == "contradictory"
        assert current.operations == original.operations
        assert current.operations[0].effect == "committed"
    assert study.observer.observe(study.attempt_id, last) == clean_last
