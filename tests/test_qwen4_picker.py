"""Local Qwen4 discovery, routing and provider isolation without model weights."""

import pytest
from textual.widgets import Button, Static

from looplane import model_catalog, muse_local, qwen4_local
from looplane.cli_config import CliConfig, load_cli_config
from looplane.commands import bootstrap, onboarding
from looplane.contracts import RunResult, RunStatus
from looplane.local_models import LOCAL_MODELS
from looplane.qwen4_model import Qwen4Model
from looplane.tool_modes import resolve_mode
from looplane.tui import InlineSelectorBlock, MessageComposer, TimelineEntry, looplaneApp

QWEN = CliConfig(runtime="looplane-agent", provider="qwen4-local", model=qwen4_local.MODEL_ID)
REMOTE = CliConfig(
    runtime="looplane-agent",
    provider="openai-compatible",
    model="remote",
    api_url="https://example.org/v1",
)


def test_discovery(monkeypatch):
    monkeypatch.setattr(qwen4_local, "installed", lambda: False)
    assert "qwen4-local" not in dict(onboarding.onboarding_providers())
    monkeypatch.setattr(qwen4_local, "installed", lambda: True)
    assert "qwen4-local" in dict(onboarding.onboarding_providers())
    assert (
        onboarding._choose_model(provider="qwen4-local", current="old", ollama_models=())
        == QWEN.model
    )
    assert resolve_mode(QWEN.provider) == "balanced"


async def test_fixed_endpoint(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.org/v1")
    assert not bootstrap._credential_hint("qwen4-local")

    def build(endpoint):
        return bootstrap._model_from_env(
            provider="qwen4-local",
            model=qwen4_local.MODEL_ID,
            base_url=endpoint,
            tool_calling=True,
            allow_custom_provider_endpoint=True,
            services=None,
        )

    with pytest.raises(ValueError):
        build("https://example.org/v1")
    model = build(None)
    try:
        assert isinstance(model, Qwen4Model)
        assert model.provider_name == "qwen4-local"
    finally:
        await model.aclose()


@pytest.fixture
def make_app(tmp_path, monkeypatch):
    async def refresh(provider):
        return ()

    monkeypatch.setattr(model_catalog, "refresh", refresh)
    monkeypatch.setattr(muse_local, "installed", lambda: True)
    monkeypatch.setattr(qwen4_local, "installed", lambda: True)

    def make(config):
        return looplaneApp(
            repository=tmp_path,
            config=config,
            providers=onboarding.onboarding_providers(),
            runtime_models={
                "looplane-agent": tuple(
                    (m.label, m.key) for m in LOCAL_MODELS.values() if m.installed()
                )
            },
            runner_factory=lambda *_: None,
        )

    return make


async def test_credentials_free_setup(make_app):
    app = make_app(CliConfig())
    async with app.run_test(size=(120, 38)) as pilot:
        await pilot.pause()
        await pilot.click("#overview-qwen4-local")
        await pilot.pause()
        assert not app.screen.query_one("#connection-next", Button).display
        await pilot.click("#connection-save")
        await pilot.pause()
        assert app.config == load_cli_config() == QWEN


async def test_switch_between_locals_and_back(make_app):
    app = make_app(REMOTE)
    async with app.run_test(size=(120, 38)) as pilot:
        for command, search, expected in (
            ("/model", "qwen4", QWEN),
            (
                "/model",
                "muse",
                CliConfig(
                    runtime="looplane-agent", provider="muse-local", model=muse_local.MODEL_ID
                ),
            ),
            ("/provider", "qwen4", QWEN),
            ("/model", "back", REMOTE),
        ):
            app.query_one("#task", MessageComposer).load_text(command)
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press(*search, "enter")
            await pilot.pause()
            assert app.config == load_cli_config() == expected


async def test_missing_weights_preserve_previous_route(make_app, monkeypatch):
    monkeypatch.setattr(qwen4_local, "installed", lambda: False)
    app = make_app(REMOTE)
    async with app.run_test(size=(120, 38)) as pilot:
        app.query_one("#task", MessageComposer).load_text("/model qwen4")
        await pilot.press("enter")
        await pilot.pause()
        assert "LOOPLANE_QWEN4_MODEL" in app.query_one("#status", Static).render().plain
        assert app.config == REMOTE


async def test_qwen4_thinking_does_not_change_shared_setting(make_app):
    app = make_app(QWEN)
    async with app.run_test(size=(110, 38)) as pilot:
        app.query_one("#task", MessageComposer).load_text("/thinking medium")
        await pilot.press("enter")
        await pilot.pause()
        assert (
            "/thinking [off|low|high|xhigh|default]"
            in app.query_one("#status", Static).render().plain
        )
        assert app.config == QWEN


async def test_qwen4_thinking_selector_fast_and_preferences(make_app):
    app = make_app(QWEN)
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

    app.runner_factory = factory
    async with app.run_test(size=(110, 38)) as pilot:

        async def submit(text):
            app.query_one("#task", MessageComposer).load_text(text)
            await pilot.press("enter")
            await pilot.pause()

        await submit("/thinking")
        options = app.query_one(InlineSelectorBlock)._all_options
        assert [(o.value, o.selected) for o in options] == [
            ("off", True),
            ("low", False),
            ("high", False),
            ("xhigh", False),
        ]
        await pilot.press(*"xhigh", "enter")
        await pilot.pause()
        await submit("/tools-mode fast")
        await submit("/status")
        status = [item for item in app.query(TimelineEntry) if item.title == "Status"][-1]
        assert "thinking xhigh" in (status.detail or "")
        await submit("Inspect")
        assert (requests[-1].thinking_level, requests[-1].tool_mode) == ("xhigh", "fast")
        await submit("/thinking default")
        await submit("Reset")
        assert requests[-1].thinking_level == "off"
        await submit("/thinking low")
        await submit("Compare")
        assert requests[-1].thinking_level == "low"
        await submit("/thinking off")
        await submit("Review")
        assert requests[-1].thinking_level == "off"
        await submit("/thinking high")
        await submit("Analyze")
        assert requests[-1].thinking_level == "high"
        assert app.config.thinking_level == QWEN.thinking_level
        await submit("/model muse")
        await submit("Verify")
        assert requests[-1].thinking_level == "low"
        await submit("/model qwen4")
        await submit("Check")
        assert requests[-1].thinking_level == "high"
        assert app.config == load_cli_config()

    app = make_app(load_cli_config())
    async with app.run_test(size=(110, 38)) as pilot:
        assert app._local_effort == "high"
        await submit("/model muse")
        await submit("/tools-mode fast")
        await submit("/thinking medium")
        assert app._effective_thinking_level("fast") == "low"
        assert app._effective_thinking_level("balanced") == "medium"
        await submit("/model qwen4")
        await submit("/thinking default")
        assert app._local_effort is None
        assert load_cli_config().model_thinking_levels == {"muse-local/glimmer_1_5": "medium"}


async def test_save_failure_keeps_previous_level(make_app):
    from dataclasses import replace

    app = make_app(QWEN)

    async def fail(config):
        raise OSError("Read only")

    app._dependencies = replace(app._dependencies, save_config=fail)
    async with app.run_test(size=(110, 38)) as pilot:
        app.query_one("#task", MessageComposer).load_text("/thinking high")
        await pilot.press("enter")
        await pilot.pause()
        assert "Could not save" in app.query_one("#status", Static).render().plain
        assert app.config == QWEN
