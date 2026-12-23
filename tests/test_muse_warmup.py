import asyncio
from unittest.mock import AsyncMock

import pytest

from looplane import muse_local
from looplane.cli_config import CliConfig
from looplane.events import RunEvent
from looplane.terminal.conversation_binding import TextualEventSink
from looplane.terminal.status_widgets import RuntimeStatus
from looplane.tui import looplaneApp


def build_app(tmp_path, provider="muse-local"):
    return looplaneApp(
        repository=tmp_path,
        config=CliConfig(
            runtime="looplane-agent",
            provider=provider,
            model=muse_local.MODEL_ID if provider == "muse-local" else "claude-opus-5-5",
        ),
        providers=(),
        runner_factory=lambda *_: None,
        runner_warmup=AsyncMock(),
    )


@pytest.fixture
def start(monkeypatch):
    monkeypatch.delenv("LOOPLANE_MUSE_WARMUP", raising=False)
    monkeypatch.setattr(muse_local, "installed", lambda: True)
    monkeypatch.setattr(muse_local, "_memory_pressure", lambda: 1)
    launch = AsyncMock()
    monkeypatch.setattr(muse_local, "ensure_started", launch)
    return launch


@pytest.mark.parametrize(("pressure", "enabled"), [(1, True), (2, True), (4, True), (1, False)])
async def test_conditional_startup(tmp_path, monkeypatch, start, pressure, enabled):
    monkeypatch.setattr(muse_local, "_memory_pressure", lambda: pressure)
    if not enabled:
        monkeypatch.setenv("LOOPLANE_MUSE_WARMUP", "0")
    app = build_app(tmp_path)
    async with app.run_test():
        if app._muse_warmup:
            await app._muse_warmup
        assert start.await_count == int(pressure == 1 and enabled)


async def test_switch_back_cancels_background_load(tmp_path, start):
    pending = asyncio.Event()
    start.side_effect = pending.wait
    app = build_app(tmp_path, "anthropic")
    async with app.run_test() as pilot:
        start.assert_not_awaited()
        await app._apply_model_command("muse").wait()
        await pilot.pause()
        start.assert_awaited_once()
        task = app._muse_warmup
        assert not task.done()
        await app._apply_model_command("muse-back").wait()
        await pilot.pause()
        assert task.cancelled()
        start.assert_awaited_once()


async def test_queue_status_is_transient(tmp_path, start):
    app = build_app(tmp_path)
    async with app.run_test() as pilot:
        app._set_running(True)
        sink = TextualEventSink(app._binding, app._generation)
        for kind, label in (("model.queued", "Waiting for Muse…"), ("model.dequeued", "Thinking…")):
            await sink.emit(RunEvent(run_id="muse", event_type=kind, sequence=0, data={"step": 1}))
            await pilot.pause()
            assert app.query_one("#status", RuntimeStatus).loading_label == label
        assert app._projection.run_id is None
