"""Upload attachments once to a files endpoint and send the model a reference to each."""

import asyncio
import copy
import hashlib
import json
import logging
import mimetypes
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

import httpx
from ag2.config import ModelConfig
from ag2.events import BaseEvent, BinaryInput, ModelRequest, TextInput, UrlInput

logger = logging.getLogger(__name__)

# Provider files live 48 hours; a reference older than this is uploaded again.
MAX_REFERENCE_AGE_S = 44 * 3600
# Waits between attempts while the provider is still processing an uploaded file.
PROCESSING_DELAYS_S = (2.0, 4.0, 8.0, 16.0, 30.0)
_MAX_RETRY_WAIT_S = 5.0
_TRANSIENT_STATUS = frozenset({429, 500, 502, 503, 504})
# Statuses that say something about one file rather than about the endpoint.
_FILE_STATUS = frozenset({400, 413, 415, 422})
STUB_TEMPLATE = (
    "[attachment not available for this reply: {media_type}, {size}. Uploading it failed. "
    "Tell the user if you need it to answer]"
)

# One lock per attachment being uploaded, shared by every client on the same event loop.
_UPLOAD_LOCKS: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, Path, str], asyncio.Lock] = (
    WeakValueDictionary()
)


class UploadFailed(Exception):
    """An upload the endpoint did not accept; ``endpoint`` means others would fail too."""

    def __init__(self, message: str, *, endpoint: bool) -> None:
        super().__init__(message)
        self.endpoint = endpoint


def _new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(120, connect=10))


def _size(count: int) -> str:
    return f"{count / 1_000_000:.1f} MB" if count >= 100_000 else f"{max(1, count // 1000)} KB"


def _stub(part: BinaryInput) -> TextInput:
    return TextInput(STUB_TEMPLATE.format(media_type=part.media_type, size=_size(len(part.data))))


class ReferenceCache:
    """File ids by attachment key, kept on disk. A failing database reads as a miss."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def upload_lock(self, key: str) -> asyncio.Lock:
        """The lock a caller holds while uploading the attachment stored under ``key``."""
        return _UPLOAD_LOCKS.setdefault(
            (asyncio.get_running_loop(), self._path, key), asyncio.Lock()
        )

    def _connect(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self._path, timeout=5)
        db.execute(
            "CREATE TABLE IF NOT EXISTS uploads"
            " (key TEXT PRIMARY KEY, file_id TEXT NOT NULL, uploaded_at REAL NOT NULL)"
        )
        return db

    def get(self, key: str, *, since: float) -> str | None:
        """The file id stored for ``key`` when it was uploaded after ``since``."""
        try:
            with closing(self._connect()) as db:
                row = db.execute(
                    "SELECT file_id FROM uploads WHERE key = ? AND uploaded_at > ?", (key, since)
                ).fetchone()
        except (OSError, sqlite3.Error) as exc:
            logger.warning("Upload cache read failed: %s", exc)
            return None
        return row[0] if row else None

    def put(self, key: str, file_id: str, *, now: float, since: float) -> None:
        """Store a file id and delete the entries uploaded before ``since``."""
        try:
            with closing(self._connect()) as db, db:
                db.execute("DELETE FROM uploads WHERE uploaded_at <= ?", (since,))
                db.execute("INSERT OR REPLACE INTO uploads VALUES (?, ?, ?)", (key, file_id, now))
        except (OSError, sqlite3.Error) as exc:
            logger.warning("Upload cache write failed: %s", exc)

    def forget(self, references: Mapping[str, str]) -> None:
        """Delete these file ids, keeping any newer id stored under the same key."""
        try:
            with closing(self._connect()) as db, db:
                db.executemany(
                    "DELETE FROM uploads WHERE key = ? AND file_id = ?", references.items()
                )
        except (OSError, sqlite3.Error) as exc:
            logger.warning("Upload cache delete failed: %s", exc)


class MediaUploads:
    """Uploads to one endpoint, with ids cached per endpoint, credential and content."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        cache: ReferenceCache,
        *,
        client_factory: Callable[[], httpx.AsyncClient] = _new_client,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self._url = base_url.rstrip("/") + "/files"
        self._api_key = api_key
        self._model = model
        self._cache = cache
        self._client_factory = client_factory
        self._clock = clock
        self.sleep = sleep

    def key(self, part: BinaryInput) -> str:
        """Cache key of an attachment; every model on the endpoint and credential shares it."""
        identity = [
            self._url,
            self._api_key,
            part.media_type,
            hashlib.sha256(part.data).hexdigest(),
        ]
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    def forget(self, references: Mapping[str, str]) -> None:
        self._cache.forget(references)

    async def references(self, wanted: Mapping[str, BinaryInput]) -> dict[str, str]:
        """File ids by key, uploading what is not cached in the order given.

        A part whose upload failed is absent from the result."""
        since = self._clock() - MAX_REFERENCE_AGE_S
        found = {
            key: file_id
            for key in wanted
            if (file_id := self._cache.get(key, since=since)) is not None
        }
        missing = {key: part for key, part in wanted.items() if key not in found}
        if not missing:
            return found
        async with self._client_factory() as client:
            for key, part in missing.items():
                try:
                    async with self._cache.upload_lock(key):
                        file_id = self._cache.get(key, since=since)
                        if file_id is None:
                            file_id = await self._upload(client, part)
                            self._cache.put(key, file_id, now=self._clock(), since=since)
                except UploadFailed as exc:
                    logger.warning("Attachment upload failed: %s", exc)
                    if exc.endpoint:
                        break
                    continue
                found[key] = file_id
        return found

    async def _upload(self, client: httpx.AsyncClient, part: BinaryInput) -> str:
        """Upload one attachment, retrying one transient failure."""
        try:
            response = await self._post(client, part)
            if response.status_code in _TRANSIENT_STATUS:
                await self.sleep(_retry_wait(response))
                response = await self._post(client, part)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            raise UploadFailed(type(exc).__name__, endpoint=True) from exc
        status = response.status_code
        if not response.is_success:
            raise UploadFailed(f"HTTP {status}", endpoint=status not in _FILE_STATUS)
        try:
            file_id = response.json()["id"]
        except (ValueError, KeyError, TypeError) as exc:
            raise UploadFailed("the response has no file id", endpoint=True) from exc
        if not isinstance(file_id, str) or not file_id:
            raise UploadFailed("the response has no file id", endpoint=True)
        return file_id

    async def _post(self, client: httpx.AsyncClient, part: BinaryInput) -> httpx.Response:
        media_type = part.media_type
        name = "attachment" + (mimetypes.guess_extension(media_type) or "")
        return await client.post(
            self._url,
            headers={"Authorization": f"Bearer {self._api_key}"},
            data={"purpose": "user_data", "target_model_names": self._model},
            files={"file": (name, part.data, media_type)},
        )


def _retry_wait(response: httpx.Response) -> float:
    try:
        seconds = float(response.headers.get("retry-after", 1))
    except ValueError:
        seconds = 1.0
    return min(max(seconds, 0.0), _MAX_RETRY_WAIT_S)


def _status(exc: Exception) -> int | None:
    """The HTTP status a provider SDK attached to its error."""
    for name in ("code", "status_code"):
        if isinstance(status := getattr(exc, name, None), int):
            return status
    return None


def _still_processing(exc: Exception) -> bool:
    return _status(exc) == 400 and "active state" in str(exc).lower()


def _reference_refused(exc: Exception) -> bool:
    """Whether the error says an uploaded file is gone or not the caller's."""
    return _status(exc) in (403, 404) and (
        re.search(r"\bfiles?\b", str(exc), re.IGNORECASE) is not None
    )


def _replace(part: BinaryInput, file_id: str | None) -> UrlInput | TextInput:
    return UrlInput(file_id, kind=part.kind) if file_id is not None else _stub(part)


class UploadingClient:
    """Send user attachments as file references; the caller's messages keep their bytes."""

    def __init__(self, client, uploads: MediaUploads) -> None:
        self._client, self._uploads = client, uploads

    async def __call__(self, messages: Sequence[BaseEvent], context, **options):
        parts = [
            part
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
            if isinstance(part, BinaryInput)
        ]
        if not parts:
            return await self._client(messages, context, **options)
        # Tool schemas may arrive as a one-pass iterable, and a call can be repeated.
        if "tools" in options:
            options["tools"] = tuple(options["tools"])
        keys = await asyncio.to_thread(
            lambda: {id(part): self._uploads.key(part) for part in parts}
        )
        # Newest first, so a failing endpoint costs the oldest attachments.
        wanted = {keys[id(part)]: part for part in reversed(parts)}
        waits = iter(PROCESSING_DELAYS_S)
        refreshed = False
        references = await self._uploads.references(wanted)
        while True:
            try:
                return await self._client(
                    self._project(messages, keys, references), context, **options
                )
            except Exception as exc:
                if not references:
                    raise
                if _still_processing(exc):
                    if (delay := next(waits, None)) is None:
                        raise
                    await self._uploads.sleep(delay)
                    continue
                if refreshed or not _reference_refused(exc):
                    raise
                logger.warning("The model refused an uploaded attachment; uploading again")
            refreshed = True
            self._uploads.forget(references)
            references = await self._uploads.references(wanted)

    def _project(
        self, messages: Sequence[BaseEvent], keys: dict[int, str], references: dict[str, str]
    ) -> list[BaseEvent]:
        """The messages with each user attachment as its reference, or a stub without one."""
        out: list[BaseEvent] = []
        for message in messages:
            if isinstance(message, ModelRequest) and any(
                isinstance(part, BinaryInput) for part in message.parts
            ):
                held = copy.copy(message)
                held.parts = [
                    _replace(part, references.get(keys[id(part)]))
                    if isinstance(part, BinaryInput)
                    else part
                    for part in message.parts
                ]
                message = held
            out.append(message)
        return out


class UploadingModelConfig:
    """A model configuration whose clients send attachments by reference."""

    def __init__(self, config: ModelConfig, uploads: MediaUploads) -> None:
        self.config = config
        self._uploads = uploads

    @property
    def model(self):
        return self.config.model

    @property
    def provider(self):
        return self.config.provider

    def copy(self):
        return UploadingModelConfig(self.config.copy(), self._uploads)

    def create(self):
        return UploadingClient(self.config.create(), self._uploads)

    def create_files_client(self):
        return self.config.create_files_client()
