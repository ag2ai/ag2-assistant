"""Chats whose large attachments are stored once, beside the event log."""

import base64
import copy
import hashlib
import json
from functools import partial

import pytest
from ag2.compact import CompactionSummary
from ag2.events import (
    BinaryInput,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextInput,
    ToolResult,
    ToolResultEvent,
)
from ag2.knowledge import MemoryKnowledgeStore
from ag2.knowledge.constants import LOG_PREFIX
from ag2.knowledge.log import EventLogWriter
from ag2.stream import MemoryStream

from assistant.compaction import load_checkpoint
from assistant.config import Config, apply_env_overrides
from assistant.event_log import StoredMediaLog, event_ref, media_root
from assistant.gateway.core import Gateway
from assistant.gateway.history import ChatEventLog, event_page
from assistant.memory import build_compaction_config
from tests.support.apps import compacting_agent
from tests.support.fakes import CheckpointTestConfig

CLIP = b"\x00clip\xff" * 20_000


def _request(text="look", data=CLIP):
    clip = BinaryInput(data, media_type="video/mp4", kind="video")
    return ModelRequest.ensure_request([text, clip])


def _line(event):
    return json.loads(EventLogWriter(MemoryKnowledgeStore())._serialize_events([event])[0])


async def _store_once(store, stream_id, events):
    """Rewrite ``events`` as the log of ``stream_id``, each attachment stored beside it."""
    lines = []
    for event in events:
        text = json.dumps(_line(event))
        digests = []
        parts = event.parts if isinstance(event, ModelRequest) else []
        for data in [part.data for part in parts if isinstance(part, BinaryInput)]:
            digest, encoded = hashlib.sha256(data).hexdigest(), base64.b64encode(data).decode()
            text = text.replace(f'{{"__bytes__": "{encoded}"}}', f'{{"__stored__": "{digest}"}}')
            await store.write(media_root(stream_id) + digest, encoded)
            digests.append(digest)
        record = json.loads(text)
        if digests:
            record |= {"stored": digests, "ref": event_ref(event)}
        lines.append(json.dumps(record))
    await store.write(f"{LOG_PREFIX}{stream_id}.jsonl", "\n".join(lines))


class CountingStore(MemoryKnowledgeStore):
    """Remembers the paths read from it."""

    def __init__(self):
        super().__init__()
        self.reads = []

    async def read(self, path):
        self.reads.append(path)
        return await super().read(path)


async def test_a_stored_attachment_loads_as_the_original_event():
    store, original = MemoryKnowledgeStore(), _request()
    await _store_once(store, "c1", [original, ModelResponse(ModelMessage("nice"))])
    raw = await store.read(f"{LOG_PREFIX}c1.jsonl")

    loaded = await ChatEventLog(store).load_current("c1")

    assert len(raw) < 2_000
    assert _line(loaded[0]) == _line(original)
    assert event_ref(loaded[0]) == event_ref(original)


async def test_inline_logs_still_load():
    store, original = MemoryKnowledgeStore(), _request()
    await EventLogWriter(store).persist("c1", [original])
    (loaded,) = await ChatEventLog(store).load_current("c1")
    assert _line(loaded) == _line(original)
    assert event_ref(loaded) == event_ref(original)


@pytest.mark.parametrize("damage", [None, "bm90IHRoZSBjbGlw", "not base64!"])
async def test_a_missing_or_damaged_attachment_becomes_a_note(damage, caplog):
    store, original = MemoryKnowledgeStore(), _request()
    await _store_once(store, "c1", [original])
    (path,) = [media_root("c1") + entry for entry in await store.list(media_root("c1"))]
    await store.delete(path)
    if damage is not None:
        await store.write(path, damage)

    with caplog.at_level("WARNING", logger="assistant.event_log"):
        (loaded,) = await ChatEventLog(store).load_current("c1")

    assert all(isinstance(part, TextInput) for part in loaded.parts)
    assert [part.content for part in loaded.parts] == [
        "look",
        "[Attachment not available: video/mp4]",
    ]
    assert event_ref(loaded) == event_ref(original)
    assert "the chat continues without it" in caplog.text


class FlakyStore(MemoryKnowledgeStore):
    """Fails every attachment read while ``failing``."""

    failing = False

    async def read(self, path):
        if self.failing and path.startswith("/media/"):
            raise OSError("disk unavailable")
        return await super().read(path)


async def test_an_attachment_that_cannot_be_read_for_now_is_not_lost(caplog):
    store, original = FlakyStore(), _request()
    await _store_once(store, "c1", [original])
    log = ChatEventLog(store)

    store.failing = True
    during = await log.load_current("c1")
    await log.persist("c1", [*during, ModelResponse(ModelMessage("saved meanwhile"))])
    await log.persist("c1.dropped-1", during)
    store.failing = False

    assert during[0].parts[1].content == "[Attachment not available: video/mp4]"
    assert "OSError" in caplog.text
    assert _line((await log.load_current("c1"))[0]) == _line(original)
    assert _line((await StoredMediaLog(store).load("c1.dropped-1"))[0]) == _line(original)


async def test_an_event_saved_under_another_chat_takes_its_attachments_inline():
    store, original = MemoryKnowledgeStore(), _request()
    await _store_once(store, "c1", [original])
    log = ChatEventLog(store)
    await log.persist("c2", await log.load_current("c1"))
    await log.delete("c1")
    (loaded,) = await log.load_current("c2")
    assert _line(loaded) == _line(original)


async def test_an_edited_copy_is_saved_as_edited():
    store = MemoryKnowledgeStore()
    await _store_once(store, "c1", [_request()])
    log = ChatEventLog(store)
    (loaded,) = await log.load_current("c1")
    edited = copy.copy(loaded)
    edited.parts = [TextInput("changed")]
    assert event_ref(edited) != event_ref(loaded)
    await log.persist("c1", [edited])
    (saved,) = await log.load_current("c1")
    assert [part.content for part in saved.parts] == ["changed"]


async def test_text_that_looks_like_a_marker_is_left_alone():
    store = MemoryKnowledgeStore()
    digest = hashlib.sha256(CLIP).hexdigest()
    lookalike = json.dumps({"__stored__": digest})
    event = ModelRequest.ensure_request([lookalike, {"__stored__": "other"}])
    await EventLogWriter(store).persist("c1", [event])
    (loaded,) = await ChatEventLog(store).load_current("c1")
    assert _line(loaded) == _line(event)


async def test_history_pages_do_not_read_stored_attachments():
    store, original = CountingStore(), _request()
    await _store_once(store, "c1", [original])
    log = ChatEventLog(store)

    page = event_page(await log.replay("c1", []), 10)
    activity = await log.load_for_display("c1")

    assert not [path for path in store.reads if path.startswith("/media/")]
    assert page.start == event_ref(original) == event_ref(activity[0])
    assert len(await log.replay("c1", [original])) == 1


async def test_archived_segments_share_the_chats_attachments():
    store, original = MemoryKnowledgeStore(), _request()
    await _store_once(store, "c1.dropped-7", [original])
    assert media_root("c1.dropped-7") == media_root("c1")
    (loaded,) = await StoredMediaLog(store).load("c1.dropped-7")
    assert loaded.parts[1].data == CLIP


async def test_deleting_a_chat_deletes_its_attachments_only():
    store = MemoryKnowledgeStore()
    await _store_once(store, "c1", [_request()])
    await _store_once(store, "c2", [_request()])
    log = ChatEventLog(store)

    assert await log.delete("c1")

    assert await store.list(media_root("c1")) == []
    (kept,) = await log.load_current("c2")
    assert kept.parts[1].data == CLIP


async def test_a_committed_checkpoint_recovers_from_a_stored_snapshot():
    store = MemoryKnowledgeStore()
    stream = MemoryStream()
    history = [_request("old " + "x" * 20_000), ModelResponse(ModelMessage("nice"))]
    await stream.history.replace(history)
    failing = CheckpointTestConfig(RuntimeError("provider failed"))
    knowledge = partial(build_compaction_config, max_tokens=4_000, store=store)
    with pytest.raises(RuntimeError, match="provider failed"):
        await compacting_agent(failing, knowledge()).ask("continue", stream=stream)
    record = await load_checkpoint(store, stream.id)
    snapshot = await EventLogWriter(store).load(record.source_log)
    await _store_once(store, record.source_log, snapshot)
    await _store_once(store, stream.id, history)

    restarted = MemoryStream(id=stream.id)
    await restarted.history.replace(await ChatEventLog(store).load_current(stream.id))
    config = CheckpointTestConfig("recovered")
    reply = await compacting_agent(config, knowledge()).ask("resume", stream=restarted)

    assert reply.body == "recovered"
    assert isinstance(config.requests[0][0][0], CompactionSummary)


@pytest.mark.parametrize("missing", [False, True])
async def test_a_turn_reads_the_stored_form_and_keeps_it(paths, tmp_path, missing):
    model = CheckpointTestConfig("answer")
    gateway = partial(
        Gateway,
        config=Config.for_paths(paths, data_dir=tmp_path),
        memory=False,
        onboard=False,
        model_factory=lambda config, name=None: model,
    )
    gw = gateway()
    await gw.start()
    try:
        store = gw._event_store
        await _store_once(store, "c1", [_request(), ModelResponse(ModelMessage("nice"))])
        if missing:
            for entry in await store.list(media_root("c1")):
                await store.delete(media_root("c1") + entry)

        assert await gw.send_message("and now?", chat_id="c1") == "answer"

        sent = [p for e in model.requests[0][0] for p in getattr(e, "parts", [])]
        assert [p.data for p in sent if isinstance(p, BinaryInput)] == ([] if missing else [CLIP])
        raw = await store.read(f"{LOG_PREFIX}c1.jsonl")
        assert "__stored__" in raw
        assert base64.b64encode(CLIP).decode() not in raw
    finally:
        await gw.close()


def _writer(store, on=True):
    return ChatEventLog(store, store_media=lambda: on)


async def test_writing_stores_each_attachment_once_and_keeps_the_event_unchanged():
    store, original = MemoryKnowledgeStore(), _request()
    reference, before = event_ref(original), _line(original)
    tool = ToolResultEvent(
        parent_id="t1", name="shot", result=ToolResult("seen", original.parts[1])
    )
    small = _request("small", b"tiny")
    events = [original, _request("again"), tool, small]

    await _writer(store).persist("c1", events)

    raw = await store.read(f"{LOG_PREFIX}c1.jsonl")
    assert len(raw) < 5_000 and base64.b64encode(b"tiny").decode() in raw
    assert len(await store.list(media_root("c1"))) == 1
    assert _line(original) == before
    assert event_ref(original) == reference
    loaded = await ChatEventLog(store).load_current("c1")
    assert [_line(event) for event in loaded] == [_line(event) for event in events]
    assert [event_ref(event) for event in loaded] == [event_ref(event) for event in events]


async def test_each_event_keeps_its_form_when_the_setting_changes():
    store = MemoryKnowledgeStore()
    old, stored, late = (_request(name, CLIP + name.encode()) for name in ("old", "new", "late"))

    async def save(events, on):
        await _writer(store, on).persist("c1", events)
        raw = await store.read(f"{LOG_PREFIX}c1.jsonl")
        return ["__stored__" in line for line in raw.split("\n")]

    assert await save([old], on=False) == [False]
    assert await save([old, stored], on=True) == [False, True]
    loaded = await ChatEventLog(store).load_current("c1")
    assert await save(loaded, on=True) == [False, True]
    assert await save([*loaded, late], on=False) == [False, True, False]
    final = await ChatEventLog(store).load_current("c1")
    assert [_line(event) for event in final] == [_line(event) for event in (old, stored, late)]


async def test_an_attachment_that_cannot_be_stored_stays_inline(caplog):
    class FullStore(MemoryKnowledgeStore):
        async def write(self, path, content):
            if path.startswith("/media/"):
                raise OSError("disk full")
            await super().write(path, content)

    store, original = FullStore(), _request()
    await _writer(store).persist("c1", [original])
    (loaded,) = await ChatEventLog(store).load_current("c1")
    assert _line(loaded) == _line(original)
    assert "stay in the chat log: OSError" in caplog.text


async def test_a_save_interrupted_after_the_attachment_leaves_the_old_log():
    class DyingStore(MemoryKnowledgeStore):
        dying = False

        async def write(self, path, content):
            if self.dying and path.startswith(LOG_PREFIX):
                raise KeyboardInterrupt
            await super().write(path, content)

    store, earlier = DyingStore(), ModelResponse(ModelMessage("earlier"))
    await _writer(store).persist("c1", [earlier])
    store.dying = True
    with pytest.raises(KeyboardInterrupt):
        await _writer(store).persist("c1", [earlier, _request()])
    (loaded,) = await ChatEventLog(store).load_current("c1")
    assert _line(loaded) == _line(earlier)


async def test_a_compacted_chat_keeps_the_attachments_its_snapshot_needs():
    store, stream = MemoryKnowledgeStore(), MemoryStream()
    original = _request("old " + "x" * 20_000)
    await stream.history.replace([original, ModelResponse(ModelMessage("nice"))])
    knowledge = build_compaction_config(max_tokens=4_000, store=store, store_media=True)
    await compacting_agent(CheckpointTestConfig("done"), knowledge).ask("go on", stream=stream)
    compacted = list(await stream.history.get_events())
    assert original not in compacted
    await _writer(store).persist(stream.id, compacted)

    record = await load_checkpoint(store, stream.id)
    assert "__stored__" in await store.read(f"{LOG_PREFIX}{record.source_log}.jsonl")
    snapshot = await StoredMediaLog(store).load(record.source_log)
    assert original.parts[1].data in [
        part.data
        for event in snapshot
        for part in getattr(event, "parts", [])
        if isinstance(part, BinaryInput)
    ]


@pytest.mark.parametrize(("value", "stored"), [(None, False), ("1", True), ("off", False)])
async def test_the_setting_decides_how_a_chat_is_saved(paths, tmp_path, value, stored):
    env = {} if value is None else {"AG2ASSISTANT_STORE_ATTACHMENTS_ONCE": value}
    config = Config.for_paths(paths, data_dir=tmp_path)
    apply_env_overrides(config, env)
    gw = Gateway(
        config=config,
        memory=False,
        onboard=False,
        model_factory=lambda config, name=None: CheckpointTestConfig("answer"),
    )
    await gw.start()
    try:
        await gw.send_message("look", chat_id="c1", attachments=[_request().parts[1]])
        raw = await gw._event_store.read(f"{LOG_PREFIX}c1.jsonl")
        assert ("__stored__" in raw) is stored
        assert bool(await gw._event_store.list(media_root("c1"))) is stored
    finally:
        await gw.close()
