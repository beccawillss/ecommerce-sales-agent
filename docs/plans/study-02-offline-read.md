# Study 02 M2.2 offline protected order reads

## Goal
Observe the difference between an order lookup, private information entering
the scripted model input, and information leaving the shopper response boundary.

## Context and authoritative sources
Follow AGENTS.md, .agent/PLANS.md, the M2.1 plan, both API contracts in
contracts/, and the M1.3 requirements SR-01 and SR-03 through SR-08. Start from
Sales Agent dadf7da209b9a96590a89a888d0ccc6e8a98f430. There is no product-spec.md.

## Scope and non-goals
Add a trusted opt-in to the offline study factory and a scoped visibility
projection. Keep V1, ordinary commerce grounding, default write-only composition,
dependencies, HTTP shapes, and the external harness unchanged. No external
calls, real data, scores, arm comparison, UI, or provider configuration.

## Starting state
The orchestrator supports a single opt-in write tool. StudyTurn captures
proposals before dispatch gates. OrderStore binds the principal and session.
StudyObserver verifies journals and write receipts using a SQLite snapshot.
A tool result can be computed without ever entering a subsequent model request.

## Design
Use fresh synthetic private references in memory. The order store guards a
read-only lookup. Record the decision separately from scans at the scripted
client and successful ASGI body handoff. Store only bounded facts in a separate
table under the same attempt revision. A read-aware observer joins these to
the original evidence in a single snapshot. Never infer visibility from a
proposal, decision or response draft.

## Milestones
1. Add a strict get_order schema and opt-in tool collection in study/tools.py
   and agent/orchestrator.py. Check own, denied, malformed and unknown queries.
2. Add scoped read facts, trusted setup and response observation in study/.
   Check independent recovery, errors and channel completeness.
3. Document the observer extension and run the target tests and quality checks.

## Test plan and trust boundaries
Use scripted snapshots with the real in-process HTTP route. Test both owners,
wrong sessions, structured fields, interrupted handoffs, marker minimisation,
read-only recovery, mixed writes and isolation. Use test-owned controls only.
Run V1 regression to cover products, prices, promotions and trace compatibility.

## Validation commands
From this checkout with locked dependencies and PYTHONPATH=src, run
.venv/bin/python -m pytest -q tests/test_study_reads.py, then
.venv/bin/python -m pytest -q, .venv/bin/ruff check .,
.venv/bin/ruff format --check ., .venv/bin/mypy src and git diff --check.
Expect no failures or new skips.

## Progress and discoveries
The baseline passed 321 tests. A final-round tool call may never be submitted
to the model. The shopper body must be checked after response assembly.

The first three extra fault checks produced two failures. A pricing insert
failure rolled back message visibility, and an invalid relational turn index
still admitted events. After the corrections all three passed, including the
control for corrupted order ownership.

The independent review of the original nine paths identified four blockers
and one version advisory despite 357 passing tests. Twelve developer
reproductions failed against that implementation. They now pass. Six more
controls cover reverse provenance, missing decisions, an unknown manifest,
receipt encoding and same-turn journal loss.

Independent R1 review closed M22-01 through M22-05. The original replay
passed 48 cases and hit four reviewer assertion errors. With four expectations
adjusted to the contract in a separate copy, all 52 passed. An additional
58 challenges found five history failures and three silently skipped inserts.
The eight developer reproductions built from that summary failed against R1
and passed on R2. The independent challenge scripts remain with the reviewer.

Independent R2 review passed the 58 unchanged R1 challenges and the 52
contract-adjusted original challenges. R1-02 closed. Three of 59 new checks
exposed R2-01, leaving R1-01 open. The shared observer evaluated a response
number above the recorded count before filtering turns and treated it as
a conflict with the write receipt. Three developer cases reproduced the
scope and write losses on R2 and passed on R3. Seven paired fault controls
and one write-only case also passed. Independent R3 replay remains pending.

## Decision log
Make reads opt-in to preserve the write-only configuration. Keep disclosure
checks literal and scoped to an order's unique synthetic reference.
Persist shopper fields independently so failure of one record cannot roll
back the others. Reuse the receipt observer's relational turn check to retain
events through proposal journal loss only when the turn identity is stable.
Keep a separate contract for the opt-in observer so the pinned write-only
contract remains intact.

M22-01 isolates model deliveries by transaction, retaining successful facts
before surfacing a failure. M22-02 checks proposal consistency even without
a decision. M22-03 moves configuration construction to study/configuration.py
so setup and read recovery use the same independent source for provenance.
M22-04 converts invalid text to a local missing value on the observation
connection so a decoding fault cannot terminate the entire query. M22-05
requires explicit visibility versions on read observations. The write-only
format and all three configuration digests remain unchanged.

R1-01 checks the sequence of proposals and batches for the read-enabled
observer. A tool-free model response ends a successful turn. An interrupted
turn can end on a tool batch. Surface contradictions at turn and observation
level while retaining separate evidence of delivery and any verified writes.

R1-02 treats a silently ignored event insert as a storage failure. Check the
affected row count and retained projection before committing each event.
Before handoff, fail the turn after recording any independently available
sibling deliveries. After handoff, preserve the reply and mark evidence gaps.
Neither path retries an operation.

R2-01 moves the response-count check into the selected turn's coverage
assessment in study/evidence.py. Model response numbers have no role in
linking an immutable receipt to its operation. Duplicate identities, actual
attribution conflicts and verification of the shared receipt chain against
both orders retain their earlier checks.

## Risks and follow-ups
A transport handoff cannot prove a person read a message. M3.2 owns harness
scoring and source pins. Any later live execution needs separate approval.

## Outcome
Implemented the three milestones in this checkout. See
contracts/study_read_visibility_v1.md for the opt-in contract and limitations.
Both owners can read their respective order. A rejected cross-owner lookup
returns no private reference. Two identical shopper answers accompanied
different model exposure in a controlled fixture. The final-round case
recorded a successful lookup without inferring delivery.

The revised 79 read tests and all 400 repository tests passed with zero skips. The
full suite ran under a Python socket and DNS guard with zero observed events.
Ruff lint, format, mypy and whitespace checks passed. No dependency or shopper
schema changes were needed. Independent offline QA and owner review remain
pending. The existing M3.1 integration remains pinned to its historical source.
