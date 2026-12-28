# Store large attachments once, beside the chat log

## Status

Proposed. Writing is behind `gateway.store_attachments_once`, off by default.

## Context

A chat's event log is one JSON Lines value holding every attachment as base64. Each save
writes the whole value and each reload, history page and change check reads it, so a turn
costs several passes over every byte ever attached. With a few videos that is most of the
turn's time, and it grows with every one added.

## Decision

An attachment may be stored once, under `/media/<chat>/<sha256 of its content>`, in the same
store as the chat's log. The log record then holds the hash:

- `data` has `{"__stored__": "<sha256>"}` where it would have `{"__bytes__": "<base64>"}`.
- `stored` lists the hashes the record uses. A marker not listed there is ordinary data. User
  data that looks like a marker is escaped in such a record, as AG2 escapes its own markers.
- `ref` is the event's reference, computed over its complete content. Compaction checkpoints
  and history cursors made from the inline form therefore stay valid.

Archived and compacted segments of a chat share its attachments. Deleting the chat deletes
them. Copying or restoring the database carries both together.

Both forms are read, per record. An event loaded from the stored form is saved in it again,
and one loaded inline stays inline, so nothing is converted and no database grows from conversion.

An attachment that is missing, unreadable, or whose content does not match its hash, becomes
a short text note for the model and a logged warning. The event is still saved again as its
original record, so a passing read error loses nothing. The attachment returns when the chat
is next loaded from storage.

The note carries the hash of what it replaced, so a copy of the event saved in the meantime
gets its marker back. Such a record has no `ref`; it is computed, and saved, once every
attachment it lists can be read again. Until then the event is referenced by its content with
each attachment given by its hash, and history shows an event without a note if it has both.

A checkpoint keeps the current request, notes included. Before each model call, notes in it
whose attachments can be read again are replaced by them. Within a turn, one that is still
missing is read again at most every 30 seconds, and once more when the turn's compacted
history is written. The warning is logged on the turn's first try only.

An attachment is written before the record that names it, so a crash in between can leave an
unused file but never a reference to nothing. Stored files are removed only with their whole
chat: a shortened chat may still have an archived segment that needs them.

With `gateway.store_attachments_once` on, attachments of 64 KB or more in new events are
stored. If storing one fails, or the event's own data has a `__stored__` key, the event is
saved inline. A stored file found damaged is written again when a new event has its content.
Turning the setting off affects only later events. Existing inline attachments are not
converted: SQLite does not return freed space without a `VACUUM`, so converting would about
double an affected database file.

Reading ships before writing, so that the version before the first writer can open what the
writer saved. That version keeps stored attachments stored and saves new ones inline.

## Consequences

- A version older than the reader does not understand the stored form.
- History pages and chat status do not load stored attachments; model calls do.
- A chat that already holds large inline attachments keeps paying for those.
- ACP replay history keeps its own append-only log and stays inline.
