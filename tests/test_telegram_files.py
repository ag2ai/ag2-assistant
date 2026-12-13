"""Outbound files through the Telegram handler and a real agent turn."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from ag2.events import ToolCallEvent, ToolResultsEvent
from telegram import InputFile
from telegram.constants import FileSizeLimit
from telegram.error import BadRequest, Forbidden

from assistant.channels.telegram import TelegramChannel
from assistant.folders import READ, FolderStore
from assistant.pairing import PairingStore
from assistant.permissions import DENY
from assistant.profiles import ProfileRegistry
from tests.support.apps import make_manager
from tests.support.fakes import FakeTelegramBot, ScriptedModels, telegram_tap

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010804000000b51c0c02"
    "0000000b4944415478da6364f80f00010501012718e3660000000049454e44ae426082"
)


class UploadBot(FakeTelegramBot):
    def __init__(self, *, reject_media=False, reject_document=False) -> None:
        super().__init__()
        self.uploads: list[tuple[str, int, int | None, str, bytes | str]] = []
        self.reject_media = reject_media
        self.reject_document = reject_document
        self.permission_prompt: asyncio.Queue = asyncio.Queue()

    async def send_message(self, chat_id, text, reply_markup=None, message_thread_id=None):
        message = await super().send_message(chat_id, text, reply_markup, message_thread_id)
        if reply_markup is not None:
            for row in reply_markup.inline_keyboard:
                for button in row:
                    if button.text == DENY:
                        self.permission_prompt.put_nowait(
                            telegram_tap(button.callback_data, message)
                        )
        return message

    async def send_photo(self, chat_id: int, photo: InputFile, *, message_thread_id=None):
        if self.reject_media:
            raise BadRequest("PHOTO_INVALID_DIMENSIONS")
        self.uploads.append(
            ("photo", chat_id, message_thread_id, photo.filename, photo.input_file_content)
        )

    async def send_video(self, chat_id: int, video: InputFile, *, message_thread_id=None):
        if self.reject_media:
            raise BadRequest("VIDEO_PROCESS_FAILED")
        self.uploads.append(
            ("video", chat_id, message_thread_id, video.filename, video.input_file_content)
        )

    async def send_document(self, chat_id: int, document: InputFile, *, message_thread_id=None):
        if self.reject_document:
            raise Forbidden("Cannot send documents")
        self.uploads.append(
            ("document", chat_id, message_thread_id, document.filename, document.input_file_content)
        )


@asynccontextmanager
async def _install(paths, bot, *script):
    registry = ProfileRegistry(paths)
    profile = registry.create_profile("Channel", "#109e91")
    registry.set_connection_default("telegram", profile.id)
    PairingStore(paths).add_account("telegram", "7", platform="telegram")
    models = ScriptedModels(script=lambda cfg, model: script)
    manager = make_manager(paths, model_factory=models)
    await manager.start()
    try:
        runtime = manager.get(profile.id)
        assert runtime is not None
        channel = TelegramChannel(token="fake-token", connection="telegram")
        channel._app = SimpleNamespace(bot=bot)
        channel._router = manager.router
        workspace = runtime.gateway.config.workspace_dir
        workspace.mkdir(parents=True, exist_ok=True)
        yield channel, workspace, profile.id, models
    finally:
        await manager.close()


def _send_file(path, *, as_document=False):
    return ToolCallEvent(
        name="send_file", arguments=json.dumps({"path": str(path), "as_document": as_document})
    )


async def _ask(channel, bot, *, thread_id=None):
    message = bot.incoming("Пришли файл прямо в чат")
    message.message_thread_id, message.is_topic_message = thread_id, thread_id is not None
    await channel._on_message(SimpleNamespace(message=message), SimpleNamespace(bot=bot))


def _result(models):
    return next(
        result.result.parts[0].content
        for event in models.requests[-1][3]
        if isinstance(event, ToolResultsEvent)
        for result in event.results
        if result.name == "send_file"
    )


async def test_requested_image_reaches_telegram_as_photo_bytes(paths, tmp_path):
    image = tmp_path / "serega-front.png"
    image.write_bytes(PNG)
    bot = UploadBot()
    async with _install(paths, bot, _send_file(image), "Серёга Главред анфас") as app:
        channel, _, profile, models = app
        FolderStore(paths.root / "folders.json").grant_path(image.parent, READ, profile)
        await _ask(channel, bot)

        assert bot.uploads == [("photo", 42, None, image.name, PNG)]
        assert "as a photo" in _result(models)


async def test_mp4_uploads_as_video_in_the_same_topic(paths):
    data = b"test MP4 payload"
    bot = UploadBot()
    async with _install(paths, bot, _send_file("clip.MP4"), "Here is the video.") as app:
        channel, workspace, _, models = app
        (workspace / "clip.MP4").write_bytes(data)
        await _ask(channel, bot, thread_id=9)

        assert bot.uploads == [("video", 42, 9, "clip.MP4", data)]
        assert "as a video" in _result(models)


@pytest.mark.parametrize("filename", ["archive.zip", "rejected-photo.png", "rejected-video.mp4"])
async def test_generic_files_and_rejected_media_upload_as_documents(paths, filename):
    data = PNG if filename.endswith(".png") else b"test file payload"
    bot = UploadBot(reject_media=True)
    async with _install(paths, bot, _send_file(filename), "Here it is.") as app:
        channel, workspace, _, models = app
        (workspace / filename).write_bytes(data)
        await _ask(channel, bot, thread_id=9)

        assert bot.uploads == [("document", 42, 9, filename, data)]
        assert "as a document" in _result(models)


async def test_original_video_can_be_requested_as_a_document(paths):
    data = b"test MP4 payload"
    bot = UploadBot()
    async with _install(paths, bot, _send_file("clip.mp4", as_document=True), "Done.") as app:
        channel, workspace, _, _ = app
        (workspace / "clip.mp4").write_bytes(data)
        await _ask(channel, bot)

        assert bot.uploads == [("document", 42, None, "clip.mp4", data)]


async def test_files_above_the_telegram_limit_are_not_uploaded(paths):
    bot = UploadBot()
    async with _install(paths, bot, _send_file("large.zip"), "Too large.") as app:
        channel, workspace, _, models = app
        with (workspace / "large.zip").open("wb") as file:
            file.truncate(FileSizeLimit.FILESIZE_UPLOAD + 1)
        await _ask(channel, bot)

        assert bot.uploads == []
        assert "upload limit of 50 MB" in _result(models)


async def test_denied_folder_file_is_not_uploaded(paths, tmp_path):
    image = tmp_path / "private.png"
    image.write_bytes(PNG)
    bot = UploadBot()
    async with _install(paths, bot, _send_file(image), "I couldn't send it.") as app:
        channel, _, _, models = app
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(_ask(channel, bot))
            tap = await asyncio.wait_for(bot.permission_prompt.get(), timeout=3)
            await channel._on_callback(tap, None)

        assert bot.uploads == []
        assert "Permission to read the file was denied" in _result(models)


async def test_failed_telegram_upload_reports_no_delivery_to_model(paths):
    bot = UploadBot(reject_document=True)
    async with _install(paths, bot, _send_file("notes.txt"), "I couldn't send it.") as app:
        channel, workspace, _, models = app
        (workspace / "notes.txt").write_text("hello")
        await _ask(channel, bot)

        assert bot.uploads == []
        assert "Telegram did not confirm delivery" in _result(models)
