"""MCP server management commands (``looplane mcp ...``).

``add`` writes the project ``.mcp.json`` (or the user ``mcp.json``) and records
the operator's approval in the persisted CLI-config allowlist, so a configured
server spawns without re-exporting ``LOOPLANE_MCP_ALLOWLIST`` in every shell.
OAuth login stays with ``looplane auth login-mcp``.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import typer


def _persisted_allowlist() -> tuple[str, ...]:
    from looplane.cli_config import load_cli_config

    return load_cli_config().mcp_allowlist


def _set_persisted_allowlist(names: Iterable[str]) -> None:
    from looplane.cli_config import load_cli_config, save_cli_config

    config = load_cli_config()
    updated = config.model_copy(update={"mcp_allowlist": tuple(dict.fromkeys(names))})
    asyncio.run(save_cli_config(updated))


def _allowlist_add(name: str) -> None:
    current = _persisted_allowlist()
    if name not in current:
        _set_persisted_allowlist([*current, name])


def _allowlist_remove(name: str) -> None:
    current = _persisted_allowlist()
    if name in current:
        _set_persisted_allowlist([entry for entry in current if entry != name])


def _parse_key_values(items: Iterable[str], *, kind: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for item in items:
        key, separator, value = item.partition("=")
        if not separator or not key.strip():
            raise typer.BadParameter(f"--{kind} entries must look like KEY=VALUE, got {item!r}")
        values[key.strip()] = value
    return values


def mcp_add(
    name: str,
    *,
    repository: Path,
    scope: str,
    url: str | None,
    trailing: list[str],
    env_items: list[str],
    header_items: list[str],
    bearer_token_env_var: str | None,
) -> None:
    """Write one MCP server config and record the operator's allowlist approval."""

    from pydantic import ValidationError

    from looplane.mcp_client import (
        MCP_CONFIG_FILE,
        McpError,
        mcp_user_config_path,
        upsert_mcp_server,
    )

    if scope not in {"project", "user"}:
        raise typer.BadParameter(f"--scope must be project or user, got {scope!r}")
    payload: dict[str, Any] = {}
    if url is not None:
        if trailing:
            raise typer.BadParameter("pass either --url or a command after --, not both")
        if env_items:
            raise typer.BadParameter("--env only applies to stdio servers")
        payload["url"] = url
        if bearer_token_env_var is not None:
            payload["bearerTokenEnvVar"] = bearer_token_env_var
    else:
        if not trailing:
            raise typer.BadParameter(
                "provide --url <url> for a remote server, or -- <command> [args...] for a local one"
            )
        if header_items:
            raise typer.BadParameter("--header only applies to --url servers")
        if bearer_token_env_var is not None:
            raise typer.BadParameter("--bearer-token-env-var only applies to --url servers")
        payload["command"] = trailing[0]
        if len(trailing) > 1:
            payload["args"] = trailing[1:]
    env = _parse_key_values(env_items, kind="env")
    if env:
        payload["env"] = env
    headers = _parse_key_values(header_items, kind="header")
    if headers:
        payload["headers"] = headers

    path = repository / MCP_CONFIG_FILE if scope == "project" else mcp_user_config_path()
    try:
        upsert_mcp_server(path, name, payload, private=scope == "user")
    except (McpError, ValidationError) as exc:
        raise typer.BadParameter(f"invalid MCP server {name!r}: {exc}") from exc
    _allowlist_add(name)
    typer.echo(f"Added MCP server {name!r} ({scope}) at {path} and allowlisted it.")


def _oauth_status(name: str) -> str:
    from looplane.mcp_client import McpOAuthCredentialStore, mcp_oauth_credential_path

    try:
        credential = McpOAuthCredentialStore(mcp_oauth_credential_path(name)).load()
    except (OSError, PermissionError, ValueError):
        return "oauth: unreadable"
    if credential is None:
        return f"oauth: not logged in (looplane auth login-mcp {name})"
    expiry = (
        "unknown"
        if credential.expires_at is None
        else ("expired" if credential.expires_at <= time.time() else "valid")
    )
    return f"oauth: configured ({expiry})"


def mcp_list(*, repository: Path) -> None:
    """List configured MCP servers and their local (non-probed) status."""

    from looplane.mcp_client import effective_mcp_allowlist, load_all_mcp_server_configs

    entries = load_all_mcp_server_configs(repository)
    if not entries:
        typer.echo(
            "No MCP servers configured. Add one with: "
            "looplane mcp add <name> -- <command> [args...]"
        )
        return
    allowed = effective_mcp_allowlist()
    for entry in entries:
        config = entry.config
        if config.command is not None:
            transport = f"stdio: {config.command} (+{len(config.args)} args)"
        else:
            host = urlparse(config.url or "").hostname or "?"
            transport = f"http: {host}"
        state = "allowlisted" if config.name in allowed else "not allowlisted"
        if not config.enabled:
            state += ", disabled in config"
        oauth = _oauth_status(config.name) if config.oauth is not None else "oauth: -"
        env_keys = ", ".join(sorted(config.env)) or "-"
        header_keys = ", ".join(sorted(config.headers)) or "-"
        typer.echo(
            f"{config.name}  [{entry.scope}]  {transport}\n"
            f"    {state} · {oauth} · env: {env_keys} · headers: {header_keys}"
        )


def mcp_remove(name: str, *, repository: Path) -> None:
    """Remove a configured MCP server from both files and from the allowlist."""

    from looplane.mcp_client import (
        MCP_CONFIG_FILE,
        McpError,
        mcp_user_config_path,
        remove_mcp_server,
    )

    removed_from: list[str] = []
    try:
        if remove_mcp_server(repository / MCP_CONFIG_FILE, name):
            removed_from.append("project")
        if remove_mcp_server(mcp_user_config_path(), name):
            removed_from.append("user")
    except McpError as exc:
        raise typer.BadParameter(str(exc)) from exc
    was_allowlisted = name in _persisted_allowlist()
    if not removed_from and not was_allowlisted:
        raise typer.BadParameter(f"no MCP server named {name!r} is configured")
    _allowlist_remove(name)
    where = ", ".join(removed_from) if removed_from else "allowlist only"
    typer.echo(f"Removed MCP server {name!r} ({where}) and dropped it from the allowlist.")


def mcp_set_enabled(name: str, *, repository: Path, enabled: bool) -> None:
    """Allowlist (enable) or un-allowlist (disable) one configured MCP server."""

    from looplane.mcp_client import effective_mcp_allowlist, load_all_mcp_server_configs

    names = [entry.config.name for entry in load_all_mcp_server_configs(repository)]
    if name not in names:
        known = ", ".join(names) if names else "none configured"
        raise typer.BadParameter(f"unknown MCP server {name!r} · configured: {known}")
    if enabled:
        _allowlist_add(name)
    else:
        _allowlist_remove(name)
    effective = effective_mcp_allowlist()
    if name in effective:
        typer.echo(f"MCP server {name!r} enabled (allowlisted).")
    else:
        typer.echo(f"MCP server {name!r} disabled (removed from the allowlist).")
