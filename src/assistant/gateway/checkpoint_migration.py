"""One-time move of compaction checkpoints from the profile store into the chat store."""

import json
import logging
import sqlite3
from pathlib import Path

from ag2.compact import CompactionSummary
from ag2.events import is_conversational
from ag2.knowledge import KnowledgeStore
from ag2.knowledge.constants import LOG_PREFIX

from assistant.compaction import (
    CheckpointRecord,
    checkpoint_match,
    checkpoint_root,
    load_checkpoint,
    snapshot_recoverable,
)
from assistant.event_log import DROPPED_SEGMENT_RE, StoredMediaLog, event_ref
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


ATTEMPT_LIMIT = 3
_TRANSIENT = (sqlite3.OperationalError, OSError)


async def _judge(
    record: CheckpointRecord, store: KnowledgeStore, keys: set[str], log: list
) -> tuple[int, set[str]]:
    """Rank 3 summary in the log, 2 boundary in it, 1 recoverable by snapshot, else 0.

    The set holds the source snapshot refs, loaded only when the log does not match."""
    if match := checkpoint_match(record, keys):
        return match + 1, set()
    source = await StoredMediaLog(store, media=False).load(record.source_log)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    return int(snapshot_recoverable(source, log)), {event_ref(e) for e in source}


async def _migrate_chat(chat: KnowledgeStore, legacy: KnowledgeStore, stream_id: str) -> int:
    root = checkpoint_root(stream_id)
    active = root + "active.json"
    copied = 0
    old = await load_checkpoint(legacy, stream_id)
    if old is not None:
        log = await ChatEventLog(chat).read_current(stream_id)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        keys = {event_ref(e) for e in log if is_conversational(e)}
        before = await chat.read(active)
        current = CheckpointRecord.model_validate_json(before) if before else None
        old_rank, _ = await _judge(old, legacy, keys, log)
        rank, snapshot = await _judge(current, chat, keys, log) if current else (0, set())
        newer = rank == 1 and event_ref(CompactionSummary.from_dict(old.summary)) in snapshot
        if old_rank > rank and not newer:
            paths = [p for p in await _walk(legacy, root) if p != active]
            paths.append(f"{LOG_PREFIX}{old.source_log}.jsonl")
            copied += await _copy_missing(legacy, chat, paths)
            if await chat.read(active) == before:
                await chat.write(active, old.model_dump_json())
                copied += 1
    return copied + await _copy_missing(legacy, chat, await _walk(legacy, root + "sources/"))


def _attempts(path: Path) -> int:
    try:
        return int(path.read_text())
    except OSError, ValueError:
        return 0


def _record(marker: Path, failed: list[str]) -> None:
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"failed": failed}) + "\n")


async def migrate_checkpoints(data_dir: Path, chat: KnowledgeStore, legacy: KnowledgeStore) -> None:
    """Adopt each chat's profile-store checkpoint once.

    A chat that fails for good is named in the marker; transient failures retry up to
    ``ATTEMPT_LIMIT`` starts."""
    marker = checkpoint_marker(data_dir)
    if marker.exists():
        return
    attempts = marker.with_name(marker.name + ".attempts")
    failed: list[str] = []
    transient = 0
    copied = chats = 0
    try:
        entries = [
            e
            for e in await chat.list(LOG_PREFIX)
            if e.endswith(".jsonl") and not DROPPED_SEGMENT_RE.search(e.removesuffix(".jsonl"))
        ]
    except Exception as exc:
        # A failed listing examined nothing: write no marker, so a later start adopts.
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
            failed.append(stream_id)
            transient += isinstance(exc, _TRANSIENT)
            logger.warning(
                "Compaction checkpoint migration skipped a chat: stream=%s error=%s",
                stream_id,
                type(exc).__name__,
            )
    logger.info(
        "Compaction checkpoint migration: chats=%d files=%d failed=%d", chats, copied, len(failed)
    )
    try:
        tried = _attempts(attempts) + 1
        if transient and tried < ATTEMPT_LIMIT:
            attempts.parent.mkdir(parents=True, exist_ok=True)
            attempts.write_text(str(tried))
            return
        _record(marker, failed)
    except (OSError, ValueError) as exc:
        logger.warning("Compaction checkpoint migration marker not written: %s", type(exc).__name__)
