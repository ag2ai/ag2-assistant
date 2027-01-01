"""The chat event log, whose large attachments may be stored once beside it.

A record with stored attachments has two extra keys: ``stored`` lists the content hashes,
each held at ``/media/<chat>/<hash>`` as base64 text, and ``ref`` is the event's reference.
Inside ``data``, ``{"__stored__": <hash>}`` stands where ``{"__bytes__": <base64>}`` would.
A missing attachment loads as a note that carries its hash, and is saved as the marker again.
User data that looks like a marker is escaped the way AG2 escapes its own.
"""

import asyncio
import base64
import copy
import hashlib
import json
import logging
import re
import time
import weakref
from collections.abc import Callable, Iterable
from dataclasses import dataclass, fields, is_dataclass
from typing import Any

from ag2.context import StreamId
from ag2.events import BaseEvent, BinaryInput, TextInput, UnknownEvent
from ag2.events._serialization import (
    _DICT_MARKER,
    import_event_class,
    qualified_name,
    qualified_name_from_class,
)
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
# The ``TextInput`` metadata key holding, as JSON text, the part a note stands for.
REPLACED_PART = "assistant.replaced_part"
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_MISSING_BYTES = "[Attachment not available: stored as {digest}]"
_MISSING_BYTES_RE = re.compile(rb"\[Attachment not available: stored as ([0-9a-f]{64})\]")
_MISSING_BYTES_LENGTH = len(base64.b64encode(_MISSING_BYTES.format(digest="0" * 64).encode()))
# How every base64 bytes note starts: the text before the hash, in whole groups of three bytes.
_NOTED_BYTES_START = base64.b64encode(_MISSING_BYTES.split("{")[0].encode()[:36]).decode()
_BINARY_INPUT = qualified_name_from_class(BinaryInput)
_TEXT_INPUT = qualified_name_from_class(TextInput)


def event_ref(event: BaseEvent) -> str:
    """The event's identity: the hash of its complete content, attachments included.

    An event with a missing attachment has its ``_partial_ref`` instead."""
    pinned = event.__dict__.get("_ref")
    if pinned is not None and pinned[0]() is event:
        return pinned[1]
    payload = json.dumps([qualified_name(event), event.to_dict()], sort_keys=True, default=str)
    if REPLACED_PART in payload or _NOTED_BYTES_START in payload:
        record = _record(event, [])
        if "stored" in record:
            return _partial_ref(record)
    return hashlib.sha256(payload.encode()).hexdigest()


def _partial_ref(record: dict[str, Any]) -> str:
    """The hash of a record's content with every attachment given by its own hash."""
    payload = [record["type"], _hashed(record["data"])]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _hashed(value: Any) -> Any:
    """Serialized data with all inline bytes replaced by the marker of their hash."""
    if isinstance(value, list):
        return [_hashed(item) for item in value]
    if not isinstance(value, dict):
        return value
    if len(value) == 1 and isinstance(encoded := value.get("__bytes__"), str):
        return {STORED: hashlib.sha256(base64.b64decode(encoded)).hexdigest()}
    if isinstance(escaped := value.get(_DICT_MARKER), dict):
        # The keys of an escaped dict are data, so only its values are read.
        return {_DICT_MARKER: {key: _hashed(item) for key, item in escaped.items()}}
    return {key: _hashed(item) for key, item in value.items()}


def _shows_note(event: BaseEvent) -> bool:
    """Whether a loaded event has a note where its record has an attachment."""
    held = event.__dict__.get("_held")
    if held is None or held.event() is not event or held.complete:
        return False
    return "stored" in _record(event, [])


def unique_events(events: Iterable[BaseEvent]) -> list[BaseEvent]:
    """Each event once, oldest first; one with a note never replaces another."""
    referenced = [(event_ref(event), event) for event in events]
    complete: dict[str, str] = {}
    for ref, event in referenced:
        held = event.__dict__.get("_held")
        if held is not None and held.event() is event:
            partial = _partial_ref(held.record)
            if partial != ref:
                complete[partial] = ref
    unique: dict[str, BaseEvent] = {}
    for ref, event in referenced:
        key = complete.get(ref, ref)
        if key not in unique or (key == ref and not _shows_note(event)):
            unique[key] = event
    return sorted(unique.values(), key=lambda event: event.created_at)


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


def _marked(value: Any, stored: dict[str, str | None]) -> str | None:
    """The listed hash a marker names, or None if ``value`` is not a marker."""
    if not isinstance(value, dict) or len(value) != 1:
        return None
    digest = value.get(STORED)
    return digest if isinstance(digest, str) and digest in stored else None


def _restored(value: Any, stored: dict[str, str | None]) -> Any:
    """The record data with each stored marker replaced by its bytes, or a note if missing."""
    if isinstance(value, list):
        return [_restored(item, stored) for item in value]
    if not isinstance(value, dict):
        return value
    if (digest := _marked(value, stored)) is not None:
        encoded = stored[digest]
        if encoded is None:
            note = _MISSING_BYTES.format(digest=digest).encode()
            encoded = base64.b64encode(note).decode()
        return {"__bytes__": encoded}
    if isinstance(escaped := value.get(_DICT_MARKER), dict):
        # The keys of an escaped dict are data, so only its values are read.
        return {_DICT_MARKER: {key: _restored(item, stored) for key, item in escaped.items()}}
    if value.get("__event__") == _BINARY_INPUT:
        digest = _marked(value.get("data"), stored)
        if digest is not None and stored[digest] is None:
            return {
                "__event__": _TEXT_INPUT,
                "created_at": value.get("created_at"),
                "content": MISSING_MEDIA.format(media_type=value.get("media_type", "unknown type")),
                "metadata": {REPLACED_PART: json.dumps(value)},
            }
    return {key: _restored(item, stored) for key, item in value.items()}


def _detached(value: Any, found: list[tuple[str, bytes]]) -> Any:
    """``value`` with each large attachment replaced by its marker and added to ``found``.

    Returns ``value`` itself when it holds none; the original is never changed."""
    if isinstance(value, bytes):
        if len(value) < STORE_FROM_BYTES:
            return value
        digest = hashlib.sha256(value).hexdigest()
        found.append((digest, value))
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


def _noted_digest(encoded: Any) -> str | None:
    """The hash named by base64 note bytes, or None for any other value."""
    if not isinstance(encoded, str) or len(encoded) != _MISSING_BYTES_LENGTH:
        return None
    try:
        match = _MISSING_BYTES_RE.fullmatch(base64.b64decode(encoded, validate=True))
    except ValueError:
        return None
    return match[1].decode() if match else None


def _replaced_part(note: dict[str, Any]) -> dict[str, Any] | None:
    """The attachment part a serialized ``TextInput`` note stands for, if it is one."""
    metadata = note.get("metadata")
    replaced = metadata.get(REPLACED_PART) if isinstance(metadata, dict) else None
    if not isinstance(replaced, str):
        return None
    try:
        part = json.loads(replaced)
    except ValueError:
        return None
    match part:
        case {"__event__": name, "data": {"__stored__": str(digest), **rest}} if not rest:
            if not _DIGEST_RE.fullmatch(digest):
                return None
            media_type = part.get("media_type", "unknown type")
            text = MISSING_MEDIA.format(media_type=media_type)
            if name == _BINARY_INPUT and note.get("content") == text:
                return part
    return None


def _turned_back(value: Any, digests: set[str], marked: list[Any], escape: bool = False) -> Any:
    """Serialized data with notes turned back, collecting their hashes and any marked dicts.

    With ``escape``, dicts that would read as markers are escaped."""
    if isinstance(value, list):
        return [_turned_back(item, digests, marked, escape) for item in value]
    if not isinstance(value, dict):
        return value
    if STORED in value:
        marked.append(value)
    if len(value) == 1:
        if (digest := _noted_digest(value.get("__bytes__"))) is not None:
            digests.add(digest)
            return {STORED: digest}
        escaped = value if escape and STORED in value else value.get(_DICT_MARKER)
        if isinstance(escaped, dict):
            # The keys of an escaped dict are data, so only its values are read.
            entries = {k: _turned_back(v, digests, marked, escape) for k, v in escaped.items()}
            return {_DICT_MARKER: entries}
    if value.get("__event__") == _TEXT_INPUT and (part := _replaced_part(value)) is not None:
        digests.add(part["data"][STORED])
        return part
    return {key: _turned_back(item, digests, marked, escape) for key, item in value.items()}


def _record(event: BaseEvent, marked: list[Any], *, escape: bool = True) -> dict[str, Any]:
    """A new record of the event; ``stored`` lists the attachments its notes stood for.

    ``escape`` protects user data that looks like a marker, if the record lists any hash."""
    digests: set[str] = set()
    root = {"__event__": qualified_name(event), **event.to_dict()}
    data = _turned_back(root, digests, marked)
    if escape and digests and marked:
        data = _turned_back(root, digests, [], escape=True)
    record = {"type": data.pop("__event__"), "data": data}
    if digests:
        record["stored"] = sorted(digests)
    return record


def _build(name: str, data: Any, stored: dict[str, str | None]) -> BaseEvent:
    """The event a record describes, with ``stored`` filling its markers."""
    if stored:
        data = _restored({"__event__": name, **data}, stored)
        name = data.pop("__event__")
    cls = import_event_class(name)
    try:
        return cls.from_dict(data) if cls else UnknownEvent(type_name=name, data=data)
    except Exception:
        return UnknownEvent(type_name=name, data=data)


@dataclass
class _Held:
    """An event's stored record, and where its attachments are stored.

    ``complete`` is False when only the record still has all of the event."""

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
        await self.write(stream_id, await self.text(stream_id, events))

    async def text(self, stream_id: StreamId, events: Iterable[BaseEvent]) -> str:
        """The log text of the events, whose new large attachments are stored first."""
        root = media_root(stream_id)
        return "\n".join([await self._line(event, root) for event in events])

    async def write(self, stream_id: StreamId, text: str) -> None:
        """Replace the stream's log with ``text``."""
        await self._store.write(f"{LOG_PREFIX}{stream_id}.jsonl", text)

    async def _line(self, event: BaseEvent, root: str) -> str:
        record = self._held_record(event, root)
        if record is None and self._store_media() and not _kept_inline(event):
            record = await self._stored_record(event, root)
        if record is None:
            record = _record(event, [])
            if "stored" not in record:
                _keep_inline(event)
        return json.dumps(record, default=str)

    async def _stored_record(self, event: BaseEvent, root: str) -> dict[str, Any] | None:
        """Store the event's large attachments; None if it has none, cannot be marked, or fails.

        A record with attachments that were missing has no reference."""
        found: list[tuple[str, bytes]] = []
        detached = await asyncio.to_thread(_detached, event, found)
        if not found:
            return None
        marked: list[Any] = []
        record = _record(detached, marked, escape=False)
        if len(marked) != len(found):
            return None
        attachments = dict(found)
        try:
            for digest, data in attachments.items():
                existing = await self._store.read(root + digest)
                if existing is None or not await asyncio.to_thread(_intact, existing, digest):
                    encoded = await asyncio.to_thread(base64.b64encode, data)
                    await self._store.write(root + digest, encoded.decode("ascii"))
        except Exception as exc:
            logger.warning("Attachments stay in the chat log: %s", type(exc).__name__)
            return None
        noted = record.get("stored", [])
        record["stored"] = sorted({*attachments, *noted})
        ref = await asyncio.to_thread(event_ref, event)
        if not noted:
            record["ref"] = ref
        record = json.loads(json.dumps(record, default=str))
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
        if not digests:
            event = _build(name, data, {})
            _keep_inline(event)
            return event
        fetched: dict[str, str | None] = {}
        if self._media or not record.get("ref"):
            fetched = {digest: await self._fetch(root, digest) for digest in digests}
        stored: dict[str, str | None] = fetched if self._media else {d: "" for d in digests}
        event = _build(name, data, stored)
        if not record.get("ref") and None not in fetched.values():
            record["ref"] = event_ref(event if self._media else _build(name, data, fetched))
        complete = self._media and None not in fetched.values()
        self._hold(event, record, root, complete)
        pin_ref(event, record.get("ref") or _partial_ref(record))
        return event

    async def regained(
        self, stream_id: StreamId, data: dict[str, Any], tried: dict[str, float], wait: float
    ) -> dict[str, Any]:
        """A chat's serialized event, with the attachments its notes stand for if readable now.

        ``tried`` holds when each missing one was last read; it is read again after ``wait`` s."""
        digests: set[str] = set()
        _turned_back(data, digests, [])
        root = media_root(stream_id)
        fetched: dict[str, str | None] = dict.fromkeys(digests)
        for digest in digests:
            last = tried.get(digest)
            if last is not None and time.monotonic() - last < wait:
                continue
            fetched[digest] = await self._fetch(root, digest, warn=last is None)
            if fetched[digest] is None:
                tried[digest] = time.monotonic()
            else:
                tried.pop(digest, None)
        if not any(fetched.values()):
            return data
        return _restored(_turned_back(data, set(), [], escape=True), fetched)

    async def _fetch(self, root: str, digest: str, *, warn: bool = True) -> str | None:
        """One stored attachment as base64, or None when missing or damaged."""
        level = logging.WARNING if warn else logging.DEBUG
        try:
            encoded = await self._store.read(root + digest)
        except Exception as exc:
            logger.log(level, "A stored attachment could not be read: %s", type(exc).__name__)
            return None
        if encoded is not None and await asyncio.to_thread(_intact, encoded, digest):
            return encoded
        logger.log(
            level,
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
