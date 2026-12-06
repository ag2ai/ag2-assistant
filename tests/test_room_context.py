"""Bound room data reaches inference without entering the user transcript or profile."""

import asyncio
import copy
import json
import time
from pathlib import Path
from uuid import UUID

import httpx2
import pytest
from acp.schema import AudioContentBlock, ImageContentBlock, ResourceContentBlock
from ag2 import Agent, tool
from ag2.acp import ACPAgent, SessionConfig
from ag2.acp.testing import connect, duplex_acp_config
from ag2.assembly import AssemblerMiddleware
from ag2.config import OpenAICompletionsConfig, OpenAIResponsesConfig
from ag2.config.gemini.mappers import convert_messages as gemini_messages
from ag2.config.openai.mappers import convert_messages, events_to_responses_input
from ag2.events import (
    BinaryInput,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextInput,
    render_for_prompt,
)
from ag2.knowledge import MemoryKnowledgeStore
from ag2.middleware import HaltCheckMiddleware, Middleware
from ag2.policies import AlertPolicy, ConversationPolicy
from ag2.stream import MemoryStream
from fast_depends.pydantic import PydanticSerializer
from pydantic import BaseModel

from assistant.acp.chats import ChatBackedStorage, ChatTrackingACPAgent
from assistant.acp.room_context_validation import validate_room_context
from assistant.agent import _build_middleware, create_agent
from assistant.compaction import (
    CHECKPOINT_SCHEMA,
    CompactingAgent,
    CompactionSession,
    ContextBudgetError,
    load_checkpoint,
    request_tokens,
)
from assistant.config import Config
from assistant.gateway.core import Gateway
from assistant.gateway.history import ChatEventLog
from assistant.memory import (
    PROFILE_PATH,
    build_compaction_config,
    build_knowledge_config,
    build_profile_store,
    knowledge_plugin,
)
from assistant.middleware import LLMRetryMiddleware
from assistant.peers import PeerStore
from assistant.room_context import (
    CONTENT_META_KEY,
    PREPARED_META_KEY,
    TASK_META_KEY,
    RoomContextMiddleware,
    RoomContextSession,
    TransientRoomContextInput,
    prepare_room_context,
)
from tests.support.apps import compacting_agent
from tests.support.fakes import CheckpointTestConfig, checkpoint_json, text_block

GOLDEN = json.loads((Path(__file__).parent / "fixtures/room-context-v1.json").read_text())
NOW = 1730000100


def model_text(events):
    return "\n".join(
        "\n".join(part.content for part in event.parts if hasattr(part, "content"))
        if isinstance(event, ModelRequest)
        else render_for_prompt(event)
        for event in events
    )


def fresh_task(now: int | None = None):
    task = copy.deepcopy(GOLDEN)
    now = int(time.time()) if now is None else now
    for value in (task["room_context"], task["room_context_binding"]):
        value.update(observed_at=now, expires_at=now + 1800)
    return task


def blocks(task):
    facts = {
        "task_id": task["id"],
        "room_id": task["channel_id"],
        "source_message_id": task["source_message_id"],
        "access_tier": task["access_tier"],
        "agent_id": task["agent_mxid"],
    }
    ask = text_block(task["task"])
    ask.field_meta = {TASK_META_KEY: facts}
    reference = text_block("DISPLAY TEXT MUST NOT BECOME THE REQUEST")
    reference.field_meta = {
        CONTENT_META_KEY: {"binding": task["room_context_binding"], "context": task["room_context"]}
    }
    return [ask, reference]


def test_validation_checks_bytes_scope_policy_and_exact_shapes():
    emoji = json.loads((Path(__file__).parent / "fixtures/room-context-emoji-v1.json").read_text())
    assert validate_room_context(emoji, now=NOW)
    packet = validate_room_context(copy.deepcopy(GOLDEN), now=NOW)
    assert packet and packet["messages"][0]["body"].endswith("blue fox.")
    for field in ("task_id", "room_id", "access_tier", "anchor_event_id"):
        task = copy.deepcopy(GOLDEN)
        task["room_context"][field] = "wrong"
        assert validate_room_context(task, now=NOW) is None
    for section, field, value in (
        ("room_context", "schema_version", True),
        ("room_context", "extra", True),
        ("room_context_binding", "extra", True),
        ("room_context", "room", {"name": "🦊" * 513}),
        ("room_context", "readme", {"text": "🦊" * 8192, "content_hash": "h", "truncated": False}),
    ):
        task = copy.deepcopy(GOLDEN)
        task[section][field] = value
        assert validate_room_context(task, now=NOW) is None
    for value in ("\ud800", "🦊" * 2049):
        task = copy.deepcopy(GOLDEN)
        task["room_context"]["messages"][0]["body"] = value
        assert validate_room_context(task, now=NOW) is None
    task = copy.deepcopy(GOLDEN)
    task["room_context"]["messages"][0]["body"] = "🦊" * 2048
    assert validate_room_context(task, now=NOW)
    task["room_context"]["messages"][0]["origin_server_ts"] = 9007199254740992
    assert validate_room_context(task, now=NOW) is None
    assert validate_room_context(copy.deepcopy(GOLDEN), agent_id="@wrong", now=NOW) is None
    assert validate_room_context(copy.deepcopy(GOLDEN), now=1730001800) is None
    task = copy.deepcopy(GOLDEN)
    task["room_context"]["visibility"] = task["room_context_binding"]["visibility"] = "mentions"
    assert validate_room_context(task, now=NOW) is None
    task["room_context"]["messages"][0]["selection"] = "mention"
    assert validate_room_context(task, now=NOW)


def test_optional_room_category_is_a_bounded_unicode_string():
    for category in ("", "Research", "x" * 256, "🦊" * 256):
        task = copy.deepcopy(GOLDEN)
        task["room_context"]["room"]["category"] = category
        packet = validate_room_context(task, now=NOW)
        assert packet is not None
        assert packet["room"]["category"] == category
    for category in ("x" * 257, "🦊" * 257, None, True, 1, [], {}, "\ud800", "bad\x00"):
        task = copy.deepcopy(GOLDEN)
        task["room_context"]["room"]["category"] = category
        assert validate_room_context(task, now=NOW) is None
    task = copy.deepcopy(GOLDEN)
    task["room_context"]["room"]["category"] = "Research"
    task["room_context"]["room"]["unknown"] = "Rejected"
    assert validate_room_context(task, now=NOW) is None


async def test_real_acp_keeps_packet_and_derived_outputs_out_of_profile_and_stored_request(paths):
    config = CheckpointTestConfig("Derived answer mentions blue fox")
    profile = MemoryKnowledgeStore()
    knowledge = build_knowledge_config(
        store=profile,
        aggregate_config=CheckpointTestConfig("PROFILE MUST NOT CHANGE"),
        every_n_turns=1,
    )
    await profile.write(PROFILE_PATH, "Original profile")
    agent = CompactingAgent(
        "room-test",
        config=config,
        plugins=[knowledge_plugin(knowledge)],
        middleware=[Middleware(RoomContextMiddleware)],
    )
    storage = ChatBackedStorage(paths=paths, data_dir=paths.root / "data", profile="test")
    served = ChatTrackingACPAgent(
        agent,
        sessions=SessionConfig(storage=storage, retain_history=True),
        chat_storage=storage,
        connection_id="room-test",
    )
    task = fresh_task()
    task["room_context"]["room"]["category"] = "Transient research category"
    async with connect(served) as (client, _recorder):
        session = await client.new_session(cwd=".")
        result = await client.prompt(session_id=session.session_id, prompt=blocks(task))
        assert result.stop_reason == "end_turn"
        # A later reply may still derive from room-specific assistant output.
        await client.prompt(session_id=session.session_id, prompt=[text_block("continue")])
    inputs = config.requests[0][0]
    text = model_text(inputs)
    assert "blue fox" in text and GOLDEN["task"] in text
    assert "Transient research category" in text
    assert "DISPLAY TEXT MUST NOT BECOME" not in text
    assert await profile.read(PROFILE_PATH) == "Original profile"
    history = list(await storage.get_history(UUID(session.session_id)))
    requests = [event for event in history if isinstance(event, ModelRequest)]
    assert [model_text([event]) for event in requests] == [GOLDEN["task"], "continue"]
    assert any(isinstance(event, RoomContextSession) for event in history)
    serialized = "\n".join(json.dumps(event.to_dict()) for event in history)
    assert "Launch target: Friday" not in serialized
    assert "Transient research category" not in serialized
    assert "room_context_binding" not in serialized
    restarted_storage = ChatBackedStorage(paths=paths, data_dir=paths.root / "data", profile="test")
    restarted_agent = CompactingAgent(
        "room-test",
        config=CheckpointTestConfig("restarted derived answer"),
        plugins=[knowledge_plugin(knowledge)],
        middleware=[Middleware(RoomContextMiddleware)],
    )
    restarted = ChatTrackingACPAgent(
        restarted_agent,
        sessions=SessionConfig(storage=restarted_storage, retain_history=True),
        chat_storage=restarted_storage,
        connection_id="room-test",
    )
    async with connect(restarted) as (client, _recorder):
        await client.load_session(session_id=session.session_id, cwd=".")
        await client.prompt(
            session_id=session.session_id, prompt=[text_block("continue after restart")]
        )
    assert await profile.read(PROFILE_PATH) == "Original profile"


@pytest.mark.parametrize("legacy_projection", [False, True], ids=["mirrored", "legacy"])
async def test_gateway_continuation_does_not_learn_from_room_context_chat(paths, legacy_projection):
    cfg = Config.for_paths(paths)
    cfg.gateway.chat_titles = False
    cfg.memory.aggregate_every_n_turns = 1
    cfg.memory.compact_max_tokens = 12000
    model = CheckpointTestConfig("Gateway answer")
    aggregate = CheckpointTestConfig(
        ModelResponse(ModelMessage("Existing profile\nClean preference"), model="profile-extractor")
    )
    cfg.llm.aggregate_model = "profile-extractor"

    def models(_cfg, model_name=None):
        return aggregate if model_name == cfg.llm.aggregate_model else model

    async def open_gateway():
        gateway = Gateway(config=cfg, model_factory=models)
        await gateway.start()
        return gateway

    profile = build_profile_store(cfg.data_dir / "profile.db")
    await profile.write(PROFILE_PATH, "Existing profile")
    gateway = await open_gateway()

    async def legacy_mirror(chat_id, event):
        if not isinstance(event, RoomContextSession):
            await gateway.emit_event(chat_id, event)

    def server(mirror):
        storage = ChatBackedStorage(
            paths=paths, data_dir=cfg.data_dir, profile=cfg.data_dir.name, mirror=mirror
        )
        return ChatTrackingACPAgent(
            CompactingAgent(
                "room-test",
                config=CheckpointTestConfig("Derived answer " + "fox " * 14000),
                middleware=[Middleware(RoomContextMiddleware)],
            ),
            sessions=SessionConfig(storage=storage, retain_history=True),
            chat_storage=storage,
            connection_id="room-test",
        )

    async with connect(server(legacy_mirror if legacy_projection else gateway.emit_event)) as (
        client,
        _recorder,
    ):
        session = await client.new_session(cwd=".")
        await client.prompt(session_id=session.session_id, prompt=blocks(fresh_task()))
    chat_id = (await gateway.list_chats())[0]["chat_id"]
    await gateway.close()

    gateway = await open_gateway()
    try:
        before = await gateway.replay_events(chat_id)
        assert any(isinstance(event, RoomContextSession) for event in before) != legacy_projection
        if not legacy_projection:
            resumed = server(gateway.emit_event)
            async with connect(resumed) as (client, _recorder):
                await client.load_session(session_id=session.session_id, cwd=".")
                await client.prompt(session_id=session.session_id, prompt=[text_block("continue")])
                await resumed.sessions.close(session.session_id)
        assert await gateway.send_message("Continue in the Gateway", chat_id) == "Gateway answer"
        assert await gateway.send_message("A clean preference", "clean") == "Gateway answer"
        async with asyncio.timeout(5):
            while await profile.read(PROFILE_PATH) != "Existing profile\nClean preference":
                await asyncio.sleep(0.01)

        replay = await gateway.replay_events(chat_id)
        current = await (await gateway.stream_for(chat_id)).history.get_events()
        assert any(isinstance(event, RoomContextSession) for event in current) != legacy_projection
        assert any("Derived answer" in render_for_prompt(event) for event in replay)
        assert "Launch target: Friday" not in model_text(replay)
        assert any(
            request[2].get("response_schema") is CHECKPOINT_SCHEMA for request in model.requests
        )
        extracted = [model_text(events) for events, _prompt, _opts in aggregate.requests]
        assert extracted and all("Derived answer" not in text for text in extracted)
        assert all(
            "Continue in the Gateway" not in text and "A clean preference" in text
            for text in extracted
        )
        assert all("Existing profile" in text for text in extracted)
        if legacy_projection:
            resumed = server(gateway.emit_event)
            async with connect(resumed) as (client, _recorder):
                await client.load_session(session_id=session.session_id, cwd=".")
                await resumed.sessions.close(session.session_id)
            assert any(
                isinstance(event, RoomContextSession)
                for event in await gateway.replay_events(chat_id)
            )
    finally:
        await gateway.close()
        profile.close()


@pytest.mark.parametrize("recover_on_close", [False, True], ids=["fallback", "retry"])
async def test_acp_close_preserves_exclusion_after_gateway_projection_failure(
    paths, recover_on_close
):
    cfg = Config.for_paths(paths)
    cfg.gateway.chat_titles = False
    cfg.memory.aggregate_every_n_turns = 1
    cfg.llm.aggregate_model = "profile-extractor"
    model = CheckpointTestConfig("Gateway answer")
    aggregate = CheckpointTestConfig(
        ModelResponse(ModelMessage("Initial profile\nClean preference"), model="profile-extractor")
    )
    fail_projection = True

    class FailingProjectionLog(ChatEventLog):
        async def persist(self, stream_id, events):
            if fail_projection and any(isinstance(event, RoomContextSession) for event in events):
                raise OSError("synthetic Chat log write failure")
            await super().persist(stream_id, events)

    def models(_cfg, model_name=None):
        return aggregate if model_name == cfg.llm.aggregate_model else model

    def storage(mirror=None):
        return ChatBackedStorage(
            paths=paths, data_dir=cfg.data_dir, profile=cfg.data_dir.name, mirror=mirror
        )

    profile = build_profile_store(cfg.data_dir / "profile.db")
    await profile.write(PROFILE_PATH, "Initial profile")
    peers = PeerStore(paths)
    peers.select_profile("channel", "older-peer", cfg.data_dir.name, platform="telegram")
    gateway = Gateway(config=cfg, model_factory=models, chat_log_factory=FailingProjectionLog)
    await gateway.start()
    try:
        backing = storage(gateway.emit_event)
        served = ChatTrackingACPAgent(
            CompactingAgent(
                "room-test",
                config=CheckpointTestConfig("Derived answer"),
                middleware=[Middleware(RoomContextMiddleware)],
            ),
            sessions=SessionConfig(storage=backing, retain_history=True),
            chat_storage=backing,
            connection_id="room-test",
        )
        async with connect(served) as (client, _recorder):
            session = await client.new_session(cwd=".")
            reply = await client.prompt(session_id=session.session_id, prompt=blocks(fresh_task()))
            assert reply.stop_reason == "end_turn"
            chat_id = (await gateway.list_chats())[0]["chat_id"]
            assert (await gateway.transcript(chat_id))[-1]["text"] == "Derived answer"
            peers.attach("channel", "older-peer", chat_id)
            fail_projection = not recover_on_close
            await served.sessions.close(session.session_id)
        assert not list(await storage().get_history(UUID(session.session_id)))
        peers.attach("room-test", session.session_id, "acp-clean")
    finally:
        await gateway.close()

    restarted = Gateway(config=cfg, model_factory=models)
    await restarted.start()
    try:
        replay = await restarted.replay_events(chat_id)
        assert any(isinstance(event, RoomContextSession) for event in replay) == recover_on_close
        assert await restarted.send_message("Continue the room chat", chat_id) == "Gateway answer"
        assert await restarted.send_message("Clean preference", "acp-clean") == "Gateway answer"
        async with asyncio.timeout(5):
            while await profile.read(PROFILE_PATH) != "Initial profile\nClean preference":
                await asyncio.sleep(0.01)
        extracted = [model_text(events) for events, _prompt, _opts in aggregate.requests]
        assert extracted and all("Clean preference" in text for text in extracted)
        assert all("Continue the room chat" not in text for text in extracted)
    finally:
        await restarted.close()
        profile.close()


async def test_invalid_or_payload_only_acp_context_never_replaces_the_actual_ask(paths):
    config = CheckpointTestConfig("ok")
    agent = CompactingAgent("test", config=config, middleware=[Middleware(RoomContextMiddleware)])
    storage = ChatBackedStorage(paths=paths, data_dir=paths.root / "data", profile="test")
    served = ChatTrackingACPAgent(
        agent, sessions=SessionConfig(storage=storage), chat_storage=storage, connection_id="test"
    )
    task = fresh_task()
    task["room_context"]["room_id"] = "!wrong"
    async with connect(served) as (client, recorder):
        empty_session = await client.new_session(cwd=".")
        await client.prompt(session_id=empty_session.session_id, prompt=[blocks(task)[1]])
        assert not recorder.updates_for(empty_session.session_id)
        assert not list(await storage.get_history(UUID(empty_session.session_id)))
        session = await client.new_session(cwd=".")
        await client.prompt(session_id=session.session_id, prompt=blocks(task))
    text = model_text(config.requests[0][0])
    assert GOLDEN["task"] in text and "unavailable" in text
    assert "blue fox" not in text


@pytest.mark.parametrize("kind", ["image", "resource"])
async def test_marked_acp_prompt_preserves_an_attachment_only_request(paths, kind):
    cfg = Config.for_paths(paths)
    config = CheckpointTestConfig("Received the attachment")
    gateway = Gateway(config=cfg, memory=False)
    storage = ChatBackedStorage(
        paths=paths, data_dir=cfg.data_dir, profile=cfg.data_dir.name, mirror=gateway.emit_event
    )
    served = ChatTrackingACPAgent(
        CompactingAgent("test", config=config, middleware=[Middleware(RoomContextMiddleware)]),
        sessions=SessionConfig(storage=storage, retain_history=True),
        chat_storage=storage,
        connection_id="test",
    )
    ask, reference = blocks(fresh_task())
    uri = "https://example.test/attachment"
    content = (
        ImageContentBlock(data="YWJj", mime_type="image/png", field_meta=ask.field_meta)
        if kind == "image"
        else ResourceContentBlock(name="attachment", uri=uri, field_meta=ask.field_meta)
    )
    await gateway.start()
    try:
        async with connect(served) as (client, recorder):
            session = await client.new_session(cwd=".")
            empty = AudioContentBlock(data="", mime_type="audio/wav")
            malformed = ImageContentBlock(data="A", mime_type="image/png")
            await client.prompt(session_id=session.session_id, prompt=[empty, malformed, reference])
            assert not recorder.updates_for(session.session_id)
            assert await gateway.list_chats() == []
            await client.prompt(
                session_id=session.session_id, prompt=[content, malformed, reference]
            )
            assert "Received the attachment" in str(recorder.updates_for(session.session_id))

        chat_id = (await gateway.list_chats())[0]["chat_id"]
        replay = await gateway.replay_events(chat_id)
        requests = [event for event in replay if isinstance(event, ModelRequest)]
        assert len(requests) == 1
        [part] = requests[0].parts
        if kind == "image":
            assert isinstance(part, BinaryInput) and part.data == b"abc"
        else:
            assert isinstance(part, TextInput) and uri in part.content
        assert any(
            part in event.parts
            for event in config.requests[0][0]
            if isinstance(event, ModelRequest)
        )
        assert "blue fox" in model_text(
            [e for e in config.requests[0][0] if isinstance(e, TransientRoomContextInput)]
        )
        assert "Launch target: Friday" not in str(replay)
        assert "DISPLAY TEXT MUST NOT BECOME" not in str(await gateway.transcript(chat_id))
    finally:
        await gateway.close()


@pytest.mark.parametrize("first_marked", [True, False], ids=["new-peer", "reused-peer"])
@pytest.mark.parametrize("compact", [False, True], ids=["native", "budgeted"])
async def test_outbound_acp_peer_gets_real_asks_without_transient_reference(
    paths, first_marked, compact
):
    peer_model = CheckpointTestConfig("remote answer")
    peer = ACPAgent(Agent("outbound-peer", config=peer_model))
    cfg = Config.for_paths(paths)
    cfg.llm.provider = "codex"
    cfg.llm.call_retries = 0
    cfg.memory.stub_tool_results_after_idle_s = 0
    task = fresh_task()
    async with duplex_acp_config(peer.bind, expose_tools=False, cwd=cfg.workspace_dir) as outbound:
        agent = create_agent(
            cfg, memory=False, skills=False, compact=compact, default_model=outbound
        )
        storage = ChatBackedStorage(paths=paths, data_dir=cfg.data_dir, profile="test")
        served = ChatTrackingACPAgent(
            agent,
            sessions=SessionConfig(storage=storage, retain_history=True),
            chat_storage=storage,
            connection_id="test",
        )
        async with connect(served) as (client, recorder):
            session = await client.new_session(cwd=".")
            for i, ask in enumerate(("first real ask", "second real ask", "third real ask")):
                task["task"] = ask
                prompt = blocks(task) if i == (0 if first_marked else 1) else [text_block(ask)]
                result = await client.prompt(session_id=session.session_id, prompt=prompt)
                assert result.stop_reason == "end_turn"
            assert "remote answer" in str(recorder.updates_for(session.session_id))

    peer_history = model_text(peer_model.requests[-1][0])
    for ask in ("first real ask", "second real ask", "third real ask"):
        assert peer_history.count(ask) == 1
    assert "blue fox" not in peer_history
    assert "room context" not in peer_history.lower()
    assert "Current assistant instructions:" in peer_history


async def test_transient_context_is_budgeted_and_not_compacted_into_checkpoint_sources():
    task = fresh_task()
    _cleaned, prepared = prepare_room_context(blocks(task))
    stream = MemoryStream()
    source = []
    for i in range(8):
        source.append(ModelRequest.ensure_request([f"history {i} " + "x" * 4000]))
    await stream.history.replace(source)
    config = CheckpointTestConfig("done")
    knowledge = build_compaction_config(max_tokens=4000)
    agent = compacting_agent(config, knowledge, middleware=[Middleware(RoomContextMiddleware)])
    await agent.ask(
        task["task"], stream=stream, variables={"acp.meta": {PREPARED_META_KEY: prepared}}
    )
    ordinary = [
        request
        for request in config.requests
        if request[2].get("response_schema") is not CHECKPOINT_SCHEMA
    ]
    messages, prompt, options = ordinary[0]
    assert "blue fox" in model_text(messages)
    assert request_tokens(messages, prompt, options["tools"]) <= 4000
    references = [event for event in messages if isinstance(event, TransientRoomContextInput)]
    ordinary_events = [
        event for event in messages if not isinstance(event, TransientRoomContextInput)
    ]
    reference_chars = sum(len(part.content) for event in references for part in event.parts)
    assert (
        request_tokens(messages, prompt, options["tools"])
        - request_tokens(ordinary_events, prompt, options["tools"])
        >= reference_chars // 4
    )

    record = await load_checkpoint(knowledge.store, stream.id)
    assert record is not None
    assert "blue fox" not in record.model_dump_json()
    assert any(isinstance(event, RoomContextSession) for event in await stream.history.get_events())
    summaries = [
        request
        for request in config.requests
        if request[2].get("response_schema") is CHECKPOINT_SCHEMA
    ]
    assert all("blue fox" not in str(request[0]) for request in summaries)


@pytest.mark.parametrize("compaction", [False, True], ids=["retry", "compaction"])
@pytest.mark.parametrize("invocation_config", [False, True], ids=["constructor", "invocation"])
async def test_expired_context_is_removed_before_provider_attempt(compaction, invocation_config):
    now = NOW
    task = fresh_task(now)
    expiry = now + 1
    for value in (task["room_context"], task["room_context_binding"]):
        value["expires_at"] = expiry
    _cleaned, prepared = prepare_room_context(blocks(task), clock=lambda: now)
    assert prepared is not None and prepared.task is not None
    seen = []

    async def expire(_delay=0):
        nonlocal now
        now = expiry
        await asyncio.sleep(0)

    async def before_call(messages, context, options):
        summary = options.get("response_schema") is CHECKPOINT_SCHEMA
        text = model_text(messages)
        seen.append((summary, text, now >= expiry))
        if summary:
            await expire()
        elif not compaction and "blue fox" in text:
            raise ConnectionError("transient scripted provider failure")

    config = CheckpointTestConfig("done", before_call=before_call)
    middleware = [
        Middleware(RoomContextMiddleware),
        LLMRetryMiddleware(1, base_delay=0, sleep=expire),
    ]
    stream = MemoryStream()
    if compaction:
        await stream.history.replace(
            [ModelRequest.ensure_request([f"history {i} " + "x" * 4000]) for i in range(8)]
        )
        knowledge = build_compaction_config(max_tokens=4000)
        agent = compacting_agent(config, knowledge, middleware=middleware)
    else:
        agent = CompactingAgent("room-test", config=config, middleware=middleware)
    reply = await agent.ask(
        task["task"],
        stream=stream,
        config=config if invocation_config else None,
        variables={"acp.meta": {PREPARED_META_KEY: prepared}},
    )
    assert reply.body == "done"

    ordinary = [(text, expired) for summary, text, expired in seen if not summary]
    if compaction:
        assert any(summary for summary, _text, _expired in seen)
        assert all("blue fox" not in text for summary, text, _expired in seen if summary)
        record = await load_checkpoint(knowledge.store, stream.id)
        assert record is not None and "blue fox" not in record.model_dump_json()
        assert len(ordinary) == 1
    else:
        assert len(ordinary) == 2
        assert "blue fox" in ordinary[0][0] and not ordinary[0][1]
    assert ordinary[-1][1]
    assert "blue fox" not in ordinary[-1][0]
    assert "unavailable" in ordinary[-1][0]
    assert all(task["task"] in text for text, _expired in ordinary)
    durable = "\n".join(json.dumps(event.to_dict()) for event in await stream.history.get_events())
    assert "Launch target: Friday" not in durable
    assert "room_context_binding" not in durable


def openai_response(text):
    return httpx2.Response(
        200,
        json={
            "id": "resp-test",
            "object": "response",
            "model": "test-model",
            "status": "completed",
            "output": [
                {
                    "id": "msg-test",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": text, "annotations": []}],
                }
            ],
        },
    )


@pytest.mark.parametrize("provider_api", ["responses", "completions"])
@pytest.mark.parametrize("invocation_config", [False, True], ids=["constructor", "invocation"])
async def test_marked_openai_attempts_revalidate_before_retry(provider_api, invocation_config):
    now = NOW
    task = fresh_task(now)
    expiry = now + 1
    for value in (task["room_context"], task["room_context_binding"]):
        value["expires_at"] = expiry
    _, prepared = prepare_room_context(blocks(task), clock=lambda: now)
    requests = []
    sdk_retries = []

    async def expire(_delay):
        nonlocal now
        now = expiry

    def respond(request):
        requests.append(json.loads(request.content))
        sdk_retries.append(request.headers["x-stainless-retry-count"])
        if len(requests) in (1, 3):
            return httpx2.Response(500, headers={"retry-after-ms": "1"}, json={"error": "retry"})
        if provider_api == "responses":
            return openai_response("done")
        return httpx2.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 0,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "done"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as network:
        config_type = (
            OpenAIResponsesConfig if provider_api == "responses" else OpenAICompletionsConfig
        )
        provider = config_type(
            model="test-model", api_key="test", max_retries=1, http_client=network
        )
        agent = compacting_agent(
            provider,
            build_compaction_config(max_tokens=12000),
            middleware=[LLMRetryMiddleware(1, base_delay=0, sleep=expire)],
        )
        reply = await agent.ask(
            task["task"],
            config=provider if invocation_config else None,
            variables={"acp.meta": {PREPARED_META_KEY: prepared}},
        )
        assert reply.body == "done"
        plain = await agent.ask("Ordinary question", config=provider if invocation_config else None)
        assert plain.body == "done"

    first, retried, unmarked, unmarked_retry = requests
    assert sdk_retries == ["0", "0", "0", "1"]
    assert "blue fox" in str(first)
    assert "blue fox" not in str(retried) and "unavailable" in str(retried)
    assert task["task"] in str(retried)
    assert unmarked == unmarked_retry
    assert "unavailable" not in str(unmarked)
    if provider_api == "responses":
        assert first["store"] is False and retried["store"] is False
        assert "reasoning.encrypted_content" in retried["include"]
        assert unmarked["store"] is True


@pytest.mark.parametrize("invocation_config", [False, True], ids=["constructor", "invocation"])
async def test_openai_responses_storage_is_restricted_for_marked_checkpoints(invocation_config):
    task = fresh_task()
    _, prepared = prepare_room_context(blocks(task))
    derived_answer = "Details derived from an earlier room turn"
    requests = []

    def respond(request):
        payload = json.loads(request.content)
        checkpoint = payload.get("text", {}).get("format", {}).get("type") == "json_schema"
        requests.append((checkpoint, payload))
        return openai_response(checkpoint_json() if checkpoint else "done")

    async def turn(agent, config, *, marked):
        stream = MemoryStream()
        first_reply = derived_answer if marked else "Earlier ordinary answer"
        await stream.history.replace(
            [
                ModelRequest.ensure_request(["Earlier question"]),
                ModelResponse(ModelMessage(first_reply)),
                *[ModelRequest.ensure_request([f"history {i} " + "x" * 4000]) for i in range(8)],
            ]
        )
        reply = await agent.ask(
            task["task"] if marked else "Ordinary question",
            stream=stream,
            config=config if invocation_config else None,
            variables={"acp.meta": {PREPARED_META_KEY: prepared}} if marked else None,
        )
        assert reply.body == "done"

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as network:
        provider = OpenAIResponsesConfig(
            model="test-model", api_key="test", store=True, http_client=network
        )
        agent = compacting_agent(provider, build_compaction_config(max_tokens=4000))
        await turn(agent, provider, marked=True)
        marked = requests[:]
        requests.clear()
        await turn(agent, provider, marked=False)

    for calls in (marked, requests):
        assert len(calls) > 1 and calls[-1][0] is False
        assert all(checkpoint for checkpoint, _ in calls[:-1])
    assert any(derived_answer in str(payload["input"]) for _, payload in marked[:-1])
    assert "blue fox" in str(marked[-1][1]["input"])
    assert all(payload["store"] is False for _, payload in marked)
    assert all(payload["store"] is True for _, payload in requests)


@pytest.mark.parametrize("status", ["partial", "denied", "invalid"])
async def test_provider_guidance_prefers_briefing_and_limits_targeted_mcp_reads(status):
    task = fresh_task()
    if status == "denied":
        task["room_context"]["status"] = "denied"
        for section in ("room", "readme", "members", "messages"):
            task["room_context"].pop(section, None)
    elif status == "invalid":
        task["room_context"]["room_id"] = "!wrong"
    _cleaned, prepared = prepare_room_context(blocks(task))
    config = CheckpointTestConfig("done")
    agent = CompactingAgent(
        "room-test", config=config, middleware=[Middleware(RoomContextMiddleware)]
    )
    reply = await agent.ask(task["task"], variables={"acp.meta": {PREPARED_META_KEY: prepared}})
    assert reply.body == "done"
    text = model_text(config.requests[0][0])
    assert task["task"] in text
    assert ("blue fox" in text) == (status == "partial")
    for guidance in (
        "briefing first",
        "answer without extra room reads",
        "specific missing or fresh fact",
        "available MCP tools",
        "this agent under its current room permissions",
        "Do not automatically fetch bulk history",
        "bypass denied sections or visibility",
        "switch identities for access",
        "ask for permitted context",
    ):
        assert guidance in text


@pytest.mark.parametrize("invocation_config", [False, True], ids=["constructor", "invocation"])
async def test_native_non_compacting_provider_drops_expiry_after_delayed_assembly(
    paths, invocation_config
):
    now = NOW
    task = fresh_task(now)
    expiry = now + 1
    for value in (task["room_context"], task["room_context_binding"]):
        value["expires_at"] = expiry
    _cleaned, prepared = prepare_room_context(blocks(task), clock=lambda: now)
    assert prepared is not None and prepared.task is not None

    class DelayedAssembly:
        name = "delayed-test-assembly"

        async def apply(self, prompts, events, context):
            nonlocal now
            assert "blue fox" not in model_text(events)
            assert task["task"] in model_text(events)
            await asyncio.sleep(0)
            now = expiry
            return prompts, events

    config = CheckpointTestConfig("done")
    cfg = Config.for_paths(paths)
    cfg.llm.call_retries = 0
    agent = create_agent(
        cfg,
        memory=False,
        compact=False,
        model_factory=lambda *_args: config,
    )
    agent.add_policy(DelayedAssembly())
    reply = await agent.ask(
        task["task"],
        config=config if invocation_config else None,
        variables={"acp.meta": {PREPARED_META_KEY: prepared}},
    )
    assert reply.body == "done"
    text = model_text(config.requests[0][0])
    assert "blue fox" not in text and "unavailable" in text
    assert task["task"] in text


@pytest.mark.parametrize("invocation_config", [False, True], ids=["constructor", "invocation"])
async def test_unmarked_non_compacting_request_matches_plain_framework_agent(
    paths, invocation_config
):
    requests = []

    def respond(request):
        requests.append((request.url.path, request.content))
        return httpx2.Response(
            200,
            json={
                "id": "chatcmpl-legacy",
                "object": "chat.completion",
                "created": 0,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": '{"answer":"unchanged"}'},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    class Answer(BaseModel):
        answer: str

    @tool
    def lookup(term: str) -> str:
        """Look up one term."""
        raise AssertionError("A schema-only tool must not run")

    class ContextPolicy:
        name = "legacy-context-proof"

        async def apply(self, prompts, events, context):
            assert CompactionSession not in context.dependencies
            assert context.dependencies[Answer] is Answer
            return [*prompts, context.variables["legacy_marker"]], events

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as network:
        provider = OpenAICompletionsConfig(
            model="test-model", api_key="test", http_client=network, max_retries=0, streaming=False
        )

        cfg = Config.for_paths(paths)
        cfg.llm.call_retries = 0
        native = create_agent(
            cfg,
            memory=False,
            compact=False,
            skills=False,
            capabilities=[],
            extra_tools=[lookup],
            model_factory=lambda *_args: provider,
        )
        native.add_policy(ContextPolicy())
        legacy = Agent(
            cfg.agent.name,
            prompt=cfg.agent.system_prompt,
            config=provider,
            tools=native.tools,
            middleware=[
                *(
                    factory
                    for factory in _build_middleware(cfg)
                    if not (
                        isinstance(factory, Middleware) and factory.cls is RoomContextMiddleware
                    )
                ),
                Middleware(AssemblerMiddleware, policies=[AlertPolicy(), ConversationPolicy()]),
                Middleware(HaltCheckMiddleware),
            ],
        )
        legacy.add_policy(ContextPolicy())
        for agent in (legacy, native):
            stream = MemoryStream()
            await stream.history.replace(
                [
                    ModelRequest.ensure_request(["Earlier question"]),
                    ModelResponse(ModelMessage("Earlier answer")),
                ]
            )
            reply = await agent.ask(
                "Unmarked question 🦊",
                stream=stream,
                config=provider if invocation_config else None,
                prompt=["Turn instructions"],
                variables={"legacy_marker": "Retained context marker"},
                dependencies={Answer: Answer},
                response_schema=Answer,
            )
            assert reply.body == '{"answer":"unchanged"}'

    framework_request, native_request = requests
    assert framework_request == native_request
    payload = json.loads(native_request[1])
    assert payload["tools"][0]["function"]["name"] == "lookup"
    assert payload["response_format"]["type"] == "json_schema"
    assert "Retained context marker" in str(payload["messages"])
    assert "Earlier question" in str(payload["messages"])
    assert "Earlier answer" in str(payload["messages"])
    assert "Unmarked question 🦊" in str(payload["messages"])
    assert "room context" not in str(payload["messages"]).lower()


async def test_oversized_reference_cannot_bypass_the_model_input_budget():
    task = fresh_task()
    task["room_context"]["readme"]["text"] = "reference data " * 500
    _cleaned, prepared = prepare_room_context(blocks(task))
    config = CheckpointTestConfig("should not fit")
    agent = compacting_agent(
        config,
        build_compaction_config(max_tokens=1000),
        middleware=[Middleware(RoomContextMiddleware)],
    )
    with pytest.raises(ContextBudgetError):
        await agent.ask(task["task"], variables={"acp.meta": {PREPARED_META_KEY: prepared}})


def test_optional_empty_coverage_and_identifier_controls_follow_the_shared_contract():
    for key in ("cursor", "reason"):
        task = copy.deepcopy(GOLDEN)
        task["room_context"]["coverage"][key] = ""
        assert validate_room_context(task, now=NOW)
    for control in ("\r", "\n", "\t", "\x00", "\x7f"):
        task = copy.deepcopy(GOLDEN)
        task["room_context"]["messages"][0]["sender"] = "@sender" + control
        assert validate_room_context(task, now=NOW) is None
        task = copy.deepcopy(GOLDEN)
        task["room_context"]["policy_revision"] = task["room_context_binding"][
            "policy_revision"
        ] = "policy" + control
        assert validate_room_context(task, now=NOW) is None
    for key in ("members", "messages"):
        task = copy.deepcopy(GOLDEN)
        task["room_context"][key] = None
        assert validate_room_context(task, now=NOW) is None


def test_transient_reference_reaches_provider_payload_as_user_data():
    reference = TransientRoomContextInput([TextInput("ROOM_REFERENCE_SENTINEL")])
    ask = ModelRequest.ensure_request(["ACTUAL_ASK_SENTINEL"])
    serializer = PydanticSerializer(
        pydantic_config={"arbitrary_types_allowed": True}, use_fastdepends_errors=False
    )
    for payload in (
        convert_messages(["operator guidance"], [reference, ask], serializer),
        events_to_responses_input([reference, ask], serializer),
        [part.model_dump() for part in gemini_messages([reference, ask], serializer)],
    ):
        serialized = json.dumps(payload)
        assert "ROOM_REFERENCE_SENTINEL" in serialized
        assert "ACTUAL_ASK_SENTINEL" in serialized
        assert (
            next(part for part in payload if "ROOM_REFERENCE_SENTINEL" in str(part))["role"]
            == "user"
        )
