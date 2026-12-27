"""Profile-scoped instance Save and validated Files previews."""

import json
import time

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from assistant.card_instances import InstanceError
from assistant.gateway.profile_manager import ProfileRuntime
from assistant.gateway.routes.deps import GatewayDeps
from assistant.gateway.schemas.card_instance import (
    CardInstancePreview,
    CardInstanceResponse,
    CardInstanceSaveResponse,
)
from assistant.gateway.schemas.task import PriceWatchSources
from assistant.workspace import _MAX_WRITE_BYTES


class CardInstanceSaveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    surface_id: str = Field(min_length=1, max_length=200)
    message: dict
    path: str = Field(min_length=1, max_length=4096)
    request_id: str = Field(min_length=1, max_length=200)


def build_profile_router(d: GatewayDeps, get_runtime) -> APIRouter:
    r = APIRouter()

    @r.post("/chats/{chat_id}/card-instances/save", response_model=CardInstanceSaveResponse)
    async def save_instance(
        chat_id: str, request: Request, runtime: ProfileRuntime = Depends(get_runtime)
    ):
        chunks = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > _MAX_WRITE_BYTES:
                return JSONResponse({"error": "File too large"}, status_code=413)
            chunks.append(chunk)
        try:
            payload = CardInstanceSaveRequest.model_validate_json(b"".join(chunks), strict=True)
            return await runtime.require_gateway().save_card_instance(
                chat_id, **payload.model_dump()
            )
        except (ValidationError, json.JSONDecodeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        except InstanceError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status)
        except OSError as exc:
            return JSONResponse({"error": f"File could not be saved: {exc}"}, status_code=500)

    def saved_target(path: str, runtime: ProfileRuntime):
        try:
            return runtime.require_gateway().card_sources.file_preview(path)
        except InstanceError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status)
        except OSError as exc:
            return JSONResponse({"error": f"File could not be read: {exc}"}, status_code=400)

    @r.get("/card-instances", response_model=CardInstanceResponse)
    async def get_instance(path: str, runtime: ProfileRuntime = Depends(get_runtime)):
        result = saved_target(path, runtime)
        return result if isinstance(result, JSONResponse) else result[0]

    @r.get("/card-instances/preview", response_model=CardInstancePreview)
    async def preview_instance(path: str, runtime: ProfileRuntime = Depends(get_runtime)):
        sources = runtime.require_gateway().card_sources
        try:
            selection = sources.watch_selection(path, preview=True)
        except ValueError:
            # Fall back to an ordinary Files preview for unbindable paths.
            result = saved_target(path, runtime)
            if isinstance(result, JSONResponse):
                return result
            instance, revision = result
            return CardInstancePreview(
                message=instance.message, revision=revision, snapshot_at=time.time(), watch=None
            )
        return CardInstancePreview(
            message=selection.instance.message,
            revision=selection.revision,
            snapshot_at=time.time(),
            watch=PriceWatchSources(revision=selection.revision, sources=selection.sources),
        )

    return r
