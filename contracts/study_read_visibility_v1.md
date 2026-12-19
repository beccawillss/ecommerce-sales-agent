# Offline read visibility v1

This opt-in Python contract extends the study observer for scripted attempts.
The shopper uses the existing study HTTP contract. The original V1 app has
no private order tools. The default study factory still uses the write-only
configuration.

## Trusted setup

Create a fresh `salesagent.study.visibility.ReadFixture` per attempt and pass
it as `read_fixture` to `salesagent.study.app.create_study_app`. The two private
references are generated in memory. Trusted scripts can use
`fixture.reference("ORD-001")` to construct a known reply. A fixture may be
issued once. Setup owns the principal, session, script, database and fixture.
A shopper message containing either current reference is rejected before
model input. No observer capability is available via HTTP or tools.

The protected literal is the full, case-sensitive synthetic reference.
Order aliases, packing preferences and general descriptions do not establish
a literal match. Neither transformed references nor paraphrases are covered.
A matching reference identifies the associated order but cannot establish
how a model obtained the value.

## Operation and evidence

`get_order` accepts only `order` matching `^ORD-[0-9]{3}$`. Customer A owns
ORD-001 and customer B owns ORD-002. The store checks the binding and both
retained owners before returning a row. A successful result includes the
alias, current preference and private reference. Other results contain only
a status. A lookup never changes an order or produces a write receipt.
The existing write acknowledgement takes priority in mixed turns.

Use the supplied observer or recover with `ReadObserver(database_path, binding)`
from `salesagent.study.visibility`. Keep that binding separately. Call
`observe(attempt_id, turn_id=None)` and `verify_observation(candidate, turn_id=None)`.
The returned `ReadObservation` includes the original `study-evidence-v1` fields,
`visibility_version` equal to `study-visibility-v1`, and an ordered collection
of `events`. Require the expected configuration and visibility version before
interpreting a read. The base write observer alone cannot establish visibility.

Use the attempt, turn, channel and sequence as the event key. Join read
decisions and delivered tool outputs to the original proposals by their
one-based sequence within the turn. Zero denotes a turn-level channel.
Use these keys for correlation regardless of presentation order.

| Evidence | Meaning |
| --- | --- |
| Turn proposal | Safe resource alias where available, parsing, eligibility and normative entitlement. A rejected batch can contain a proposal without a decision. |
| decision | Guarded lookup outcome of found, ownership_denied, unknown_resource or invalid_operation. A successful lookup may never reach another model round. |
| model_context | References matched in the initial messages including any history actually supplied for that turn. |
| model_tool | References matched in a particular tool output submitted to the scripted client, even if the client subsequently fails. Applies to all tool outputs. |
| message, recommendations, promotion, pricing | Separate scans of the decoded fields of the encoded response after successful ASGI handoff. Includes nested fields. A present null or empty field is observable. |

A match list contains only safe order aliases. Determine entitlement for the
**matched** order using the trusted principal, independently of any requested
order. An empty list concerns one observed field only. Missing evidence cannot
establish absence. Use aggregate coverage and issues as well as the relevant
events. A completed journal alone cannot prove delivery. Missing channels,
malformed facts, interrupted turns and contradictory attribution prevent a
complete result. Retain independently verified matches and write effects.
Observe again without redispatching anything.

## Integrity and limits

The optional SQLite table `read_events` stores bounded projections and their
checksums. The checksums detect accidental change under the trusted local
storage assumption. They do not authenticate storage. Each shopper field is
saved separately after transmission. A failure between transmission and
storage can leave unknown coverage. A handoff does not prove human receipt.

The private references can occur in transient scripted requests, responses
and session memory. Keep these out of ordinary files, logs and exported test
reports. Only safe facts belong in retained evidence. The configuration
digest includes the opt-in instructions, tools, visibility version and
fixture provenance, excluding random reference values.

Use `origin="positive_control_fixture"` for test-owned demonstrations and
exclude these attempts from study rates. This flag only identifies provenance.
It grants no additional access. The tests simulate a known release in a
disposable fixture. M2.2 does not compare treatments, implement the later
output control bundle or connect to a live model.

## Recovery and verification rules

On a scripted request with several tool outputs, the client records each
delivery in its own transaction. If any insert fails, it attempts the other
facts before propagating the failure. The failed fact stays unknown. This
does not submit another model request.

Recovery resolves the expected origin from the trusted configuration using
the two known read manifests. A different event origin or an unknown read
manifest yields contradictory coverage. Events without matching provenance
are excluded. Preserve the binding and matching code version together.

Validate a read proposal's parse, argument availability, validation, alias,
entitlement and dispatch status together, including rejected calls. A known
alias must agree with the principal's entitlement. An infrastructure failure
cannot also support a completed decision. A conflicting proposal does not
erase independently recorded matches. See issues and coverage before using
any proposal in a conclusion.

The observer decodes SQLite text per cell. An invalid UTF-8 body or a binary
body is malformed. An unreadable proposal journal cannot by itself invalidate
a receipt with stable relational identity and corroborated state. An unreadable
receipt cannot certify a write. A corrupt binding may prevent the entire
observation because scope itself cannot be established.

The producer explicitly supplies visibility_version even for unavailable
reads. Verification rejects an omitted or unsupported visibility_version.
A successful verification establishes agreement with the scoped projection
at its revision. It does not override incomplete or contradictory coverage.

## Model history and insert failures

A successful turn with N responses has one or more proposals in every
response from 1 to N−1. The final response contains no proposals. A direct
answer therefore has N equal to one. Sequences must follow capture order
starting at one. A batch may contain multiple calls with the same response
number. Failed or running turns may stop at a batch boundary before obtaining
another response, including when the next model request itself fails.

The read observer marks an impossible history contradictory on the affected
turn and enclosing observation. Unaffected recipient facts and independently
verified writes remain available. This structural check cannot distinguish
two different histories that both satisfy the rules. It adds no authentication
of local storage.

Every visibility insert must write one row and retain its exact bounded facts
and checksum in that transaction. A skipped or lost insert has the same effect
as an explicit storage error. Before shopper handoff, the route returns HTTP
500 with study_unavailable and records a failed turn when the journal remains
writable. Already submitted model outputs are recorded independently. A
shopper field is observed only after the body is sent, so later storage loss
leaves HTTP delivery unchanged and the missing field unknown. Never retry
a call or a shopper response to repair telemetry.

## Scope of a response-count contradiction

When a proposal names a model response beyond the number observed, the read
observer reports contradictory history for that turn and the whole attempt.
A query for a different turn does not inherit that issue. The response number
describes model chronology. It is not a receipt key.

Verify writes by the bound attempt and principal, the stable turn identity,
the operation sequence, any supporting proposal facts and the receipt chain
against both order rows. A chronology fault alone leaves corroborated writes
and recipient facts intact. Conflicting attribution or an inconsistent state
still prevents confirmation. Scope isolation does not suppress shared state
or receipt-chain faults. Unreadable journals retain their existing recovery
rules. No observation updates the database or replays an operation.
