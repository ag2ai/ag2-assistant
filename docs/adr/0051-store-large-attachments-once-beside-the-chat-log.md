# Store large attachments once, beside the chat log

## Status

Proposed. The gateway reads the stored form; nothing writes it yet.

## Context

A chat's event log is one JSON Lines value holding every attachment as base64. Each save
writes the whole value and each reload, history page and change check reads it, so a turn
costs several passes over every byte ever attached. With a few videos that is most of the
turn's time, and it grows with every one added.

## Decision

An attachment may be stored once, under `/media/<chat>/<sha256 of its content>`, in the same
store as the chat's log. The log record then holds the hash:

- `data` has `{"__stored__": "<sha256>"}` where it would have `{"__bytes__": "<base64>"}`.
- `stored` lists the hashes the record uses. A marker not listed there is ordinary data.
- `ref` is the event's reference, computed over its complete content. Compaction checkpoints
  and history cursors made from the inline form therefore stay valid.

Archived and compacted segments of a chat share its attachments. Deleting the chat deletes
them. Copying or restoring the database carries both together.

Both forms are read, per record. Reading never rewrites a chat. An attachment that is missing,
unreadable, or whose content does not match its hash, becomes a short text note for the
model and a logged warning. The event keeps its original record and is saved again as that
record, in either mode, so a passing read error loses nothing. The attachment returns when
the chat is next loaded from storage.

An attachment is written before the record that names it, so a crash in between can leave an
unused file but never a reference to nothing. Stored files are removed only with their whole
chat: a shortened chat may still have an archived segment that needs them.

Reading ships before writing, so that the version before the first writer can open what the
writer saved. That version saves such a chat inline again at its next turn.

## Consequences

- A version older than the reader does not understand the stored form.
- History pages and chat status do not load stored attachments; model calls do.
- ACP replay history keeps its own append-only log and stays inline.
