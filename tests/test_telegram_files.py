"""Outbound files through a Telegram message, an agent turn, and the Bot API."""

import asyncio
import json

import pytest
from ag2.events import BaseEvent, ToolCallEvent, ToolResultsEvent
from ag2.tools.final.function_tool import FunctionToolSchema
from telegram.constants import FileSizeLimit

from assistant.folders import READ, FolderStore
from assistant.tools.files import FileDeliveryRequested
from tests.support.apps import paired_telegram
from tests.support.chat import run_input, sse
from tests.support.fakes import FirstModelCallGate, ScriptedModels
from tests.support.http import TelegramUploadAPI

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010804000000b51c0c02"
    "0000000b4944415478da6364f80f00010501012718e3660000000049454e44ae426082"
)
ASK_FOR_FILE = "Пришли файл прямо в чат"


@pytest.fixture
def model_with_upload():
    def build(path, *, as_document=False, before_call=None):
        call = ToolCallEvent(
            name="send_file", arguments=json.dumps({"path": str(path), "as_document": as_document})
        )
        return ScriptedModels(script=lambda *_: [call, "Done."], before_call=before_call)

    return build


@pytest.fixture
def send_file_result():
    def result_of(models):
        return next(
            result.result.parts[0].content
            for event in models.requests[-1][3]
            if isinstance(event, ToolResultsEvent)
            for result in event.results
            if result.name == "send_file"
        )

    return result_of


async def test_requested_image_reaches_telegram_as_photo_bytes(
    paths, tmp_path, model_with_upload, send_file_result
):
    image = tmp_path / "serega-front.png"
    image.write_bytes(PNG)
    uploads = TelegramUploadAPI()
    models = model_with_upload(image)
    requests = []

    async def collect(event: BaseEvent) -> None:
        if isinstance(event, FileDeliveryRequested):
            requests.append(event.to_dict())

    async with paired_telegram(paths, models, uploads) as app:
        FolderStore(paths.root / "folders.json").grant_path(image.parent, READ, app.profile_id)
        stream = await app.gateway.stream_for(app.chat_id)
        subscription = stream.subscribe(collect)
        try:
            await app.send(ASK_FOR_FILE)
        finally:
            stream.unsubscribe(subscription)

        assert uploads.uploads == [("photo", 42, None, image.name, PNG)]
        assert "as a photo" in send_file_result(models)
        assert [request["filename"] for request in requests] == [image.name]
        assert set(requests[0]) == {"created_at", "filename", "as_document"}
        assert not any(
            isinstance(event, FileDeliveryRequested)
            for event in await app.gateway.replay_events(app.chat_id)
        )


async def test_mp4_uploads_as_video_in_the_same_topic(paths, model_with_upload, send_file_result):
    data = b"test MP4 payload"
    uploads = TelegramUploadAPI()
    models = model_with_upload("clip.MP4")
    async with paired_telegram(paths, models, uploads) as app:
        (app.workspace / "clip.MP4").write_bytes(data)
        await app.send(ASK_FOR_FILE, thread_id=9)

        assert uploads.uploads == [("video", 42, 9, "clip.MP4", data)]
        assert "as a video" in send_file_result(models)


@pytest.mark.parametrize(
    ("filename", "media_status", "attempts"),
    [
        ("archive.zip", 200, ["document"]),
        ("rejected-photo.png", 400, ["photo", "document"]),
        ("rejected-video.mp4", 400, ["video", "document"]),
        ("forbidden-video.mp4", 403, ["video", "document"]),
    ],
)
async def test_generic_files_and_rejected_media_upload_as_documents(
    paths, filename, media_status, attempts, model_with_upload, send_file_result
):
    data = PNG if filename.endswith(".png") else b"test file payload"
    uploads = TelegramUploadAPI(media_status=media_status)
    models = model_with_upload(filename)
    async with paired_telegram(paths, models, uploads) as app:
        (app.workspace / filename).write_bytes(data)
        await app.send(ASK_FOR_FILE, thread_id=9)

        assert uploads.attempts == attempts
        assert uploads.uploads == [("document", 42, 9, filename, data)]
        assert "as a document" in send_file_result(models)


async def test_unconfirmed_media_upload_is_not_resent_as_a_document(
    paths, model_with_upload, send_file_result
):
    uploads = TelegramUploadAPI(media_status=500)
    models = model_with_upload("clip.mp4")
    async with paired_telegram(paths, models, uploads) as app:
        (app.workspace / "clip.mp4").write_bytes(b"MP4")
        await app.send(ASK_FOR_FILE)

        assert uploads.attempts == ["video"]
        assert "Telegram did not confirm delivery" in send_file_result(models)


async def test_original_video_can_be_requested_as_a_document(paths, model_with_upload):
    data = b"test MP4 payload"
    uploads = TelegramUploadAPI()
    models = model_with_upload("clip.mp4", as_document=True)
    async with paired_telegram(paths, models, uploads) as app:
        (app.workspace / "clip.mp4").write_bytes(data)
        await app.send(ASK_FOR_FILE)

        assert uploads.attempts == ["document"]
        assert uploads.uploads == [("document", 42, None, "clip.mp4", data)]


async def test_files_above_the_telegram_limit_are_not_uploaded(
    paths, model_with_upload, send_file_result
):
    uploads = TelegramUploadAPI()
    models = model_with_upload("large.zip")
    async with paired_telegram(paths, models, uploads) as app:
        with (app.workspace / "large.zip").open("wb") as file:
            file.truncate(FileSizeLimit.FILESIZE_UPLOAD + 1)
        await app.send(ASK_FOR_FILE)

        assert uploads.attempts == []
        assert "upload limit of 50 MB" in send_file_result(models)


async def test_denied_folder_file_is_not_uploaded(
    paths, tmp_path, model_with_upload, send_file_result
):
    image = tmp_path / "private.png"
    image.write_bytes(PNG)
    uploads = TelegramUploadAPI()
    models = model_with_upload(image)
    async with paired_telegram(paths, models, uploads) as app:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(app.send(ASK_FOR_FILE))
            tap = await asyncio.wait_for(app.prompts.permission_prompts.get(), timeout=3)
            await app.channel._on_callback(tap, None)

        assert uploads.attempts == []
        assert "Permission to read the file was denied" in send_file_result(models)


async def test_failed_telegram_upload_reports_no_delivery_to_model(
    paths, model_with_upload, send_file_result
):
    uploads = TelegramUploadAPI(document_status=403)
    models = model_with_upload("notes.txt")
    async with paired_telegram(paths, models, uploads) as app:
        (app.workspace / "notes.txt").write_text("hello")
        await app.send(ASK_FOR_FILE)

        assert uploads.attempts == ["document"]
        assert uploads.uploads == []
        assert "Telegram did not confirm delivery" in send_file_result(models)


@pytest.mark.parametrize("second_topic", [9, 10])
async def test_followup_shares_a_turn_only_in_the_same_topic(
    paths, model_with_upload, second_topic
):
    gate = FirstModelCallGate()
    uploads = TelegramUploadAPI()
    models = model_with_upload("notes.txt", before_call=gate.hold)
    async with paired_telegram(paths, models, uploads) as app:
        (app.workspace / "notes.txt").write_bytes(b"hello")
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            tasks.create_task(app.send(ASK_FOR_FILE, thread_id=9))
            await gate.entered.wait()
            await app.prompts.placeholders.get()
            if second_topic == 9:
                await app.send(ASK_FOR_FILE, thread_id=second_topic)
            else:
                tasks.create_task(app.send(ASK_FOR_FILE, thread_id=second_topic))
                await app.prompts.placeholders.get()
            gate.release.set()

        topics = [9] if second_topic == 9 else [9, second_topic]
        assert uploads.uploads == [
            ("document", 42, topic, "notes.txt", b"hello") for topic in topics
        ]


async def test_browser_followup_does_not_inherit_telegram_delivery(paths, model_with_upload):
    gate = FirstModelCallGate()
    uploads = TelegramUploadAPI()
    models = model_with_upload("notes.txt", before_call=gate.hold)
    async with paired_telegram(paths, models, uploads) as app:
        (app.workspace / "notes.txt").write_bytes(b"hello")
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            tasks.create_task(app.send(ASK_FOR_FILE, thread_id=9))
            await gate.entered.wait()
            fed = await app.browser.post(app.chat_route("feed"), json={"text": "Send the file"})
            assert fed.json() == {"fed": False}
            browser = tasks.create_task(
                app.browser.post(
                    app.chat_route("agui"),
                    json=run_input(text="Send the file", run_id="browser", chat=app.chat_id),
                )
            )
            await asyncio.sleep(0)
            gate.release.set()

        assert browser.result().status_code == 200
        assert sse(browser.result())[-1]["outcome"]["type"] == "success"
        assert uploads.uploads == [("document", 42, 9, "notes.txt", b"hello")]
        assert "send_file" not in {
            tool.function.name
            for tool in models.requests[-1][2]
            if isinstance(tool, FunctionToolSchema)
        }


async def test_telegram_followup_to_a_browser_turn_gets_its_own_upload_tool(
    paths, model_with_upload
):
    gate = FirstModelCallGate()
    uploads = TelegramUploadAPI()
    models = model_with_upload("notes.txt", before_call=gate.hold)
    async with paired_telegram(paths, models, uploads) as app:
        (app.workspace / "notes.txt").write_bytes(b"hello")
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            browser = tasks.create_task(
                app.browser.post(
                    app.chat_route("agui"), json=run_input(text="Browser message", chat=app.chat_id)
                )
            )
            await gate.entered.wait()
            tasks.create_task(app.send(ASK_FOR_FILE, thread_id=9))
            await app.prompts.placeholders.get()
            gate.release.set()

        assert browser.result().status_code == 200
        assert "send_file" not in {
            tool.function.name
            for tool in models.requests[0][2]
            if isinstance(tool, FunctionToolSchema)
        }
        assert uploads.uploads == [("document", 42, 9, "notes.txt", b"hello")]
