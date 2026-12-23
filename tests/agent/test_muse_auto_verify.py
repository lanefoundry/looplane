"""Muse can finish with text while Looplane remains responsible for verification."""

import json
from pathlib import Path

import pytest

from looplane.approvals import ApprovalDecision, ApprovalReason, CallbackApprovalPolicy
from looplane.contracts import Limits, ModelTurn, TaskContract, ToolCall, VerificationCommand
from looplane.loop import AgentRunner
from looplane.models import ScriptedModel


class LocalScript(ScriptedModel):
    provider_name = "muse-local"


@pytest.mark.parametrize("scenario", ["pass", "deny", "repair"])
async def test_summary_triggers_approved_verification(tiny_bug_repo, tmp_path, scenario):
    path = "src/tiny_python_bug/calculator.py"

    def edit(old, new):
        return ModelTurn(
            tool_calls=(
                ToolCall(
                    name="replace_text", arguments={"path": path, "old_text": old, "new_text": new}
                ),
            )
        )

    task = TaskContract(
        repository=tiny_bug_repo,
        instruction="Fix addition.",
        allowed_paths=("src/**",),
        verification=(
            VerificationCommand(name="check", argv=("grep", "-F", "left + right", path)),
        ),
        limits=Limits(max_steps=5),
    )
    turns = [
        ModelTurn(tool_calls=(ToolCall(name="read_file", arguments={"path": path}),)),
        edit("left - right", "left * right" if scenario == "repair" else "left + right"),
        ModelTurn(content="Updated addition."),
    ]
    if scenario == "repair":
        turns.extend(
            [edit("left * right", "left + right"), ModelTurn(content="Corrected addition.")]
        )
    if scenario == "deny":
        turns.append(ModelTurn(content="Unable to verify."))

    approvals = []

    def approve(request):
        if request.reason == ApprovalReason.FINAL_VERIFICATION:
            approvals.append(request.command)
            if scenario == "deny":
                return ApprovalDecision.DENY if len(approvals) == 1 else ApprovalDecision.CANCEL
        return ApprovalDecision.ALLOW_ONCE

    model = LocalScript(turns)
    result = await AgentRunner(
        task,
        model,
        tmp_path / "runs",
        allow_unsafe_local_exec=True,
        approval_policy=CallbackApprovalPolicy(approve),
    ).run()
    events = [
        json.loads(line) for line in Path(result.artifacts["events"]).read_text().splitlines()
    ]
    assert approvals == [task.verification[0]] * (1 if scenario == "pass" else 2)
    assert len(model.calls) == len(turns)
    assert not any(
        e["event_type"] == "tool.started" and e["data"]["name"] == "shell" for e in events
    )
    started = [e for e in events if e["event_type"] == "verification.started"]
    if scenario == "deny":
        assert result.terminal_reason == "verification_cancelled"
        assert not started
        assert "verification denied by user" in model.calls[3][0][-1].content
    else:
        assert result.terminal_reason == "verified"
        assert len(started) == len(approvals)
        assert all(check.ok for check in result.verification)
        if scenario == "repair":
            assert "failed (exit 1)" in model.calls[3][0][-1].content
