"""Reading the A2UI Skill the way the agent does, and writing a Card file to disk.

``skill_body`` and ``card_detail`` go through the same filtered view the agent's
plugin is built from, so what a test reads is what a turn would be handed.
"""

import asyncio
import json
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import yaml
from ag2.a2ui import A2UIMessageEvent
from ag2.context import ConversationContext
from ag2.events import ToolCallEvent
from ag2.stream import MemoryStream
from fastapi.testclient import TestClient

from assistant.a2ui import (
    CARD_PRIMITIVES,
    SUPPORTED_BASIC_COMPONENTS,
    durable_surfaces_from_messages,
    expanded_card_surface,
)
from assistant.a2ui_skill import A2UI_SKILL, PROTOCOL_RESOURCE, card_resource
from assistant.agent import resolve_a2ui_skill
from assistant.cards import bundled_cards_dir, load_cards
from assistant.config import Config
from assistant.events import A2UISurface
from assistant.gateway.app import create_app
from assistant.skills import FilteredSkillRuntime
from tests.support.apps import api, make_manager
from tests.support.chat import logged, wait_for

# One minimal Card: a title drawn in a Card, which is the smallest file that loads.
CARD = """
name: {name}
description: {description}{topic}
fields:
  title: {{type: string}}
required: [title]
layout:
  - {{id: root, component: Card, child: head}}
  - {{id: head, component: Text, text: {{path: /title}}}}
example: {{title: {example}}}
"""


PRICE_PATH = "prices.card-instance.yaml"
PRICE_RULE = {
    "path": PRICE_PATH,
    "symbol": "NVDA",
    "comparison": "<",
    "threshold": 150,
    "currency": "USD",
}
HOURLY = {"kind": "cron", "cron": "@hourly"}
QUOTE_SOURCE = {
    "tool": "get_quotes",
    "args": {"symbols": {"parameter": "tickers"}},
    "parameters": {"tickers": "AAPL, NVDA"},
    "interval_seconds": 60,
    "fields": {
        "title": {"type": "string"},
        "currency": {"type": "string"},
        "source": {"type": "string"},
        "status": {"type": "string"},
        "asOf": {"type": "string"},
        "quotes": {"type": "array"},
    },
    "required": ["title", "quotes"],
}


def fields_with_price(schema):
    quotes = {"type": "array", "items": {"properties": {"price": schema}}}
    return {**QUOTE_SOURCE["fields"], "quotes": quotes}


def price_board(**data):
    identity = str(uuid4())
    return json.dumps(
        {
            "kind": "card-instance",
            "format_version": 1,
            "instance_id": identity,
            "saved_at": datetime.now(UTC).isoformat(),
            "save_request_id": identity,
            "request_hash": "0" * 64,
            "message": {
                "surface_id": identity,
                "version": "1.0",
                "catalog_id": "https://ag2.ai/assistant/a2ui/catalog.json",
                "component": {"id": "root", "component": "Text", "text": "Prices"},
                "data": {"_sources": {"root": QUOTE_SOURCE}, **data},
                "title": "Prices",
                "intent": "",
            },
        }
    )


def upload_instance(client, pid, path, content):
    response = client.post(api(pid, "/files/upload"), files={"files": (path, content)})
    assert response.is_success, response.text


def upload_board(client, pid, path=PRICE_PATH, **data):
    upload_instance(client, pid, path, price_board(**data))


def watch_draft(rule, selection):
    return {"price_watch": rule, "watch_revision": selection["revision"]}


def quote(price, symbol="NVDA", currency="USD"):
    return {"symbol": symbol, "currency": currency, "price": price}


def link_workspace(paths, pid):
    """Keep the same files reachable through a symlink at the workspace root."""
    root = paths.profile_dir(pid) / "workspace"
    original = root.rename(root.with_name("original"))
    root.symlink_to(original, target_is_directory=True)


class DeferredQuote:
    """Hold a provider response until the test releases it from another thread."""

    def __init__(self, price):
        self.price = price
        self.pending = threading.Event()
        self.release = threading.Event()

    async def __call__(self, **args):
        self.pending.set()
        assert await asyncio.to_thread(self.release.wait, 5)
        return json.dumps({"title": "Markets", "quotes": [quote(self.price)]})


class WatchEvents(list):
    async def observe(self, profile, stream, event):
        self.append(event)


def create_watch(client, pid, schedule=HOURLY):
    upload_board(client, pid)
    response = client.post(
        api(pid, "/tasks"), json={"price_watch": PRICE_RULE, "schedule": schedule}
    )
    assert response.is_success, response.text
    return response.json()["task"]


def task_service(client, pid):
    return client.app.state.profiles.get(pid).require_tasks()


def tick(client, pid, slot):
    return client.portal.call(task_service(client, pid).tick, datetime.fromisoformat(slot))


@contextmanager
def block_watch_writes(paths, pid, pattern="/tasks/%"):
    """Reject matching writes without rolling back earlier statements in the transaction."""
    with closing(sqlite3.connect(paths.profile_dir(pid) / "tasks.db")) as writer:
        writer.execute(f"""
            CREATE TRIGGER unavailable BEFORE INSERT ON entries WHEN NEW.path LIKE '{pattern}'
            BEGIN SELECT RAISE(ABORT, 'temporary failure'); END
        """)
        try:
            yield
        finally:
            writer.execute("DROP TRIGGER unavailable")


def scheduled_check(client, pid, tid):
    url = api(pid, f"/tasks/{tid}")
    slot = client.get(url).json()["task"]["next_run_at"]
    assert tick(client, pid, slot) == [tid]
    wait_for(lambda: not client.app.state.profiles.activity.busy)
    return client.get(url).json()["task"]["last_run"]


def prime_watch(client, pid, rule, *, baseline_client=None):
    """Create a watch and complete its first check, optionally on a second Gateway."""
    upload_board(client, pid)
    task = client.post(api(pid, "/tasks"), json={"price_watch": rule}).json()["task"]
    baseline = check_now(baseline_client or client, pid, task["id"])
    assert baseline["status"] == "completed" and not baseline["watch_triggered"]
    return task["id"]


def watch_gateway(
    paths,
    *samples,
    models=None,
    provider=None,
    stream_observers=(),
    persist=True,
    env=None,
    local_timed_tasks=True,
):
    queue = iter(samples)

    async def quotes(symbols):
        assert symbols == "AAPL, NVDA"
        return json.dumps({"title": "Markets", "source": "Yahoo Finance", "quotes": next(queue)})

    manager = make_manager(
        paths,
        model_factory=models,
        persist=persist,
        stream_observers=stream_observers,
        env=env,
        local_timed_tasks=local_timed_tasks,
    )
    return TestClient(create_app(manager, card_source_tools={"get_quotes": provider or quotes}))


def run_with_saved_board(paths, pid, quotes, scenario):
    """Run concurrent source operations on the Profile Gateway's event loop."""
    manager = make_manager(paths, persist=True)
    app = create_app(manager, card_source_tools={"get_quotes": quotes})
    with TestClient(app) as client:
        upload_board(client, pid)
        url = api(pid, "/tasks/price-watch/sources")
        revision = client.get(url, params={"path": PRICE_PATH}).json()["revision"]
        sources = manager.get(pid).require_gateway().card_sources
        assert client.portal is not None
        client.portal.call(scenario, sources, revision)


def check_now(client, pid, tid):
    run = client.post(api(pid, f"/tasks/{tid}/run")).json()["run"]
    return wait_for_run(client, pid, run)


def wait_for_run(client, pid, run):
    deadline = time.monotonic() + 5
    while run["status"] == "running" and time.monotonic() < deadline:
        run = client.get(api(pid, f"/runs/{run['id']}")).json()["run"]
    return run


def card_definition(name: str = "Shelf") -> dict:
    """A minimal reusable definition with an independently filled title."""
    return yaml.safe_load(CARD.format(name=name, description="Books", topic="", example="Books"))


def write_card(
    directory: Path,
    name: str,
    description: str = "Use when the user asks what is on their shelf.",
    example: str = "Paperbacks",
    topic: str | None = None,
) -> Path:
    """Write one Card file into ``directory``, creating the directory if needed."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name.lower()}.card.yaml"
    line = "" if topic is None else f"\ntopic: {topic}"
    path.write_text(CARD.format(name=name, description=description, example=example, topic=line))
    return path


def a2ui_view(config: Config) -> FilteredSkillRuntime:
    """The A2UI Skill view one profile's agent reads through."""
    return resolve_a2ui_skill(config)


def context() -> ConversationContext:
    """A conversation context to read a skill with — a skill read is context-aware."""
    return ConversationContext(stream=MemoryStream(id="cards"))


async def skill_body(config: Config, view: FilteredSkillRuntime | None = None) -> str:
    """The A2UI Skill's body: the rules plus the index of the available Cards."""
    return await (view or a2ui_view(config)).read(A2UI_SKILL, context())


async def card_detail(config: Config, name: str, view: FilteredSkillRuntime | None = None) -> str:
    """One Card's own detail resource: its schema and its worked example."""
    return await (view or a2ui_view(config)).read_resource(
        A2UI_SKILL, card_resource(name), context()
    )


async def protocol(config: Config, view: FilteredSkillRuntime | None = None) -> str:
    """The A2UI protocol reference: composing views and drawing from the basic components."""
    return await (view or a2ui_view(config)).read_resource(A2UI_SKILL, PROTOCOL_RESOURCE, context())


async def draw(
    config: Config, card: str, args, view: FilteredSkillRuntime | None = None
) -> tuple[str, list[dict]]:
    """Run a Card's drawing script the way the agent does; its reply and the A2UI
    messages it published."""
    ctx = context()
    published: list[dict] = []

    async def collect(event) -> None:
        if isinstance(event, A2UIMessageEvent):
            published.append(event.message)

    ctx.stream.subscribe(collect)
    reply = await (view or a2ui_view(config)).execute(A2UI_SKILL, card, ctx, args)
    return reply, published


def author(script, args):
    return ToolCallEvent(
        name="run_skill_script",
        arguments=json.dumps(
            {
                "name": "card-author",
                "script": script,
                "args": args,
            }
        ),
    )


def replay(client, pid, chat="drafts"):
    return logged(client, client.app, pid, chat)


def send(client, pid, text="Draw", chat="drafts"):
    result = client.post(api(pid, "/message"), json={"text": text, "chat_id": chat})
    assert result.status_code == 200, result.text


def snapshot_message(source: dict) -> dict:
    """The rendering fields of a replayed message, with draft metadata omitted."""
    return {
        key: source[key]
        for key in ("version", "catalog_id", "component", "data", "title", "intent")
    }


def flat_surface(*components, data=None) -> A2UISurface:
    """A surface `s1` holding `components` flat, the one with id `root` drawn first."""
    return A2UISurface("s1", component={"id": "root", "_components": list(components)}, data=data)


def bundled_surface(name: str) -> A2UISurface:
    """A bundled Card drawn with its own example, expanded the way a client is sent it."""
    cards = load_cards(bundled_cards_dir(), SUPPORTED_BASIC_COMPONENTS | CARD_PRIMITIVES)
    card = cards[name]
    root = {**card.example, "id": "root", "component": card.name}
    messages = [
        {"version": "1.0", "createSurface": {"surfaceId": "w1"}},
        {"version": "1.0", "updateComponents": {"surfaceId": "w1", "components": [root]}},
    ]
    return expanded_card_surface(durable_surfaces_from_messages(messages)[0], cards)
