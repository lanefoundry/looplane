"""MCP discovery ownership independent of tool dispatch and process execution."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol

from looplane.contracts import ToolDefinition

if TYPE_CHECKING:
    from looplane.mcp_client import NativeMcpServerConfig


class McpClient(Protocol):
    """Client operations consumed by discovery and the executor's MCP dispatch."""

    @property
    def config(self) -> NativeMcpServerConfig: ...

    def tool_definitions(self, *, timeout_seconds: float = 10.0) -> tuple[ToolDefinition, ...]: ...

    def close(self) -> None: ...

    def call_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        timeout_seconds: float = 30.0,
    ) -> tuple[bool, str, str | None]: ...

    def list_resources(self, *, timeout_seconds: float = 10.0) -> str: ...

    def read_resource(self, uri: str, *, timeout_seconds: float = 30.0) -> str: ...

    def list_prompts(self, *, timeout_seconds: float = 10.0) -> str: ...

    def get_prompt(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        timeout_seconds: float = 30.0,
    ) -> str: ...


@dataclass(frozen=True)
class McpToolNames:
    """Existing namespace functions supplied without importing concrete clients."""

    resource: Callable[[str, str], str]
    prompt: Callable[[str, str], str]
    split_tool: Callable[[str], tuple[str, str] | None]


McpServerState = Literal["ready", "failed", "needs-auth"]

# Failed servers are retried with exponential backoff instead of on every step.
_RETRY_BASE_SECONDS = 15.0
_RETRY_MAX_SECONDS = 300.0
_NEEDS_AUTH_MARKERS = (
    "HTTP 401",
    "HTTP 403",
    "token env var",
    "access token",
    "is not set",
    "is unset",
)


@dataclass(frozen=True)
class McpServerStatus:
    """Last discovery outcome for one configured server."""

    name: str
    state: McpServerState
    tools: int = 0
    detail: str = ""

    def as_event(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.state,
            "tools": self.tools,
            "detail": self.detail,
        }


def classify_mcp_failure(error: BaseException) -> McpServerState:
    message = str(error)
    return "needs-auth" if any(marker in message for marker in _NEEDS_AUTH_MARKERS) else "failed"


class McpBridge:
    """Own configured clients, discovery definitions and live dispatch mappings.

    Construction consumes the client factory without retaining it, so a bound
    executor construction method does not make this owner retain its executor.
    Discovery isolates each server: one that fails to start is recorded in
    :attr:`statuses`, skipped, and retried with backoff, so it cannot break the
    run. Servers marked ``required`` still propagate their error.
    """

    def __init__(
        self,
        configs: Sequence[NativeMcpServerConfig],
        *,
        client_factory: Callable[[NativeMcpServerConfig], McpClient],
        names: McpToolNames,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.configs = tuple(configs)
        self.names = names
        self.clients: dict[str, McpClient] = {
            config.name: client_factory(config) for config in self.configs
        }
        self.tools: dict[str, tuple[McpClient, str]] = {}
        self.resource_tools: dict[str, tuple[McpClient, str]] = {}
        self.prompt_tools: dict[str, tuple[McpClient, str]] = {}
        self.definitions: tuple[ToolDefinition, ...] = ()
        self.statuses: dict[str, McpServerStatus] = {}
        self._clock = clock
        self._retry_at: dict[str, float] = {}
        self._failures: dict[str, int] = {}

    def clear_routes(self) -> None:
        self.tools.clear()
        self.resource_tools.clear()
        self.prompt_tools.clear()

    def discover(self) -> tuple[ToolDefinition, ...]:
        self.clear_routes()
        definitions: list[ToolDefinition] = []
        now = self._clock()
        for name, client in self.clients.items():
            if now < self._retry_at.get(name, 0.0):
                continue
            config = client.config
            try:
                discovered = client.tool_definitions(timeout_seconds=config.startup_timeout_sec)
            except Exception as exc:
                if config.required:
                    raise
                self._record_failure(client, exc, now)
                continue
            self._failures.pop(name, None)
            self._retry_at.pop(name, None)
            definitions.extend(self.bridge_definitions(client))
            enabled = 0
            for definition in discovered:
                split = self.names.split_tool(definition.name)
                if split is None:
                    continue
                _server, remote_tool = split
                if not config.tool_enabled(remote_tool):
                    continue
                self.tools[definition.name] = (client, remote_tool)
                definitions.append(definition)
                enabled += 1
            self.statuses[name] = McpServerStatus(name, "ready", tools=enabled)
        self.definitions = tuple(definitions)
        return self.definitions

    def _record_failure(self, client: McpClient, error: BaseException, now: float) -> None:
        name = client.config.name
        failures = self._failures.get(name, 0) + 1
        self._failures[name] = failures
        delay = min(_RETRY_BASE_SECONDS * 2 ** (failures - 1), _RETRY_MAX_SECONDS)
        self._retry_at[name] = now + delay
        with contextlib.suppress(Exception):
            client.close()
        self.statuses[name] = McpServerStatus(
            name, classify_mcp_failure(error), detail=str(error)[:500]
        )

    def reconnect(self, name: str | None = None) -> None:
        """Forget failures and close connections so the next discovery retries now."""

        for server, client in self.clients.items():
            if name is not None and server != name:
                continue
            self._failures.pop(server, None)
            self._retry_at.pop(server, None)
            with contextlib.suppress(Exception):
                client.close()

    def close(self) -> None:
        for client in self.clients.values():
            client.close()

    def bridge_definitions(self, client: McpClient) -> tuple[ToolDefinition, ...]:
        server_name = client.config.name
        resource_list = self.names.resource(server_name, "list")
        resource_read = self.names.resource(server_name, "read")
        prompt_list = self.names.prompt(server_name, "list")
        prompt_get = self.names.prompt(server_name, "get")
        self.resource_tools[resource_list] = (client, "list")
        self.resource_tools[resource_read] = (client, "read")
        self.prompt_tools[prompt_list] = (client, "list")
        self.prompt_tools[prompt_get] = (client, "get")
        return (
            ToolDefinition(
                name=resource_list,
                description=f"List MCP resources exposed by server {server_name!r}.",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                read_only=True,
                concurrency_safe=True,
            ),
            ToolDefinition(
                name=resource_read,
                description=f"Read one MCP resource URI from server {server_name!r}.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "uri": {
                            "type": "string",
                            "minLength": 1,
                            "description": "MCP resource URI returned by the server.",
                        }
                    },
                    "required": ["uri"],
                    "additionalProperties": False,
                },
                read_only=True,
                concurrency_safe=True,
            ),
            ToolDefinition(
                name=prompt_list,
                description=f"List MCP prompts exposed by server {server_name!r}.",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                read_only=True,
                concurrency_safe=True,
            ),
            ToolDefinition(
                name=prompt_get,
                description=f"Get one MCP prompt from server {server_name!r}.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "minLength": 1},
                        "arguments": {
                            "type": "object",
                            "additionalProperties": True,
                            "default": {},
                        },
                    },
                    "required": ["name"],
                    "additionalProperties": False,
                },
                read_only=True,
                concurrency_safe=True,
            ),
        )
