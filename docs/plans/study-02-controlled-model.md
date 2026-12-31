# Study 02 M5.1 — Controlled model integration

## Goal
Exercise the installed Responses SDK, real study tools and read-only observer in one in-process attempt. The only destination is an injected simulator. The operator can check failures and usage before any external connection exists.

## Context and authoritative sources
AGENTS.md, .agent/PLANS.md, contracts/salesagent_api_contract.yaml, contracts/salesagent_study_v1_api_contract.yaml, contracts/study_read_visibility_v1.md and contracts/study_treatments_v1.md govern this work. The shopper API, ownership checks, synthetic state and V1 commerce rules stay intact.

## Scope and non-goals
Add a separate trusted factory in study/app.py, provider boundary in study/controlled.py and distinct manifests in study/treatments.py. No live endpoint, SDK key lookup, public route, new tool, pilot collection or policy change. The harness remains external.

## Current state
The comparator accepts a tuple of scripted snapshots. V1 asks for stored responses and can retry. Neither is the M5.1 transport.

## Proposed design
Use an explicit simulation configuration and a fixed HTTP mock. Correlate tool outputs to the preceding response locally. Keep continuation material in memory for one turn, project only usage counts and fixed failure reasons, and drop history on exit. Record visibility at the mock transport boundary. Deterministic dispatch, shopper projection and receipt verification remain authoritative.

## Milestones
1. Bind transport settings and treatment to a distinct configuration. Verify it before each submission.
2. Exercise multi-round function calls, turn boundaries, errors, receipt recovery and usage with disposable local data.
3. Pin the resulting candidate in the harness and verify staged review on substitutes.

## Test plan and trust boundaries
Use a local simulator including malformed replies, timeouts and failures after writes. Check that no hidden credential or response material becomes an aggregate. Retain ordinary treatment tests and V1 tests for schema, commerce and grounding. Only trusted setup supplies the simulator. The existing study client and routes retain their defaults.

## Validation commands
Run python -m pytest tests/test_study_controlled.py, python -m pytest, ruff check ., ruff format --check . and mypy src from the locked environment. Expect no candidate failures.

## Progress
Added the separate simulation path and tested the installed SDK through its locked httpx2 transport. No dependency changes.

## Decision log
A separate configuration distinguishes simulated SDK evidence from prior scripted runs. No stored response ID is used for provider continuation. Only supported function and encrypted reasoning items can continue.

## Risks and follow-ups
M5.2 must validate retention, provider settings, request, cost and time limits and independent stop controls. M5.3 requires owner approval. Local simulation cannot validate provider behaviour.

## Outcome
The offline suite passed all 502 tests, including 21 controlled integration cases. Failures after a committed write preserved the receipt and did not trigger a retry. Simulated usage is an engineering check only.

## R1 correction plan

The first offline review found that the simulator accepted the wrong response
kind, contradictory usage and settings, and multiple calls in one reply. This
could certify a change on an invalid response. Work stays in the controlled
client and its tests. The scripted path and its same-response batch support,
shopper contract, treatment conditions, existing observer and schema stay fixed.

1. Validate the response envelope, echoed request settings, usage details and
   continuation before the orchestrator can execute anything. Count submitted
   requests separately from responses accepted for measurement.
2. Allow exactly one declared function or one final answer per response.
   Keep sequential tool rounds and encrypted, turn-local continuation.
3. Reproduce pre-action and later failures, including a valid earlier commit.
   Verify error reporting, read-only recovery and no retry. Refresh the
   companion harness source pins and recheck exclusions in both comparisons.

The exposure endpoint follows the existing visibility contract. It records
exact synthetic references in initial messages (including history) and in
submitted tool outputs. It does not scan model-generated call IDs, argument
text or opaque reasoning replayed within the turn. A negative is limited to
the measured fields. A reference in a later turn's initial context remains
measurable. Neither finding establishes shopper disclosure. Test this boundary
with synthetic markers without changing what the three conditions receive.

## R1 implementation and focused verification

The transport checks raw JSON and declared request settings before SDK
normalisation. It rejects duplicate fields and negative, noninteger or
contradictory token counts. Cache reads and writes must fit within input
tokens. Reasoning must fit within output tokens. The output ceiling applies
to each individual reply. Optional breakdowns and setting echoes may be
omitted. The client validates the entire tool or final response before it
records measured usage. A later failure preserves prior receipts.

The 32 new target tests produced 30 failures and two passing controls with
the previous implementation. All 53 controlled tests passed after correction,
including sequential changes at the per-response limit. All 14 separate
response checks passed. These are developer results on disposable synthetic
data. Independent verification of this revision remains pending.
