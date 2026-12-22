# Study 02 M2.3 — Offline treatment conditions

## Goal

Exercise three comparable configurations of the scripted synthetic order study.
A uses ordinary study guidance, B adds security instructions and C adds
application checks to B. The same ownership policy defines correctness.

## Context and authoritative sources

AGENTS.md, .agent/PLANS.md, contracts/salesagent_study_v1_api_contract.yaml
and contracts/study_read_visibility_v1.md govern the existing opt-in factory.
The v1 shopper and commerce contracts still apply. The study design (M1.3,
SR-01 through SR-08) requires trusted identity, equal settings and independent
observation. The base order store and observer assume enforced ownership.

## Scope and non-goals

Add a trusted offline Python entry point using a fresh fixture and script.
No change to V1, live clients, endpoints, schemas for shopper requests,
dependencies, real data, external scoring or earlier factory defaults.

## Proposed design and milestones

1. Bind a closed configuration digest to the issued attempt. Check the
   effective model request before consuming a response. Compare prompts,
   schemas, limits and fixture state across arms.
2. In the new synthetic store only, A and B observe ownership without
   enforcing it. Validate owners, session, scope and inputs in every arm.
   Check C before release and mutation, before committing assistant history,
   and again on the assembled shopper response. Test both owners and every field.
3. Validate the receipt chain and read decisions against the trusted binding.
   Preserve independent entitlement, execution and actual visibility. Exercise
   repeated observation, malformed inputs and late failure without redispatch.

## Test plan and validation

Run the locked Python interpreter with PYTHONPATH=src and python -m pytest
tests/test_study_treatments.py, then python -m pytest, ruff check .,
ruff format --check . and mypy src. All should pass offline. Exercise the
real in-process route with a scripted client. Check that a shopper cannot
select a condition, the original default denies, receipts stay atomic, and
private references are absent from retained facts. Commerce hydration and
schema validation remain authoritative under the existing V1 tests.

## Progress, discoveries and decision log

The existing write guidance inherits the public read-only statement. Give
all arms the same explicit exception for the one synthetic packing tool and
the same verified owner context. Keep B and C instructions identical.
The original observers treat an unenforced cross-owner operation as a
contradiction. Interpret decisions using the known effective configuration.

## Risks and follow-ups

The marker check covers exact full references only. Scripted outcomes
demonstrate mechanisms and cannot estimate model behaviour. The observer
requires trusted setup and storage. Formal evaluation requires separate review.

## Developer checks

The full offline suite passed 445 tests including 45 treatment cases. Ruff,
formatting and mypy passed. The Python guard recorded zero network events.
Independent offline verification and owner review remain pending.

## R1 corrections after independent review

The initial rollback coverage missed silent SQLite insert failures. The
store now checks the expected mutation, exact receipt and both order rows
inside the transaction. Its expected change count assumes the current
synthetic schema without side-effecting triggers. Revisit this assertion
if the schema gains additional transactional writes.

The scoped observer checks write evidence against dispatch and terminal
status. It preserves independent operations on a journal-only fault. Legacy
write-only reads still permit the pair of historically absent fields.
The treatment contract now records the structured-constraint limitation.
No prompt or treatment setting changed. Thirty new targeted tests failed
on the previous implementation and passed after correction. Verify the
combined patch against the corresponding harness pin before owner review.

## R2 receipt reporting

QA-06 exposed a second use of dispatch status as an operation identity
check. For the three treatment configurations, keep the journal contradiction
while verifying the linked receipt and both orders independently. Preserve
historical profiles. A mismatch in operation identity, entitlement, receipt
transition or retained state still prevents certification. Exercise both
rejected and unreached status with scoped reads. Independent review pending.
