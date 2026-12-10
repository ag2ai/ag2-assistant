"""Compaction checkpoints move once from the profile store into the chat store."""

import json
import sqlite3

import pytest
from ag2.compact import CompactionSummary
from ag2.events import ModelMessage, ModelRequest, ModelResponse
from ag2.knowledge import MemoryKnowledgeStore, SqliteKnowledgeStore
from ag2.stream import MemoryStream

from assistant.compaction import CHECKPOINT_SCHEMA, checkpoint_root, event_ref, load_checkpoint
from assistant.config import Config
from assistant.gateway.checkpoint_migration import checkpoint_marker, migrate_checkpoints
from assistant.gateway.core import Gateway
from assistant.gateway.history import ChatEventLog
from assistant.memory import build_compaction_config
from tests.support.apps import compacting_agent
from tests.support.fakes import CheckpointTestConfig, FakeActionsMixin, FakeReply, FakeRunMixin

CHAT = "chat1"


def long_history(tag="h"):
    events = []
    for index in range(8):
        events.extend(
            [
                ModelRequest.ensure_request([f"{tag} {index}: " + "x" * 4_000]),
                ModelResponse(ModelMessage(f"reply {index}")),
            ]
        )
    return events


async def compact(store, events, stream_id=CHAT, config=None):
    """Run one compacting turn over ``events``; returns the stream holding the result."""
    stream = MemoryStream(id=stream_id)
    await stream.history.replace(events)
    knowledge = build_compaction_config(max_tokens=4_000, store=store)
    await compacting_agent(config or CheckpointTestConfig("ok"), knowledge).ask("go", stream=stream)
    return stream


async def persist_log(store, events, stream_id=CHAT):
    await ChatEventLog(store).persist(stream_id, events)


def summary_of(events):
    return next(e for e in events if isinstance(e, CompactionSummary))


async def two_generations(first_store, second_store):
    """Checkpoint C in ``first_store``, then newer P in ``second_store``; the log starts at P."""
    stream = await compact(first_store, long_history())
    c = await load_checkpoint(first_store, CHAT)
    history = [*await stream.history.get_events(), *long_history("more")]
    after = await compact(second_store, history)
    events = list(await after.history.get_events())
    p = await load_checkpoint(second_store, CHAT)
    assert summary_of(events).summary != c.summary
    return c, p, events


class ChatAgent(FakeRunMixin, FakeActionsMixin):
    """A gateway-drivable agent whose turn runs the real checkpoint middleware."""

    def __init__(self, inner):
        self.inner, self.tools = inner, []

    async def ask(self, *msg, stream=None, **kwargs):
        reply = await self.inner.ask(*msg, stream=stream)
        return FakeReply(reply.body)


def checkpoint_factory(model):
    def factory(config, **kwargs):
        knowledge = build_compaction_config(max_tokens=4_000, store=kwargs["compaction_store"])
        return ChatAgent(compacting_agent(model, knowledge))

    return factory


def answer_calls(model):
    return [r for r in model.requests if r[2].get("response_schema") is not CHECKPOINT_SCHEMA]


def seed(config):
    config.data_dir.mkdir(parents=True, exist_ok=True)
    return (
        SqliteKnowledgeStore(str(config.data_dir / "chats.db")),
        SqliteKnowledgeStore(str(config.data_dir / "profile.db")),
    )


async def run_turn(config, model, text="hello"):
    gateway = Gateway(config, memory=True, agent_factory=checkpoint_factory(model))
    await gateway.start()
    try:
        await gateway.send_message(text, chat_id=CHAT)
    finally:
        await gateway.close()


async def stored_summary(config):
    chat, _ = seed(config)
    try:
        record = await load_checkpoint(chat, CHAT)
        return record.summary if record else None
    finally:
        chat.close()


@pytest.mark.parametrize("newest_in", ["profile", "chat"])
async def test_gateway_uses_the_checkpoint_the_log_starts_with(paths, newest_in):
    config = Config.for_paths(paths)
    chat, profile = seed(config)
    stores = (chat, profile) if newest_in == "profile" else (profile, chat)
    _, newest, events = await two_generations(*stores)
    await persist_log(chat, events)
    chat.close(), profile.close()
    model = CheckpointTestConfig("fine", "fine")
    await run_turn(config, model)
    sent = answer_calls(model)[0][0]
    assert [e.summary for e in sent if isinstance(e, CompactionSummary)] == [
        summary_of(events).summary
    ]
    assert not [r for r in model.requests if r not in answer_calls(model)]
    assert await stored_summary(config) == newest.summary
    again = CheckpointTestConfig("fine")
    await run_turn(config, again, "again")
    assert answer_calls(again)[0][0][0].summary == summary_of(events).summary


async def test_compacting_turn_after_start_writes_to_the_chat_store(paths):
    config = Config.for_paths(paths)
    chat, profile = seed(config)
    await persist_log(chat, long_history())
    chat.close(), profile.close()
    await run_turn(config, CheckpointTestConfig("done"))
    chat, profile = seed(config)
    try:
        assert await load_checkpoint(chat, CHAT) is not None
        assert await load_checkpoint(profile, CHAT) is None
    finally:
        chat.close(), profile.close()
    again = CheckpointTestConfig("fine")
    await run_turn(config, again, "again")
    assert isinstance(answer_calls(again)[0][0][0], CompactionSummary)
    assert not [r for r in again.requests if r[2].get("response_schema") is CHECKPOINT_SCHEMA]


async def test_migration_runs_once_then_is_skipped(tmp_path):
    chat, legacy = MemoryKnowledgeStore(), MemoryKnowledgeStore()
    await persist_log(chat, long_history())
    root = checkpoint_root(CHAT)
    await legacy.write(root + "sources/" + "ab" * 32 + ".txt", "one")
    await migrate_checkpoints(tmp_path, chat, legacy)
    assert checkpoint_marker(tmp_path).exists()
    await legacy.write(root + "sources/" + "cd" * 32 + ".txt", "two")
    await migrate_checkpoints(tmp_path, chat, legacy)
    assert await chat.exists(root + "sources/" + "ab" * 32 + ".txt")
    assert not await chat.exists(root + "sources/" + "cd" * 32 + ".txt")


class FlakyLegacy(MemoryKnowledgeStore):
    """A profile store whose reads fail while ``broken`` is set."""

    broken = True

    async def read(self, path):
        if self.broken and path.startswith("/compaction/"):
            raise sqlite3.OperationalError("database is locked")
        return await super().read(path)


def marker_failed(data_dir):
    return json.loads(checkpoint_marker(data_dir).read_text())["failed"]


async def test_transient_failure_retries_then_resumes_on_a_later_start(tmp_path):
    chat, legacy = MemoryKnowledgeStore(), FlakyLegacy()
    await persist_log(chat, long_history())
    source = checkpoint_root(CHAT) + "sources/" + "ab" * 32 + ".txt"
    await MemoryKnowledgeStore.write(legacy, source, "one")
    await migrate_checkpoints(tmp_path, chat, legacy)
    assert not checkpoint_marker(tmp_path).exists()
    legacy.broken = False
    await migrate_checkpoints(tmp_path, chat, legacy)
    assert marker_failed(tmp_path) == []
    assert await chat.read(source) == "one"


async def test_transient_failure_is_retried_only_a_few_starts(tmp_path):
    chat, legacy = MemoryKnowledgeStore(), FlakyLegacy()
    await persist_log(chat, long_history())
    await MemoryKnowledgeStore.write(legacy, checkpoint_root(CHAT) + "sources/x.txt", "one")
    for _ in range(2):
        await migrate_checkpoints(tmp_path, chat, legacy)
        assert not checkpoint_marker(tmp_path).exists()
    await migrate_checkpoints(tmp_path, chat, legacy)
    assert marker_failed(tmp_path) == [CHAT]


class BrokenListing(MemoryKnowledgeStore):
    async def list(self, prefix):
        raise RuntimeError("listing failed")


async def test_a_failed_chat_listing_never_stops_start_and_never_writes_the_marker(tmp_path):
    chat, legacy = MemoryKnowledgeStore(), MemoryKnowledgeStore()
    stream = await compact(legacy, long_history())
    await persist_log(chat, list(await stream.history.get_events()))
    for _ in range(4):
        await migrate_checkpoints(tmp_path, BrokenListing(), legacy)
    assert not checkpoint_marker(tmp_path).exists()
    await migrate_checkpoints(tmp_path, chat, legacy)
    assert await chat.exists(checkpoint_root(CHAT) + "active.json")


async def test_an_unreadable_attempt_count_still_lets_the_marker_be_written(tmp_path):
    chat, legacy = MemoryKnowledgeStore(), FlakyLegacy()
    await persist_log(chat, long_history())
    await MemoryKnowledgeStore.write(legacy, checkpoint_root(CHAT) + "sources/x.txt", "one")
    attempts = checkpoint_marker(tmp_path).with_name(checkpoint_marker(tmp_path).name + ".attempts")
    attempts.parent.mkdir(parents=True)
    attempts.write_text("garbage")
    for _ in range(3):
        await migrate_checkpoints(tmp_path, chat, legacy)
    assert marker_failed(tmp_path) == [CHAT]


async def test_chat_that_never_heals_is_recorded_and_not_retried(tmp_path):
    chat, legacy = MemoryKnowledgeStore(), MemoryKnowledgeStore()
    stream = await compact(legacy, long_history())
    await chat.write(f"/log/{CHAT}.jsonl", "{not json")
    await migrate_checkpoints(tmp_path, chat, legacy)
    assert marker_failed(tmp_path) == [CHAT]
    later = checkpoint_root(CHAT) + "sources/" + "ab" * 32 + ".txt"
    await legacy.write(later, "late")
    await migrate_checkpoints(tmp_path, chat, legacy)
    assert not await chat.exists(later)
    assert stream is not None


async def test_without_a_legacy_record_the_chat_log_is_never_read(tmp_path):
    chat, legacy = MemoryKnowledgeStore(), MemoryKnowledgeStore()
    await chat.write(f"/log/{CHAT}.jsonl", "{not json")
    source = checkpoint_root(CHAT) + "sources/" + "ab" * 32 + ".txt"
    await legacy.write(source, "kept")
    await migrate_checkpoints(tmp_path, chat, legacy)
    assert marker_failed(tmp_path) == []
    assert await chat.read(source) == "kept"


async def test_corrupt_legacy_record_blocks_neither_start_nor_turn(paths):
    config = Config.for_paths(paths)
    chat, profile = seed(config)
    await persist_log(chat, [ModelRequest.ensure_request(["hi"])])
    await profile.write(checkpoint_root(CHAT) + "active.json", "{not json")
    chat.close(), profile.close()
    model = CheckpointTestConfig("fine")
    await run_turn(config, model)
    assert answer_calls(model)
    assert marker_failed(config.data_dir) == [CHAT]


async def test_sources_without_a_checkpoint_are_copied(tmp_path):
    chat, legacy = MemoryKnowledgeStore(), MemoryKnowledgeStore()
    await persist_log(chat, [ModelRequest.ensure_request(["hi"])])
    source = checkpoint_root(CHAT) + "sources/" + "ab" * 32 + ".txt"
    await legacy.write(source, "archived")
    await migrate_checkpoints(tmp_path, chat, legacy)
    assert await chat.read(source) == "archived"
    assert await legacy.read(source) == "archived"
    assert await load_checkpoint(chat, CHAT) is None


async def test_legacy_checkpoint_of_an_unmaterialized_log_wins(tmp_path):
    chat, legacy = MemoryKnowledgeStore(), MemoryKnowledgeStore()
    original = long_history()
    model = CheckpointTestConfig(RuntimeError("provider failed"))
    stream = MemoryStream(id=CHAT)
    await stream.history.replace(original)
    knowledge = build_compaction_config(max_tokens=4_000, store=legacy)
    with pytest.raises(RuntimeError, match="provider failed"):
        await compacting_agent(model, knowledge).ask("go", stream=stream)
    record = await load_checkpoint(legacy, CHAT)
    assert record is not None
    await persist_log(chat, original[:2])
    await migrate_checkpoints(tmp_path, chat, legacy)
    assert await load_checkpoint(chat, CHAT) == record
    assert await chat.exists(f"/log/{record.source_log}.jsonl")


async def test_boundary_only_chat_record_loses_to_a_summary_matching_legacy_record(tmp_path):
    chat, legacy = MemoryKnowledgeStore(), MemoryKnowledgeStore()
    original = long_history()
    await compact(chat, original)
    older = await load_checkpoint(chat, CHAT)
    newer_stream = await compact(legacy, original)
    newer = await load_checkpoint(legacy, CHAT)
    summary = summary_of(await newer_stream.history.get_events())
    await persist_log(chat, [*original, summary])
    await migrate_checkpoints(tmp_path, chat, legacy)
    assert (await load_checkpoint(chat, CHAT)).summary == newer.summary
    assert newer.summary != older.summary


async def test_matching_chat_record_is_kept_and_nothing_is_overwritten(tmp_path):
    chat, legacy = MemoryKnowledgeStore(), MemoryKnowledgeStore()
    stream = await compact(chat, long_history())
    await persist_log(chat, list(await stream.history.get_events()))
    record = await load_checkpoint(chat, CHAT)
    root = checkpoint_root(CHAT)
    await legacy.write(root + "active.json", record.model_dump_json())
    await legacy.write(root + "skills/x.txt", "legacy")
    await chat.write(root + "sources/" + "ab" * 32 + ".txt", "chat copy")
    await legacy.write(root + "sources/" + "ab" * 32 + ".txt", "legacy copy")
    await migrate_checkpoints(tmp_path, chat, legacy)
    assert await load_checkpoint(chat, CHAT) == record
    assert not await chat.exists(root + "skills/x.txt")
    assert await chat.read(root + "sources/" + "ab" * 32 + ".txt") == "chat copy"


class RacingStore(MemoryKnowledgeStore):
    """Rewrites active.json right after its first read, as a concurrent writer would."""

    def __init__(self, raced):
        super().__init__()
        self.raced, self.reads = raced, 0

    async def read(self, path):
        text = await super().read(path)
        if path.endswith("/active.json"):
            self.reads += 1
            if self.reads == 1:
                await self.write(path, self.raced)
        return text


async def test_migration_skips_a_chat_pointer_that_changed_underneath(tmp_path):
    chat, legacy = RacingStore("raced"), MemoryKnowledgeStore()
    stream = await compact(legacy, long_history())
    await persist_log(chat, list(await stream.history.get_events()))
    chat.reads = 0
    await migrate_checkpoints(tmp_path, chat, legacy)
    assert await chat.read(checkpoint_root(CHAT) + "active.json") == "raced"


async def test_chat_checkpoint_of_an_interrupted_newer_compaction_is_kept(tmp_path):
    chat, legacy = MemoryKnowledgeStore(), MemoryKnowledgeStore()
    first = await compact(legacy, long_history())
    log = list(await first.history.get_events())
    old = await load_checkpoint(legacy, CHAT)
    await compact(chat, [*log, *long_history("more")])
    newer = await load_checkpoint(chat, CHAT)
    assert newer.boundary not in {event_ref(e) for e in log}
    await persist_log(chat, log)
    await migrate_checkpoints(tmp_path, chat, legacy)
    assert await load_checkpoint(chat, CHAT) == newer
    assert newer != old


async def test_log_ids_that_merely_contain_dropped_are_chats_but_segments_are_not(tmp_path):
    chat, legacy = MemoryKnowledgeStore(), MemoryKnowledgeStore()
    await persist_log(chat, [ModelRequest.ensure_request(["hi"])], "project.dropped-notes")
    await chat.write(f"/log/{CHAT}.dropped-1.jsonl", "")
    name = "ab" * 32 + ".txt"
    for stream_id in ("project.dropped-notes", f"{CHAT}.dropped-1"):
        await legacy.write(checkpoint_root(stream_id) + "sources/" + name, "x")
    await migrate_checkpoints(tmp_path, chat, legacy)
    assert await chat.exists(checkpoint_root("project.dropped-notes") + "sources/" + name)
    assert not await chat.exists(checkpoint_root(f"{CHAT}.dropped-1") + "sources/" + name)


async def test_memory_off_profile_still_adopts_its_leftover_profile_store(paths):
    config = Config.for_paths(paths)
    chat, profile = seed(config)
    await persist_log(chat, [ModelRequest.ensure_request(["hi"])])
    source = checkpoint_root(CHAT) + "sources/" + "ab" * 32 + ".txt"
    await profile.write(source, "leftover")
    chat.close(), profile.close()
    gateway = Gateway(
        config, memory=False, agent_factory=checkpoint_factory(CheckpointTestConfig("x"))
    )
    await gateway.start()
    await gateway.close()
    chat, _ = seed(config)
    try:
        assert await chat.read(source) == "leftover"
    finally:
        chat.close()


if __name__ == "__main__":
    pytest.main([__file__])
