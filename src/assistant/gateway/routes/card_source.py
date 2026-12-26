"""Profile-scoped refresh and explicit approval of retained source code."""

from typing import Literal

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from assistant.card_instances import InstanceError
from assistant.gateway.profile_manager import ProfileRuntime
from assistant.gateway.schemas.card_source import CardSourceResponse


class SourceTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(default="", max_length=4096)
    chat_id: str = Field(default="", max_length=200)
    surface_id: str = Field(default="", max_length=200)
    source_id: str = Field(min_length=1, max_length=200)


class SourceApproval(SourceTarget):
    code_version: str = Field(min_length=64, max_length=64)
    approved: bool
    secrets: dict[str, str] = Field(default_factory=dict)


class SourceRefresh(SourceTarget):
    trigger: Literal["manual", "shown", "interval"] = "manual"


def build_profile_router(get_runtime) -> APIRouter:
    r = APIRouter()

    @r.post("/card-sources/refresh", response_model=CardSourceResponse)
    async def refresh(req: SourceRefresh, runtime: ProfileRuntime = Depends(get_runtime)):
        try:
            return await runtime.require_gateway().card_sources.refresh(**req.model_dump())
        except (InstanceError, OSError, ValueError) as exc:
            return JSONResponse(
                {"error": str(exc)},
                status_code=exc.status if isinstance(exc, InstanceError) else 400,
            )

    @r.post("/card-sources/approval", response_model=CardSourceResponse)
    async def approve(req: SourceApproval, runtime: ProfileRuntime = Depends(get_runtime)):
        try:
            return await runtime.require_gateway().card_sources.approve(**req.model_dump())
        except (InstanceError, OSError, ValueError) as exc:
            return JSONResponse(
                {"error": str(exc)},
                status_code=exc.status if isinstance(exc, InstanceError) else 400,
            )

    return r
