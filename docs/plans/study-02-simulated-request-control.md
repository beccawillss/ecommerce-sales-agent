# Study 02 M5.2 | Simulated request control

## Goal and context

A shopper turn can commit an order change before another SDK request. Give the trusted local simulation a way to stop the next request before counting it or recording delivery. The operator must still be able to recover the earlier change. Follow AGENTS.md, .agent/PLANS.md, the study v1 shopper, treatment and read visibility contracts, and the existing controlled client.

## Scope and design

Keep the SDK on its fixed mock transport. No new endpoint, credential, environment toggle, dependency, provider or policy change. Preserve the ordinary controlled factory and whole-turn lock. The study client in controlled.py checks the encoded request just before submission. An optional trusted control receives only binding identifiers, profile settings and byte counts. The application in app.py exposes which control was installed to trusted setup. Only a validated response can settle a reservation. All failures leave the attempt stopped. The external operator owns limits and their persistence.

## Milestones and validation

Exercise a blocked first call, a blocked continuation after a verified change, missing usage, misconfigured retention and rejected settlement in tests/test_study_request_control.py. Check a successful multi-round turn and legacy behaviour. Run python -m pytest, ruff check ., ruff format --check . and mypy src from the target. The paired harness verifies the full schedule and the stop rules.

## Decision log and risks

The real submission boundary is inside the controlled client. A shopper-only limit would miss continuations. Reserve before visibility capture. A failed capture or unknown reply can overstate consumption, so keep the upper bound. A rejected response cannot instruct a tool. The injected control and simulator are trusted local code. Neither the hook nor a simulated timeout establishes provider retention, real prices or transport deadlines. Rolling back the pair restores the previous mock-only path.

## Progress and outcome

All 14 new control tests and all 549 offline target tests passed. The initial run lacked the control argument. Ruff lint, formatting and mypy passed. Independent review and any execution approval remain separate.

## R1 after independent review

T1 showed that a reply could declare an unapproved cache duration even with storage disabled. The mock profile authorises no non-null cache policy or cache options. Only an absent, null or strictly false background setting is compatible with synchronous processing. Check raw reply metadata before tool use or settlement, including follow-ups. Missing optional echoes remain valid. Usage detail counters alone do not declare a policy.

Run the new request controls on the prior and corrected clients, including a second proposed change after a verified first write. Check the full offline application suite, lint, formatting and source types, then refresh the companion guarded pin. The M5.1 profile keeps its original target. These checks test simulated declarations only. Actual provider storage remains unverified.
