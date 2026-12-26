"""Session-scoped tool modes for the native Looplane TUI."""

from pathlib import Path

import pytest

from looplane import muse_local
from looplane.cli_config import CliConfig
from looplane.contracts import RunResult, RunStatus
from looplane.tui import InlineSelectorBlock, MessageComposer, looplaneApp


async def submit(app, pilot, text):
    app.query_one("#task", MessageComposer).load_text(text)
    await pilot.press("enter")
    await pilot.pause()


@pytest.mark.asyncio
async def test_tools_mode_selector_and_turns(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("LOOPLANE_TOOL_SEARCH", raising=False)
    monkeypatch.delenv("LOOPLANE_TOOL_MODE", raising=False)
    requests = []

    class Runner:
        async def run(self):
            return RunResult(
                run_id="run",
                task_id="task",
                status=RunStatus.COMPLETED,
                summary="Done.",
                terminal_reason="verified",
            )

    def factory(request, *_):
        requests.append(request)
        return Runner(), None

    config = CliConfig(runtime="looplane-agent", provider="muse-local", model=muse_local.MODEL_ID)
    app = looplaneApp(repository=tmp_path, config=config, providers=(), runner_factory=factory)
    async with app.run_test(size=(120, 38)) as pilot:
        await submit(app, pilot, "/thinking high")
        await submit(app, pilot, "/tools-mode")
        options = app.query_one(InlineSelectorBlock)._all_options
        assert [(o.value, o.selected) for o in options] == [
            ("fast", False),
            ("balanced", True),
            ("full", False),
        ]
        await pilot.press(*"fast", "enter")
        await pilot.pause()
        await submit(app, pilot, "Read the docs")
        assert (requests[-1].tool_mode, requests[-1].thinking_level) == ("fast", "low")
        await submit(app, pilot, "/tools-mode full")
        await submit(app, pilot, "/tools-mode invalid")
        await submit(app, pilot, "Read the code")
        assert (requests[-1].tool_mode, requests[-1].thinking_level) == ("full", "high")
        assert app.config == config.model_copy(
            update={"model_thinking_levels": {"muse-local/glimmer_1_5": "high"}}
        )


@pytest.mark.asyncio
async def test_provider_change_resets_mode(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LOOPLANE_TOOL_MODE", "balanced")
    monkeypatch.setattr(muse_local, "installed", lambda: True)
    config = CliConfig(runtime="looplane-agent", provider="anthropic", model="claude-opus-5-5")
    app = looplaneApp(
        repository=tmp_path, config=config, providers=(), runner_factory=lambda *_: None
    )
    async with app.run_test(size=(120, 38)) as pilot:
        await submit(app, pilot, "/tools-mode fast")
        assert app._current_tool_mode() == "fast"
        await submit(app, pilot, "/model muse")
        assert app.config.provider == "muse-local"
        assert app._current_tool_mode() == "balanced"


@pytest.mark.asyncio
async def test_external_runtime_ignores_tool_mode(tmp_path: Path):
    app = looplaneApp(
        repository=tmp_path,
        config=CliConfig(runtime="claude-code"),
        providers=(),
        runner_factory=lambda *_: None,
    )
    async with app.run_test(size=(120, 38)) as pilot:
        await submit(app, pilot, "/tools-mode fast")
        assert app._current_tool_mode() is None
        assert app._tool_mode_override is None
