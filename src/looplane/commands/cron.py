"""Scheduled-job commands (``looplane cron ...``).

Execution delegates to the existing headless ``looplane exec`` path as a
subprocess, so cron jobs reuse the same model resolution, workspace safety,
and verification boundary as interactive runs. Jobs are operator-created and
trusted, hence ``--unsafe-local-exec``.
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import typer


def _default_executor(job) -> tuple[bool, int | None, str | None]:
    from looplane.cron import CronJob

    assert isinstance(job, CronJob)
    executable = shutil.which("looplane") or sys.argv[0]
    argv = [executable, "exec", job.instruction, "-C", job.repository]
    if job.provider:
        argv += ["--provider", job.provider]
    if job.model:
        argv += ["--model", job.model]
    for check in job.checks:
        argv += ["--check", shlex.join(check)]
    argv += ["--unsafe-local-exec"]
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=job.timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, None, f"timed out after {job.timeout_seconds:g}s"
    except OSError as exc:
        return False, None, f"could not start looplane exec: {exc}"
    if completed.returncode == 0:
        return True, 0, None
    tail = (completed.stderr or completed.stdout or "").strip()[-2000:]
    return False, completed.returncode, tail or f"exit {completed.returncode}"


def _schedule_description(job) -> str:
    if job.schedule_kind == "every":
        return f"every {job.every_seconds}s"
    if job.schedule_kind == "cron":
        return f"cron {job.cron_expr}"
    return f"at {job.at.isoformat() if job.at else '?'}"


def cron_add(
    name: str,
    *,
    every: str | None,
    cron_expr: str | None,
    at_iso: str | None,
    prompt: str,
    repository: Path,
    checks: list[str],
    provider: str | None,
    model: str | None,
    catch_up: str,
    grace_minutes: int,
    timeout_seconds: float,
) -> None:
    """Create a scheduled job and persist it with its first run time computed."""

    from looplane.cron import CronError, create_job, load_jobs, parse_duration, save_jobs

    sources = [
        kind for kind, value in (("every", every), ("cron", cron_expr), ("at", at_iso)) if value
    ]
    if len(sources) != 1:
        raise typer.BadParameter("provide exactly one of --every, --cron, or --at")
    kind = sources[0]
    try:
        every_seconds = parse_duration(every) if every else None
        at = None
        if at_iso:
            at = datetime.fromisoformat(at_iso.replace("Z", "+00:00"))
            if at.tzinfo is None:
                at = at.replace(tzinfo=UTC)
        parsed_checks: list[tuple[str, ...]] = []
        for raw in checks:
            argv = tuple(shlex.split(raw))
            if not argv:
                raise typer.BadParameter("--check entries cannot be empty")
            parsed_checks.append(argv)
        job = create_job(
            name=name,
            schedule_kind=kind,
            every_seconds=every_seconds,
            cron_expr=cron_expr,
            at=at,
            instruction=prompt,
            repository=str(repository),
            provider=provider,
            model=model,
            checks=tuple(parsed_checks),
            catch_up=catch_up,
            grace_minutes=grace_minutes,
            timeout_seconds=timeout_seconds,
        )
    except CronError as exc:
        raise typer.BadParameter(str(exc)) from exc
    try:
        jobs = load_jobs()
    except CronError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if any(existing.name == job.name for existing in jobs):
        raise typer.BadParameter(f"a cron job named {name!r} already exists")
    jobs.append(job)
    save_jobs(jobs)
    next_text = job.next_run_at.isoformat() if job.next_run_at else "never"
    typer.echo(f"Added cron job {name!r} ({job.id}) · next run {next_text}")


def cron_list() -> None:
    """List scheduled jobs with their next/last run state."""

    from looplane.cron import CronError, load_jobs

    try:
        jobs = load_jobs()
    except CronError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if not jobs:
        typer.echo("No cron jobs. Add one with: looplane cron add <name> --every 1h --prompt '...'")
        return
    for job in jobs:
        state = "enabled" if job.enabled else "disabled"
        next_text = job.next_run_at.isoformat() if job.next_run_at else "-"
        last_text = job.last_run_at.isoformat() if job.last_run_at else "-"
        typer.echo(f"{job.name} ({job.id})  {_schedule_description(job)}  [{state}]")
        typer.echo(
            f"    next: {next_text} · last: {last_text} ({job.last_status or '-'})"
            f" · repo: {job.repository}"
        )


def cron_remove(identifier: str) -> None:
    """Remove a scheduled job by name or id."""

    from looplane.cron import CronError, load_jobs, save_jobs

    try:
        jobs = load_jobs()
    except CronError as exc:
        raise typer.BadParameter(str(exc)) from exc
    remaining = [job for job in jobs if job.name != identifier and job.id != identifier]
    if len(remaining) == len(jobs):
        raise typer.BadParameter(f"no cron job named or with id {identifier!r}")
    save_jobs(remaining)
    typer.echo(f"Removed cron job {identifier!r}.")


def _report_outcomes(outcomes) -> None:
    if not outcomes:
        typer.echo("No cron jobs due.")
        return
    for outcome in outcomes:
        suffix = f" · missed {outcome.missed_count} collapsed" if outcome.missed_count else ""
        error_suffix = f" · {outcome.error}" if outcome.error else ""
        typer.echo(f"{outcome.name}: {outcome.status}{suffix}{error_suffix}")


def cron_run_due() -> None:
    """Run one tick: execute every due job once and record outcomes."""

    from looplane.cron import CronError, run_due_jobs

    try:
        outcomes = run_due_jobs(executor=_default_executor)
    except CronError as exc:
        raise typer.BadParameter(str(exc)) from exc
    _report_outcomes(outcomes)


def cron_serve(*, interval_seconds: int = 30) -> None:
    """Foreground scheduler loop ticking until interrupted (Ctrl+C)."""

    from looplane.cron import CronError, run_due_jobs

    typer.echo(f"looplane cron serve: ticking every {interval_seconds}s (Ctrl+C to stop)")
    try:
        while True:
            try:
                outcomes = run_due_jobs(executor=_default_executor)
            except CronError as exc:
                typer.echo(f"cron tick failed: {exc}", err=True)
                outcomes = []
            _report_outcomes(outcomes)
            time.sleep(interval_seconds)
    except KeyboardInterrupt:
        typer.echo("cron serve stopped")
