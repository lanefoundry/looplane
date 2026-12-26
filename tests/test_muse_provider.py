"""Offline provider discovery, first-run setup, and interactive routing for local Muse."""

from pathlib import Path

import pytest
from textual.widgets import Button, Select

from looplane import muse_local
from looplane.cli_config import CliConfig, load_cli_config
from looplane.commands import onboarding
from looplane.terminal.onboarding import OnboardingModal
from looplane.tui import InlineSelectorBlock, MessageComposer, looplaneApp

LOCAL = CliConfig(runtime="looplane-agent", provider="muse-local", model="glimmer_1_5")
RUNTIME_MODELS = {
    "looplane-agent": (("Muse Glimmer 1.5 · Local (Metal)", "muse-local/glimmer_1_5"),)
}


def test_muse_provider_discovered_only_when_installed(monkeypatch) -> None:
    monkeypatch.setattr(muse_local, "installed", lambda: False)
    assert "muse-local" not in dict(onboarding.onboarding_providers())
    monkeypatch.setattr(muse_local, "installed", lambda: True)
    assert (
        dict(onboarding.onboarding_providers())["muse-local"] == "Muse Glimmer 1.5 · Local (Metal)"
    )
    assert (
        onboarding._choose_model(provider="muse-local", current="remote", ollama_models=())
        == LOCAL.model
    )


@pytest.mark.asyncio
async def test_muse_onboarding_skips_credentials_and_model_entry(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(muse_local, "installed", lambda: True)
    app = looplaneApp(
        repository=tmp_path,
        config=CliConfig(),
        providers=onboarding.onboarding_providers(),
        runtime_models=RUNTIME_MODELS,
        runner_factory=lambda *_: None,
    )
    async with app.run_test(size=(120, 38)) as pilot:
        await pilot.pause()
        assert isinstance(app.screen, OnboardingModal)
        await pilot.click("#overview-muse-local")
        await pilot.pause()
        assert app.screen.query_one("#provider", Select).value == "muse-local"
        assert not app.screen.query_one("#connection-next", Button).display
        await pilot.click("#connection-save")
        await pilot.pause()
        assert app.config == LOCAL
        assert load_cli_config() == LOCAL


@pytest.mark.asyncio
async def test_muse_provider_clears_remote_route_and_restores_with_back(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(muse_local, "installed", lambda: True)
    config = CliConfig(
        runtime="looplane-agent",
        provider="openai-compatible",
        model="remote",
        api_url="https://example.org/v1",
    )
    app = looplaneApp(
        repository=tmp_path,
        config=config,
        providers=onboarding.onboarding_providers(),
        runtime_models=RUNTIME_MODELS,
        runner_factory=lambda *_: None,
    )
    async with app.run_test(size=(120, 38)) as pilot:
        for command, search, expected in [("/provider", "muse", LOCAL), ("/model", "back", config)]:
            app.query_one("#task", MessageComposer).load_text(command)
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press(*search, "enter")
            await pilot.pause()
            assert app.config == expected
            assert load_cli_config() == expected


@pytest.mark.asyncio
async def test_local_thinking_does_not_override_other_provider(tmp_path: Path) -> None:
    config = LOCAL.model_copy(update={"thinking_level": "high"})
    app = looplaneApp(
        repository=tmp_path, config=config, providers=(), runner_factory=lambda *_: None
    )
    async with app.run_test(size=(120, 38)) as pilot:
        app.query_one("#task", MessageComposer).load_text("/thinking")
        await pilot.press("enter")
        await pilot.pause()
        options = app.query_one(InlineSelectorBlock)._all_options
        assert [(o.value, o.selected) for o in options] == [
            ("low", True),
            ("medium", False),
            ("high", False),
        ]
        await pilot.press("down", "enter")
        await pilot.pause()
        assert app._local_effort == "medium"
        app.query_one("#task", MessageComposer).load_text("/thinking max")
        await pilot.press("enter")
        await pilot.pause()
        assert app._local_effort == "medium"
        assert app.config.thinking_level == "high"
