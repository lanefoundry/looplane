import pytest

from looplane.agent.tool_search import SEARCH, plan, visible
from looplane.contracts import Limits, ModelTurn, TaskContract, ToolDefinition, VerificationCommand
from looplane.loop import AgentRunner
from looplane.models import ScriptedModel
from looplane.tool_modes import resolve_mode


def test_defaults_and_precedence(monkeypatch):
    monkeypatch.delenv("LOOPLANE_TOOL_SEARCH", raising=False)
    monkeypatch.delenv("LOOPLANE_TOOL_MODE", raising=False)
    assert resolve_mode("muse-local") == "balanced"
    assert resolve_mode("anthropic") == "full"
    monkeypatch.setenv("LOOPLANE_TOOL_SEARCH", "0")
    assert resolve_mode("muse-local") == "full"
    monkeypatch.setenv("LOOPLANE_TOOL_SEARCH", "1")
    assert resolve_mode("muse-local") == "fast"
    monkeypatch.setenv("LOOPLANE_TOOL_MODE", "balanced")
    assert resolve_mode("anthropic") == "balanced"
    assert resolve_mode("muse-local", "full") == "full"


@pytest.mark.parametrize(
    ("instruction", "expected"),
    [
        ("修正 seats.js，用 node 跑測試", set()),
        ("fix memory leak in cache", set()),
        ("請查詢記憶，看看上次做了什麼", {"recall_memory"}),
        ("Remember my preference", {"save_memory"}),
        ("請用子代理查官方文件", {"agent", "web_search", "web_fetch"}),
        ("Call recall_memory", {"recall_memory"}),
        ("檢查 GitHub PR #23", {"mcp__github__pull_request_read"}),
        ("查 Issue #17", {"mcp__github__get_issue"}),
        ("Call mcp__other__get_issue", {"mcp__other__get_issue"}),
    ],
)
def test_balanced_preload(instruction, expected):
    names = [
        "read_file",
        "recall_memory",
        "save_memory",
        "agent",
        "web_search",
        "web_fetch",
        "mcp__github__pull_request_read",
        "mcp__github__get_issue",
        "mcp__other__get_issue",
    ]
    definitions = tuple(ToolDefinition(name=name) for name in names) + (SEARCH,)
    assert {t.name for t in visible(definitions, [], plan(instruction))} == expected | {
        "tool_search",
        "read_file",
    }


@pytest.mark.parametrize(
    ("mode", "first"),
    [
        ("fast", {"tool_search"}),
        ("balanced", {"tool_search", "recall_memory"}),
        ("full", {"recall_memory", "save_memory"}),
    ],
)
async def test_first_native_request(tiny_bug_repo, tmp_path, mode, first):
    task = TaskContract(
        repository=tiny_bug_repo,
        instruction="查詢記憶，找出上次的對話",
        allowed_paths=("src/**",),
        verification=(VerificationCommand(name="check", argv=("true",)),),
        limits=Limits(max_steps=1),
    )
    model = ScriptedModel([ModelTurn(content="Done.")])
    await AgentRunner(
        task=task,
        model=model,
        tool_mode=mode,
        run_root=tmp_path / "runs",
        allow_unsafe_local_exec=True,
    ).run()
    messages, tools = model.calls[0]
    assert {t.name for t in tools} & {"recall_memory", "save_memory", "tool_search"} == first
    for name in first:
        assert name in messages[0].content


def test_registry_order_and_optional_preloads_keep_core_stable():
    tools = tuple(
        ToolDefinition(name=name)
        for name in ("web_search", "read_file", "agent", "list_files", "shell", "web_fetch")
    ) + (SEARCH,)
    base = visible(tools, ())
    preload = plan("請用子代理查官方文件")
    loaded = visible(tools, (), preload)
    assert loaded == visible(tuple(reversed(tools)), (), preload)
    assert loaded[: len(base) - 1] == base[:-1]
    assert loaded[-1] == base[-1] == SEARCH
    assert [t.name for t in loaded] == [
        "list_files",
        "read_file",
        "shell",
        "agent",
        "web_fetch",
        "web_search",
        "tool_search",
    ]
