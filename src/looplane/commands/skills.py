"""Project-skill maintenance commands (``looplane skills ...``)."""

from __future__ import annotations

from pathlib import Path

import typer


def skills_curate(*, repository: Path, dry_run: bool = False) -> None:
    """Archive long-unused project skills (deterministic transitions, no deletion)."""

    from looplane.skills import curate_project_skills

    report = curate_project_skills(repository, dry_run=dry_run)
    verb = "would archive" if dry_run else "archived"
    for name in report.archived:
        typer.echo(f"{verb}: {name}")
    for name in report.stale:
        typer.echo(f"stale (kept): {name}")
    for name in report.pinned_skipped:
        typer.echo(f"pinned (kept): {name}")
    for error in report.errors:
        typer.echo(f"error: {error}", err=True)
    if not (report.archived or report.stale or report.pinned_skipped or report.errors):
        typer.echo("No project skills to curate.")
