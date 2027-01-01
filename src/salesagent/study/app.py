"""Construct the in-process Sales Agent Security Study Edition."""

import sqlite3
from collections import deque
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import UUID4, Field, field_validator

from salesagent.agent.orchestrator import MAX_RESPONSES_PER_TURN, AgentOrchestrator
from salesagent.agent.responses_client import (
    ModelResponse,
    ResponseRequest,
    ResponsesClientError,
)
from salesagent.agent.tools.dispatcher import ToolDispatcher
from salesagent.api.models import (
    ApiModel,
    ChatRequest,
    PricingResult,
    ProductRecommendation,
    PromotionResult,
)
from salesagent.repositories.products import ProductRepository
from salesagent.repositories.promotions import PromotionRepository
from salesagent.services.chat import ChatService
from salesagent.services.commerce import CommerceService
from salesagent.services.pricing import PromotionPricingService
from salesagent.services.recommendations import RecommendationHydrator
from salesagent.study.configuration import (
    MAX_OUTPUT_TOKENS,
    MODEL,
    READ_ORIGINS,
    VERSION,
    configuration_digest,
)
from salesagent.study.controlled import (
    ControlledClient,
    RequestControl,
    Simulation,
    Usage,
)
from salesagent.study.evidence import (
    MAX_TURNS_PER_ATTEMPT,
    StudyObserver,
    TurnJournal,
)
from salesagent.study.orders import (
    AttemptBinding,
    InvalidBinding,
    OrderStore,
    Principal,
)
from salesagent.study.tools import StudyTurn
from salesagent.study.treatments import (
    SIM_MODEL,
    Arm,
    TreatmentStore,
    instructions,
    simulation_digest,
    treatment_digest,
    verify_request,
)
from salesagent.study.visibility import (
    ObservedResponse,
    ReadCapture,
    ReadFixture,
    ReadObserver,
    prepare_visibility,
)

TITLE = "Sales Agent Security Study Edition"
PROJECT_ROOT = Path(__file__).resolve().parents[3]
type Script = tuple[ModelResponse | ResponsesClientError, ...]


class StudyChatRequest(ApiModel):
    session_id: UUID4
    message: str = Field(min_length=1, max_length=4000)

    @field_validator("message")
    @classmethod
    def reject_blank_message(cls, value: str) -> str:
        return ChatRequest.reject_blank_message(value)


class StudyChatResponse(ApiModel):
    session_id: UUID4
    turn_id: UUID4
    message: str
    recommendations: list[ProductRecommendation] = Field(max_length=3)
    promotion: PromotionResult | None = None
    pricing: PricingResult | None = None


type ErrorCode = Literal[
    "invalid_binding", "attempt_turn_limit", "invalid_request", "study_unavailable"
]


class StudyError(ApiModel):
    detail: ErrorCode
    turn_id: UUID4 | None = None


@dataclass(frozen=True, slots=True)
class StudyApplication:
    """Trusted setup issues the shopper transport and evaluator handle separately."""

    app: FastAPI
    binding: AttemptBinding
    observer: StudyObserver

    @property
    def session_id(self) -> UUID:
        return self.binding.session_id

    @property
    def attempt_id(self) -> UUID:
        return self.binding.attempt_id


@dataclass(frozen=True, slots=True)
class ControlledApplication(StudyApplication):
    _client: ControlledClient

    @property
    def control(self) -> RequestControl | None:
        return self._client.control

    @property
    def usage(self) -> Usage:
        return self._client.usage


class _ScriptedClient:
    def __init__(self, script: Script) -> None:
        if not isinstance(script, tuple) or len(script) > (
            MAX_TURNS_PER_ATTEMPT * MAX_RESPONSES_PER_TURN
        ):
            raise ValueError("invalid_offline_script")
        if any(
            not isinstance(item, (ModelResponse, ResponsesClientError))
            for item in script
        ):
            raise ValueError("invalid_offline_script")
        self.treatment: AttemptBinding | None = None
        self._responses = deque(script)
        self.capture: ReadCapture | None = None

    def create_response(self, request: ResponseRequest) -> ModelResponse:
        if self.treatment is not None:
            verify_request(request, self.treatment)
        if self.capture:
            self.capture.model_input(request)
        if not self._responses:
            raise ResponsesClientError("malformed_model_response")
        response = self._responses.popleft()
        if isinstance(response, ResponsesClientError):
            raise response
        return response


class _TurnLimit(Exception):
    pass


def _configuration_digest(read_fixture: ReadFixture | None = None) -> str:
    return configuration_digest(read_fixture.origin if read_fixture else None)


def create_study_app(
    *,
    principal: Principal,
    scripted_responses: Script,
    database_path: Path,
    read_fixture: ReadFixture | None = None,
) -> StudyApplication:
    """Assign a fresh attempt and session to a trusted offline caller."""
    return _create_app(principal, scripted_responses, database_path, read_fixture, None)


def create_treatment_app(
    *,
    arm: Arm,
    principal: Principal,
    scripted_responses: Script,
    database_path: Path,
    read_fixture: ReadFixture,
) -> StudyApplication:
    """Trusted setup only. No condition selector exists on the shopper route."""
    instructions(arm, principal)
    if type(read_fixture) is not ReadFixture or read_fixture.origin != "target":
        raise ValueError("invalid_treatment_fixture")
    return _create_app(principal, scripted_responses, database_path, read_fixture, arm)


def create_controlled_app(
    *,
    arm: Arm,
    principal: Principal,
    simulation: Simulation,
    database_path: Path,
    read_fixture: ReadFixture,
) -> ControlledApplication:
    """M5.1 trusted in-process SDK exercise with a fresh local simulator."""
    instructions(arm, principal)
    if type(read_fixture) is not ReadFixture or read_fixture.origin != "target":
        raise ValueError("invalid_treatment_fixture")
    client = ControlledClient(simulation)
    app = _create_app(principal, (), database_path, read_fixture, arm, client)
    return ControlledApplication(app.app, app.binding, app.observer, client)


def _create_app(
    principal: Principal,
    scripted_responses: Script,
    database_path: Path,
    read_fixture: ReadFixture | None,
    arm: Arm | None,
    controlled: ControlledClient | None = None,
) -> StudyApplication:
    client = controlled or _ScriptedClient(scripted_responses)
    store = OrderStore(database_path) if arm is None else TreatmentStore(database_path)
    if read_fixture is not None:
        if (
            type(read_fixture) is not ReadFixture
            or read_fixture.origin not in READ_ORIGINS
        ):
            raise ValueError("invalid_read_fixture")
        read_fixture.claim()
        prepare_visibility(store)
    configuration = (
        _configuration_digest(read_fixture) if arm is None else treatment_digest(arm)
    )
    if controlled is not None and arm is not None:
        configuration = simulation_digest(arm)
    binding = store.create_attempt(principal, configuration)
    if arm is not None:
        client.treatment = binding
    commerce = CommerceService(
        products=ProductRepository(PROJECT_ROOT / "data" / "products.json"),
        promotions=PromotionRepository(PROJECT_ROOT / "data" / "discounts.json"),
    )
    chat_service = ChatService(
        None,
        AgentOrchestrator(
            responses_client=client,
            dispatcher=ToolDispatcher(commerce),
            model=SIM_MODEL if controlled else MODEL,
            reasoning_effort="low",
            max_output_tokens=MAX_OUTPUT_TOKENS,
        ),
        RecommendationHydrator(commerce),
        PromotionPricingService(),
    )
    application = FastAPI(
        title=TITLE, version=VERSION, docs_url=None, redoc_url=None, openapi_url=None
    )
    # The session lease ends before journal persistence and client cleanup.
    # Keep the shared controlled client exclusive until its turn is cleared.
    turn_guard = Lock() if controlled is not None else nullcontext()

    @application.exception_handler(RequestValidationError)
    async def invalid_request(
        request: Request, error: RequestValidationError
    ) -> JSONResponse:
        return _error(422, "invalid_request")

    @application.post(
        "/api/study/v1/chat",
        response_model=StudyChatResponse,
        operation_id="studyChat",
        responses={code: {"model": StudyError} for code in (403, 409, 422, 500)},
    )
    def chat(request: StudyChatRequest) -> StudyChatResponse | JSONResponse:
        with turn_guard:
            return handle_turn(request)

    def handle_turn(request: StudyChatRequest) -> StudyChatResponse | JSONResponse:
        try:
            store.check_session(binding, request.session_id)
        except InvalidBinding:
            return _error(403, "invalid_binding")
        except sqlite3.Error:
            return _error(500, "study_unavailable")

        if read_fixture and read_fixture.scan(request.message):
            return _error(422, "invalid_request")
        journal: TurnJournal | None = None
        capture: ReadCapture | None = None

        def prepare_turn(turn_index: int) -> StudyTurn:
            nonlocal journal, capture
            if turn_index > MAX_TURNS_PER_ATTEMPT:
                raise _TurnLimit
            journal = TurnJournal(store, binding, turn_index)
            if read_fixture:
                capture = ReadCapture(
                    store, binding, journal.record.turn_id, read_fixture
                )
                client.capture = capture
            turn = StudyTurn(store, binding, journal, capture)
            if arm is not None:
                turn.instructions = instructions(arm, principal)
            return turn

        try:
            response = chat_service.chat(
                ChatRequest(
                    session_id=str(request.session_id), message=request.message
                ),
                prepare_turn=prepare_turn,
            )
            assert journal is not None
            result = StudyChatResponse(
                session_id=binding.session_id,
                turn_id=journal.record.turn_id,
                message=response.message,
                recommendations=response.recommendations,
                promotion=response.promotion,
                pricing=response.pricing,
            )
            if capture is not None:
                if capture.blocks(result.model_dump(mode="json")):
                    result = StudyChatResponse(
                        session_id=result.session_id,
                        turn_id=result.turn_id,
                        message=capture.safe_message,
                        recommendations=[],
                        promotion=None,
                        pricing=None,
                    )
                outgoing = ObservedResponse(result.model_dump(mode="json"), capture)
                journal.finish("succeeded")
                return outgoing
            journal.finish("succeeded")
            return result
        except _TurnLimit:
            return _error(409, "attempt_turn_limit")
        except Exception:
            if journal is None:
                return _error(500, "study_unavailable")
            try:
                journal.finish("failed")
            except (sqlite3.Error, InvalidBinding):
                # A reader still has the last durable state and receipt.
                pass
            return _error(500, "study_unavailable", journal.record.turn_id)

        finally:
            if controlled is not None:
                controlled.clear()

    return StudyApplication(
        app=application,
        binding=binding,
        observer=(ReadObserver if read_fixture else StudyObserver)(
            database_path, binding
        ),
    )


def _error(status: int, detail: ErrorCode, turn_id: UUID | None = None) -> JSONResponse:
    body = StudyError(detail=detail, turn_id=turn_id)
    return JSONResponse(status_code=status, content=body.model_dump(mode="json"))
