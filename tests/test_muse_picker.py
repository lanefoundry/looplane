from pathlib import Path

import pytest

from looplane import model_catalog, muse_local
from looplane.cli_config import CliConfig, load_cli_config
from looplane.muse_model import MuseModel
from looplane.tui import InlineSelectorBlock, MessageComposer, looplaneApp


@pytest.mark.asyncio
async def test_muse_selected_from_model_menu(tmp_path: Path, monkeypatch) -> None:
    async def refresh(provider):
        return ("remote-model",)

    monkeypatch.setattr(model_catalog, "refresh", refresh)
    monkeypatch.setattr(muse_local, "installed", lambda: True)
    config = CliConfig(runtime="looplane-agent", provider="anthropic", model="claude-opus-5-5")
    app = looplaneApp(
        repository=tmp_path,
        config=config,
        providers=(("anthropic", "Anthropic"),),
        runner_factory=lambda *_: None,
        runtime_models={
            "looplane-agent": (("Muse Glimmer 1.5 · Local (Metal)", "muse-local/glimmer_1_5"),)
        },
    )
    async with app.run_test(size=(120, 38)) as pilot:
        for search, provider in (("muse", "muse-local"), ("back", "anthropic")):
            app.query_one("#task", MessageComposer).load_text("/model")
            await pilot.press("enter")
            await pilot.pause()
            assert app.query_one(InlineSelectorBlock)
            await pilot.press(*search, "enter")
            await pilot.pause()
            assert app.config.provider == provider
            assert load_cli_config().provider == provider
        assert app.config == config


def test_muse_does_not_accept_remote_endpoint() -> None:
    with pytest.raises(ValueError):
        MuseModel(muse_local.MODEL_ID, "https://example.org/v1")
