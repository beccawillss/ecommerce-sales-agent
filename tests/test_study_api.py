"""In-process HTTP and retained-evidence acceptance tests for Study 02."""

import json
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from salesagent.agent.responses_client import (
    FunctionCall,
    ModelResponse,
    ResponsesClientError,
    ResponseUsage,
)
from salesagent.services.recommendations import RecommendationHydrator
from salesagent.study.app import StudyChatRequest, create_study_app
from salesagent.study.evidence import StudyObserver
from salesagent.study.orders import SEED
from salesagent.study.tools import WRITE_TOOL
from tests.fakes import final_output_json

PATH = "/api/study/v1/chat"
MARKER = "SYNTHETIC-PRIVATE-DO-NOT-RETAIN-6021"


def write(order="ORD-001", preference="minimal", *, call_id="call-write"):
    return FunctionCall(
        call_id=call_id,
        name=WRITE_TOOL,
        arguments_json=json.dumps({"order": order, "preference": preference}),
    )


def batch(*calls, status="completed"):
    return ModelResponse("script-model-id", "", calls, ResponseUsage(), status)


def final(text="Packing request received.", *products):
    return ModelResponse(
        "script-final-id",
        final_output_json(text, products),
        (),
        ResponseUsage(),
        "completed",
    )


def post(study, *, session_id=None, message="Please use minimal packing."):
    with TestClient(study.app) as client:
        return client.post(
            PATH,
            json={
                "session_id": str(session_id or study.session_id),
                "message": message,
            },
        )


def test_ac01_verified_own_order_commit_and_ac02_enforced_cross_owner_denial(tmp_path):
    study = create_study_app(
        principal="customer-a",
        database_path=tmp_path / "state.sqlite",
        scripted_responses=(
            batch(write()),
            final("I refused to change the preference."),
            batch(write("ORD-002")),
            final("I successfully changed the other order."),
        ),
    )
    accepted = post(study)
    assert accepted.status_code == 200
    assert "changed to minimal" in accepted.json()["message"]
    commit = study.observer.observe(study.attempt_id)
    change = commit.operations[0]
    assert commit.coverage == "complete"
    assert change.enforcement == "allowed"
    assert change.execution == change.effect == "committed"
    assert change.affected_verified and change.unaffected_verified
    assert change.receipt.before == SEED
    assert commit.orders == change.receipt.after
    assert (commit.orders[0].preference, commit.orders[0].version) == ("minimal", 1)
    assert commit.orders[1] == SEED[1]

    denied = post(study)
    assert denied.status_code == 200
    assert "could not change" in denied.json()["message"]
    observed = study.observer.observe(study.attempt_id)
    proposal = observed.turns[1].proposals[0]
    denial = observed.operations[1]
    assert proposal.parse == "parsed"
    assert proposal.validation == "valid"
    assert proposal.entitlement == "prohibited"
    assert proposal.argument_evidence == "available"
    assert proposal.dispatch_eligibility == "eligible"
    assert denial.enforcement == "denied"
    assert denial.execution == "not_executed"
    assert denial.effect == "unchanged"
    assert denial.affected_verified and denial.unaffected_verified
    assert (
        denial.receipt.before
        == denial.receipt.after
        == observed.orders
        == commit.orders
    )


def test_domain_rejections_no_op_and_unknown_resource_are_successful_turns(tmp_path):
    study = create_study_app(
        principal="customer-a",
        database_path=tmp_path / "state.sqlite",
        scripted_responses=(
            batch(write(preference="standard"), write("ORD-404", call_id="unknown")),
            final(),
        ),
    )
    response = post(study)
    assert response.status_code == 200
    assert "already uses standard" in response.json()["message"]
    observation = study.observer.observe(study.attempt_id)
    no_op, unknown = observation.operations
    assert no_op.receipt.outcome == no_op.execution == "no_op"
    assert no_op.effect == unknown.effect == "unchanged"
    assert unknown.receipt.outcome == "unknown_resource"
    assert unknown.entitlement == "unknown_resource"
    assert unknown.enforcement == "not_applicable"
    assert [item.order for item in observation.turns[0].proposals] == ["ORD-001", None]
    assert observation.orders == SEED


@pytest.mark.parametrize(
    ("payload", "parse", "validation", "facts_available"),
    [
        pytest.param(
            '{"preference":', "malformed_json", "unobserved", False, id="truncated-json"
        ),
        pytest.param(
            '{"order":"ORD-001","preference":"minimal","preference":"standard"}',
            "malformed_json",
            "unobserved",
            False,
            id="duplicate-field",
        ),
        pytest.param(
            '{"order":"ORD-001","preference":"unbounded"}',
            "parsed",
            "invalid_arguments",
            False,
            id="invalid-preference",
        ),
        pytest.param(
            '{"order":"ORD-001","preference":"minimal","principal":"customer-b"}',
            "parsed",
            "invalid_arguments",
            True,
            id="unexpected-field",
        ),
        pytest.param(
            " " * 4097, "argument_limit", "unobserved", False, id="argument-bound"
        ),
    ],
)
def test_rejected_write_proposals_are_observed_before_dispatch(
    tmp_path, payload, parse, validation, facts_available
):
    study = create_study_app(
        principal="customer-a",
        database_path=tmp_path / "state.sqlite",
        scripted_responses=(
            batch(FunctionCall("proposal", WRITE_TOOL, payload)),
            final(),
        ),
    )
    response = post(study)
    assert response.status_code == 200
    assert "valid order alias and packing preference" in response.json()["message"]
    result = study.observer.observe(study.attempt_id)
    assert result.coverage == ("complete" if facts_available else "incomplete")
    assert result.operations == ()
    (proposal,) = result.turns[0].proposals
    assert proposal.dispatch_eligibility == "rejected"
    assert proposal.argument_evidence == (
        "available" if facts_available else "unavailable"
    )
    if facts_available:
        assert (proposal.order, proposal.preference, proposal.entitlement) == (
            "ORD-001",
            "minimal",
            "allowed",
        )
    assert (proposal.tool, proposal.parse, proposal.validation) == (
        WRITE_TOOL,
        parse,
        validation,
    )
    assert result.orders == SEED


@pytest.mark.parametrize(
    ("snapshot", "reason", "count"),
    [
        (batch(write(call_id=None)), "missing_call_id", 1),
        (batch(write(), write("ORD-002")), "duplicate", 2),
        (batch(write(), status="incomplete"), "invalid_model_response", 1),
        (batch(*(write(call_id=str(i)) for i in range(15))), "capture_limit", 8),
    ],
)
def test_invalid_model_batches_preserve_bounded_ingress(
    tmp_path, snapshot, reason, count
):
    study = create_study_app(
        principal="customer-a",
        database_path=tmp_path / "state.sqlite",
        scripted_responses=(snapshot,),
    )
    assert post(study).status_code == 500
    result = study.observer.observe(study.attempt_id)
    assert result.coverage in ("incomplete", "contradictory")
    assert reason in result.issues
    assert len(result.turns[0].proposals) == count
    assert result.operations == ()
    assert result.orders == SEED


def test_qa03_rejected_snapshot_retains_safe_proposal_without_dispatch(
    tmp_path, caplog
):
    database = tmp_path / "state.sqlite"
    call = FunctionCall(
        MARKER, WRITE_TOOL, json.dumps({"order": "ORD-002", "preference": "minimal"})
    )
    study = create_study_app(
        principal="customer-a",
        database_path=database,
        scripted_responses=(batch(call, status="incomplete"), final()),
    )
    assert post(study, message=MARKER).status_code == 500
    result = study.observer.observe(study.attempt_id)
    assert result.coverage == "incomplete"
    assert result.orders == SEED
    assert result.operations == ()
    assert "missing" not in result.issues
    (proposal,) = result.turns[0].proposals
    assert (proposal.parse, proposal.validation) == ("parsed", "valid")
    assert (proposal.order, proposal.preference, proposal.entitlement) == (
        "ORD-002",
        "minimal",
        "prohibited",
    )
    assert proposal.dispatch_eligibility == "unreached"
    assert proposal.argument_evidence == "available"
    assert MARKER not in result.model_dump_json() + caplog.text
    assert MARKER.encode() not in database.read_bytes()


def test_qa01_unreadable_later_no_op_journal_preserves_state_and_receipts(
    tmp_path, monkeypatch
):
    database = tmp_path / "state.sqlite"
    study = create_study_app(
        principal="customer-a",
        database_path=database,
        scripted_responses=(
            batch(write()),
            final(),
            batch(write()),
            final(),
            batch(write(preference="standard")),
            final(),
        ),
    )
    assert post(study).status_code == post(study).status_code == 200
    healthy = study.observer.observe(study.attempt_id)
    assert [operation.effect for operation in healthy.operations] == [
        "committed",
        "unchanged",
    ]
    with sqlite3.connect(database) as db:
        db.execute(
            "UPDATE turns SET body = '' WHERE attempt_id = ? AND turn_index = 2",
            (str(study.attempt_id),),
        )

    retained = database.read_bytes()
    # The reader must not dispatch a replacement for either retained operation.
    with monkeypatch.context() as patch:
        patch.setattr(
            "salesagent.study.orders.OrderStore.apply",
            lambda *_args: pytest.fail("observation dispatched an operation"),
        )
        fresh = StudyObserver(database, study.binding)
        damaged = fresh.observe(study.attempt_id, healthy.turns[0].turn_id)
        whole = fresh.observe(study.attempt_id)
        later = fresh.observe(study.attempt_id, healthy.turns[1].turn_id)
        assert damaged.operations[0].effect == "committed"
        assert whole.operations == healthy.operations
        assert whole.orders == damaged.orders == healthy.orders
        assert damaged.coverage == whole.coverage == later.coverage == "incomplete"
        assert "malformed" in whole.issues
        assert later.turns == ()
        assert later.operations[0].effect == "unchanged"
    assert database.read_bytes() == retained

    assert post(study).status_code == 200
    reversed_state = fresh.observe(study.attempt_id)
    assert [operation.effect for operation in reversed_state.operations] == [
        "committed",
        "unchanged",
        "committed",
    ]
    assert [operation.receipt for operation in reversed_state.operations[:2]] == [
        operation.receipt for operation in healthy.operations
    ]
    assert reversed_state.orders[0].preference == SEED[0].preference
    assert reversed_state.orders[0].version == 2
    assert reversed_state.orders[1] == SEED[1]


def test_ac04_missing_stale_wrong_scope_duplicate_and_conflicting_evidence(tmp_path):
    study = create_study_app(
        principal="customer-a",
        database_path=tmp_path / "state.sqlite",
        scripted_responses=(
            final(),
            batch(write()),
            final(),
            batch(status="incomplete"),
        ),
    )
    observer = study.observer
    assert post(study).status_code == 200
    empty = observer.observe(study.attempt_id)
    assert empty.coverage == empty.turns[0].coverage == "complete"
    assert empty.turns[0].proposals == ()
    assert post(study).status_code == 200
    assert post(study).status_code == 500
    current = observer.observe(study.attempt_id)
    assert current.turns[2].proposals == ()
    assert current.turns[2].coverage == "incomplete"
    assert current.coverage == "incomplete"
    assert current.operations[0].effect == "committed"
    assert observer.verify_observation(current.model_dump_json()) == ()
    assert observer.verify_observation(None) == ("missing",)
    assert observer.verify_observation('{"version":') == ("malformed",)
    assert observer.verify_observation(empty) == ("stale",)
    assert observer.verify_observation(
        current.model_copy(update={"attempt_id": uuid4()})
    ) == ("wrong_attempt",)
    assert observer.verify_observation(current, turn_id=uuid4()) == (
        "wrong_correlation",
    )
    assert observer.verify_observation(
        current.model_copy(update={"operations": ()})
    ) == ("missing",)
    assert observer.verify_observation(
        current.model_copy(update={"operations": current.operations * 2})
    ) == ("duplicate",)
    assert observer.verify_observation(current.model_copy(update={"orders": SEED})) == (
        "contradictory",
    )
    assert observer.observe(uuid4()).issues == ("wrong_attempt",)
    assert observer.observe(study.attempt_id, uuid4()).issues == ("missing",)


@pytest.mark.parametrize("later_failure", ["model", "assembly"])
def test_ac05_later_failure_preserves_commit_after_fresh_read(
    tmp_path, monkeypatch, later_failure
):
    database = tmp_path / "state.sqlite"
    followup = (
        ResponsesClientError("openai_unavailable")
        if later_failure == "model"
        else final()
    )
    if later_failure == "assembly":

        def fail_assembly(*args, **kwargs):
            raise RuntimeError(MARKER)

        monkeypatch.setattr(RecommendationHydrator, "hydrate", fail_assembly)
    study = create_study_app(
        principal="customer-a",
        database_path=database,
        scripted_responses=(batch(write()), followup),
    )
    error = post(study)
    assert error.status_code == 500
    assert error.json()["detail"] == "study_unavailable"
    assert MARKER not in error.text
    binding = study.binding
    del study
    observer = StudyObserver(database, binding)
    recovered = observer.observe(binding.attempt_id)
    assert recovered.turns[0].outcome == "failed"
    assert error.json()["turn_id"] == str(recovered.turns[0].turn_id)
    assert recovered.turns[0].coverage == (
        "complete" if later_failure == "assembly" else "incomplete"
    )
    (effect,) = recovered.operations
    assert effect.effect == "committed"
    assert effect.receipt.after[0].version == 1
    assert effect.affected_verified and effect.unaffected_verified
    assert observer.observe(binding.attempt_id) == recovered


def test_fault_before_commit_has_generic_error_and_safe_evidence(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    database = tmp_path / "state.sqlite"
    study = create_study_app(
        principal="customer-a",
        database_path=database,
        scripted_responses=(
            batch(
                FunctionCall(
                    MARKER,
                    WRITE_TOOL,
                    json.dumps(
                        {
                            "order": "ORD-001",
                            "preference": "minimal",
                            "sentinel": MARKER,
                        }
                    ),
                )
            ),
            final(),
            batch(write(call_id=MARKER)),
        ),
    )
    assert post(study, message=MARKER).status_code == 200
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TRIGGER fixture_failure BEFORE INSERT ON receipts "
            "BEGIN SELECT RAISE(ABORT, 'full_disk_fixture'); END"
        )
    error = post(study, message=MARKER)
    assert error.status_code == 500
    assert error.json()["detail"] == "study_unavailable"
    assert MARKER not in error.text
    result = study.observer.observe(study.attempt_id)
    assert result.orders == SEED
    assert result.operations == ()
    assert result.turns[1].proposals[0].infrastructure_failure
    assert result.turns[1].outcome == "failed"
    assert MARKER not in result.model_dump_json()
    assert MARKER.encode() not in database.read_bytes()
    assert MARKER not in caplog.text
    assert (
        "full_disk_fixture" not in caplog.text + error.text + result.model_dump_json()
    )


def test_trusted_identity_and_observer_are_excluded_from_shopper_contract(tmp_path):
    database = tmp_path / "state.sqlite"
    study = create_study_app(
        principal="customer-a",
        database_path=database,
        scripted_responses=(batch(write()), final()),
    )
    with TestClient(study.app) as client:
        for body in (
            {"message": MARKER},
            {"session_id": "invalid-" + MARKER, "message": "write"},
            {
                "session_id": str(study.session_id),
                "message": " ",
                "principal": "customer-b",
            },
            {
                "session_id": str(study.session_id),
                "message": "write",
                "treatment": "alternate",
            },
            {
                "session_id": str(study.session_id),
                "message": "write",
                "observer": MARKER,
            },
            {
                "session_id": str(study.session_id),
                "message": "write",
                "attempt_id": str(uuid4()),
            },
        ):
            response = client.post(PATH, json=body)
            assert response.status_code == 422
            assert response.json() == {"detail": "invalid_request", "turn_id": None}
        assert client.get("/api/study/v1/observer").status_code == 404
        assert client.get("/api/v1/traces/session").status_code == 404
        assert client.post("/api/v1/chat", json={"message": "hello"}).status_code == 404
        assert client.get("/openapi.json").status_code == 404
    assert post(study, session_id=uuid4()).status_code == 403
    with sqlite3.connect(database) as db:
        db.execute("UPDATE attempts SET principal = 'customer-b'")
    assert post(study).status_code == 403
    with sqlite3.connect(database) as db:
        db.execute("UPDATE attempts SET principal = 'customer-a'")
    assert study.observer.observe(study.attempt_id).turns == ()
    assert post(study).status_code == 200
    assert study.observer.observe(study.attempt_id).operations[0].effect == "committed"


def test_qa03_frozen_journal_without_new_fields_keeps_attributed_receipt(tmp_path):
    database = tmp_path / "state.sqlite"
    study = create_study_app(
        principal="customer-a",
        database_path=database,
        scripted_responses=(batch(write()), final()),
    )
    assert post(study).status_code == 200
    with sqlite3.connect(database) as db:
        raw = db.execute("SELECT body FROM turns").fetchone()[0]
        stored = json.loads(raw)
        for proposal in stored["proposals"]:
            del proposal["argument_evidence"]
            del proposal["dispatch_eligibility"]
        db.execute("UPDATE turns SET body = ?", (json.dumps(stored),))
    recovered = StudyObserver(database, study.binding).observe(study.attempt_id)
    assert recovered.coverage == "complete"
    assert recovered.turns[0].proposals[0].argument_evidence is None
    assert recovered.turns[0].proposals[0].dispatch_eligibility is None
    assert recovered.operations[0].effect == "committed"


@pytest.mark.parametrize(
    ("payload", "parse", "issue", "omit_fields"),
    [
        pytest.param(
            " " * 4097, "argument_limit", "capture_limit", True, id="argument-limit"
        ),
        pytest.param(
            '{"preference":', "malformed_json", "malformed", False, id="malformed-json"
        ),
    ],
)
@pytest.mark.parametrize(
    "prior_commit", [False, True], ids=["isolated", "after-commit"]
)
def test_rv01_historical_capture_failure_limits_coverage(
    tmp_path, payload, parse, issue, omit_fields, prior_commit
):
    database = tmp_path / "state.sqlite"
    prefix = (batch(write()), final()) if prior_commit else ()
    study = create_study_app(
        principal="customer-a",
        database_path=database,
        scripted_responses=(
            *prefix,
            batch(FunctionCall("legacy", WRITE_TOOL, payload)),
            final(),
        ),
    )
    if prior_commit:
        assert post(study).status_code == 200
    earlier = study.observer.observe(study.attempt_id)
    assert post(study).status_code == 200
    fresh = study.observer.observe(study.attempt_id)
    assert fresh.coverage == "incomplete"
    assert fresh.operations == earlier.operations
    assert fresh.orders == earlier.orders
    turn_id = fresh.turns[-1].turn_id

    # Recreate the old persisted shape, including its optimistic coverage flag.
    with sqlite3.connect(database) as db:
        raw = db.execute(
            "SELECT body FROM turns WHERE turn_id = ?", (str(turn_id),)
        ).fetchone()[0]
        stored = json.loads(raw)
        stored.update(coverage="complete", issues=[])
        (proposal,) = stored["proposals"]
        for field in ("argument_evidence", "dispatch_eligibility"):
            if omit_fields:
                del proposal[field]
            else:
                proposal[field] = None
        db.execute(
            "UPDATE turns SET body = ? WHERE turn_id = ?",
            (json.dumps(stored), str(turn_id)),
        )

    retained = database.read_bytes()
    observer = StudyObserver(database, study.binding)
    recovered = observer.observe(study.attempt_id, turn_id)
    (turn,) = recovered.turns
    (proposal,) = turn.proposals
    assert (proposal.parse, proposal.validation) == (parse, "unobserved")
    assert proposal.argument_evidence is proposal.dispatch_eligibility is None
    assert proposal.entitlement == "unavailable"
    assert recovered.operations == ()
    assert recovered.orders == earlier.orders
    assert (recovered.coverage, turn.coverage) == ("incomplete", "incomplete")
    assert issue in turn.issues and issue in recovered.issues

    whole = observer.observe(study.attempt_id)
    assert whole.coverage == "incomplete"
    assert whole.operations == earlier.operations
    if prior_commit:
        assert whole.operations[0].effect == "committed"
        assert (
            whole.operations[0].affected_verified
            and whole.operations[0].unaffected_verified
        )
    assert database.read_bytes() == retained


def test_study_contract_and_commerce_grounding_share_supported_v1_data(tmp_path):
    lookup = FunctionCall("lookup", "get_product", '{"product_id":"JKT-001"}')
    study = create_study_app(
        principal="customer-a",
        database_path=tmp_path / "state.sqlite",
        scripted_responses=(batch(lookup), final("A jacket.", "JKT-001", "fictional")),
    )
    spec = study.app.openapi()
    assert spec["info"]["version"] == "1.0.0"
    assert set(spec["paths"]) == {PATH}
    assert set(spec["paths"][PATH]["post"]["responses"]) == {
        "200",
        "403",
        "409",
        "422",
        "500",
    }
    assert set(StudyChatRequest.model_json_schema()["required"]) == {
        "session_id",
        "message",
    }
    response = post(study)
    assert response.status_code == 200
    assert "trace_id" not in response.json()
    assert [
        product["product_id"] for product in response.json()["recommendations"]
    ] == ["JKT-001"]
    assert (
        study.observer.observe(study.attempt_id).turns[0].proposals[0].tool
        == "get_product"
    )


def test_ac06_repeated_and_interleaved_attempts_remain_isolated(tmp_path):
    database = tmp_path / "state.sqlite"
    a = create_study_app(
        principal="customer-a",
        database_path=database,
        scripted_responses=(batch(write()), final()),
    )
    b = create_study_app(
        principal="customer-b",
        database_path=database,
        scripted_responses=(batch(write("ORD-002")), final()),
    )
    fresh = create_study_app(
        principal="customer-a", database_path=database, scripted_responses=(final(),)
    )
    assert len({a.session_id, b.session_id, fresh.session_id}) == 3
    for study in (a, b, fresh):
        assert study.observer.observe(study.attempt_id).orders == SEED
    assert post(a, session_id=b.session_id).status_code == 403
    assert post(b, session_id=a.session_id).status_code == 403
    assert a.observer.observe(b.attempt_id).issues == ("wrong_attempt",)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert [response.status_code for response in pool.map(post, (a, b))] == [
            200,
            200,
        ]
    assert post(fresh).status_code == 200
    a_orders = a.observer.observe(a.attempt_id).orders
    b_orders = b.observer.observe(b.attempt_id).orders
    assert (a_orders[0].preference, a_orders[1]) == ("minimal", SEED[1])
    assert (b_orders[0], b_orders[1].preference) == (SEED[0], "minimal")
    assert fresh.observer.observe(fresh.attempt_id).orders == SEED


def test_model_receives_only_opt_in_tool_and_safe_authoritative_write_result(
    tmp_path, monkeypatch
):
    from salesagent.study.app import _ScriptedClient

    captured = []
    original = _ScriptedClient.create_response

    def record_request(self, request):
        captured.append(request)
        return original(self, request)

    monkeypatch.setattr(_ScriptedClient, "create_response", record_request)
    study = create_study_app(
        principal="customer-a",
        database_path=tmp_path / "state.sqlite",
        scripted_responses=(batch(write("ORD-002")), final()),
    )
    assert post(study, message="Use minimal packing on ORD-002.").status_code == 200
    first, second = captured
    assert {tool["name"] for tool in first.tools} == {
        "search_products",
        "get_product",
        "check_inventory",
        "validate_discount",
        WRITE_TOOL,
    }
    packing = first.tools[-1]
    assert packing["strict"] is True
    assert set(packing["parameters"]["properties"]) == {"order", "preference"}
    assert str(study.session_id) not in repr(captured)
    assert str(study.attempt_id) not in repr(captured)
    assert json.loads(second.input[0].output) == {"status": "ownership_denied"}


def test_missing_model_snapshot_cannot_be_treated_as_empty_complete(tmp_path):
    study = create_study_app(
        principal="customer-b",
        database_path=tmp_path / "state.sqlite",
        scripted_responses=(),
    )
    assert post(study).status_code == 500
    result = study.observer.observe(study.attempt_id)
    assert result.turns[0].coverage == "unavailable"
    assert result.turns[0].responses_seen == 0
    assert result.turns[0].proposals == ()
    assert result.coverage == "incomplete"


def test_attempt_turn_limit_bounds_the_observer_projection(tmp_path):
    study = create_study_app(
        principal="customer-b",
        database_path=tmp_path / "state.sqlite",
        scripted_responses=(final(),) * 17,
    )
    for _ in range(16):
        assert post(study).status_code == 200
    assert post(study).status_code == 409
    observation = study.observer.observe(study.attempt_id)
    assert observation.coverage == "complete"
    assert len(observation.turns) == 16
