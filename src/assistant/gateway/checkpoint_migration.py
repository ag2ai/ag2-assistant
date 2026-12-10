"""One-time move of compaction checkpoints from the profile store into the chat store."""

import logging
from pathlib import Path

from ag2.events import is_conversational
from ag2.knowledge import KnowledgeStore
from ag2.knowledge.constants import LOG_PREFIX
from ag2.knowledge.log import EventLogWriter

from assistant.compaction import (
    CheckpointRecord,
    checkpoint_match,
    checkpoint_root,
    event_ref,
    load_checkpoint,
    snapshot_recoverable,
)
from assistant.gateway.history import ChatEventLog

logger = logging.getLogger(__name__)


def checkpoint_marker(data_dir: Path) -> Path:
    """The file recording that this profile's checkpoints were adopted."""
    return data_dir / ".migrations" / "compaction-checkpoint-store"


async def _walk(store: KnowledgeStore, prefix: str) -> list[str]:
    paths: list[str] = []
    for entry in await store.list(prefix):
        paths.extend(
            await _walk(store, prefix + entry) if entry.endswith("/") else [prefix + entry]
        )
    return paths


async def _copy_missing(src: KnowledgeStore, dst: KnowledgeStore, paths: list[str]) -> int:
    copied = 0
    for path in paths:
        if await dst.exists(path):
            continue
        text = await src.read(path)
        if text is not None:
            await dst.write(path, text)
            copied += 1
    return copied


async def _rank(
    record: CheckpointRecord | None, store: KnowledgeStore, keys: set[str], log: list
) -> int:
    """3 summary in the log, 2 boundary in the log, 1 recoverable by snapshot, 0 unusable."""
    if record is None:
        return 0
    if match := checkpoint_match(record, keys):
        return match + 1
    source = await EventLogWriter(store).load(record.source_log)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    return int(snapshot_recoverable(source, log))


async def _migrate_chat(chat: KnowledgeStore, legacy: KnowledgeStore, stream_id: str) -> int:
    root = checkpoint_root(stream_id)
    log = await ChatEventLog(chat).read_current(stream_id)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    keys = {event_ref(e) for e in log if is_conversational(e)}
    old = await load_checkpoint(legacy, stream_id)
    current = await load_checkpoint(chat, stream_id)
    copied = 0
    if old is not None and await _rank(old, legacy, keys, log) > await _rank(
        current, chat, keys, log
    ):
        paths = [p for p in await _walk(legacy, root) if p != root + "active.json"]
        paths.append(f"{LOG_PREFIX}{old.source_log}.jsonl")
        copied += await _copy_missing(legacy, chat, paths)
        await chat.write(root + "active.json", old.model_dump_json())
        copied += 1
    sources = [p for p in await _walk(legacy, root + "sources/")]
    return copied + await _copy_missing(legacy, chat, sources)


async def migrate_checkpoints(data_dir: Path, chat: KnowledgeStore, legacy: KnowledgeStore) -> None:
    """Adopt each chat's profile-store checkpoint once; a failed chat leaves no marker."""
    marker = checkpoint_marker(data_dir)
    if marker.exists():
        return
    failed = copied = chats = 0
    try:
        entries = [
            e for e in await chat.list(LOG_PREFIX) if e.endswith(".jsonl") and ".dropped-" not in e
        ]
    except Exception as exc:
        logger.warning(
            "Compaction checkpoint migration could not list chats: %s", type(exc).__name__
        )
        return
    for entry in entries:
        stream_id = entry.removesuffix(".jsonl")
        try:
            copied += await _migrate_chat(chat, legacy, stream_id)
            chats += 1
        except Exception as exc:
            failed += 1
            logger.warning(
                "Compaction checkpoint migration skipped a chat: stream=%s error=%s",
                stream_id,
                type(exc).__name__,
            )
    logger.info(
        "Compaction checkpoint migration: chats=%d files=%d failed=%d", chats, copied, failed
    )
    if failed:
        return
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("1\n")
    except OSError as exc:
        logger.warning("Compaction checkpoint migration marker not written: %s", type(exc).__name__)
