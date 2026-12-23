"""Temporary model output must never become a second transcript entry."""

from pathlib import Path

import pytest
from textual.widgets import Static

from looplane.cli_config import CliConfig
from looplane.events import RunEvent
from looplane.terminal.conversation_binding import TextualEventSink
from looplane.tui import looplaneApp


def event(kind, text="", sequence=0):
    return RunEvent(
        run_id="example", event_type=kind, sequence=sequence, data={"text": text, "step": 1}
    )


@pytest.mark.asyncio
async def test_model_preview_is_literal_bounded_and_ephemeral(tmp_path: Path):
    app = looplaneApp(
        repository=tmp_path,
        config=CliConfig(runtime="looplane-agent", provider="muse-local", model="glimmer_1_5"),
        providers=(),
        runner_factory=lambda *_: None,
    )
    async with app.run_test(size=(72, 25)) as pilot:
        app._set_running(True)
        sink = TextualEventSink(app._binding, app._generation)
        assert sink.supports_model_deltas
        preview = app.query_one("#model-preview", Static)
        await sink.emit(event("model.delta", "[red]執行"))
        await sink.emit(event("model.delta", "中[/red]"))
        await pilot.pause()
        assert preview.display
        assert preview.content.plain == "[red]執行中[/red]"
        assert not preview.content.spans
        assert not app._binding.received_messages
        assert app._projection.run_id is None
        await sink.emit(event("model.delta", "x" * 2000 + "尾端"))
        await pilot.pause()
        assert preview.content.plain.replace("\n", "").endswith("尾端")
        assert preview.size.height <= 3
        for i, kind in enumerate(("model.retry", "model.completed", "run.failed")):
            await sink.emit(event("model.delta", "partial"))
            await pilot.pause()
            assert preview.display
            await sink.emit(event(kind, sequence=i))
            await pilot.pause()
            assert not preview.display
            assert app._model_preview == ""
        await sink.emit(event("model.delta", "cancelled"))
        await pilot.pause()
        app._set_running(False)
        await sink.emit(event("model.delta", "late"))
        await pilot.pause()
        assert not preview.display
