"""Optional tool discovery for the native agent. Never used for authorization."""

import json
import re
from collections.abc import Sequence

from looplane.contracts import ConversationItem, ToolCall, ToolDefinition, ToolObservation

_CORE_ORDER = (
    "list_files",
    "read_file",
    "search_text",
    "replace_text",
    "create_file",
    "apply_patch",
    "shell",
    "git_diff",
    "invoke_skill",
    "yield_result",
    "publish_changes",
)
_CORE = frozenset(_CORE_ORDER)

SEARCH = ToolDefinition(
    name="tool_search",
    description=(
        "Find additional tools by name or keyword (web, HTTP, memory, agent, "
        "transaction, program, MCP). Matching tools become available next turn. "
        "Search does not execute tools or grant permission."
    ),
    read_only=True,
    input_schema={
        "type": "object",
        "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 128}},
        "required": ["query"],
        "additionalProperties": False,
    },
)


# Match task intent only, never repository content, memories, or tool output.
_INTENTS = (
    (
        r"網搜|上網|網路搜尋|查網路|搜尋網頁|查官方文件|"
        r"\b(?:web search|search the web|look up online)\b",
        ("web_search", "web_fetch"),
    ),
    (r"https?://|讀取網頁|抓取網頁|\bfetch url\b", ("web_fetch",)),
    (r"呼叫\s*api|發送\s*http|\b(?:http request|call the api)\b", ("http_request",)),
    (
        r"之前的對話|上次的對話|查詢記憶|搜尋記憶|查記憶|上次做了|回憶|"
        r"\b(?:recall|memories|previous session)\b",
        ("recall_memory",),
    ),
    (r"記住|存入記憶|\bremember\b", ("save_memory",)),
    (r"子代理|多代理|多\s*agent|\b(?:sub-?agents?|multi-agent|delegate)\b", ("agent",)),
)


def plan(instruction: str) -> frozenset[str]:
    """Select likely tools once per turn, without an extra model call."""
    text = instruction.casefold()
    names = set(re.findall(r"[a-z][a-z0-9]*_[a-z0-9_-]+", text))
    for pattern, tools in _INTENTS:
        if re.search(pattern, text):
            names.update(tools)
    # Match common GitHub MCP operations without loading an entire server.
    if re.search(r"\bgithub\b|\bpr\s*#?\d+|\bissue\s*#?\d+", text):
        if re.search(r"pull request|\bpr\b|合併請求", text):
            names.update(("get_pull_request", "pull_request_read"))
        if "issue" in text:
            names.update(("get_issue", "issue_read"))
    return frozenset(names)


def visible(
    definitions: tuple[ToolDefinition, ...],
    messages: Sequence[ConversationItem],
    preload: frozenset[str] = frozenset(),
) -> tuple[ToolDefinition, ...]:
    """Restore only names from successful searches, always using live definitions."""
    initial = _CORE | preload | {SEARCH.name}

    def selected(tool: ToolDefinition) -> bool:
        name = tool.name.casefold()
        if name in initial:
            return True
        prefix, _, operation = name.rpartition("__")
        return prefix.startswith("mcp__") and "github" in prefix and operation in preload

    # Keep the core prefix identical when optional providers reorder their tools.
    # Preloads follow the core and the discovery marker still ends the initial index.
    core = {t.name: t for t in definitions if t.name in _CORE}
    base = tuple(core[name] for name in _CORE_ORDER if name in core)
    extra = sorted(
        (t for t in definitions if t.name not in _CORE and t.name != SEARCH.name and selected(t)),
        key=lambda t: t.name,
    )
    base = (*base, *extra, *(t for t in definitions if t.name == SEARCH.name))
    deferred = {t.name: t for t in definitions if not selected(t)}
    found: dict[str, ToolDefinition] = {}
    for item in messages:
        if not isinstance(item, ToolObservation) or item.name != SEARCH.name or not item.ok:
            continue
        try:
            matches = json.loads(item.content)
        except (ValueError, RecursionError):
            continue  # History may have been compacted.
        if isinstance(matches, list):
            for name in matches:
                if isinstance(name, str) and name in deferred:
                    found[name] = deferred[name]
    # Append in discovery order to keep the earlier schemas stable.
    return (*base, *found.values())


def search(call: ToolCall, definitions: Sequence[ToolDefinition]) -> ToolObservation:
    query = call.arguments.get("query")
    if (
        not isinstance(query, str)
        or not query.strip()
        or len(query) > 128
        or set(call.arguments) != {"query"}
    ):
        return ToolObservation(
            tool_call_id=call.tool_call_id,
            name=call.name,
            ok=False,
            error="Provide one nonempty query of at most 128 characters.",
        )
    term = query.strip().casefold()

    def rank(tool: ToolDefinition) -> int:
        name = tool.name.casefold()
        if name == term:
            return 0
        if term in name:
            return 1
        return 2 if term in tool.description.casefold() else 3

    candidates = [
        tool
        for tool in definitions
        if tool.name not in _CORE and tool.name != SEARCH.name and rank(tool) < 3
    ]
    matches = [tool.name for tool in sorted(candidates, key=rank)[:5]]
    return ToolObservation(
        tool_call_id=call.tool_call_id, name=call.name, ok=True, content=json.dumps(matches)
    )
