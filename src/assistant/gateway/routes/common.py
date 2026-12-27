"""Helpers shared by more than one route module (and by app.py's WebSocket
handlers, which are not routes and stay where they are).

A helper earns a place here only once a second caller appears in a different
module; one used by a single domain travels with that domain instead.
"""

import contextlib
from pathlib import Path

from fastapi import Depends

from assistant.card_sources.service import WatchSelection
from assistant.cards import CARD_SUFFIX, CardStateStore, bundled_cards_dir
from assistant.config import Config
from assistant.folders import READ, READ_WRITE
from assistant.gateway.profile_manager import ProfileManager, ProfileRuntime
from assistant.gateway.schemas.task import PriceWatchSources
from assistant.hitl import DurableAsker, GatewayAsker, NullAsker
from assistant.state_store import DISABLE_OWN, ORIGIN_PROFILE


def price_watch_sources(selection: WatchSelection) -> PriceWatchSources:
    return PriceWatchSources(revision=selection.revision, sources=selection.sources)


def with_card_sources(get_runtime, *, tools=None, executor=None):
    """Use the same injected providers for Card refresh and manual Task checks."""
    if tools is None and executor is None:
        return get_runtime

    def resolve(runtime: ProfileRuntime = Depends(get_runtime)) -> ProfileRuntime:
        sources = runtime.require_gateway().card_sources
        if tools is not None:
            sources.tools = {
                name: runner
                for name, runner in tools.items()
                if name in {"get_weather", "get_quotes"}
            }
        if executor is not None:
            sources.executor = executor
        return runtime

    return resolve


def purge_card_state(config: Config, name: str, origin: str) -> None:
    """Clear only the deleted Card's own or shared availability records."""
    store = CardStateStore(config.root_dir)
    if origin == ORIGIN_PROFILE:
        store.set_suppressed(name, config.data_dir.name, False, kind=DISABLE_OWN)
    else:
        store.purge(name)


def shared_card_file(config: Config, path: str) -> tuple[Path | None, str | None]:
    """The mounted layer and mode for an immediate Card file that stays inside its layer."""
    candidate = Path(path)
    if not candidate.is_absolute() or not candidate.name.endswith(CARD_SUFFIX):
        return None, None
    for directory, mode in ((bundled_cards_dir(), READ), (config.paths.cards_dir, READ_WRITE)):
        root = directory.resolve()
        if candidate.parent.resolve() == root and candidate.resolve().parent == root:
            return root, mode
    return None, None


async def refresh_all(manager: ProfileManager) -> None:
    """Refresh configuration consumers and retire resources after an install-wide change."""
    for runtime in list(manager.runtimes()):
        with contextlib.suppress(Exception):
            await manager.refresh(runtime.pid)


async def scope_task_id(runtime: ProfileRuntime, chat_id: str) -> str:
    """The task whose Folder Grants the ``chat_id`` scope token names: ``task:{id}`` (an
    open Task page) directly, ``task-run:{run_id}`` (a run thread) via ``get_run``, else
    ``""`` (a real chat id or none) — ADR 0006/0013.

    Shared because the Thread scope is decoded identically wherever a Grant is
    resolved: by every ``/files/*`` route and by ``/folders/roots``, which are two
    domains and so two modules.
    """
    if chat_id.startswith("task:"):
        return chat_id.removeprefix("task:")
    if chat_id.startswith("task-run:") and runtime.tasks is not None:
        with contextlib.suppress(Exception):
            run = await runtime.tasks.get_run(chat_id.removeprefix("task-run:"))
            return (run or {}).get("task_id") or ""
    return ""


def chat_asker(runtime: ProfileRuntime, chat_id: str):
    """Durable, inline HITL for a chat turn: the agent's question persists as an
    Inquiry and surfaces inline on this chat's stream (InquiryRaised),
    answerable from the thread or the strip. Falls back to the transient HITL
    registry if the inquiry store isn't available."""
    inquiries = runtime.tasks.inquiries if runtime.tasks is not None else None
    if inquiries is None:
        return GatewayAsker(runtime.hitl)
    return DurableAsker(NullAsker(), inquiries, chat=chat_id)
