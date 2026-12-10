# Transient room context over ACP

An ACP client may attach bounded room reference material after the original user
request. The first request block carries `_meta["ag2/task"]` with `task_id`, `room_id`,
`access_tier`, `source_message_id`, and optional independently known `agent_id`.
A later text block carries `_meta["ag2/room_context"] = {binding, context}`.
The examples in `tests/fixtures/room-context-*.json` describe the proposed v1 packet.
The optional `room` card accepts `name`, `topic`, and `category`; `category` is a
string of at most 256 Unicode code points. Other unknown room fields are rejected.

The native ACP listener removes all marked blocks before creating the ordinary user
request. It checks exact binding consistency, known agent identity, policy-compatible
message selection, expiry, JSON-safe timestamps, valid Unicode, section limits and
serialized UTF-8 size (32 KiB context, 8 KiB binding). The independent metadata
must use string IDs and an `owner`, `team`, or `guest` tier. Only the source
message ID may be `null`; omit `agent_id` when it is unknown. Unknown
versions/fields and malformed packets become an unavailable notice while the
real request survives.
The request may be non-text: ACP-mappable attachments and resource references retain
AG2's normal semantics. A prompt with no usable request after stripping marked data
causes no model turn. The binding is a consistency check, not authorization; the client
and authoritative producer must enforce policy.

A typed, process-local prepared value carries accepted data to the model client adapter.
The reference is untrusted model input for this turn, revalidated at the assistant's
model-call boundary after asynchronous assembly and, when enabled, again after the
budget guard.
The adapter uses the public `ModelConfig.create()` seam for the compacting constructor
model; AG2 1.4.0 does not expose a public post-assembly seam that also sees the
resolved invocation client and its options. For other model selections, the adapter
wraps the client returned by `Agent._prepare_turn` without replacing native resolution.
An expired packet becomes an unavailable notice while the original question survives.
Revalidation checks the held packet's binding and expiry; it does not query live
policy or membership, or erase information already seen in an earlier attempt.
On a marked turn, OpenAI Responses requests use `store=false` for both the user
request and any checkpoint calls. OpenAI Responses and Chat Completions SDK retries
are disabled on that turn so assistant retries can revalidate the reference.
Marked Gemini calls disable automatic continuations. For marked OpenAI and Gemini
calls, Assistant-owned HTTP clients check expiry before sending and do not follow
redirects; configure the final provider URL. If expiry blocks a send, the adapter
resubmits only the ordinary request and unavailable notice. Caller-supplied HTTP
clients keep their settings and their own transport behavior; a client configured
to follow redirects receives no packet. The assistant does not control retries
in external clients or infrastructure.

Anthropic, Vertex AI, and Ollama receive the ordinary request and an unavailable
notice, not the packet. Their native clients can continue a turn, await credential
refresh, or follow redirects outside the assistant's check. Vertex's native
credential and mTLS transport stays intact. Turns without a new room-context
marker keep their existing provider settings, even in a Chat excluded from
passive learning. `store=false` is not a guarantee of zero provider retention.
The reference never becomes a persisted ModelRequest, task instruction, or global
memory instruction. Compaction budgets it alongside protected inputs but does not
include it in checkpoint sources, summaries, or the latest saved request.

When the selected Text model is an outbound ACP agent (local or remote), it receives
only the ordinary request, not the room context or an unavailable notice. AG2 1.4.0
sends new `ModelRequest` events as retained ACP prompts and counts them even when the
peer session is reused. There is no transient prompt path in that client, so room data
is not delivered over it. The local Chat still carries the passive-learning exclusion.
Checkpoint compaction already can shorten the request history that the outbound
client counts by position on a reused peer session. Filtering room context does
not change that pre-existing behavior.

The model is instructed to use the briefing first and answer without extra room
reads when it suffices. Available MCP tools may supply specific missing or fresh
facts and requested actions under the same agent's current room permissions. Missing,
expired or denied context must not trigger automatic bulk history replacement,
identity switching or a visibility bypass. These are model instructions, not a
deterministic tool gate; the authoritative server still enforces each read or action.

A content-free nonconversational event marks a context-enabled conversation. Passive
profile aggregation skips that entire conversation, including model/tool output and
later turns that may derive from room reference data. Existing compaction retains
the marker as telemetry, and ACP storage projects it onto the Gateway's durable Event
log, including when a previously marked ACP session resumes. Gateway also checks the
owned ACP log if the marker is absent from the Chat's current log. Replacing
ACP replay history atomically preserves the marker. Closing a marked ACP session
removes its replay history but retains the Chat association and content-free marker
so aggregation can find it even during the handoff to the Chat Event log. The closed
session cannot be loaded again, and deleting the Chat removes the marker. An already-deleted legacy log cannot establish
exclusion, and the marker does not undo earlier learning. Ordinary unmarked
conversations keep their profile behavior. The exclusion is session-wide because
later turns may reuse a room-derived answer even without a new packet.
A separate clean, unmarked session can still contribute to passive profile learning;
the marker neither erases the identity's existing profile nor disables learning in
its other sessions. Explicit memory tools continue to obey the assistant's existing
permission and owner instructions.

The ACP client must use separate context-aware sessions when the effective room,
agent, membership, tier, visibility, policy revision or availability changes. This
feature does not establish strict isolation of all historical profile/session memory.
It also does not activate server-side room onboarding, add independent history reads,
or produce a greeting on joining. Validation uses in-process ACP and scripted models;
live producer delivery remains a separate integration prerequisite.
