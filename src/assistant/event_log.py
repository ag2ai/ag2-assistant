"""The chat event log, whose large attachments may be stored once beside it.

A record with stored attachments has two extra keys: ``stored`` lists the content hashes,
each held at ``/media/<chat>/<hash>`` as base64 text, and ``ref`` is the event's reference.
Inside ``data``, ``{"__stored__": <hash>}`` stands where ``{"__bytes__": <base64>}`` would.
"""

import asyncio
import base64
import copy
import hashlib
import json
import logging
import re
import weakref
from collections.abc import Callable, Iterable
from dataclasses import dataclass, fields, is_dataclass
from typing import Any

from ag2.context import StreamId
from ag2.events import BaseEvent, BinaryInput, TextInput, UnknownEvent
from ag2.events._serialization import import_event_class, qualified_name, qualified_name_from_class
from ag2.knowledge import KnowledgeStore
from ag2.knowledge.constants import LOG_PREFIX
from ag2.knowledge.log import EventLogWriter

logger = logging.getLogger(__name__)

# An event-log segment file is ``{stream_id}.jsonl`` or ``{stream_id}.dropped-N.jsonl``.
DROPPED_SEGMENT_RE = re.compile(r"\.dropped-\d+$")

STORED = "__stored__"
# Attachments at least this large are stored beside the log; smaller ones stay inline.
STORE_FROM_BYTES = 64 * 1024
MISSING_MEDIA = "[Attachment not available: {media_type}]"
_BINARY_INPUT = qualified_name_from_class(BinaryInput)
_TEXT_INPUT = qualified_name_from_class(TextInput)


def event_ref(event: BaseEvent) -> str:
    """The event's identity: the hash of its complete content, attachments included."""
    pinned = event.__dict__.get("_ref")
    if pinned is not None and pinned[0]() is event:
        return pinned[1]
    payload = [qualified_name(event), event.to_dict()]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def pin_ref(event: BaseEvent, ref: str) -> None:
    """Fix the event's reference; a copy of the event does not inherit it."""
    event.__dict__["_ref"] = (weakref.ref(event), ref)


def media_root(stream_id: object) -> str:
    """Where a chat's attachments are stored; its log segments share one root."""
    base = DROPPED_SEGMENT_RE.sub("", str(stream_id))
    return f"/media/{hashlib.sha256(base.encode()).hexdigest()}/"


def _intact(encoded: str, digest: str) -> bool:
    try:
        return hashlib.sha256(base64.b64decode(encoded, validate=True)).hexdigest() == digest
    except ValueError:
        return False


def _restored(value: Any, stored: dict[str, str | None]) -> Any:
    """The record data with each stored marker replaced by its bytes, or a note if missing."""
    if isinstance(value, list):
        return [_restored(item, stored) for item in value]
    if not isinstance(value, dict):
        return value
    if value.get(STORED) in stored and len(value) == 1:
        return {"__bytes__": stored[value[STORED]] or ""}
    held = value.get("data")
    if (
        value.get("__event__") == _BINARY_INPUT
        and isinstance(held, dict)
        and held.get(STORED) in stored
        and stored[held[STORED]] is None
    ):
        note = MISSING_MEDIA.format(media_type=value.get("media_type", "unknown type"))
        return {"__event__": _TEXT_INPUT, "created_at": value.get("created_at"), "content": note}
    return {key: _restored(item, stored) for key, item in value.items()}


def _detached(value: Any, found: dict[str, bytes]) -> Any:
    """``value`` with each large attachment replaced by its marker and added to ``found``.

    Returns ``value`` itself when it holds none; the original is never changed."""
    if isinstance(value, bytes):
        if len(value) < STORE_FROM_BYTES:
            return value
        digest = hashlib.sha256(value).hexdigest()
        found[digest] = value
        return {STORED: digest}
    if isinstance(value, (list, tuple)):
        items = [_detached(item, found) for item in value]
        return items if any(a is not b for a, b in zip(items, value, strict=True)) else value
    if isinstance(value, dict):
        entries = {key: _detached(item, found) for key, item in value.items()}
        return entries if any(entries[key] is not value[key] for key in value) else value
    if isinstance(value, BaseEvent):
        names = [name for name in value.__dict__ if not name.startswith("_")]
    elif is_dataclass(value) and not isinstance(value, type):
        names = [field.name for field in fields(value)]
    else:
        return value
    changed = {
        name: held
        for name in names
        if (held := _detached(getattr(value, name), found)) is not getattr(value, name)
    }
    if not changed:
        return value
    duplicate = copy.copy(value)
    for name, held in changed.items():
        object.__setattr__(duplicate, name, held)
    return duplicate


def _keep_inline(event: BaseEvent) -> None:
    """Mark an event whose log record holds its attachments; a copy is not marked."""
    event.__dict__["_inline"] = weakref.ref(event)


def _kept_inline(event: BaseEvent) -> bool:
    marked = event.__dict__.get("_inline")
    return marked is not None and marked() is event


@dataclass
class _Held:
    """The record an event was loaded from, and where its attachments are stored."""

    event: weakref.ref[BaseEvent]
    record: dict[str, Any]
    store: KnowledgeStore
    root: str
    complete: bool


class StoredMediaLog(EventLogWriter):
    """Load event logs in either form. ``media=False`` leaves stored attachments empty.

    ``store_media`` says whether large attachments of new events are stored. An event already
    in a log is saved again in the form it has there."""

    def __init__(
        self,
        store: KnowledgeStore,
        *,
        media: bool = True,
        store_media: Callable[[], bool] = lambda: False,
    ) -> None:
        super().__init__(store)
        self._media = media
        self._store_media = store_media

    async def persist(self, stream_id: StreamId, events: Iterable[BaseEvent]) -> None:
        """Write the events as the stream's log, new stored attachments first."""
        root = media_root(stream_id)
        lines = [await self._line(event, root) for event in events]
        await self._store.write(f"{LOG_PREFIX}{stream_id}.jsonl", "\n".join(lines))

    async def _line(self, event: BaseEvent, root: str) -> str:
        record = self._held_record(event, root)
        if record is None and self._store_media() and not _kept_inline(event):
            record = await self._stored_record(event, root)
        if record is not None:
            return json.dumps(record)
        _keep_inline(event)
        return self._serialize_events([event])[0]

    async def _stored_record(self, event: BaseEvent, root: str) -> dict[str, Any] | None:
        """Store the event's large attachments; None when it has none or storing them fails."""
        found: dict[str, bytes] = {}
        detached = await asyncio.to_thread(_detached, event, found)
        if not found:
            return None
        try:
            for digest, data in found.items():
                if not await self._store.exists(root + digest):
                    encoded = await asyncio.to_thread(base64.b64encode, data)
                    await self._store.write(root + digest, encoded.decode("ascii"))
        except Exception as exc:
            logger.warning("Attachments stay in the chat log: %s", type(exc).__name__)
            return None
        ref = await asyncio.to_thread(event_ref, event)
        line = {
            "type": qualified_name(event),
            "data": detached.to_dict(),
            "stored": sorted(found),
            "ref": ref,
        }
        record = json.loads(json.dumps(line, default=str))
        pin_ref(event, ref)
        self._hold(event, record, root, complete=True)
        return record

    def _hold(self, event: BaseEvent, record: dict[str, Any], root: str, complete: bool) -> None:
        event.__dict__["_held"] = _Held(weakref.ref(event), record, self._store, root, complete)

    def _held_record(self, event: BaseEvent, root: str) -> dict[str, Any] | None:
        """The event's stored record, if it is valid here or all that is left of the event."""
        held = event.__dict__.get("_held")
        if held is None or held.event() is not event:
            return None  # a copy of the event does not inherit its record
        here = held.store is self._store and held.root == root
        return held.record if here or not held.complete else None

    async def _load_file(self, path: str) -> list[BaseEvent]:
        content = await self._store.read(path)
        if not content:
            return []
        root = media_root(path.removeprefix(LOG_PREFIX).removesuffix(".jsonl"))
        events: list[BaseEvent] = []
        for line in content.split("\n"):
            if line.strip():
                events.append(await self._event(json.loads(line), root))
        return events

    async def _event(self, record: dict[str, Any], root: str) -> BaseEvent:
        name, data = record["type"], record["data"]
        digests = record.get("stored")
        stored: dict[str, str | None] = {}
        if digests:
            stored = {digest: await self._fetch(root, digest) for digest in digests}
            data = _restored(data, stored)
        cls = import_event_class(name)
        event: BaseEvent
        try:
            event = cls.from_dict(data) if cls else UnknownEvent(type_name=name, data=data)
        except Exception:
            event = UnknownEvent(type_name=name, data=data)
        if digests:
            self._hold(event, record, root, complete=all(stored.values()))
        else:
            _keep_inline(event)
        if digests and record.get("ref"):
            pin_ref(event, record["ref"])
        return event

    async def _fetch(self, root: str, digest: str) -> str | None:
        """One stored attachment as base64, "" when not wanted, None when missing or damaged."""
        if not self._media:
            return ""
        try:
            encoded = await self._store.read(root + digest)
        except Exception as exc:
            logger.warning("A stored attachment could not be read: %s", type(exc).__name__)
            return None
        if encoded is not None and await asyncio.to_thread(_intact, encoded, digest):
            return encoded
        logger.warning(
            "A stored attachment is %s; the chat continues without it",
            "missing" if encoded is None else "damaged",
        )
        return None


async def delete_media(store: KnowledgeStore, stream_id: StreamId) -> bool:
    """Remove every attachment stored for a chat."""
    root = media_root(stream_id)
    entries = await store.list(root)
    for entry in entries:
        await store.delete(root + entry)
    return bool(entries)
