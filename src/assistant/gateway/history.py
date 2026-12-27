"""Load compacted model context and the complete display event history."""

import hashlib
import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass

from ag2.context import StreamId
from ag2.events import BaseEvent
from ag2.events._serialization import qualified_name
from ag2.knowledge import KnowledgeStore
from ag2.knowledge.constants import LOG_PREFIX
from ag2.knowledge.log import EventLogWriter

from assistant.compaction import checkpoint_root, recover_checkpoint_history
from assistant.events import WatchTriggered

logger = logging.getLogger(__name__)


class WatchLogConflict(ValueError):
    """The Run stream contains a different event."""


# An event-log segment file is ``{stream_id}.jsonl`` or ``{stream_id}.dropped-N.jsonl``.
DROPPED_SEGMENT_RE = re.compile(r"\.dropped-\d+$")


class ChatEventLog(EventLogWriter):
    """Read current context separately from archived events used for display."""

    async def ensure_watch_event(
        self,
        stream_id: StreamId,
        event: WatchTriggered,
        *,
        pending: bool,
        archive: KnowledgeStore | None,
    ) -> None:
        """Verify the complete replay before acknowledging a pending crossing."""
        await self._restore_watch_event(stream_id, event)
        if pending:
            try:
                events = await self.replay(stream_id, (), archive)
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise WatchLogConflict(f"Unreadable archive for {stream_id}") from exc
            if events != [event]:
                raise WatchLogConflict(f"Unexpected events in {stream_id}")

    async def _restore_watch_event(self, stream_id: StreamId, event: WatchTriggered) -> None:
        """Persist the single expected crossing, preserving any conflicting stream."""
        path = f"{LOG_PREFIX}{stream_id}.jsonl"
        try:
            raw = await self._store.read(path)
        except UnicodeDecodeError as exc:
            if len(exc.object.strip().splitlines()) > 1:
                raise WatchLogConflict(f"Unexpected events in {path}") from exc
            logger.warning("Repairing undecodable Price Watch event in %s", path)
            raw = None
        if raw and raw.strip():
            if len(raw.strip().splitlines()) > 1:
                raise WatchLogConflict(f"Unexpected events in {path}")
            try:
                record = json.loads(raw)
            except json.JSONDecodeError:
                record = None
            if isinstance(record, dict):
                if record.get("type", qualified_name(event)) != qualified_name(event):
                    raise WatchLogConflict(f"Foreign event in {path}")
                data = record.get("data")
                expected = event.to_dict()
                if isinstance(data, dict):
                    if not data.items() <= expected.items():
                        raise WatchLogConflict(f"Conflicting crossing in {path}")
                    if "type" in record and data == expected:
                        return
            logger.warning("Repairing damaged Price Watch event in %s", path)
        await self.persist(stream_id, [event])

    async def read_current(self, stream_id: StreamId) -> list[BaseEvent]:
        """The chat's current log file alone, without checkpoint recovery."""
        return await self._load_file(f"{LOG_PREFIX}{stream_id}.jsonl")

    async def load_current(self, stream_id: StreamId) -> list[BaseEvent]:
        current = await self.read_current(stream_id)
        return await recover_checkpoint_history(self._store, stream_id, current)

    async def replay(
        self,
        stream_id: StreamId,
        current: Iterable[BaseEvent],
        archive: KnowledgeStore | None = None,
    ) -> list[BaseEvent]:
        events = await self.load(stream_id)
        if archive is not None:
            events.extend(await EventLogWriter(archive).load(stream_id))
        events.extend(current)
        unique = {
            (qualified_name(event), json.dumps(event.to_dict(), sort_keys=True, default=str)): event
            for event in events
        }
        return sorted(unique.values(), key=lambda event: event.created_at)

    async def delete(self, stream_id: StreamId, archive: KnowledgeStore | None = None) -> bool:
        """Remove this stream's current log and archived segments from both stores."""
        removed = False
        for store in (self._store, archive):
            if store is None:
                continue
            paths = [f"{LOG_PREFIX}{stream_id}.jsonl"]
            paths.extend(
                f"{LOG_PREFIX}{entry}"
                for entry in await store.list(LOG_PREFIX)
                if entry.startswith(f"{stream_id}.dropped-") and entry.endswith(".jsonl")
            )
            for path in paths:
                if await store.exists(path):
                    await store.delete(path)
                    removed = True
            root = checkpoint_root(stream_id)
            for entry in await store.list(root):
                await store.delete(root + entry)
                removed = True
        return removed


def event_cursor(event: BaseEvent) -> str:
    """A stable event identity across live, persisted and compacted history."""
    record = (qualified_name(event), event.to_dict())
    return hashlib.sha256(json.dumps(record, sort_keys=True, default=str).encode()).hexdigest()


@dataclass
class EventPage:
    events: list[BaseEvent]
    before: str | None
    start: str | None


def event_page(
    events: list[BaseEvent], limit: int, *, before: str | None = None, start: str | None = None
) -> EventPage:
    """Select complete turns, with an exclusive cursor for older history."""
    keys = [event_cursor(event) for event in events]
    end = len(events)
    if before is not None:
        end = keys.index(before)
    if start is not None:
        begin = keys.index(start)
    else:
        boundaries = [
            index
            for index, event in enumerate(events[:end])
            if qualified_name(event).rsplit(".", 1)[-1] == "ModelRequest"
        ]
        begin = boundaries[-limit] if len(boundaries) > limit else 0
    selected = events[begin:end]
    first = keys[begin] if selected else None
    return EventPage(selected, first if begin else None, first)
