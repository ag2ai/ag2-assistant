"""Builders for the system under test: an install layout, a ProfileManager, an app.

Everything here is a plain function, so tests import it directly instead of relying
on fixtures — the fixtures in ``conftest.py`` are thin wrappers over these.
"""

import asyncio
import contextlib
import json
import socket
import time
from dataclasses import dataclass
from types import SimpleNamespace

from ag2 import Agent
from ag2.acp import SessionConfig
from ag2.middleware import Middleware
from ag2.testing import TestConfig
from httpx import ASGITransport, AsyncClient
from telegram import Bot

from assistant.acp.chats import ChatBackedStorage, ChatTrackingACPAgent
from assistant.agent import create_agent
from assistant.channels.telegram import TelegramChannel
from assistant.codex_auth import CodexAuthError
from assistant.compaction import (
    BudgetedModelConfig,
    CheckpointMiddleware,
    CompactingAgent,
    read_compaction_source,
)
from assistant.config import load_config
from assistant.connections import ConnectionStore
from assistant.gateway.app import create_app
from assistant.gateway.core import Gateway
from assistant.gateway.profile_manager import ProfileManager, resolve_active_profile
from assistant.memory import knowledge_plugin
from assistant.pairing import PairingStore
from assistant.paths import Paths
from assistant.peers import PeerStore
from assistant.profiles import ProfileRegistry
from tests.support.fakes import (
    ScriptedModels,
    TelegramPrompts,
    fake_agent_factory,
    fake_channel_factory,
    fake_summary_factory,
    fake_title_factory,
)
from tests.support.http import TelegramUploadAPI


def compacting_agent(config, knowledge, *, tools=(), trim=None, **options):
    agent = CompactingAgent(
        "chat",
        config=BudgetedModelConfig(config),
        plugins=[knowledge_plugin(knowledge), *options.pop("plugins", ())],
        tools=[read_compaction_source, *tools],
        **options,
    )
    agent.insert_middleware(
        Middleware(
            CheckpointMiddleware,
            strategy=knowledge.compact,
            store=knowledge.store,
            actor="chat",
            trim=trim,
        )
    )
    return agent


def make_paths(root) -> Paths:
    """An isolated layout under ``root`` — the plain-function form of the ``paths``
    fixture, for helpers that already receive a tmp dir."""
    return Paths(
        root=root / "state",
        workspace=root / "workspace",
        codex_auth=root / "codex-cli-auth.json",
        home=root / "home",
    )


def make_manager(
    paths=None,
    *,
    env=None,
    task_outcome=None,
    persist=False,
    memory=False,
    agent_factory=None,
    channel_factory=None,
    stream_observers=(),
    title_factory=None,
    summary_factory=None,
    made=None,
    model_factory=None,
    environment_factory=None,
    plugins=(),
    voice_factory=None,
    local_timed_tasks=True,
):
    """A ProfileManager over ``paths`` (or the HOME-isolated layout) whose every
    network-touching collaborator is a fake unless the caller injects its own.
    ``made`` collects the channels the default channel factory builds."""
    return ProfileManager(
        paths,
        env=env,
        memory=memory,
        persist=persist,
        task_outcome=task_outcome,
        agent_factory=agent_factory
        or (create_agent if model_factory is not None else fake_agent_factory()),
        stream_observers=stream_observers,
        model_factory=model_factory,
        environment_factory=environment_factory,
        channel_factory=channel_factory or fake_channel_factory(made),
        title_factory=title_factory or fake_title_factory(),
        summary_factory=summary_factory or fake_summary_factory(),
        plugins=plugins,
        voice_factory=voice_factory,
        local_timed_tasks=local_timed_tasks,
    )


@dataclass
class PairedTelegram:
    gateway: Gateway
    channel: TelegramChannel
    prompts: TelegramPrompts
    bot: Bot
    browser: AsyncClient
    profile_id: str
    chat_id: str

    @property
    def workspace(self):
        return self.gateway.config.workspace_dir

    async def send(self, text: str, *, thread_id: int | None = None) -> None:
        message = self.prompts.incoming(text)
        message.message_thread_id, message.is_topic_message = thread_id, thread_id is not None
        await self.channel._on_message(
            SimpleNamespace(message=message), SimpleNamespace(bot=self.bot)
        )

    def chat_route(self, suffix: str) -> str:
        return api(self.profile_id, f"/chats/{self.chat_id}/{suffix}")


@contextlib.asynccontextmanager
async def paired_telegram(paths: Paths, models: ScriptedModels, uploads: TelegramUploadAPI):
    registry = ProfileRegistry(paths)
    profile = registry.create_profile("Channel", "#109e91")
    connection = ConnectionStore(paths).create_connection(
        "telegram", tokens={"TELEGRAM_BOT_TOKEN": "123:fake"}
    )
    registry.set_connection_default(connection.id, profile.id)
    PairingStore(paths).add_account(connection.id, "7", platform="telegram")
    chat_id = "shared-chat"
    PeerStore(paths).attach(connection.id, "42", chat_id, platform="telegram", sender="7")
    manager = make_manager(paths, model_factory=models, persist=True)
    app = create_app(manager)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as browser,
        uploads.bot() as bot,
    ):
        runtime = manager.get(profile.id)
        assert runtime is not None
        gateway = runtime.require_gateway()
        gateway.config.workspace_dir.mkdir(parents=True, exist_ok=True)
        channel = TelegramChannel(token="fake-token", connection=connection.id)
        prompts = TelegramPrompts()
        channel._app = SimpleNamespace(bot=prompts)
        channel._router = manager.router
        yield PairedTelegram(gateway, channel, prompts, bot, browser, profile.id, chat_id)


def make_profile_app(
    paths=None,
    *,
    name="Test",
    accent="#109e91",
    env=None,
    persist=False,
    memory=False,
    agent_factory=None,
    channel_factory=None,
    title_factory=None,
    summary_factory=None,
    voice_factory=None,
    local_timed_tasks=True,
    **app_kwargs,
):
    """Build a create_app FastAPI app around a ProfileManager with ONE profile.

    Returns ``(app, pid)``. ``paths`` is the install layout to run on; omitted, it
    comes from the isolated environment the autouse HOME fixture sets up. The profile
    is created in the registry before start() so lifespan boots it; hit
    ``/api/p/{pid}/…``. Every collaborator that would reach the network (agent,
    channels, the cheap-model helpers) defaults to a fake; ``app_kwargs`` go straight
    to ``create_app`` (codex_client, google, llm_probe, …). ``env`` is the ambient
    environment the install resolves from (PATH, AG2ASSISTANT_*), empty by default.
    """

    paths = paths if paths is not None else load_config().paths
    meta = ProfileRegistry(paths).create_profile(name, accent)
    paths.profile_dir(meta.id).mkdir(parents=True, exist_ok=True)
    manager = make_manager(
        paths,
        env=env,
        memory=memory,
        persist=persist,
        agent_factory=agent_factory,
        channel_factory=channel_factory,
        title_factory=title_factory,
        summary_factory=summary_factory,
        voice_factory=voice_factory,
        local_timed_tasks=local_timed_tasks,
    )
    app = create_app(
        manager,
        persist=persist,
        code_reader=no_loopback_code_reader,
        **app_kwargs,
    )
    return app, meta.id


def no_loopback_code_reader(state: str) -> str:
    """A ChatGPT sign-in code reader that gives up at once. The real one binds the
    loopback callback port and blocks for five minutes, which would outlive the test."""
    raise CodexAuthError("no loopback listener in tests")


def api(pid: str, path: str = "") -> str:
    """Profile-scoped route prefix helper for tests: api('work', '/chats')."""
    return f"/api/p/{pid}{path}"


def write_codex_session(paths, *, access_token="TOK", refresh_token="RX", account_id="acc") -> None:
    """Put a real signed-in ChatGPT session on disk, so ``CodexAuth`` reports it
    without the network (a refresh_token that is still fresh is never exchanged)."""
    paths.codex_tokens.parent.mkdir(parents=True, exist_ok=True)
    paths.codex_tokens.write_text(
        json.dumps(
            {
                "access_token": access_token,
                "refresh_token": refresh_token,
                "account_id": account_id,
                "expires_at": time.time() + 3600,
            }
        )
    )


def turn_catalog(client, models, pid: str) -> str:
    """The Skill catalog offered to a real Agent through the public message route."""
    response = client.post(
        api(pid, "/message"), json={"text": "capabilities", "chat_id": "refresh"}
    )
    assert response.status_code == 200, response.text
    prompt = "\n".join(models.requests[-1][1])
    return prompt.split("<available_skills>", 1)[-1].split("</available_skills>", 1)[0]


def real_gateway(config, **kwargs):
    """A production Gateway with deterministic background naming for acceptance tests."""
    return Gateway(config, title_factory=fake_title_factory(), **kwargs)


def make_acp_agent(paths, pid: str, *, connection_id: str = "acp:test", activity=None):
    """Build a chat-tracking ACP agent over a local scripted model."""
    _, config, _ = resolve_active_profile(pid, paths=paths, env={})
    storage = ChatBackedStorage(paths=paths, data_dir=config.data_dir, profile=pid)
    agent = Agent(name="acp-test", config=TestConfig("42"))
    served = ChatTrackingACPAgent(
        agent,
        name="AG2 Assistant",
        version="0.0.0-test",
        sessions=SessionConfig(storage=storage, retain_history=True),
        chat_storage=storage,
        connection_id=connection_id,
        activity=activity,
    )
    return served, storage, config


def free_port() -> int:
    """A loopback port nothing is listening on yet — released before the caller binds it."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def wait_listening(host: str, port: int, timeout: float = 5.0) -> None:
    """Poll a raw TCP connect until ``serve_ws``'s uvicorn instance is accepting."""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while True:
        try:
            _, writer = await asyncio.open_connection(host, port)
        except OSError:
            if loop.time() > deadline:
                raise
            await asyncio.sleep(0.02)
            continue
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        return
