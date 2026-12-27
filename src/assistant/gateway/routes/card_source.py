"""Profile-scoped refresh and explicit approval of retained source code."""

from collections.abc import Awaitable
from typing import Literal

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from assistant.card_instances import InstanceError
from assistant.events import CardSourceUpdated
from assistant.gateway.profile_manager import ProfileRuntime
from assistant.gateway.schemas.card_source import CardSourceResponse
from assistant.gateway.wire import to_wire


class SourceTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(default="", max_length=4096)
    chat_id: str = Field(default="", max_length=200)
    surface_id: str = Field(default="", max_length=200)
    source_id: str = Field(min_length=1, max_length=200)
    preview_revision: str | None = Field(default=None, min_length=1, max_length=64)


class SourceApproval(SourceTarget):
    code_version: str = Field(min_length=64, max_length=64)
    approved: bool
    secrets: dict[str, str] = Field(default_factory=dict)


class SourceRefresh(SourceTarget):
    trigger: Literal["manual", "shown", "interval"] = "manual"


async def _source_response(operation: Awaitable[CardSourceUpdated]):
    try:
        event = await operation
        return {"status": event.status, "events": [to_wire(event)]}
    except (InstanceError, OSError, ValueError) as exc:
        return JSONResponse(
            {"error": str(exc)},
            status_code=exc.status if isinstance(exc, InstanceError) else 400,
        )


def build_profile_router(get_runtime) -> APIRouter:
    r = APIRouter()

    @r.post("/card-sources/refresh", response_model=CardSourceResponse)
    async def refresh(req: SourceRefresh, runtime: ProfileRuntime = Depends(get_runtime)):
        sources = runtime.require_gateway().card_sources
        return await _source_response(sources.refresh(**req.model_dump()))

    @r.post("/card-sources/approval", response_model=CardSourceResponse)
    async def approve(req: SourceApproval, runtime: ProfileRuntime = Depends(get_runtime)):
        sources = runtime.require_gateway().card_sources
        return await _source_response(sources.approve(**req.model_dump()))

    return r
