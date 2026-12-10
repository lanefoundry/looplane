"""MCP setup helpers shared by ``looplane mcp`` and the TUI ``/mcp`` command.

Covers three setup chores: building one ``mcpServers`` entry from add-style
arguments, discovering servers the operator already configured for other
coding agents (Codex CLI, Claude Code, OpenCode) so they can be imported
instead of re-typed, and a one-line hint for servers that exist but will not
spawn. Allowlist persistence stays with the caller because the CLI and the TUI
own the CLI config differently.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from looplane.mcp_client import (
    MCP_CONFIG_FILE,
    McpError,
    NativeMcpServerConfig,
    effective_mcp_allowlist,
    load_all_mcp_server_configs,
    mcp_user_config_path,
    upsert_mcp_server,
)

EXTERNAL_SOURCES = ("codex", "claude", "opencode")
_SOURCE_LABELS = {"codex": "Codex", "claude": "Claude Code", "opencode": "OpenCode"}
_BEARER_ENV_REFERENCE = re.compile(
    r"^Bearer\s+(?:\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)|"
    r"\{env:([A-Za-z_][A-Za-z0-9_]*)\})$"
)
_INTERPOLATION_MARKERS = ("${", "{env:", "{file:")
_OPENCODE_ENV_REFERENCE = re.compile(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}")


class McpSetupError(ValueError):
    """User-facing MCP setup failure (bad arguments or unreadable config)."""


@dataclass(frozen=True)
class ExternalMcpServer:
    """One MCP server found in another agent's configuration."""

    name: str
    source: str
    path: Path
    payload: dict[str, Any] | None
    skipped_reason: str | None = None
    notes: tuple[str, ...] = field(default=())

    @property
    def importable(self) -> bool:
        return self.payload is not None

    @property
    def source_label(self) -> str:
        return _SOURCE_LABELS.get(self.source, self.source)


@dataclass(frozen=True)
class McpImportResult:
    imported: tuple[ExternalMcpServer, ...]
    already_configured: tuple[str, ...]
    skipped: tuple[ExternalMcpServer, ...]
    unknown: tuple[str, ...]
    path: Path


def parse_key_values(items: Iterable[str], *, kind: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for item in items:
        key, separator, value = item.partition("=")
        if not separator or not key.strip():
            raise McpSetupError(f"--{kind} entries must look like KEY=VALUE, got {item!r}")
        values[key.strip()] = value
    return values


def build_server_payload(
    *,
    url: str | None,
    command: Sequence[str],
    env: Mapping[str, str] | None = None,
    headers: Mapping[str, str] | None = None,
    bearer_token_env_var: str | None = None,
) -> dict[str, Any]:
    """Build one ``mcpServers`` entry from add-style arguments."""

    payload: dict[str, Any] = {}
    if url is not None:
        if command:
            raise McpSetupError("pass either --url or a command after --, not both")
        if env:
            raise McpSetupError("--env only applies to stdio servers")
        payload["url"] = url
        if bearer_token_env_var is not None:
            payload["bearerTokenEnvVar"] = bearer_token_env_var
    else:
        if not command:
            raise McpSetupError(
                "provide --url <url> for a remote server, or -- <command> [args...] for a local one"
            )
        if headers:
            raise McpSetupError("--header only applies to --url servers")
        if bearer_token_env_var is not None:
            raise McpSetupError("--bearer-token-env-var only applies to --url servers")
        payload["command"] = command[0]
        if len(command) > 1:
            payload["args"] = list(command[1:])
    if env:
        payload["env"] = dict(env)
    if headers:
        payload["headers"] = dict(headers)
    return payload


def parse_add_arguments(tokens: Sequence[str]) -> tuple[str, dict[str, Any]]:
    """Parse TUI ``/mcp add`` tokens into ``(name, payload)``.

    Accepted forms mirror the CLI: ``NAME URL`` or ``NAME --url URL`` for remote
    servers, and ``NAME -- COMMAND [ARGS...]`` for stdio servers, with optional
    ``--env K=V``, ``--header K=V`` and ``--bearer-token-env-var VAR``.
    """

    if not tokens:
        raise McpSetupError("usage: /mcp add <name> <url> | /mcp add <name> -- <command> [args...]")
    name, rest = tokens[0], list(tokens[1:])
    url: str | None = None
    command: list[str] = []
    env_items: list[str] = []
    header_items: list[str] = []
    bearer: str | None = None
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "--":
            command = rest[index + 1 :]
            break
        if token in {"--url", "--env", "--header", "--bearer-token-env-var"}:
            if index + 1 >= len(rest):
                raise McpSetupError(f"{token} needs a value")
            value = rest[index + 1]
            if token == "--url":
                url = value
            elif token == "--env":
                env_items.append(value)
            elif token == "--header":
                header_items.append(value)
            else:
                bearer = value
            index += 2
            continue
        if url is None and token.startswith(("https://", "http://")):
            url = token
            index += 1
            continue
        raise McpSetupError(f"unexpected argument {token!r}; put stdio commands after --")
    payload = build_server_payload(
        url=url,
        command=command,
        env=parse_key_values(env_items, kind="env"),
        headers=parse_key_values(header_items, kind="header"),
        bearer_token_env_var=bearer,
    )
    validate_server_payload(name, payload)
    return name, payload


def validate_server_payload(name: str, payload: Mapping[str, Any]) -> None:
    try:
        NativeMcpServerConfig(name=name, **dict(payload))
    except ValidationError as exc:
        messages = "; ".join(error["msg"].removeprefix("Value error, ") for error in exc.errors())
        raise McpSetupError(f"invalid MCP server {name!r}: {messages}") from exc


def config_path_for_scope(repository: Path, scope: str) -> Path:
    if scope == "project":
        return repository / MCP_CONFIG_FILE
    if scope == "user":
        return mcp_user_config_path()
    raise McpSetupError(f"scope must be project or user, got {scope!r}")


# --- discovery of servers configured for other agents ---------------------


def codex_config_path() -> Path:
    home = os.environ.get("CODEX_HOME")
    return (Path(home) if home else Path.home() / ".codex") / "config.toml"


def claude_config_path() -> Path:
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(config_dir) / ".claude.json" if config_dir else Path.home() / ".claude.json"


def opencode_config_paths() -> tuple[Path, ...]:
    root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "opencode"
    return tuple(root / name for name in ("opencode.json", "opencode.jsonc", "config.json"))


def _strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments plus trailing commas outside strings."""

    out: list[str] = []
    index = 0
    in_string = False
    while index < len(text):
        char = text[index]
        if in_string:
            out.append(char)
            if char == "\\" and index + 1 < len(text):
                out.append(text[index + 1])
                index += 2
                continue
            if char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            index += 1
            continue
        if text.startswith("//", index):
            newline = text.find("\n", index)
            index = len(text) if newline < 0 else newline
            continue
        if text.startswith("/*", index):
            end = text.find("*/", index + 2)
            index = len(text) if end < 0 else end + 2
            continue
        out.append(char)
        index += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def _bearer_env_var(headers: dict[str, str]) -> str | None:
    """Turn ``Authorization: Bearer ${VAR}`` into a looplane bearerTokenEnvVar."""

    for key in list(headers):
        if key.lower() != "authorization":
            continue
        match = _BEARER_ENV_REFERENCE.match(headers[key].strip())
        if match:
            del headers[key]
            return next(group for group in match.groups() if group)
    return None


def _has_interpolation(value: Any) -> bool:
    if isinstance(value, str):
        return any(marker in value for marker in _INTERPOLATION_MARKERS)
    if isinstance(value, Mapping):
        return any(_has_interpolation(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_interpolation(item) for item in value)
    return False


def _string_map(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {str(key): str(item) for key, item in value.items()}


def _finish(
    name: str,
    source: str,
    path: Path,
    payload: dict[str, Any] | None,
    *,
    skipped: str | None = None,
    notes: Sequence[str] = (),
    interpolates_everywhere: bool = True,
) -> ExternalMcpServer:
    if payload is not None and skipped is None:
        headers = payload.get("headers")
        if isinstance(headers, dict):
            bearer = _bearer_env_var(headers)
            if bearer is not None:
                payload["bearerTokenEnvVar"] = bearer
            if not headers:
                payload.pop("headers")
        # looplane expands ${VAR} in env and headers at spawn time; OpenCode's
        # {env:VAR} is rewritten to that form. Anywhere else stays unsupported.
        for key in ("env", "headers"):
            values = payload.get(key)
            if isinstance(values, dict):
                payload[key] = {
                    item_key: _OPENCODE_ENV_REFERENCE.sub(r"${\1}", item)
                    for item_key, item in values.items()
                }
        expandable = {key: payload[key] for key in ("env", "headers") if key in payload}
        others = {key: value for key, value in payload.items() if key not in expandable}
        # Codex never interpolates config, so a ``${..}`` in its args is shell
        # syntax for the spawned command (e.g. ``bash -lc``) and copies verbatim.
        if interpolates_everywhere and _has_interpolation(others):
            skipped = "uses ${VAR} interpolation in command, args, or url"
        elif any("{file:" in item for values in expandable.values() for item in values.values()):
            skipped = "uses {file:...} substitution looplane does not support"
        else:
            try:
                validate_server_payload(name, payload)
            except McpSetupError as exc:
                skipped = str(exc).removeprefix(f"invalid MCP server {name!r}: ")
    if skipped is not None:
        payload = None
    return ExternalMcpServer(name, source, path, payload, skipped, tuple(notes))


def _from_codex(path: Path) -> list[ExternalMcpServer]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    servers = data.get("mcp_servers")
    if not isinstance(servers, Mapping):
        return []
    found: list[ExternalMcpServer] = []
    for name, raw in servers.items():
        if not isinstance(raw, Mapping):
            continue
        name = str(name)
        notes: list[str] = []
        if raw.get("enabled") is False:
            found.append(_finish(name, "codex", path, None, skipped="disabled in Codex"))
            continue
        if raw.get("cwd"):
            found.append(
                _finish(name, "codex", path, None, skipped="uses cwd, which looplane cannot set")
            )
            continue
        payload: dict[str, Any] = {}
        if raw.get("url"):
            payload["url"] = str(raw["url"])
            headers = _string_map(raw.get("http_headers"))
            # Codex env_http_headers maps a header to the env var holding its value.
            for header, variable in _string_map(raw.get("env_http_headers")).items():
                headers.setdefault(header, f"${{{variable}}}")
            if headers:
                payload["headers"] = headers
            if raw.get("bearer_token_env_var"):
                payload["bearerTokenEnvVar"] = str(raw["bearer_token_env_var"])
        elif raw.get("command"):
            payload["command"] = str(raw["command"])
            args = raw.get("args")
            if isinstance(args, list) and args:
                payload["args"] = [str(arg) for arg in args]
            env = _string_map(raw.get("env"))
            # Codex env_vars forwards named variables from the parent environment.
            forwarded = raw.get("env_vars")
            if isinstance(forwarded, list):
                for variable in forwarded:
                    env.setdefault(str(variable), f"${{{variable}}}")
            if env:
                payload["env"] = env
        else:
            found.append(_finish(name, "codex", path, None, skipped="no command or url"))
            continue
        found.append(
            _finish(name, "codex", path, payload, notes=notes, interpolates_everywhere=False)
        )
    return found


def _claude_entry(name: str, raw: Mapping[str, Any], path: Path) -> ExternalMcpServer:
    kind = str(raw.get("type") or ("http" if raw.get("url") else "stdio"))
    if kind == "sse":
        return _finish(name, "claude", path, None, skipped="SSE transport is not supported")
    payload: dict[str, Any] = {}
    if kind == "http":
        payload["url"] = str(raw.get("url", ""))
        headers = _string_map(raw.get("headers"))
        if headers:
            payload["headers"] = headers
    else:
        payload["command"] = str(raw.get("command", ""))
        args = raw.get("args")
        if isinstance(args, list) and args:
            payload["args"] = [str(arg) for arg in args]
        env = _string_map(raw.get("env"))
        if env:
            payload["env"] = env
    return _finish(name, "claude", path, payload)


def _from_claude(path: Path, repository: Path) -> list[ExternalMcpServer]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, Mapping):
        return []
    merged: dict[str, Mapping[str, Any]] = {}
    servers = data.get("mcpServers")
    if isinstance(servers, Mapping):
        merged.update({str(k): v for k, v in servers.items() if isinstance(v, Mapping)})
    projects = data.get("projects")
    if isinstance(projects, Mapping):
        project = projects.get(str(repository.resolve()))
        if isinstance(project, Mapping) and isinstance(project.get("mcpServers"), Mapping):
            merged.update(
                {str(k): v for k, v in project["mcpServers"].items() if isinstance(v, Mapping)}
            )
    return [_claude_entry(name, raw, path) for name, raw in merged.items()]


def _from_opencode(path: Path) -> list[ExternalMcpServer]:
    try:
        data = json.loads(_strip_jsonc(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return []
    servers = data.get("mcp") if isinstance(data, Mapping) else None
    if not isinstance(servers, Mapping):
        return []
    found: list[ExternalMcpServer] = []
    for name, raw in servers.items():
        if not isinstance(raw, Mapping):
            continue
        name = str(name)
        if raw.get("enabled") is False:
            found.append(_finish(name, "opencode", path, None, skipped="disabled in OpenCode"))
            continue
        payload: dict[str, Any] = {}
        if raw.get("type") == "remote":
            payload["url"] = str(raw.get("url", ""))
            headers = _string_map(raw.get("headers"))
            if headers:
                payload["headers"] = headers
        else:
            command = raw.get("command")
            if not isinstance(command, list) or not command:
                found.append(_finish(name, "opencode", path, None, skipped="no command"))
                continue
            payload["command"] = str(command[0])
            if len(command) > 1:
                payload["args"] = [str(arg) for arg in command[1:]]
            env = _string_map(raw.get("environment"))
            if env:
                payload["env"] = env
        found.append(_finish(name, "opencode", path, payload))
    return found


def discover_external_mcp_servers(
    repository: Path, *, sources: Iterable[str] = EXTERNAL_SOURCES
) -> tuple[ExternalMcpServer, ...]:
    """Every MCP server configured for another agent, in source priority order.

    Unreadable or malformed source files are skipped silently: discovery is a
    convenience and must never block looplane from starting.
    """

    wanted = tuple(sources)
    found: list[ExternalMcpServer] = []
    for source in EXTERNAL_SOURCES:
        if source not in wanted:
            continue
        if source == "codex":
            found.extend(_from_codex(codex_config_path()))
        elif source == "claude":
            found.extend(_from_claude(claude_config_path(), repository))
        else:
            for path in opencode_config_paths():
                if path.is_file():
                    found.extend(_from_opencode(path))
                    break
    return tuple(found)


def importable_candidates(
    repository: Path, *, sources: Iterable[str] = EXTERNAL_SOURCES
) -> tuple[ExternalMcpServer, ...]:
    """First importable definition per name that looplane does not have yet."""

    try:
        configured = {entry.config.name for entry in load_all_mcp_server_configs(repository)}
    except McpError:
        configured = set()
    chosen: dict[str, ExternalMcpServer] = {}
    for server in discover_external_mcp_servers(repository, sources=sources):
        if server.importable and server.name not in configured and server.name not in chosen:
            chosen[server.name] = server
    return tuple(chosen[name] for name in sorted(chosen))


def import_external_servers(
    repository: Path,
    names: Sequence[str],
    *,
    scope: str = "user",
    overwrite: bool = False,
    sources: Iterable[str] = EXTERNAL_SOURCES,
) -> McpImportResult:
    """Copy the named servers into looplane's MCP config (allowlisting is the caller's)."""

    path = config_path_for_scope(repository, scope)
    try:
        configured = {entry.config.name for entry in load_all_mcp_server_configs(repository)}
    except McpError as exc:
        raise McpSetupError(str(exc)) from exc
    discovered = discover_external_mcp_servers(repository, sources=sources)
    imported: list[ExternalMcpServer] = []
    already: list[str] = []
    skipped: list[ExternalMcpServer] = []
    unknown: list[str] = []
    for name in dict.fromkeys(names):
        matches = [server for server in discovered if server.name == name]
        if not matches:
            unknown.append(name)
            continue
        if name in configured and not overwrite:
            already.append(name)
            continue
        server = next((match for match in matches if match.importable), None)
        if server is None or server.payload is None:
            skipped.append(matches[0])
            continue
        try:
            upsert_mcp_server(path, name, server.payload, private=scope == "user")
        except McpError as exc:
            raise McpSetupError(str(exc)) from exc
        imported.append(server)
    return McpImportResult(tuple(imported), tuple(already), tuple(skipped), tuple(unknown), path)


def describe_candidate(server: ExternalMcpServer) -> str:
    payload = server.payload or {}
    transport = (
        f"http {payload['url']}" if "url" in payload else f"stdio {payload.get('command', '?')}"
    )
    return f"{server.name} · {server.source_label} · {transport}"


def _hint_state_path() -> Path:
    state_root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return state_root / "looplane" / "mcp-hint-dismissed.json"


def _dismissed_hint_repositories() -> set[str]:
    try:
        data = json.loads(_hint_state_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    return {str(item) for item in data} if isinstance(data, list) else set()


def dismiss_setup_hint(repository: Path) -> None:
    """Stop showing the startup MCP hint for this repository."""

    dismissed = _dismissed_hint_repositories() | {str(repository.resolve())}
    path = _hint_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(dismissed), indent=2) + "\n", encoding="utf-8")


def setup_hint(repository: Path, *, surface: str = "tui") -> str | None:
    """One line explaining why configured or discoverable MCP servers are not active."""

    if surface == "tui" and str(repository.resolve()) in _dismissed_hint_repositories():
        return None
    hide = " · /mcp hide-hint to stop showing this" if surface == "tui" else ""
    try:
        entries = load_all_mcp_server_configs(repository)
    except McpError as exc:
        return f"MCP config error: {exc}"
    allowed = effective_mcp_allowlist()
    dormant = sorted(
        entry.config.name
        for entry in entries
        if entry.config.enabled and entry.config.name not in allowed
    )
    if dormant:
        names = ", ".join(dormant)
        action = f"/mcp {dormant[0]}" if surface == "tui" else f"looplane mcp enable {dormant[0]}"
        return f"MCP: {names} configured but not enabled · {action} to turn on{hide}"
    if entries:
        return None
    candidates = importable_candidates(repository)
    if not candidates:
        return None
    names = ", ".join(server.name for server in candidates[:4])
    more = f" +{len(candidates) - 4}" if len(candidates) > 4 else ""
    sources = ", ".join(dict.fromkeys(server.source_label for server in candidates))
    action = (
        f"/mcp import {candidates[0].name}"
        if surface == "tui"
        else f"looplane mcp import {candidates[0].name}"
    )
    return f"MCP: found {names}{more} in {sources} · {action} to use it here{hide}"
