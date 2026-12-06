"""Transient room reference data for ACP turns."""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypedDict

import httpx2
from acp.schema import TextContentBlock
from ag2.acp.executor import META_VARIABLE
from ag2.config.client import LLMClient
from ag2.events import BaseEvent, ModelRequest, TextInput
from ag2.middleware import BaseMiddleware

from assistant.acp.room_context_validation import (
    ROOM_CONTEXT_GUIDANCE,
    render_room_context,
    validate_room_context,
)

CONTENT_META_KEY = "ag2/room_context"
TASK_META_KEY = "ag2/task"
PREPARED_META_KEY = "assistant/transient-room-context"


class RoomContextEnvelope(TypedDict):
    id: str
    channel_id: str
    access_tier: str
    source_message_id: str | None
    room_context_binding: object
    room_context: object


@dataclass(frozen=True)
class PreparedRoomContext:
    envelope: RoomContextEnvelope | None = field(default=None, repr=False)
    agent_id: str | None = None
    clock: Callable[[], float] = field(default=time.time, repr=False)

    def packet(self) -> dict | None:
        if self.envelope is None:
            return None
        return validate_room_context(self.envelope, agent_id=self.agent_id, now=int(self.clock()))


class RoomContextSession(BaseEvent):
    """Content-free marker excluding this conversation from passive profile learning."""

    __conversational__ = False


class TransientRoomContextInput(ModelRequest):
    """Model-only reference data excluded from durable conversation history."""

    __transient__ = True


class RoomContextReferenceInput(TransientRoomContextInput):
    """Transient input carrying a reference packet rather than an unavailable notice."""


def _meta(block: Any) -> dict:
    meta = getattr(block, "field_meta", None)
    return meta if isinstance(meta, dict) else {}


def prepare_room_context(
    prompt: list, *, clock: Callable[[], float] = time.time
) -> tuple[list, PreparedRoomContext | None]:
    """Remove marked data blocks and bind them to the separately supplied task facts."""
    marked = [block for block in prompt if CONTENT_META_KEY in _meta(block)]
    if not marked:
        return prompt, None
    cleaned = [block for block in prompt if CONTENT_META_KEY not in _meta(block)]
    prepared = PreparedRoomContext(clock=clock)
    if len(marked) != 1 or not isinstance(marked[0], TextContentBlock) or prompt[0] is marked[0]:
        return cleaned, prepared
    outer = _meta(prompt[0]).get(TASK_META_KEY)
    value = _meta(marked[0]).get(CONTENT_META_KEY)
    if (
        not isinstance(outer, dict)
        or not isinstance(value, dict)
        or set(value) != {"binding", "context"}
    ):
        return cleaned, prepared
    if (
        not {"task_id", "room_id", "access_tier", "source_message_id"}
        <= outer.keys()
        <= {"task_id", "room_id", "access_tier", "source_message_id", "agent_id"}
    ):
        return cleaned, prepared
    task_id, room_id, tier = outer["task_id"], outer["room_id"], outer["access_tier"]
    anchor, agent_id = outer["source_message_id"], outer.get("agent_id")
    if (
        not isinstance(task_id, str)
        or not isinstance(room_id, str)
        or not isinstance(tier, str)
        or (anchor is not None and not isinstance(anchor, str))
        or ("agent_id" in outer and not isinstance(agent_id, str))
    ):
        return cleaned, prepared
    envelope = RoomContextEnvelope(
        id=task_id,
        channel_id=room_id,
        access_tier=tier,
        source_message_id=anchor,
        room_context_binding=value["binding"],
        room_context=value["context"],
    )
    if not validate_room_context(envelope, agent_id=agent_id, now=int(clock())):
        return cleaned, prepared
    return cleaned, PreparedRoomContext(envelope=envelope, agent_id=agent_id, clock=clock)


def room_context_for(context) -> PreparedRoomContext | None:
    meta = context.variables.get(META_VARIABLE, {})
    prepared = meta.get(PREPARED_META_KEY) if isinstance(meta, dict) else None
    return prepared if isinstance(prepared, PreparedRoomContext) else None


def room_context_input(
    prepared: PreparedRoomContext, *, supported: bool
) -> TransientRoomContextInput:
    """Make one model-only input from the current packet status."""
    packet = prepared.packet() if supported else None
    if packet is not None:
        return RoomContextReferenceInput([TextInput(render_room_context(packet))])
    return _unavailable_input(supported=supported)


def _unavailable_input(*, supported: bool) -> TransientRoomContextInput:
    reason = (
        "optional packet did not validate for this turn"
        if supported
        else "the selected model does not support expiring reference data"
    )
    return TransientRoomContextInput(
        [TextInput(f"AG2 Space room context unavailable: {reason}. {ROOM_CONTEXT_GUIDANCE}")]
    )


class _RoomContextExpired(Exception):
    """A managed HTTP request was stopped before sending an expired room packet."""


async def call_room_model(
    create: Callable[[httpx2.AsyncClient], LLMClient],
    make_http_client: Callable[[], httpx2.AsyncClient],
    messages,
    context,
    **options,
):
    """Guard outgoing HTTP requests and replace a packet rejected before sending."""
    prepared = room_context_for(context)
    carry_packet = any(isinstance(event, RoomContextReferenceInput) for event in messages)
    blocked = False

    async def check_expiry(_request: httpx2.Request) -> None:
        nonlocal blocked
        if carry_packet and (prepared is None or prepared.packet() is None):
            blocked = True
            raise _RoomContextExpired()

    async with make_http_client() as network:
        network.follow_redirects = False
        network.event_hooks["request"].append(check_expiry)
        client = create(network)
        try:
            return await client(messages, context, **options)
        except Exception:
            if not blocked:
                raise
        carry_packet = False
        messages = [
            _unavailable_input(supported=True),
            *(event for event in messages if not isinstance(event, TransientRoomContextInput)),
        ]
        return await client(messages, context, **options)


class RoomContextMiddleware(BaseMiddleware):
    async def on_turn(self, call_next, event, context):
        if room_context_for(context) is not None:
            await context.send(RoomContextSession())
        return await call_next(event, context)
