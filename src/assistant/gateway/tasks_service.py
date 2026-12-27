"""Schedule prompt turns and deterministic price checks, persist runs and deliver outcomes."""

import asyncio
import contextlib
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ag2 import Agent

from assistant.activity import Activity, iso_utc
from assistant.card_sources.watch import BoundPriceWatch, PriceWatch
from assistant.config import Config, load_config
from assistant.connections import ConnectionStore
from assistant.gateway.history import WatchLogConflict
from assistant.hitl import NullAsker
from assistant.observability import log_suppressed
from assistant.system_tools import CHAT_ORIGIN
from assistant.tasks.model import (
    RECALL_ALL,
    RECALL_NONE,
    Run,
    RunStatus,
    RunTrigger,
    ScheduleKind,
    Task,
    WatchFailure,
    WatchObservation,
    manual_schedule,
    normalize_schedule,
)
from assistant.tasks.scheduling import compute_next_run, parse_dt, schedule_text
from assistant.tasks.summary import default_summarizer, suggest_task_meta, summarize_run

if TYPE_CHECKING:
    # Annotation-only imports: the runtime ones are lazy, inside the methods that use them.
    from assistant.card_sources.service import CardSources
    from assistant.gateway.core import Gateway
    from assistant.hitl import InquiryStore
    from assistant.scheduler_lock import SchedulerLock
    from assistant.tasks import Scheduler, TaskStore

# Chars of prior-run index a surface carries before the oldest entries are dropped.
# ~125 summaries: six months of a weekday task.
_RECALL_BUDGET = 16_000

# What a pre-ADR-0027 recurring task inherits: the depth it ran on until now.
_MIGRATED_RECALL = 3


def _recall_row(run: Run) -> str:
    """One index line. A run with no summary — failed, cancelled, or a summariser
    that returned "" — names its state and the call that opens it, since it may have
    committed work before settling (ADR 0018)."""
    when = (run.ended_at or run.started_at or "")[:10]
    if run.summary:
        return f"- {run.id} ({when}) · {run.summary}"
    return f'- {run.id} ({when}) · {run.status}, use read_run("{run.id}") to check.'


def _recall_lines(prior: list[Run]) -> list[str]:
    """The prior-run index, newest-first like the task page's run list. Over budget the
    tail drops and says how many, so a truncated index never reads as a complete one."""
    if not prior:
        return []
    kept: list[str] = []
    used = 0
    for run in prior:
        row = _recall_row(run)
        if used + len(row) > _RECALL_BUDGET:
            break
        kept.append(row)
        used += len(row)
    omitted = len(prior) - len(kept)
    tail = [f"…and {omitted} older runs — get_task lists every one."] if omitted else []
    return [
        "Earlier runs of this task (most recent first):",
        *kept,
        *tail,
        'read_run("<run id>") opens any of them in full.',
    ]


def _validate_recall(depth: int) -> None:
    """``recall_depth`` is a run count, ``RECALL_ALL`` for every one. No upper bound —
    the surface budget caps what a large value actually renders."""
    if not isinstance(depth, int) or isinstance(depth, bool) or depth < RECALL_ALL:
        raise ValueError(
            f"recall_depth must be a whole number of runs, {RECALL_ALL} for all "
            f"or {RECALL_NONE} for none, not {depth!r}"
        )


def _run_surface(task: Task, prior: list[Run], folder_lines: list[str]) -> str:
    """Surface paragraph for a run's turn: unattended-execution framing + the index of
    earlier runs the task asked for + the task's own working folders (resolved from
    live task-scope grants). What to do with the earlier runs is the task's prompt to
    say, not this."""
    lines = [
        f'You are executing the background task "{task.name}" (task id {task.id}) as an '
        "unattended scheduled run.",
        "Do the work described in the user message completely, then report the outcome — "
        "your final message is the run's result the user will read later.",
        "No one is watching live: prefer acting over asking; raise a question only if "
        "truly blocked.",
    ]
    lines += _recall_lines(prior)
    lines += folder_lines
    return "\n".join(lines)


def _task_folder_lines(folders, profile: str, task_id: str) -> list[str]:
    """Surface lines for the task's own folders (task-scope grants) — resolved at
    turn start so the unattended agent knows where to work. Profile folders are
    ambient (every chat has them) and are not repeated here."""
    lines = []
    for f in folders.list_folders():
        g = next(
            (
                g
                for g in f.get("grants", [])
                if g.get("profile") == profile
                and g.get("task_id", "") == task_id
                and not g.get("chat_id", "")
            ),
            None,
        )
        if g is None or g.get("mode") == "none":
            continue
        access = "read-write" if g.get("mode") == "read_write" else "read-only"
        note = "" if Path(f.get("path", "")).is_dir() else " — path is missing"
        lines.append(f"Working folder: {f['path']} ({access}){note}.")
    return lines


def chat_outcome_message(name: str, result: str, *, failed: bool = False) -> str:
    """The turn a finished (or failed) task hands the chat it was created in."""
    if failed:
        return (
            f'The task "{name}" you created in this chat did not finish:\n\n'
            f"{result}\n\n"
            "Tell the user, briefly, and say what you will do about it (retry, a "
            "different approach, or ask them). Nothing has been sent to them yet: "
            "your reply is what they will see."
        )
    return (
        f'The task "{name}" you created in this chat has finished. Its result:\n\n'
        f"{result}\n\n"
        "Pass the result on to the user here, briefly. Nothing has been sent to them "
        "yet: your reply is what they will see."
    )


def _failure_text(exc: BaseException) -> str:
    """Why a run did not finish, as the origin should hear it: the error's own words,
    or its type when it has none."""
    text = str(exc).strip()
    return text[:600] if text else type(exc).__name__


def _run_view(r: Run) -> dict:
    return {
        "id": r.id,
        "task_id": r.task_id,
        "status": r.status,
        "trigger": r.trigger,
        "started_at": r.started_at,
        "ended_at": r.ended_at,
        "summary": "" if r.pending_crossing else r.summary,
        "error": (r.delivery_error if r.pending_crossing else r.error) or "",
        "seen": r.seen_at is not None,
        "price_sample": None if r.pending_crossing else r.sample_data(),
        "watch_triggered": r.watch_event is not None and not r.pending_crossing,
    }


def _task_row(
    t: Task, last_run: Run | None, unread: int, needs_input: bool, *, local_timed_tasks: bool = True
) -> dict:
    desc = schedule_text(t.schedule)
    if not local_timed_tasks and t.schedule.get("kind") != ScheduleKind.MANUAL:
        desc += " (local timed tasks disabled)"
    return {
        "id": t.id,
        "name": t.name,
        "prompt": t.prompt,
        "price_watch": t.watch_rule(),
        "model": t.model,
        "description": t.description,
        "schedule": t.schedule,
        "schedule_desc": desc,
        "paused": t.paused,
        "starred": t.starred,
        "recall_depth": t.recall_depth,
        "next_run_at": t.next_run_at if local_timed_tasks else None,
        "created_at": t.created_at,
        "updated_at": t.updated_at,
        "last_run": _run_view(last_run) if last_run else None,
        "unread": unread,
        "needs_input": needs_input,
    }


class TaskService:
    """The gateway's task subsystem: stores, scheduler, and the run executor."""

    def __init__(
        self,
        config: Config | None = None,
        store: "TaskStore | None" = None,
        inquiry_store: "InquiryStore | None" = None,
        max_concurrent: int = 3,
        scheduler_interval: float = 30.0,
        config_factory: Callable[[], Config] | None = None,
        summary_factory: Callable[[Config], Agent] | None = None,
        activity: Activity | None = None,
        refresh_retry_s: float = 1.0,
        local_timed_tasks: bool = True,
        watch_retry_limit_s: float = 30.0,
        watch_retry_s: float = 0.1,
    ) -> None:
        self._watch_retry_s = watch_retry_s
        self._watch_retry_limit_s = watch_retry_limit_s
        self.local_timed_tasks = local_timed_tasks
        self._config = config or load_config()
        self._activity = activity or Activity()
        # A failed schedule read retries on its own, doubling from here up to 30 s.
        self._refresh_retry_s = refresh_retry_s
        self._refresh_delay = refresh_retry_s
        self._refresh_timer: asyncio.TimerHandle | None = None
        self._refresh_lock = asyncio.Lock()  # one read-and-publish at a time, in order
        self._closed = False  # a refresh that lands after close publishes nothing
        self._config_factory = config_factory or (lambda: self._config)
        # How the cheap-model distiller (run summaries, task auto-naming) is built.
        self._summary_factory = summary_factory or default_summarizer
        self._store = store
        self._inquiries = inquiry_store
        self._scheduler: "Scheduler | None" = None
        self._scheduler_lock: "SchedulerLock | None" = None
        self._scheduler_interval = scheduler_interval
        self._sem = asyncio.Semaphore(max_concurrent)
        self._jobs: dict[str, asyncio.Task] = {}  # run_id → executing job
        self._watch_retries: dict[str, asyncio.Task] = {}
        self._stopping: set[str] = set()  # run ids being user-stopped
        self._gateway: "Gateway | None" = None
        self._notify = None  # async (platform, chat_id, text) -> None
        self._outcome_handler = None  # async (task, text, *, failed, run_id) -> bool
        self._emit = None  # async (chat_id, event) -> None
        self._questions = None  # the question mirror: ask(...) / retract(...)
        if self._inquiries is not None:
            # InquiryStore only takes its change hook at construction (`on_change=`,
            # stored privately as `_on_change`) — there is no public setter. A store
            # injected here (as tests do) still needs wiring to our hook, so set the
            # private attribute directly.
            self._inquiries._on_change = self._on_inquiry

    # ---- wiring ----

    def set_gateway(self, gateway: "Gateway") -> None:
        self._gateway = gateway

    def set_notifier(self, notify) -> None:
        self._notify = notify

    def set_outcome_handler(self, handler) -> None:
        """Offer each run's outcome to ``handler`` first; True means it was delivered."""
        self._outcome_handler = handler

    def set_emitter(self, emitter) -> None:
        self._emit = emitter

    def set_question_mirror(self, questions) -> None:
        """Where a chat's questions go so an Attached Peer can answer them (ADR 0020)."""
        self._questions = questions

    @property
    def store(self) -> "TaskStore | None":
        return self._store

    @property
    def inquiries(self) -> "InquiryStore | None":
        return self._inquiries

    def _require_store(self) -> "TaskStore":
        """The task store, which exists once ``start()`` has run."""
        if self._store is None:
            raise RuntimeError("task service is not started")
        return self._store

    def _require_card_sources(self) -> "CardSources":
        if self._gateway is None:
            raise ValueError("Card sources are unavailable")
        return self._gateway.card_sources

    def _require_inquiries(self) -> "InquiryStore":
        """The inquiry store, which exists once ``start()`` has run."""
        if self._inquiries is None:
            raise RuntimeError("task service is not started")
        return self._inquiries

    @property
    def scheduler_running(self) -> bool:
        return self._scheduler is not None

    async def start(self, *, scheduler: bool = True) -> None:
        """Build the durable stores (cheap; no LLM). ``scheduler=False`` skips the
        poll loop; a cross-process lock enforces a single live scheduler anyway."""
        from assistant.hitl import InquiryStore
        from assistant.tasks import TaskStore

        d = self._config.data_dir
        d.mkdir(parents=True, exist_ok=True)
        if self._store is None:
            self._store = TaskStore(path=d / "tasks.db")
        if self._inquiries is None:
            self._inquiries = InquiryStore(path=d / "inquiries.db", on_change=self._on_inquiry)
        await self._migrate_workdirs()
        await self._migrate_origin_connections()
        await self._migrate_recall()
        if self.local_timed_tasks and scheduler and self._scheduler is None:
            from assistant.scheduler_lock import SchedulerLock
            from assistant.tasks import Scheduler

            lock = SchedulerLock(d / "scheduler.lock")
            if lock.acquire():
                self._scheduler_lock = lock
                self._scheduler = Scheduler(
                    self._require_store(), self._fire, interval=self._scheduler_interval
                )
        await self._deliver_or_retry("discovery", self._recover_watches)
        if self._scheduler:
            await self._scheduler.start()
        await self.refresh_scheduled()

    async def refresh_scheduled(self, *, final: bool = False) -> None:
        """Report this profile's unpaused tasks with a future slot as a scheduled hold.
        A read that fails leaves the hold unknown (sleep-blocking) and retries by itself.
        After close only a ``final`` read publishes: the runtime's last word once every
        turn that could still save a task has been cancelled."""
        async with self._refresh_lock:
            key = self._config.data_dir.name
            if not self.local_timed_tasks:
                self._activity.set_scheduled(key, 0, None)
                return
            if self._closed and not final:
                return
            try:
                # strict: a record that cannot be read must not turn into "not scheduled"
                tasks = await self._require_store().list_tasks(strict=True)
            except Exception as exc:
                log_suppressed("scheduled activity refresh", exc)
                if self._closed and not final:
                    return
                self._activity.set_scheduled_unknown(key)
                self._schedule_refresh_retry()
                return
            if self._closed and not final:
                return  # archived or stopped while reading: the close decided the hold
            slots = []
            for t in tasks:
                if t.paused or not t.next_run_at:
                    continue
                slot = parse_dt(t.next_run_at)
                if slot is None:
                    # A slot that cannot be read is not "no slot": stay unknown until repaired.
                    self._activity.set_scheduled_unknown(key)
                    self._schedule_refresh_retry()
                    return
                slots.append(slot)
            self._activity.set_scheduled(key, len(slots), iso_utc(min(slots)) if slots else None)
            self._refresh_delay = self._refresh_retry_s
            if self._refresh_timer is not None:
                self._refresh_timer.cancel()
                self._refresh_timer = None

    def _schedule_refresh_retry(self) -> None:
        if self._refresh_timer is not None or self._closed:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = self._refresh_delay
        self._refresh_delay = min(delay * 2, 30.0)

        def retry() -> None:
            self._refresh_timer = None
            asyncio.ensure_future(self.refresh_scheduled())

        self._refresh_timer = loop.call_later(delay, retry)

    async def _migrate_recall(self) -> None:
        """Pre-ADR-0027 tasks had an unconditional 3-run look-back; give the recurring
        ones ``_MIGRATED_RECALL`` so the upgrade changes nothing for them. Best-effort:
        a failure here costs look-back, never data."""
        try:
            await self._require_store().backfill_recall(_MIGRATED_RECALL)
        except Exception as exc:
            log_suppressed("task recall backfill", exc)

    async def _migrate_origin_connections(self) -> None:
        """A task queued before Connections existed points at a platform name; move it
        onto that platform's Connection so its outcome still reaches the chat."""
        try:
            # The resolved secret env, not an empty one: this may be the first read of
            # connections.json, and a store with no environment would migrate a
            # token-seeded install into nothing.
            store = ConnectionStore(self._config.paths, self._config.secret_env)
            await self._require_store().rekey_origin_channels(store.first_by_platform())
        except Exception as exc:
            log_suppressed("task origin connection migration", exc)

    async def _migrate_workdirs(self) -> None:
        """Legacy single-workdir tasks → task-scope Folder Grants (spec 2026-07-20).
        Best-effort and idempotent: strip_workdirs mutates records exactly once, so
        a grant hiccup on one task loses at most THAT one legacy attachment —
        never data, and never the rest of the batch."""
        from assistant.folders import READ, READ_WRITE, FolderStore

        try:
            moved = await self._require_store().strip_workdirs()
            if not moved:
                return
            folders = FolderStore(self._config.root_dir / "folders.json")
            profile = self._config.data_dir.name
            for task_id, wd, access in moved:
                mode = READ_WRITE if access == "read_write" else READ
                with contextlib.suppress(Exception):
                    folders.grant_path(wd, mode, profile, task_id=task_id)
        except Exception as exc:
            log_suppressed("task workdir migration", exc)

    async def refresh(self) -> None:
        """Refresh the configuration used by scheduled work and background summaries."""
        self._config = self._config_factory()

    async def close(self) -> None:
        if self._scheduler is not None:
            await self._scheduler.stop()
            self._scheduler = None
        if self._scheduler_lock is not None:
            self._scheduler_lock.release()
            self._scheduler_lock = None
        self._closed = True
        jobs = [*self._jobs.values(), *self._watch_retries.values()]
        for job in jobs:
            job.cancel()
        # Await them: a job's hold is released from its done callback, and the final
        # activity write after this close must not still show a run.
        await asyncio.gather(*jobs, return_exceptions=True)
        self._jobs.clear()
        if self._refresh_timer is not None:
            self._refresh_timer.cancel()
            self._refresh_timer = None
        # The scheduled hold outlives an ordinary close: the tasks stay armed on disk,
        # and a host reading the last file still needs the next wake. Archive clears it.

    async def _jobs_done(self) -> None:
        """Await all in-flight run jobs (tests + orderly shutdown)."""
        await asyncio.gather(*list(self._jobs.values()), return_exceptions=True)

    # ---- task CRUD ----

    def _validate_model(self, model: str | None) -> None:
        if not model:
            return
        from assistant.llm_configs import LlmConfigStore

        if LlmConfigStore(self._config.paths).get_config(model) is None:
            raise ValueError(
                f"unknown model configuration id {model!r} — pick one from the "
                "configured LLM configurations (or omit for the profile default)"
            )

    async def create_task(
        self,
        name: str,
        prompt: str,
        model: str | None = None,
        schedule: dict | None = None,
        origin_channel: str | None = None,
        origin_chat: str | None = None,
        description: str = "",
        recall_depth: int = RECALL_NONE,
        price_watch: PriceWatch | None = None,
        selected_revision: str | None = None,
    ) -> dict:
        """Create a task, naming it from the watch rule or the prompt when needed."""
        schedule = normalize_schedule(schedule)
        if not self.local_timed_tasks and schedule["kind"] != ScheduleKind.MANUAL:
            raise ValueError("Local timed tasks are disabled")
        self._validate_model(model)
        _validate_recall(recall_depth)
        name = (name or "").strip()
        description = (description or "").strip()
        bound_watch = None
        if price_watch is not None:
            if prompt or model or recall_depth:
                raise ValueError("A price watch cannot run a prompt, model or recall earlier runs")
            bound_watch = price_watch.bind(self._require_card_sources(), selected_revision)
            name = name or f"Watch {price_watch.label}"
        if not name:
            gen_name, gen_desc = await suggest_task_meta(
                self._config, prompt, agent_factory=self._summary_factory
            )
            name = gen_name
            description = description or gen_desc
        task = await self._require_store().create_task(
            name=name,
            prompt=prompt,
            model=model or None,
            schedule=schedule,
            origin_channel=origin_channel,
            origin_chat=origin_chat,
            description=description,
            recall_depth=recall_depth,
            price_watch=bound_watch,
        )
        await self.refresh_scheduled()
        return _task_row(task, None, 0, False, local_timed_tasks=self.local_timed_tasks)

    async def update_task(self, task_id: str, **patch) -> dict | None:
        if {"price_watch", "watch_revision"} & patch.keys():
            raise ValueError("Recreate the watch to change its rule")
        if "schedule" in patch:
            patch["schedule"] = normalize_schedule(patch["schedule"])
        store = self._require_store()
        async with store.control_task(task_id) as current:
            if current is None:
                return None
            self._validate_and_normalize_patch(current, patch)
            if current.price_watch:
                if patch.get("paused"):
                    await store.cancel_scheduled_checks(task_id)
                elif "schedule" in patch and current.next_run_at:
                    await store.cancel_scheduled_checks(task_id, slot=current.next_run_at)
            task = await store.update_task(task_id, **patch)
        await self.refresh_scheduled()
        return None if task is None else await self.get_task(task_id)

    def _validate_and_normalize_patch(self, current: Task, patch: dict) -> None:
        schedule = patch.get("schedule", current.schedule)
        if current.price_watch and patch.keys() - {
            "name",
            "description",
            "starred",
            "schedule",
            "paused",
        }:
            raise ValueError("A price watch cannot run a prompt, model or recall earlier runs")
        if not self.local_timed_tasks:
            if schedule["kind"] != ScheduleKind.MANUAL and (
                "schedule" in patch
                or (current.paused and patch.get("paused") is False)
                or patch.get("next_run_at")
            ):
                raise ValueError("Local timed tasks are disabled")
        if "model" in patch:
            self._validate_model(patch["model"])
        if "recall_depth" in patch:
            _validate_recall(patch["recall_depth"])
        if "name" in patch:
            patch["name"] = (patch["name"] or "").strip()
        if "description" in patch:
            patch["description"] = (patch["description"] or "").strip()

    async def delete_task(self, task_id: str) -> bool:
        """Delete a task, all its runs, and each run's chat stream. Stops any
        in-flight run first. Irreversible; the GUI gates it behind a confirm."""
        store = self._require_store()
        async with store.control_task(task_id) as task:
            if task is None:
                return False
            for run_id in await store.owned_run_ids(task):
                if task.price_watch:
                    if job := self._jobs.get(run_id):
                        job.cancel()
                    async with store.watch_delivery_lock(task_id):
                        await store.delete_run(run_id)
                else:
                    await self.stop_run(run_id)
                    await store.delete_run(run_id)
                if self._gateway is not None:
                    with contextlib.suppress(Exception):
                        await self._gateway.delete_chat(f"task-run:{run_id}")
            await store.delete_task(task_id)
        if self._gateway is not None:
            # Best-effort: a stub gateway in unit tests may have no `.permissions`
            # at all, and a real deleted task's grants are gone either way once the
            # task itself no longer exists.
            with contextlib.suppress(Exception):
                if (permissions := self._gateway.permissions) is not None:
                    permissions.drop_task(task_id)
            with contextlib.suppress(Exception):
                if (folders := self._gateway.folders) is not None:
                    folders.drop_task(task_id)
        await self.refresh_scheduled()
        return True

    async def _run_history(self, task_id: str | None = None) -> list[Run]:
        """Label only the first observation, never its replacement after trimming."""
        runs = await self._require_store().list_runs(task_id)
        first: dict[str, Run] = {}
        for run in runs:
            if run.price_sample is None:
                continue
            run.summary = run.summary.removeprefix("Baseline: ")
            if run.observation_order < first.setdefault(run.task_id, run).observation_order:
                first[run.task_id] = run
        for run in first.values():
            if not run.replaces_sample:
                run.summary = "Baseline: " + run.summary
        # Order settlements by commit. Unsequenced checks use their original start order.
        newest: dict[str, str] = {}
        for run in runs:
            if run.settlement_number:
                newest.setdefault(run.task_id, run.started_at)
        runs.sort(
            key=lambda r: (
                r.task_id in newest
                and r.status == RunStatus.RUNNING
                and (r.id in self._jobs or r.started_at >= newest[r.task_id]),
                r.task_id in newest
                and not r.settlement_number
                and r.status == RunStatus.FAILED
                and r.started_at >= newest[r.task_id],
                r.settlement_number,
            ),
            reverse=True,
        )
        return runs

    async def list_tasks(self) -> list[dict]:
        """Task rows for the drawer: needs-input first, then newest."""
        tasks = await self._require_store().list_tasks()
        by_id = {t.id: t for t in tasks}
        latest: dict[str, Run] = {}
        unread: dict[str, int] = {}
        needs: set[str] = set()
        for r in await self._run_history():  # newest first
            latest.setdefault(r.task_id, r)
            if r.task_id in by_id and r.unread_for(by_id[r.task_id]):
                unread[r.task_id] = unread.get(r.task_id, 0) + 1
            if r.status == RunStatus.NEEDS_INPUT:
                needs.add(r.task_id)
        out = [
            _task_row(
                t,
                latest.get(t.id),
                unread.get(t.id, 0),
                t.id in needs,
                local_timed_tasks=self.local_timed_tasks,
            )
            for t in tasks
        ]
        out.sort(key=lambda v: 0 if v["needs_input"] else 1)  # stable; list is newest-first
        return out

    async def get_task(self, task_id: str) -> dict | None:
        t = await self._require_store().get_task(task_id)
        if t is None:
            return None
        runs = await self._run_history(task_id)
        unread = sum(r.unread_for(t) for r in runs)
        needs = any(r.status == RunStatus.NEEDS_INPUT for r in runs)
        row = _task_row(
            t, runs[0] if runs else None, unread, needs, local_timed_tasks=self.local_timed_tasks
        )
        row["runs"] = [_run_view(r) for r in runs]
        return row

    async def get_run(self, run_id: str) -> dict | None:
        r = await self._require_store().get_run(run_id)
        if r is None:
            return None
        if r.price_sample is not None:
            history = await self._run_history(r.task_id)
            r = next((run for run in history if run.id == run_id), r)
        t = await self._require_store().get_task(r.task_id)
        view = _run_view(r)
        view["task_name"] = t.name if t else ""
        return view

    async def _recover_watches(self) -> None:
        """Repair event logs. Only the scheduler owner resumes interrupted, consumed slots."""
        store = self._require_store()
        await store.index_watch_runs()
        for task in await store.list_tasks():
            if not task.price_watch:
                continue
            runs = await store.list_runs(task.id)
            await self._drain_watch(runs, task.price_watch)
            if self.scheduler_running and not task.paused:
                for run in runs:
                    if (
                        run.scheduled_for
                        and run.scheduled_for != task.next_run_at
                        and run.accepts_watch_result
                        and run.id not in self._jobs
                    ):
                        self._launch(task, run, self._activity.acquire("run"))

    async def _drain_watch(self, runs: list[Run], watch: BoundPriceWatch) -> None:
        """Resume pending deliveries on any Gateway; verify completed logs only at startup."""
        for run in runs:
            if run.watch_event and run.valid_watch_outcome(watch.rule):
                await self._deliver_or_retry(run.id, partial(self._publish_crossing, run))

    async def _deliver_or_retry(self, key: str, operation: Callable[[], Awaitable[None]]) -> None:
        """Keep at most one background retry for discovery or a particular crossing."""
        if key in self._watch_retries:
            return
        try:
            await operation()
        except (sqlite3.Error, OSError) as exc:
            log_suppressed("watch delivery pending", exc, key=key)
            if not self._closed and key not in self._watch_retries:
                retry = asyncio.create_task(self._watch_io(operation))
                self._watch_retries[key] = retry
                retry.add_done_callback(lambda _: self._watch_retries.pop(key, None))

    async def _watch_io[T](self, operation: Callable[[], Awaitable[T]]) -> T:
        """Retry storage only, never the quote request or a live observer."""
        delay = self._watch_retry_s
        while True:
            try:
                return await operation()
            except (sqlite3.Error, OSError) as exc:
                log_suppressed("watch storage retry", exc)
                await asyncio.sleep(delay)
                delay = min(self._watch_retry_limit_s, delay * 2)

    async def _publish_crossing(self, crossing: Run) -> None:
        """Only the Gateway completing the Run sends a live event."""
        if self._gateway is None or not self._gateway.has_event_log:
            return
        store = self._require_store()
        async with store.watch_delivery_lock(crossing.task_id):
            run = await store.get_run(crossing.id)
            if run is None or run.watch_event is None:
                return
            try:
                await self._gateway.persist_watch_event(
                    run.watch_event, pending=run.pending_crossing
                )
            except WatchLogConflict as exc:
                log_suppressed("watch event conflict", exc, run_id=crossing.id)
                if run.pending_crossing:
                    run.delivery_error = str(exc)
                    await store.save_run(run)
                return
            if not run.pending_crossing:
                return
            await store.set_run_status(run.id, RunStatus.COMPLETED, delivery_error=None)
        try:
            await self._gateway.announce_watch_event(run.watch_event)
        except Exception as exc:
            log_suppressed("live watch event", exc, run_id=run.id)

    async def mark_run_seen(self, run_id: str) -> bool:
        """Stamp seen_at once the run is terminal (a live peek is not 'seen' —
        the unread dot must still fire when it finishes). Idempotent."""
        r = await self._require_store().get_run(run_id)
        if r is None:
            return False
        if r.status in RunStatus.TERMINAL and r.seen_at is None:
            r.seen_at = datetime.now().astimezone().isoformat()
            await self._require_store().save_run(r)
        return True

    async def mark_task_runs_seen(self, task_id: str) -> int:
        """Stamp every finished-and-unread run of one task; returns how many changed.

        Same rule as ``mark_run_seen``, applied in bulk: a run still in flight is left
        alone so its unread indicator fires when it finishes.
        """
        stamped = 0
        for r in await self._require_store().list_runs(task_id):
            if r.status in RunStatus.TERMINAL and r.seen_at is None:
                r.seen_at = datetime.now().astimezone().isoformat()
                await self._require_store().save_run(r)
                stamped += 1
        return stamped

    # ---- execution ----

    async def _fire(self, task_id: str, slot: str) -> None:
        """Claim only the slot observed by this scheduler scan."""
        if self.local_timed_tasks:
            await self._start_run(task_id, "schedule", slot)

    async def _advance_slot(self, t: Task) -> None:
        once = t.schedule.get("kind") == ScheduleKind.ONCE
        # Advance beyond both the scanned slot and any occurrences missed during downtime.
        now = datetime.now().astimezone()
        slot = parse_dt(t.next_run_at)
        base = slot if slot is not None and slot > now else now
        # Re-arm BEFORE running, so a slow run can never double-fire this slot.
        rearm: dict = {"next_run_at": compute_next_run(t.schedule, base, after_fire=True)}
        if once:
            rearm["schedule"] = manual_schedule()  # exhausted → back to on-demand
        await self._require_store().update_task(t.id, **rearm)
        await self.refresh_scheduled()

    async def start_run(self, task_id: str, trigger: RunTrigger = "manual") -> Run | None:
        """Start a Run without moving its scheduled slot."""
        if not self.local_timed_tasks and trigger != "manual":
            raise ValueError("Local timed tasks are disabled")
        return await self._start_run(task_id, trigger, None)

    async def _start_run(self, task_id: str, trigger: RunTrigger, slot: str | None) -> Run | None:
        """Hold activity through reservation, re-arm and execution without an idle gap."""
        store = self._require_store()
        release = self._activity.acquire("run")
        try:
            async with store.control_task(task_id) as task:
                if (
                    not task
                    or (task.paused and trigger != "manual")
                    or (slot is not None and task.next_run_at != slot)
                ):
                    release()
                    return None
                if slot and task.schedule["kind"] == ScheduleKind.ONCE:
                    trigger = "once"
                if task.price_watch:
                    run = await store.create_run(task.id, trigger, watch=True, scheduled_for=slot)
                    if slot:
                        await self._advance_slot(task)
                else:
                    if slot:
                        await self._advance_slot(task)
                        task = await store.get_task(task_id)
                        if not task:
                            release()
                            return None
                    run = await store.create_run(task.id, trigger)
                if run.id in self._jobs:
                    release()
                else:
                    self._launch(task, run, release)
                return run
        except BaseException:
            release()
            raise

    def _launch(self, task: Task, run: Run, release: Callable[[], None]) -> None:
        job = asyncio.create_task(self._execute(run, task))
        self._jobs[run.id] = job
        run_id = run.id  # bound here, not as a lambda default, so the closure is typed
        job.add_done_callback(lambda _j: self._jobs.pop(run_id, None))
        job.add_done_callback(lambda _j: release())

    async def _execute(self, run: Run, task: Task) -> None:
        try:
            if task.price_watch is not None:
                async with self._require_store().watch_lock(task.id):
                    pending = await self._check_watch(run, task.price_watch)
                if pending:
                    await self._drain_watch(pending, task.price_watch)
            else:
                async with self._sem:
                    await self._turn(run.id)
        except asyncio.CancelledError:
            # Killed while queued or checking a source (stop/delete/shutdown).
            if task.price_watch is not None:
                await self._require_store().settle_watch(run, "cancelled")
            else:
                await self._finish(run.id, RunStatus.CANCELLED)
            raise

    async def _check_watch(self, run: Run, watch: BoundPriceWatch) -> list[Run] | None:
        """Record a fresh price or a visible failure without starting a Turn."""
        store = self._require_store()
        async with self._sem:
            current = await self._watch_io(partial(store.get_run, run.id))
            if current is None or not current.accepts_watch_result:
                return None
            try:
                if self._gateway is None or not self._gateway.has_event_log:
                    raise ValueError("Price Watches require a durable event log")
                sample = await watch.check(self._require_card_sources())
                result: WatchObservation | WatchFailure = WatchObservation(watch.rule, sample)
            except Exception as exc:
                result = WatchFailure(_failure_text(exc))
        return await self._watch_io(partial(store.settle_watch, run, result))

    async def _turn(self, run_id: str) -> None:
        self._config = self._config_factory()
        from assistant.hitl import DurableAsker

        run = await self._require_store().get_run(run_id)
        if run is None or run.status in RunStatus.TERMINAL:
            return
        task = await self._require_store().get_task(run.task_id)
        if task is None:
            await self._finish(run_id, RunStatus.FAILED, error="task deleted")
            return
        gateway = self._gateway
        if gateway is None:
            await self._finish(run_id, RunStatus.FAILED, error="task service has no gateway")
            return
        asker = DurableAsker(
            NullAsker(),
            self._require_inquiries(),
            task_id=run_id,  # inquiry.task_id carries the RUN id (run-…)
            channel=task.origin_channel or "web",
            chat=run.stream_id,
        )
        prior = await self._require_store().recent_runs(task.id, n=task.recall_depth, before=run_id)
        folder_lines: list[str] = []
        with contextlib.suppress(Exception):
            folder_lines = _task_folder_lines(gateway.folders, self._config.data_dir.name, task.id)
        try:
            reply = await gateway.send_message(
                task.prompt,
                chat_id=run.stream_id,
                asker=asker,
                surface=_run_surface(task, prior, folder_lines),
                llm_config_id=task.model,
                task_id=task.id,
            )
        except asyncio.CancelledError:
            await self._finish(run_id, RunStatus.CANCELLED)
            raise
        except Exception as exc:
            # A failure is information too: a tool that hung past the watchdog, a
            # model call that timed out, a tool that raised. The origin hears it the
            # way it would hear the result, so the owner is not left waiting.
            await self._finish(run_id, RunStatus.FAILED, error=str(exc))
            await self._deliver(task, run_id, _failure_text(exc), failed=True)
            return
        if run_id in self._stopping:  # user Stop → the turn returned "" via TurnCancelled
            await self._finish(run_id, RunStatus.CANCELLED)
            return
        # The summary is distilled from this profile's config — never `task.model`, never
        # the Chat override on the run's thread (ADR 0025).
        summary = await summarize_run(
            self._config, task.prompt, reply, agent_factory=self._summary_factory
        )
        await self._finish(run_id, RunStatus.COMPLETED, summary=summary)
        outcome = summary or (reply or "").strip()[:400]
        if task.origin_channel == CHAT_ORIGIN:
            # The chat's own agent passes the result on, so it gets the run's reply
            # in full, not the distilled line a channel push gets.
            outcome = (reply or "").strip() or outcome
        await self._deliver(task, run_id, outcome)

    async def _finish(self, run_id: str, status: str, **fields) -> None:
        self._stopping.discard(run_id)
        await self._require_store().set_run_status(run_id, status, **fields)
        # A run cancelled while parked on DurableAsker.ask (stop/delete/shutdown)
        # never reaches its own expire() — CancelledError propagates straight past
        # it — so release any inquiry it still owns here, or it strands the
        # "Needs your input" strip forever. Best-effort: a terminal run must settle
        # even if the inquiry store hiccups.
        if self._inquiries is not None:
            try:
                await self._require_inquiries().cancel_for_task(run_id)
            except Exception as exc:
                log_suppressed("pending inquiry release on run finish", exc, run_id=run_id)

    async def stop_run(self, run_id: str) -> bool:
        """Stop a live run: cancel its turn (keeps what it already produced on the
        stream). A run still queued on the semaphore is cancelled directly."""
        run = await self._require_store().get_run(run_id)
        if run is None or run.status in RunStatus.TERMINAL:
            return False
        task = await self._require_store().get_task(run.task_id)
        if task and task.price_watch:
            settled = await self._require_store().settle_watch(run, "cancelled")
            if settled is None:
                return False
            if job := self._jobs.get(run_id):
                job.cancel()
            return True
        self._stopping.add(run_id)
        stopped_turn = False
        if self._gateway is not None:
            stopped_turn = await self._gateway.cancel_turn(run.stream_id, reason="Stopped")
        if not stopped_turn:
            job = self._jobs.get(run_id)
            if job is not None:
                job.cancel()
            else:  # nothing in flight at all (e.g. orphaned needs_input) — settle
                await self._finish(run_id, RunStatus.CANCELLED)
        return True

    async def cancel_all(self, reason: str = "cancelled") -> int:
        """Stop every non-terminal run (profile archive path)."""
        n = 0
        for r in await self._require_store().list_runs():
            if r.status not in RunStatus.TERMINAL:
                await self.stop_run(r.id)
                n += 1
        return n

    async def _deliver(self, task: Task, run_id: str, text: str, *, failed: bool = False) -> None:
        """Push a run's outcome — its result, or why it did not finish — back through
        the Connection the task came from; ``origin_channel`` is that Connection's id."""
        if self._outcome_handler is not None and text:
            try:
                if await self._outcome_handler(task, text, failed=failed, run_id=run_id):
                    return
            except Exception as exc:
                await self._delivery_failed("run outcome handler", task, run_id, exc)
                return
        if self._notify is None or not task.origin_channel or not task.origin_chat or not text:
            return
        if task.origin_channel == CHAT_ORIGIN:
            # Into the chat it came from, as a turn of that chat's agent: say what
            # this is and what to do with it — the run's agent could not reach the
            # owner, whatever it believed, and this reply is what the owner sees.
            message = chat_outcome_message(task.name, text, failed=failed)
        else:
            message = f"{'❌' if failed else '✅'} {task.name}: {text}"
        try:
            await self._notify(task.origin_channel, task.origin_chat, message)
        except Exception as exc:
            await self._delivery_failed("run outcome channel delivery", task, run_id, exc)

    async def _delivery_failed(self, what: str, task: Task, run_id: str, exc: Exception) -> None:
        """Log an undelivered outcome and record why on its run."""
        log_suppressed(what, exc, task_id=task.id)
        run = await self._require_store().get_run(run_id)
        if run is not None:
            run.delivery_error = _failure_text(exc)
            await self._require_store().save_run(run)

    # ---- durable inquiries (HITL) ----

    async def _on_inquiry(self, inquiry, kind) -> None:
        """InquiryStore change hook: surface the event on its stream AND flip the
        owning run between running ↔ needs_input."""
        await self._emit_inquiry(inquiry, kind)
        await self._mirror_inquiry(inquiry, kind)
        rid = inquiry.task_id or ""
        if not rid.startswith("run-") or self._store is None:
            return
        run = await self._require_store().get_run(rid)
        if run is None or run.status in RunStatus.TERMINAL:
            return
        from assistant.hitl.inquiry import InquiryStatus

        if kind == "raised" and run.status == RunStatus.RUNNING:
            await self._require_store().set_run_status(rid, RunStatus.NEEDS_INPUT)
        elif kind in InquiryStatus.TERMINAL and run.status == RunStatus.NEEDS_INPUT:
            await self._require_store().set_run_status(rid, RunStatus.RUNNING)

    async def _mirror_inquiry(self, inquiry, kind) -> None:
        """Durable HITL lifecycle → the Attached Peer: a raised question is shown there
        with its options, and any resolution takes it back."""
        if self._questions is None or not inquiry.chat:
            return
        try:
            if kind == "raised":
                await self._questions.ask(
                    inquiry.chat, inquiry.id, inquiry.text, tuple(inquiry.options or ())
                )
            else:
                await self._questions.retract(inquiry.chat, inquiry.id)
        except Exception as exc:
            log_suppressed("question mirror", exc, inquiry_id=inquiry.id, kind=kind)

    async def _emit_inquiry(self, inquiry, kind) -> None:
        """Durable HITL lifecycle → InquiryRaised/InquiryAnswered on its stream."""
        if self._emit is None:
            return
        from assistant.events import InquiryAnswered, InquiryRaised
        from assistant.hitl.inquiry import InquiryStatus

        sid = inquiry.chat
        if not sid:
            return
        try:
            if kind == "raised":
                await self._emit(
                    sid,
                    InquiryRaised(
                        inquiry.id,
                        task_id=inquiry.task_id or "",
                        question=inquiry.text,
                        detail=getattr(inquiry, "detail", "") or "",
                        options=list(inquiry.options or []),
                        kind=inquiry.kind,
                        expires_at=inquiry.expires_at,
                    ),
                )
            elif kind in InquiryStatus.TERMINAL:
                await self._emit(
                    sid,
                    InquiryAnswered(
                        inquiry.id, answer=getattr(inquiry, "answer", "") or "", status=kind
                    ),
                )
        except Exception as exc:
            log_suppressed("inquiry event emit", exc, inquiry_id=inquiry.id, kind=kind)

    async def pending_inquiries(self, task_id: str | None = None) -> list[dict]:
        items = await self._require_inquiries().list_pending(task_id)
        out = []
        for i in items:
            v: dict[str, Any] = {
                "id": i.id,
                "task_id": i.task_id or "",
                "chat": i.chat or (f"task:{i.task_id}" if i.task_id else ""),
                "kind": i.kind,
                "text": i.text,
                "detail": i.detail or "",
                "options": i.options,
                "created_at": i.created_at,
            }
            # resolve the run → its task, so the strip can label + link the source
            rid = i.task_id or ""
            if rid.startswith("run-"):
                run = await self._require_store().get_run(rid)
                task = await self._require_store().get_task(run.task_id) if run else None
                v["root_id"] = task.id if task else None
                v["task_title"] = task.name if task else ""
                v["run_id"] = rid
            else:
                v["root_id"], v["task_title"], v["run_id"] = None, "", None
            out.append(v)
        return out

    async def answer_inquiry(self, inquiry_id: str, answer: str) -> bool:
        return (await self._require_inquiries().answer(inquiry_id, answer)) is not None
