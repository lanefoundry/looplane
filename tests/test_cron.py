"""Tests for the durable cron store, schedule math, tick semantics, and CLI."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from looplane import cli
from looplane.cron import (
    CronError,
    count_missed_slots,
    create_job,
    cron_next_after,
    executions_path,
    load_jobs,
    parse_cron_expr,
    parse_duration,
    run_due_jobs,
    save_jobs,
)

BASE = datetime(2026, 1, 1, 8, 0, tzinfo=UTC)  # Thursday


def test_parse_duration() -> None:
    assert parse_duration("90s") == 90
    assert parse_duration("45m") == 2700
    assert parse_duration("2h") == 7200
    assert parse_duration("1.5h") == 5400
    assert parse_duration("2d") == 172800
    assert parse_duration("300") == 300
    with pytest.raises(CronError):
        parse_duration("soon")
    with pytest.raises(CronError):
        parse_duration("0s")


def test_cron_next_after_daily_and_steps() -> None:
    fields = parse_cron_expr("0 9 * * *")
    assert cron_next_after(fields, BASE) == datetime(2026, 1, 1, 9, 0, tzinfo=UTC)
    assert cron_next_after(fields, datetime(2026, 1, 1, 9, 0, tzinfo=UTC)) == datetime(
        2026, 1, 2, 9, 0, tzinfo=UTC
    )

    stepped = parse_cron_expr("*/15 * * * *")
    assert cron_next_after(stepped, datetime(2026, 1, 1, 10, 7, tzinfo=UTC)) == datetime(
        2026, 1, 1, 10, 15, tzinfo=UTC
    )


def test_cron_next_after_weekday_range() -> None:
    fields = parse_cron_expr("0 9 * * 1-5")
    friday_after = datetime(2026, 1, 2, 10, 0, tzinfo=UTC)  # Friday
    assert cron_next_after(fields, friday_after) == datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


def test_create_job_validates_schedule_source() -> None:
    with pytest.raises(CronError):
        create_job(
            name="bad",
            schedule_kind="cron",
            cron_expr="not a cron",
            instruction="x",
            repository="/tmp",
            now=BASE,
        )
    with pytest.raises(CronError):
        create_job(
            name="bad name!",
            schedule_kind="every",
            every_seconds=60,
            cron_expr="* * * * *",
            instruction="x",
            repository="/tmp",
            now=BASE,
        )


def test_store_roundtrip_and_malformed_fails_closed(tmp_path: Path) -> None:
    job = create_job(
        name="nightly",
        schedule_kind="cron",
        cron_expr="0 3 * * *",
        instruction="summarize",
        repository=str(tmp_path),
        now=BASE,
    )
    save_jobs([job], tmp_path)

    loaded = load_jobs(tmp_path)
    assert [entry.name for entry in loaded] == ["nightly"]
    assert loaded[0].next_run_at == datetime(2026, 1, 2, 3, 0, tzinfo=UTC)

    path = tmp_path / "jobs.json"
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(CronError):
        load_jobs(tmp_path)
    assert path.read_text(encoding="utf-8") == "{broken"


def _ledger(state_dir: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in executions_path(state_dir).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_run_due_collapses_missed_slots_once(tmp_path: Path) -> None:
    job = create_job(
        name="hourly",
        schedule_kind="every",
        every_seconds=3600,
        instruction="ping",
        repository=str(tmp_path),
        now=BASE,
    )
    save_jobs([job], tmp_path)
    calls: list[str] = []

    def executor(j):
        calls.append(j.name)
        return True, 0, None

    now = BASE + timedelta(hours=3, minutes=30)
    outcomes = run_due_jobs(executor=executor, now=now, state_dir=tmp_path)

    assert calls == ["hourly"]
    assert len(outcomes) == 1
    assert outcomes[0].status == "completed"
    assert outcomes[0].missed_count == 2
    rows = _ledger(tmp_path)
    assert [row["status"] for row in rows] == ["started", "completed"]
    reloaded = load_jobs(tmp_path)
    assert reloaded[0].next_run_at is not None and reloaded[0].next_run_at > now
    assert reloaded[0].last_status == "completed"


def test_run_due_skip_policy_and_disabled_job(tmp_path: Path) -> None:
    job = create_job(
        name="hourly",
        schedule_kind="every",
        every_seconds=3600,
        instruction="ping",
        repository=str(tmp_path),
        catch_up="skip",
        now=BASE,
    )
    disabled = create_job(
        name="off",
        schedule_kind="every",
        every_seconds=60,
        instruction="ping",
        repository=str(tmp_path),
        enabled=False,
        now=BASE,
    )
    save_jobs([job, disabled], tmp_path)
    calls: list[str] = []
    outcomes = run_due_jobs(
        executor=lambda j: (calls.append(j.name), (True, 0, None))[1],
        now=BASE + timedelta(hours=5),
        state_dir=tmp_path,
    )

    assert calls == []
    assert [(o.name, o.status) for o in outcomes] == [("hourly", "skipped")]
    rows = _ledger(tmp_path)
    assert [row["status"] for row in rows] == ["skipped"]


def test_run_due_records_executor_failure_and_advances(tmp_path: Path) -> None:
    job = create_job(
        name="boom",
        schedule_kind="every",
        every_seconds=60,
        instruction="ping",
        repository=str(tmp_path),
        now=BASE,
    )
    save_jobs([job], tmp_path)

    def executor(_job):
        raise RuntimeError("kaboom")

    outcomes = run_due_jobs(executor=executor, now=BASE + timedelta(minutes=2), state_dir=tmp_path)

    assert outcomes[0].status == "failed"
    assert "RuntimeError" in (outcomes[0].error or "")
    reloaded = load_jobs(tmp_path)
    assert reloaded[0].last_status == "failed"
    assert reloaded[0].next_run_at is not None and reloaded[0].next_run_at > BASE


def test_count_missed_slots_at_and_not_due() -> None:
    job = create_job(
        name="once",
        schedule_kind="at",
        at=BASE + timedelta(hours=1),
        instruction="ping",
        repository="/tmp",
        now=BASE,
    )
    assert count_missed_slots(job, BASE) == 0
    assert count_missed_slots(job, BASE + timedelta(hours=2)) == 1


def test_cron_cli_add_list_remove(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    runner = CliRunner()

    added = runner.invoke(
        cli.app,
        [
            "cron",
            "add",
            "nightly",
            "--every",
            "1h",
            "--prompt",
            "summarize",
            "--repo",
            str(tmp_path),
        ],
    )
    assert added.exit_code == 0, added.output
    assert "nightly" in added.output

    listed = runner.invoke(cli.app, ["cron", "list"])
    assert listed.exit_code == 0, listed.output
    assert "nightly" in listed.output
    assert "every 3600s" in listed.output

    removed = runner.invoke(cli.app, ["cron", "remove", "nightly"])
    assert removed.exit_code == 0, removed.output
    listed = runner.invoke(cli.app, ["cron", "list"])
    assert "No cron jobs" in listed.output

    missing = runner.invoke(cli.app, ["cron", "remove", "nightly"])
    assert missing.exit_code != 0
