import json

import pytest

from looplane.approvals import ApprovalDecision, CallbackApprovalPolicy
from looplane.contracts import (
    Limits,
    ModelTurn,
    TaskContract,
    ToolCall,
    ToolObservation,
    VerificationCommand,
)
from looplane.loop import AgentRunner
from looplane.models import ScriptedModel

PATH = "src/tiny_python_bug/calculator.py"


class Local(ScriptedModel):
    provider_name = "muse-local"


def task(repo, instruction, paths=("src/**",)):
    return TaskContract(
        repository=repo,
        instruction=instruction,
        allowed_paths=paths,
        verification=(
            VerificationCommand(name="check", argv=("grep", "-F", "left + right", PATH)),
        ),
        limits=Limits(max_steps=2),
    )


@pytest.mark.parametrize("provider", ["muse-local", "qwen4-local"])
async def test_local_first_turn_can_edit_prefetched_file(
    tiny_bug_repo, tmp_path, monkeypatch, provider
):
    monkeypatch.setattr(Local, "provider_name", provider)
    model = Local(
        [
            ModelTurn(
                tool_calls=(
                    ToolCall(
                        name="replace_text",
                        arguments={
                            "path": PATH,
                            "old_text": "left - right",
                            "new_text": "left + right",
                        },
                    ),
                )
            ),
            ModelTurn(content="Fixed."),
        ]
    )
    runner = AgentRunner(
        task(tiny_bug_repo, f"Read {PATH}. Fix addition."),
        model,
        tmp_path / "runs",
        allow_unsafe_local_exec=True,
    )
    result = await runner.run()
    assert result.terminal_reason == "verified"
    assert len(model.calls) == 2
    messages = model.calls[0][0]
    read = next(x for x in messages if isinstance(x, ToolObservation))
    assert read.name == "read_file" and read.ok and "left - right" in read.content
    events = [
        json.loads(line)["event_type"]
        for line in (runner.run_dir / "events.jsonl").read_text().splitlines()
    ]
    assert (
        events.index("approval.resolved")
        < events.index("tool.completed")
        < events.index("model.requested")
    )


@pytest.mark.parametrize(
    "scenario", ["deny", "cancel", "scope", "large", "symlink", "other", "disabled"]
)
async def test_prefetch_boundaries(tiny_bug_repo, tmp_path, scenario, monkeypatch):
    if scenario == "disabled":
        monkeypatch.setenv("LOOPLANE_MUSE_PREFETCH", "0")
    model = (ScriptedModel if scenario == "other" else Local)([ModelTurn(content="Done.")])
    request = task(
        tiny_bug_repo, f"Read {PATH}", ("docs/**",) if scenario == "scope" else ("src/**",)
    )
    if scenario == "large":
        (tiny_bug_repo / PATH).write_text("hello" * 2000)
    if scenario == "symlink":
        (tiny_bug_repo / "src/link.py").symlink_to("tiny_python_bug/calculator.py")
        request = task(tiny_bug_repo, "Read src/link.py")
    seen = []

    def approve(req):
        seen.append(req)
        return {"deny": ApprovalDecision.DENY, "cancel": ApprovalDecision.CANCEL}.get(
            scenario, ApprovalDecision.ALLOW_ONCE
        )

    runner = AgentRunner(
        request,
        model,
        tmp_path / "runs",
        allow_unsafe_local_exec=True,
        allow_direct_repo_edit=True,
        approval_policy=CallbackApprovalPolicy(approve),
    )
    result = await runner.run()
    assert "tool.started" not in (runner.run_dir / "events.jsonl").read_text()
    if scenario == "cancel":
        assert result.status == "cancelled" and not model.calls
    else:
        assert model.calls and all(
            not isinstance(m, ToolObservation) or not m.ok for m in model.calls[0][0]
        )
    if scenario in ("deny", "cancel"):
        assert seen


@pytest.mark.parametrize(
    ("instruction", "mode", "text_only"),
    [
        ("說明 React useMemo 的使用時機", "balanced", True),
        ("你好", "fast", True),
        ("你好", "full", False),
        ("請檢查本專案 React useMemo 的使用時機", "balanced", False),
    ],
)
async def test_automatic_chat(tiny_bug_repo, tmp_path, instruction, mode, text_only):
    model = Local([ModelTurn(content="OK")])
    await AgentRunner(
        task(tiny_bug_repo, instruction),
        model,
        tmp_path / "runs",
        tool_mode=mode,
        allow_unsafe_local_exec=True,
    ).run()
    assert bool(model.calls[0][1]) != text_only
