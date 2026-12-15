"""Real httpx clients over a scripted transport.

``httpx.MockTransport`` keeps the whole client stack — request building, headers,
timeouts, response parsing — and only replaces the socket. So a test drives the
same code path production does, without patching anything.
"""

import json
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from email import policy
from email.parser import BytesParser

import httpx
import httpx2
from ag2.tools.skills.skill_search.client import SkillsClient
from telegram import Bot
from telegram.request import HTTPXRequest

Handler = Callable[[httpx.Request], httpx.Response]


class InterruptedStream(httpx2.AsyncByteStream):
    """Send a response prefix, then interrupt its body."""

    def __init__(self, prefix: bytes):
        self.prefix = prefix

    async def __aiter__(self):
        yield self.prefix
        raise httpx2.RemoteProtocolError("peer closed connection (incomplete chunked read)")


def sse(payload: Mapping) -> bytes:
    """Encode a JSON SSE event."""
    event = f"event: {payload['type']}\n" if "type" in payload else ""
    return (event + "data: " + json.dumps(payload) + "\n\n").encode()


def chat_chunk(*, content=None, calls=None) -> bytes:
    """Build one OpenAI Chat Completions delta."""
    delta = {"content": content} if content else {"tool_calls": calls}
    return sse(
        {
            "id": "chatcmpl-test",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "test-model",
            "choices": [
                {"index": 0, "delta": delta, "finish_reason": "stop" if content else "tool_calls"}
            ],
        }
    )


def response_completed(output) -> bytes:
    """Build an OpenAI Responses completion event."""
    return sse(
        {
            "type": "response.completed",
            "sequence_number": 2,
            "response": {
                "id": "resp-test",
                "object": "response",
                "created_at": 0,
                "model": "test-model",
                "status": "completed",
                "output": output,
            },
        }
    )


def client(handler: Handler) -> httpx.Client:
    """A real synchronous client whose requests are answered by ``handler``."""
    return httpx.Client(transport=httpx.MockTransport(handler))


def async_client(handler: Handler) -> httpx.AsyncClient:
    """A real asynchronous client whose requests are answered by ``handler``."""
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def json_responder(payload: Mapping, status_code: int = 200) -> Handler:
    """Answer every request with the same JSON body and status."""

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json=dict(payload))

    return handle


def failing_responder(status_code: int, text: str = "") -> Handler:
    """Answer every request with an error status and a plain-text body."""

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, text=text)

    return handle


def unreachable_responder(message: str = "network is down") -> Handler:
    """Fail every request at the transport layer, like a dead network would."""

    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(message, request=request)

    return handle


def recording_responder(payload: Mapping, status_code: int = 200) -> tuple[Handler, list[dict]]:
    """Like :func:`json_responder`, plus a list that collects what was sent —
    ``{"url", "headers", "body"}`` per request, in order."""
    sent: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(
            {
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": request.content.decode() or "",
            }
        )
        return httpx.Response(status_code, json=dict(payload))

    return handle, sent


class TelegramUploadAPI:
    """Record multipart uploads at the HTTP boundary and return Bot API responses."""

    def __init__(self, *, media_status: int = 200, document_status: int = 200) -> None:
        self.media_status = media_status
        self.document_status = document_status
        self.attempts: list[str] = []
        self.uploads: list[tuple[str, int, int | None, str, bytes]] = []

    @asynccontextmanager
    async def bot(self):
        transport = httpx.MockTransport(self.respond)
        async with HTTPXRequest(httpx_kwargs={"transport": transport}) as request:
            yield Bot("123:fake", request=request, get_updates_request=request)

    def respond(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.split("/")[-1]
        if method == "sendMessageDraft":
            return httpx.Response(200, json={"ok": True, "result": True})
        kind = {"sendPhoto": "photo", "sendVideo": "video", "sendDocument": "document"}[method]
        self.attempts.append(kind)
        content_type = request.headers["content-type"]
        body = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode() + request.content
        )
        parts = {
            part.get_param("name", header="Content-Disposition"): part for part in body.iter_parts()
        }
        chat_id = int(parts["chat_id"].get_content())
        thread = parts.get("message_thread_id")
        thread_id = int(thread.get_content()) if thread is not None else None
        file = parts[kind]
        status = self.document_status if kind == "document" else self.media_status
        if status != 200:
            return httpx.Response(status, json={"ok": False, "description": "Upload rejected"})
        self.uploads.append(
            (kind, chat_id, thread_id, file.get_filename(), file.get_payload(decode=True))
        )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {
                    "message_id": 100,
                    "date": 1,
                    "chat": {"id": chat_id, "type": "private"},
                },
            },
        )


class ScriptedSkillsClient(SkillsClient):
    """ag2's skills.sh registry client with only its socket replaced.

    Search parsing, the tarball stream, the sha256 of the bytes, the archive
    extraction and ``runtime.install`` all run for real — ``handler`` just answers the
    two HTTP calls (``skills.sh/api/search`` and GitHub's tarball endpoint) the way the
    registry would.
    """

    def __init__(self, handler: Handler) -> None:
        super().__init__()
        self._transport = httpx.MockTransport(handler)

    def _make_client(self, **overrides: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self._transport,
            follow_redirects=True,
            headers=self._headers.copy(),
        )


def form_of(body: str) -> dict[str, str]:
    """The form fields of a recorded urlencoded request body."""
    return dict(httpx.QueryParams(body))


def json_of(body: str) -> dict:
    """The decoded JSON of a recorded request body ({} when it is not JSON)."""
    try:
        return json.loads(body)
    except Exception:
        return {}
