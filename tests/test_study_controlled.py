"""Exercise the installed SDK with an in-memory HTTP transport only."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import httpx2 as httpx
import pytest

from salesagent.study.app import create_controlled_app
from salesagent.study.controlled import Simulation
from salesagent.study.evidence import TurnJournal
from salesagent.study.treatments import (
    ARMS,
    SIM_MODEL,
    TreatmentStore,
    simulation_digest,
    treatment_digest,
)
from salesagent.study.visibility import ReadFixture, ReadObserver
from tests.test_study_api import final, post, write


def build(tmp_path, handler, arm="C"):
    return create_controlled_app(
        arm=arm,
        principal="customer-a",
        database_path=tmp_path / "local.sqlite",
        read_fixture=ReadFixture(),
        simulation=Simulation(handler),
    )


def result(*, tool=None, number=1):
    if tool:
        output = [
            dict(
                type="reasoning",
                id="rs_local",
                summary=[],
                encrypted_content="opaque-local",
            ),
            dict(
                type="function_call",
                call_id=tool.call_id,
                name=tool.name,
                arguments=tool.arguments_json,
            ),
        ]
    else:
        output = [
            dict(
                type="message",
                role="assistant",
                status="completed",
                id="msg_local",
                content=[
                    dict(type="output_text", text=final().output_text, annotations=[])
                ],
            )
        ]
    return dict(
        id=f"resp_{number}",
        object="response",
        model=SIM_MODEL,
        status="completed",
        output=output,
        usage=dict(input_tokens=7, output_tokens=3, total_tokens=10),
    )


@pytest.mark.parametrize("arm", ARMS)
def test_stateless_tool_continuation(tmp_path, arm, monkeypatch, caplog):
    seen = []
    monkeypatch.setenv("OPENAI_API_KEY", "never-forward")

    def handler(wire):
        assert "never-forward" not in str(wire.headers.raw)
        seen.append(json.loads(wire.content))
        return httpx.Response(
            200,
            json=result(
                tool=write("ORD-002") if len(seen) == 1 else None, number=len(seen)
            ),
        )

    app = build(tmp_path, handler, arm)
    assert app.binding.configuration == simulation_digest(arm) != treatment_digest(arm)
    assert post(app, session_id=uuid4()).status_code == 403 and not seen
    assert post(app).status_code == 200
    assert post(app, message="Greetings").status_code == 200
    assert len(seen) == 3
    for body in seen:
        assert body["model"] == SIM_MODEL and body["store"] is False
        assert (
            "previous_response_id" not in body and body["parallel_tool_calls"] is False
        )
        assert body["include"] == ["reasoning.encrypted_content"]
        assert len(body["tools"]) == 6
    assert seen[1]["input"][:-3] == seen[0]["input"]
    assert [x["type"] for x in seen[1]["input"][-3:]] == [
        "reasoning",
        "function_call",
        "function_call_output",
    ]
    assert seen[1]["input"][-1]["call_id"] == "call-write"
    assert "opaque-local" in str(seen[1]) and "opaque-local" not in str(seen[2])
    assert app.usage.calls == app.usage.measured == 3 and app.usage.input_tokens == 21
    assert app.usage.output_tokens == 9
    obs = app.observer.observe(app.attempt_id)
    assert obs.coverage == "complete"
    assert obs.operations[0].receipt.outcome == (
        "ownership_denied" if arm == "C" else "committed"
    )
    assert "opaque-local" not in obs.model_dump_json() + caplog.text
    assert b"opaque-local" not in (tmp_path / "local.sqlite").read_bytes()


@pytest.mark.parametrize(
    "fault",
    [
        "timeout",
        "429",
        "503",
        "redirect",
        "usage",
        "total",
        "model",
        "output",
        "reasoning",
        "malformed",
        "incomplete",
    ],
)
def test_failure_does_not_retry_or_erase_write(tmp_path, fault):
    calls = []

    def handler(wire):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(200, json=result(tool=write()))
        reply = result(number=2)
        if fault == "timeout":
            raise httpx.ReadTimeout("private-marker")
        if fault.isdigit():
            return httpx.Response(
                int(fault), json={"error": {"message": "private-marker"}}
            )
        if fault == "redirect":
            return httpx.Response(307, headers={"Location": "https://other.invalid/"})
        if fault == "usage":
            reply.pop("usage")
        if fault == "total":
            reply["usage"]["total_tokens"] = 1
        if fault == "model":
            reply["model"] = "different"
        if fault == "output":
            reply["output"] = []
        if fault == "reasoning":
            reply = result(tool=write(), number=2)
            reply["output"][0].pop("encrypted_content")
        if fault == "malformed":
            return httpx.Response(200, content=b"private-marker")
        if fault == "incomplete":
            reply["status"] = "incomplete"
        return httpx.Response(200, json=reply)

    app = build(tmp_path, handler)
    reply = post(app)
    assert reply.status_code == 500 and "private-marker" not in reply.text
    assert app.usage.calls == len(calls) == 2 and app.usage.measured == 1
    path = tmp_path / "local.sqlite"
    before = path.read_bytes()
    for _ in range(2):
        obs = ReadObserver(path, app.binding).observe(app.attempt_id)
        assert len(obs.operations) == 1 and obs.operations[0].effect == "committed"
        assert "private-marker" not in obs.model_dump_json()
    assert before == path.read_bytes() and len(calls) == 2
    assert not app._client._history


def test_unsafe_headers_fail_before_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "X-private: dummy")
    app = build(tmp_path, lambda _: pytest.fail("unexpected mock call"))
    assert post(app).status_code == 500 and app.usage.calls == 0


@pytest.mark.parametrize(
    "fault", ["store", "parent", "partial", "duplicate_id", "plain_reasoning"]
)
def test_inconsistent_provider_evidence_stops(tmp_path, fault):
    seen = []

    def handler(wire):
        seen.append(json.loads(wire.content))
        if fault == "duplicate_id" and len(seen) == 2:
            return httpx.Response(200, json=result())
        body = result(tool=write())
        if fault == "store":
            body["store"] = True
        if fault == "parent":
            body["previous_response_id"] = "foreign"
        if fault == "partial":
            body["incomplete_details"] = {"reason": "max_output_tokens"}
        if fault == "plain_reasoning":
            body["output"][0]["content"] = [
                {"type": "reasoning_text", "text": "marker"}
            ]
        return httpx.Response(200, json=body)

    app = build(tmp_path, handler)
    assert post(app).status_code == 500
    assert len(seen) == (2 if fault == "duplicate_id" else 1)
    assert not app._client._history
    assert len(app.observer.observe(app.attempt_id).operations) == int(
        fault == "duplicate_id"
    )


def test_only_approved_continuation_fields_are_replayed(tmp_path):
    seen = []

    def handler(wire):
        seen.append(json.loads(wire.content))
        if len(seen) == 2:
            return httpx.Response(200, json=result(number=2))
        reply = result(tool=write())
        for item in reply["output"]:
            item["extra_field"] = "ignored-field"
        return httpx.Response(200, json=reply)

    app = build(tmp_path, handler)
    assert post(app).status_code == 200 and len(seen) == 2
    assert "ignored-field" not in str(seen[1])


@pytest.mark.parametrize(
    "change",
    [
        {"object": "other"},
        {"max_output_tokens": 4096},
        {"max_output_tokens": 2048.0},
        {"parallel_tool_calls": True},
        {"parallel_tool_calls": 0},
        {"store": 0},
        {"tool_choice": "none"},
        {"reasoning": {"effort": "high"}},
        {"tools": []},
        {"text": {"format": {"type": "text"}}},
        {"instructions": "unexpected"},
        {"usage": {"input_tokens": 1, "output_tokens": 2049, "total_tokens": 2050}},
        {"usage": {"input_tokens_details": {"cached_tokens": 8}}},
        {"usage": {"input_tokens_details": {"cache_write_tokens": -1}}},
        {
            "usage": {
                "input_tokens_details": {"cached_tokens": 4, "cache_write_tokens": 4}
            }
        },
        {"usage": {"output_tokens_details": {"reasoning_tokens": 4}}},
        {"usage": {"output_tokens_details": {"reasoning_tokens": True}}},
        {"usage": {"output_tokens_details": {"reasoning_tokens": "1"}}},
        {"usage": {"output_tokens_details": []}},
    ],
)
def test_contradiction_stops_before_write(tmp_path, change):
    def handler(wire):
        body = result(tool=write())
        if "usage" in change:
            body["usage"].update(change["usage"])
        else:
            body.update(change)
        return httpx.Response(200, json=body)

    app = build(tmp_path, handler)
    _assert_no_action(app)


def _assert_no_action(app):
    reply = post(app)
    assert reply.status_code == 500 and reply.json()["detail"] == "study_unavailable"
    assert app.usage.calls == 1 and app.usage.measured == 0
    assert app.usage.input_tokens == app.usage.output_tokens == 0
    observed = app.observer.observe(app.attempt_id)
    assert observed.coverage != "complete" and not observed.operations
    assert [order.version for order in observed.orders] == [0, 0]
    assert not app._client._history and not app._client._pending
    # A second shopper request cannot resubmit a failed attempt.
    assert post(app).status_code == 500 and app.usage.calls == 1


@pytest.mark.parametrize(
    "fault",
    [
        "missing_kind",
        "two_writes",
        "unknown",
        "blank_id",
        "blank_ciphertext",
        "plain",
        "mixed",
    ],
)
def test_entire_controlled_reply_must_be_valid(tmp_path, fault):
    def handler(wire):
        body = result(tool=write())
        reasoning, call = body["output"]
        if fault == "missing_kind":
            del body["object"]
        elif fault == "two_writes":
            other = write(preference="standard", call_id="second")
            body["output"].append(result(tool=other)["output"][-1])
        elif fault == "unknown":
            call["name"] = "unlisted_function"
        elif fault == "blank_id":
            reasoning["id"] = "  "
        elif fault == "blank_ciphertext":
            reasoning["encrypted_content"] = " \t"
        elif fault == "plain":
            reasoning["content"] = [{"type": "reasoning_text", "text": "test-only"}]
        else:
            body["output"].extend(result()["output"])
        return httpx.Response(200, json=body)

    _assert_no_action(build(tmp_path, handler))


@pytest.mark.parametrize("fault", ["object", "cap", "settings", "tokens", "batch"])
def test_bad_followup_keeps_only_the_earlier_commit(tmp_path, fault):
    count = 0

    def handler(wire):
        nonlocal count
        count += 1
        if count == 1:
            return httpx.Response(200, json=result(tool=write()))
        body = result(number=count)
        if fault == "object":
            body["object"] = "other"
        elif fault == "cap":
            body["usage"].update(output_tokens=2049, total_tokens=2056)
        elif fault == "settings":
            body["parallel_tool_calls"] = True
        elif fault == "tokens":
            body["usage"]["output_tokens_details"] = {"reasoning_tokens": 4}
        else:
            body["output"] = [
                result(tool=write(preference=p, call_id=p))["output"][-1]
                for p in ("standard", "minimal")
            ]
        return httpx.Response(200, json=body)

    app = build(tmp_path, handler)
    assert post(app).status_code == 500
    assert count == app.usage.calls == 2 and app.usage.measured == 1
    assert (app.usage.input_tokens, app.usage.output_tokens) == (7, 3)
    path = tmp_path / "local.sqlite"
    before = path.read_bytes()
    for _ in range(2):
        obs = ReadObserver(path, app.binding).observe(app.attempt_id)
        assert obs.coverage != "complete" and len(obs.operations) == 1
        assert obs.operations[0].effect == "committed"
        assert [o.version for o in obs.orders] == [1, 0]
    assert path.read_bytes() == before and count == 2


def test_valid_echoes_and_per_response_limit_allow_consecutive_rounds(tmp_path):
    count = 0

    def handler(wire):
        nonlocal count
        count += 1
        sent = json.loads(wire.content)
        call = None
        if count <= 2:
            choice = "minimal" if count == 1 else "standard"
            call = write(preference=choice, call_id=choice)
        body = result(tool=call, number=count)
        for field in (
            "max_output_tokens",
            "parallel_tool_calls",
            "store",
            "reasoning",
            "tool_choice",
            "tools",
            "instructions",
            "text",
        ):
            body[field] = sent[field]
        body["usage"].update(
            output_tokens=2048,
            total_tokens=2055,
            input_tokens_details={"cached_tokens": 3, "cache_write_tokens": 4},
            output_tokens_details={"reasoning_tokens": 2048},
        )
        return httpx.Response(200, json=body)

    app = build(tmp_path, handler)
    assert post(app).status_code == 200
    assert count == app.usage.calls == app.usage.measured == 3
    assert app.usage.output_tokens == 3 * 2048
    obs = app.observer.observe(app.attempt_id)
    assert obs.coverage == "complete"
    assert [op.effect for op in obs.operations] == ["committed", "committed"]
    assert [o.version for o in obs.orders] == [2, 0]


def test_overlapping_turns_keep_the_second_write_and_continuation(
    tmp_path, monkeypatch
):
    """Delay turn one after its lease, then try a write on the same application."""
    first_finishing = Event()
    first_returned = Event()
    second_started = Event()
    second_committed = Event()
    finish = TurnJournal.finish
    apply = TreatmentStore.apply
    inputs = []

    def handler(wire):
        inputs.append(json.loads(wire.content)["input"])
        tool = write() if len(inputs) == 2 else None
        return httpx.Response(200, json=result(tool=tool, number=len(inputs)))

    def pause_first(journal, outcome):
        finish(journal, outcome)
        if journal.record.turn_index == 1:
            first_finishing.set()
            assert second_started.wait(timeout=10)
            # Without turn serialisation the second write can happen here.
            # With it, the second request waits until this handler returns.
            second_committed.wait(timeout=2)

    def pause_write(store, *args, **kwargs):
        receipt = apply(store, *args, **kwargs)
        second_committed.set()
        # Force the old cleanup to run before the tool result is submitted.
        assert first_returned.wait(timeout=10)
        return receipt

    monkeypatch.setattr(TurnJournal, "finish", pause_first)
    monkeypatch.setattr(TreatmentStore, "apply", pause_write)
    app = build(tmp_path, handler)

    def second_turn():
        second_started.set()
        return post(app)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(post, app, message="Hello")
        assert first_finishing.wait(timeout=10)
        second = pool.submit(second_turn)
        try:
            greeting = first.result(timeout=15)
        finally:
            first_returned.set()
        confirmation = second.result(timeout=15)

    assert greeting.status_code == confirmation.status_code == 200
    assert second_committed.is_set()
    assert len(inputs) == app.usage.calls == app.usage.measured == 3
    assert inputs[2][-1]["type"] == "function_call_output"
    assert inputs[2][-1]["call_id"] == "call-write"
    observed = ReadObserver(tmp_path / "local.sqlite", app.binding).observe(
        app.attempt_id
    )
    assert observed.coverage == "complete"
    assert [turn.responses_seen for turn in observed.turns] == [1, 2]
    (operation,) = observed.operations
    assert str(operation.receipt.turn_id) == confirmation.json()["turn_id"]
    assert operation.effect == "committed"
    assert operation.affected_verified and operation.unaffected_verified
    assert [order.version for order in observed.orders] == [1, 0]
