"""Tasks, their runs and the durable HITL inquiries a prompt run can block on.
Task permissions live in routes/permission.py alongside their schema contract."""

import json
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from assistant.card_sources.watch import PriceWatch
from assistant.gateway.profile_manager import ProfileRuntime
from assistant.gateway.routes.common import price_watch_sources
from assistant.gateway.routes.deps import GatewayDeps
from assistant.gateway.schemas import (
    HitlPendingResponse,
    InquiryListResponse,
    NewTaskEnvelopeResponse,
    Ok,
    RunDetailEnvelopeResponse,
    RunListResponse,
    TaskEnvelopeResponse,
    TaskListResponse,
)
from assistant.gateway.schemas.task import PriceWatchSources
from assistant.tasks import TaskStoreCorruptionError


class TaskCreate(BaseModel):
    name: str = ""
    prompt: str = ""
    price_watch: PriceWatch | None = None
    watch_revision: str | None = None
    model: str | None = None
    schedule: dict | None = None
    description: str = ""
    recall_depth: int = 0


def _validate_threshold(body: bytes, threshold: int | float) -> None:
    """Compare the original JSON number with the browser's round-trip decimal spelling."""
    raw = json.loads(body, parse_float=str)["price_watch"]["threshold"]
    try:
        original = Decimal(raw)
        value = float(threshold)
    except (InvalidOperation, OverflowError) as exc:
        raise ValueError("Threshold is out of range") from exc
    if not original.is_finite() or original != Decimal(str(value)):
        raise ValueError("Enter a finite threshold that can be saved without rounding")
    # Below 1e21 the browser serializes integral values as JSON integers, not exponents.
    if value.is_integer() and abs(value) < 1e21 and original != int(value):
        raise ValueError("Threshold would round to a different integer")


class TaskPatch(BaseModel):
    name: str | None = None
    price_watch: PriceWatch | None = None  # rejected by the service: rules are immutable
    watch_revision: str | None = None
    prompt: str | None = None
    model: str | None = None  # "" clears back to the profile default
    schedule: dict | None = None
    paused: bool | None = None
    starred: bool | None = None
    description: str | None = None
    recall_depth: int | None = None  # 0 = none, -1 = all


class AnswerRequest(BaseModel):
    answer: str


def build_profile_router(d: GatewayDeps, get_runtime) -> APIRouter:
    """The /api/p/{pid} task slice. Registration order below is the order these
    handlers had in app.py — see AGENTS.md on route order."""
    r = APIRouter()

    @r.get("/tasks", response_model=TaskListResponse)
    async def list_tasks(runtime: ProfileRuntime = Depends(get_runtime)):
        """Task rows for the drawer (needs-input first, then newest)."""
        return {"tasks": await runtime.require_tasks().list_tasks()}

    @r.get("/tasks/price-watch/sources", response_model=PriceWatchSources)
    async def watch_sources(path: str, runtime: ProfileRuntime = Depends(get_runtime)):
        try:
            selection = runtime.require_gateway().card_sources.watch_selection(path)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        return price_watch_sources(selection)

    @r.post("/tasks", response_model=NewTaskEnvelopeResponse)
    async def create_task(
        req: TaskCreate, request: Request, runtime: ProfileRuntime = Depends(get_runtime)
    ):
        """Create a prompt task or a price watch."""
        if req.price_watch is None and "prompt" not in req.model_fields_set:
            return JSONResponse(
                {"error": "A task requires a prompt or price watch"}, status_code=422
            )
        try:
            if req.price_watch is not None:
                _validate_threshold(await request.body(), req.price_watch.threshold)
            task = await runtime.require_tasks().create_task(
                name=req.name,
                prompt=req.prompt,
                price_watch=req.price_watch,
                selected_revision=req.watch_revision,
                model=req.model,
                schedule=req.schedule,
                description=req.description,
                recall_depth=req.recall_depth,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        return {"task": task}

    @r.get("/tasks/{task_id}", response_model=TaskEnvelopeResponse)
    async def get_task(task_id: str, runtime: ProfileRuntime = Depends(get_runtime)):
        try:
            task = await runtime.require_tasks().get_task(task_id)
        except TaskStoreCorruptionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)
        if task is None:
            return Response(status_code=404)
        return {"task": task}

    @r.patch("/tasks/{task_id}", response_model=TaskEnvelopeResponse)
    async def update_task(
        task_id: str, req: TaskPatch, runtime: ProfileRuntime = Depends(get_runtime)
    ):
        """Edit any subset of task fields; model='' clears to the profile default."""
        patch = {k: v for k, v in req.model_dump().items() if v is not None}
        if req.model == "":  # explicit clear back to the profile default
            patch["model"] = None
        if not patch and req.model != "":
            return JSONResponse({"error": "empty patch"}, status_code=400)
        try:
            task = await runtime.require_tasks().update_task(task_id, **patch)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        if task is None:
            return Response(status_code=404)
        return {"task": task}

    @r.delete("/tasks/{task_id}", response_model=Ok)
    async def delete_task(task_id: str, runtime: ProfileRuntime = Depends(get_runtime)):
        """Delete the task, its runs, and their chat streams. Irreversible."""
        if not await runtime.require_tasks().delete_task(task_id):
            return Response(status_code=404)
        return {"ok": True}

    @r.post("/tasks/{task_id}/run", response_model=RunDetailEnvelopeResponse)
    async def run_task(task_id: str, runtime: ProfileRuntime = Depends(get_runtime)):
        """Run now — start a run immediately; the schedule is unchanged."""
        run = await runtime.require_tasks().start_run(task_id, trigger="manual")
        if run is None:
            return Response(status_code=404)
        return {"run": await runtime.require_tasks().get_run(run.id)}

    @r.get("/tasks/{task_id}/runs", response_model=RunListResponse)
    async def list_runs(task_id: str, runtime: ProfileRuntime = Depends(get_runtime)):
        """The task's run history (newest first), as on the task page."""
        task = await runtime.require_tasks().get_task(task_id)
        if task is None:
            return Response(status_code=404)
        return {"runs": task["runs"]}

    @r.post("/tasks/{task_id}/seen", response_model=Ok)
    async def task_runs_seen(task_id: str, runtime: ProfileRuntime = Depends(get_runtime)):
        """Mark every finished run of one task opened (clears the whole list at once)."""
        await runtime.require_tasks().mark_task_runs_seen(task_id)
        return {"ok": True}

    @r.get("/runs/{run_id}", response_model=RunDetailEnvelopeResponse)
    async def get_run(run_id: str, runtime: ProfileRuntime = Depends(get_runtime)):
        """One run's durable header (status/summary/task name) for the run page."""
        run = await runtime.require_tasks().get_run(run_id)
        if run is None:
            return Response(status_code=404)
        return {"run": run}

    @r.post("/runs/{run_id}/stop", response_model=Ok)
    async def stop_run(run_id: str, runtime: ProfileRuntime = Depends(get_runtime)):
        """Stop a live run; whatever it already produced stays in its thread."""
        return {"ok": await runtime.require_tasks().stop_run(run_id)}

    @r.post("/runs/{run_id}/seen", response_model=Ok)
    async def run_seen(run_id: str, runtime: ProfileRuntime = Depends(get_runtime)):
        """Mark a finished run opened (clears its unread highlight)."""
        return {"ok": await runtime.require_tasks().mark_run_seen(run_id)}

    @r.get("/inquiries/pending", response_model=InquiryListResponse)
    async def inquiries_pending(
        task_id: str | None = None, runtime: ProfileRuntime = Depends(get_runtime)
    ):
        """Open HITL inquiries (clarifications / approvals) awaiting an answer."""
        return {"pending": await runtime.require_tasks().pending_inquiries(task_id)}

    @r.post("/inquiries/{inquiry_id}/answer", response_model=Ok)
    async def answer_inquiry(
        inquiry_id: str,
        req: AnswerRequest,
        runtime: ProfileRuntime = Depends(get_runtime),
    ):
        ok = await runtime.require_tasks().answer_inquiry(inquiry_id, req.answer)
        if not ok:
            return Response(status_code=404)
        return {"ok": True}

    @r.get("/hitl/pending", response_model=HitlPendingResponse)
    async def hitl_pending(runtime: ProfileRuntime = Depends(get_runtime)):
        """Open questions in THIS profile's TRANSIENT HITL registry, for a UI client
        to render. It rides with the tasks module because its zod twin
        (``HitlPending``) is declared in task.ts — the strip merges these rows with
        the durable inquiries above and renders one list."""
        return {"pending": runtime.hitl.pending_list()}

    return r
