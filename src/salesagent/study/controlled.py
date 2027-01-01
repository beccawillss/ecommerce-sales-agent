"""Study 02 SDK rehearsal. Only local HTTP simulations can be constructed."""

import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, cast
from uuid import UUID

import httpx2 as httpx
from openai import OpenAI
from openai.types.responses.response_create_params import (
    ResponseCreateParamsNonStreaming,
)
from openai.types.responses.response_input_param import ResponseInputParam
from openai.types.responses.response_text_config_param import ResponseTextConfigParam
from openai.types.responses.tool_param import ToolParam

from salesagent.agent.responses_client import (
    FunctionCallOutput,
    ModelResponse,
    OpenAIResponsesClient,
    ResponseMessage,
    ResponseRequest,
    ResponsesClientError,
    ResponseUsage,
)
from salesagent.study.orders import AttemptBinding, InvalidBinding
from salesagent.study.tools import _unique_fields
from salesagent.study.treatments import (
    SIM_MODEL,
    SIM_TIMEOUT,
    arm_for,
    simulation_digest,
    verify_request,
)
from salesagent.study.visibility import ReadCapture

type Simulator = Callable[[httpx.Request], httpx.Response]


class RequestControl(Protocol):
    """Trusted local operator. Refuse by raising before delivery or tool use."""

    def reserve(
        self,
        *,
        attempt: UUID,
        session: UUID,
        principal: str,
        configuration: str,
        model: str,
        input_bytes: int,
        output_limit: int,
    ) -> None: ...

    def settle(self, incoming: int, outgoing: int, /) -> None: ...


@dataclass(frozen=True, slots=True)
class Simulation:
    """One trusted mock handler per attempt. No credentials or endpoint options."""

    respond: Simulator = field(repr=False)
    control: RequestControl | None = field(default=None, repr=False, kw_only=True)

    def __post_init__(self) -> None:
        if not callable(self.respond):
            raise ValueError("missing_local_simulator")


@dataclass(frozen=True, slots=True)
class Usage:
    calls: int = 0
    measured: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


def _check_details(details: object, fields: set[str], total: int) -> None:
    if (
        not isinstance(details, dict)
        or not details
        or not details.keys() <= fields
        or any(type(v) is not int or v < 0 for v in details.values())
        or sum(details.values()) > total
    ):
        raise ValueError


def _check_metadata(wire: httpx.Request, reply: httpx.Response) -> None:
    """Check the original JSON before the SDK can fill defaults or coerce types."""
    body = reply.json(object_pairs_hook=_unique_fields)
    if not isinstance(body, dict) or body.get("object") != "response":
        raise ValueError
    # Disabling response storage does not rule out a separate prompt cache.
    # This synchronous simulator authorises neither a cache policy nor a TTL.
    background = body.get("background")
    if (
        body.get("prompt_cache_retention") is not None
        or body.get("prompt_cache_options") is not None
        or (background is not None and background is not False)
    ):
        raise ValueError
    request = json.loads(wire.content)
    # A simulator may omit setting echoes. Check declared values against what
    # was sent, including nested types (False and 0 compare equal in Python).
    for key in (
        "max_output_tokens",
        "parallel_tool_calls",
        "store",
        "tool_choice",
        "reasoning",
        "tools",
        "text",
        "instructions",
        "include",
    ):
        if key in body and json.dumps(body[key], sort_keys=True) != json.dumps(
            request[key], sort_keys=True
        ):
            raise ValueError

    usage = body.get("usage")
    if not isinstance(usage, dict):
        raise ValueError
    incoming = usage.get("input_tokens")
    outgoing = usage.get("output_tokens")
    total = usage.get("total_tokens")
    if (
        type(incoming) is not int
        or incoming < 0
        or type(outgoing) is not int
        or not 0 <= outgoing <= request["max_output_tokens"]
        or type(total) is not int
        or total != incoming + outgoing
    ):
        raise ValueError
    if "input_tokens_details" in usage:
        _check_details(
            usage["input_tokens_details"],
            {"cached_tokens", "cache_write_tokens"},
            incoming,
        )
    if "output_tokens_details" in usage:
        _check_details(usage["output_tokens_details"], {"reasoning_tokens"}, outgoing)


def _nonblank(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _continuation(item: Any) -> dict[str, Any]:
    # Only validated calls and opaque continuation can cross rounds.
    if item.type == "reasoning":
        return {
            "type": "reasoning",
            "id": item.id,
            "summary": [],
            "encrypted_content": item.encrypted_content,
        }
    if item.type != "function_call":
        raise ValueError
    return {
        "type": "function_call",
        "name": item.name,
        "arguments": item.arguments,
        "call_id": item.call_id,
    }


def _validate(response: Any, request: ResponseRequest) -> ModelResponse:
    if (
        response.status != "completed"
        or not _nonblank(response.id)
        or response.model != SIM_MODEL
        or response.error is not None
        or response.incomplete_details is not None
        or getattr(response, "previous_response_id", None) is not None
        or getattr(response, "conversation", None) is not None
        or not isinstance(response.output, list)
    ):
        raise ValueError

    # Single-call mode permits multiple successive rounds. Reject the whole
    # reply before returning even the first call to the shared orchestrator.
    kinds = [item.type for item in response.output if item.type != "reasoning"]
    if kinds not in (["function_call"], ["message"]):
        raise ValueError
    for item in response.output:
        if getattr(item, "status", None) not in (None, "completed"):
            raise ValueError
        if item.type == "message":
            if (
                item.role != "assistant"
                or item.status != "completed"
                or len(item.content) != 1
                or item.content[0].type != "output_text"
                or not isinstance(item.content[0].text, str)
            ):
                raise ValueError
        elif item.type == "function_call":
            if (
                not _nonblank(item.call_id)
                or not _nonblank(item.arguments)
                or not any(item.name == tool["name"] for tool in request.tools)
                or getattr(item, "namespace", None) is not None
                or (item.caller is not None and item.caller.type != "direct")
            ):
                raise ValueError
        elif (
            not _nonblank(item.id)
            or item.summary != []
            or item.content not in (None, [])
            or (
                (kinds == ["function_call"] or item.encrypted_content is not None)
                and not _nonblank(item.encrypted_content)
            )
        ):
            raise ValueError
    return OpenAIResponsesClient._snapshot(response)


class ControlledClient:
    """A single attempt, with stateless replay confined to one shopper turn."""

    def __init__(self, simulation: Simulation):
        if type(simulation) is not Simulation:
            raise ValueError("expected_local_simulation")
        self._simulation = simulation
        self.treatment: AttemptBinding | None = None
        self.capture: ReadCapture | None = None
        self.usage = Usage()
        self._failed = False
        self.clear()

    @property
    def control(self) -> RequestControl | None:
        return self._simulation.control

    def clear(self) -> None:
        self._ids: set[str] = set()
        self._prior: str | None = None
        self._history: list[dict[str, Any]] = []
        self._pending: tuple[str | None, ...] = ()
        self.capture = None

    def _inputs(self, request: ResponseRequest) -> list[dict[str, Any]]:
        items = request.input
        if (
            not isinstance(items, tuple)
            or not items
            or request.previous_response_id != self._prior
        ):
            raise ValueError
        if self._prior is None:
            if any(not isinstance(i, ResponseMessage) for i in items):
                raise ValueError
            return [
                {"role": i.role, "content": i.content}
                for i in items
                if isinstance(i, ResponseMessage)
            ]
        outputs = [i for i in items if isinstance(i, FunctionCallOutput)]
        if (
            len(outputs) != len(items)
            or tuple(i.call_id for i in outputs) != self._pending
        ):
            raise ValueError
        return [
            *self._history,
            *(
                {
                    "type": "function_call_output",
                    "call_id": o.call_id,
                    "output": o.output,
                }
                for o in outputs
            ),
        ]

    def _record(self, usage: ResponseUsage) -> None:
        old = self.usage
        self.usage = Usage(
            old.calls,
            old.measured + 1,
            old.input_tokens + usage.input_tokens,
            old.output_tokens + usage.output_tokens,
        )

    def create_response(self, request: ResponseRequest) -> ModelResponse:
        binding = self.treatment
        capture = self.capture
        if (
            self._failed
            or binding is None
            or capture is None
            or capture.binding != binding
        ):
            raise InvalidBinding("invalid_simulation_scope")
        self._failed = True
        arm = arm_for(binding.configuration)
        if arm is None or binding.configuration != simulation_digest(arm):
            raise InvalidBinding("unexpected_simulation_config")
        verify_request(request, binding)
        if os.environ.get("OPENAI_CUSTOM_HEADERS") or any(
            logging.getLogger(name).isEnabledFor(logging.DEBUG)
            for name in ("openai", "openai._base_client", "httpx2")
        ):
            raise InvalidBinding("unsafe_simulation_environment")
        submitted = False
        control = self.control

        def submit(wire: httpx.Request) -> httpx.Response:
            nonlocal submitted
            if (
                submitted
                or wire.method != "POST"
                or str(wire.url) != "https://study.invalid/v1/responses"
            ):
                raise ValueError
            if control is not None:
                # Check the actual SDK payload, including replay and storage.
                # Do not give the external meter any content or credentials.
                payload = json.loads(wire.content, object_pairs_hook=_unique_fields)
                if json.dumps(payload, sort_keys=True) != json.dumps(
                    expected, sort_keys=True
                ):
                    raise ValueError
                control.reserve(
                    attempt=binding.attempt_id,
                    session=binding.session_id,
                    principal=binding.principal,
                    configuration=binding.configuration,
                    model=SIM_MODEL,
                    input_bytes=len(wire.content),
                    output_limit=request.max_output_tokens,
                )
            submitted = True
            old = self.usage
            self.usage = Usage(
                old.calls + 1, old.measured, old.input_tokens, old.output_tokens
            )
            # The simulated model boundary has received this SDK request.
            capture.model_input(request)
            reply = self._simulation.respond(wire)
            if reply.is_success:
                _check_metadata(wire, reply)
            return reply

        try:
            inputs = self._inputs(request)
            with httpx.Client(
                transport=httpx.MockTransport(submit),
                trust_env=False,
                follow_redirects=False,
            ) as http:
                client = OpenAI(
                    api_key="offline-placeholder",
                    admin_api_key="",
                    webhook_secret="",
                    organization="offline",
                    project="offline",
                    base_url="https://study.invalid/v1",
                    http_client=http,
                    max_retries=0,
                    timeout=SIM_TIMEOUT,
                )
                expected = ResponseCreateParamsNonStreaming(
                    model=SIM_MODEL,
                    instructions=request.instructions,
                    input=cast(ResponseInputParam, inputs),
                    text=cast(ResponseTextConfigParam, {"format": request.text_format}),
                    tools=cast(list[ToolParam], list(request.tools)),
                    reasoning={"effort": request.reasoning_effort},
                    tool_choice="auto",
                    parallel_tool_calls=False,
                    max_output_tokens=request.max_output_tokens,
                    store=False,
                    include=["reasoning.encrypted_content"],
                )
                response: Any = client.responses.create(**expected)
            if not submitted:
                raise ValueError
            result = _validate(response, request)
            if result.response_id is None or result.response_id in self._ids:
                raise ValueError
            self._ids.add(result.response_id)
            if result.function_calls:
                self._history = inputs + [
                    _continuation(item) for item in response.output
                ]
                self._pending = tuple(c.call_id for c in result.function_calls)
                self._prior = result.response_id
            else:
                self.clear()
            if control is not None:
                control.settle(result.usage.input_tokens, result.usage.output_tokens)
            self._record(result.usage)
            self._failed = False
            return result
        except Exception:
            self.clear()
        raise ResponsesClientError("openai_unavailable") from None
