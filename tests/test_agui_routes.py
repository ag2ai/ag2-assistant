"""The AG-UI endpoints: a run is a POST answered with SSE; an Inquiry ends it as an interrupt."""

import asyncio
import base64
from types import SimpleNamespace

import pytest
from ag2.context import ConversationContext
from ag2.events import ModelMessage, ModelMessageChunk, ModelRequest, ModelResponse
from ag_ui.core import ResumeEntry, RunAgentInput
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from assistant.config import Config
from assistant.events import InquiryRaised, TurnCompleted, TurnFailed, TurnStarted
from assistant.gateway.agui.session import ChatRuns, TurnRequest
from assistant.gateway.core import Gateway
from assistant.gateway.routes.agui import build_profile_router
from assistant.gateway.routes.chat import build_profile_router as build_chat_profile_router
from assistant.hitl import HitlServer
from tests.support.apps import api, make_profile_app
from tests.support.chat import logged, run, run_input, sse
from tests.support.fakes import FakeReply, FakeRunMixin, fake_agent_factory


class _Agent(FakeRunMixin):
    """Echo the question; ask an Inquiry first when the message says so."""

    def __init__(self, runtime, *, partial=False, stream_reply=True):
        self.runtime = runtime
        self.partial = partial
        self.stream_reply = stream_reply
        self.tools = []

    async def ask(self, *msg, stream, **kwargs):
        context = ConversationContext(stream=stream)
        await context.send(ModelRequest.ensure_request([msg[0]]))
        reply = f"echo: {msg[0]}"
        if msg[0] == "ask me":
            if self.partial:
                await context.send(ModelMessageChunk("Before "))
            inquiries = self.runtime["value"].tasks.inquiries
            inquiry = await inquiries.create("Proceed?", options=["yes", "no"], chat="c1")
            answered = await inquiries.wait(inquiry.id, timeout=5)
            reply = f"you said {answered.answer}"
        if self.stream_reply:
            await context.send(ModelMessageChunk(reply))
        if self.partial:
            reply = "Before " + reply
        await context.send(ModelResponse(message=ModelMessage(reply)))
        return FakeReply(reply)


def make_client(paths, *, partial=False, stream_reply=True):
    box: dict = {}
    app, pid = make_profile_app(
        paths,
        persist=True,
        agent_factory=fake_agent_factory(
            lambda config, **kw: _Agent(box, partial=partial, stream_reply=stream_reply)
        ),
    )
    return app, pid, box


def test_a_run_streams_the_turn_between_run_started_and_run_finished(paths):
    app, pid, box = make_client(paths)
    with TestClient(app) as client:
        box["value"] = app.state.profiles.get(pid)
        events = run(client, pid, text="hello")
    types = [event["type"] for event in events]
    assert types[0] == "RUN_STARTED"
    assert types[-1] == "RUN_FINISHED"
    assert events[-1]["outcome"]["type"] == "success"
    said = "".join(e["delta"] for e in events if e["type"] == "TEXT_MESSAGE_CONTENT")
    assert "echo: hello" in said


def test_an_inquiry_ends_the_run_as_an_interrupt_and_resume_finishes_the_turn(paths):
    app, pid, box = make_client(paths)
    with TestClient(app) as client:
        box["value"] = app.state.profiles.get(pid)
        first = run(client, pid, text="ask me")
        outcome = first[-1]["outcome"]
        assert first[-1]["type"] == "RUN_FINISHED"
        assert outcome["type"] == "interrupt"
        [interrupt] = outcome["interrupts"]
        assert interrupt["message"] == "Proceed?"
        assert interrupt["metadata"]["options"] == ["yes", "no"]

        second = run(
            client,
            pid,
            run_id="r2",
            resume=[{"interruptId": interrupt["id"], "status": "resolved", "payload": "yes"}],
        )
        history = client.get(api(pid, "/chats/c1/events")).json()["events"]
    starts = [e for e in history if e["type"] == "CUSTOM" and e["name"].endswith("TurnStarted")]
    assert len(starts) == 1
    assert starts[0]["value"]["request_id"] == "r1"
    assert second[-1]["outcome"]["type"] == "success"
    said = "".join(e["delta"] for e in second if e["type"] == "TEXT_MESSAGE_CONTENT")
    assert "you said yes" in said


def test_a_second_message_while_a_turn_waits_is_refused(paths):
    app, pid, box = make_client(paths)
    with TestClient(app) as client:
        box["value"] = app.state.profiles.get(pid)
        run(client, pid, text="ask me")
        response = client.post(
            api(pid, "/chats/c1/agui"), json=run_input(text="another", run_id="r3")
        )
    assert response.status_code == 409


@pytest.mark.parametrize("stream_reply", [True, False])
def test_resume_restores_a_partially_written_answer_under_the_same_id(paths, stream_reply):
    app, pid, box = make_client(paths, partial=True, stream_reply=stream_reply)
    with TestClient(app) as client:
        box["value"] = app.state.profiles.get(pid)
        first = run(client, pid, text="ask me")
        interrupt = first[-1]["outcome"]["interrupts"][0]
        second = run(
            client,
            pid,
            run_id="r2",
            resume=[{"interruptId": interrupt["id"], "status": "resolved", "payload": "yes"}],
        )
        history = client.get(api(pid, "/chats/c1/events")).json()["events"]

    message_id = next(
        e["messageId"]
        for e in first
        if e["type"] == "TEXT_MESSAGE_START" and e["role"] == "assistant"
    )
    text = None
    for event in second:
        if event.get("messageId") != message_id:
            continue
        if event["type"] == "TEXT_MESSAGE_START":
            text = ""
        elif event["type"] == "TEXT_MESSAGE_CONTENT":
            assert text is not None, "resume sent content without reopening the message"
            text += event["delta"]
    assert text == "Before you said yes"
    end = next(e for e in reversed(second) if e["type"] == "TEXT_MESSAGE_END")
    stored_end = next(e for e in reversed(history) if e["type"] == "TEXT_MESSAGE_END")
    assert end["messageId"] == stored_end["messageId"] == message_id
    assert end["rawEvent"]["created_at"] == stored_end["rawEvent"]["created_at"]


def test_a_file_fed_to_a_running_turn_is_saved_and_logged_once(paths):
    app, pid, box = make_client(paths)
    upload = {"name": "fed.txt", "mime": "text/plain", "data": base64.b64encode(b"fed").decode()}
    with TestClient(app) as client:
        runtime = app.state.profiles.get(pid)
        box["value"] = runtime
        run(client, pid, text="ask me")
        response = client.post(
            api(pid, "/chats/c1/feed"), json={"text": "also this", "attachments": [upload]}
        )
        assert response.json() == {"fed": True}
        attachments = [e for e in logged(client, app, pid) if e["type"].endswith("Attachment")]
        assert len(attachments) == 1
        attachment = attachments[0]["data"]
        assert attachment["name"] == "fed.txt"
        assert (runtime.require_config().workspace_dir / attachment["path"]).read_bytes() == b"fed"
        assert len(list(runtime.require_config().workspace_dir.rglob("fed*.txt"))) == 1


def test_an_idle_feed_leaves_attachments_for_the_new_run(paths):
    app, pid, box = make_client(paths)
    upload = {"name": "idle.txt", "mime": "text/plain", "data": base64.b64encode(b"idle").decode()}
    with TestClient(app) as client:
        runtime = app.state.profiles.get(pid)
        box["value"] = runtime
        response = client.post(
            api(pid, "/chats/c1/feed"), json={"text": "also this", "attachments": [upload]}
        )
        assert response.json() == {"fed": False}
        assert not any(e["type"].endswith("Attachment") for e in logged(client, app, pid))
        assert not list(runtime.require_config().workspace_dir.rglob("idle*.txt"))


class _Slow(FakeRunMixin):
    """A turn that takes a moment, so a client can leave while it runs."""

    tools: list = []

    def __init__(self, gate):
        self.gate = gate

    async def ask(self, *msg, stream, **kwargs):
        context = ConversationContext(stream=stream)
        await context.send(ModelRequest.ensure_request([msg[0]]))
        await self.gate.wait()
        await context.send(ModelResponse(message=ModelMessage("finished anyway")))
        return FakeReply("finished anyway")


async def _gateway(paths, agent):
    gateway = Gateway(
        Config.for_paths(paths), memory=False, agent_factory=fake_agent_factory(agent)
    )
    await gateway.start()
    return gateway


async def test_a_turn_the_server_started_is_framed_as_a_run_on_the_subscription(paths):
    gateway = await _gateway(paths, _Slow(asyncio.Event()))
    gate = gateway.require_agent().gate
    runs = ChatRuns()
    seen: list = []

    async def collect():
        async for event in runs.watch(gateway, "c1"):
            seen.append(event.type)
            if event.type == "RUN_FINISHED":
                return

    try:
        watcher = asyncio.ensure_future(collect())
        await asyncio.sleep(0.1)
        turn = asyncio.ensure_future(gateway.send_message("from a peer", chat_id="c1"))
        await asyncio.sleep(0.1)
        gate.set()
        await turn
        await asyncio.wait_for(watcher, 5)
    finally:
        await gateway.close()
    assert seen[0] == "RUN_STARTED"
    assert seen[-1] == "RUN_FINISHED"
    assert "TEXT_MESSAGE_CONTENT" in seen


async def test_a_client_leaving_mid_run_does_not_stop_the_turn(paths):
    gateway = await _gateway(paths, _Slow(asyncio.Event()))
    gate = gateway.require_agent().gate
    runs = ChatRuns()
    body = RunAgentInput(
        thread_id="c1", run_id="r1", state={}, messages=[], tools=[], context=[], forwarded_props={}
    )
    try:
        run = runs.run(gateway, "c1", body, TurnRequest(text="work"), answer=None)
        assert (await anext(run)).type == "RUN_STARTED"
        types = [(await anext(run)).type for _ in range(2)]
        assert "TEXT_MESSAGE_START" in types
        await run.aclose()
        assert gateway.is_running("c1")
        gate.set()
        for _ in range(50):
            if not gateway.is_running("c1"):
                break
            await asyncio.sleep(0.05)
        events = await gateway.replay_events("c1")
    finally:
        await gateway.close()
    assert not gateway.is_running("c1")
    assert any(getattr(event, "content", "") == "finished anyway" for event in events)


def _attachment_events(events):
    return [e for e in events if e["type"] == "CUSTOM" and e["name"].endswith("Attachment")]


def test_an_uploaded_file_reaches_the_run_stream_once_before_the_user_message(paths):
    app, pid, box = make_client(paths)
    upload = {"name": "pic.png", "mime": "image/png", "data": base64.b64encode(b"png").decode()}
    with TestClient(app) as client:
        box["value"] = app.state.profiles.get(pid)
        live = run(client, pid, text="look", props={"attachments": [upload]})
        history = logged(client, app, pid)
    assert len(_attachment_events(live)) == 1
    stored = [e for e in history if e["type"].endswith("Attachment")]
    assert len(stored) == 1
    kinds = [e["name"] for e in live if e["type"] == "CUSTOM"]
    assert kinds[0].endswith("Attachment")


class _Chunked(FakeRunMixin):
    """A turn that streams half a reply, waits, then streams the rest."""

    tools: list = []

    def __init__(self, gate):
        self.gate = gate

    async def ask(self, *msg, stream, **kwargs):
        context = ConversationContext(stream=stream)
        await context.send(ModelRequest.ensure_request([msg[0]]))
        await context.send(ModelMessageChunk("Hello "))
        await context.send(ModelMessageChunk("wor"))
        await self.gate.wait()
        await context.send(ModelMessageChunk("ld"))
        await context.send(ModelResponse(message=ModelMessage("Hello world")))
        return FakeReply("Hello world")


async def test_a_client_joining_mid_stream_gets_the_text_written_so_far(paths):
    gateway = await _gateway(paths, _Chunked(asyncio.Event()))
    gate = gateway.require_agent().gate
    runs = ChatRuns()
    text: list[str] = []

    async def collect():
        async for event in runs.watch(gateway, "c1"):
            if event.type == "TEXT_MESSAGE_CONTENT":
                text.append(event.delta)
            if event.type == "RUN_FINISHED":
                return

    try:
        turn = asyncio.ensure_future(gateway.send_message("hi", chat_id="c1"))
        await asyncio.sleep(0.2)
        watcher = asyncio.ensure_future(collect())
        await asyncio.sleep(0.2)
        gate.set()
        await turn
        await asyncio.wait_for(watcher, 5)
    finally:
        await gateway.close()
    assert "".join(text) == "Hello world"


class _DelayedTranscriptGateway(Gateway):
    """Hold the second Turn's transcript write behind an explicit gate."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.saving = asyncio.Event()
        self.save_allowed = asyncio.Event()

    async def _append_transcript(self, chat_id, user_text, reply_text):
        if user_text == "second":
            self.saving.set()
            await self.save_allowed.wait()
        await super()._append_transcript(chat_id, user_text, reply_text)


class _Interrupted(FakeRunMixin):
    tools: list = []

    def __init__(self, outcome, *, partial=False):
        self.outcome = outcome
        self.partial = partial
        self.answer = asyncio.Event()

    async def ask(self, *msg, stream, **kwargs):
        context = ConversationContext(stream=stream)
        await context.send(ModelRequest.ensure_request([msg[0]]))
        if msg[0] in {"first", "third"}:
            reply = "previous answer" if msg[0] == "first" else "queued answer"
            await context.send(ModelResponse(ModelMessage(reply)))
            return FakeReply(reply)
        if self.partial:
            await context.send(ModelMessageChunk("old partial"))
        await context.send(
            InquiryRaised("permission", question="Proceed?", kind="permission", options=["yes"])
        )
        await self.answer.wait()
        if self.outcome == "failed":
            raise RuntimeError("second turn failed")
        if self.outcome == "empty":
            return FakeReply(None)
        await context.send(ModelResponse(ModelMessage("current answer")))
        return FakeReply("current answer")


@pytest.mark.parametrize("outcome", ["success", "failed", "empty", "cancelled"])
@pytest.mark.parametrize("follow", ["watch", "resume"])
async def test_follow_waits_for_interrupted_turn_persistence(paths, outcome, follow):
    agent = _Interrupted(outcome)
    config = Config.for_paths(paths)
    config.gateway.chat_titles = False
    gateway = _DelayedTranscriptGateway(
        config, memory=False, agent_factory=fake_agent_factory(agent)
    )
    await gateway.start()
    runs = ChatRuns()
    body = RunAgentInput(
        thread_id="c1", run_id="r1", state={}, messages=[], tools=[], context=[], forwarded_props={}
    )
    seen = []
    terminal = asyncio.Event()

    async def answer(_entry):
        if outcome == "cancelled":
            assert await gateway.cancel_turn("c1")
        else:
            agent.answer.set()

    async def collect():
        if follow == "resume":
            resumed = body.model_copy(
                update={
                    "resume": [
                        ResumeEntry(interrupt_id="permission", status="resolved", payload="yes")
                    ]
                }
            )
            source = runs.run(gateway, "c1", resumed, None, answer)
        else:
            source = runs.watch(gateway, "c1")
        async for event in source:
            seen.append(event)
            if event.type == "RUN_STARTED" and follow == "watch":
                await answer(None)
            if event.type in {"RUN_FINISHED", "RUN_ERROR"}:
                terminal.set()
                return await gateway.transcript("c1")

    watcher = None
    try:
        await gateway.send_message("first", chat_id="c1")
        initial = [
            event
            async for event in runs.run(gateway, "c1", body, TurnRequest(text="second"), answer)
        ]
        assert initial[-1].outcome.type == "interrupt"
        watcher = asyncio.create_task(collect())
        await asyncio.wait_for(gateway.saving.wait(), 5)
        assert gateway.is_running("c1")
        assert gateway.can_accept_turn("c1")
        assert not gateway.can_feed_message("c1")
        assert not await gateway.feed_message("too late", "c1")
        assert (await gateway.transcript("c1"))[-1]["text"] == "previous answer"
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(terminal.wait(), 0.4)
        gateway.save_allowed.set()
        saved = await asyncio.wait_for(watcher, 5)
        assert not gateway.is_running("c1")
        if outcome == "success":
            assert seen[-1].type == "RUN_FINISHED"
            assert saved[-1]["text"] == "current answer"
            assert "current answer" in "".join(
                event.delta for event in seen if event.type == "TEXT_MESSAGE_CONTENT"
            )
        else:
            assert seen[-1].type == "RUN_ERROR"
            assert seen[-1].message
    finally:
        agent.answer.set()
        gateway.save_allowed.set()
        if watcher is not None and not watcher.done():
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        await gateway.close()


class _RejectNewRun(Gateway):
    """Reject a new invocation before it accepts a Turn."""

    def __init__(self, *args, rejection_gate=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.rejection_gate = rejection_gate
        self.waiting = asyncio.Event()

    async def send_message(self, text, **kwargs):
        self.waiting.set()
        if self.rejection_gate is not None:
            await self.rejection_gate.wait()
        raise RuntimeError("new invocation rejected")


async def test_new_run_does_not_report_a_historical_turn_failure(paths):
    gateway = _RejectNewRun(
        Config.for_paths(paths),
        memory=False,
        agent_factory=fake_agent_factory(_Slow(asyncio.Event())),
    )
    await gateway.start()
    body = RunAgentInput(
        thread_id="c1", run_id="r1", state={}, messages=[], tools=[], context=[], forwarded_props={}
    )
    try:
        await gateway.emit_event("c1", TurnFailed("c1", error="previous failure"))
        events = [
            event
            async for event in ChatRuns().run(
                gateway, "c1", body, TurnRequest(text="new request"), answer=None
            )
        ]
        assert events[-1].type == "RUN_ERROR"
        assert events[-1].message == "new invocation rejected"
    finally:
        await gateway.close()


@pytest.mark.parametrize("outcome", ["success", "failed", "empty", "cancelled"])
async def test_new_http_run_waits_for_previous_turn_persistence(paths, outcome):
    config = Config.for_paths(paths)
    config.gateway.chat_titles = False
    agent = _Interrupted(outcome, partial=True)
    gateway = _DelayedTranscriptGateway(
        config, memory=False, agent_factory=fake_agent_factory(agent)
    )
    await gateway.start()
    runtime = SimpleNamespace(
        require_gateway=lambda: gateway,
        require_config=lambda: config,
        tasks=None,
        hitl=HitlServer(),
    )
    app = FastAPI()
    app.include_router(build_profile_router(None, lambda: runtime, surfaces={}))
    raised = asyncio.Event()
    stream = await gateway.stream_for("c1")
    stream.where(InquiryRaised).subscribe(lambda event: raised.set())
    first = asyncio.create_task(gateway.send_message("second", chat_id="c1"))
    request = None
    try:
        await asyncio.wait_for(raised.wait(), 5)
        if outcome == "cancelled":
            assert await gateway.cancel_turn("c1")
        else:
            agent.answer.set()
        await asyncio.wait_for(gateway.saving.wait(), 5)
        assert gateway.is_running("c1")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            request = asyncio.create_task(
                client.post("/chats/c1/agui", json=run_input(text="third", run_id="r2"))
            )
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(request), 0.4)
            gateway.save_allowed.set()
            await asyncio.gather(first, return_exceptions=True)
            response = await asyncio.wait_for(request, 5)
        assert response.status_code == 200
        events = sse(response)
        assert events[-1]["type"] == "RUN_FINISHED"
        text = "".join(
            event["delta"] for event in events if event["type"] == "TEXT_MESSAGE_CONTENT"
        )
        assert "queued answer" in text
        assert "old partial" not in text
        assert "current answer" not in text
        assert (await gateway.transcript("c1"))[-1]["text"] == "queued answer"
    finally:
        gateway.save_allowed.set()
        if request is not None and not request.done():
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
        await asyncio.gather(first, return_exceptions=True)
        await gateway.close()


async def test_late_prior_failure_does_not_mask_new_invocation_rejection(paths):
    gate = asyncio.Event()
    gateway = _RejectNewRun(
        Config.for_paths(paths),
        memory=False,
        agent_factory=fake_agent_factory(_Slow(asyncio.Event())),
        rejection_gate=gate,
    )
    await gateway.start()
    body = RunAgentInput(
        thread_id="c1", run_id="r1", state={}, messages=[], tools=[], context=[], forwarded_props={}
    )
    old_error_seen = asyncio.Event()
    events = []

    async def collect():
        async for event in ChatRuns().run(
            gateway, "c1", body, TurnRequest(text="new request"), answer=None
        ):
            events.append(event)
            if event.type == "CUSTOM" and event.name.endswith("TurnFailed"):
                old_error_seen.set()

    request = asyncio.create_task(collect())
    try:
        await asyncio.wait_for(gateway.waiting.wait(), 5)
        await gateway.emit_event("c1", TurnFailed("c1", error="late previous failure"))
        await asyncio.wait_for(old_error_seen.wait(), 5)
        gate.set()
        await asyncio.wait_for(request, 5)
        assert events[-1].type == "RUN_ERROR"
        assert events[-1].message == "new invocation rejected"
    finally:
        gate.set()
        await asyncio.gather(request, return_exceptions=True)
        await gateway.close()


def test_http_run_correlates_its_turn_with_the_request_id(paths):
    app, pid, box = make_client(paths)
    with TestClient(app) as client:
        box["value"] = app.state.profiles.get(pid)
        events = run(client, pid, text="same prompt", run_id="owned-request")
        history = client.get(api(pid, "/chats/c1/events")).json()["events"]
    [started] = [e for e in events if e["type"] == "CUSTOM" and e["name"].endswith("TurnStarted")]
    [saved] = [e for e in history if e["type"] == "CUSTOM" and e["name"].endswith("TurnStarted")]
    assert started["value"]["request_id"] == "owned-request"
    assert saved["value"]["request_id"] == "owned-request"
    assert saved["value"]["turn_id"] == started["value"]["turn_id"]


class _CorrelatedGateway(_DelayedTranscriptGateway):
    """Expose when an owned HTTP invocation is queued."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.owned_waiting = asyncio.Event()

    async def send_message(self, text, *args, request_id="", **kwargs):
        if request_id:
            self.owned_waiting.set()
        return await super().send_message(text, *args, request_id=request_id, **kwargs)


class _SamePromptAgent(FakeRunMixin):
    tools: list = []

    def __init__(self, outcome):
        self.outcome = outcome
        self.prompts = []
        self.foreign_answer = asyncio.Event()

    async def ask(self, *msg, stream, **kwargs):
        self.prompts.append(msg[0])
        context = ConversationContext(stream=stream)
        await context.send(ModelRequest.ensure_request([msg[0]]))
        if msg[0] == "second":
            reply = "warmup answer"
        elif self.prompts.count("same prompt") == 1:
            if self.outcome == "failed":
                raise RuntimeError("foreign failure")
            if self.outcome == "interrupt":
                await context.send(InquiryRaised("foreign", question="Continue?"))
                await self.foreign_answer.wait()
            reply = "foreign answer"
        else:
            reply = "owned answer"
        await context.send(ModelResponse(ModelMessage(reply)))
        return FakeReply(reply)


@pytest.mark.parametrize("outcome", ["success", "failed", "interrupt"])
async def test_http_request_id_distinguishes_identical_foreign_turns(paths, outcome):
    config = Config.for_paths(paths)
    config.gateway.chat_titles = False
    agent = _SamePromptAgent(outcome)
    gateway = _CorrelatedGateway(config, memory=False, agent_factory=fake_agent_factory(agent))
    await gateway.start()
    runtime = SimpleNamespace(
        require_gateway=lambda: gateway,
        require_config=lambda: config,
        tasks=None,
        hitl=HitlServer(),
    )
    app = FastAPI()
    app.include_router(build_profile_router(None, lambda: runtime, surfaces={}))
    app.include_router(build_chat_profile_router(None, lambda: runtime))
    owned_ids = []
    owned_completed = asyncio.Event()
    stream = await gateway.stream_for("c1")

    async def started(event):
        if event.request_id == "owned-request":
            owned_ids.append(event.turn_id)

    async def completed(event):
        if event.turn_id in owned_ids:
            owned_completed.set()

    stream.where(TurnStarted).subscribe(started)
    stream.where(TurnCompleted).subscribe(completed)
    warmup = asyncio.create_task(gateway.send_message("second", chat_id="c1"))
    foreign = None
    request = None
    try:
        await asyncio.wait_for(gateway.saving.wait(), 5)
        foreign = asyncio.create_task(gateway.send_message("same prompt", chat_id="c1"))
        await asyncio.sleep(0)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            request = asyncio.create_task(
                client.post(
                    "/chats/c1/agui", json=run_input(text="same prompt", run_id="owned-request")
                )
            )
            await asyncio.wait_for(gateway.owned_waiting.wait(), 5)
            gateway.save_allowed.set()
            response = await asyncio.wait_for(request, 5)
            assert response.status_code == 200
            events = sse(response)
            starts = [
                e["value"]
                for e in events
                if e["type"] == "CUSTOM" and e["name"].endswith("TurnStarted")
            ]
            assert starts[0]["request_id"] == ""
            if outcome == "interrupt":
                assert events[-1]["outcome"]["type"] == "interrupt"
                assert not any(e["request_id"] == "owned-request" for e in starts)
                agent.foreign_answer.set()
            else:
                assert starts[-1]["request_id"] == "owned-request"
                assert starts[0]["turn_id"] != starts[-1]["turn_id"]
            await asyncio.wait_for(owned_completed.wait(), 5)
            history = (await client.get("/chats/c1/events")).json()["events"]
        [saved] = [
            e["value"]
            for e in history
            if e["type"] == "CUSTOM"
            and e["name"].endswith("TurnStarted")
            and e["value"]["request_id"] == "owned-request"
        ]
        assert saved["turn_id"] == owned_ids[0]
        assert agent.prompts == ["second", "same prompt", "same prompt"]
        await asyncio.gather(warmup, foreign, return_exceptions=True)
    finally:
        gateway.save_allowed.set()
        agent.foreign_answer.set()
        if request is not None and not request.done():
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
        await asyncio.gather(
            *(task for task in (warmup, foreign) if task is not None), return_exceptions=True
        )
        await gateway.close()


async def test_request_id_survives_a_gateway_restart(paths):
    config = Config.for_paths(paths)
    config.gateway.chat_titles = False
    for writing in (True, False):
        gateway = Gateway(config, memory=False, agent_factory=fake_agent_factory(_Agent({})))
        await gateway.start()
        try:
            if writing:
                await gateway.send_message("same prompt", chat_id="c1", request_id="owned-request")
            starts = [e for e in await gateway.replay_events("c1") if isinstance(e, TurnStarted)]
            assert len(starts) == 1
            assert starts[0].request_id == "owned-request"
        finally:
            await gateway.close()


class _GatedChatRuns(ChatRuns):
    def __init__(self):
        super().__init__()
        self.ready = asyncio.Queue()
        self.release = asyncio.Event()

    async def _turn(self, gateway, chat_id, request):
        self.ready.put_nowait(chat_id)
        await self.release.wait()
        return await super()._turn(gateway, chat_id, request)


async def test_reusing_a_turn_request_keeps_each_invocations_correlation(paths):
    gateway = await _gateway(paths, _Agent({}))
    runs = _GatedChatRuns()
    request = TurnRequest(text="same prompt")

    async def collect(chat, run_id):
        body = RunAgentInput.model_validate(run_input(text="same prompt", chat=chat, run_id=run_id))
        return [event async for event in runs.run(gateway, chat, body, request, answer=None)]

    tasks = [
        asyncio.create_task(collect("c1", "request-1")),
        asyncio.create_task(collect("c2", "request-2")),
    ]
    try:
        await asyncio.wait_for(asyncio.gather(runs.ready.get(), runs.ready.get()), 5)
        runs.release.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks), 5)
        for index, events in enumerate(results, 1):
            [started] = [e for e in events if e.type == "CUSTOM" and e.name.endswith("TurnStarted")]
            assert started.value["request_id"] == f"request-{index}"
        assert request.request_id == ""
    finally:
        runs.release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await gateway.close()


@pytest.mark.parametrize("outcome", ["success", "failed", "empty", "cancelled"])
async def test_watch_frames_queued_turns_separately(paths, outcome):
    config = Config.for_paths(paths)
    config.gateway.chat_titles = False
    agent = _Interrupted(outcome, partial=True)
    gateway = _DelayedTranscriptGateway(
        config, memory=False, agent_factory=fake_agent_factory(agent)
    )
    await gateway.start()
    raised = asyncio.Event()
    stream = await gateway.stream_for("c1")
    stream.where(InquiryRaised).subscribe(lambda event: raised.set())
    first = asyncio.create_task(gateway.send_message("second", chat_id="c1"))
    ready = asyncio.Event()
    terminal_seen = asyncio.Event()
    resume = asyncio.Event()
    frames = []
    watcher = None
    queued = None

    async def collect():
        next_started = False
        next_completed = False
        async for event in ChatRuns().watch(gateway, "c1"):
            if event.type == "RUN_STARTED":
                frames.append({"id": event.run_id, "text": "", "terminal": None})
                ready.set()
            elif event.type == "TEXT_MESSAGE_CONTENT":
                frames[-1]["text"] += event.delta
            elif event.type in {"RUN_FINISHED", "RUN_ERROR"}:
                frames[-1]["terminal"] = event.type
                if next_completed:
                    return
            elif event.type == "CUSTOM":
                if event.name.endswith("TurnStarted"):
                    next_started = True
                elif event.name.endswith(("TurnCompleted", "TurnFailed", "TurnCancelled")):
                    if not next_started:
                        terminal_seen.set()
                        await resume.wait()
                    elif event.name.endswith("TurnCompleted"):
                        next_completed = True

    try:
        await asyncio.wait_for(raised.wait(), 5)
        watcher = asyncio.create_task(collect())
        await asyncio.wait_for(ready.wait(), 5)
        if outcome == "cancelled":
            assert await gateway.cancel_turn("c1")
        else:
            agent.answer.set()
        await asyncio.wait_for(gateway.saving.wait(), 5)
        await asyncio.wait_for(terminal_seen.wait(), 5)
        queued = asyncio.create_task(gateway.send_message("third", chat_id="c1"))
        gateway.save_allowed.set()
        await asyncio.gather(first, queued, return_exceptions=True)
        resume.set()
        await asyncio.wait_for(watcher, 5)
        assert len(frames) == 2
        assert frames[0]["terminal"] == ("RUN_FINISHED" if outcome == "success" else "RUN_ERROR")
        assert frames[1]["terminal"] == "RUN_FINISHED"
        assert frames[0]["id"] != frames[1]["id"]
        assert "queued answer" in frames[1]["text"]
        assert "old partial" not in frames[1]["text"]
    finally:
        agent.answer.set()
        gateway.save_allowed.set()
        resume.set()
        if watcher is not None and not watcher.done():
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        await asyncio.gather(
            *(task for task in (first, queued) if task is not None), return_exceptions=True
        )
        await gateway.close()


class _PauseBeforeTurnStartedGateway(Gateway):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.before_start = asyncio.Event()
        self.allow_start = asyncio.Event()

    async def emit_event(self, chat_id, event):
        if isinstance(event, TurnStarted):
            self.before_start.set()
            await self.allow_start.wait()
        return await super().emit_event(chat_id, event)


async def test_watch_join_before_turn_started_keeps_single_frame(paths):
    config = Config.for_paths(paths)
    config.gateway.chat_titles = False
    gateway = _PauseBeforeTurnStartedGateway(
        config, memory=False, agent_factory=fake_agent_factory(_Agent({}))
    )
    await gateway.start()
    frames = []
    ready = asyncio.Event()

    async def collect():
        async for event in ChatRuns().watch(gateway, "c1"):
            if event.type == "RUN_STARTED":
                frames.append({"id": event.run_id, "terminal": None})
                ready.set()
            elif event.type in {"RUN_FINISHED", "RUN_ERROR"}:
                frames[-1]["terminal"] = event.type
                return

    turn = asyncio.create_task(gateway.send_message("hello", chat_id="c1"))
    watcher = None
    try:
        await asyncio.wait_for(gateway.before_start.wait(), 5)
        watcher = asyncio.create_task(collect())
        await asyncio.wait_for(ready.wait(), 5)
        gateway.allow_start.set()
        await asyncio.wait_for(turn, 5)
        await asyncio.wait_for(watcher, 5)
        assert len(frames) == 1
        assert frames[0]["terminal"] == "RUN_FINISHED"
    finally:
        gateway.allow_start.set()
        if watcher is not None and not watcher.done():
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        await asyncio.gather(turn, return_exceptions=True)
        await gateway.close()


@pytest.mark.parametrize("foreign_outcome", ["failed", "cancelled"])
async def test_owned_run_ignores_later_queued_turn_failure_during_drain(paths, foreign_outcome):
    config = Config.for_paths(paths)
    config.gateway.chat_titles = False
    agent = _Interrupted(foreign_outcome, partial=True)
    gateway = Gateway(config, memory=False, agent_factory=fake_agent_factory(agent))
    await gateway.start()
    body = RunAgentInput(
        thread_id="c1",
        run_id="owned-1",
        state={},
        messages=[],
        tools=[],
        context=[],
        forwarded_props={},
    )
    raised = asyncio.Event()
    stream = await gateway.stream_for("c1")
    stream.where(InquiryRaised).subscribe(lambda event: raised.set())
    owned_done = asyncio.Event()
    resume = asyncio.Event()
    events = []
    foreign = None

    async def collect():
        async for event in ChatRuns().run(
            gateway, "c1", body, TurnRequest(text="first"), answer=None
        ):
            events.append(event)
            if event.type == "CUSTOM" and event.name.endswith("TurnCompleted"):
                owned_done.set()
                await resume.wait()

    runner = asyncio.create_task(collect())
    try:
        await asyncio.wait_for(owned_done.wait(), 5)
        foreign = asyncio.create_task(gateway.send_message("second", chat_id="c1"))
        await asyncio.wait_for(raised.wait(), 5)
        if foreign_outcome == "cancelled":
            assert await gateway.cancel_turn("c1")
        else:
            agent.answer.set()
        await asyncio.gather(foreign, return_exceptions=True)
        resume.set()
        await asyncio.wait_for(runner, 5)
        assert events[-1].type == "RUN_FINISHED"
        text = "".join(e.delta for e in events if e.type == "TEXT_MESSAGE_CONTENT")
        assert "previous answer" in text
        assert "old partial" not in text
    finally:
        agent.answer.set()
        resume.set()
        if not runner.done():
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
        if foreign is not None:
            await asyncio.gather(foreign, return_exceptions=True)
        await gateway.close()
