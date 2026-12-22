"""Attachments uploaded once and sent by reference, over real httpx and google-genai."""

import asyncio
import base64
import json
import re

import httpx
import pytest
from ag2 import Agent
from ag2.config import GeminiConfig
from ag2.events import (
    BinaryInput,
    ImageInput,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    VideoInput,
)
from ag2.stream import MemoryStream
from google.genai.errors import ClientError

from assistant.agent import model_config
from assistant.config import resolve_config
from assistant.llm_configs import LlmConfigStore
from assistant.media_uploads import (
    MAX_REFERENCE_AGE_S,
    PROCESSING_DELAYS_S,
    MediaUploads,
    ReferenceCache,
    UploadingModelConfig,
)
from assistant.memory import build_compaction_config
from assistant.secrets import SecretStore
from tests.support.apps import compacting_agent
from tests.support.fakes import checkpoint_json
from tests.support.http import async_client

CLIP = b"clip-bytes" * 50
SHOT = b"shot-bytes" * 50


class Proxy:
    """A files endpoint and a Gemini endpoint that only knows the files uploaded to it."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.uploads: list[bytes] = []
        self.forms: list[str] = []
        self.calls: list[dict] = []
        self.upload_answers: list[httpx.Response] = []
        self.call_answers: list[httpx.Response] = []
        self.processing = 0
        self.upload_delay = 0.0

    async def handle(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        answer = self.respond(request)
        if request.url.path == "/v1/files":
            await asyncio.sleep(self.upload_delay)
        return answer

    def respond(self, request: httpx.Request) -> httpx.Response:
        body = request.content
        if request.url.path == "/v1/files":
            self.uploads.append(body)
            self.forms.append(request.headers["authorization"])
            if self.upload_answers:
                return self.upload_answers.pop(0)
            file_id = f"managed-{len(self.uploads)}"
            self.files[file_id] = body
            return httpx.Response(200, json={"id": file_id})
        payload = json.loads(body)
        self.calls.append(payload)
        for uri in self.uris(payload):
            if uri not in self.files:
                return _error(403, "The owner does not own the file the managed id names")
        if self.call_answers:
            return self.call_answers.pop(0)
        if self.processing:
            self.processing -= 1
            return _error(400, "The File abc is not in an ACTIVE state and usage is not allowed.")
        text = checkpoint_json() if "checkpoint schema" in body.decode() else "ok"
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {"role": "model", "parts": [{"text": text}]},
                        "finishReason": "STOP",
                    }
                ]
            },
        )

    @staticmethod
    def uris(payload: dict) -> list[str]:
        return re.findall(r'"file(?:Uri|_uri)": "([^"]+)"', json.dumps(payload))


def _error(status: int, message: str) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": status, "message": message}})


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)


def _config(
    proxy: Proxy,
    cache_path,
    clock: Clock | None = None,
    model: str = "gemini-test",
    files_url: str = "https://files.test/v1/",
    api_key: str = "secret",
) -> UploadingModelConfig:
    clock = clock or Clock()
    return UploadingModelConfig(
        GeminiConfig(model=model, api_key="secret", http_client=async_client(proxy.handle)),
        MediaUploads(
            files_url,
            api_key,
            model,
            ReferenceCache(cache_path),
            client_factory=lambda: async_client(proxy.handle),
            clock=clock,
            sleep=clock.sleep,
        ),
    )


def _clip() -> BinaryInput:
    return VideoInput(data=CLIP, media_type="video/mp4")


def _shot() -> BinaryInput:
    return ImageInput(data=SHOT, media_type="image/png")


def _inline(payload: dict, data: bytes) -> bool:
    return base64.b64encode(data).decode() in json.dumps(payload)


async def test_an_attachment_is_uploaded_once_and_referenced_on_every_later_turn(tmp_path):
    proxy, stream = Proxy(), MemoryStream()
    agent = Agent("a", config=_config(proxy, tmp_path / "uploads.db"))

    await agent.ask("watch this", _clip(), stream=stream)
    await agent.ask("and again", _clip(), stream=stream)
    reply = await agent.ask("thanks", stream=stream)

    assert reply.body == "ok"
    assert len(proxy.uploads) == 1
    assert CLIP in proxy.uploads[0]
    assert b"video/mp4" in proxy.uploads[0]
    assert b'name="purpose"\r\n\r\nuser_data' in proxy.uploads[0]
    assert b'name="target_model_names"\r\n\r\ngemini-test' in proxy.uploads[0]
    assert proxy.forms == ["Bearer secret"]
    assert proxy.uris(proxy.calls[-1]) == ["managed-1", "managed-1"]
    assert not any(_inline(call, CLIP) for call in proxy.calls)


async def test_history_keeps_the_original_bytes(tmp_path):
    proxy, stream = Proxy(), MemoryStream()
    await Agent("a", config=_config(proxy, tmp_path / "uploads.db")).ask(
        "look", _shot(), stream=stream
    )

    stored = [
        part.data
        for event in await stream.history.get_events()
        if isinstance(event, ModelRequest)
        for part in event.parts
        if isinstance(part, BinaryInput)
    ]
    assert stored == [SHOT]


async def test_a_chat_with_inline_history_is_sent_by_reference(tmp_path):
    proxy, stream = Proxy(), MemoryStream()
    await stream.history.replace(
        [ModelRequest.ensure_request(["old", _clip()]), ModelResponse(ModelMessage("seen"))]
    )

    await Agent("a", config=_config(proxy, tmp_path / "uploads.db")).ask("hello", stream=stream)

    assert proxy.uris(proxy.calls[0]) == ["managed-1"]
    assert not _inline(proxy.calls[0], CLIP)


async def test_references_survive_a_restart_and_are_replaced_when_old(tmp_path):
    proxy, clock, path = Proxy(), Clock(), tmp_path / "uploads.db"
    await Agent("a", config=_config(proxy, path, clock)).ask("one", _shot())

    clock.now += MAX_REFERENCE_AGE_S - 1
    await Agent("a", config=_config(proxy, path, clock)).ask("two", _shot())
    assert len(proxy.uploads) == 1

    clock.now += 2
    await Agent("a", config=_config(proxy, path, clock)).ask("three", _shot())
    assert len(proxy.uploads) == 2
    assert proxy.uris(proxy.calls[-1]) == ["managed-2"]


async def test_a_refused_reference_is_uploaded_again_once(tmp_path):
    proxy = Proxy()
    agent = Agent("a", config=_config(proxy, tmp_path / "uploads.db"))
    await agent.ask("one", _shot())
    proxy.files.clear()

    reply = await agent.ask("two", _shot())

    assert reply.body == "ok"
    assert len(proxy.uploads) == 2
    assert proxy.uris(proxy.calls[-1]) == ["managed-2"]


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (400, "Too many file references in the request"),
        (403, "Your API key has no access to this model"),
        (404, "models/gemini-test is not found for this API version"),
    ],
)
async def test_an_error_not_about_a_missing_file_keeps_the_references(tmp_path, status, message):
    proxy = Proxy()
    agent = Agent("a", config=_config(proxy, tmp_path / "uploads.db"))
    await agent.ask("one", _shot())
    proxy.call_answers = [_error(status, message)]

    with pytest.raises(ClientError, match=message):
        await agent.ask("two", _shot())
    await agent.ask("three", _shot())

    assert len(proxy.uploads) == 1
    assert len(proxy.calls) == 3


async def test_concurrent_calls_upload_an_attachment_once(tmp_path):
    proxy, path = Proxy(), tmp_path / "uploads.db"
    proxy.upload_delay = 0.01
    agents = [Agent("a", config=_config(proxy, path)) for _ in range(3)]

    await asyncio.gather(*(agent.ask("look", _shot()) for agent in agents))

    assert len(proxy.uploads) == 1
    assert [proxy.uris(call) for call in proxy.calls] == [["managed-1"]] * 3


async def test_a_waiting_call_uploads_when_the_first_one_is_cancelled(tmp_path):
    proxy, path = Proxy(), tmp_path / "uploads.db"
    proxy.upload_delay = 0.05
    first = asyncio.create_task(Agent("a", config=_config(proxy, path)).ask("look", _shot()))
    while not proxy.uploads:
        await asyncio.sleep(0)
    second = asyncio.create_task(Agent("a", config=_config(proxy, path)).ask("look", _shot()))
    await asyncio.sleep(0.01)
    first.cancel()

    assert (await second).body == "ok"
    assert len(proxy.uploads) == 2


def test_forgetting_an_old_id_keeps_a_newer_one(tmp_path):
    cache = ReferenceCache(tmp_path / "uploads.db")
    cache.put("k", "new", now=10, since=0)
    cache.forget({"k": "old"})
    assert cache.get("k", since=0) == "new"
    cache.forget({"k": "new"})
    assert cache.get("k", since=0) is None


async def test_a_persistent_refusal_ends_after_one_new_upload(tmp_path):
    proxy = Proxy()
    proxy.call_answers = [_error(403, "You do not have permission to access the File abc")] * 5

    with pytest.raises(ClientError, match="File abc"):
        await Agent("a", config=_config(proxy, tmp_path / "uploads.db")).ask("one", _shot())

    assert len(proxy.uploads) == 2
    assert len(proxy.calls) == 2


async def test_models_share_an_uploaded_file(tmp_path):
    proxy, path = Proxy(), tmp_path / "uploads.db"
    await Agent("a", config=_config(proxy, path)).ask("one", _shot())
    await Agent("a", config=_config(proxy, path, model="gemini-other")).ask("two", _shot())

    assert len(proxy.uploads) == 1
    assert proxy.uris(proxy.calls[1]) == ["managed-1"]


async def test_a_call_waits_while_the_provider_processes_a_file(tmp_path):
    proxy, clock = Proxy(), Clock()
    proxy.processing = 2

    reply = await Agent("a", config=_config(proxy, tmp_path / "uploads.db", clock)).ask(
        "watch", _clip()
    )

    assert reply.body == "ok"
    assert len(proxy.uploads) == 1
    assert clock.slept == list(PROCESSING_DELAYS_S[:2])


async def test_a_file_the_endpoint_rejects_becomes_a_note_and_the_others_still_go(tmp_path):
    proxy = Proxy()
    proxy.upload_answers = [httpx.Response(413)]
    agent = Agent("a", config=_config(proxy, tmp_path / "uploads.db"))

    await agent.ask("both", _shot(), _clip())

    sent = json.dumps(proxy.calls[0])
    assert "attachment not available for this reply: video/mp4" in sent
    assert len(proxy.uris(proxy.calls[0])) == 1
    assert not _inline(proxy.calls[0], CLIP)

    await agent.ask("again", _clip())
    assert len(proxy.uris(proxy.calls[1])) == 1


async def test_an_endpoint_that_is_down_is_not_asked_for_every_attachment(tmp_path):
    proxy, clock = Proxy(), Clock()
    proxy.upload_answers = [httpx.Response(503, headers={"retry-after": "60"})] * 6

    reply = await Agent("a", config=_config(proxy, tmp_path / "uploads.db", clock)).ask(
        "both", _shot(), _clip()
    )

    assert reply.body == "ok"
    assert len(proxy.uploads) == 2  # one attachment, tried twice
    assert clock.slept == [5.0]
    assert proxy.uris(proxy.calls[0]) == []


@pytest.mark.parametrize(
    "settings",
    [
        {"files_url": "https://proxy.example:abc/v1"},
        {"api_key": "clé"},
    ],
)
async def test_unusable_endpoint_settings_become_a_note(tmp_path, settings):
    proxy = Proxy()

    reply = await Agent("a", config=_config(proxy, tmp_path / "uploads.db", **settings)).ask(
        "look", _shot()
    )

    assert reply.body == "ok"
    assert proxy.uploads == []
    assert "attachment not available for this reply: image/png" in json.dumps(proxy.calls[0])


async def test_an_unusable_cache_does_not_fail_the_turn(tmp_path):
    proxy, path = Proxy(), tmp_path / "uploads.db"
    path.write_bytes(b"not a database, not a database, not a database")

    reply = await Agent("a", config=_config(proxy, path)).ask("look", _shot())

    assert reply.body == "ok"
    assert proxy.uris(proxy.calls[0]) == ["managed-1"]


async def test_the_compaction_summary_receives_references(tmp_path):
    proxy, stream = Proxy(), MemoryStream()
    history = [ModelRequest.ensure_request(["old clip", _clip()])]
    for index in range(8):
        history.append(ModelResponse(ModelMessage(f"reply {index}")))
        history.append(ModelRequest.ensure_request([f"history {index}: " + "x" * 4_000]))
    history.append(ModelResponse(ModelMessage("last")))
    await stream.history.replace(history)
    knowledge = build_compaction_config(max_tokens=8_000)

    await compacting_agent(_config(proxy, tmp_path / "uploads.db"), knowledge).ask(
        "continue", stream=stream
    )

    summaries = [call for call in proxy.calls if "checkpoint schema" in json.dumps(call)]
    assert any(proxy.uris(call) == ["managed-1"] for call in summaries)
    assert not any(_inline(call, CLIP) for call in proxy.calls)


def _saved(paths, name, **options):
    secret = SecretStore(paths).create_secret(name, f"{name}-key", "gemini")["id"]
    return LlmConfigStore(paths).save_config(
        {
            "name": name,
            "type": "gemini",
            "model": "gemini-test",
            "secret_id": secret,
            "options": options,
        }
    )


def test_only_the_configuration_that_names_a_files_url_uploads(paths):
    store = LlmConfigStore(paths)
    proxied = _saved(paths, "proxied", files_url="https://files.test/v1")
    direct = _saved(paths, "direct")
    store.set_active(proxied["id"])
    cfg = resolve_config({"GEMINI_API_KEY": "shared"}, paths)
    assert isinstance(model_config(cfg), UploadingModelConfig)
    assert model_config(cfg, "other-model").model == "other-model"

    store.apply_active(cfg, override_id=direct["id"])
    switched = model_config(cfg)
    assert isinstance(switched, GeminiConfig)
    assert switched.api_key == "direct-key"

    store.derive_onto(cfg, proxied)
    assert isinstance(model_config(cfg), UploadingModelConfig)


def test_the_shared_key_is_never_sent_to_a_files_endpoint(paths):
    entry = LlmConfigStore(paths).save_config(
        {
            "name": "keyless",
            "type": "gemini",
            "model": "gemini-test",
            "options": {"files_url": "https://files.test/v1"},
        }
    )
    LlmConfigStore(paths).set_active(entry["id"])
    config = model_config(resolve_config({"GEMINI_API_KEY": "shared"}, paths))

    assert isinstance(config, GeminiConfig)
    assert config.api_key == "shared"
