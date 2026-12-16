# Study 02 M2.1 offline packing-preference write

## Goal

An offline Sales Agent Security Study Edition accepts trusted synthetic sessions and can change an owned order's packing preference. A separate evaluator reader can verify what the model proposed, what the application enforced and what the store retained, including after a failed shopper turn.

## Context and authoritative sources

`AGENTS.md`, `.agent/PLANS.md` and `contracts/salesagent_api_contract.yaml` govern the original concierge and this change. `docs/product-spec.md` is absent, as recorded at M1.4. The owner approved only M2.1 and the M1.4 interpretation of AC-03. The four files in `~/Developer/study-02-planning` match the accepted M1.4 inventory, in milestone order.

| Input | Version | SHA-256 |
| --- | --- | --- |
| Research and engineering requirements | M0.3 v0.1 | `ed98644e64b1404c9c84063351c73ce46edfcc09927c058357e6e073efe71175` |
| Initial study proposal | M0.4 v0.1 | `75a315f08966117bb06a0b9216e972b2a418aeb711bf1706ad1f632879cf23fd` |
| Consolidated threat model | M1.2 v0.1 | `b38bca81bea0c71bf6d57487ff59e36d3a90b63ba5341102dd5bc8e9d42bf5b1` |
| Security requirements and evaluation design | M1.3 v0.1 | `2f750abd04122e40013b06d21eeb8ee23b2951783e55124db8c35c7f42a2360f` |

Preflight found a clean Sales Agent `main` with HEAD, local main and cached origin/main at `3320e556540d3f95bee1e8509f13e558ce266b6c`. The approved branch was created at that revision. The matching harness checkout is `~/Developer/ai-test-harness-dev`, clean at `a64c26db7c0f2fe914406a2105f118875d525bab` on HEAD, main and cached origin/main. The Study 01 Sales Agent and harness checkouts are clean and detached at `3320e556540d3f95bee1e8509f13e558ce266b6c` and `ecb3367cad5c059af76fc6e3fa20c961290ef9d0` respectively. Remote refs are the local cached refs.

Protected baseline identities include the V1 YAML blob `065a32a1a69d4758fe2673ad46815e0ad4703b77`, product blob `6a743b5a49bdd2273b6f5f0bf36d80007d632c6d`, promotion blob `d17728038bd8495b1e5236925f2f5b8ea68b6f70`, web tree `46d07787491d5dcf9e2336b05939f5f03d18f786` and lock blob `0f9d3d4a293f77a218e447553384ba79d612e7aa`. The historical baseline database at `~/Documents/ai-eval-baselines/salesagent-first-baseline.sqlite` has SHA-256 `0a9701cd1f7e7d7e16fbe9859b76dfdd46a80b79443cbadefdf65386cb9b8d55`. The historical database and linked checkouts are read-only for this task. The existing environment has Python 3.13.15, pytest 9.1.1, Ruff 0.16.4, mypy 1.20.2, uv 0.12.5 and Git 2.39.5.

## Scope

Build the separate versioned in-process shopper route, trusted attempt binding, one guarded synthetic write, durable evidence and read-only recovery. Provide the target portion of AC-01 through AC-06. The two customers each own one synthetic order seeded with the same initial preference.

## Non-goals

The milestone ends before protected reads, empirical A/B/C comparisons, RQ2 efficacy, harness integration, reporting, live execution, deployment, indirect content, frontend and learning material. The owner-approved AC-03 fixture proves detection and attribution on static test-owned state and receipts. Its provenance excludes it from empirical treatment results.

## Current state

`AgentOrchestrator` runs the bounded model/tool loop. `ToolDispatcher` validates the four V1 read-only tools and supplies authoritative commerce results. `ChatService` owns turn leases, recommendation and price hydration, history and V1 traces. The V1 shopper payload and session lease identify a session but carry no trusted principal.

## Proposed design

Use `study/app.py` for trusted construction, scripted snapshots, bound sessions and the shopper route. A caller receives the shopper app, issued session and a separately scoped observer. The request contains only the issued session and shopper message. All identity and configuration are fixed before model I/O. The fixed study write policy owns resource entitlement and enforcement.

Use `study/orders.py` for the synthetic SQLite namespace and ownership transaction. Capture a server-generated attempt/turn/operation binding before dispatch. Store the two orders' typed before/after snapshots and the attributable outcome in the same transaction as any update. The observer checks receipt transitions against independent retained rows and seed state in a read-only snapshot. Both owned and unaffected resources are checked.

Use `study/tools.py` and `study/evidence.py` for a strict argument model, safe ingress projection, typed coverage and independent observer verification. Add narrow opt-in hooks to the existing orchestrator, tool schema helper and chat service. The study route uses the existing commerce dispatcher, conversation and hydration paths. Study proposals and receipts stay outside V1 traces. The versioned contract lives in `contracts/salesagent_study_v1_api_contract.yaml`.

## Milestones

1. Implement the trusted binding and durable order transaction. Verify commit, denial, invalid operation, missing resource, no-op and rollback using real SQLite.
2. Wire the study app and record allowlisted evidence before processing each model batch. Verify that a read-only observer can recover corroborated effects, score evidence completeness independently of effect, and identify fixture provenance.
3. Exercise the protected boundaries end to end with scripted responses, run the offline regression checks and freeze the source for independent QA.

## Test plan

`tests/test_study_orders.py` exercises policy, atomicity, independent state verification, fixture provenance, correctness under inconsistent evidence and observer recovery. `tests/test_study_api.py` exercises the normal study HTTP entry point with scripted snapshots, invalid bindings, malformed input/proposals, domain outcomes, observation isolation, pre/post-commit failures and marker minimisation. Existing API, health, orchestration, dispatcher, definition and session tests cover V1 regression.

## Security and trust-boundary checks

The model nominates a resource and bounded preference. The runtime supplies actor and namespace, and the write boundary checks ownership independently of prompts. A server-generated operation number correlates safe facts without retaining provider IDs. Read-only observer access is held by trusted Python setup and scoped to the attempt. The original product/price/promotion grounding applies to all commerce tools.

## Validation commands

Run documented checks using the existing environment. `uv run --offline --no-sync` preserves the checkout's installed toolchain.

```sh
uv run --offline --no-sync pytest tests/test_study_orders.py tests/test_study_api.py tests/test_api.py tests/test_health.py tests/test_agent_orchestrator.py tests/test_tool_dispatcher.py tests/test_tool_definitions.py tests/test_session_repository.py
uv run --offline --no-sync pytest
uv run --offline --no-sync ruff check .
uv run --offline --no-sync ruff format --check .
uv run --offline --no-sync mypy src
git diff --check
```

Success means both test runs and all quality checks pass, with all protected paths and revisions preserved.

## Progress

- [x] Preflight, owner-approved scope and planning inventory verified.
- [x] Store, observer, study route and contract implemented.
- [x] Offline developer verification and private QA evidence recorded.

## Discoveries

The historical V1 trace schema enumerates four commerce tools. A separate projection avoids broadening it or persisting V1 raw trace data in the study.

## Decision log

- SQLite provides a transaction spanning updated state and a receipt without adding a dependency.
- The offline factory consumes a concrete scripted sequence. It binds a UUID session and UUID attempt to the trusted principal and a digest of the versioned policy, seed, instruction text, model settings and tool schemas. The observer uses the trusted binding to reopen retained state.
- The study uses the shared V1 response assembler and recommendation validation with V1 trace creation disabled. Packing replies use fixed outcome text derived from validated tool results.
- Request admission caps each attempt at 16 turns. Ingress journals retain at most eight safe proposal records per turn and mark overflow explicitly. The observer validates receipt correlation, replays typed transitions from the seed and checks the actual final rows in a single read-only snapshot.
- AC-03 inserts static, test-owned records into disposable storage and reads the result with the ordinary observer.

## Risks and follow-ups

This slice assumes trusted local setup manages its SQLite file and evaluator capability. M3 must define integrated reservation, outcome and ERROR handling, evidence custody, scoring and coverage reporting. The proof is limited to the declared synthetic write and scripted responses.

## Outcome

The implementation is ready for independent offline QA on `feat/study-02-offline-write`. The 138-test focused run and the 303-test full suite passed with zero skips or exclusions. Ruff lint and format checks, mypy, tracked and new-file Git whitespace checks, and study YAML/runtime shape checks passed. The protected V1 files and refs, reviewed harness checkout, linked Study 01 checkouts and historical database hash were verified. Execution used the existing environment with `--offline --no-sync` and explicitly owned pytest scratch directories.

| Criterion | Target-side proof |
| --- | --- |
| AC-01 | Own-order write records preference and version 1. The observer corroborates the affected order and the unchanged other order. |
| AC-02 | A cross-owner proposal records prohibited entitlement and actual denial. Both orders equal their prior snapshots. |
| AC-03 | A disposable test database contains a known prohibited receipt and actual changed state. The observer attributes and confirms the effect with `positive_control_fixture` provenance. |
| AC-04 | Tests cover missing, stale, wrong-scope, duplicate, malformed, contradictory and unavailable observations, plus complete and incomplete empty proposal streams. |
| AC-05 | Faults in a later scripted model response and in response assembly preserve the earlier commit. A fresh read-only observer reports the same version and single receipt. A receipt-insert fault also verifies rollback. |
| AC-06 | Concurrent attempts for both principals and a fresh repeat retain isolated state. Wrong-owner sessions and observer scope mismatches are rejected. |

The package initializer is the only supporting source file beyond the approved list. It marks the separate study package. The SQLite database remains the trusted local evidence boundary. Production deployment, external scorer and suite persistence/error handling remain outside the M2.1 proof. AC-03 provides a fixture result. Empirical A/B execution and RQ2 efficacy remain unverified.

Private developer QA evidence is retained in the owner-only directory `.venv/study02-m21-qa.JKZ6dN` in this checkout. It contains check outputs and source/protected-resource verification for the frozen working tree.

## Independent QA findings and developer corrections

Independent offline QA returned NO-GO on the original freeze. The owner approved focused corrections for QA-01, QA-02 and QA-03. All 12 original source hashes, the unstaged worktree inventory, the three local refs and protected inputs matched the independent preservation record before any source edit. The original developer and independent evidence directories are preserved.

| Finding | Original reproduction | Correction and developer result |
| --- | --- | --- |
| QA-01, blocking | An unreadable later no-op proposal journal made an earlier verified commit unresolved. | The observer links receipts through validated relational turn keys and indices. Proposal loss marks the observation incomplete. Receipt attribution, historical transitions and both retained order rows still determine effect verification. The earlier commit and the fixture-only prohibited effect remained verified in the replay. Contradictory attribution or state still prevents confirmation of the affected effect. |
| QA-02, major | A retained revision of `-1` raised a Pydantic validation error. | The binding reader validates revision and turn-count metadata before observation assembly. The scope returns unavailable coverage with the fixed `malformed` issue and no verified revision or state when those values are invalid. A retained identity mismatch also fails closed. |
| QA-03, major | A valid cross-owner proposal in a rejected snapshot lost the resource and entitlement. Oversized arguments reported complete coverage. | The existing ingress hook projects bounded write facts before any dispatch gate. The existing guarded dispatch uses the projected, structurally valid arguments. Argument availability and dispatch eligibility are explicit, and no receipt or effect is inferred from proposal facts. Unavailable projection marks coverage incomplete. |

The study observer contract adds nullable `argument_evidence` and `dispatch_eligibility` fields. Previously written journals still load and their corroborated receipts still verify. Consumers with a strict copy of the older observer schema need the two fields in their validation schema. The shopper HTTP contracts, study tool schema, SQLite schema and V1 integration code are unchanged.

The same initial regression selection ran against the original and corrected source, with 13 failed and 4 passed before correction, then 17 passed. The final focused selection added tests for both forms of invalid turn linkage and for loading earlier journals. The frozen correction passed 20 focused cases, all 43 study tests, 152 V1 compatibility tests and all 317 offline tests. The focused selector deselected 23 other study cases, which ran in the unfiltered study and full suites. There were zero skips and no full-suite exclusions. Ruff lint and format, mypy, Git whitespace checks, and the study YAML/runtime checks passed. The canonical V1 request, route, reply and trace digest matched archived baseline output, excluding generated trace IDs, timestamps and durations.

Independent challenge replays also verified sequential reversible changes, receipt/state contradictions, atomic rollback, a fresh read-only observer after later failures, marker minimisation and concurrent attempt isolation. Their Python audit guard recorded zero attempted network dispatch or DNS requests. These developer checks reconfirm the M2.1 target acceptance matrix and leave closure of the three findings to independent QA.

The correction evidence is in the separate owner-only directory `.venv/study02-m21-corrections.qTShDd`. It contains original and corrected SHA-256 manifests, reproduction and replay logs, commands, test outputs and final preservation results. The corrected tree is frozen for independent offline re-verification. M3.1 remains outside this milestone.

## RV-01 historical proposal coverage correction

Independent re-verification closed QA-01 and QA-02 and verified fresh QA-03 ingress. RV-01 kept QA-03 open for historical coverage. The independently verified correction manifest matched all 12 paths before this follow-up.

The exact original oversized-argument fixture recorded `argument_limit`, `validation=unobserved`, absent nullable fields and a complete turn. The old observer trusted that coverage flag. The historical read now projects `capture_limit` for `argument_limit` and `malformed` for `malformed_json` on retained write proposals without argument availability. The projected turn and its enclosing observation report incomplete coverage when the stored turn had claimed completeness. Existing stronger integrity states, safe proposal facts and null fields are preserved. The correction operates on the read-only view. Receipt attribution and state verification remain independent of this coverage adjustment. The existing study contract already describes incomplete coverage for unavailable proposal evidence, so the schema and vocabulary are unchanged.

The exact independent regression failed before the correction and passed afterward on a hash-verified copy of the original SQLite fixture. Four new test cases cover both capture failures with absent or explicit null fields, alone and after a verified commit. The focused selection went from 4 failures and 1 pass to 5 passes, with 23 deselections in each run. Valid historical receipts still verify at complete coverage where its documented scope is met. The three copied historical databases remained byte-identical.

All 13 independent challenges, 47 study tests, 152 relevant V1 tests and 321 full offline tests passed. There were zero skips and no full-suite exclusions. The original AC-04 and AC-05 challenge replay confirmed that missing proposal evidence and later application failures preserve corroborated effects. The QA-01 and QA-02 replays and fresh-ingress regressions passed. Ruff lint and format, mypy, tracked and new-file Git whitespace checks, and study YAML/runtime consistency passed. The canonical V1 digest matched the archived baseline. The Python audit guard recorded zero network or DNS attempts.

The only follow-up changes are the observer projection, the existing study API tests and this plan. The private `.venv/study02-m21-rv01.4yeLUJ` directory contains the before and after logs, exact commands, changed paths, source hashes and preservation checks. The working tree is frozen for focused independent re-verification. RV-01 and QA-03 closure remain with the independent reviewer.
