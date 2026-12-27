"""Standing task configuration and the durable outcome of each prompt or watch run."""

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Literal

from assistant.card_sources.watch import BoundPriceWatch, PriceSample, PriceWatch
from assistant.events import WatchTriggered
from assistant.storage import now_iso
from assistant.tasks.scheduling import compute_next_run, normalize_cron, parse_dt, schedule_instant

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


def normalize_schedule(raw: dict | None, *, pin_once: bool = False) -> dict:
    """Validate the schedule. Watches pin one-offs; prompt Tasks keep the authored time."""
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
        instant = schedule_instant(at)
        if instant is None:
            raise ValueError(
                "schedule.at must be an ISO 8601 datetime for kind='once', "
                "e.g. 2026-08-01T09:00:00+03:00"
            )
        return {"kind": ScheduleKind.ONCE, "at": instant if pin_once else at, "cron": None}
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

    def after_fire(self) -> dict:
        """Consume a one-off or re-arm beyond both the slot and any missed occurrences."""
        if self.schedule["kind"] == ScheduleKind.ONCE:
            return {"schedule": manual_schedule(), "next_run_at": None}
        now = datetime.now().astimezone()
        base = max(now, parse_dt(self.next_run_at) or now)
        return {"next_run_at": compute_next_run(self.schedule, base, after_fire=True)}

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


@dataclass(frozen=True)
class WatchObservation:
    rule: PriceWatch
    sample: PriceSample


@dataclass(frozen=True)
class WatchFailure:
    error: str

    @classmethod
    def unreadable_history(cls) -> "WatchFailure":
        return cls("Cannot verify price watch history: a Run is unreadable.")


type WatchResult = WatchObservation | WatchFailure | Literal["cancelled"]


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
    watch_event: WatchTriggered | None = None
    settlement_number: int = 0
    scheduled_for: str | None = None  # durable slot reservation for a scheduled Watch
    routine_before: int = 0  # consecutive disposable checks before this settlement
    replaces_sample: bool = False  # the previous sample can be trimmed
    seen_at: str | None = None  # drives the unread highlight
    delivery_error: str | None = None  # why the outcome never reached its destination

    @property
    def stream_id(self) -> str:
        return f"task-run:{self.id}"

    @property
    def observation_order(self) -> tuple[int, float, str]:
        """Unnumbered observations precede numbered ones in their original completion order."""
        ended = parse_dt(self.ended_at)
        return self.settlement_number, ended.timestamp() if ended else 0, self.id

    def unread_for(self, task: Task) -> bool:
        return (
            self.status in RunStatus.TERMINAL
            and self.seen_at is None
            and (task.price_watch is None or self.watch_event is not None)
        )

    @property
    def pending_crossing(self) -> bool:
        return self.watch_event is not None and self.status == RunStatus.RUNNING

    @property
    def accepts_watch_result(self) -> bool:
        return self.status == RunStatus.RUNNING and self.watch_event is None

    def valid_watch_outcome(self, rule: PriceWatch) -> bool:
        """Check a stored comparison and any crossing against the immutable rule."""
        sample = self.price_sample
        event = self.watch_event
        if sample is None:
            return event is None and self.status in {
                RunStatus.RUNNING,
                RunStatus.CANCELLED,
                RunStatus.FAILED,
            }
        if sample.matched != rule.matches(sample.price):
            return False
        if event is None:
            return self.status == RunStatus.COMPLETED
        return (
            self.status in {RunStatus.COMPLETED, RunStatus.RUNNING}
            and self.settlement_number > 0
            and sample.matched
            and rule.matches_event(event, sample)
        )

    @staticmethod
    def last_observation(history: list["Run"]) -> "Run | None":
        return max(
            (r for r in history if r.price_sample is not None),
            key=lambda r: r.observation_order,
            default=None,
        )

    @property
    def routine_check(self) -> bool:
        return self.trigger in {"once", "schedule"} and self.watch_event is None

    def superseded_by(self, latest: "Run", last_valid: "Run | None") -> bool:
        """Trim only settled routine checks outside the retained comparison history."""
        if not latest.settlement_number and (self.settlement_number or self.price_sample):
            return False
        return (
            self.id != latest.id
            and self is not last_valid
            and self.routine_check
            and self.status in RunStatus.TERMINAL
        )

    def _sequence_watch(self, history: list["Run"]) -> None:
        """Accept gaps only within recorded stretches of routine scheduled checks."""
        last = retained = 0
        for prior in sorted(history, key=lambda r: r.settlement_number):
            number = prior.settlement_number
            if not number:
                continue
            if number <= last or number - 1 - prior.routine_before != retained:
                return
            last = number
            if not prior.routine_check:
                retained = number
        self.settlement_number = last + 1
        self.routine_before = last - retained

    def settle_watch(self, result: WatchResult, history: list["Run"] | None) -> None:
        """Record the outcome. A crossing stays in flight until its stream is durable."""
        if history is not None:
            self._sequence_watch(history)
        if isinstance(result, WatchObservation) and (
            not self.settlement_number
            or not all(r.valid_watch_outcome(result.rule) for r in history or [])
        ):
            result = WatchFailure.unreadable_history()
        if isinstance(result, WatchObservation):
            previous = self.last_observation(history or [])
            rule, sample = result.rule, result.sample
            self.price_sample = sample
            self.replaces_sample = previous is not None and previous.routine_check
            self.summary = f"{rule.symbol}: {sample.price} {rule.currency}"
            self.watch_event = rule.crossing(
                self.task_id, self.id, previous.price_sample if previous else None, sample
            )
            if self.watch_event is not None:
                return
            self.status = RunStatus.COMPLETED
        elif isinstance(result, WatchFailure):
            self.status = RunStatus.FAILED
            self.error = result.error
        else:
            self.status = RunStatus.CANCELLED
        self.seen_at = self.ended_at = now_iso()

    def sample_data(self) -> dict | None:
        return self.price_sample.model_dump() if self.price_sample else None

    def to_dict(self) -> dict:
        data = asdict(self)
        number = data.pop("settlement_number")
        if not self.routine_before:
            data.pop("routine_before")
        if not self.replaces_sample:
            data.pop("replaces_sample")
        if self.scheduled_for is None:
            data.pop("scheduled_for")
        data.pop("watch_event")
        if number:
            data["observation_number"] = number
            data["watch_event"] = self.watch_event.to_dict() if self.watch_event else None
        data["price_sample"] = self.sample_data()
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "Run":
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        if not all(
            isinstance(data.get(key, ""), str)
            for key in ("started_at", "summary", "status", "task_id", "id", "trigger")
        ):
            raise ValueError("Invalid Run metadata")
        if data.get("status", RunStatus.RUNNING) not in RunStatus.ALL:
            raise ValueError("Invalid Run status")
        if any(
            data.get(k) is not None and not isinstance(data[k], str)
            for k in ("ended_at", "error", "delivery_error", "seen_at")
        ):
            raise ValueError("Invalid Run outcome metadata")
        number = data.get("observation_number", 0)
        if (
            type(number) is not int
            or number < 0
            or ("watch_event" in data and data.get("price_sample") is not None and not number)
        ):
            raise ValueError("Invalid watch observation number")
        if "scheduled_for" in data and (
            data.get("trigger") not in {"once", "schedule"}
            or parse_dt(data["scheduled_for"]) is None
        ):
            raise ValueError("Invalid scheduled check slot")
        if type(data.get("replaces_sample", False)) is not bool:
            raise ValueError("Invalid sample replacement flag")
        if "routine_before" in data:
            count = data["routine_before"]
            if type(count) is not int or not 0 <= count < number:
                raise ValueError("Invalid routine check count")
        known["settlement_number"] = number
        if data.get("price_sample") is not None:
            if data.get("status") == RunStatus.COMPLETED:
                if parse_dt(data.get("ended_at")) is None:
                    raise ValueError("Invalid observation completion time")
            elif (
                data.get("status") != RunStatus.RUNNING
                or data.get("ended_at") is not None
                or not data.get("watch_event")
            ):
                raise ValueError("Invalid observation status")
            known["price_sample"] = PriceSample.model_validate(data["price_sample"])
        if data.get("watch_event") is not None:
            event = WatchTriggered.from_dict(data["watch_event"])
            if (event.task_id, event.run_id) != (data["task_id"], data["id"]):
                raise ValueError("Crossing belongs to a different Run")
            known["watch_event"] = event
        elif (number or known.get("price_sample")) and not known.get("seen_at"):
            # Quiet Watch outcomes are read at settlement, including unnumbered baselines.
            known["seen_at"] = data.get("ended_at")
        return cls(**known)
