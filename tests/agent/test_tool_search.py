import json

import pytest

from looplane.agent.tool_search import SEARCH, search, visible
from looplane.approvals import ToolEffect, effect_for_tool_definition
from looplane.contracts import (
    Limits,
    Message,
    ModelTurn,
    TaskContract,
    ToolCall,
    ToolDefinition,
    ToolObservation,
    VerificationCommand,
)
from looplane.loop import AgentRunner
from looplane.models import ScriptedModel


def query(text):
    return ToolCall(name="tool_search", arguments={"query": text})


def test_search_does_not_grant_permissions_or_restore_stale_tools():
    tool = ToolDefinition(name="mcp__a__write", description="publish article")
    old = (SEARCH, tool)
    hit = search(query("article"), old)
    assert visible(old, []) == (SEARCH,)
    assert visible(old, [Message(role="user", content=hit.content)]) == (SEARCH,)
    assert visible(old, [hit]) == old
    assert visible((SEARCH,), [hit]) == (SEARCH,)
    assert visible(old, [hit.model_copy(update={"content": "truncated"})]) == (SEARCH,)
    assert visible(old, [hit.model_copy(update={"ok": False, "error": "denied"})]) == (SEARCH,)
    assert effect_for_tool_definition(tool.name, tool) == ToolEffect.EXECUTE
    with pytest.raises(ValueError):
        effect_for_tool_definition("tool_search", None)


def test_search_is_bounded_and_prioritizes_exact_names():
    tools = tuple(ToolDefinition(name=f"mcp__a__tool{i}") for i in range(10))
    assert len(json.loads(search(query("MCP"), tools).content)) == 5
    assert json.loads(search(query("mcp__a__tool9"), tools).content) == [tools[-1].name]
    assert json.loads(search(query("nothing"), tools).content) == []
    for value in ["", " ", 7, "a" * 129]:
        assert not search(query(value), tools).ok


@pytest.mark.parametrize("enabled", [True, False])
async def test_native_search_opt_in(tiny_bug_repo, tmp_path, monkeypatch, enabled):
    monkeypatch.setenv("LOOPLANE_TOOL_SEARCH", str(int(enabled)))
    task = TaskContract(
        repository=tiny_bug_repo,
        instruction="Check available memory tools",
        allowed_paths=("src/**",),
        verification=(VerificationCommand(name="check", argv=("true",)),),
        limits=Limits(max_steps=3),
    )
    turns = [ModelTurn(content="Done.")]
    if enabled:
        turns.insert(0, ModelTurn(tool_calls=(query("recall_memory"),)))
    model = ScriptedModel(turns)
    await AgentRunner(
        task=task, model=model, run_root=tmp_path / "runs", allow_unsafe_local_exec=True
    ).run()
    first = {t.name for t in model.calls[0][1]}
    assert {"shell", "read_file", "replace_text"} <= first
    assert ("tool_search" in first) == enabled
    assert ("recall_memory" in first) != enabled
    if enabled:
        messages, tools = model.calls[1]
        assert "recall_memory" in {t.name for t in tools}
        assert any(
            isinstance(item, ToolObservation) and item.ok and item.name == "tool_search"
            for item in messages
        )


def test_discoveries_append_and_compaction_returns_to_core():
    from looplane.muse_model import _compact_prompt
    from looplane.prompts import build_coding_agent_system_prompt, render_tool_prompt_context

    tools = (
        ToolDefinition(name="web_search"),
        ToolDefinition(name="read_file", description="Read a file"),
        ToolDefinition(name="recall_memory"),
        SEARCH,
    )
    base = visible(tools, [])
    hits = [search(query("memory"), tools), search(query("web"), tools)]
    expanded = visible(tools, hits)
    assert expanded == (*base, tools[2], tools[0])
    assert visible(tools, hits[1:]) == (*base, tools[0])
    system = Message(
        role="system",
        content=build_coding_agent_system_prompt(tool_context=render_tool_prompt_context(base)),
    )
    assert _compact_prompt([system], base) == _compact_prompt([system], expanded)
