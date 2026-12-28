"""Fake collaborators and the factories that hand them out.

Everything the gateway would otherwise reach the network for — the turn agent, a
platform channel, the one-shot cheap-model helpers — is injected, so a test picks
its own stand-in instead of patching a module attribute.
"""

import asyncio
import json
import types
from contextlib import asynccontextmanager
from pathlib import PurePosixPath
from typing import Literal

from acp import schema as acp_schema
from ag2 import Agent
from ag2.events import ModelMessage, ModelResponse, ToolCallEvent, ToolCallsEvent
from ag2.knowledge import SqliteKnowledgeStore
from ag2.testing import TestClient, TestConfig
from ag2.tools.sandbox.base import ExecResult
from fast_depends import Provider

from assistant.channels.telegram import WORKING_PLACEHOLDER
from assistant.compaction import CHECKPOINT_SCHEMA
from assistant.gateway.history import ChatEventLog
from assistant.permissions import DENY


class TransientChatEventLog(ChatEventLog):
    """The real chat log, failing its next load or replay once ``fail_once`` arms it."""

    def __init__(self, store, **options):
        super().__init__(store, **options)
        self._failing: Literal["load", "replay"] | None = None

    def fail_once(self, stage: Literal["load", "replay"]) -> None:
        self._failing = stage

    def _maybe_fail(self, stage: Literal["load", "replay"]) -> None:
        if self._failing == stage:
            self._failing = None
            raise OSError("synthetic transient history read failure")

    async def load_current(self, stream_id):
        self._maybe_fail("load")
        return await super().load_current(stream_id)

    async def load_for_display(self, stream_id):
        self._maybe_fail("load")
        return await super().load_for_display(stream_id)

    async def replay(self, stream_id, current, archive=None):
        self._maybe_fail("replay")
        return await super().replay(stream_id, current, archive)


def text_block(text: str) -> acp_schema.TextContentBlock:
    """An ACP text content block for a prompt."""
    return acp_schema.TextContentBlock(text=text)


def checkpoint_json(goal="Continue the task", needed_skills=()):
    return json.dumps(
        {
            "goal": goal,
            "constraints": ["Keep the user's current constraints"],
            "decisions": [],
            "completed": [],
            "artifacts": [],
            "pending": [],
            "unknown_outcomes": [],
            "next_action": "Continue",
            "needed_skills": list(needed_skills),
            "resource_refs": [],
        }
    )


class CheckpointTestConfig(TestConfig):
    """A scripted model with a separate, configurable checkpoint response."""

    def __init__(self, *events, checkpoint=None, before_call=None, **kwargs):
        super().__init__(*events, **kwargs)
        self.checkpoint = checkpoint or checkpoint_json()
        self.before_call = before_call
        self.requests = []

    def create(self):
        return CheckpointTestClient(self, super().create())


class CheckpointTestClient:
    def __init__(self, config, client):
        self.config, self.client = config, client

    async def __call__(self, messages, context, **options):
        self.config.requests.append((tuple(messages), tuple(context.prompt), options))
        if self.config.before_call is not None:
            await self.config.before_call(messages, context, options)
        if options.get("response_schema") is CHECKPOINT_SCHEMA:
            if isinstance(self.config.checkpoint, BaseException):
                raise self.config.checkpoint
            if isinstance(self.config.checkpoint, ToolCallEvent):
                return ModelResponse(tool_calls=ToolCallsEvent([self.config.checkpoint]))
            return ModelResponse(ModelMessage(self.config.checkpoint))
        return await self.client(messages, context, **options)


class FakeReply:
    """Minimal stand-in for AgentReply."""

    def __init__(self, body: str | None):
        self.body = body
        self.response = ModelResponse(None if body is None else ModelMessage(body))


class FakeRun:
    """Stand-in for AG2's ``AgentRun`` — the turn handle the gateway drives.

    Mirrors the contract the gateway relies on: ``result()`` is driven by a task the
    caller can cancel (cancelling the await cancels the turn), ``enqueue`` appends to
    the *stream's* inbox (that's where AG2 keeps it, which is why a fed message is
    drained by the running turn), and the scope cancels a still-running turn on exit.
    The turn itself is whatever the fake agent's ``ask`` does.
    """

    def __init__(self, agent, msg, kwargs):
        self._agent = agent
        self._msg = msg
        self._kwargs = kwargs
        self._task = None
        self.stream = kwargs.get("stream")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        if self._task is not None and not self._task.done():
            self._task.cancel()
        return False

    def _ensure(self):
        if self._task is None:
            self._task = asyncio.ensure_future(self._agent.ask(*self._msg, **self._kwargs))
        return self._task

    def start(self) -> None:
        self._ensure()

    def enqueue(self, *content) -> None:
        if self.stream is not None:
            self.stream.enqueue(*content)

    async def result(self):
        task = self._ensure()
        try:
            return await task
        except asyncio.CancelledError:
            task.cancel()
            raise


class FakeRunMixin:
    """Gives an ``ask``-only fake agent the ``run()`` surface the gateway drives, so a
    fake still only has to define ``ask`` (AG2's ``ask`` is likewise ``run`` + result)."""

    # The static prompt a real agent is built with: its persona and its plugins' text.
    system_prompt: tuple[str, ...] = ()

    def run(self, *msg, **kwargs) -> FakeRun:
        if "prompt" not in kwargs:
            kwargs["prompt"] = [
                *self.system_prompt,
                *(part for plugin in kwargs.get("plugins", ()) for part in plugin._system_prompt),
            ]
        return FakeRun(self, msg, kwargs)


class FakeActionsMixin:
    """Gives a fake agent the DI surface AG2 resolves an A2UI server action against
    — the dependencies, variables and provider ``build_server_action_context`` reads."""

    _agent_dependencies = types.MappingProxyType({})
    _agent_variables = types.MappingProxyType({})
    dependency_provider = Provider()


class FakeAgent(FakeRunMixin, FakeActionsMixin):
    """Deterministic fake agent: echo[N] proves per-chat continuity; empty tools."""

    def __init__(self):
        self._counts: dict = {}
        self.tools = []

    async def ask(self, *msg, stream=None, **kwargs) -> FakeReply:
        sid = getattr(stream, "id", "default")
        self._counts[sid] = self._counts.get(sid, 0) + 1
        return FakeReply(f"echo[{self._counts[sid]}]: {msg[0]}")


class ModelNamingAgent(FakeRunMixin):
    """A fake agent that answers with the model its config was built from, so a turn's
    reply names the model configuration the turn actually resolved to."""

    def __init__(self, config, unusable=()):
        self.config = config
        self.unusable = unusable
        self.tools = []

    async def ask(self, *msg, stream=None, config=None, **kwargs) -> FakeReply:
        name = config.model if config is not None else self.config.llm.model
        if name in self.unusable:
            raise RuntimeError(f"{name} cannot run")
        return FakeReply(name)


def model_naming_agent_factory(unusable=()):
    """A ``create_agent``-shaped factory handing out ``ModelNamingAgent``s. Any model
    named in ``unusable`` raises at build time — a configuration that exists but cannot
    run (no key, not signed in), which fails the turn rather than being rescued."""

    def factory(config, **kwargs):
        if config.llm.model in unusable:
            raise RuntimeError(f"{config.llm.model} cannot run")
        return ModelNamingAgent(config, unusable)

    return factory


def failing_agent_factory(fail_for):
    """Raise while building an Agent for any Profile named in ``fail_for``."""

    def factory(config, **kwargs):
        pid = config.data_dir.name
        if pid in fail_for:
            raise RuntimeError(f"agent build exploded for {pid}")
        return FakeAgent()

    return factory


class FakeChannel:
    """Stand-in Channel: records the Connection and token(s) it was built with, plus
    start/stop/notify, without touching a network."""

    def __init__(self, platform: str, connection: str = "", **tokens):
        self.platform = platform
        self.connection = connection
        self.tokens = tokens
        self.started = False
        self.stopped = False
        self.router = None
        self.sent: list[tuple[str, str]] = []

    async def start(self, router) -> None:
        self.started = True
        self.router = router

    async def stop(self) -> None:
        self.stopped = True

    async def notify(self, chat_id: str, text: str) -> None:
        self.sent.append((chat_id, text))


class FakeStructuredAgent:
    """Stand-in for a one-shot cheap-model agent (chat titles, run summaries): the
    ``ask_structured`` native path, returning a canned structured result."""

    config = object()  # a real ag2.Agent always carries one; picks the native path

    def __init__(self, out):
        self._out = out

    async def ask(self, prompt, response_schema=None):
        class _Reply:
            async def content(_self):
                return self._out

        return _Reply()


def fake_agent_factory(agent=None, built=None):
    """A ``create_agent``-shaped factory handing out fakes, so no runtime touches an
    LLM. ``agent`` may be an agent instance (reused for every profile) or a callable
    building one; omitted, each call gets a fresh ``FakeAgent``. Pass ``built`` to
    collect the config every build was asked for — an agent rebuild is how a runtime
    reload is observed."""

    def factory(config, **kwargs):
        if built is not None:
            built.append(config)
        if agent is None:
            return FakeAgent()
        return agent(config, **kwargs) if callable(agent) else agent

    return factory


def fake_channel_factory(made=None):
    """A ``get_channel``-shaped factory handing out ``FakeChannel``s. Pass a list to
    collect every channel it builds."""

    def factory(platform, connection="", **tokens):
        channel = FakeChannel(platform, connection=connection, **tokens)
        if made is not None:
            made.append(channel)
        return channel

    return factory


def _canned(**fields):
    """A bare object carrying ``fields`` — what ``ask_structured`` hands back."""
    return type("Out", (), fields)()


def fake_title_factory(title="Fake Title", built=None):
    """A titler factory whose one-shot agent always answers ``title``. Pass ``built`` to
    collect the config each titler was built from — which model named the chat."""

    def factory(config):
        if built is not None:
            built.append(config)
        return FakeStructuredAgent(_canned(title=title))

    return factory


def fake_summary_factory(summary="Fake summary.", name="Fake Task", description="", built=None):
    """A distiller factory for run summaries AND task auto-naming (one fake answers
    both schemas — each reader picks the field it needs). Pass ``built`` to collect the
    config each distiller was built from — which model summarised the run."""

    def factory(config):
        if built is not None:
            built.append(config)
        return FakeStructuredAgent(_canned(summary=summary, name=name, description=description))

    return factory


class ScriptedModels:
    """Real TestModel clients recording requests and executing a supplied response script."""

    def __init__(self, script=None, before_call=None):
        self.script = script or (lambda config, model: ["done"])
        self.before_call = before_call
        self.requests = []

    def __call__(self, config, model=None):
        return _RecordingModel(self, config.model_copy(deep=True), model)


class FirstModelCallGate:
    """Hold the first model call while another client addresses the same Chat."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def hold(self, messages, context) -> None:
        if not self.entered.is_set():
            self.entered.set()
            await self.release.wait()


class ControlledHistory:
    """A real SQLite history store with a controllable failed-write boundary."""

    def __init__(self, path):
        self.inner = SqliteKnowledgeStore(str(path))
        self.fail = False
        self.saved_status_fails = False

    async def write(self, path, content):
        if self.fail or (self.saved_status_fails and "CardDefinitionSaved" in content):
            raise OSError("History write unavailable")
        await self.inner.write(path, content)

    def __getattr__(self, name):
        return getattr(self.inner, name)


class _RecordingModel(TestConfig):
    def __init__(self, models, config, model):
        self.models, self.config, self.selected_model = models, config, model
        super().__init__()

    def create(self):
        return _RecordingClient(self.models, self.config, self.selected_model)


class _RecordingClient(TestClient):
    def __init__(self, models, config, model):
        self.models, self.config, self.selected_model = models, config, model
        super().__init__(*models.script(config, model), raise_tool_errors=False)

    async def __call__(self, messages, context, **kwargs):
        schemas = tuple(kwargs.get("tools", ()))
        kwargs["tools"] = schemas
        self.models.requests.append(
            (self.config, tuple(context.prompt), schemas, tuple(messages), self.selected_model)
        )
        if self.models.before_call is not None:
            await self.models.before_call(messages, context)
        return await super().__call__(messages, context, **kwargs)


class SignallingSqliteStore(SqliteKnowledgeStore):
    """A real SQLite store signalling when a designated write starts."""

    def __init__(self, path):
        super().__init__(path)
        self.entered = asyncio.Event()
        self.reading = asyncio.Event()

    async def write(self, path, content):
        if content == "blocked":
            self.entered.set()
        await super().write(path, content)

    async def list_versions_under(self, path):
        self.reading.set()
        return await super().list_versions_under(path)


class StatefulEnvironment:
    """An environment factory double whose executions expose retained sandbox state."""

    workdir = PurePosixPath("/workspace")
    host_workdir = None
    supported_languages = ("python",)

    def __init__(self, **kwargs):
        self.settings = kwargs
        self.value = 0
        self.closed = False

    @asynccontextmanager
    async def open(self, context=None):
        if self.closed:
            raise RuntimeError("Environment disposed")
        yield self

    async def exec(self, argv, **kwargs):
        if self.closed:
            raise RuntimeError("Environment disposed")
        self.value += 1
        return ExecResult(output=str(self.value), exit_code=0)

    async def aclose(self):
        if self.closed:
            raise RuntimeError("Environment disposed twice")
        self.closed = True


def pong_agent_factory():
    """A real, ACP-wrappable Agent that always replies "pong"."""
    return fake_agent_factory(
        agent=lambda config, **kwargs: Agent(name="acp-settings-test", config=TestConfig("pong"))
    )


class FakeTelegramMessage:
    """A Telegram message the adapter edits, replies under or deletes; a reply it
    puts up lands with `bot` when it has one. A rich message has no text."""

    def __init__(
        self, chat_id: int = 42, message_id: int = 1, thread_id: int | None = None, bot=None
    ):
        self.chat = types.SimpleNamespace(id=chat_id, type="private", PRIVATE="private")
        self.message_id = message_id
        self.message_thread_id = thread_id
        self.is_topic_message = thread_id is not None
        self.bot = bot
        self.text: str | None = None
        self.deleted = False

    async def edit_text(self, text, reply_markup=None):
        self.text = text

    async def reply_text(self, text, reply_markup=None):
        if self.bot is None:
            return FakeTelegramMessage(self.chat.id)
        return await self.bot.send_message(self.chat.id, text, reply_markup=reply_markup)

    async def delete(self):
        self.deleted = True


class FakeTelegramBot:
    """A Bot API peer keeping every message, rich body, ephemeral reply and widget it was
    sent; each flag makes it refuse or accept one kind of raw call."""

    def __init__(
        self,
        refuse: bool = False,
        ephemeral_replies: bool = True,
        accepts_widgets: bool = False,
        widget_answers: bool = True,
    ) -> None:
        self.refuse = refuse
        self.ephemeral_replies = ephemeral_replies
        self.accepts_widgets = accepts_widgets
        self.widget_answers = widget_answers
        # The sendWidget arguments per widget message, and (query id, data) per answer.
        self.widgets: dict[int, dict] = {}
        self.answered: list[tuple[str, str | None]] = []
        # (callback_query_id, text) per ephemeral reply shown only to the tapper.
        self.ephemeral: list[tuple[str, str]] = []
        self.messages: list[FakeTelegramMessage] = []
        self.rich: dict[int, dict] = {}
        self.markups: dict[int, object] = {}

    def _put(self, chat_id, text, thread_id=None) -> FakeTelegramMessage:
        message = FakeTelegramMessage(int(chat_id), len(self.messages) + 100, thread_id, self)
        message.text = text
        self.messages.append(message)
        return message

    def incoming(self, text: str, user_id: int = 7) -> FakeTelegramMessage:
        """A direct text message from user `user_id`, as PTB hands it to the handler."""
        message = FakeTelegramMessage(bot=self)
        message.text = text
        message.caption = None
        message.from_user = types.SimpleNamespace(
            id=user_id, full_name="Test User", username="tester"
        )
        message.reply_to_message = None
        for attr in ("document", "photo", "audio", "voice", "video"):
            setattr(message, attr, None)
        return message

    async def send_message(self, chat_id, text, reply_markup=None, message_thread_id=None):
        message = self._put(chat_id, text, message_thread_id)
        self.markups[message.message_id] = reply_markup
        return message

    async def send_message_draft(self, *args, **kwargs):
        return True

    async def edit_message_text(self, text, chat_id, message_id, reply_markup=None):
        self.find(message_id).text = text
        self.markups[message_id] = reply_markup

    async def do_api_request(self, endpoint, api_kwargs=None):
        if self.refuse:
            raise RuntimeError("Bad Request: can't parse rich message")
        kwargs = dict(api_kwargs or {})
        if "ephemeral_message_parameters" in kwargs:
            if not self.ephemeral_replies:
                raise RuntimeError("Bad Request: ephemeral replies are not allowed here")
            if "chat_id" not in kwargs:
                raise RuntimeError("Bad Request: chat_id is required")
            params = json.loads(kwargs["ephemeral_message_parameters"])
            self.ephemeral.append((params["callback_query_id"], kwargs["text"]))
            return True
        if self.accepts_widgets and endpoint == "sendWidget":
            message = self._put(kwargs["chat_id"], None, kwargs.get("message_thread_id"))
            self.widgets[message.message_id] = kwargs
            return {"message_id": message.message_id}
        if self.accepts_widgets and endpoint == "answerWidgetQuery":
            if not self.widget_answers:
                raise RuntimeError("Bad Request: query is too old")
            self.answered.append((kwargs["widget_query_id"], kwargs.get("data")))
            return True
        if endpoint == "sendRichMessage":
            message = self._put(kwargs["chat_id"], None, kwargs.get("message_thread_id"))
        elif endpoint == "editMessageText":
            message = self.find(kwargs["message_id"])
            message.text = None
        else:
            raise RuntimeError(f"Bad Request: method {endpoint} not found")
        self.rich[message.message_id] = json.loads(kwargs["rich_message"])
        return {"message_id": message.message_id}

    async def delete_message(self, chat_id, message_id):
        self.find(message_id).deleted = True
        return True

    def find(self, message_id: int) -> FakeTelegramMessage:
        return next(m for m in self.messages if m.message_id == message_id)

    def shown(self) -> list[str | None]:
        """What each message still up reads as: its text, its rich Markdown or HTML, or
        its widget's HTML."""
        out = []
        for m in self.messages:
            if m.deleted:
                continue
            rich = self.rich.get(m.message_id, {})
            widget = self.widgets.get(m.message_id, {}).get("html")
            out.append(
                m.text if m.text is not None else rich.get("markdown") or rich.get("html") or widget
            )
        return out


class TelegramPrompts(FakeTelegramBot):
    """Record placeholders and expose taps for permission prompts."""

    def __init__(self) -> None:
        super().__init__()
        self.placeholders: asyncio.Queue[FakeTelegramMessage] = asyncio.Queue()
        self.permission_prompts: asyncio.Queue = asyncio.Queue()

    async def send_message(self, chat_id, text, reply_markup=None, message_thread_id=None):
        message = await super().send_message(chat_id, text, reply_markup, message_thread_id)
        if text == WORKING_PLACEHOLDER:
            self.placeholders.put_nowait(message)
        if reply_markup is not None:
            for row in reply_markup.inline_keyboard:
                for button in row:
                    if button.text == DENY:
                        self.permission_prompts.put_nowait(
                            telegram_tap(button.callback_data, message)
                        )
        return message


def telegram_tap(data: str, message: FakeTelegramMessage, user_id: int = 7):
    """The update Telegram delivers when user `user_id` taps a button under `message`."""

    async def answer(*args, **kwargs):
        return None

    return types.SimpleNamespace(
        callback_query=types.SimpleNamespace(
            id=f"tap-{user_id}-{message.message_id}",
            data=data,
            message=message,
            from_user=types.SimpleNamespace(id=user_id, full_name="Test User", username="tester"),
            answer=answer,
        )
    )


def widget_tap(data: str, message: FakeTelegramMessage, user_id: int = 7):
    """The update Telegram delivers when user `user_id` taps a button asking `data` in the
    widget `message` shows, as PTB 22.8 hands it over: unparsed, in `api_kwargs`."""
    query = {
        "id": f"wq-{user_id}-{message.message_id}",
        "from": {"id": user_id, "is_bot": False, "first_name": "Test", "username": "tester"},
        "chat": {"id": message.chat.id, "type": message.chat.type},
        "message_id": message.message_id,
        "chat_instance": "ci",
        "type": {"type": "data"},
        "data": data,
    }
    return types.SimpleNamespace(api_kwargs={"widget_query": query})


class FakeGateway:
    def __init__(self, reply="run reply", hang=False, folders=None, permissions=None):
        self.sent, self.cancelled, self.deleted = [], [], []
        self._reply, self._hang = reply, hang
        self._gate = asyncio.Event()
        self.folders = folders  # None unless a workdir-grant test wires one in
        self.permissions = permissions  # None unless a task-scoped-rules test wires one in

    async def send_message(
        self, text, chat_id="default", asker=None, surface="", llm_config_id=None, **kw
    ):
        self.sent.append(
            {"text": text, "chat_id": chat_id, "surface": surface, "model": llm_config_id}
        )
        if self._hang:
            await self._gate.wait()
            return ""  # a user-stopped turn returns "" (TurnCancelled path)
        return self._reply

    async def cancel_turn(self, chat_id, reason="Stopped"):
        self.cancelled.append(chat_id)
        self._gate.set()
        return True

    async def delete_chat(self, chat_id):
        self.deleted.append(chat_id)
        return True
