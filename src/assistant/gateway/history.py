"""Load compacted model context and the complete display event history."""

from collections.abc import Iterable
from dataclasses import dataclass

from ag2.context import StreamId
from ag2.events import BaseEvent
from ag2.events._serialization import qualified_name
from ag2.knowledge import KnowledgeStore
from ag2.knowledge.constants import LOG_PREFIX

from assistant.compaction import checkpoint_root, recover_checkpoint_history
from assistant.event_log import StoredMediaLog, delete_media, event_ref


class ChatEventLog(StoredMediaLog):
    """Read current context separately from archived events used for display."""

    async def read_current(self, stream_id: StreamId) -> list[BaseEvent]:
        """The chat's current log file alone, without checkpoint recovery."""
        return await self._load_file(f"{LOG_PREFIX}{stream_id}.jsonl")

    async def load_current(self, stream_id: StreamId) -> list[BaseEvent]:
        current = await self.read_current(stream_id)
        return await recover_checkpoint_history(self._store, stream_id, current)

    async def load_for_display(self, stream_id: StreamId) -> list[BaseEvent]:
        """The current context without the bytes of stored attachments."""
        current = await StoredMediaLog(self._store, media=False)._load_file(
            f"{LOG_PREFIX}{stream_id}.jsonl"
        )
        return await recover_checkpoint_history(self._store, stream_id, current, media=False)

    async def replay(
        self,
        stream_id: StreamId,
        current: Iterable[BaseEvent],
        archive: KnowledgeStore | None = None,
    ) -> list[BaseEvent]:
        """Every archived and current event once, for display; stored attachments stay empty."""
        events = await StoredMediaLog(self._store, media=False).load(stream_id)
        if archive is not None:
            events.extend(await StoredMediaLog(archive, media=False).load(stream_id))
        events.extend(current)
        unique = {event_ref(event): event for event in events}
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
            removed = await delete_media(store, stream_id) or removed
        return removed


def event_cursor(event: BaseEvent) -> str:
    """A stable event identity across live, persisted and compacted history."""
    return event_ref(event)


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
