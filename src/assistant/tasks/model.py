"""Standing task configuration and the durable outcome of each prompt or watch run."""

from dataclasses import asdict, dataclass, field
from typing import Literal

from assistant.card_sources.watch import BoundPriceWatch, PriceSample

# What started a run: the scheduler's regular firing, an exhausted one-shot
# slot, or an explicit "Run now" (UI button / agent tool).
RunTrigger = Literal["schedule", "once", "manual"]


class RunStatus:
    """Run lifecycle states (string constants for easy JSON round-trip)."""

    RUNNING = "running"
    NEEDS_INPUT = "needs_input"  # blocked on a durable inquiry answer
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    TERMINAL = frozenset({COMPLETED, FAILED, CANCELLED})
    ALL = frozenset({RUNNING, NEEDS_INPUT} | TERMINAL)


class ScheduleKind:
    """Schedule union tags (string constants for easy JSON round-trip)."""

    MANUAL = "manual"
    ONCE = "once"
    CRON = "cron"

    ALL = (MANUAL, ONCE, CRON)  # order = order in the validation error message


def manual_schedule() -> dict:
    return {"kind": ScheduleKind.MANUAL, "at": None, "cron": None}


def normalize_schedule(raw: dict | None) -> dict:
    """Canonical ``{kind, at, cron}`` for a schedule union.

    Raises ``ValueError`` with a user/agent-correctable message on bad input —
    callers map it to HTTP 422 or a tool reply.
    """
    from assistant.tasks.scheduling import normalize_cron, parse_dt

    if raw is None:
        return manual_schedule()
    kind = str(raw.get("kind") or "").strip().lower()
    if kind not in ScheduleKind.ALL:
        raise ValueError(
            f"schedule.kind must be one of {', '.join(ScheduleKind.ALL)}, not {kind!r}"
        )
    if kind == ScheduleKind.MANUAL:
        return manual_schedule()
    if kind == ScheduleKind.ONCE:
        at = str(raw.get("at") or "").strip()
        if not at or parse_dt(at) is None:
            raise ValueError(
                "schedule.at must be an ISO 8601 datetime for kind='once', "
                "e.g. 2026-08-01T09:00:00+03:00"
            )
        return {"kind": ScheduleKind.ONCE, "at": at, "cron": None}
    cron = normalize_cron(str(raw.get("cron") or ""))
    if cron is None:
        raise ValueError(
            "schedule.cron must be standard 5-field cron (minute hour dom month dow), "
            "e.g. '0 9 * * *' = daily 09:00, or @hourly/@daily/@weekly/@monthly"
        )
    return {"kind": ScheduleKind.CRON, "at": None, "cron": cron}


RECALL_NONE = 0
RECALL_ALL = -1


@dataclass
class Task:
    """Standing task configuration — what to run, on what model, when."""

    id: str
    name: str
    prompt: str = ""
    model: str | None = None  # llm_configs entry id; None = profile default
    schedule: dict = field(default_factory=manual_schedule)
    paused: bool = False
    starred: bool = False  # user pin → lifts the task into the drawer's Starred section

    # How many earlier runs the run's surface indexes: 0 none, -1 all.
    recall_depth: int = 0

    # delivery routing: the messaging channel (and its native chat id) the task
    # was created from, so run outcomes can be pushed back there. None for web.
    origin_channel: str | None = None
    origin_chat: str | None = None

    description: str = ""
    price_watch: BoundPriceWatch | None = None

    next_run_at: str | None = None  # ISO; derived from schedule (None: manual/paused)
    created_at: str = ""
    updated_at: str = ""

    def watch_rule(self) -> dict | None:
        return self.price_watch.rule.model_dump() if self.price_watch else None

    def to_dict(self) -> dict:
        data = asdict(self)
        data["price_watch"] = self.watch_rule()
        data["watch_revision"] = self.price_watch.revision if self.price_watch else ""
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "Task":
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        if data.get("price_watch") is not None:
            known["price_watch"] = BoundPriceWatch(
                rule=data["price_watch"], revision=data["watch_revision"]
            )
        return cls(**known)


@dataclass
class Run:
    """One execution of a Task. Only prompt runs have a transcript on a chat stream."""

    id: str
    task_id: str
    status: str = RunStatus.RUNNING
    trigger: RunTrigger = "manual"
    started_at: str = ""
    ended_at: str | None = None
    summary: str = ""  # one-line outcome (cheap-model distilled)
    error: str | None = None
    price_sample: PriceSample | None = None
    seen_at: str | None = None  # drives the unread highlight
    delivery_error: str | None = None  # why the outcome never reached its destination

    @property
    def stream_id(self) -> str:
        return f"task-run:{self.id}"

    def sample_data(self) -> dict | None:
        return self.price_sample.model_dump() if self.price_sample else None

    def to_dict(self) -> dict:
        data = asdict(self)
        data["price_sample"] = self.sample_data()
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "Run":
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        if data.get("price_sample") is not None:
            known["price_sample"] = PriceSample.model_validate(data["price_sample"])
        return cls(**known)
