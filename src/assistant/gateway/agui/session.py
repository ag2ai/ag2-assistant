"""AG-UI exchanges over server-owned Turns and per-Chat subscriptions."""

import asyncio
import contextlib
import logging
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, replace
from typing import Any

from ag2.events import BaseEvent
from ag_ui.core import (
    Event,
    Interrupt,
    ResumeEntry,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunFinishedInterruptOutcome,
    RunFinishedSuccessOutcome,
    RunStartedEvent,
    TextPart,
)

from assistant.events import (
    Attachment,
    InquiryRaised,
    TurnCancelled,
    TurnCompleted,
    TurnFailed,
    TurnStarted,
)
from assistant.gateway.agui.projection import Projector
from assistant.gateway.history import event_cursor
from assistant.gateway.wire import as_drawn

_log = logging.getLogger(__name__)

_POLL_S = 0.2
_TURN_ENDED = (TurnCompleted, TurnFailed, TurnCancelled)


@dataclass
class TurnRequest:
    """What a client may ask of the server for one Turn; the rest the server resolves."""

    text: str
    asker: Any = None
    attachments: list = field(default_factory=list)
    surface: str = ""
    uploads: tuple[tuple[str, str], ...] = ()
    chat_model: str = ""
    request_id: str = ""


def user_text(body: RunAgentInput) -> str:
    """The text of the newest user message; earlier ones are the server's to know."""
    for message in reversed(body.messages):
        if message.role != "user":
            continue
        content = message.content
        if isinstance(content, str):
            return content
        return "\n".join(part.text for part in content or [] if isinstance(part, TextPart))
    return ""


def answer_of(entry: ResumeEntry) -> tuple[str, int | None]:
    """The text, or tapped option index, a resume entry answers an Inquiry with."""
    payload = entry.payload
    if isinstance(payload, dict):
        option = payload.get("option")
        return str(payload.get("text") or ""), option if isinstance(option, int) else None
    return ("" if payload is None else str(payload)), None


def interrupt_of(event: InquiryRaised) -> Interrupt:
    return Interrupt(
        id=event.inquiry_id,
        reason=event.kind,
        message=event.question,
        metadata={
            "detail": event.detail,
            "options": event.options,
            "task_id": event.task_id,
            "expires_at": event.expires_at,
        },
    )


class ChatListener:
    """Prime a Projector with the Chat's log, then receive its later events in order."""

    def __init__(self, gateway: Any, chat_id: str) -> None:
        self._gateway = gateway
        self._chat_id = chat_id
        self._queue: asyncio.Queue[BaseEvent] = asyncio.Queue()
        self._seen: set[str] = set()
        self._stream: Any = None
        self._sub: Any = None
        self.projector = Projector()
        self.written: list[Event] = []
        self.error: str | None = None
        self.in_turn: bool = False

    def feed(self, event: BaseEvent) -> list[Event]:
        """The AG-UI events ``event`` becomes, with Cards expanded as a client draws them."""
        if isinstance(event, TurnStarted):
            self.error = None
            self.in_turn = True
        elif isinstance(event, TurnCompleted):
            self.in_turn = False
        elif isinstance(event, TurnFailed):
            self.error = event.error
            self.in_turn = False
        elif isinstance(event, TurnCancelled):
            self.error = event.reason
            self.in_turn = False
        return self.projector.feed(
            as_drawn(event, self._gateway.catalog, self._gateway.card_sources)
        )

    async def __aenter__(self) -> "ChatListener":
        self._stream = await self._gateway.stream_for(self._chat_id)
        self._sub = self._stream.subscribe(self._receive)
        for event in await self._gateway.replay_events(self._chat_id):
            self._seen.add(event_cursor(event))
            self.feed(event)
        for chunk in self._gateway.streaming_chunks(self._chat_id):
            self._seen.add(event_cursor(chunk))
            self.written += self.feed(chunk)
        return self

    async def __aexit__(self, *exc: object) -> None:
        with contextlib.suppress(Exception):
            self._stream.unsubscribe(self._sub)

    async def _receive(self, event: BaseEvent) -> None:
        self._queue.put_nowait(event)

    async def next(self, timeout: float = _POLL_S) -> BaseEvent | None:
        """The next event not already in the log, or None after ``timeout``."""
        while True:
            try:
                event = await asyncio.wait_for(self._queue.get(), timeout)
            except TimeoutError:
                return None
            if event_cursor(event) not in self._seen:
                return event


def started(thread_id: str, run_id: str) -> Event:
    return RunStartedEvent(thread_id=thread_id, run_id=run_id)


def finished(thread_id: str, run_id: str) -> Event:
    return RunFinishedEvent(thread_id=thread_id, run_id=run_id, outcome=RunFinishedSuccessOutcome())


def _close_frame(chat_id: str, run_id: str, listener: ChatListener) -> list[Event]:
    """Close any open message and emit the terminal AG-UI event for one Turn."""
    out = list(listener.projector.close())
    if listener.error is not None:
        out.append(RunErrorEvent(message=listener.error))
    else:
        out.append(finished(chat_id, run_id))
    listener.error = None
    return out


class ChatRuns:
    """Starts Turns for one profile and keeps them alive past their HTTP exchange."""

    def __init__(self) -> None:
        self._turns: set[asyncio.Task] = set()

    async def _turn(self, gateway: Any, chat_id: str, request: TurnRequest) -> Any:
        """Log the uploaded files, then run the Turn that carries them."""
        for path, name in request.uploads:
            with contextlib.suppress(Exception):
                await gateway.emit_event(chat_id, Attachment(path, name=name))
        return await gateway.send_message(
            request.text,
            chat_id=chat_id,
            asker=request.asker,
            attachments=request.attachments or None,
            surface=request.surface,
            attachment_names=tuple(name for _, name in request.uploads),
            chat_model=request.chat_model,
            request_id=request.request_id,
        )

    def start(self, gateway: Any, chat_id: str, request: TurnRequest) -> asyncio.Task:
        turn = asyncio.ensure_future(self._turn(gateway, chat_id, request))
        self._turns.add(turn)
        turn.add_done_callback(self._ended)
        return turn

    def keep(self, task: asyncio.Task) -> None:
        """Hold a background task until it ends, so it is not collected mid-flight."""
        self._turns.add(task)
        task.add_done_callback(self._ended)

    def _ended(self, turn: asyncio.Task) -> None:
        self._turns.discard(turn)
        if not turn.cancelled() and (error := turn.exception()) is not None:
            _log.debug("turn ended with %r", error)

    async def run(
        self,
        gateway: Any,
        chat_id: str,
        body: RunAgentInput,
        request: TurnRequest | None,
        answer: Callable[[ResumeEntry], Any],
    ) -> AsyncIterator[Event]:
        """One AG-UI run: a new Turn from ``request``, or the running one after ``resume``."""
        # The turn's own hold ends when it answers, but this response is still being
        # streamed; hold work until the client has the terminal event (or hangs up).
        hold = getattr(gateway, "track", None)
        with hold("agui") if hold is not None else contextlib.nullcontext():
            run_id = body.run_id or uuid.uuid4().hex
            async with ChatListener(gateway, chat_id) as listener:
                yield started(chat_id, run_id)
                turn: asyncio.Task | None = None
                if body.resume:
                    for out in listener.written:
                        yield out
                    for entry in body.resume:
                        await answer(entry)
                elif request is not None:
                    listener.error = None
                    turn = self.start(gateway, chat_id, replace(request, request_id=run_id))
                owned_started = request is None
                owned_ended = False
                while True:
                    event = await listener.next()
                    if event is None:
                        idle = turn.done() if turn is not None else not gateway.is_running(chat_id)
                        if idle:
                            break
                        continue
                    if owned_ended:
                        if (turn is not None and turn.done()) or (
                            turn is None and isinstance(event, TurnStarted)
                        ):
                            break
                        continue
                    if isinstance(event, TurnStarted):
                        if owned_started:
                            owned_ended = True
                            if turn is None or turn.done():
                                break
                            continue
                        if event.request_id == run_id:
                            owned_started = True
                    if isinstance(event, InquiryRaised):
                        for out in listener.projector.close():
                            yield out
                        yield RunFinishedEvent(
                            thread_id=chat_id,
                            run_id=run_id,
                            outcome=RunFinishedInterruptOutcome(interrupts=[interrupt_of(event)]),
                        )
                        return
                    for out in listener.feed(event):
                        yield out
                    if owned_started and isinstance(event, _TURN_ENDED):
                        owned_ended = True
                while not owned_ended and (event := await listener.next(0)) is not None:
                    if isinstance(event, TurnStarted):
                        if owned_started:
                            break
                        if event.request_id == run_id:
                            owned_started = True
                    for out in listener.feed(event):
                        yield out
                    if owned_started and isinstance(event, _TURN_ENDED):
                        break
                for out in listener.projector.close():
                    yield out
                if turn is not None and not turn.cancelled() and (error := turn.exception()):
                    yield RunErrorEvent(message=str(error) or repr(error))
                elif listener.error is not None:
                    yield RunErrorEvent(message=listener.error)
                elif turn is not None and turn.cancelled():
                    yield RunErrorEvent(message="Turn cancelled")
                else:
                    yield finished(chat_id, run_id)

    async def watch(
        self, gateway: Any, chat_id: str, stop: asyncio.Event | None = None
    ) -> AsyncIterator[Event]:
        """Events on a Chat outside any run, with each server-started Turn framed as a run;
        events while no Turn is running go out unframed. Ends once ``stop`` is set."""
        async with ChatListener(gateway, chat_id) as listener:
            run_id: str | None = None
            frame_has_turn = False
            if gateway.is_running(chat_id):
                run_id = uuid.uuid4().hex
                frame_has_turn = listener.in_turn or bool(listener.written)
                yield started(chat_id, run_id)
                for out in listener.written:
                    yield out
            while stop is None or not stop.is_set():
                event = await listener.next()
                if event is None:
                    if run_id is not None and not gateway.is_running(chat_id):
                        for out in _close_frame(chat_id, run_id, listener):
                            yield out
                        run_id = None
                        frame_has_turn = False
                    continue
                if isinstance(event, TurnStarted):
                    if run_id is not None and frame_has_turn:
                        for out in _close_frame(chat_id, run_id, listener):
                            yield out
                        run_id = None
                    if run_id is None:
                        run_id = uuid.uuid4().hex
                        yield started(chat_id, run_id)
                    frame_has_turn = True
                    for item in listener.feed(event):
                        yield item
                    continue
                projected = listener.feed(event)
                if projected and run_id is None and gateway.is_running(chat_id):
                    run_id = uuid.uuid4().hex
                    frame_has_turn = True
                    yield started(chat_id, run_id)
                elif run_id is not None and isinstance(event, _TURN_ENDED):
                    frame_has_turn = True
                for item in projected:
                    yield item
