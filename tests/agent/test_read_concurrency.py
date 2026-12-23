import asyncio
from unittest.mock import AsyncMock

import pytest

from looplane.agent import tool_scheduler as scheduler
from looplane.agent.ports import PreparedToolCall
from looplane.approvals import ApprovalDecision, ToolEffect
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


def reads(n):
    return [
        PreparedToolCall(
            ToolCall(name="read_file", tool_call_id=str(i)),
            ApprovalDecision.ALLOW_ONCE,
            ToolEffect.READ,
            None,
        )
        for i in range(n)
    ]


def success(prepared):
    return ToolObservation(tool_call_id=prepared.call.tool_call_id, name="read_file", ok=True)


async def test_rolling_limit_keeps_order(monkeypatch):
    monkeypatch.setattr(scheduler, "_MAX_PARALLEL_READS", 2)
    started = []
    last = asyncio.Event()

    async def execute(prepared, *, deadline):
        index = prepared.call.tool_call_id
        started.append(index)
        if index == "0":
            await last.wait()
        elif index == "1":
            await asyncio.sleep(0)
            assert started == ["0", "1"]
        else:
            last.set()
        return success(prepared)

    observations = await asyncio.wait_for(
        scheduler.execute_read_only_batch(reads(3), execute=execute, emit=AsyncMock(), deadline=1),
        timeout=3,
    )
    assert [o.tool_call_id for o in observations] == ["0", "1", "2"]


async def test_stop_launching_after_request_cancel(monkeypatch):
    monkeypatch.setattr(scheduler, "_MAX_PARALLEL_READS", 2)
    cancelled = asyncio.Event()
    started = []

    async def execute(prepared, *, deadline):
        started.append(prepared.call.tool_call_id)
        await asyncio.sleep(0)
        cancelled.set()
        return success(prepared)

    observations = await scheduler.execute_read_only_batch(
        reads(4), execute=execute, emit=AsyncMock(), deadline=1, cancel_requested=cancelled
    )
    assert started == ["0", "1"]
    assert [o.ok for o in observations] == [True, True, False, False]
    assert [o.tool_call_id for o in observations] == ["0", "1", "2", "3"]


async def test_exception_drains_active_reads(monkeypatch):
    monkeypatch.setattr(scheduler, "_MAX_PARALLEL_READS", 2)
    finished = set()

    async def execute(prepared, *, deadline):
        try:
            if prepared.call.tool_call_id == "1":
                raise RuntimeError("failure")
            await asyncio.Event().wait()
        finally:
            finished.add(prepared.call.tool_call_id)

    with pytest.raises(RuntimeError, match="failure"):
        await scheduler.execute_read_only_batch(
            reads(4), execute=execute, emit=AsyncMock(), deadline=1
        )
    assert finished == {"0", "1"}


async def test_checkpoint_once_per_batch(tiny_bug_repo, tmp_path, monkeypatch):
    task = TaskContract(
        repository=tiny_bug_repo,
        instruction="Inspect files.",
        allowed_paths=("src/**",),
        verification=(VerificationCommand(name="check", argv=("git", "diff", "--check")),),
        limits=Limits(max_steps=2),
    )
    calls = (
        ToolCall(name="list_files", arguments={"path": "src"}),
        ToolCall(name="read_file", arguments={"path": "src/tiny_python_bug/calculator.py"}),
    )
    model = ScriptedModel([ModelTurn(tool_calls=calls), ModelTurn(content="Done.")])
    runner = AgentRunner(task, model, tmp_path / "runs", allow_unsafe_local_exec=True)
    original = runner._checkpoint
    snapshots = []

    async def checkpoint(status, **metadata):
        if "last_tool" in metadata:
            snapshots.append(
                (
                    metadata["last_tool"],
                    [
                        m.tool_call_id
                        for m in runner._state.messages
                        if isinstance(m, ToolObservation)
                    ],
                )
            )
        await original(status, **metadata)

    monkeypatch.setattr(runner, "_checkpoint", checkpoint)
    result = await runner.run()
    assert result.status == "completed"
    assert snapshots == [("read_file", [c.tool_call_id for c in calls])]
