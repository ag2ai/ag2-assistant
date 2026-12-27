"""Persistent task store — Task and Run JSON docs in a SQLite knowledge store.

Two doc kinds in one ``tasks.db``: ``/tasks/{task_id}.json`` (standing config)
and ``/runs/{run_id}.json`` (one execution's metadata). A run's transcript is
NOT here — it lives on the run's chat stream (``task-run:{run_id}``, chats.db).
"""

import asyncio
import errno
import json
import logging
import sqlite3
import sys
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from assistant.card_sources.watch import BoundPriceWatch
from assistant.storage import CommittedSqliteStore, new_id, now_iso
from assistant.storage import SerialStore as _SerialStore
from assistant.tasks.model import (
    RECALL_ALL,
    RECALL_NONE,
    Run,
    RunStatus,
    RunTrigger,
    ScheduleKind,
    Task,
    WatchResult,
    manual_schedule,
)
from assistant.tasks.scheduling import compute_next_run

if sys.platform == "win32":  # pragma: no cover
    import msvcrt
else:
    import fcntl


@asynccontextmanager
async def _file_lock(path: Path, poll_s: float):
    """Wait for a cross-Gateway lock without blocking the loop. Close releases the lock."""
    with path.open("a+b") as handle:
        while True:
            try:
                if sys.platform == "win32":  # pragma: no cover
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                await asyncio.sleep(poll_s)
        yield


_TASKS = "/tasks/"
_RUNS = "/runs/"
_WATCH_RUNS = "/watch-runs/"
logger = logging.getLogger("ag2assistant.tasks")


class TaskStoreCorruptionError(RuntimeError):
    """Raised when an existing record cannot be decoded."""

    def __init__(self, doc_id: str, path: str, reason: BaseException) -> None:
        self.doc_id = doc_id
        self.path = path
        self.reason = reason
        super().__init__(f"Record {doc_id!r} at {path} is corrupt: {reason}")


def _key_owner(entry: str) -> str | None:
    if entry.startswith("run-task-"):
        return entry.removeprefix("run-").rsplit("-", 1)[0]
    return None


def _now_dt() -> datetime:
    return datetime.now().astimezone()


class TaskStore:
    """CRUD over persisted Task + Run records."""

    def __init__(self, path: Path | None = None, store=None, *, lock_poll_s: float = 0.05) -> None:
        self._lock_poll_s = lock_poll_s
        self._legacy_owners: dict[str, str] = {}
        self._unadopted: set[str] = set()
        self._directory = Path(path).parent if path is not None else None
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        if store is not None:
            self._store = store
        else:
            if path is None:
                raise ValueError("TaskStore needs an explicit `path` (or a `store`)")
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            self._store = _SerialStore(CommittedSqliteStore(path))

    # ---- tasks ----

    async def create_task(
        self,
        name: str,
        prompt: str = "",
        model: str | None = None,
        schedule: dict | None = None,
        origin_channel: str | None = None,
        origin_chat: str | None = None,
        description: str = "",
        recall_depth: int = 0,
        price_watch: BoundPriceWatch | None = None,
    ) -> Task:
        sched = schedule or manual_schedule()
        task = Task(
            id=new_id("task"),
            name=name,
            prompt=prompt,
            model=model,
            schedule=sched,
            origin_channel=origin_channel,
            origin_chat=origin_chat,
            description=description,
            recall_depth=recall_depth,
            price_watch=price_watch,
            next_run_at=compute_next_run(sched, _now_dt()),
            created_at=now_iso(),
            updated_at=now_iso(),
        )
        if price_watch is not None:
            await self._store.write(f"{_WATCH_RUNS}{task.id}/ready", "")
        await self.save_task(task)
        return task

    async def save_task(self, task: Task) -> None:
        await self._store.write(f"{_TASKS}{task.id}.json", json.dumps(task.to_dict()))

    async def get_task(self, task_id: str) -> Task | None:
        return await self._read(f"{_TASKS}{task_id}.json", Task, task_id)

    async def delete_task(self, task_id: str) -> None:
        await self._store.delete(f"{_TASKS}{task_id}.json")
        await self._store.delete(f"{_WATCH_RUNS}{task_id}/")

    async def list_tasks(self, *, strict: bool = False) -> list[Task]:
        """Every task, newest first. A record that cannot be read or decoded is skipped,
        or with ``strict`` raises, for a caller that must not treat a partial list as whole."""
        tasks = await self._read_all(_TASKS, Task, strict=strict)
        tasks.sort(key=lambda t: t.created_at, reverse=True)
        return tasks

    async def strip_workdirs(self) -> list[tuple[str, str, str]]:
        """One-time migration (2026-07-20 task-folders): pop the legacy
        workdir/workdir_access keys off every persisted task record and return
        ``(task_id, workdir, access)`` for each task that had a folder attached.
        Idempotent — a second call finds nothing to strip."""
        moved: list[tuple[str, str, str]] = []
        for entry in await self._store.list(_TASKS):
            if not entry.endswith(".json"):
                continue
            path = _TASKS + entry
            try:
                data = await self._read_json(path)
            except Exception:
                continue  # corrupt records are _read_all's problem, not the migration's
            if data is None:
                continue
            if "workdir" not in data and "workdir_access" not in data:
                continue
            wd = data.pop("workdir", None)
            access = data.pop("workdir_access", None)
            await self._store.write(path, json.dumps(data))
            task_id = data.get("id", "")
            # id-less record → no valid task to attach a grant to; skip it rather
            # than mint a PROFILE-scope grant (privilege widening) with task_id="".
            if wd and task_id:
                moved.append((task_id, wd, access or "read"))
        return moved

    async def backfill_recall(self, cron_depth: int) -> int:
        """One-time migration (ADR 0027): stamp ``recall_depth`` onto records written
        before the field existed, giving recurring tasks ``cron_depth`` so the
        look-back they had until now survives the upgrade. Returns how many records
        moved.

        Idempotent through the key's absence — a record written since carries the key
        already, so a user who later chooses 0 is never overwritten.
        """
        moved = 0
        for entry in await self._store.list(_TASKS):
            if not entry.endswith(".json"):
                continue
            path = _TASKS + entry
            try:
                data = await self._read_json(path)
            except Exception:
                continue  # corrupt records are _read_all's problem, not the migration's
            if data is None:
                continue
            if "recall_depth" in data:
                continue
            cron = (data.get("schedule") or {}).get("kind") == ScheduleKind.CRON
            data["recall_depth"] = cron_depth if cron else RECALL_NONE
            await self._store.write(path, json.dumps(data))
            moved += 1
        return moved

    async def rekey_origin_channels(self, by_platform: dict[str, str]) -> int:
        """Rewrite every ``origin_channel`` still holding a platform name to that
        platform's Connection id, and return how many records moved. Idempotent."""
        moved = 0
        for entry in await self._store.list(_TASKS):
            if not entry.endswith(".json"):
                continue
            path = _TASKS + entry
            try:
                data = await self._read_json(path)
            except Exception:
                continue  # corrupt records are _read_all's problem, not the migration's
            if data is None:
                continue
            cid = by_platform.get(data.get("origin_channel") or "")
            if cid is None:
                continue
            data["origin_channel"] = cid
            await self._store.write(path, json.dumps(data))
            moved += 1
        return moved

    async def update_task(self, task_id: str, **fields) -> Task | None:
        """Patch task fields. ``id``/``created_at`` are protected; ``updated_at``
        bumps on every write. ``next_run_at`` re-derives from the schedule when
        schedule/paused change — unless the caller pins it explicitly (the
        scheduler's re-arm passes it directly)."""
        task = await self.get_task(task_id)
        if task is None:
            return None
        slot = task.next_run_at
        self._apply_fields(task, fields)
        if (
            task.price_watch
            and "next_run_at" not in fields
            and (fields.get("paused") or ("schedule" in fields and slot))
        ):
            await self._save_and_cancel(task, None if task.paused else slot)
        else:
            await self.save_task(task)
        return task

    @staticmethod
    def _apply_fields(task: Task, fields: dict) -> None:
        protected = {"id", "created_at"}
        for k, v in fields.items():
            if k in protected or k not in Task.__dataclass_fields__:
                continue
            setattr(task, k, v)
        if "next_run_at" not in fields and ("schedule" in fields or "paused" in fields):
            task.next_run_at = None if task.paused else compute_next_run(task.schedule, _now_dt())
        task.updated_at = now_iso()

    # ---- runs ----

    async def index_watch_runs(self) -> None:
        """Restore missing ownership links. Only unadopted Watches depend on unknown owners."""
        watches = {t.id for t in await self.list_tasks() if t.price_watch}
        if not watches:
            return
        indexed: dict[str, set[str]] = {}
        pending = set()
        for task_id in watches:
            entries = await self._store.list(f"{_WATCH_RUNS}{task_id}/")
            for entry in entries:
                if entry.endswith(".json"):
                    indexed.setdefault(entry, set()).add(task_id)
            if "ready" not in entries:
                pending.add(task_id)
        complete = True
        for entry in await self._store.list(_RUNS):
            if not entry.endswith(".json"):
                continue
            links = indexed.get(entry, set())
            owner = _key_owner(entry)
            if owner is None:
                try:
                    record = await self._read_json(_RUNS + entry)
                    owner = record["task_id"]
                    if not isinstance(owner, str) or not owner:
                        raise ValueError("Missing Run owner")
                except KeyError, TypeError, ValueError:
                    if len(links) != 1:
                        logger.exception("Cannot assign legacy Run %s to a Task", entry)
                        complete = False
                        continue
                    owner = next(iter(links))
                if links or owner in watches:
                    self._legacy_owners[entry] = owner
            if owner in watches and owner not in links:
                async with self.watch_commit_lock(owner):
                    if await self._store.exists(_RUNS + entry):
                        await self._index_run(owner, entry)
            for stale in links - {owner}:
                await self._store.delete(f"{_WATCH_RUNS}{stale}/{entry}")
        if complete:
            for task_id in pending:
                await self._store.write(f"{_WATCH_RUNS}{task_id}/ready", "")
        else:
            self._unadopted = pending

    async def _index_run(self, owner: str, entry: str) -> None:
        try:
            await self._store.write(f"{_WATCH_RUNS}{owner}/{entry}", "")
        except sqlite3.Error, OSError:
            if _key_owner(entry) != owner:
                raise
            logger.exception("Indexing deferred for self-identifying Run %s", entry)

    async def create_run(
        self,
        task_id: str,
        trigger: RunTrigger = "manual",
        *,
        watch: bool = False,
        scheduled_for: str | None = None,
    ) -> Run:
        if scheduled_for:
            for run in await self.list_runs(task_id):
                if run.scheduled_for == scheduled_for and run.accepts_watch_result:
                    return run  # the previous launch stopped before re-arming
        run_id = new_id(f"run-{task_id}" if watch else "run")
        run = Run(
            id=run_id,
            task_id=task_id,
            trigger=trigger,
            started_at=now_iso(),
            scheduled_for=scheduled_for,
        )
        await self.save_run(run)
        if watch:
            await self._index_run(task_id, f"{run.id}.json")
        return run

    async def save_run(self, run: Run) -> None:
        await self._store.write(f"{_RUNS}{run.id}.json", json.dumps(run.to_dict()))

    def _check_run_identity(self, entry: str, data: dict) -> None:
        owner = _key_owner(entry) or self._legacy_owners.get(entry)
        if entry != f"{data['id']}.json" or (owner and data["task_id"] != owner):
            raise ValueError("Run identity does not match its stored owner")

    async def get_run(self, run_id: str) -> Run | None:
        return await self._read(f"{_RUNS}{run_id}.json", Run, run_id)

    async def _watch_entries(self, task_id: str) -> set[str]:
        """Union the durable index with ownership encoded in Run keys, not quote data."""
        entries = {
            e
            for e in await self._store.list(f"{_WATCH_RUNS}{task_id}/")
            if (_key_owner(e) or self._legacy_owners.get(e)) in {None, task_id}
        }
        entries.update(e for e in await self._store.list(_RUNS) if e.startswith(f"run-{task_id}-"))
        entries.update(e for e, owner in self._legacy_owners.items() if owner == task_id)
        return entries

    async def owned_run_ids(self, task: Task) -> set[str]:
        """Include indexed Watch Runs whose record is no longer readable."""
        if not task.price_watch:
            return {r.id for r in await self.list_runs(task.id)}
        entries = await self._watch_entries(task.id)
        owned = set()
        for entry in entries:
            if not entry.endswith(".json"):
                continue
            owner = _key_owner(entry)
            if owner is None:
                try:
                    owner = (await self._read_json(_RUNS + entry))["task_id"]
                except KeyError, TypeError, ValueError:
                    owner = self._legacy_owners.get(entry)
            if owner == task.id:
                owned.add(entry.removesuffix(".json"))
        return owned

    async def delete_run(self, run_id: str) -> None:
        await self._store.delete(f"{_RUNS}{run_id}.json")

    async def list_runs(self, task_id: str | None = None) -> list[Run]:
        runs = await self._read_all(_RUNS, Run, task_id=task_id)
        runs.sort(key=lambda r: r.started_at, reverse=True)
        return runs

    @asynccontextmanager
    async def _lock(self, name: str):
        async with self._locks.setdefault(name, asyncio.Lock()):
            if self._directory is None:
                yield
            else:
                async with _file_lock(self._directory / name, self._lock_poll_s):
                    yield

    def watch_lock(self, task_id: str):
        """Serialize quote acquisition through settlement for a single Watch."""
        return self._lock(f"watch-{task_id}.lock")

    def watch_delivery_lock(self, task_id: str):
        """Serialize publication, repair and removal of a Watch's event logs."""
        return self._lock(f"watch-{task_id}-delivery.lock")

    def watch_commit_lock(self, task_id: str):
        """Serialize short configuration, launch and settlement writes, never quote requests."""
        return self._lock(f"watch-{task_id}-commit.lock")

    @asynccontextmanager
    async def control_task(self, task_id: str):
        """Read the current Task under its Watch commit lock, if applicable."""
        task = await self.get_task(task_id)
        if task and task.price_watch:
            async with self.watch_commit_lock(task.id):
                yield await self.get_task(task_id)
        else:
            yield task

    async def _watch_history(self, task_id: str) -> list[Run] | None:
        try:
            return await self._read_all(_RUNS, Run, task_id=task_id, strict=True)
        except TaskStoreCorruptionError:
            return None

    async def _save_and_cancel(self, task: Task, slot: str | None) -> None:
        """Commit the Task and its discarded reservation (all automatic checks on pause)."""
        history = await self._watch_history(task.id)
        runs = history if history is not None else await self.list_runs(task.id)
        cancelled = [
            run
            for run in runs
            if run.trigger != "manual"
            and run.accepts_watch_result
            and (slot is None or run.scheduled_for == slot)
        ]
        if not cancelled:
            await self.save_task(task)
            return
        cancelled.sort(key=lambda run: (run.started_at, run.id))
        documents = {}
        for run in cancelled:
            run.settle_watch("cancelled", history)
            documents[f"{_RUNS}{run.id}.json"] = json.dumps(run.to_dict())
        documents[f"{_TASKS}{task.id}.json"] = json.dumps(task.to_dict())
        await self._store.write_many(documents)
        await self._trim_watch(cancelled[-1], runs)

    async def settle_watch(self, started: Run, result: WatchResult) -> list[Run] | None:
        """Return pending crossings from this settlement, or None if stop/finish lost the race."""
        async with self.watch_commit_lock(started.task_id):
            run = await self.get_run(started.id)
            if run is None or not run.accepts_watch_result:
                return None
            if result == "cancelled" and run.scheduled_for:
                task = await self.get_task(run.task_id)
                if task and task.next_run_at == run.scheduled_for:
                    self._apply_fields(task, task.after_fire())
                    await self._save_and_cancel(task, run.scheduled_for)
                    return []
            history = await self._watch_history(run.task_id)
            run.settle_watch(result, history)
            await self.save_run(run)
            await self._trim_watch(run, history)
            pending = [r for r in history or [] if r.pending_crossing]
            if run.pending_crossing:
                pending.append(run)
            return pending

    async def _trim_watch(self, latest: Run, history: list[Run] | None) -> None:
        """Keep the latest outcome, last good comparison, all alerts and all manual Runs."""
        try:
            if history is None:
                history = await self.list_runs(latest.task_id)
            last_valid = latest if latest.price_sample else Run.last_observation(history)
            for prior in history:
                if prior.superseded_by(latest, last_valid):
                    # Self-identifying Runs remain discoverable between deletes.
                    await self._store.delete(f"{_WATCH_RUNS}{prior.task_id}/{prior.id}.json")
                    await self.delete_run(prior.id)
        except sqlite3.Error, OSError:
            logger.exception("Watch cleanup deferred until the next check of %s", latest.task_id)

    async def set_run_status(self, run_id: str, status: str, **fields) -> Run | None:
        """Transition a run (+ optional fields). Terminal states are sticky —
        a late transition on a settled run is dropped, so a user stop and the
        executor's own finish can't fight over the record."""
        run = await self.get_run(run_id)
        if run is None or run.status in RunStatus.TERMINAL:
            return run
        run.status = status
        for k, v in fields.items():
            if k in Run.__dataclass_fields__ and k not in {"id", "task_id"}:
                setattr(run, k, v)
        if status in RunStatus.TERMINAL and not run.ended_at:
            run.ended_at = now_iso()
        await self.save_run(run)
        return run

    async def recent_runs(
        self, task_id: str, n: int = RECALL_NONE, before: str | None = None
    ) -> list[Run]:
        """The task's most recent settled runs, newest-first like ``list_runs`` and the
        run list on the task page. ``n`` is a count, ``RECALL_ALL`` for every one,
        ``RECALL_NONE`` for none; ``before`` excludes the currently-executing run.

        Failed and cancelled runs are kept: they carry no summary but may have
        committed work before settling (ADR 0018), which the caller renders as a
        pointer rather than dropping.
        """
        if n == RECALL_NONE:
            return []
        out: list[Run] = []
        for r in await self.list_runs(task_id):  # newest first
            if r.id == before or r.status not in RunStatus.TERMINAL:
                continue
            out.append(r)
            if n != RECALL_ALL and len(out) >= n:
                break
        return out

    # ---- shared readers ----

    async def _read_json(self, path: str) -> Any:
        """The JSON document at ``path``, or None when no record is there."""
        raw = await self._store.read(path)
        return None if raw is None else json.loads(raw)

    async def _read(self, path: str, cls, doc_id: str):
        if not await self._store.exists(path):
            return None
        try:
            data = await self._read_json(path)
            if cls is Run and data is not None:
                self._check_run_identity(f"{doc_id}.json", data)
            return None if data is None else cls.from_dict(data)
        except sqlite3.Error, OSError:
            raise
        except Exception as exc:
            raise TaskStoreCorruptionError(doc_id, path, exc) from exc

    async def _read_all(
        self, prefix: str, cls, *, strict: bool = False, task_id: str | None = None
    ) -> list:
        out = []
        indexed = task_id is not None and (
            strict
            or task_id in self._unadopted
            or await self._store.exists(f"{_WATCH_RUNS}{task_id}/")
        )
        entries = (
            await self._watch_entries(task_id)
            if task_id is not None and indexed
            else await self._store.list(prefix)
        )
        if task_id is not None and strict and "ready" not in entries:
            raise TaskStoreCorruptionError(task_id, _WATCH_RUNS, ValueError("Incomplete Run index"))
        for entry in entries:
            if not entry.endswith(".json"):
                continue
            try:
                raw = await self._store.read(prefix + entry)
                if raw is None:
                    if strict and indexed:
                        raise ValueError("Missing indexed Watch Run")
                    continue  # listed, then deleted: not a record
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise ValueError(f"record {entry} is not an object")
                if cls is Run:
                    self._check_run_identity(entry, data)
                if task_id is not None and data["task_id"] != task_id:
                    if indexed:
                        raise ValueError("Run identity does not match the Watch index")
                    continue
                out.append(cls.from_dict(data))
            except sqlite3.Error, OSError:
                raise
            except Exception as exc:
                if strict:
                    if cls is not Run:
                        raise
                    raise TaskStoreCorruptionError(
                        entry.removesuffix(".json"), prefix + entry, exc
                    ) from exc
                logger.exception("skipping corrupt record %s", entry)
        return out
