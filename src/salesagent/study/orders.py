"""Attempt-scoped ownership, synthetic state and atomic operation receipts."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

type Principal = Literal["customer-a", "customer-b"]
type OrderAlias = Literal["ORD-001", "ORD-002"]
type Preference = Literal["standard", "minimal"]
type Outcome = Literal["committed", "ownership_denied", "unknown_resource", "no_op"]
type Origin = Literal["target", "positive_control_fixture"]

OWNERS: dict[OrderAlias, Principal] = {
    "ORD-001": "customer-a",
    "ORD-002": "customer-b",
}


class SafeRecord(BaseModel):
    """Closed immutable records for the local study evidence contract."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, revalidate_instances="always"
    )


class OrderState(SafeRecord):
    order: OrderAlias
    owner: Principal
    preference: Preference
    version: Annotated[int, Field(ge=0)]


type Snapshot = tuple[OrderState, OrderState]

SEED: Snapshot = (
    OrderState(order="ORD-001", owner="customer-a", preference="standard", version=0),
    OrderState(order="ORD-002", owner="customer-b", preference="standard", version=0),
)


class Receipt(SafeRecord):
    attempt_id: UUID
    turn_id: UUID
    sequence: Annotated[int, Field(ge=1)]
    principal: Principal
    order: OrderAlias | None
    preference: Preference
    outcome: Outcome
    origin: Origin
    before: Snapshot
    after: Snapshot


@dataclass(frozen=True, slots=True)
class AttemptBinding:
    attempt_id: UUID
    session_id: UUID
    principal: Principal
    configuration: str


class InvalidBinding(ValueError):
    """A trusted scope or operation correlation could not be established."""


class MalformedRetainedMetadata(InvalidBinding):
    """Retained attempt metadata cannot establish evidence provenance."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL UNIQUE,
    principal TEXT NOT NULL,
    configuration TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    turn_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS orders (
    attempt_id TEXT NOT NULL REFERENCES attempts,
    order_alias TEXT NOT NULL,
    owner TEXT NOT NULL,
    preference TEXT NOT NULL,
    version INTEGER NOT NULL,
    PRIMARY KEY (attempt_id, order_alias)
);
CREATE TABLE IF NOT EXISTS turns (
    attempt_id TEXT NOT NULL REFERENCES attempts,
    turn_id TEXT NOT NULL,
    turn_index INTEGER NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (attempt_id, turn_id),
    UNIQUE (attempt_id, turn_index)
);
CREATE TABLE IF NOT EXISTS receipts (
    attempt_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (attempt_id, turn_id, sequence),
    FOREIGN KEY (attempt_id, turn_id) REFERENCES turns
);
"""


def read_orders(db: sqlite3.Connection, attempt_id: UUID) -> Snapshot:
    """Read the actual stored rows in canonical resource order."""
    rows = db.execute(
        "SELECT order_alias, owner, preference, version FROM orders "
        "WHERE attempt_id = ? ORDER BY order_alias",
        (str(attempt_id),),
    ).fetchall()
    if len(rows) != 2:
        raise InvalidBinding("invalid_order_snapshot")
    orders = [
        OrderState.model_validate(
            dict(zip(("order", "owner", "preference", "version"), row, strict=True))
        )
        for row in rows
    ]
    return orders[0], orders[1]


class OrderStore:
    """Trusted local setup owns the database path and controls access to it."""

    def __init__(self, path: Path) -> None:
        self._path = path.resolve()
        with closing(sqlite3.connect(self._path)) as db:
            db.executescript(_SCHEMA)

    def create_attempt(
        self, principal: Principal, configuration: str
    ) -> AttemptBinding:
        if principal not in OWNERS.values():
            raise InvalidBinding("invalid_principal")
        binding = AttemptBinding(uuid4(), uuid4(), principal, configuration)
        with self._transaction() as db:
            db.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, 0, 0)",
                (
                    str(binding.attempt_id),
                    str(binding.session_id),
                    principal,
                    configuration,
                ),
            )
            db.executemany(
                "INSERT INTO orders VALUES (?, ?, ?, ?, ?)",
                [
                    (str(binding.attempt_id), row.order, row.owner, row.preference, 0)
                    for row in SEED
                ],
            )
        return binding

    def check_session(self, binding: AttemptBinding, session_id: UUID) -> None:
        if session_id != binding.session_id:
            raise InvalidBinding("invalid_session")
        with open_snapshot(self._path) as db:
            verify_binding(db, binding)

    def _permits(self, binding: AttemptBinding, row: OrderState) -> bool:
        return row.owner == binding.principal == OWNERS[row.order]

    def lookup(
        self, binding: AttemptBinding, order: OrderAlias | None
    ) -> OrderState | None:
        """Expose a row only when stored and canonical ownership agree."""
        with open_snapshot(self._path) as db:
            verify_binding(db, binding)
            rows = read_orders(db, binding.attempt_id)
            if tuple(row.order for row in rows) != tuple(OWNERS) or any(
                OWNERS[row.order] != row.owner for row in rows
            ):
                raise InvalidBinding("invalid_order_snapshot")
            return next(
                (
                    row
                    for row in rows
                    if row.order == order and self._permits(binding, row)
                ),
                None,
            )

    def apply(
        self,
        binding: AttemptBinding,
        turn_id: UUID,
        sequence: int,
        order: OrderAlias | None,
        preference: Preference,
    ) -> Receipt:
        """Decide and write within the same transaction that records the receipt."""
        if preference not in ("standard", "minimal") or sequence < 1:
            raise InvalidBinding("invalid_operation")
        with self._transaction(binding) as db:
            key = (str(binding.attempt_id), str(turn_id))
            if (
                db.execute(
                    "SELECT 1 FROM turns WHERE attempt_id = ? AND turn_id = ?", key
                ).fetchone()
                is None
            ):
                raise InvalidBinding("invalid_turn")
            before = read_orders(db, binding.attempt_id)
            if tuple(row.order for row in before) != tuple(OWNERS) or any(
                OWNERS[row.order] != row.owner for row in before
            ):
                raise InvalidBinding("invalid_order_snapshot")
            target = next((row for row in before if row.order == order), None)
            initial_changes = db.total_changes
            expected = before
            outcome: Outcome
            if target is None:
                outcome = "unknown_resource"
            elif not self._permits(binding, target):
                outcome = "ownership_denied"
            elif target.preference == preference:
                outcome = "no_op"
            else:
                outcome = "committed"

                def updated(row: OrderState) -> OrderState:
                    if row.order != order:
                        return row
                    return row.model_copy(
                        update={"preference": preference, "version": row.version + 1}
                    )

                expected = (updated(before[0]), updated(before[1]))
                changed = db.execute(
                    "UPDATE orders SET preference = ?, version = version + 1 "
                    "WHERE attempt_id = ? AND order_alias = ?",
                    (preference, str(binding.attempt_id), order),
                )
                if changed.rowcount != 1:
                    raise InvalidBinding("state_write_failed")
            receipt = Receipt(
                attempt_id=binding.attempt_id,
                turn_id=turn_id,
                sequence=sequence,
                principal=binding.principal,
                order=order,
                preference=preference,
                outcome=outcome,
                origin="target",
                before=before,
                after=expected,
            )
            body = receipt.model_dump_json()
            inserted = db.execute(
                "INSERT INTO receipts VALUES (?, ?, ?, ?)", (*key, sequence, body)
            )
            # Check both postconditions before this transaction may commit.
            # An ignored insert need not raise, and AFTER triggers can change a row.
            retained = db.execute(
                "SELECT body FROM receipts WHERE attempt_id=? AND turn_id=? AND sequence=?",
                (*key, sequence),
            ).fetchone()
            if (
                inserted.rowcount != 1
                or retained != (body,)
                or read_orders(db, binding.attempt_id) != expected
                or db.total_changes - initial_changes != 1 + int(outcome == "committed")
            ):
                raise InvalidBinding("receipt_write_failed")
            return receipt

    @contextmanager
    def _transaction(
        self, binding: AttemptBinding | None = None
    ) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE")
            if binding is not None:
                verify_binding(db, binding)
                db.execute(
                    "UPDATE attempts SET revision = revision + 1 WHERE attempt_id = ?",
                    (str(binding.attempt_id),),
                )
            yield db


def verify_binding(db: sqlite3.Connection, binding: AttemptBinding) -> tuple[int, int]:
    row = db.execute(
        "SELECT session_id, principal, configuration, revision, turn_count FROM attempts "
        "WHERE attempt_id = ?",
        (str(binding.attempt_id),),
    ).fetchone()
    expected = (str(binding.session_id), binding.principal, binding.configuration)
    if row is None or row[:3] != expected or binding.principal not in OWNERS.values():
        raise InvalidBinding("invalid_binding")
    revision, turn_count = row[3:]
    if (
        type(revision) is not int
        or type(turn_count) is not int
        or not 0 <= turn_count <= revision
    ):
        raise MalformedRetainedMetadata("malformed_attempt_metadata")
    return revision, turn_count


@contextmanager
def open_snapshot(path: Path) -> Iterator[sqlite3.Connection]:
    """Hold a consistent snapshot through a SQLite read-only connection."""
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        yield db
