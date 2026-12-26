"""Compaction at the model, Skill runtime and persisted Chat boundaries."""

import asyncio
import json
from functools import partial

import pytest
from ag2 import Agent, tool
from ag2.annotations import Context
from ag2.compact import CompactionSummary
from ag2.config.gemini.events import GeminiServerToolResultEvent
from ag2.config.openai.events import OpenAIReasoningEvent
from ag2.context import ConversationContext
from ag2.events import (
    CompactionCompleted,
    CompactionFailed,
    CompactionStarted,
    DataInput,
    ImageInput,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallEvent,
    ToolCallsEvent,
    ToolResult,
    ToolResultEvent,
    ToolResultsEvent,
    UrlInput,
    UsageEvent,
)
from ag2.knowledge import MemoryKnowledgeStore
from ag2.knowledge.log import EventLogWriter
from ag2.middleware import Middleware
from ag2.stream import MemoryStream
from ag2.tools.skills import LocalRuntime, SkillPlugin
from ag2.tools.subagents.run_task import run_task
from openai.types.responses import ResponseReasoningItem

from assistant.agent import create_agent
from assistant.compaction import (
    CHECKPOINT_SCHEMA,
    CompactionLimits,
    ContextBudgetError,
    SkillCatalogMiddleware,
    SkillResolver,
    checkpoint_root,
    event_ref,
    load_checkpoint,
    request_tokens,
    summary_parts,
)
from assistant.config import Config
from assistant.gateway.history import ChatEventLog
from assistant.memory import build_compaction_config
from assistant.middleware import LLMRetryMiddleware, LLMTimeoutMiddleware
from assistant.skills import FilteredSkillRuntime
from assistant.stub_tool_results import stub_old_tool_results
from tests.support.apps import compacting_agent
from tests.support.fakes import CheckpointTestConfig, ControlledHistory, checkpoint_json


async def test_compacts_before_first_model_call_and_archives_original_history():
    stream = MemoryStream()
    original = []
    for index in range(8):
        original.extend(
            [
                ModelRequest.ensure_request([f"history {index}: " + "x" * 4_000]),
                ModelResponse(ModelMessage(f"reply {index}")),
            ]
        )
    await stream.history.replace(original)
    snapshots = []

    async def observe(messages, context, options):
        if options.get("response_schema") is not CHECKPOINT_SCHEMA:
            snapshots.append(list(await context.stream.history.get_events()))

    config = CheckpointTestConfig("done", before_call=observe)
    knowledge = build_compaction_config(max_tokens=4_000)
    agent = compacting_agent(config, knowledge)
    completed = []
    stream.where(CompactionCompleted).subscribe(lambda event: completed.append(event))
    await agent.ask("Continue; preserve the user's constraints", stream=stream)
    assert original[0] in snapshots[0]
    calls = [
        request
        for request in config.requests
        if request[2].get("response_schema") is not CHECKPOINT_SCHEMA
    ]
    messages, prompt, options = calls[0]
    assert isinstance(messages[0], CompactionSummary)
    assert request_tokens(messages, prompt, options["tools"]) <= 4_000
    assert any("preserve the user's constraints" in str(event) for event in messages)
    current = list(await stream.history.get_events())
    assert original[0] not in current
    assert original[0] in await ChatEventLog(knowledge.store).replay(stream.id, current)
    assert completed[0].llm_calls > 0
    await agent.ask("thanks", stream=stream)
    assert len(completed) == 1


async def test_fixed_prompt_and_schema_overflow_stops_before_provider_call():
    config = CheckpointTestConfig("should not run")
    agent = compacting_agent(
        config, build_compaction_config(max_tokens=1_000), prompt="Required instructions " * 1_000
    )
    with pytest.raises(ContextBudgetError):
        await agent.ask("hello")
    assert config.requests == []


async def test_tool_schema_is_included_in_input_budget():
    @tool(description="Required tool documentation " * 1_000)
    def sample() -> str:
        return "done"

    config = CheckpointTestConfig("should not run")
    agent = compacting_agent(config, build_compaction_config(max_tokens=1_000), tools=[sample])
    with pytest.raises(ContextBudgetError):
        await agent.ask("hello")
    assert config.requests == []


async def test_large_tool_output_is_excerpted_between_rounds_and_can_be_read():
    @tool
    def big_output() -> str:
        return "begin " + "x" * 40_000 + " end"

    config = CheckpointTestConfig(ToolCallEvent(name="big_output"), "done")
    knowledge = build_compaction_config(max_tokens=2_000)
    stream = MemoryStream()
    await compacting_agent(config, knowledge, tools=[big_output]).ask("run", stream=stream)
    messages, prompt, options = config.requests[-1]
    assert request_tokens(messages, prompt, options["tools"]) <= 2_000
    assert any("read_compaction_source" in str(event.to_dict()) for event in messages)
    raw = list(await stream.history.get_events())
    result = next(
        event for event in raw if isinstance(event, ToolResultEvent) and event.name == "big_output"
    )
    assert result.result.parts[0].content.endswith(" end")
    source = event_ref(result)
    reader = CheckpointTestConfig(
        ToolCallEvent(
            name="read_compaction_source",
            arguments=json.dumps(
                {
                    "source": source,
                    "offset": 40_000,
                    "max_chars": 64,
                }
            ),
        ),
        "read",
    )
    agent = compacting_agent(reader, knowledge)
    await agent.ask("read the original ending", stream=stream)
    results = [
        event
        for event in await stream.history.get_events()
        if isinstance(event, ToolResultEvent) and event.name == "read_compaction_source"
    ]
    assert " end" in results[-1].result.parts[0].content
    await agent.ask("read", stream=MemoryStream())
    other = [event for event in reader.requests[-1][0] if isinstance(event, ToolResultsEvent)]
    assert "unavailable in this Chat" in str(other)


@pytest.mark.parametrize("parallel", [1, 2])
async def test_compaction_retains_a_complete_large_tool_round_and_continues(tmp_path, parallel):
    @tool
    def save_fragment(name: str, fragment: str) -> str:
        path = tmp_path / name
        path.write_text((path.read_text() if path.exists() else "") + fragment)
        return f"Saved {name}"

    expected = {}
    rounds = []
    for index, size in enumerate([1_500, 1_500, 1_500, 1_500, 3_000]):
        calls = []
        for slot in range(parallel):
            name = f"fragment-{index}-{slot}.txt"
            fragment = str(index) * size
            expected[name] = fragment
            calls.append(
                ToolCallEvent(
                    name="save_fragment",
                    arguments=json.dumps({"name": name, "fragment": fragment}),
                )
            )
        rounds.append(ModelResponse(ModelMessage(""), tool_calls=ToolCallsEvent(calls)))
    config = CheckpointTestConfig(*rounds, "Saved every fragment")
    budget = 2_000 * parallel
    knowledge = build_compaction_config(max_tokens=budget)
    stream = MemoryStream()
    goal = "Save all five rounds, then confirm the completed files"
    reply = await compacting_agent(config, knowledge, tools=[save_fragment]).ask(
        goal, stream=stream
    )

    assert reply.body == "Saved every fragment"
    assert {name: (tmp_path / name).read_text() for name in expected} == expected
    requests = [
        (messages, prompt, options)
        for messages, prompt, options in config.requests
        if options.get("response_schema") is not CHECKPOINT_SCHEMA
    ]
    assert any(isinstance(event, CompactionSummary) for event in requests[-1][0])
    for messages, prompt, options in requests:
        assert request_tokens(messages, prompt, options["tools"]) <= budget
        announced = {
            call.id
            for event in messages
            if isinstance(event, ModelResponse)
            for call in event.tool_calls.calls
        }
        answered = {
            result.parent_id
            for event in messages
            if isinstance(event, ToolResultsEvent)
            for result in event.results
        }
        assert announced == answered
    assert any(isinstance(event, ModelRequest) and goal in str(event) for event in requests[-1][0])
    current = list(await stream.history.get_events())
    replay = await ChatEventLog(knowledge.store).replay(stream.id, current)
    assert {
        event.serialized_arguments["name"]: event.serialized_arguments["fragment"]
        for event in replay
        if isinstance(event, ToolCallEvent) and event.name == "save_fragment"
    } == expected


async def test_a_tool_round_exceeding_the_hard_budget_keeps_its_source(tmp_path):
    @tool
    def save_fragment(fragment: str) -> str:
        (tmp_path / "saved.txt").write_text(fragment)
        return "Saved"

    fragment = "x" * 16_000
    model = CheckpointTestConfig(
        ToolCallEvent(name="save_fragment", arguments=json.dumps({"fragment": fragment})),
        "unreachable",
    )
    knowledge = build_compaction_config(max_tokens=2_000)
    stream = MemoryStream()
    failures = []
    stream.where(CompactionFailed).subscribe(lambda event: failures.append(event))

    with pytest.raises(ContextBudgetError):
        await compacting_agent(model, knowledge, tools=[save_fragment]).ask(
            "Save it", stream=stream
        )

    assert (tmp_path / "saved.txt").read_text() == fragment
    assert failures
    replay = await ChatEventLog(knowledge.store).replay(
        stream.id, await stream.history.get_events()
    )
    assert any(
        isinstance(event, ToolCallEvent) and event.serialized_arguments.get("fragment") == fragment
        for event in replay
    )


async def test_excerpt_projection_is_reused_between_rounds_and_turns_without_notices():
    class ImmutableSources(MemoryKnowledgeStore):
        async def write(self, path, content):
            if "/sources/" in path and await self.read(path) is not None:
                raise OSError("An archived source cannot be overwritten")
            await super().write(path, content)

    @tool
    def big_output() -> str:
        return "begin " + "x" * 40_000 + " end"

    @tool
    def small_output() -> str:
        return "small result"

    store = ImmutableSources()
    knowledge = build_compaction_config(max_tokens=2_000, store=store)
    stream = MemoryStream()
    notices = []
    stream.where(CompactionStarted).subscribe(lambda event: notices.append(event))
    stream.where(CompactionCompleted).subscribe(lambda event: notices.append(event))
    config = CheckpointTestConfig(
        ToolCallEvent(name="big_output"),
        ToolCallEvent(name="small_output"),
        ToolCallEvent(name="small_output"),
        "done",
    )
    await compacting_agent(config, knowledge, tools=[big_output, small_output]).ask(
        "run", stream=stream
    )
    next_config = CheckpointTestConfig("next")
    await compacting_agent(next_config, knowledge, tools=[big_output, small_output]).ask(
        "continue", stream=stream
    )
    for messages, prompt, options in [*config.requests, *next_config.requests]:
        assert options.get("response_schema") is not CHECKPOINT_SCHEMA
        assert request_tokens(messages, prompt, options["tools"]) <= 2_000
    raw = list(await stream.history.get_events())
    assert notices == []
    original = next(e for e in raw if isinstance(e, ToolResultEvent) and e.name == "big_output")
    assert original.result.parts[0].content.endswith(" end")
    assert (
        await store.read(checkpoint_root(stream.id) + f"sources/{event_ref(original)}.txt")
        == original.result.parts[0].content
    )


async def test_mixed_tool_output_excerpts_keep_media_data_and_original_text():
    image = ImageInput(data=b"preview", media_type="image/png")
    bounds = DataInput({"width": 1280, "height": 720})
    text = "Measured preview bounds " + "x" * 40_000 + " ending"

    @tool
    def preview() -> ToolResult:
        return ToolResult(text, image, bounds, metadata={"preview": True})

    knowledge = build_compaction_config(max_tokens=4_000)
    config = CheckpointTestConfig(ToolCallEvent(name="preview"), "done")
    stream = MemoryStream()
    await compacting_agent(config, knowledge, tools=[preview]).ask("preview", stream=stream)
    messages = config.requests[-1][0]
    result = next(
        result
        for event in messages
        if isinstance(event, ToolResultsEvent)
        for result in event.results
        if result.name == "preview"
    )
    assert image in result.result.parts
    assert bounds in result.result.parts
    assert result.result.metadata == {"preview": True}
    assert len(result.result.parts[0].content) < len(text)
    original = next(
        event
        for event in await stream.history.get_events()
        if isinstance(event, ToolResultEvent) and event.name == "preview"
    )
    assert original.result.parts[0].content == text
    assert (
        await knowledge.store.read(
            checkpoint_root(stream.id) + f"sources/{event_ref(original)}.txt"
        )
        == text
    )


async def test_checkpoint_uses_native_images_and_bounded_unique_tool_fragments():
    image = ImageInput(data=b"preview image" * 40_000, media_type="image/png")
    text = "Measured bounds " + "x" * 40_000 + " exact original ending"
    call = ToolCallEvent(name="preview")
    result = ToolResultEvent(parent_id=call.id, name="preview", result=ToolResult(text, image))
    original = [
        ModelRequest.ensure_request(["Create a Screen with verified bounds " + "x" * 20_000]),
        ModelResponse(tool_calls=ToolCallsEvent(calls=[call])),
        call,
        result,
        ToolResultsEvent(results=[result]),
        ModelResponse(ModelMessage("Preview completed; layout still needs verification")),
        ModelRequest.ensure_request(["Keep working notes " + "y" * 20_000]),
        ModelResponse(ModelMessage("Notes retained")),
    ]
    stream = MemoryStream()
    await stream.history.replace(original)
    evidence = json.loads(checkpoint_json())
    evidence["completed"] = [
        {"description": "Preview produced; verification is pending", "refs": [event_ref(result)]}
    ]
    config = CheckpointTestConfig("done", checkpoint=json.dumps(evidence))
    knowledge = build_compaction_config(max_tokens=6_000)
    await compacting_agent(config, knowledge).ask(
        "Continue without repeating saved work", stream=stream
    )
    summaries = [
        messages[0]
        for messages, _, options in config.requests
        if options.get("response_schema") is CHECKPOINT_SCHEMA
    ]
    assert sum(part == image for request in summaries for part in request.parts) == 1
    source_text = "\n".join(
        part.content for request in summaries for part in request.parts if hasattr(part, "content")
    )
    assert "__bytes__" not in source_text
    assert "exact original ending" not in source_text
    assert source_text.count("Measured bounds") == 1
    assert event_ref(result) in source_text
    assert source_text.count('"name": "preview"') == 2
    assert "read_compaction_source" in source_text
    assert all(
        request_tokens([request], [], response_schema=CHECKPOINT_SCHEMA) <= 6_000
        for request in summaries
    )
    record = await load_checkpoint(knowledge.store, stream.id)
    assert record.data.completed[0].refs == [event_ref(result)]
    replay = await ChatEventLog(knowledge.store).replay(
        stream.id, await stream.history.get_events()
    )
    assert result in replay
    assert result.result.parts[0].content == text


async def test_summary_keeps_latest_attachment_native_and_opaque_reasoning_archived():
    image = ImageInput(data=b"latest screenshot" * 40_000, media_type="image/png")
    opaque = "encrypted reasoning " * 20_000
    reasoning = OpenAIReasoningEvent(
        "The layout needs verification",
        item=ResponseReasoningItem(
            id="reasoning-1", type="reasoning", summary=[], encrypted_content=opaque
        ),
    )
    original = [ModelRequest.ensure_request(["old " + "x" * 20_000]), reasoning]
    stream = MemoryStream()
    await stream.history.replace(original)
    config = CheckpointTestConfig("done")
    knowledge = build_compaction_config(max_tokens=6_000)
    await compacting_agent(config, knowledge).ask(
        "Continue from this screenshot", image, stream=stream
    )
    summaries = [
        messages[0]
        for messages, _, options in config.requests
        if options.get("response_schema") is CHECKPOINT_SCHEMA
    ]
    assert summaries
    assert all(image in request.parts for request in summaries)
    text = "\n".join(
        part.content for request in summaries for part in request.parts if hasattr(part, "content")
    )
    assert "__bytes__" not in text
    assert "encrypted reasoning" not in text
    assert "The layout needs verification" in text
    assert all(
        request_tokens([request], [], response_schema=CHECKPOINT_SCHEMA) <= 6_000
        for request in summaries
    )
    assert reasoning in await ChatEventLog(knowledge.store).replay(
        stream.id, await stream.history.get_events()
    )
    assert any(
        isinstance(event, ModelRequest) and image in event.parts for event in config.requests[-1][0]
    )


@pytest.mark.parametrize("memory", [False, True])
async def test_configured_summary_size_limit_keeps_source_on_overflow(paths, memory):
    config = Config.for_paths(
        paths,
        memory={"compact_max_tokens": 6_000, "compact_summary_max_tokens": 128},
    )
    model = CheckpointTestConfig("unreachable", checkpoint=checkpoint_json(goal="x" * 600))
    store = MemoryKnowledgeStore()
    agent = create_agent(
        config,
        memory=memory,
        skills=False,
        capabilities=[],
        compact=True,
        knowledge_store=store,
        compaction_store=store,
        model_factory=lambda config, model_name=None: model,
    )
    original = ModelRequest.ensure_request(["old " + "x" * 40_000])
    stream = MemoryStream()
    await stream.history.replace([original])
    with pytest.raises(ContextBudgetError, match="Checkpoint exceeds"):
        await agent.ask("continue", stream=stream)
    assert original in await stream.history.get_events()
    assert await load_checkpoint(store, stream.id) is None


async def test_compaction_timeout_is_explicit_and_not_retried_as_a_provider_timeout():
    async def stall(messages, context, options):
        if options.get("response_schema") is CHECKPOINT_SCHEMA:
            await asyncio.Event().wait()

    config = CheckpointTestConfig("unreachable", before_call=stall)
    limits = CompactionLimits(max_tokens=3_000, timeout_s=0.05)
    knowledge = build_compaction_config(limits=limits)
    stream = MemoryStream()
    original = ModelRequest.ensure_request(["old " + "x" * 20_000])
    await stream.history.replace([original])
    failed, completed = [], []
    stream.where(CompactionFailed).subscribe(lambda event: failed.append(event))
    stream.where(CompactionCompleted).subscribe(lambda event: completed.append(event))
    agent = compacting_agent(
        config,
        knowledge,
        middleware=[LLMRetryMiddleware(retries=2, base_delay=0)],
    )
    with pytest.raises(ContextBudgetError, match="timed out after 0.05 seconds"):
        await agent.ask("continue", stream=stream)
    events = list(await stream.history.get_events())
    assert len(failed) == 1
    assert failed[0].error_type == "TimeoutError"
    assert failed[0].error == "A compaction model call timed out after 0.05 seconds"
    assert completed == []
    assert original in events
    assert await load_checkpoint(knowledge.store, stream.id) is None
    assert len(config.requests) == 1
    provider = CheckpointTestConfig("unreachable", checkpoint=TimeoutError("Provider timed out"))
    retry_agent = compacting_agent(
        provider, knowledge, middleware=[LLMRetryMiddleware(retries=2, base_delay=0)]
    )
    with pytest.raises(ContextBudgetError, match="Provider timed out"):
        await retry_agent.ask("retry on a new Turn", stream=stream)
    assert len(failed) == 2
    assert failed[-1].error == "Provider timed out"
    assert len(provider.requests) == 1


@pytest.mark.parametrize(
    "checkpoint",
    [
        "not JSON",
        RuntimeError("summarizer failed"),
    ],
)
async def test_invalid_checkpoint_keeps_originals_and_reports_failure(checkpoint):
    stream = MemoryStream()
    original = [ModelRequest.ensure_request(["old " + "x" * 20_000])]
    await stream.history.replace(original)
    config = CheckpointTestConfig("unreachable", checkpoint=checkpoint)
    knowledge = build_compaction_config(max_tokens=3_000)
    failures = []
    stream.where(CompactionFailed).subscribe(lambda event: failures.append(event))
    with pytest.raises((ValueError, RuntimeError)):
        await compacting_agent(config, knowledge).ask("continue", stream=stream)
    assert original[0] in await stream.history.get_events()
    assert await load_checkpoint(knowledge.store, stream.id) is None
    assert len(failures) == 1
    assert all(
        options.get("response_schema") is CHECKPOINT_SCHEMA for _, _, options in config.requests
    )


async def test_committed_checkpoint_recovers_when_turn_fails_before_log_materialization():
    store = MemoryKnowledgeStore()
    knowledge = build_compaction_config(max_tokens=3_000, store=store)
    stream = MemoryStream()
    original = [ModelRequest.ensure_request(["old " + "x" * 20_000])]
    await stream.history.replace(original)
    writer = ChatEventLog(store)
    await writer.persist(stream.id, original)
    config = CheckpointTestConfig(RuntimeError("provider failed"))
    with pytest.raises(RuntimeError, match="provider failed"):
        await compacting_agent(config, knowledge).ask("continue", stream=stream)
    assert original[0] in await stream.history.get_events()
    assert await load_checkpoint(store, stream.id) is not None
    restarted = MemoryStream(id=stream.id)
    await restarted.history.replace(await writer.load_current(stream.id))
    fresh = CheckpointTestConfig("recovered")
    await compacting_agent(fresh, build_compaction_config(max_tokens=3_000, store=store)).ask(
        "resume", stream=restarted
    )
    assert isinstance(fresh.requests[0][0][0], CompactionSummary)
    assert original[0] in await writer.replay(stream.id, await restarted.history.get_events())
    assert await writer.delete(stream.id)
    assert await store.list(checkpoint_root(stream.id)) == []


async def test_two_chats_share_strategy_without_sharing_checkpoint_state():
    knowledge = build_compaction_config(max_tokens=3_000)
    streams = [MemoryStream(), MemoryStream()]
    for index, stream in enumerate(streams):
        await stream.history.replace(
            [ModelRequest.ensure_request([f"chat {index}: " + "x" * 20_000])]
        )
    agent = compacting_agent(CheckpointTestConfig("default"), knowledge)
    models = [
        CheckpointTestConfig("done", checkpoint=checkpoint_json(goal=f"goal {index}"))
        for index in range(2)
    ]
    await asyncio.gather(
        *(
            agent.ask("continue", stream=stream, config=model)
            for stream, model in zip(streams, models, strict=True)
        )
    )
    for index, stream in enumerate(streams):
        record = await load_checkpoint(knowledge.store, stream.id)
        assert record.data.goal == f"goal {index}"


async def test_needed_skill_is_restored_verbatim_and_refreshed_through_held_runtime(tmp_path):
    root = tmp_path / "skills"
    skill = root / "plan"
    skill.mkdir(parents=True)
    path = skill / "SKILL.md"
    path.write_text("---\nname: plan\ndescription: Make a plan\n---\nAlways verify the rollback.")
    runtime = FilteredSkillRuntime(LocalRuntime(str(root)), lambda skill: True, snapshot=True)
    plugin = SkillPlugin(runtime)
    plugin.add_middleware(Middleware(SkillCatalogMiddleware, resolver=SkillResolver([runtime])))
    stream = MemoryStream()
    await runtime.read("plan", ConversationContext(stream))
    context = ConversationContext(stream)
    await context.send(ModelRequest.ensure_request(["old " + "x" * 30_000]))
    config = CheckpointTestConfig("done", checkpoint=checkpoint_json(needed_skills=["plan"]))
    knowledge = build_compaction_config(max_tokens=4_000)
    agent = compacting_agent(config, knowledge, plugins=[plugin])
    await agent.ask("continue planning", stream=stream)
    assert "Always verify the rollback." in json.dumps(
        [e.to_dict() for e in config.requests[-1][0]]
    )
    record = await load_checkpoint(knowledge.store, stream.id)
    assert record.skills[0].name == "plan"
    path.write_text("---\nname: plan\ndescription: Make a plan\n---\nNew version: verify twice.")
    await agent.ask("continue", stream=stream)
    assert "New version: verify twice." in json.dumps([e.to_dict() for e in config.requests[-1][0]])


async def test_cancelled_summarization_keeps_source_history_and_usage():
    started, release = asyncio.Event(), asyncio.Event()

    async def pause(messages, context, options):
        if options.get("response_schema") is CHECKPOINT_SCHEMA:
            started.set()
            await release.wait()

    stream = MemoryStream()
    original = ModelRequest.ensure_request(["old " + "x" * 20_000])
    await stream.history.replace([original])
    config = CheckpointTestConfig("done", before_call=pause)
    knowledge = build_compaction_config(max_tokens=3_000)
    task = asyncio.create_task(compacting_agent(config, knowledge).ask("continue", stream=stream))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert original in await stream.history.get_events()
    assert await load_checkpoint(knowledge.store, stream.id) is None


async def test_compaction_timeout_applies_to_each_summarizer_call():
    async def slow(messages, context, options):
        if options.get("response_schema") is CHECKPOINT_SCHEMA:
            await asyncio.sleep(0.15)

    config = CheckpointTestConfig("done", before_call=slow)
    limits = CompactionLimits(max_tokens=3_000, timeout_s=0.25)
    stream = MemoryStream()
    await stream.history.replace([ModelRequest.ensure_request(["old " + "x" * 40_000])])
    completed = []
    stream.where(CompactionCompleted).subscribe(lambda event: completed.append(event))
    reply = await compacting_agent(config, build_compaction_config(limits=limits)).ask(
        "continue", stream=stream
    )
    assert reply.body == "done"
    assert completed[0].llm_calls >= 2


async def test_summarizer_call_limit_preserves_history():
    stream = MemoryStream()
    original = ModelRequest.ensure_request(["old " + "x" * 40_000])
    await stream.history.replace([original])
    config = CheckpointTestConfig("done")
    knowledge = build_compaction_config(limits=CompactionLimits(max_tokens=3_000, max_calls=1))
    with pytest.raises(ContextBudgetError, match="model-call limit"):
        await compacting_agent(config, knowledge).ask("continue", stream=stream)
    assert original in await stream.history.get_events()
    usage = [e for e in await stream.history.get_events() if isinstance(e, UsageEvent)]
    assert len(usage) == 1 and usage[0].kind == "compaction"


async def test_unknown_evidence_is_dropped_and_the_chat_keeps_answering(caplog):
    original = ModelRequest.ensure_request(["old " + "x" * 20_000])
    known = event_ref(original)
    data = json.loads(checkpoint_json())
    data["completed"] = [{"description": "Drafted", "refs": [known, "invented-too"]}]
    data["unknown_outcomes"] = [{"description": "Send unconfirmed", "refs": ["invented"]}]
    model = partial(CheckpointTestConfig, checkpoint=json.dumps(data))
    first_model = model("first answer")
    stream = MemoryStream()
    await stream.history.replace([original])
    knowledge = build_compaction_config(max_tokens=3_000)

    with caplog.at_level("WARNING", logger="assistant.compaction"):
        first = await compacting_agent(first_model, knowledge).ask("continue", stream=stream)
    second = await compacting_agent(model("second answer"), knowledge).ask(
        "and now?", stream=stream
    )

    assert (first.body, second.body) == ("first answer", "second answer")
    record = await load_checkpoint(knowledge.store, stream.id)
    assert [item.refs for item in record.data.completed] == [[known]]
    assert [(i.description, i.refs) for i in record.data.unknown_outcomes] == [
        ("Send unconfirmed", [])
    ]
    dropped = [r.getMessage() for r in caplog.records if "unknown" in r.getMessage()]
    calls = len(_summary_requests(first_model))
    assert calls > 1
    assert dropped == [
        f"Dropped unknown checkpoint entries: stream={stream.id} "
        f"references={2 * calls} skills=0 resources=0"
    ]
    assert "invented" not in caplog.text


async def test_unknown_skills_and_resources_are_dropped():
    data = json.loads(checkpoint_json(needed_skills=["invented"]))
    data["resource_refs"] = ["invented/notes.md"]
    config = CheckpointTestConfig("answer", checkpoint=json.dumps(data))
    stream = MemoryStream()
    await stream.history.replace([ModelRequest.ensure_request(["old " + "x" * 20_000])])
    knowledge = build_compaction_config(max_tokens=3_000)

    reply = await compacting_agent(config, knowledge).ask("continue", stream=stream)

    assert reply.body == "answer"
    record = await load_checkpoint(knowledge.store, stream.id)
    assert record.data.needed_skills == []
    assert record.data.resource_refs == []


def _summarizer(*answers):
    """A model whose successive checkpoint answers are ``answers``, the last one repeating."""
    remaining = list(answers)

    async def answer_next(messages, context, options):
        if options.get("response_schema") is CHECKPOINT_SCHEMA:
            config.checkpoint = remaining.pop(0) if len(remaining) > 1 else remaining[0]

    config = CheckpointTestConfig("answer", before_call=answer_next)
    return config


def _summary_requests(config):
    return [r[0][0] for r in config.requests if r[2].get("response_schema") is CHECKPOINT_SCHEMA]


async def _ask_after_long_history(config, **limits):
    stream = MemoryStream()
    await stream.history.replace([ModelRequest.ensure_request(["old " + "x" * 12_000])])
    knowledge = build_compaction_config(limits=CompactionLimits(max_tokens=6_000, **limits))
    asked = compacting_agent(config, knowledge).ask("continue " + "y" * 12_000, stream=stream)
    return asked, knowledge.store, stream


@pytest.mark.parametrize(
    ("rejected", "reason"),
    [
        ("private words, not JSON", "not valid JSON for the schema"),
        (checkpoint_json(goal="private words " + "x" * 9_000), "over the hard limit"),
        (ToolCallEvent(name="private_words"), "called tools"),
    ],
)
async def test_an_unusable_summary_is_corrected_once(caplog, rejected, reason):
    config = _summarizer(rejected, checkpoint_json(goal="Corrected"))
    asked, store, stream = await _ask_after_long_history(config)

    with caplog.at_level("WARNING", logger="assistant.compaction"):
        reply = await asked

    assert reply.body == "answer"
    assert (await load_checkpoint(store, stream.id)).data.goal == "Corrected"
    first, second, *later = _summary_requests(config)
    assert second.parts[:-1] == first.parts
    assert reason in second.parts[-1].content
    assert request_tokens([second], [], response_schema=CHECKPOINT_SCHEMA) <= 6_000
    usage = [e for e in await stream.history.get_events() if isinstance(e, UsageEvent)]
    assert len([e for e in usage if e.kind == "compaction"]) == 2 + len(later)
    assert all("was rejected" not in str(request.parts[-1]) for request in later)
    assert reason in caplog.text and "private" not in caplog.text


async def test_a_second_unusable_summary_fails_and_keeps_the_history():
    config = _summarizer("not JSON")
    asked, store, stream = await _ask_after_long_history(config)
    with pytest.raises(ValueError, match="JSON"):
        await asked
    assert len(_summary_requests(config)) == 2
    assert await load_checkpoint(store, stream.id) is None
    assert any(isinstance(e, ModelRequest) for e in await stream.history.get_events())


async def test_a_correction_counts_towards_the_call_limit():
    config = _summarizer("not JSON", checkpoint_json())
    asked, _, _ = await _ask_after_long_history(config, max_calls=1)
    with pytest.raises(ValueError, match="JSON"):
        await asked
    assert len(_summary_requests(config)) == 1


@pytest.mark.parametrize(
    ("failure", "raised", "match"),
    [
        (RuntimeError("provider failed"), RuntimeError, "provider failed"),
        (TimeoutError("provider timed out"), ContextBudgetError, "provider timed out"),
    ],
)
async def test_a_failed_correction_fails_the_compaction_once(failure, raised, match):
    config = _summarizer("not JSON", failure)
    asked, store, stream = await _ask_after_long_history(config)
    failed = []
    stream.where(CompactionFailed).subscribe(lambda event: failed.append(event))
    with pytest.raises(raised, match=match):
        await asked
    assert len(_summary_requests(config)) == 2
    assert [event.error for event in failed] == [match]
    assert await load_checkpoint(store, stream.id) is None


async def test_cancelling_during_a_correction_keeps_the_history():
    correcting = asyncio.Event()

    async def pause_on_correction(messages, context, options):
        if "was rejected" in str(messages[0].parts[-1]):
            correcting.set()
            await asyncio.Event().wait()

    config = CheckpointTestConfig("answer", checkpoint="not JSON", before_call=pause_on_correction)
    asked, store, stream = await _ask_after_long_history(config)
    task = asyncio.create_task(asked)
    await asyncio.wait_for(correcting.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    events = list(await stream.history.get_events())
    assert any(isinstance(e, ModelRequest) and "old " in str(e.parts[0]) for e in events)
    assert await load_checkpoint(store, stream.id) is None


async def test_a_failed_correction_keeps_the_existing_checkpoint():
    asked, store, stream = await _ask_after_long_history(_summarizer(checkpoint_json(goal="First")))
    await asked
    before = await load_checkpoint(store, stream.id)
    history = [event_ref(e) for e in await stream.history.get_events()]

    config = _summarizer("not JSON")
    knowledge = build_compaction_config(limits=CompactionLimits(max_tokens=6_000), store=store)
    with pytest.raises(ValueError, match="JSON"):
        await compacting_agent(config, knowledge).ask("more " + "z" * 20_000, stream=stream)

    assert len(_summary_requests(config)) == 2
    assert before.data.goal == "First"
    assert await load_checkpoint(store, stream.id) == before
    kept = [event_ref(e) for e in await stream.history.get_events()]
    assert kept[: len(history)] == history


async def test_a_compaction_that_outlasts_the_model_call_limit_is_not_repeated():
    async def slow(messages, context, options):
        if options.get("response_schema") is CHECKPOINT_SCHEMA:
            await asyncio.sleep(0.2)

    config = CheckpointTestConfig("answer", checkpoint="not JSON", before_call=slow)
    limits = CompactionLimits(max_tokens=6_000, timeout_s=0.3)
    stream = MemoryStream()
    await stream.history.replace([ModelRequest.ensure_request(["old " + "x" * 12_000])])
    agent = compacting_agent(
        config,
        build_compaction_config(limits=limits),
        middleware=[LLMRetryMiddleware(retries=2, base_delay=0), LLMTimeoutMiddleware(0.3)],
    )
    with pytest.raises(ContextBudgetError, match="model call limit of 0.3s"):
        await agent.ask("continue " + "y" * 12_000, stream=stream)
    assert len(_summary_requests(config)) == 2


async def test_a_model_call_that_times_out_after_compaction_is_still_retried():
    stalled = []

    async def stall_once(messages, context, options):
        if options.get("response_schema") is not CHECKPOINT_SCHEMA and not stalled:
            stalled.append(True)
            await asyncio.Event().wait()

    config = CheckpointTestConfig("answer", before_call=stall_once)
    stream = MemoryStream()
    await stream.history.replace([ModelRequest.ensure_request(["old " + "x" * 20_000])])
    agent = compacting_agent(
        config,
        build_compaction_config(max_tokens=3_000),
        middleware=[LLMRetryMiddleware(retries=1, base_delay=0), LLMTimeoutMiddleware(0.5)],
    )
    reply = await agent.ask("continue", stream=stream)
    assert reply.body == "answer"
    assert stalled and _summary_requests(config)


async def test_a_model_call_that_times_out_after_shortening_a_tool_output_is_retried():
    @tool
    def big_output() -> str:
        return "begin " + "x" * 40_000 + " end"

    async def stall_second_call(messages, context, options):
        if len(config.requests) == 2:
            await asyncio.Event().wait()

    config = CheckpointTestConfig(
        ToolCallEvent(name="big_output"), "done", before_call=stall_second_call
    )
    stream = MemoryStream()
    agent = compacting_agent(
        config,
        build_compaction_config(max_tokens=2_000),
        tools=[big_output],
        middleware=[LLMRetryMiddleware(retries=1, base_delay=0), LLMTimeoutMiddleware(0.5)],
    )
    reply = await agent.ask("run", stream=stream)
    assert reply.body == "done"
    assert _summary_requests(config) == []
    assert len(config.requests) == 3


async def test_a_background_worker_does_not_take_its_parents_compaction_for_its_own():
    compacting, worker_done = asyncio.Event(), asyncio.Event()

    async def worker_call(messages, context, options):
        if len(worker_config.requests) == 1:
            await compacting.wait()
            await asyncio.Event().wait()

    async def hold_compaction(messages, context, options):
        if options.get("response_schema") is CHECKPOINT_SCHEMA:
            compacting.set()
            await worker_done.wait()

    worker_config = CheckpointTestConfig("worker answer", before_call=worker_call)
    worker = Agent(
        "worker",
        config=worker_config,
        middleware=[LLMRetryMiddleware(retries=1, base_delay=0), LLMTimeoutMiddleware(0.5)],
    )
    results = []

    @tool
    async def start_worker(context: Context) -> str:
        async def work():
            try:
                results.append(await run_task(worker, "work", parent_context=context))
            finally:
                worker_done.set()

        results.append(asyncio.create_task(work()))
        return "x" * 400

    config = CheckpointTestConfig(
        ToolCallEvent(name="start_worker"), "done", before_call=hold_compaction
    )
    stream = MemoryStream()
    await stream.history.replace([ModelRequest.ensure_request(["old " + "x" * 9_000])])
    agent = compacting_agent(
        config, build_compaction_config(max_tokens=2_550), tools=[start_worker]
    )
    reply = await asyncio.wait_for(agent.ask("go", stream=stream), timeout=5)
    await results[0]
    assert reply.body == "done"
    assert _summary_requests(config)
    assert results[1].completed, results[1].error
    assert results[1].result == "worker answer"


async def test_entries_of_a_rejected_summary_are_not_counted_as_dropped(caplog):
    data = json.loads(checkpoint_json(goal="x" * 9_000))
    data["completed"] = [{"description": "Drafted", "refs": ["invented"]}]
    config = _summarizer(json.dumps(data), checkpoint_json())
    asked, _, _ = await _ask_after_long_history(config)
    with caplog.at_level("WARNING", logger="assistant.compaction"):
        assert (await asked).body == "answer"
    assert "over the hard limit" in caplog.text
    assert "Dropped unknown" not in caplog.text


@pytest.mark.parametrize("usable", [True, False])
async def test_a_tight_summarizer_request_works_without_room_for_a_correction(usable):
    config = CheckpointTestConfig("answer", checkpoint=checkpoint_json() if usable else "not JSON")
    stream = MemoryStream()
    await stream.history.replace([ModelRequest.ensure_request(["old " + "x" * 8_000])])
    limits = CompactionLimits(max_tokens=6_000, max_calls=200)
    agent = compacting_agent(config, build_compaction_config(limits=limits))
    asked = agent.ask("continue " + "y" * 20_500, stream=stream)
    if usable:
        assert (await asked).body == "answer"
    else:
        with pytest.raises(ValueError, match="JSON"):
            await asked
        assert len(_summary_requests(config)) == 1
    last = _summary_requests(config)[-1]
    without_source = ModelRequest.ensure_request(last.parts[:-1])
    fixed = request_tokens([without_source], [], response_schema=CHECKPOINT_SCHEMA)
    assert 0 < limits.max_tokens - 32 - fixed <= (64 if usable else 128)


async def test_a_summary_without_its_checkpoint_record_keeps_its_evidence():
    original = ModelRequest.ensure_request(["old " + "x" * 20_000])
    data = json.loads(checkpoint_json())
    data["completed"] = [{"description": "Drafted", "refs": [event_ref(original)]}]
    model = partial(CheckpointTestConfig, checkpoint=json.dumps(data))
    stream = MemoryStream()
    await stream.history.replace([original])
    first = build_compaction_config(max_tokens=3_000)
    await compacting_agent(model("one"), first).ask("continue", stream=stream)
    assert any(isinstance(e, CompactionSummary) for e in await stream.history.get_events())
    await ConversationContext(stream).send(ModelRequest.ensure_request(["more " + "x" * 20_000]))

    unrecorded = build_compaction_config(max_tokens=3_000)
    reply = await compacting_agent(model("two"), unrecorded).ask("go on", stream=stream)

    assert reply.body == "two"
    record = await load_checkpoint(unrecorded.store, stream.id)
    assert [item.refs for item in record.data.completed] == [[event_ref(original)]]


async def test_a_summary_whose_checkpoint_was_retired_keeps_its_evidence(caplog):
    original = ModelRequest.ensure_request(["old " + "x" * 20_000])
    data = json.loads(checkpoint_json())
    data["completed"] = [{"description": "Drafted", "refs": [event_ref(original)]}]
    model = partial(CheckpointTestConfig, checkpoint=json.dumps(data))
    knowledge = build_compaction_config(max_tokens=3_000)
    stream = MemoryStream()
    await stream.history.replace([original])
    await compacting_agent(model("one"), knowledge).ask("continue", stream=stream)
    history = list(await stream.history.get_events())
    # Another history under the same id replaces the active record, so the first one is unmatched.
    stale = MemoryStream(id=stream.id)
    await stale.history.replace([ModelRequest.ensure_request(["other " + "x" * 20_000])])
    await compacting_agent(CheckpointTestConfig("other"), knowledge).ask("go", stream=stale)
    unmatched = await load_checkpoint(knowledge.store, stream.id)
    await stream.history.replace([*history, ModelRequest.ensure_request(["more " + "x" * 20_000])])

    with caplog.at_level("WARNING", logger="assistant.compaction"):
        reply = await compacting_agent(model("two"), knowledge).ask("go on", stream=stream)

    assert reply.body == "two"
    root = checkpoint_root(stream.id)
    assert await knowledge.store.exists(root + f"retired-{unmatched.revision}.json")
    assert "Dropped unknown" not in caplog.text
    record = await load_checkpoint(knowledge.store, stream.id)
    assert [item.refs for item in record.data.completed] == [[event_ref(original)]]


async def test_failed_source_write_does_not_activate_checkpoint(tmp_path):
    store = ControlledHistory(tmp_path / "history.db")
    config = CheckpointTestConfig("unreachable")
    stream = MemoryStream()
    original = ModelRequest.ensure_request(["old " + "x" * 20_000])
    await stream.history.replace([original])
    knowledge = build_compaction_config(max_tokens=3_000, store=store)
    store.fail = True
    try:
        with pytest.raises(OSError, match="unavailable"):
            await compacting_agent(config, knowledge).ask("continue", stream=stream)
        assert await load_checkpoint(store, stream.id) is None
        assert original in await stream.history.get_events()
    finally:
        store.inner.close()


async def test_multiple_compactions_preserve_unknown_action_and_do_not_repeat_it(tmp_path):
    sent = tmp_path / "sent.txt"

    @tool
    def send_once() -> str:
        sent.write_text((sent.read_text() if sent.exists() else "") + "sent\n")
        return "Request sent; acknowledgement unavailable."

    stream = MemoryStream()
    knowledge = build_compaction_config(max_tokens=3_000)
    first = CheckpointTestConfig(ToolCallEvent(name="send_once"), "acknowledgement unknown")
    await compacting_agent(first, knowledge, tools=[send_once]).ask("send once", stream=stream)
    result = next(
        e
        for e in await stream.history.get_events()
        if isinstance(e, ToolResultEvent) and e.name == "send_once"
    )
    data = json.loads(checkpoint_json("Finish without repeating the send"))
    data["constraints"] = ["Send exactly once", "Do not retry an unknown acknowledgement"]
    data["unknown_outcomes"] = [
        {"description": "Delivery acknowledgement is unknown", "refs": [event_ref(result)]}
    ]
    config = CheckpointTestConfig("continue", checkpoint=json.dumps(data))
    agent = compacting_agent(config, knowledge, tools=[send_once])
    for index in range(2):
        await ConversationContext(stream).send(
            ModelRequest.ensure_request([f"Working notes {index}: " + "x" * 20_000])
        )
        await agent.ask("Continue without retrying the send", stream=stream)
        record = await load_checkpoint(knowledge.store, stream.id)
        assert record.data.unknown_outcomes[0].description == "Delivery acknowledgement is unknown"
        assert record.data.constraints == [
            "Send exactly once",
            "Do not retry an unknown acknowledgement",
        ]
    assert sent.read_text() == "sent\n"


async def test_inbox_correction_arriving_during_summary_survives_materialization():
    started, release = asyncio.Event(), asyncio.Event()
    paused = False

    async def pause(messages, context, options):
        nonlocal paused
        if options.get("response_schema") is CHECKPOINT_SCHEMA and not paused:
            paused = True
            started.set()
            await release.wait()

    stream = MemoryStream()
    await stream.history.replace([ModelRequest.ensure_request(["old " + "x" * 20_000])])
    config = CheckpointTestConfig("first reply", "corrected reply", before_call=pause)
    knowledge = build_compaction_config(max_tokens=3_000)
    agent = compacting_agent(config, knowledge)
    async with agent.run("continue", stream=stream) as run:
        task = asyncio.create_task(run.result())
        await asyncio.wait_for(started.wait(), timeout=2)
        run.enqueue("Correction: use the new destination")
        release.set()
        await task
    calls = [
        messages
        for messages, _, options in config.requests
        if options.get("response_schema") is not CHECKPOINT_SCHEMA
    ]
    assert any(
        "Correction: use the new destination" in json.dumps([e.to_dict() for e in call])
        for call in calls
    )
    assert any(
        "Correction: use the new destination" in json.dumps(e.to_dict())
        for e in await stream.history.get_events()
    )


async def test_new_event_before_checkpoint_marker_is_not_mistaken_for_covered_history():
    stream = MemoryStream()
    await stream.history.replace([ModelRequest.ensure_request(["old " + "x" * 20_000])])
    knowledge = build_compaction_config(max_tokens=3_000)
    config = CheckpointTestConfig("done")
    agent = compacting_agent(config, knowledge)
    await agent.ask("continue", stream=stream)
    current = list(await stream.history.get_events())
    external = ModelResponse(ModelMessage("Work retained from another process"))
    await stream.history.replace([external, *current])
    await agent.ask("review all completed work", stream=stream)
    messages = config.requests[-1][0]
    assert any(
        "Work retained from another process" in json.dumps(event.to_dict()) for event in messages
    )


def test_summary_parts_skip_provider_search_citations() -> None:
    citation = UrlInput(
        "https://vertexaisearch.cloud.google.com/grounding-api-redirect/x", kind="binary"
    )
    image = ImageInput(url="https://example.com/chart.png")
    search = GeminiServerToolResultEvent(
        parent_id="s", name="google_search", result=ToolResult(citation)
    )
    fetched = ToolResultEvent(parent_id="f", name="fetch", result=ToolResult(image))

    assert summary_parts(ToolResultsEvent(results=[search, fetched])) == [image]


async def test_trimming_with_compaction_keeps_tool_history_paired_and_the_log_whole():
    @tool
    def read_part(part: int) -> str:
        return str(part) * 1_500

    def call(part):
        calls = ToolCallsEvent(
            [ToolCallEvent(name="read_part", arguments=json.dumps({"part": part}))]
        )
        return ModelResponse(ModelMessage(""), tool_calls=calls)

    config = CheckpointTestConfig(call(1), "one", call(2), call(3), call(4), "done")
    knowledge = build_compaction_config(max_tokens=2_500)
    stream = MemoryStream()
    trim = partial(stub_old_tool_results, idle_s=0, keep_chars=1_000)
    agent = compacting_agent(config, knowledge, tools=[read_part], trim=trim)
    reply = await agent.ask("read part 1", stream=stream)
    reply = await reply.ask("read parts 2, 3 and 4")

    requests = [
        messages
        for messages, _, options in config.requests
        if options.get("response_schema") is not CHECKPOINT_SCHEMA
    ]
    assert any("tool result omitted" in str(messages) for messages in requests)
    for messages in requests:
        announced = {
            call.id
            for event in messages
            if isinstance(event, ModelResponse)
            for call in event.tool_calls.calls
        }
        answered = {
            result.parent_id
            for event in messages
            if isinstance(event, ToolResultsEvent)
            for result in event.results
        }
        assert announced == answered
    current = list(await stream.history.get_events())
    replay = await ChatEventLog(knowledge.store).replay(stream.id, current)
    assert "tool result omitted" not in str(replay)
    stored = [
        part.content
        for event in replay
        if isinstance(event, ToolResultsEvent)
        for result in event.results
        for part in result.result.parts
    ]
    assert stored
    assert all(len(text) == 1_500 for text in stored)


def _long_history():
    events = []
    for index in range(8):
        events.extend(
            [
                ModelRequest.ensure_request([f"history {index}: " + "x" * 4_000]),
                ModelResponse(ModelMessage(f"reply {index}")),
            ]
        )
    return events


def _answer_calls(config):
    return [r for r in config.requests if r[2].get("response_schema") is not CHECKPOINT_SCHEMA]


async def test_stale_checkpoint_absent_from_history_is_ignored_not_fatal(caplog):
    store = MemoryKnowledgeStore()
    knowledge = build_compaction_config(max_tokens=4_000, store=store)
    stream = MemoryStream()
    await stream.history.replace(_long_history())
    await compacting_agent(CheckpointTestConfig("first"), knowledge).ask("go", stream=stream)
    assert await load_checkpoint(store, stream.id) is not None

    other = MemoryStream(id=stream.id)
    await other.history.replace([ModelRequest.ensure_request(["unrelated"])])
    config = CheckpointTestConfig("fine")
    with caplog.at_level("WARNING", logger="assistant.compaction"):
        await compacting_agent(config, knowledge).ask("again", stream=other)
    assert not any(isinstance(e, CompactionSummary) for e in _answer_calls(config)[0][0])
    assert [r.getMessage() for r in caplog.records if "stale compaction" in r.getMessage()]
    assert str(stream.id) in caplog.text
    assert "unrelated" not in caplog.text


async def test_checkpoint_with_boundary_in_history_is_still_applied(caplog):
    store = MemoryKnowledgeStore()
    knowledge = build_compaction_config(max_tokens=4_000, store=store)
    stream = MemoryStream()
    original = _long_history()
    await stream.history.replace(original)
    with pytest.raises(RuntimeError, match="provider failed"):
        await compacting_agent(
            CheckpointTestConfig(RuntimeError("provider failed")), knowledge
        ).ask("go", stream=stream)
    assert await load_checkpoint(store, stream.id) is not None
    assert original[0] in await stream.history.get_events()

    config = CheckpointTestConfig("recovered")
    with caplog.at_level("WARNING", logger="assistant.compaction"):
        await compacting_agent(config, knowledge).ask("resume", stream=stream)
    assert isinstance(_answer_calls(config)[0][0][0], CompactionSummary)
    assert not [r for r in config.requests if r[2].get("response_schema") is CHECKPOINT_SCHEMA]
    assert "stale compaction" not in caplog.text


async def _checkpointed_stream(store):
    stream = MemoryStream()
    await stream.history.replace(_long_history())
    knowledge = build_compaction_config(max_tokens=4_000, store=store)
    await compacting_agent(CheckpointTestConfig("first"), knowledge).ask("go", stream=stream)
    assert await load_checkpoint(store, stream.id) is not None
    return stream


async def test_load_current_does_not_resurrect_a_stale_checkpoint(caplog):
    store = MemoryKnowledgeStore()
    stale = await _checkpointed_stream(store)
    writer = ChatEventLog(store)
    await writer.persist(stale.id, [ModelRequest.ensure_request(["unrelated"])])
    restored = MemoryStream(id=stale.id)
    await restored.history.replace(await writer.load_current(stale.id))
    assert len(await restored.history.get_events()) == 1
    config = CheckpointTestConfig("fine")
    knowledge = build_compaction_config(max_tokens=4_000, store=store)
    await compacting_agent(config, knowledge).ask("again", stream=restored)
    assert not any(isinstance(e, CompactionSummary) for e in _answer_calls(config)[0][0])


async def test_load_current_restores_the_snapshot_for_an_empty_log():
    store = MemoryKnowledgeStore()
    stream = await _checkpointed_stream(store)
    record = await load_checkpoint(store, stream.id)
    snapshot = await EventLogWriter(store).load(record.source_log)
    writer = ChatEventLog(store)
    await writer.persist(stream.id, [])
    assert len(await writer.load_current(stream.id)) == len(snapshot)


async def test_load_current_ignores_checkpoint_when_log_starts_with_a_newer_summary():
    store = MemoryKnowledgeStore()
    stale = await _checkpointed_stream(store)
    record = await load_checkpoint(store, stale.id)
    snapshot = await EventLogWriter(store).load(record.source_log)
    newer = CompactionSummary(summary="newer", event_count=1)
    writer = ChatEventLog(store)
    await writer.persist(stale.id, [newer, snapshot[0]])
    current = await writer.load_current(stale.id)
    assert [type(e) for e in current] == [CompactionSummary, ModelRequest]
    assert current[0].summary == "newer"


async def test_stale_checkpoint_is_retired_once_and_keeps_its_data(caplog):
    store = MemoryKnowledgeStore()
    stale = await _checkpointed_stream(store)
    record = await load_checkpoint(store, stale.id)
    knowledge = build_compaction_config(max_tokens=4_000, store=store)
    other = MemoryStream(id=stale.id)
    await other.history.replace([ModelRequest.ensure_request(["unrelated"])])
    agent = compacting_agent(CheckpointTestConfig("fine", "again"), knowledge)
    with caplog.at_level("WARNING", logger="assistant.compaction"):
        await agent.ask("one", stream=other)
        first = caplog.text.count("stale compaction")
        await agent.ask("two", stream=other)
    root = checkpoint_root(stale.id)
    assert first == 1 and caplog.text.count("stale compaction") == 1
    assert not await store.exists(root + "active.json")
    assert await store.exists(root + f"retired-{record.revision}.json")
    assert await store.exists(root + f"checkpoints/{record.revision}.json")


class RetireRace(MemoryKnowledgeStore):
    """Replaces active.json with another revision right after its first read."""

    def __init__(self, other):
        super().__init__()
        self.other, self.reads = other, 0

    async def read(self, path):
        text = await super().read(path)
        if path.endswith("/active.json"):
            self.reads += 1
            if self.reads == 1:
                await self.write(path, self.other)
        return text


async def test_stale_retirement_skips_a_pointer_replaced_underneath():
    store = RetireRace("")
    stale = await _checkpointed_stream(store)
    record = await load_checkpoint(store, stale.id)
    store.other = record.model_copy(update={"revision": "newer"}).model_dump_json()
    store.reads = 0
    other = MemoryStream(id=stale.id)
    await other.history.replace([ModelRequest.ensure_request(["unrelated"])])
    knowledge = build_compaction_config(max_tokens=4_000, store=store)
    await compacting_agent(CheckpointTestConfig("fine"), knowledge).ask("go", stream=other)
    root = checkpoint_root(stale.id)
    assert json.loads(await store.read(root + "active.json"))["revision"] == "newer"
    assert not await store.exists(root + f"retired-{record.revision}.json")


async def test_empty_history_ignores_the_record_without_retiring_it():
    store = MemoryKnowledgeStore()
    stale = await _checkpointed_stream(store)
    empty = MemoryStream(id=stale.id)
    config = CheckpointTestConfig("fine")
    knowledge = build_compaction_config(max_tokens=4_000, store=store)
    await compacting_agent(config, knowledge).ask("go", stream=empty)
    assert await store.exists(checkpoint_root(stale.id) + "active.json")
    assert not any(isinstance(e, CompactionSummary) for e in _answer_calls(config)[0][0])
