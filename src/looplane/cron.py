"""Durable scheduled jobs for looplane (``looplane cron``).

Jobs persist as a small JSON store under the looplane state dir; every run
appends to a JSONL execution ledger. The tick semantics mirror mature
harnesses: missed recurring slots collapse into a single run (with the
missed count recorded), ``catch_up="skip"`` never replays stale work,
one-shot jobs past their grace window are skipped rather than fired late,
and an interrupted run (a ``started`` ledger row with no result) is visible
instead of silently replayed. Execution itself is delegated to the existing
headless ``looplane exec`` path by the command layer.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

MAX_CRON_ITERATIONS = 600_000


class CronError(ValueError):
    """User-visible cron store/schedule failure (fail closed, never clobber)."""


def cron_state_dir() -> Path:
    state_root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return state_root / "looplane" / "cron"


def jobs_path(state_dir: Path | None = None) -> Path:
    return (state_dir or cron_state_dir()) / "jobs.json"


def executions_path(state_dir: Path | None = None) -> Path:
    return (state_dir or cron_state_dir()) / "executions.jsonl"


# ---------------------------------------------------------------------------
# Cron expression parsing (5-field: minute hour day-of-month month day-of-week)
# ---------------------------------------------------------------------------

_CRON_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def parse_cron_expr(expr: str) -> tuple[frozenset[int], ...]:
    """Parse a 5-field cron expression into allowed value sets per field."""

    fields = expr.split()
    if len(fields) != 5:
        raise CronError(f"cron expression needs 5 fields, got {len(fields)}: {expr!r}")
    parsed: list[frozenset[int]] = []
    for index, (field, (low, high)) in enumerate(zip(fields, _CRON_RANGES, strict=True)):
        values: set[int] = set()
        for part in field.split(","):
            part = part.strip()
            if not part:
                raise CronError(f"empty cron field part in {expr!r}")
            try:
                values |= _parse_cron_part(part, low, high)
            except ValueError as exc:
                raise CronError(f"invalid cron field {field!r}: {exc}") from exc
        if index == 4:
            values = {0 if value == 7 else value for value in values}
        parsed.append(frozenset(values))
    return tuple(parsed)


def _parse_cron_part(part: str, low: int, high: int) -> set[int]:
    if "/" in part:
        base, _, step_text = part.partition("/")
        step = int(step_text)
        if step <= 0:
            raise ValueError("step must be positive")
    else:
        base, step = part, 1
    if base == "*":
        start, end = low, high
    elif "-" in base:
        start_text, _, end_text = base.partition("-")
        start, end = int(start_text), int(end_text)
    else:
        start = end = int(base)
    if start < low or end > high or start > end:
        raise ValueError(f"value out of range {low}-{high}")
    return set(range(start, end + 1, step))


def _cron_matches(fields: tuple[frozenset[int], ...], moment: datetime) -> bool:
    minute, hour, dom, month, dow = fields
    dow_value = (moment.weekday() + 1) % 7  # cron: Sunday=0
    dom_hit = moment.day in dom
    dow_hit = dow_value in dow
    dom_restricted = len(dom) < 31
    dow_restricted = len(dow) < 7
    day_ok = dom_hit or dow_hit if dom_restricted and dow_restricted else dom_hit and dow_hit
    return moment.minute in minute and moment.hour in hour and moment.month in month and day_ok


def cron_next_after(fields: tuple[frozenset[int], ...], after: datetime) -> datetime:
    """First minute boundary strictly after ``after`` matching the cron fields."""

    cursor = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(MAX_CRON_ITERATIONS):
        if _cron_matches(fields, cursor):
            return cursor
        cursor += timedelta(minutes=1)
    raise CronError("cron expression has no occurrence within a year")


_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)([smhd])?$")


def parse_duration(value: str) -> int:
    """Parse ``3600``, ``90s``, ``45m``, ``2h``, ``1.5h``, ``2d`` into seconds."""

    match = _DURATION_RE.match(value.strip())
    if match is None:
        raise CronError(f"invalid duration {value!r} (expected e.g. 30m, 2h, 3600s)")
    number = float(match.group(1))
    unit = match.group(2) or "s"
    seconds = number * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    if seconds <= 0:
        raise CronError("duration must be positive")
    return int(seconds)


# ---------------------------------------------------------------------------
# Job model + store
# ---------------------------------------------------------------------------

_JOB_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


class CronJob(BaseModel):
    """One persisted scheduled job. Exactly one schedule source per kind."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:16])
    name: str = Field(min_length=1, max_length=64)
    schedule_kind: Literal["every", "cron", "at"]
    every_seconds: int | None = Field(default=None, gt=0)
    cron_expr: str | None = None
    at: datetime | None = None
    instruction: str = Field(min_length=1)
    repository: str
    provider: str | None = None
    model: str | None = None
    checks: tuple[tuple[str, ...], ...] = ()
    enabled: bool = True
    catch_up: Literal["once", "skip"] = "once"
    grace_minutes: int = Field(default=120, ge=0)
    timeout_seconds: float = Field(default=1800.0, gt=0)
    next_run_at: datetime | None = None
    last_run_at: datetime | None = None
    last_status: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not _JOB_NAME_RE.match(value):
            raise ValueError("job name may contain only letters, digits, _ . and -")
        return value

    @field_validator("instruction", "repository")
    @classmethod
    def normalize_required(cls, value: str) -> str:
        value = value.strip()
        if not value or "\x00" in value:
            raise ValueError("value cannot be blank or contain NUL")
        return value

    @model_validator(mode="after")
    def validate_schedule_source(self) -> CronJob:
        sources = {
            "every": self.every_seconds,
            "cron": self.cron_expr,
            "at": self.at,
        }
        for kind, value in sources.items():
            if kind == self.schedule_kind and value is None:
                raise ValueError(f"{kind} schedule requires its {kind} field")
            if kind != self.schedule_kind and value is not None:
                raise ValueError(f"{kind} field must be unset for a {self.schedule_kind} job")
        if self.cron_expr is not None:
            parse_cron_expr(self.cron_expr)  # validates; CronError is a ValueError
        return self


def compute_next_run(job: CronJob, after: datetime) -> datetime | None:
    """First slot strictly after ``after`` for this job (``None`` when spent)."""

    if job.schedule_kind == "every":
        assert job.every_seconds is not None
        anchor = job.created_at
        step = timedelta(seconds=job.every_seconds)
        if after < anchor:
            return anchor + step
        elapsed_steps = int((after - anchor).total_seconds() // job.every_seconds)
        return anchor + step * (elapsed_steps + 1)
    if job.schedule_kind == "cron":
        assert job.cron_expr is not None
        return cron_next_after(parse_cron_expr(job.cron_expr), after)
    assert job.at is not None
    return job.at if after < job.at else None


def count_missed_slots(job: CronJob, now: datetime) -> int:
    """How many scheduled slots are due at ``now`` (0 when not due)."""

    if job.next_run_at is None or job.next_run_at > now:
        return 0
    if job.schedule_kind == "at":
        return 1
    if job.schedule_kind == "every":
        assert job.every_seconds is not None and job.next_run_at is not None
        overdue = int((now - job.next_run_at).total_seconds())
        return overdue // job.every_seconds + 1
    assert job.cron_expr is not None and job.next_run_at is not None
    fields = parse_cron_expr(job.cron_expr)
    count = 0
    cursor = job.next_run_at - timedelta(minutes=1)
    while True:
        cursor = cron_next_after(fields, cursor)
        if cursor > now or count >= 1000:
            return count
        count += 1


def create_job(
    *,
    name: str,
    schedule_kind: str,
    instruction: str,
    repository: str,
    every_seconds: int | None = None,
    cron_expr: str | None = None,
    at: datetime | None = None,
    provider: str | None = None,
    model: str | None = None,
    checks: tuple[tuple[str, ...], ...] = (),
    enabled: bool = True,
    catch_up: str = "once",
    grace_minutes: int = 120,
    timeout_seconds: float = 1800.0,
    now: datetime | None = None,
) -> CronJob:
    """Build a validated job with its first ``next_run_at`` computed."""

    created = now or datetime.now(UTC)
    try:
        job = CronJob(
            name=name,
            schedule_kind=schedule_kind,  # type: ignore[arg-type]
            every_seconds=every_seconds,
            cron_expr=cron_expr,
            at=at,
            instruction=instruction,
            repository=repository,
            provider=provider,
            model=model,
            checks=checks,
            enabled=enabled,
            catch_up=catch_up,  # type: ignore[arg-type]
            grace_minutes=grace_minutes,
            timeout_seconds=timeout_seconds,
            created_at=created,
        )
    except ValidationError as exc:
        raise CronError(str(exc)) from exc
    return job.model_copy(update={"next_run_at": compute_next_run(job, created)})


def load_jobs(state_dir: Path | None = None) -> list[CronJob]:
    path = jobs_path(state_dir)
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CronError(f"could not read cron jobs store {path}: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
        raise CronError(f"cron jobs store {path} must contain a jobs array")
    jobs: list[CronJob] = []
    for entry in payload["jobs"]:
        if not isinstance(entry, dict):
            raise CronError("cron job entries must be objects")
        try:
            jobs.append(CronJob.model_validate(entry))
        except ValidationError as exc:
            raise CronError(f"invalid cron job entry: {exc}") from exc
    return jobs


def save_jobs(jobs: list[CronJob], state_dir: Path | None = None) -> None:
    path = jobs_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "jobs": [job.model_dump(mode="json") for job in jobs]}
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb", closefd=True) as stream:
            descriptor = -1
            stream.write((json.dumps(payload, indent=2) + "\n").encode())
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def append_execution(record: dict[str, Any], state_dir: Path | None = None) -> None:
    path = executions_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")


# ---------------------------------------------------------------------------
# Tick
# ---------------------------------------------------------------------------

Executor = Callable[[CronJob], tuple[bool, int | None, str | None]]


@dataclass(frozen=True)
class JobRunOutcome:
    job_id: str
    name: str
    status: str  # completed | failed | skipped
    exit_code: int | None = None
    error: str | None = None
    missed_count: int = 0


def run_due_jobs(
    *,
    executor: Executor,
    now: datetime | None = None,
    state_dir: Path | None = None,
) -> list[JobRunOutcome]:
    """Execute each due job once, collapsing missed slots per its catch-up policy."""

    moment = now or datetime.now(UTC)
    jobs = load_jobs(state_dir)
    outcomes: list[JobRunOutcome] = []
    changed = False
    for index, job in enumerate(jobs):
        if not job.enabled:
            continue
        missed = count_missed_slots(job, moment)
        if missed == 0:
            continue
        changed = True
        base_record: dict[str, Any] = {
            "job_id": job.id,
            "name": job.name,
            "started_at": moment.isoformat(),
            "missed_count": missed,
        }
        past_grace = (
            job.schedule_kind == "at"
            and job.at is not None
            and moment > job.at + timedelta(minutes=job.grace_minutes)
        )
        if (missed > 1 and job.catch_up == "skip") or (past_grace and job.catch_up == "skip"):
            append_execution({**base_record, "status": "skipped"}, state_dir)
            jobs[index] = job.model_copy(
                update={
                    "last_run_at": moment,
                    "last_status": "skipped",
                    "next_run_at": compute_next_run(job, moment),
                }
            )
            outcomes.append(JobRunOutcome(job.id, job.name, "skipped", missed_count=missed))
            continue
        append_execution({**base_record, "status": "started"}, state_dir)
        try:
            ok, exit_code, error = executor(job)
        except Exception as exc:  # noqa: BLE001 - record and continue with other jobs
            ok, exit_code, error = False, None, f"{type(exc).__name__}: {exc}"
        status = "completed" if ok else "failed"
        append_execution(
            {
                **base_record,
                "status": status,
                "finished_at": moment.isoformat(),
                "exit_code": exit_code,
                **({"error": error} if error else {}),
            },
            state_dir,
        )
        jobs[index] = job.model_copy(
            update={
                "last_run_at": moment,
                "last_status": status,
                "next_run_at": compute_next_run(job, moment),
            }
        )
        outcomes.append(
            JobRunOutcome(
                job.id,
                job.name,
                status,
                exit_code=exit_code,
                error=error,
                missed_count=max(0, missed - 1),
            )
        )
    if changed:
        save_jobs(jobs, state_dir)
    return outcomes
