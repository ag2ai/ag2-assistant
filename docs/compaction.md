# Conversation compaction

Assistant checks the estimated full input before every conversation model call,
including calls after tools. The per-profile **History compaction threshold** in Advanced Settings
defaults to 50,000 estimated tokens and applies to the next Turn. It includes the
assembled instructions, memory, resolved tool schemas, response schema, Skill text,
and conversational events. Non-text inputs use AG2's modality estimates. This is
an input estimate, not an exact provider tokenizer; choose a budget that leaves
room for the model's response. Assistant does not infer model limits from names.
Compaction remains enabled when passive Profile memory is disabled.

One coordinator runs compaction through public AG2 extension points.
KnowledgePlugin registers the custom strategy and storage; the resolved model
client checks each request, and outer Turn middleware materializes its result
after successful completion. AG2's independent automatic trigger is disabled.
Profile aggregation runs against the original Turn history before materialization.

When an input exceeds the budget, Assistant first reuses exact loaded Skill text
and replaces large text tool results with bounded excerpts. The
read_compaction_source tool reads pages of the archived original, scoped to the
current Chat. Images and other binary outputs remain intact. The latest user
request remains intact.
Mixed image/text results keep their media and structured data while their large
text portions become excerpts.

Archived outputs reuse their bounded projection before the next budget check,
within a Turn and after a restart. The source archive is written once per result.
Excerpt-only reductions do not emit history-compaction notifications; lifecycle
events describe checkpoint creation and failures in preparing the context.
The UI also filters legacy zero-call CheckpointCompact completion notices during replay.

If that is insufficient, a replayable old prefix becomes a versioned checkpoint:
goal, constraints, decisions, completed work, artifacts, pending work, unknown
external action outcomes, next action, needed Skills and resource references.
Decisions, completed work and artifacts carry validated source-event references.
The current request accompanies summary input, so corrections can update the
task state. An earlier free-text summary remains source context and is adopted
into the structured checkpoint on the next successful compaction.

Full instructions for needed Skills are carried verbatim in the model projection,
separately from the checkpoint. The checkpoint never replaces their procedures.
Older reads of those instructions become references to the current full text.
Inactive Skill bodies can leave model context; resource references allow selective
reloading. On a subsequent Turn, retained instructions are read through the
currently held runtime, respecting Enable/Disable and profile Suppression. A
checkpoint cannot make an unavailable Skill available.

The initial retention policy reserves half the remaining input budget for growth.
The checkpoint is limited to one quarter of the remaining budget and the configured
summary limit (2,000 estimated tokens by default); the recent tail
uses the other quarter, capped at 60 conversational events and snapped to AG2's
replay boundaries. The latest request is retained even when its earlier tool rounds
are summarized. If causal dependencies or protected content cannot fit, Assistant
reports an error before calling the provider rather than silently dropping events.

Summary input is processed in bounded fragments with a separate client from the
current Turn's resolved model. It receives no tools and cannot recursively enter
the budget wrapper. It reuses archived tool excerpts and includes each exact
protocol event once, with references to its contained calls/results. Source media
and current-request attachments use native AG2 inputs, counted in the same budget;
their base64 and opaque encrypted provider reasoning are excluded from source text.
Schema, size, Skill identifiers, resource references and
evidence references are checked locally. Unknown Skills, resources and references
are dropped from the checkpoint with a counted warning; the items citing them stay. Limits can be configured under memory
in the profile's config.yaml:

~~~yaml
memory:
  compact_max_tokens: 50000
  compact_max_calls: 8
  compact_timeout_s: 60
  compact_summary_max_tokens: 2000
~~~

The call limit and timeout apply to one compaction attempt. A malformed or
oversized answer, or one that calls tools, is asked for again once with the reason, if
the call limit and input budget leave room. A second unusable answer in a row, provider
failure, timeout, cancellation and exhausted call budgets fail the attempt while
retaining source history. CompactionStarted, CompactionCompleted,
CompactionFailed and UsageEvent(kind="compaction") report lifecycle and cost;
the model-call count remains accurate when a provider omits usage.
A compaction also has to finish within `llm.call_timeout_s`, all its calls together.
Deadline failures report the configured timeout explicitly and stop the Turn
without entering the provider's automatic retry loop.

Source snapshots and the versioned candidate are saved before writing the active
checkpoint pointer. During a Turn only the model projection is shortened; raw
stream history remains intact. On successful completion the checkpoint and recent
tail become current history. Gateway persistence on failure and cancellation is
unchanged. After a restart, a current log that predates materialization is
reconciled with the committed source snapshot before using the checkpoint.

Checkpoints live in the chat store (`chats.db`) beside the chat log, for every
chat agent a profile builds (ACP agents keep their own streams). Installs that wrote them to `profile.db` are adopted once at
startup: each chat's newer checkpoint, its source log and its archived sources are
copied into the chat store, nothing is deleted from `profile.db`, and
`.migrations/compaction-checkpoint-store` records the run (and any chat that could not
be adopted). Transient storage errors retry for up to three starts. A chat listed as
failed keeps its chat-store checkpoint; if that checkpoint is stale, the turn retires it
(below) instead of failing. Each failure is logged as `Compaction checkpoint migration
skipped a chat: stream=...`, so search the runtime log for that line to find them.

A checkpoint whose boundary and summary are both absent from the chat's history is
stale: the turn ignores it and its `active.json` is renamed `retired-<revision>.json`.
The data stays on disk.

The event archive retains original messages, tool results and Cards for complete
UI replay. Chat deletion removes both archive segments and checkpoint data.
Checkpoints are isolated by Chat, including Chats sharing one Profile Agent.
Recovery restores saved context; it does not restart an unfinished execution or
automatically repeat external actions with unknown outcomes.
