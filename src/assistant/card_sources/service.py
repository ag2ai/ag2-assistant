"""Profile-owned source refresh and application-managed execution consent."""

import asyncio
import copy
import hashlib
import inspect
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from ag2.context import ConversationContext
from ag2.stream import MemoryStream

from assistant.card_instances import (
    InstanceError,
    check_json,
    read_versioned_instance,
)
from assistant.card_sources.runtime import execute_source
from assistant.card_sources.schema import (
    MAX_OUTPUT,
    SOURCE_KEY,
    TIMEOUT,
    CardSource,
    bind_arguments,
    source_view,
    sources_from,
)
from assistant.card_sources.watch import watchable_sources
from assistant.cards import validate_card_data
from assistant.cards.bundled.marketboard import fetch_quotes, quote_float
from assistant.cards.bundled.weatherpanel import fetch_weather
from assistant.events import A2UISurface, A2UISurfaceDataUpdated, CardSourceUpdated
from assistant.gateway.schemas.card_instance import CardInstanceResponse
from assistant.secrets import SecretStore
from assistant.workspace import etag_for_path, write_text


async def weather(**args):
    return await asyncio.to_thread(fetch_weather, **args)


async def quotes(**args):
    return await asyncio.to_thread(fetch_quotes, **args)


@dataclass(frozen=True)
class WatchSelection:
    instance: CardInstanceResponse
    revision: str
    sources: dict[str, list[str]]


class CardSources:
    """Refresh each authorized object independently, coalescing overlapping source calls."""

    def __init__(self, config: Callable, gateway):
        self.config = config
        self.gateway = gateway
        self.tools: dict[str, Callable] = {"get_weather": weather, "get_quotes": quotes}
        self.executor: Callable | None = None
        self.pending: dict[tuple, asyncio.Task] = {}
        self.overlays: dict[str, tuple[str, dict]] = {}
        self.file_stream = MemoryStream()
        self.automatic_results: dict[tuple, tuple[float, CardSourceUpdated]] = {}

    def _consent_path(self) -> Path:
        return self.config().data_dir / "card-source-consent.json"

    def _consent(self) -> dict:
        try:
            return json.loads(self._consent_path().read_text())
        except FileNotFoundError:
            return {}

    def requires_approval(self, source) -> bool:
        """Derive execution consent from this Profile's version and Secret authorizations."""
        if not source.code:
            return False
        consent = self._consent().get(source.code_version)
        if consent is None:
            return True
        store = SecretStore(self.config().paths)
        return any(
            not (identity := source.secrets.get(name))
            or identity not in consent.get("secrets", {}).get(name, [])
            or not store.secret_value(identity)
            for name in source.secret_names
        )

    def with_approval(self, event: CardSourceUpdated) -> CardSourceUpdated:
        """Project current consent onto a live or retained source event."""
        projected = copy.copy(event)
        sources = sources_from(event.data)
        if event.path:
            projected.data = source_view(event.data, sources)
        source = sources.get(event.source_id)
        projected.approval_required = self.requires_approval(source) if source else True
        return projected

    def watch_target(self, path: str):
        """The authored instance, without any transient source overlays or path links."""
        config = self.config()
        return read_versioned_instance(config.workspace_dir, path, unlinked_from=config.root_dir)

    def watch_selection(self, path: str, *, preview: bool = False) -> WatchSelection:
        """Derive watchable symbols from the authored revision before applying preview data."""
        try:
            envelope, revision = self.watch_target(path)
        except OSError as exc:
            raise ValueError("Cannot open the saved Card instance in this Profile's Files") from exc
        data = envelope.message.data
        sources = sources_from(data)
        if not sources and data.get(SOURCE_KEY):
            raise ValueError("Sources must own independent data targets")
        options = watchable_sources(data, sources)
        if preview:
            envelope = self._with_overlay(path, envelope, revision)
            envelope.message.data = source_view(envelope.message.data, sources)
        return WatchSelection(instance=envelope, revision=revision, sources=options)

    def saved_target(self, path: str, *, for_watch: bool = False):
        if for_watch:
            envelope, revision = self.watch_target(path)
        else:
            envelope, revision = read_versioned_instance(self.config().workspace_dir, path)
        return self._with_overlay(path, envelope, revision), revision

    def _with_overlay(self, path: str, envelope, revision: str):
        cached = self.overlays.get(path)
        if cached and cached[0] == revision:
            envelope.message.data = copy.deepcopy(cached[1])
        return envelope

    def file_preview(self, path: str):
        envelope, revision = self.saved_target(path)
        data = envelope.message.data
        envelope.message.data = source_view(data, sources_from(data))
        return envelope, revision

    async def _target(
        self, *, path="", chat_id="", surface_id="", for_watch=False
    ) -> tuple[dict, str, str]:
        if bool(path) == bool(chat_id and surface_id) or (path and (chat_id or surface_id)):
            raise InstanceError("Select one file or Chat surface")
        if path:
            envelope, revision = self.saved_target(path, for_watch=for_watch)
            return envelope.message.data, revision, envelope.message.surface_id
        if not any(row["chat_id"] == chat_id for row in await self.gateway.list_chats()):
            raise InstanceError("Chat not found", 404)
        stream = await self.gateway.stream_for(chat_id)
        data = None
        authored = None
        for event in await stream.history.get_events():
            if isinstance(event, A2UISurface) and event.surface_id == surface_id:
                data = copy.deepcopy(event.data)
                authored = event.to_dict()
            elif isinstance(event, A2UISurfaceDataUpdated) and event.surface_id == surface_id:
                data = copy.deepcopy(event.data)
                authored = event.to_dict()
            elif (
                isinstance(event, CardSourceUpdated)
                and not event.path
                and event.surface_id == surface_id
                and event.status in {"updated", "configured"}
            ):
                data = copy.deepcopy(event.data)
                if event.status == "configured":
                    authored = event.to_dict()
        if data is None:
            raise InstanceError("Card instance not found in this Chat", 404)
        revision = hashlib.sha256(json.dumps(authored, sort_keys=True).encode()).hexdigest()
        return data, revision, surface_id

    async def _publish(self, event, chat_id, emit) -> CardSourceUpdated:
        event = self.with_approval(event)
        if chat_id and any(row["chat_id"] == chat_id for row in await self.gateway.list_chats()):
            await emit(chat_id, event)
        else:
            try:
                await self.file_stream.send(event, ConversationContext(stream=self.file_stream))
            finally:
                await self.file_stream.history.replace(())
        return event

    async def refresh_saved(self, source_id: str, path: str, revision: str) -> dict:
        """Return only the refreshed source's data from the pinned saved instance."""
        try:
            event = await self.refresh(source_id, path=path, expected_revision=revision)
            if event.status == "discarded":
                raise InstanceError(event.error)
        except (InstanceError, OSError) as exc:
            reason = (
                str(exc)[:400]
                if isinstance(exc, InstanceError)
                else "Saved Card instance unavailable"
            )
            raise ValueError(f"{reason}; recreate the price watch from Files") from exc
        if event.status != "updated":
            raise ValueError(event.error or "Source refresh failed")
        source = sources_from(event.data)[source_id]
        return source.target_data(event.data)

    async def refresh(
        self,
        source_id: str,
        *,
        trigger: str = "manual",
        preview_revision: str | None = None,
        expected_revision: str | None = None,
        **target,
    ) -> CardSourceUpdated:
        if expected_revision is not None:
            target["for_watch"] = True
        data, revision, surface = await self._target(**target)
        if expected_revision is not None and revision != expected_revision:
            raise InstanceError("Saved Card instance changed", 409)
        if preview_revision is not None and revision != preview_revision:
            return CardSourceUpdated(
                surface,
                source_id=source_id,
                path=target.get("path", ""),
                revision=preview_revision,
                status="discarded",
                error="Saved Card instance changed",
            )
        source = sources_from(data).get(source_id)
        if source is None:
            if source_id in data.get(SOURCE_KEY, {}):
                raise InstanceError("Sources must own independent data targets")
            raise InstanceError("Source not found on this instance", 404)
        if target.get("path") and source.code and trigger != "manual" and not preview_revision:
            raise InstanceError("Reload the saved Card instance before automatic refresh", 409)
        if expected_revision is not None and source.tool != "get_quotes":
            raise InstanceError("Source is not a quotes provider", 409)
        key = (target.get("path", ""), target.get("chat_id", ""), surface, source_id, revision)
        cached = self.automatic_results.get(key)
        if (
            trigger != "manual"
            and source.interval_seconds
            and cached
            and time.monotonic() - cached[0] < source.interval_seconds
        ):
            event = copy.copy(cached[1])
            event.data = data
            return self.with_approval(event)
        joined = key in self.pending
        if not joined:
            self.pending[key] = asyncio.create_task(
                self._refresh(source_id, source, data, revision, surface, target)
            )
            self.pending[key].add_done_callback(lambda done: self.pending.pop(key, None))
        task = self.pending[key]
        try:
            result = await asyncio.shield(task)
            # A joined file refresh may have used the ordinary Files link policy.
            if joined and expected_revision is not None and result.status == "updated":
                _, current = self.watch_target(target["path"])
                if current != expected_revision:
                    raise InstanceError("Instance changed while refreshing", 409)
            if result.status != "discarded":
                if len(self.automatic_results) >= 128:
                    self.automatic_results.pop(next(iter(self.automatic_results)))
                self.automatic_results[key] = (time.monotonic(), copy.deepcopy(result))
            return result
        except asyncio.CancelledError:
            # Keep the watch serialized until its shared request can no longer serve a retry.
            if expected_revision is not None and not task.done():
                await asyncio.shield(asyncio.gather(task, return_exceptions=True))
            raise
        finally:
            if task.done() and self.pending.get(key) is task:
                self.pending.pop(key)

    async def _refresh(self, source_id, source, data, revision, surface, target):
        status = "updated"
        error = ""
        result_data = data
        keys = {}
        parsed: Any = None
        try:
            arguments = bind_arguments(source.args, source.parameters)
            async with asyncio.timeout(TIMEOUT):
                if source.tool:
                    runner = self.tools.get(source.tool)
                    if runner is None:
                        raise ValueError("Source tool is unavailable")
                    output: Any = runner(**arguments)
                    if inspect.isawaitable(output):
                        output = await output
                else:
                    consent = self._consent().get(source.code_version)
                    if consent is None:
                        status = "approval_required"
                        raise ValueError("Approve this code version before execution")
                    for name in source.secret_names:
                        identity = source.secrets.get(name)
                        if not identity or identity not in consent.get("secrets", {}).get(name, []):
                            raise ValueError(f"Select and authorize Secret {name} for this Profile")
                        value = SecretStore(self.config().paths).secret_value(identity)
                        if not value:
                            raise ValueError(f"Selected Secret {name} is missing")
                        keys[name] = value
                    output = await (self.executor or execute_source)(
                        self.config(), source, arguments, keys
                    )
                if source.tool == "get_quotes" and isinstance(output, dict):
                    parsed = output
                    output = json.dumps(parsed, ensure_ascii=False)
                if not isinstance(output, str) or len(output.encode()) > MAX_OUTPUT:
                    raise ValueError("Source output exceeds its JSON size limit")
                if parsed is None:
                    parse_float = quote_float if source.tool == "get_quotes" else float
                    parsed = json.loads(output, parse_float=parse_float)
                check_json(parsed)
                parsed = redact(parsed, keys)
                validate_card_data(
                    source.fields, tuple(source.required), parsed, label="source result"
                )
        except Exception as exc:
            if status != "approval_required":
                status = "error"
            error = (
                "Source execution timed out"
                if isinstance(exc, TimeoutError)
                else redact(str(exc), keys)[:500]
            )
        async with self.gateway.event_transaction() as emit:
            try:
                latest, latest_revision, _ = await self._target(**target)
            except InstanceError, OSError, ValueError:
                latest, latest_revision = data, None
            if revision != latest_revision:
                status, error, result_data = "discarded", "Instance changed while refreshing", data
            elif status == "updated":
                if source.code and source.code_version not in self._consent():
                    status, error = "discarded", "Source approval was withdrawn"
                else:
                    result_data = apply_result(latest, source, parsed)
                    if target.get("path"):
                        if len(self.overlays) >= 128:
                            self.overlays.pop(next(iter(self.overlays)))
                        self.overlays[target["path"]] = (revision, copy.deepcopy(result_data))
            elif latest_revision is not None:
                result_data = latest
            event = CardSourceUpdated(
                surface,
                source_id=source_id,
                path=target.get("path", ""),
                revision=revision if target.get("path") else "",
                status=status,
                error=error,
                data=result_data,
                code_version=source.code_version if source.code else "",
            )
            return await self._publish(event, target.get("chat_id", ""), emit)

    async def approve(
        self, source_id, code_version, approved, secrets, *, preview_revision=None, **target
    ):
        async with self.gateway.event_transaction() as emit:
            data, revision, surface = await self._target(**target)
            if preview_revision is not None and revision != preview_revision:
                raise InstanceError("Saved Card instance changed. Reopen it to review.", 409)
            previous_revision = ""
            source = sources_from(data).get(source_id)
            if source is None or not source.code:
                raise InstanceError("Custom source not found", 404)
            if code_version != source.code_version:
                raise InstanceError("Code version changed; review it again", 409)
            if approved and set(secrets) - set(source.secret_names):
                raise InstanceError("Secret binding is not declared by this source")
            store = SecretStore(self.config().paths)
            if approved and any(not store.secret_value(identity) for identity in secrets.values()):
                raise InstanceError("Selected Secret is missing", 400)
            consent = self._consent()
            if approved:
                record = consent.setdefault(code_version, {"secrets": {}})
                for name, identity in secrets.items():
                    authorized = record["secrets"].setdefault(name, [])
                    if identity not in authorized:
                        authorized.append(identity)
                data = copy.deepcopy(data)
                data[SOURCE_KEY][source_id]["secrets"] = secrets
                if target.get("path"):
                    path = target["path"]
                    root = self.config().workspace_dir
                    token = etag_for_path(Path(root) / path)
                    envelope, previous_revision = read_versioned_instance(root, path)
                    if previous_revision != revision:
                        raise InstanceError("Instance changed before approval was saved", 409)
                    envelope.message.data = data
                    status, _ = write_text(
                        root,
                        path,
                        yaml.safe_dump(envelope.model_dump(), sort_keys=False),
                        base_token=token,
                    )
                    if status != "ok":
                        raise InstanceError("Instance changed before approval was saved", 409)
                    self.overlays.pop(path, None)
                    saved, revision = read_versioned_instance(root, path)
                    if saved != envelope:
                        raise InstanceError("Instance changed while saving approval", 409)
            else:
                consent.pop(code_version, None)
            location = self._consent_path()
            location.parent.mkdir(parents=True, exist_ok=True)
            temporary = location.with_suffix(".tmp")
            temporary.write_text(json.dumps(consent))
            temporary.replace(location)
            return await self._publish(
                CardSourceUpdated(
                    surface,
                    source_id=source_id,
                    path=target.get("path", ""),
                    revision=revision if target.get("path") else "",
                    previous_revision=previous_revision,
                    status="configured",
                    data=data,
                    code_version=code_version,
                ),
                target.get("chat_id", ""),
                emit,
            )

    async def close(self):
        tasks = list(self.pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.pending.clear()


def apply_result(data, source: CardSource, values):
    """Replace source-owned fields while retaining other sources and authored values."""
    updated = copy.deepcopy(data)
    target = source.target_data(updated, create=True)
    for name in source.fields:
        target.pop(name, None)
    target.update(values)
    return updated


def redact(value: Any, keys: dict) -> Any:
    """Remove selected Secret values from decoded JSON and diagnostic strings."""
    if isinstance(value, str):
        for secret in keys.values():
            for encoded in (
                secret,
                json.dumps(secret)[1:-1],
                json.dumps(secret, ensure_ascii=False)[1:-1],
                repr(secret)[1:-1],
            ):
                value = value.replace(encoded, "[redacted]")
        return value
    if isinstance(value, list):
        return [redact(item, keys) for item in value]
    if isinstance(value, dict):
        return {redact(name, keys): redact(item, keys) for name, item in value.items()}
    return value
