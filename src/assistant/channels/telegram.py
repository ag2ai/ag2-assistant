"""Telegram channel adapter (long-polling, no public URL needed).

Responds to all direct messages; in groups it only responds when the bot is
@mentioned or replied to. Sends an immediate "working" placeholder and edits it
into the final reply, so there is visible feedback on every client (Telegram's
typing indicator isn't reliably rendered for bots on Desktop/Web).
"""

import asyncio
import contextlib
import hashlib
import json
import secrets
import time
import warnings
from collections.abc import Callable
from copy import copy
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from telegram import (
    Bot,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    MaybeInaccessibleMessage,
    Message,
    Update,
)
from telegram.constants import FileSizeLimit
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.warnings import PTBUserWarning

from assistant.attachments import build_input
from assistant.channels.base import Channel, InboundMessage
from assistant.channels.formatting import markdown_to_plain, split_for_limit
from assistant.channels.rich_card import (
    MAX_RICH_CHARS,
    CardAction,
    RichCard,
    card_actions,
    render_card,
)
from assistant.channels.router import (
    COMMANDS,
    ChannelRouter,
    Choose,
    Outcome,
    Redraw,
    Reply,
    spoken_text,
)
from assistant.channels.widget_card import WidgetCard, render_widget, widget_actions
from assistant.events import A2UISurface
from assistant.hitl.base import Asker, PendingGuard, Question
from assistant.hitl.channel import PendingAsks
from assistant.observability import log_suppressed
from assistant.tools.files import FileDelivery, FileDeliveryTarget

WORKING_PLACEHOLDER = "⏳ Sorting that out…"
# The least time between two Tool trace edits — nothing paces an edit for us, and
# flood control is applied to the whole conversation.
TRACE_INTERVAL = 2.0
# The least time between two draft updates while a reply streams in.
DRAFT_INTERVAL = 1.0
FED_REACTION = "👀"  # "received, will use" on a message fed into a running turn
TELEGRAM_LIMIT = 4096  # Telegram's per-message character cap
_CB_PREFIX = "acw:"  # callback_data namespace for HITL question buttons
_CHOICE_PREFIX = "acc:"  # callback_data namespace for router `Choose` option tokens
_CARD_PREFIX = "a2u:"  # callback_data namespace for A2UI card buttons: a2u:<card>:<index>
CARD_EXPIRED = "That card is no longer in this chat. Ask again for a fresh one."
_WIDGET_QUERY = "widget_query"  # the update a widget button's request arrives as
BUTTONS_ONLY = "👇"  # the text a plain-text card with nothing but buttons shows
_ASK_TIMEOUT = 300.0

# PTB 22.8 knows editMessageText only without `rich_message` (Bot API 10.1), so a rich
# edit has to go through do_api_request; its nudge towards Bot.edit_message_text is noise.
warnings.filterwarnings(
    "ignore", message=r"Please use 'Bot\.editMessageText'", category=PTBUserWarning
)
_MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024  # Telegram bot download cap is ~20 MB


def _has_attachment(msg) -> bool:
    return bool(msg.document or msg.photo or msg.audio or msg.voice or msg.video)


async def _download_attachments(msg, bot) -> tuple[list, list[tuple[str, bytes]]]:
    """Download a Telegram message's media; return its AG2 inputs and the raw (name, bytes) files."""
    # (file_id, filename, mime) for each supported attachment on the message.
    specs: list[tuple[str, str, str | None]] = []
    if msg.document:
        d = msg.document
        specs.append((d.file_id, d.file_name or "document", d.mime_type))
    if msg.photo:  # list of sizes — the last is the largest
        specs.append((msg.photo[-1].file_id, "photo.jpg", "image/jpeg"))
    if msg.audio:
        a = msg.audio
        specs.append((a.file_id, a.file_name or "audio.mp3", a.mime_type))
    if msg.voice:
        specs.append((msg.voice.file_id, "voice.ogg", "audio/ogg"))
    if msg.video:
        v = msg.video
        specs.append((v.file_id, v.file_name or "video.mp4", v.mime_type))

    inputs = []
    files: list[tuple[str, bytes]] = []
    for file_id, filename, mime in specs:
        try:
            tg_file = await bot.get_file(file_id)
            if tg_file.file_size and tg_file.file_size > _MAX_ATTACHMENT_BYTES:
                continue
            data = bytes(await tg_file.download_as_bytearray())
        except Exception:
            continue  # skip anything we can't fetch; the text still goes through
        inp = build_input(data, filename, mime)
        if inp is not None:
            inputs.append(inp)
            files.append((filename, data))
    return inputs, files


class TelegramAsker(PendingGuard):
    """Asks a question in a specific Telegram chat and awaits the answer."""

    def __init__(self, bot, chat_id: str, pending: PendingAsks, questions: dict) -> None:
        self._bot = bot
        self._chat_id = chat_id
        self._pending = pending
        self._questions = questions

    async def ask(self, question: Question, timeout: float | None = None) -> str:
        fut = self._pending.create(self._chat_id)
        text = question.text
        if question.detail:
            text += f"\n\n{question.detail}"
        markup = None
        if question.options:
            markup = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton(opt, callback_data=f"{_CB_PREFIX}{opt[:55]}")]
                    for opt in question.options
                ]
            )
        message = await self._bot.send_message(int(self._chat_id), text, reply_markup=markup)
        # A reply to this message is the answer; nothing else typed here is.
        self._questions[message.message_id] = ""
        try:
            with self.pending_guard():
                return await asyncio.wait_for(fut, timeout=timeout or _ASK_TIMEOUT)
        finally:
            self._questions.pop(message.message_id, None)
            self._pending.discard(self._chat_id)


class DraftStream:
    """Shows a reply as it is written, as a Telegram message draft (private chats only).

    Updates are throttled to `DRAFT_INTERVAL`. The draft is a 30-second preview: the
    final reply is still sent as a real message. A draft Telegram refuses ends streaming
    for the turn.
    """

    def __init__(self, bot: Bot, chat_id: int, on_start, clock=time.monotonic) -> None:
        self._bot = bot
        self._chat_id = chat_id
        self._on_start = on_start
        self._clock = clock
        self._draft_id = secrets.randbelow(2**31 - 1) + 1
        self._last: float | None = None
        self._failed = False
        self.started = False

    async def __call__(self, text: str) -> None:
        now = self._clock()
        if self._failed or not text.strip():
            return
        if self._last is not None and now - self._last < DRAFT_INTERVAL:
            return
        self._last = now
        try:
            await self._bot.send_message_draft(
                self._chat_id, self._draft_id, text[-TELEGRAM_LIMIT:]
            )
        except Exception as exc:
            log_suppressed("telegram draft", exc)
            self._failed = True
            return
        if not self.started:
            self.started = True
            await self._on_start()


class TraceEditor:
    """Keeps a turn's Tool trace in the placeholder the turn already has.

    Edits are throttled to `TRACE_INTERVAL`; the turn's final report skips the
    throttle. Text goes out verbatim, as the plain text it already is.
    """

    def __init__(self, placeholder, clock=time.monotonic) -> None:
        self._placeholder = placeholder
        self._clock = clock
        self._last: float | None = None
        # Whether the placeholder holds a settled trace: the reply then arrives beneath
        # it rather than editing over it, and a silent outcome leaves it standing.
        self.traced = False

    async def __call__(self, text: str, *, final: bool = False) -> None:
        now = self._clock()
        if not final and self._last is not None and now - self._last < TRACE_INTERVAL:
            return
        self._last = now
        try:
            await self._placeholder.edit_text(text)
        except Exception as exc:
            log_suppressed("telegram tool trace edit", exc)
            # A settled trace that would not land is given up entirely, so the answer
            # edits over it: no message is left saying "working" after the turn ended.
            if final:
                self.traced = False
        else:
            self.traced = True


def _card_key(chat: str, surface_id: str) -> str:
    """The short, fixed-size name a Chat's surface's buttons carry in their callback data."""
    return hashlib.sha256(f"{chat}\n{surface_id}".encode()).hexdigest()[:12]


def _card_button(data: str) -> tuple[str, str]:
    """The card key and button index in a button's `a2u:<card>:<index>` data."""
    key, _, index = data.removeprefix(_CARD_PREFIX).rpartition(":")
    return key, index


def _with_data(surface: A2UISurface, data: dict) -> A2UISurface:
    """A copy of `surface` holding `data` as its data model."""
    redrawn = copy(surface)
    redrawn.data = data
    return redrawn


def _thread_of(message) -> dict:
    """The send kwargs that keep a new message in `message`'s forum topic."""
    thread_id = getattr(message, "message_thread_id", None)
    if getattr(message, "is_topic_message", False) and isinstance(thread_id, int):
        return {"message_thread_id": thread_id}
    return {}


def _card_keyboard(key: str, card: RichCard) -> InlineKeyboardMarkup | None:
    """A plain-text card's buttons, one per row, sending the rich buttons' callback data."""
    if not card.actions:
        return None
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(action.label, callback_data=f"{_CARD_PREFIX}{key}:{index}")]
            for index, action in enumerate(card.actions)
        ]
    )


class TelegramChannel(Channel):
    platform = "telegram"

    def __init__(
        self, token: str = "", connection: str = "", *, message_limit: int = TELEGRAM_LIMIT
    ) -> None:
        self._token = token
        self.connection = connection
        self._message_limit = message_limit
        if not self._token:
            raise ValueError("Telegram needs a bot token; pass token= (TELEGRAM_BOT_TOKEN).")
        self._app: Application | None = None
        self._router: ChannelRouter | None = None
        self._bot_username: str | None = None
        self._bot_id: int | None = None
        self._pending = PendingAsks()
        # Message id of a question this bot has asked -> the Inquiry it resolves, or
        # "" for one a turn in that same chat is waiting on.
        self._questions: dict[int, str] = {}
        # Inquiry id -> the message showing it, so a resolution can take it back.
        self._shown: dict[str, Message] = {}

    async def start(self, router: ChannelRouter) -> None:
        self._router = router
        # concurrent_updates lets a button-tap (callback) be handled WHILE a
        # message handler is blocked awaiting that very answer — otherwise PTB
        # processes updates one-at-a-time and HITL deadlocks.
        app = Application.builder().token(self._token).concurrent_updates(True).build()
        self._app = app
        app.add_handler(CallbackQueryHandler(self._on_callback))
        # Commands are NOT excluded: the router owns the command surface (ADR 0022),
        # so `/profile` has to reach it rather than being dropped here.
        app.add_handler(MessageHandler(filters.TEXT | filters.ATTACHMENT, self._on_message))
        # Widget queries arrive as raw updates, read from their api_kwargs.
        app.add_handler(TypeHandler(Update, self._on_widget_query), group=1)

        await app.initialize()
        me = await app.bot.get_me()
        self._bot_username = me.username
        self._bot_id = me.id
        await self._publish_commands()
        await app.start()
        if app.updater is None:  # only when the builder is given updater=None
            raise RuntimeError("Telegram application has no updater to poll with")
        # Named outright: Telegram keeps the last `allowed_updates` any poller sent.
        await app.updater.start_polling(
            allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY, _WIDGET_QUERY]
        )

    def _require_bot(self) -> Bot:
        """The bot of the started application; a handler only runs once it is set."""
        if self._app is None:
            raise RuntimeError("Telegram channel is not started")
        return self._app.bot

    async def _publish_commands(self) -> None:
        """Put the router's commands in Telegram's own command menu, so they are
        discoverable without typing. Best-effort: the bot works without the menu."""
        try:
            await self._require_bot().set_my_commands([(c.name, c.description) for c in COMMANDS])
        except Exception as exc:
            log_suppressed("telegram command menu registration", exc)

    def _asker_for(self, chat_id: str) -> Asker:
        return TelegramAsker(self._require_bot(), chat_id, self._pending, self._questions)

    async def _answer_unpaired(self, inbound: InboundMessage) -> None:
        """Run an unpaired account's message for its one possible effect — pairing.
        Anything else comes back as silence, which is sent as nothing at all."""
        spoken = spoken_text(await self._require_router().handle(inbound))
        if spoken:
            await self._send(inbound.chat_id, spoken)

    async def _on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None or not query.data:
            return
        # A tap without its message (one the bot may not read back) names no chat, and
        # the chat is how both a pending ask and a picker are addressed.
        message = query.message
        if message is None:
            return
        # A tap is as much of a disclosure as a message: an unpaired account must not
        # answer a question, spend a picker, or see the button acknowledged.
        if not self._require_router().paired(self._from_callback(query)):
            return
        # A tap is work through its effect (an answer, a /clear) and its reply.
        with self._request_hold():
            await query.answer()
            chat_id = str(message.chat.id)
            if query.data.startswith(_CB_PREFIX):
                answer = query.data[len(_CB_PREFIX) :]
                self._pending.resolve(chat_id, answer)
                # The prompt is a transient modal — remove it once answered so it
                # doesn't linger below the reply.
                await self._delete(message)
            elif query.data.startswith(_CARD_PREFIX):
                await self._on_card_tap(query, chat_id)
            elif query.data.startswith(_CHOICE_PREFIX):
                token = query.data[len(_CHOICE_PREFIX) :]
                outcome = await self._require_router().choose(self._from_callback(query), token)
                await self._delete(message)  # the picker is spent
                spoken = spoken_text(outcome)
                if spoken:
                    await self._send(chat_id, spoken)

    async def _on_card_tap(self, query, chat_id: str) -> None:
        """Run the action behind a tapped card button, read from the Chat's own history;
        its answer lands in this chat, and a server action redraws the card in place."""
        key, index = _card_button(query.data)
        inbound = self._from_callback(query)
        found = await self._card_action(inbound, key, index, card_actions)
        if found is None:
            await self._tell_tapper(query, CARD_EXPIRED)
            return
        surface, action = found

        async def redraw(data: dict) -> None:
            await self._redraw(query.message, key, _with_data(surface, data))

        await self._act(inbound, query.message, action, redraw)

    async def _on_widget_query(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Run the action behind a tapped widget button; a server action sends the card
        anew in place of the widget, whose HTML Telegram cannot edit."""
        raw = (update.api_kwargs or {}).get(_WIDGET_QUERY)
        if not isinstance(raw, dict):
            return
        inbound = self._from_widget(raw)
        # An unpaired account's query is dropped unanswered.
        if inbound is None or not self._require_router().paired(inbound):
            return
        with self._request_hold():
            key, index = _card_button(str(raw.get("data", "")))
            found = await self._card_action(inbound, key, index, widget_actions)
            if found is None:
                if not await self._answer_widget(raw["id"], CARD_EXPIRED):
                    await self._send(inbound.chat_id, CARD_EXPIRED)
                return
            await self._answer_widget(raw["id"])
            surface, action = found
            chat_id, message_id = int(inbound.chat_id), raw.get("message_id")

            async def redraw(data: dict) -> None:
                if isinstance(message_id, int):
                    with contextlib.suppress(Exception):
                        await self._require_bot().delete_message(chat_id, message_id)
                await self._post_surface(chat_id, {}, key, _with_data(surface, data), private=True)

            await self._act(inbound, None, action, redraw)

    async def _answer_widget(self, query_id: str, text: str | None = None) -> bool:
        """Answer widget query `query_id`, handing `text` to that widget alone to show;
        whether Telegram took the answer."""
        kwargs = {"widget_query_id": query_id} | ({"data": text} if text else {})
        try:
            await self._require_bot().do_api_request("answerWidgetQuery", api_kwargs=kwargs)
        except Exception as exc:
            log_suppressed("telegram widget answer", exc)
            return False
        return True

    async def _card_action(
        self,
        inbound: InboundMessage,
        key: str,
        index: str,
        actions_of: Callable[[A2UISurface], tuple[CardAction, ...]],
    ) -> tuple[A2UISurface, CardAction] | None:
        """The surface named `key` in the Peer's Chat and its button `index` among
        `actions_of(surface)`; None when the Chat no longer holds that button."""
        chat, surfaces = await self._require_router().surfaces(inbound)
        surface = next((s for sid, s in surfaces.items() if _card_key(chat, sid) == key), None)
        if surface is None or not index.isdigit():
            return None
        actions = actions_of(surface)
        return (surface, actions[int(index)]) if int(index) < len(actions) else None

    async def _act(self, inbound: InboundMessage, message, action: CardAction, redraw) -> None:
        """Run `action` as a turn answered beside `message`, redrawing on a server action."""
        chat_id = inbound.chat_id
        placeholder = await self._require_bot().send_message(
            int(chat_id), WORKING_PLACEHOLDER, **_thread_of(message)
        )
        tracer = TraceEditor(placeholder)
        outcome = await self._require_router().act(
            inbound,
            action.incoming(datetime.now(UTC).isoformat()),
            asker=self._asker_for(chat_id),
            progress=tracer,
            cards=True,
        )
        if isinstance(outcome, Redraw):
            await redraw(outcome.data)
        await self._render(outcome, placeholder, placeholder, traced=tracer.traced)

    async def _tell_tapper(self, query, text: str) -> None:
        """Say `text` only to whoever tapped, as an ephemeral reply to their tap;
        to the whole chat, in the tapped message's topic, when Telegram will not take it."""
        try:
            await self._require_bot().do_api_request(
                "sendMessage",
                api_kwargs={
                    "chat_id": query.message.chat.id,
                    "text": text,
                    "ephemeral_message_parameters": json.dumps({"callback_query_id": query.id}),
                },
            )
        except Exception as exc:
            log_suppressed("telegram ephemeral reply", exc)
            await self._require_bot().send_message(
                query.message.chat.id, text, **_thread_of(query.message)
            )

    async def _send_cards(self, message, chat: str, surfaces) -> None:
        """Send each of `chat`'s A2UI surfaces into `message`'s chat and forum topic."""
        private = message.chat.type == message.chat.PRIVATE
        for surface in surfaces:
            key = _card_key(chat, surface.surface_id)
            await self._post_surface(
                message.chat.id, _thread_of(message), key, surface, private=private
            )

    async def _post_surface(
        self, chat_id: int, thread: dict, key: str, surface: A2UISurface, *, private: bool
    ) -> None:
        """Send `surface` as a widget where Telegram shows one (a private chat), else, or
        when it will not take it, as a rich card."""
        prefix = f"{_CARD_PREFIX}{key}:"
        if private and await self._post_widget(chat_id, thread, render_widget(surface, prefix)):
            return
        card = render_card(surface, prefix)
        if card.html:
            await self._post_card(chat_id, thread, key, card)

    async def _post_widget(self, chat_id: int, thread: dict, widget: WidgetCard | None) -> bool:
        """Send `widget` as an HTML widget message; whether Telegram took it."""
        if widget is None or not widget.fits:
            return False
        queries = {"allow_queries": True} if widget.actions else {}
        try:
            await self._require_bot().do_api_request(
                "sendWidget",
                api_kwargs={"chat_id": chat_id, **thread, "html": widget.html, **queries},
            )
        except Exception as exc:
            log_suppressed("telegram widget card", exc)
            return False
        return True

    async def _post_card(self, chat_id: int, thread: dict, key: str, card: RichCard) -> None:
        """Send `card` as a rich message, or as plain text under a keyboard when Telegram
        will not take it."""
        bot = self._require_bot()
        if card.fits:
            try:
                await bot.do_api_request(
                    "sendRichMessage",
                    api_kwargs={
                        "chat_id": chat_id,
                        **thread,
                        "rich_message": json.dumps({"html": card.html}),
                    },
                )
                return
            except Exception as exc:
                log_suppressed("telegram rich card", exc)
        chunks = split_for_limit(card.text or BUTTONS_ONLY, self._message_limit)
        markup = _card_keyboard(key, card)
        for index, chunk in enumerate(chunks):
            last = index == len(chunks) - 1
            try:
                await bot.send_message(
                    chat_id, chunk, reply_markup=markup if last else None, **thread
                )
            except Exception as exc:
                log_suppressed("telegram plain card", exc)
                return

    async def _redraw(self, message, key: str, surface: A2UISurface) -> None:
        """Draw `surface` over the card message it came from, or anew when that fails."""
        card = render_card(surface, f"{_CARD_PREFIX}{key}:")
        if not await self._edit_card(message, key, card):
            await self._post_card(message.chat.id, _thread_of(message), key, card)

    async def _edit_card(self, message, key: str, card: RichCard) -> bool:
        """Replace the card `message` shows with `card`; whether Telegram took it.
        A rich message reaches the bot with no text of its own."""
        bot = self._require_bot()
        rich = getattr(message, "text", None) is None
        try:
            if rich and card.fits:
                await bot.do_api_request(
                    "editMessageText",
                    api_kwargs={
                        "chat_id": message.chat.id,
                        "message_id": message.message_id,
                        "rich_message": json.dumps({"html": card.html}),
                    },
                )
            elif not rich and len(card.text) <= self._message_limit:
                await bot.edit_message_text(
                    card.text or BUTTONS_ONLY,
                    chat_id=message.chat.id,
                    message_id=message.message_id,
                    reply_markup=_card_keyboard(key, card),
                )
            else:
                return False
        except Exception as exc:
            log_suppressed("telegram card redraw", exc)
            return False
        return True

    async def _delete(self, message: "MaybeInaccessibleMessage") -> None:
        """Remove a message this bot put up, by chat and id, tolerating a refusal.
        A callback's message can be one the bot cannot read back, which has no shortcuts."""
        with contextlib.suppress(Exception):
            await self._require_bot().delete_message(message.chat.id, message.message_id)

    def _from_callback(self, query) -> InboundMessage:
        """The Peer a button tap came from — enough for the router to place it, with
        no text of its own (the token carries the meaning)."""
        chat = query.message.chat
        return InboundMessage(
            text="",
            sender_id=str(query.from_user.id) if query.from_user else "unknown",
            chat_id=str(chat.id),
            platform=self.platform,
            connection=self.connection,
            is_direct=chat.type == chat.PRIVATE,
            mentioned=True,
            sender_name=query.from_user.full_name if query.from_user else None,
            sender_handle=query.from_user.username if query.from_user else None,
            raw=query,
        )

    def _from_widget(self, raw: dict) -> InboundMessage | None:
        """The Peer a widget query came from; None for one from an inline message."""
        sender, chat = raw.get("from"), raw.get("chat")
        if not isinstance(sender, dict) or not isinstance(chat, dict) or "id" not in chat:
            return None
        name = " ".join(str(sender[k]) for k in ("first_name", "last_name") if sender.get(k))
        return InboundMessage(
            text="",
            sender_id=str(sender.get("id", "unknown")),
            chat_id=str(chat["id"]),
            platform=self.platform,
            connection=self.connection,
            is_direct=chat.get("type") == "private",
            mentioned=True,
            sender_name=name or None,
            sender_handle=sender.get("username"),
            raw=raw,
        )

    def format_outbound(self, text: str) -> str:
        """Telegram renders raw Markdown literally, so send clean plain text."""
        return markdown_to_plain(text)

    async def _send(self, chat_id: str, text: str) -> None:
        """Send text to a chat as fresh message(s), rendered and within the size cap."""
        for chunk in split_for_limit(self.format_outbound(text), self._message_limit):
            await self._require_bot().send_message(int(chat_id), chunk)

    async def notify(self, chat_id: str, text: str) -> None:
        """Push a task-run outcome into a Telegram chat — no placeholder to edit,
        this isn't a reply. Rich Markdown where Telegram takes it, plain text otherwise."""
        if not await self._rich(text, "sendRichMessage", lambda: {"chat_id": int(chat_id)}):
            await self._send(chat_id, text)

    async def _rich(self, text: str, endpoint: str, address) -> bool:
        """Deliver the agent's Markdown as one rich message through `endpoint`, at the
        chat (and message) `address()` names; whether Telegram took it."""
        if len(text) > MAX_RICH_CHARS:
            return False
        try:
            await self._require_bot().do_api_request(
                endpoint,
                api_kwargs={**address(), "rich_message": json.dumps({"markdown": text})},
            )
        except Exception as exc:
            log_suppressed("telegram rich reply", exc)
            return False
        return True

    async def _say_rich(self, text: str, placeholder, message) -> bool:
        """The reply as rich Markdown: edited into `placeholder` when there is one, else
        sent into `message`'s chat and topic."""
        if placeholder is not None:
            return await self._rich(
                text,
                "editMessageText",
                lambda: {"chat_id": placeholder.chat.id, "message_id": placeholder.message_id},
            )
        return await self._rich(
            text, "sendRichMessage", lambda: {"chat_id": message.chat.id, **_thread_of(message)}
        )

    def _options_markup(self, question: Choose) -> InlineKeyboardMarkup | None:
        return (
            InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton(opt.label, callback_data=f"{_CHOICE_PREFIX}{opt.token}")]
                    for opt in question.options
                ]
            )
            if question.options
            else None
        )

    async def ask(self, chat_id: str, inquiry: str, question: Choose) -> None:
        """Show a question mirrored from another surface, remembering the message so a
        reply to it answers it and a resolution elsewhere can take it back."""
        markup = self._options_markup(question)
        chunks = split_for_limit(self.format_outbound(question.text), self._message_limit)
        message = None
        for index, chunk in enumerate(chunks):
            # Buttons belong under the whole question, so only the last chunk carries them.
            message = await self._require_bot().send_message(
                int(chat_id), chunk, reply_markup=markup if index == len(chunks) - 1 else None
            )
        if message is not None:
            self._questions[message.message_id] = inquiry
            self._shown[inquiry] = message

    async def retract(self, chat_id: str, inquiry: str) -> None:
        """Take back a mirrored question — it has been answered somewhere else."""
        message = self._shown.pop(inquiry, None)
        if message is None:
            return
        self._questions.pop(message.message_id, None)
        with contextlib.suppress(Exception):
            await message.delete()

    async def stop(self) -> None:
        if self._app is None:
            return
        if self._app.updater and self._app.updater.running:
            await self._app.updater.stop()
        await self._app.stop()
        await self._app.shutdown()
        self._app = None

    def _normalize(self, update: Update) -> InboundMessage | None:
        msg = update.message
        if msg is None:
            return None
        # Media messages carry their text in `caption`; pure attachments have none.
        text = msg.text or msg.caption or ""
        has_attachment = _has_attachment(msg)
        if not text and not has_attachment:
            return None

        chat = msg.chat
        is_direct = chat.type == chat.PRIVATE

        mentioned = False
        if not is_direct and self._bot_username:
            handle = f"@{self._bot_username}"
            if handle.lower() in text.lower():
                mentioned = True
                text = text.replace(handle, "").strip()
            elif (
                msg.reply_to_message
                and msg.reply_to_message.from_user
                and msg.reply_to_message.from_user.id == self._bot_id
            ):
                mentioned = True

        return InboundMessage(
            text=text,
            sender_id=str(msg.from_user.id) if msg.from_user else "unknown",
            chat_id=str(chat.id),
            platform=self.platform,
            connection=self.connection,
            is_direct=is_direct,
            mentioned=mentioned,
            has_attachment=has_attachment,
            sender_name=msg.from_user.full_name if msg.from_user else None,
            # The @handle a Paired-account invitation is matched against once, before
            # it pins to the numeric id above (ADR 0021).
            sender_handle=msg.from_user.username if msg.from_user else None,
            raw=update,
        )

    async def _upload_file(
        self,
        inbound: InboundMessage,
        target: FileDeliveryTarget,
        bot: Bot,
        filename: str,
        data: bytes,
        as_document: bool,
    ) -> str:
        """Send the file to the chat and topic that requested it."""
        if not self._require_router().paired(inbound):
            return "This account is no longer paired. Nothing was sent."
        chat_id, thread_id = int(target.chat_id), target.thread_id
        upload = InputFile(data, filename=filename)
        suffix = Path(filename).suffix.lower()
        try:
            if not as_document:
                try:
                    if suffix == ".mp4":
                        await bot.send_video(chat_id, upload, message_thread_id=thread_id)
                        return f"Sent {filename} as a video to this Telegram chat."
                    if suffix in {".jpg", ".jpeg", ".png"} and (
                        len(data) <= FileSizeLimit.PHOTOSIZE_UPLOAD
                    ):
                        await bot.send_photo(chat_id, upload, message_thread_id=thread_id)
                        return f"Sent {filename} as a photo to this Telegram chat."
                except BadRequest, Forbidden:
                    pass  # Telegram rejected the native media; try as a document.
            await bot.send_document(chat_id, upload, message_thread_id=thread_id)
        except TelegramError as exc:
            log_suppressed("telegram file upload", exc)
            return "Telegram did not confirm delivery. Do not say the file was sent."
        return f"Sent {filename} as a document to this Telegram chat."

    async def _on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.message
        if msg is None:
            return

        inbound = self._normalize(update)
        if inbound is None:
            return

        # Everything from here to the delivered reply is work for a sleep host: a
        # pairing code redeemed, a question answered, or a turn and its answer.
        with self._request_hold():
            chat_id = str(msg.chat.id)
            if not self._require_router().paired(inbound):
                # Nothing an unpaired account sends may touch a running turn. Its message
                # goes to the router with no placeholder, in case it carries a code.
                await self._answer_unpaired(inbound)
                return

            # An answer is a reply to the question, never merely the next thing said: a
            # question can be mirrored here from a turn this conversation never started.
            if msg.reply_to_message is not None and await self._answer_question(inbound, msg):
                return

            if not self._require_router().accepts(inbound):
                return

            target = FileDeliveryTarget(
                inbound.connection, inbound.chat_id, _thread_of(msg).get("message_thread_id")
            )
            # A steered message uses the active turn's placeholder in the same topic.
            steering = self._require_router().steers(inbound, delivery_target=target)
            placeholder = None if steering else await msg.reply_text(WORKING_PLACEHOLDER)

            # The placeholder doubles as the turn's Tool trace while it runs; a steered
            # message has none, and the turn it feeds is already tracing into its own.
            tracer = TraceEditor(placeholder) if placeholder is not None else None
            attachments, files = await _download_attachments(msg, context.bot)
            draft = None
            if inbound.is_direct and placeholder is not None:

                async def drop_placeholder() -> None:
                    # The draft shows the reply, so a placeholder still saying "working" goes;
                    # one holding a Tool trace stays, and the answer arrives beneath it.
                    if tracer is not None and not tracer.traced:
                        with contextlib.suppress(Exception):
                            await placeholder.delete()

                draft = DraftStream(context.bot, msg.chat.id, drop_placeholder)
            outcome = await self._require_router().handle(
                inbound,
                asker=self._asker_for(chat_id),
                attachments=attachments,
                files=files,
                progress=tracer,
                stream=draft,
                cards=True,
                file_delivery=FileDelivery(
                    target,
                    FileSizeLimit.FILESIZE_UPLOAD,
                    partial(self._upload_file, inbound, target, context.bot),
                ),
            )
            if tracer is None:  # exactly the steered case: no placeholder to land in
                await self._acknowledge(outcome, msg)
                return
            gone = draft is not None and draft.started and not tracer.traced
            await self._render(outcome, placeholder, msg, traced=tracer.traced or gone)

    async def _acknowledge(self, outcome: Outcome, message) -> None:
        """Render an outcome that has no placeholder to land in: a reaction for a
        message the running turn took, plain text for anything it says. Where the bot
        may not react, the message is still fed and nothing is said."""
        spoken = spoken_text(outcome)
        if spoken:
            await self._send(str(message.chat.id), spoken)
            return
        with contextlib.suppress(Exception):
            await message.set_reaction(FED_REACTION)

    async def _answer_question(self, inbound: InboundMessage, msg) -> bool:
        """Resolve the question this message replies to, if it replies to one. A
        mirrored question goes back through the router; a live one resolves here."""
        message_id = msg.reply_to_message.message_id
        inquiry = self._questions.get(message_id)
        if inquiry is None:
            return False
        text = msg.text or msg.caption or ""
        if not inquiry:
            self._questions.pop(message_id, None)
            self._pending.resolve(inbound.chat_id, text)
            return True
        spoken = spoken_text(await self._require_router().answer(inbound, inquiry, text))
        if spoken:
            await self._send(inbound.chat_id, spoken)
        return True

    async def _render(self, outcome: Outcome, placeholder, message, *, traced=False) -> None:
        """Turn the router's outcome into Telegram: text edited into the placeholder,
        a choice as option buttons, silence as a deleted placeholder. A placeholder
        holding a Tool trace is left alone, and the answer arrives beneath it."""
        home = None if traced else placeholder
        if isinstance(outcome, Choose):
            markup = self._options_markup(outcome)
            await self._say(self.format_outbound(outcome.text), home, message, markup)
            return

        carded = isinstance(outcome, Reply) and bool(outcome.surfaces)
        if carded and isinstance(outcome, Reply):
            # Cards stand above the text that speaks of them, as the web app draws them.
            await self._send_cards(message, outcome.chat, outcome.surfaces)
            home = None
        spoken = spoken_text(outcome)
        if isinstance(outcome, Reply) and spoken:
            if not await self._say_rich(spoken, home, message):
                await self._say(self.format_outbound(spoken), home, message, None)
        elif spoken:
            await self._say(self.format_outbound(spoken), home, message, None)
        if not traced and (carded or not spoken):
            # A placeholder nothing landed in goes, rather than stay "working".
            with contextlib.suppress(Exception):
                await placeholder.delete()

    async def _say(self, text: str, placeholder, message, markup) -> None:
        """Deliver text within Telegram's size cap: the first chunk edits the
        placeholder when there is one to edit, the rest follow as new messages in
        order."""
        chunks = split_for_limit(text, self._message_limit)
        for index, chunk in enumerate(chunks):
            # Buttons belong under the whole answer, so only the last chunk carries them.
            markup_for_chunk = markup if index == len(chunks) - 1 else None
            if index == 0 and placeholder is not None:
                try:
                    await placeholder.edit_text(chunk, reply_markup=markup_for_chunk)
                    continue
                except Exception:
                    pass  # editing can fail; fall through to a fresh message
            with contextlib.suppress(Exception):
                await message.reply_text(chunk, reply_markup=markup_for_chunk)
