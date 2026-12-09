"""Memory maintenance commands (``looplane memory ...``)."""

from __future__ import annotations

import typer


def memory_dream(*, dry_run: bool = False) -> None:
    """Consolidate memory files: archive duplicates and long-unused stale entries."""

    from looplane.memory import run_memory_dream

    report = run_memory_dream(dry_run=dry_run)
    verb = "would archive" if dry_run else "archived"
    for slug in report.archived:
        typer.echo(f"{verb} (stale, never recalled): {slug}")
    for slug in report.duplicates_archived:
        typer.echo(f"{verb} (duplicate body): {slug}")
    typer.echo(f"kept {report.kept} of {report.total} memories.")
