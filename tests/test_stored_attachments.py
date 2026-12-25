"""Chats whose large attachments are stored once, beside the event log."""

import base64
import copy
import hashlib
import json
from functools import partial

import pytest
from ag2.compact import CompactionSummary
from ag2.events import BinaryInput, ModelMessage, ModelRequest, ModelResponse, TextInput
from ag2.knowledge import MemoryKnowledgeStore
from ag2.knowledge.constants import LOG_PREFIX
from ag2.knowledge.log import EventLogWriter
from ag2.stream import MemoryStream

from assistant.compaction import load_checkpoint
from assistant.config import Config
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
