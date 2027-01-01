"""Chats whose large attachments are stored once, beside the event log."""

import base64
import copy
import hashlib
import json
from functools import partial

import pytest
from ag2 import tool
from ag2.compact import CompactionSummary
from ag2.events import (
    BinaryInput,
    BinaryResult,
    DataInput,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextInput,
    ToolCallEvent,
    ToolResult,
    ToolResultEvent,
)
from ag2.knowledge import MemoryKnowledgeStore
from ag2.knowledge.constants import LOG_PREFIX
from ag2.knowledge.log import EventLogWriter
from ag2.stream import MemoryStream
from pydantic import BaseModel

from assistant.compaction import CHECKPOINT_SCHEMA, CompactionLimits, load_checkpoint
from assistant.config import Config, apply_env_overrides
from assistant.event_log import StoredMediaLog, event_ref, media_root, unique_events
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


def _attachments(event):
    if isinstance(event, BinaryInput):
        return [event.data]
    if isinstance(event, ModelResponse):
        return [file.data for file in event.files]
    parts = event.parts if isinstance(event, ModelRequest) else []
    return [part.data for part in parts if isinstance(part, BinaryInput)]


async def _store_once(store, stream_id, events, *, ref=True):
    """Rewrite ``events`` as the log of ``stream_id``, each attachment stored beside it."""
    lines = []
    for event in events:
        text = json.dumps(_line(event))
        digests = []
        for data in _attachments(event):
            digest, encoded = hashlib.sha256(data).hexdigest(), base64.b64encode(data).decode()
            text = text.replace(f'{{"__bytes__": "{encoded}"}}', f'{{"__stored__": "{digest}"}}')
            await store.write(media_root(stream_id) + digest, encoded)
            digests.append(digest)
        record = json.loads(text)
        if digests:
            record["stored"] = digests
            if ref:
                record["ref"] = event_ref(event)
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


OTHER = b"\x01other\xfe" * 10_000
NOTE = "[Attachment not available: video/mp4]"


def _noted_bytes(data):
    return f"[Attachment not available: stored as {hashlib.sha256(data).hexdigest()}]".encode()


def _response(data=CLIP):
    return ModelResponse(ModelMessage("made"), files=[BinaryResult(data, {"filename": "a.mp4"})])


def _bare(data=CLIP):
    return BinaryInput(data, media_type="video/mp4", kind="video")


def _round_trip(event):
    return type(event).from_dict(json.loads(json.dumps(event.to_dict())))


async def _records(store, stream_id):
    raw = await store.read(f"{LOG_PREFIX}{stream_id}.jsonl")
    return [json.loads(line) for line in raw.split("\n")]


@pytest.mark.parametrize("value", [["a"], {"a": 1}])
async def test_an_unhashable_value_under_the_marker_key_is_ordinary_data(value):
    store = MemoryKnowledgeStore()
    lookalike = {"__event__": "ag2.events.input_events.BinaryInput", "data": {"__stored__": value}}
    original = _request()
    original.parts += ModelRequest.ensure_request([{"__stored__": value}, lookalike]).parts
    await _store_once(store, "c1", [original])

    (loaded,) = await ChatEventLog(store).load_current("c1")

    assert _line(loaded) == _line(original)


async def test_a_missing_model_file_keeps_its_digest():
    store = FlakyStore()
    await _store_once(store, "c1", [_response()])
    store.failing = True

    (loaded,) = await ChatEventLog(store).load_current("c1")

    assert loaded.files[0].data == _noted_bytes(CLIP)
    assert loaded.files[0].metadata == {"filename": "a.mp4"}


async def test_a_missing_top_level_attachment_becomes_a_note():
    store = FlakyStore()
    await _store_once(store, "c1", [_bare()])
    store.failing = True

    (loaded,) = await ChatEventLog(store).load_current("c1")

    assert isinstance(loaded, TextInput)
    assert loaded.content == NOTE


@pytest.mark.parametrize("duplicate", [copy.copy, _round_trip])
@pytest.mark.parametrize("build", [_request, _response, _bare])
async def test_a_copy_made_while_an_attachment_was_missing_regains_it(build, duplicate):
    store, original = FlakyStore(), build()
    await _store_once(store, "c1", [original])
    log = ChatEventLog(store)

    store.failing = True
    (during,) = await log.load_current("c1")
    await log.persist("c1", [duplicate(during)])
    (record,) = await _records(store, "c1")
    store.failing = False

    assert record["stored"] == [hashlib.sha256(CLIP).hexdigest()]
    assert "ref" not in record
    (shown,) = await log.load_for_display("c1")
    assert event_ref(shown) == event_ref(original)
    (loaded,) = await log.load_current("c1")
    assert _line(loaded) == _line(original)
    assert event_ref(loaded) == event_ref(original)

    await log.persist("c1", [loaded])
    (saved,) = await _records(store, "c1")
    assert saved["ref"] == event_ref(original)


@pytest.mark.parametrize("display", [False, True])
async def test_a_reference_is_not_fixed_while_an_attachment_is_missing(display):
    store, original = FlakyStore(), _request()
    await _store_once(store, "c1", [original], ref=False)
    log = ChatEventLog(store)

    store.failing = True
    load = log.load_for_display if display else log.load_current
    await log.persist("c1", await load("c1"))
    (record,) = await _records(store, "c1")
    store.failing = False

    assert "ref" not in record
    assert event_ref((await log.load_current("c1"))[0]) == event_ref(original)


async def test_display_of_a_record_without_a_reference_has_the_full_reference():
    store, original = MemoryKnowledgeStore(), _request()
    await _store_once(store, "c1", [original], ref=False)

    (shown,) = await ChatEventLog(store).load_for_display("c1")

    assert shown.parts[1].data == b""
    assert event_ref(shown) == event_ref(original)


async def test_a_copy_with_one_of_two_attachments_missing_loses_neither():
    store = MemoryKnowledgeStore()
    original = _request()
    original.parts.append(_bare(OTHER))
    await _store_once(store, "c1", [original])
    path = media_root("c1") + hashlib.sha256(OTHER).hexdigest()
    encoded = await store.read(path)
    await store.delete(path)
    log = ChatEventLog(store)

    (during,) = await log.load_current("c1")
    await log.persist("c1", [copy.copy(during)])
    (record,) = await _records(store, "c1")
    await store.write(path, encoded)

    assert record["stored"] == [hashlib.sha256(OTHER).hexdigest()]
    (loaded,) = await log.load_current("c1")
    assert _line(loaded) == _line(original)


async def test_an_edited_copy_keeps_its_edit_and_regains_the_attachment():
    store, original = FlakyStore(), _request()
    await _store_once(store, "c1", [original])
    log = ChatEventLog(store)

    store.failing = True
    (during,) = await log.load_current("c1")
    edited = _round_trip(during)
    edited.parts[0] = TextInput("changed")
    await log.persist("c1", [edited])
    store.failing = False

    (loaded,) = await log.load_current("c1")
    assert loaded.parts[0].content == "changed"
    assert loaded.parts[1].data == CLIP


BAD_HASH = json.dumps(
    {
        "__event__": "ag2.events.input_events.BinaryInput",
        "media_type": "video/mp4",
        "data": {"__stored__": "../x"},
    }
)


@pytest.mark.parametrize("replaced", ["{not json", "[1]", '{"data": {}}', BAD_HASH])
async def test_a_malformed_note_is_left_as_it_is(replaced):
    store = MemoryKnowledgeStore()
    note = TextInput(NOTE, metadata={"assistant.replaced_part": replaced})
    event = ModelRequest([note])
    await ChatEventLog(store).persist("c1", [event])
    assert await _records(store, "c1") == [_line(event)]


async def test_an_event_without_notes_is_saved_as_the_plain_log_writes_it():
    store, plain = MemoryKnowledgeStore(), MemoryKnowledgeStore()
    lookalike = {"__bytes__": base64.b64encode(_noted_bytes(CLIP)).decode()}
    events = [_request(), _response(), _bare(), ModelRequest.ensure_request([lookalike])]
    await ChatEventLog(store).persist("c1", events)
    await EventLogWriter(plain).persist("c1", events)
    path = f"{LOG_PREFIX}c1.jsonl"
    assert await store.read(path) == await plain.read(path)


async def test_a_damaged_stored_attachment_is_written_again():
    store, original = MemoryKnowledgeStore(), _request()
    await _writer(store).persist("c1", [_request()])
    await store.write(media_root("c1") + hashlib.sha256(CLIP).hexdigest(), "bm90IHRoZSBjbGlw")

    await _writer(store).persist("c1", [original])

    (loaded,) = await ChatEventLog(store).load_current("c1")
    assert _line(loaded) == _line(original)


async def test_an_intact_stored_attachment_is_not_written_again():
    class SealedStore(MemoryKnowledgeStore):
        sealed = False

        async def write(self, path, content):
            if self.sealed and path.startswith("/media/"):
                raise OSError("sealed")
            await super().write(path, content)

    store = SealedStore()
    await _writer(store).persist("c1", [_request()])
    store.sealed = True
    await _writer(store).persist("c1", [_request("again")])
    (record,) = await _records(store, "c1")
    assert record["stored"] == [hashlib.sha256(CLIP).hexdigest()]


class Holder(BaseModel):
    extra: dict


DIGEST = hashlib.sha256(CLIP).hexdigest()
MARKER = {"__stored__": DIGEST}


def _with_data(data):
    return ModelRequest([_bare(), DataInput(data)])


LOOKALIKES = {
    "plain": lambda: _with_data(MARKER),
    "nested": lambda: _with_data({"a": [1, {"b": MARKER}]}),
    "tuple": lambda: _with_data((MARKER,)),
    "list value": lambda: _with_data({"__stored__": [DIGEST]}),
    "pydantic": lambda: _with_data(Holder(extra=MARKER)),
    "dataclass": lambda: ModelResponse(files=[BinaryResult(CLIP, MARKER)]),
    "tool result": lambda: ToolResultEvent(
        parent_id="t1", name="shot", result=ToolResult(MARKER, _bare())
    ),
}


@pytest.mark.parametrize("build", LOOKALIKES.values(), ids=LOOKALIKES)
async def test_user_data_with_the_marker_key_is_saved_inline(build):
    store, original = MemoryKnowledgeStore(), build()

    await _writer(store).persist("c1", [original])

    (record,) = await _records(store, "c1")
    assert "stored" not in record
    assert await store.list(media_root("c1")) == []
    (loaded,) = await ChatEventLog(store).load_current("c1")
    assert _line(loaded) == _line(original)
    assert event_ref(loaded) == event_ref(original)


def _two_clips():
    request = _request()
    request.parts.append(_bare(OTHER))
    return request


def _two_files():
    return ModelResponse(files=[BinaryResult(CLIP), BinaryResult(OTHER)])


@pytest.mark.parametrize("build", [_two_clips, _two_files])
async def test_a_copy_saved_by_the_writer_while_an_attachment_was_missing_loses_nothing(build):
    store, original = MemoryKnowledgeStore(), build()
    await _writer(store).persist("c1", [original])
    expected, reference = _line(original), event_ref(original)
    path = media_root("c1") + hashlib.sha256(OTHER).hexdigest()
    encoded = await store.read(path)
    await store.delete(path)

    (during,) = await ChatEventLog(store).load_current("c1")
    await _writer(store).persist("c1", [copy.copy(during)])
    (record,) = await _records(store, "c1")
    await store.write(path, encoded)

    assert record["stored"] == sorted(hashlib.sha256(data).hexdigest() for data in (CLIP, OTHER))
    assert "ref" not in record
    (loaded,) = await ChatEventLog(store).load_current("c1")
    assert _line(loaded) == expected
    assert event_ref(loaded) == reference


async def _writer_copy_during_outage(store, original):
    """Save ``original`` stored, then a copy of it loaded while attachments are unreadable."""
    await _writer(store).persist("c1", [original])
    store.failing = True
    (during,) = await ChatEventLog(store).load_current("c1")
    live = copy.copy(during)
    await ChatEventLog(store).persist("c1", [live])
    return live


@pytest.mark.parametrize("back", [False, True])
@pytest.mark.parametrize("build", [_request, _response, _bare, _two_clips])
async def test_history_shows_a_copy_with_a_missing_attachment_once(build, back):
    store = FlakyStore()
    live = await _writer_copy_during_outage(store, build())
    store.failing = not back
    log = ChatEventLog(store)

    (shown,) = await log.replay("c1", [live])

    (alone,) = await log.load_for_display("c1")
    assert event_ref(shown) == event_ref(alone)
    assert event_page([shown], 10).start == event_ref(alone)


@pytest.mark.parametrize("live_first", [False, True])
async def test_history_prefers_the_archived_event_over_a_copy_missing_its_attachment(live_first):
    store, original = FlakyStore(), _request()
    reference = event_ref(original)
    await _writer(store).persist("c1.dropped-1", [original])
    store.failing = True
    (during,) = await StoredMediaLog(store).load("c1.dropped-1")
    live = _round_trip(during)
    if live_first:
        await ChatEventLog(store).persist("c1", [live])

    (shown,) = await ChatEventLog(store).replay("c1", [live])

    assert event_ref(shown) == reference


async def test_two_different_events_missing_the_same_attachment_both_show():
    store = FlakyStore()
    await _writer(store).persist("c1", [_request("one"), _request("two")])
    store.failing = True
    live = [copy.copy(event) for event in await ChatEventLog(store).load_current("c1")]
    await ChatEventLog(store).persist("c1", live)

    shown = await ChatEventLog(store).replay("c1", live)

    assert [event.parts[0].content for event in shown] == ["one", "two"]


@pytest.mark.parametrize("writes", [False, True])
@pytest.mark.parametrize(
    "data",
    [
        MARKER,
        {"a": [1, {"b": MARKER}]},
        {"__event__": "ag2.events.input_events.BinaryInput", "data": MARKER},
    ],
)
async def test_user_data_naming_a_missing_attachment_stays_user_data(data, writes):
    store, original = FlakyStore(), _request()
    await _store_once(store, "c1", [original])
    store.failing = True
    (during,) = await ChatEventLog(store).load_current("c1")
    edited = copy.copy(during)
    edited.parts = [*during.parts, DataInput(data), _bare(OTHER)]
    await _writer(store, writes).persist("c1", [edited])
    store.failing = False

    (loaded,) = await ChatEventLog(store).load_current("c1")

    assert loaded.parts[1].data == CLIP
    assert loaded.parts[2].data == data
    assert loaded.parts[3].data == OTHER
    await ChatEventLog(store).persist("c1", [copy.copy(loaded)])
    (again,) = await ChatEventLog(store).load_current("c1")
    assert _line(again) == _line(loaded)


async def test_a_copy_with_a_note_and_a_new_attachment_is_checked_once():
    store = CountingStore()
    await _writer(store).persist("c1", [_two_clips()])
    path = media_root("c1") + hashlib.sha256(OTHER).hexdigest()
    encoded = await store.read(path)
    await store.delete(path)
    (during,) = await ChatEventLog(store).load_current("c1")
    live, log = copy.copy(during), _writer(store)
    await log.persist("c1", [live])
    first = await _records(store, "c1")
    store.reads.clear()

    await log.persist("c1", [live])

    assert [read for read in store.reads if read.startswith("/media/")] == []
    assert await _records(store, "c1") == first
    await log.persist("c2", [live])
    await store.write(path, encoded)
    await store.write(path.replace(media_root("c1"), media_root("c2")), encoded)
    for chat in ("c1", "c2"):
        (loaded,) = await log.load_current(chat)
        assert [part.data for part in loaded.parts[1:]] == [CLIP, OTHER]


async def test_a_reference_can_be_made_beside_data_that_looks_like_bytes():
    store, original = FlakyStore(), _with_data({"__bytes__": "not base64!"})
    live = await _writer_copy_during_outage(store, original)
    (shown,) = await ChatEventLog(store).replay("c1", [live])
    assert event_ref(shown) == event_ref(live)


def _clips(events):
    parts = [part for event in events for part in getattr(event, "parts", [])]
    return [part.data for part in parts if isinstance(part, BinaryInput)]


async def test_a_compaction_with_an_unreadable_attachment_loses_nothing():
    store, stream = FlakyStore(), MemoryStream()
    log, asked = _writer(store), _request("describe the clip")
    reference = event_ref(asked)
    old = ModelRequest([TextInput("old " + "x" * 20_000)])
    replies = [ModelResponse(ModelMessage(text)) for text in ("fine", "a clip")]
    await log.persist(stream.id, [old, replies[0], asked, replies[1]])
    knowledge = build_compaction_config(max_tokens=4_000, store=store, store_media=True)

    async def times_shown(live):
        shown = await log.replay(stream.id, await live.history.get_events())
        return [event_ref(event) for event in shown].count(reference), len(
            [e for e in shown if "describe the clip" in str(getattr(e, "parts", ""))]
        )

    store.failing = True
    await stream.history.replace(await log.load_current(stream.id))
    config = CheckpointTestConfig("compacted")
    await compacting_agent(config, knowledge).ask("go on", stream=stream)
    events = list(await stream.history.get_events())
    await log.persist(stream.id, events)
    assert any(isinstance(event, CompactionSummary) for event in events)
    assert await times_shown(stream) == (1, 1)
    store.failing = False

    restarted = MemoryStream(id=stream.id)
    await restarted.history.replace(await log.load_current(stream.id))
    assert await times_shown(restarted) == (1, 1)
    record = await load_checkpoint(store, stream.id)
    assert _clips(await StoredMediaLog(store).load(record.source_log)) == [CLIP]


@pytest.mark.parametrize("back", [True, False])
async def test_a_checkpoint_regains_its_requests_attachment_within_the_turn(back):
    store, stream = FlakyStore(), MemoryStream()
    await _writer(store).persist(stream.id, [_request("describe the clip")])
    store.failing = True
    (during,) = await ChatEventLog(store).load_current(stream.id)

    @tool
    def work(text: str) -> str:
        return "worked"

    @tool
    def recover() -> str:
        store.failing = not back
        return "recovered"

    rounds = [
        ToolCallEvent(name="work", arguments=json.dumps({"text": str(n) * 10_000}))
        for n in range(6)
    ]
    config = CheckpointTestConfig(*rounds, ToolCallEvent(name="recover"), "done")
    limits = CompactionLimits(max_tokens=12_000, media_retry_seconds=0)
    knowledge = build_compaction_config(limits=limits, store=store, store_media=True)
    agent = compacting_agent(config, knowledge, tools=[work, recover])

    await agent.ask(*during.parts, stream=stream)

    record = await load_checkpoint(store, stream.id)
    assert NOTE in json.dumps(record.latest_request)
    turns = [r[0] for r in config.requests if r[2].get("response_schema") is not CHECKPOINT_SCHEMA]
    assert isinstance(turns[-2][0], CompactionSummary)
    assert _clips(turns[-2]) == []
    assert _clips(turns[-1]) == ([CLIP] if back else [])
    assert _clips(await stream.history.get_events()) == ([CLIP] if back else [])


@pytest.mark.parametrize("damage", [None, "bm90IHRoZSBjbGlw"])
async def test_a_missing_attachment_is_not_read_again_before_every_model_call(damage, caplog):
    store, stream = CountingStore(), MemoryStream()
    await _writer(store).persist(stream.id, [_request("describe the clip")])
    path = media_root(stream.id) + hashlib.sha256(CLIP).hexdigest()
    await store.delete(path)
    if damage is not None:
        await store.write(path, damage)
    (during,) = await ChatEventLog(store).load_current(stream.id)

    @tool
    def work(text: str) -> str:
        return "worked"

    rounds = [
        ToolCallEvent(name="work", arguments=json.dumps({"text": str(n) * 10_000}))
        for n in range(6)
    ]
    rounds += [ToolCallEvent(name="work", arguments=json.dumps({"text": "x"})) for _ in range(5)]
    config = CheckpointTestConfig(*rounds, "done")
    limits = CompactionLimits(max_tokens=12_000, media_retry_seconds=3_600)
    knowledge = build_compaction_config(limits=limits, store=store, store_media=True)
    agent = compacting_agent(config, knowledge, tools=[work])
    store.reads.clear()
    caplog.clear()

    with caplog.at_level("WARNING", logger="assistant.event_log"):
        await agent.ask(*during.parts, stream=stream)

    record = await load_checkpoint(store, stream.id)
    assert NOTE in json.dumps(record.latest_request)
    assert store.reads.count(path) == 2
    assert caplog.text.count("the chat continues without it") == 1


@pytest.mark.parametrize("live_first", [False, True])
async def test_history_shows_the_saved_event_over_a_loaded_one_with_a_note(live_first):
    store, original = FlakyStore(), _request()
    await _writer(store).persist("c1", [original])
    store.failing = True
    (live,) = await ChatEventLog(store).load_current("c1")
    store.failing = False
    (saved,) = await ChatEventLog(store).load_current("c1")

    (shown,) = unique_events([live, saved] if live_first else [saved, live])
    (replayed,) = await ChatEventLog(store).replay("c1", [live])

    assert _attachments(shown) == [CLIP]
    assert isinstance(replayed.parts[1], BinaryInput)
    assert event_ref(replayed) == event_ref(original)
