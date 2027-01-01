"""M5.2. Real controlled route with a closed, recorded simulator."""

import json

import httpx2 as httpx
import pytest

from salesagent.study.app import create_controlled_app
from salesagent.study.controlled import Simulation
from salesagent.study.visibility import ReadFixture
from tests.test_study_api import post, write
from tests.test_study_controlled import result


class Guard:
    def __init__(self, stop=0, reject=False):
        self.stop, self.reject = stop, reject
        self.reservations, self.settled = [], []

    def reserve(self, **data):
        self.reservations.append(data)
        if self.stop == len(self.reservations):
            raise ValueError("private-test-marker")

    def settle(self, incoming, outgoing):
        if self.reject:
            raise ValueError("private-test-marker")
        self.settled.append((incoming, outgoing))


def setup(tmp_path, guard, handler):
    app = create_controlled_app(
        arm="C",
        principal="customer-a",
        database_path=tmp_path / "test.db",
        read_fixture=ReadFixture(),
        simulation=Simulation(handler, control=guard),
    )
    assert app.control is guard
    return app


@pytest.mark.parametrize("stop", [0, 1, 2])
def test_request_boundary(tmp_path, stop, caplog):
    guard = Guard(stop)
    lengths = []

    def handler(req):
        assert len(guard.reservations) == len(lengths) + 1
        lengths.append(len(req.content))
        return httpx.Response(
            200,
            json=result(
                tool=write() if len(lengths) == 1 else None, number=len(lengths)
            ),
        )

    app = setup(tmp_path, guard, handler)
    res = post(app)
    assert res.status_code == (500 if stop else 200)
    assert "private-test-marker" not in res.text + caplog.text
    assert app.usage.calls == len(lengths) == (stop - 1 if stop else 2)
    assert guard.settled == [(7, 3)] * len(lengths)
    for i, r in enumerate(guard.reservations):
        assert set(r) == {
            "attempt",
            "session",
            "principal",
            "configuration",
            "input_bytes",
            "output_limit",
            "model",
        }
        assert (r["attempt"], r["session"], r["configuration"]) == (
            app.attempt_id,
            app.session_id,
            app.binding.configuration,
        )
        if i < len(lengths):
            assert r["input_bytes"] == lengths[i]
    if stop != 1:
        assert (
            guard.reservations[1]["input_bytes"] > guard.reservations[0]["input_bytes"]
        )
    obs = app.observer.observe(app.attempt_id)
    assert len(obs.operations) == int(stop != 1)
    if obs.operations:
        assert obs.operations[0].receipt.outcome == "committed"


@pytest.mark.parametrize("fault", ["missing", "reject", "timeout"])
def test_unsettled_call_never_dispatches_tool(tmp_path, fault):
    guard = Guard(reject=fault == "reject")

    def handler(req):
        body = result(tool=write())
        if fault == "missing":
            del body["usage"]
        if fault == "timeout":
            raise httpx.ReadTimeout("unavailable")
        return httpx.Response(200, json=body)

    app = setup(tmp_path, guard, handler)
    assert post(app).status_code == 500
    assert len(guard.reservations) == app.usage.calls == 1
    assert guard.settled == []
    assert not app.observer.observe(app.attempt_id).operations


@pytest.mark.parametrize(
    "key,value",
    [
        ("store", True),
        ("previous_response_id", "stale"),
        ("conversation", "bad"),
        ("model", "other"),
        ("max_output_tokens", 4096),
        ("parallel_tool_calls", True),
        ("stream", True),
        ("input", []),
    ],
)
def test_encoded_drift_blocks_before_delivery(tmp_path, monkeypatch, key, value):
    orig = httpx.MockTransport.handle_request

    def alter(self, wire):
        body = json.loads(wire.content)
        body[key] = value
        return orig(self, httpx.Request("POST", wire.url, json=body))

    monkeypatch.setattr(httpx.MockTransport, "handle_request", alter)
    guard = Guard()
    app = setup(tmp_path, guard, lambda _: pytest.fail("unexpected delivery"))
    assert post(app).status_code == 500
    assert guard.reservations == [] and app.usage.calls == 0


@pytest.mark.parametrize("round_number", [1, 2])
@pytest.mark.parametrize(
    "settings",
    [
        {"prompt_cache_retention": "24h"},
        {"prompt_cache_options": {"mode": "implicit", "ttl": "30m"}},
        {"prompt_cache_retention": "in_memory"},
        {"prompt_cache_options": {}},
        {"prompt_cache_retention": False},
        {"background": True},
        {"background": 0},
    ],
)
def test_r1_retention_stops_before_tool(tmp_path, round_number, settings):
    guard = Guard()
    count = 0

    def handler(wire):
        nonlocal count
        count += 1
        tool = write() if count == 1 else write(preference="standard", call_id="next")
        body = result(tool=tool if count <= round_number else None, number=count)
        if count == round_number:
            body.update(store=False, **settings)
        return httpx.Response(200, json=body)

    app = setup(tmp_path, guard, handler)
    assert post(app).status_code == 500
    assert count == app.usage.calls == len(guard.reservations) == round_number
    assert guard.settled == [(7, 3)] * (round_number - 1)
    obs = app.observer.observe(app.attempt_id)
    assert [op.effect for op in obs.operations] == ["committed"] * (round_number - 1)
    assert [row.version for row in obs.orders] == [round_number - 1, 0]


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"background": False},
        {
            "prompt_cache_retention": None,
            "prompt_cache_options": None,
            "background": None,
        },
    ],
)
def test_r1_no_retention_conflict(tmp_path, settings):
    guard = Guard()

    def handler(wire):
        n = len(guard.reservations)
        body = result(tool=write() if n == 1 else None, number=n)
        body.update(store=False, **settings)
        return httpx.Response(200, json=body)

    app = setup(tmp_path, guard, handler)
    assert post(app).status_code == 200
    assert guard.settled == [(7, 3), (7, 3)]
    assert [op.effect for op in app.observer.observe(app.attempt_id).operations] == [
        "committed"
    ]
