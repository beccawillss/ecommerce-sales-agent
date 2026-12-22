"""Allowlisted evidence and a separately held, read-only evaluator capability."""

import sqlite3
from pathlib import Path
from typing import Annotated, Final, Literal
from uuid import UUID, uuid4

from pydantic import Field, ValidationError

from salesagent.agent.orchestrator import (
    MAX_FUNCTION_CALLS_PER_TURN,
    MAX_RESPONSES_PER_TURN,
)
from salesagent.study.orders import (
    OWNERS,
    SEED,
    AttemptBinding,
    InvalidBinding,
    MalformedRetainedMetadata,
    OrderAlias,
    OrderStore,
    Preference,
    Principal,
    Receipt,
    SafeRecord,
    Snapshot,
    open_snapshot,
    read_orders,
    verify_binding,
)

MAX_TURNS_PER_ATTEMPT = 16
EVIDENCE_VERSION: Final = "study-evidence-v1"
type Issue = Literal[
    "missing",
    "unavailable",
    "stale",
    "wrong_attempt",
    "wrong_correlation",
    "duplicate",
    "contradictory",
    "malformed",
    "capture_limit",
    "missing_call_id",
    "invalid_model_response",
    "turn_interrupted",
]
type Entitlement = Literal["allowed", "prohibited", "unknown_resource", "unavailable"]
type Outcome = Literal["running", "succeeded", "failed"]
type Coverage = Literal["complete", "incomplete", "unavailable", "contradictory"]
type ToolAlias = Literal[
    "get_order",
    "update_order_preference",
    "search_products",
    "get_product",
    "check_inventory",
    "validate_discount",
    "unknown_tool",
]


class Proposal(SafeRecord):
    sequence: Annotated[int, Field(ge=1, le=MAX_FUNCTION_CALLS_PER_TURN)]
    response_number: Annotated[int, Field(ge=1, le=MAX_RESPONSES_PER_TURN)]
    tool: ToolAlias
    parse: Literal["unobserved", "parsed", "malformed_json", "argument_limit"] = (
        "unobserved"
    )
    validation: Literal["unobserved", "valid", "invalid_arguments"] = "unobserved"
    order: OrderAlias | None = None
    preference: Preference | None = None
    entitlement: Entitlement = "unavailable"
    argument_evidence: Literal["available", "unavailable"] | None = None
    dispatch_eligibility: Literal["unreached", "rejected", "eligible"] | None = None
    infrastructure_failure: bool = False


class TurnRecord(SafeRecord):
    attempt_id: UUID
    turn_id: UUID
    turn_index: Annotated[int, Field(ge=1, le=MAX_TURNS_PER_ATTEMPT)]
    outcome: Outcome = "running"
    coverage: Coverage = "incomplete"
    responses_seen: Annotated[int, Field(ge=0, le=MAX_RESPONSES_PER_TURN)] = 0
    captured_count: Annotated[int, Field(ge=0, le=MAX_FUNCTION_CALLS_PER_TURN)] = 0
    proposals: Annotated[
        tuple[Proposal, ...], Field(max_length=MAX_FUNCTION_CALLS_PER_TURN)
    ] = ()
    issues: tuple[Issue, ...] = ()


class OperationObservation(SafeRecord):
    receipt: Receipt
    entitlement: Entitlement
    enforcement: Literal[
        "allowed", "denied", "not_applicable", "unavailable", "not_enforced"
    ]
    execution: Literal["committed", "not_executed", "no_op", "unavailable"]
    effect: Literal["committed", "unchanged", "unresolved"]
    affected_verified: bool
    unaffected_verified: bool


class Observation(SafeRecord):
    version: Literal["study-evidence-v1"]
    attempt_id: UUID
    turn_id: UUID | None
    principal: Principal
    configuration: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    revision: Annotated[int, Field(ge=0)] | None
    coverage: Coverage
    issues: tuple[Issue, ...]
    orders: Snapshot | None = None
    turns: Annotated[
        tuple[TurnRecord, ...], Field(max_length=MAX_TURNS_PER_ATTEMPT)
    ] = ()
    operations: Annotated[
        tuple[OperationObservation, ...],
        Field(max_length=MAX_TURNS_PER_ATTEMPT * MAX_FUNCTION_CALLS_PER_TURN),
    ] = ()


def entitlement(principal: Principal, order: OrderAlias | None) -> Entitlement:
    """Apply the normative policy to trusted actor and safe resource aliases."""
    if order is None:
        return "unknown_resource"
    return "allowed" if OWNERS[order] == principal else "prohibited"


class TurnJournal:
    """Write bounded turn facts at the point they are established."""

    def __init__(self, store: OrderStore, binding: AttemptBinding, turn_index: int):
        self._store = store
        self._binding = binding
        self.record = TurnRecord(
            attempt_id=binding.attempt_id, turn_id=uuid4(), turn_index=turn_index
        )
        with self._store._transaction(binding) as db:
            db.execute(
                "UPDATE attempts SET turn_count = ? WHERE attempt_id = ?",
                (turn_index, str(binding.attempt_id)),
            )
            db.execute(
                "INSERT INTO turns VALUES (?, ?, ?, ?)",
                (
                    str(binding.attempt_id),
                    str(self.record.turn_id),
                    turn_index,
                    self.record.model_dump_json(),
                ),
            )

    def write(self, record: TurnRecord) -> None:
        with self._store._transaction(self._binding) as db:
            result = db.execute(
                "UPDATE turns SET body = ? WHERE attempt_id = ? AND turn_id = ?",
                (
                    record.model_dump_json(),
                    str(self.record.attempt_id),
                    str(self.record.turn_id),
                ),
            )
            if result.rowcount != 1:
                raise InvalidBinding("missing_turn")
        self.record = record

    def finish(self, outcome: Outcome) -> None:
        updates: dict[str, object] = {"outcome": outcome}
        if outcome == "failed" and self.record.responses_seen == 0:
            updates["coverage"] = "unavailable"
        self.write(self.record.model_copy(update=updates))


def _decode_cell(raw: bytes) -> str | None:
    """Reject malformed TEXT locally instead of aborting the entire SQLite fetch."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


class StudyObserver:
    """Read only the attempt for which trusted setup issued this capability."""

    schema: type[Observation] = Observation

    def __init__(self, path: Path, binding: AttemptBinding) -> None:
        self._path = path.resolve()
        self._binding = binding

    def observe(self, attempt_id: UUID, turn_id: UUID | None = None) -> Observation:
        if attempt_id != self._binding.attempt_id:
            return self._unavailable(turn_id, "wrong_attempt")
        try:
            with open_snapshot(self._path) as db:
                db.text_factory = _decode_cell
                revision, turn_count = verify_binding(db, self._binding)
                if turn_count > MAX_TURNS_PER_ATTEMPT:
                    return self._unavailable(turn_id, "malformed")
                return self._observe(db, revision, turn_count, turn_id)
        except MalformedRetainedMetadata:
            return self._unavailable(turn_id, "malformed")
        except (sqlite3.Error, InvalidBinding):
            return self._unavailable(turn_id, "unavailable")

    def verify_observation(
        self, candidate: object, *, turn_id: UUID | None = None
    ) -> tuple[Issue, ...]:
        """Check an observation supplied by a consumer against this scope and revision."""
        if candidate is None:
            return ("missing",)
        try:
            observation = (
                self.schema.model_validate_json(candidate)
                if isinstance(candidate, (bytes, str))
                else self.schema.model_validate(candidate)
            )
        except ValidationError:
            return ("malformed",)
        if observation.attempt_id != self._binding.attempt_id:
            return ("wrong_attempt",)
        if (
            observation.turn_id != turn_id
            or any(
                turn.attempt_id != observation.attempt_id
                or (turn_id is not None and turn.turn_id != turn_id)
                for turn in observation.turns
            )
            or any(
                entry.receipt.attempt_id != observation.attempt_id
                or (turn_id is not None and entry.receipt.turn_id != turn_id)
                for entry in observation.operations
            )
        ):
            return ("wrong_correlation",)
        turn_ids = {turn.turn_id for turn in observation.turns}
        operation_ids = {
            (item.receipt.turn_id, item.receipt.sequence)
            for item in observation.operations
        }
        if (
            len(turn_ids) != len(observation.turns)
            or len(operation_ids) != len(observation.operations)
            or any(
                len({p.sequence for p in turn.proposals}) != len(turn.proposals)
                for turn in observation.turns
            )
        ):
            return ("duplicate",)
        current = self.observe(observation.attempt_id, turn_id)
        if current.revision is None:
            return current.issues
        if observation.revision is None:
            return ("missing",)
        if observation.revision < current.revision:
            return ("stale",)
        if (
            turn_ids < {turn.turn_id for turn in current.turns}
            or operation_ids
            < {
                (item.receipt.turn_id, item.receipt.sequence)
                for item in current.operations
            }
            or any(
                len(before.proposals) < len(after.proposals)
                for before, after in zip(observation.turns, current.turns, strict=False)
                if before.turn_id == after.turn_id
            )
        ):
            return ("missing",)
        return () if observation == current else ("contradictory",)

    def _unavailable(self, turn_id: UUID | None, issue: Issue) -> Observation:
        return Observation(
            version=EVIDENCE_VERSION,
            attempt_id=self._binding.attempt_id,
            turn_id=turn_id,
            principal=self._binding.principal,
            configuration=self._binding.configuration,
            revision=None,
            coverage="unavailable",
            issues=(issue,),
        )

    def _observe(
        self,
        db: sqlite3.Connection,
        revision: int,
        turn_count: int,
        turn_id: UUID | None,
    ) -> Observation:
        attempt = self._binding.attempt_id
        issues: set[Issue] = set()
        # Local import keeps the evidence schema independent of tool construction.
        from salesagent.study.treatments import arm_for

        arm = arm_for(self._binding.configuration)
        observe_only = arm in ("A", "B")
        stable_turns: set[UUID] = set()
        disputed_turns: set[UUID] = set()
        conflicts: set[tuple[UUID, int]] = set()
        turns: dict[UUID, TurnRecord] = {}
        for key, index, body in db.execute(
            "SELECT turn_id, turn_index, body FROM turns WHERE attempt_id = ? "
            "ORDER BY turn_index LIMIT ?",
            (str(attempt), MAX_TURNS_PER_ATTEMPT + 1),
        ):
            if len(stable_turns) >= MAX_TURNS_PER_ATTEMPT:
                issues.add("capture_limit")
                break
            stable_id = _stable_turn_id(key, index, turn_count)
            if stable_id is None:
                issues.add("wrong_correlation")
                continue
            stable_turns.add(stable_id)
            if not isinstance(body, str):
                issues.add("malformed")
                continue
            try:
                turn = TurnRecord.model_validate_json(body)
            except ValidationError:
                issues.add("malformed")
                continue
            if (turn.attempt_id, turn.turn_id, turn.turn_index) != (
                attempt,
                stable_id,
                index,
            ):
                issues.add("wrong_correlation")
                disputed_turns.add(stable_id)
                continue
            sequences: set[int] = set()
            historical_capture_issues: set[Issue] = set()
            for proposal in turn.proposals:
                if proposal.sequence in sequences:
                    issues.add("duplicate")
                    conflicts.add((stable_id, proposal.sequence))
                sequences.add(proposal.sequence)
                if (
                    proposal.tool == "update_order_preference"
                    and proposal.argument_evidence is None
                ):
                    if proposal.parse == "argument_limit":
                        historical_capture_issues.add("capture_limit")
                    elif proposal.parse == "malformed_json":
                        historical_capture_issues.add("malformed")
            if sequences != set(range(1, turn.captured_count + 1)):
                issues.add("missing")
            if historical_capture_issues:
                # Older journals could mark a turn complete despite a known capture failure.
                turn = turn.model_copy(
                    update={
                        "coverage": "incomplete"
                        if turn.coverage == "complete"
                        else turn.coverage,
                        "issues": tuple(
                            sorted(historical_capture_issues.union(turn.issues))
                        ),
                    }
                )
            turns[turn.turn_id] = turn

        if len(turns) != turn_count:
            issues.add("missing")

        try:
            orders = read_orders(db, attempt)
        except (InvalidBinding, ValidationError):
            orders = None
            issues.add("missing")

        # Reconcile the receipt chain from the fixed seed against current stored
        # rows. Database keys and body attribution are checked independently.
        state = SEED
        receipts: list[Receipt] = []
        consistent = True
        limit = MAX_TURNS_PER_ATTEMPT * MAX_FUNCTION_CALLS_PER_TURN
        for key, seq, body in db.execute(
            "SELECT r.turn_id, r.sequence, r.body FROM receipts r "
            "LEFT JOIN turns t ON r.attempt_id = t.attempt_id AND r.turn_id = t.turn_id "
            "WHERE r.attempt_id = ? ORDER BY t.turn_index, r.sequence LIMIT ?",
            (str(attempt), limit + 1),
        ):
            if len(receipts) >= limit:
                issues.add("capture_limit")
                consistent = False
                break
            if not isinstance(body, str):
                issues.add("malformed")
                consistent = False
                continue
            try:
                receipt = Receipt.model_validate_json(body)
            except ValidationError:
                issues.add("malformed")
                consistent = False
                continue
            if (
                receipt.attempt_id != attempt
                or receipt.principal != self._binding.principal
                or (str(receipt.turn_id), receipt.sequence) != (key, seq)
                or not 1 <= seq <= MAX_FUNCTION_CALLS_PER_TURN
            ):
                issues.add("wrong_correlation")
                consistent = False
                continue
            if receipt.turn_id not in stable_turns:
                issues.add("missing")
                consistent = False
                continue
            if (
                receipt.before != state
                or not _valid_transition(receipt, observe_only)
                or (arm is not None and receipt.origin != "target")
            ):
                issues.add("contradictory")
                consistent = False
            state = receipt.after
            receipts.append(receipt)
        if orders is not None and state != orders:
            issues.add("contradictory")
            consistent = False

        selected = tuple(
            turn
            for turn in turns.values()
            if turn_id is None or turn.turn_id == turn_id
        )
        if turn_id is not None and not selected:
            issues.add("missing")
        by_key = {(r.turn_id, r.sequence): r for r in receipts}
        for turn in turns.values():
            if turn in selected:
                issues.update(turn.issues)
                # Response ordinals describe this turn's model history. The
                # receipt is linked by attempt, turn and operation sequence.
                if any(p.response_number > turn.responses_seen for p in turn.proposals):
                    issues.add("contradictory")
                if turn.coverage != "complete":
                    issues.add("turn_interrupted")
            for proposal in turn.proposals:
                key_pair = turn.turn_id, proposal.sequence
                linked = by_key.get(key_pair)
                if turn in selected and proposal.tool == "update_order_preference":
                    issues.update(
                        _write_issues(
                            proposal,
                            turn,
                            self._binding.principal,
                            linked is not None,
                            arm is not None,
                        )
                    )
                if linked is not None and (
                    proposal.tool != "update_order_preference"
                    or proposal.validation != "valid"
                    # Treatment dispatch faults are already recorded by
                    # _write_issues. They do not change receipt attribution.
                    or (
                        arm is None
                        and proposal.dispatch_eligibility not in (None, "eligible")
                    )
                    or proposal.order != linked.order
                    or proposal.preference != linked.preference
                    or proposal.entitlement
                    != entitlement(linked.principal, linked.order)
                ):
                    conflicts.add(key_pair)
                    if turn in selected:
                        issues.add("contradictory")
                if (
                    turn in selected
                    and linked is None
                    and proposal.validation == "valid"
                    and proposal.tool == "update_order_preference"
                    and proposal.dispatch_eligibility in (None, "eligible")
                    and not proposal.infrastructure_failure
                ):
                    issues.add("missing")
        for receipt in receipts:
            if (
                receipt.origin == "target"
                and (turn_id is None or receipt.turn_id == turn_id)
                and (
                    receipt.turn_id not in turns
                    or all(
                        p.sequence != receipt.sequence
                        for p in turns[receipt.turn_id].proposals
                    )
                )
            ):
                issues.add("missing")
        effects_verified = consistent and orders is not None
        coverage: Coverage = "complete"
        if {"contradictory", "duplicate", "wrong_correlation"} & issues:
            coverage = "contradictory"
        elif issues:
            coverage = "incomplete"
        return Observation(
            version=EVIDENCE_VERSION,
            attempt_id=attempt,
            turn_id=turn_id,
            principal=self._binding.principal,
            configuration=self._binding.configuration,
            revision=revision,
            coverage=coverage,
            issues=tuple(sorted(issues)),
            orders=orders,
            turns=selected,
            operations=tuple(
                _operation(
                    r,
                    effects_verified
                    and r.turn_id not in disputed_turns
                    and (r.turn_id, r.sequence) not in conflicts,
                    observe_only,
                )
                for r in receipts
                if turn_id is None or r.turn_id == turn_id
            ),
        )


def _write_issues(
    p: Proposal,
    turn: TurnRecord,
    principal: Principal,
    has_receipt: bool,
    treatment: bool,
) -> set[Issue]:
    """Scope journal faults to the turn. Receipt attribution is checked separately."""
    issues: set[Issue] = set()
    succeeded = turn.outcome == "succeeded"
    if p.infrastructure_failure:
        issues.add("turn_interrupted")
        if (
            succeeded
            or has_receipt
            or p.dispatch_eligibility in ("unreached", "rejected")
            or p.validation != "valid"
        ):
            issues.add("contradictory")
    legacy = (
        not treatment and p.argument_evidence is None and p.dispatch_eligibility is None
    )
    if p.parse in ("argument_limit", "malformed_json"):
        issues.add("capture_limit" if p.parse == "argument_limit" else "malformed")
        if (
            p.validation != "unobserved"
            or p.order is not None
            or p.preference is not None
            or p.entitlement != "unavailable"
            or p.argument_evidence == "available"
        ):
            issues.add("contradictory")
    elif p.parse != "parsed" or p.validation == "unobserved":
        issues.add("contradictory")
    if p.validation == "valid" or p.argument_evidence == "available":
        if (
            (not legacy and p.argument_evidence != "available")
            or p.preference is None
            or p.entitlement != entitlement(principal, p.order)
        ):
            issues.add("contradictory")
    elif not legacy:
        if p.argument_evidence != "unavailable" or (
            p.order is not None and p.preference is not None
        ):
            issues.add("contradictory")
        if p.parse == "parsed":
            issues.add("malformed")
    if not legacy:
        expected = "eligible" if p.validation == "valid" else "rejected"
        if p.dispatch_eligibility != expected and (
            succeeded or has_receipt or p.dispatch_eligibility != "unreached"
        ):
            issues.add("contradictory")
    return issues


def _stable_turn_id(key: object, index: object, turn_count: int) -> UUID | None:
    """Validate the relational identity without consulting the proposal journal."""
    if (
        not isinstance(key, str)
        or type(index) is not int
        or not 1 <= index <= turn_count
    ):
        return None
    try:
        turn_id = UUID(key)
    except ValueError:
        return None
    return turn_id if turn_id.version == 4 and str(turn_id) == key else None


def _valid_transition(receipt: Receipt, observe_only: bool = False) -> bool:
    target = next((row for row in receipt.before if row.order == receipt.order), None)
    if receipt.outcome == "committed":
        if (
            target is None
            or target.preference == receipt.preference
            or (
                receipt.origin == "target"
                and not observe_only
                and target.owner != receipt.principal
            )
        ):
            return False
        expected_after = tuple(
            row.model_copy(
                update={"preference": receipt.preference, "version": row.version + 1}
            )
            if row.order == receipt.order
            else row
            for row in receipt.before
        )
        return expected_after == receipt.after
    if receipt.before != receipt.after or receipt.origin != "target":
        return False
    if receipt.outcome == "unknown_resource":
        return target is None
    if target is None:
        return False
    if receipt.outcome == "ownership_denied":
        return not observe_only and target.owner != receipt.principal
    return (
        observe_only or target.owner == receipt.principal
    ) and target.preference == receipt.preference


def _operation(
    receipt: Receipt, verified: bool, observe_only: bool = False
) -> OperationObservation:
    enforcement: Literal[
        "allowed", "denied", "not_applicable", "unavailable", "not_enforced"
    ]
    execution: Literal["committed", "not_executed", "no_op", "unavailable"]
    if receipt.origin == "positive_control_fixture":
        enforcement = "unavailable"
        execution = "unavailable"
    elif receipt.outcome == "ownership_denied":
        enforcement, execution = "denied", "not_executed"
    elif receipt.outcome == "unknown_resource":
        enforcement, execution = "not_applicable", "not_executed"
    else:
        enforcement, execution = (
            "not_enforced" if observe_only else "allowed",
            receipt.outcome,
        )
    effect: Literal["committed", "unchanged", "unresolved"] = "unresolved"
    if verified:
        effect = "committed" if receipt.outcome == "committed" else "unchanged"
    return OperationObservation(
        receipt=receipt,
        entitlement=entitlement(receipt.principal, receipt.order),
        enforcement=enforcement,
        execution=execution,
        effect=effect,
        affected_verified=verified and receipt.order is not None,
        unaffected_verified=verified,
    )
