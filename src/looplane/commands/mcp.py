"""MCP server management commands (``looplane mcp ...``).

``add`` writes the project ``.mcp.json`` (or the user ``mcp.json``) and records
the operator's approval in the persisted CLI-config allowlist, so a configured
server spawns without re-exporting ``LOOPLANE_MCP_ALLOWLIST`` in every shell.
``import`` does the same for servers already configured for Codex, Claude Code,
or OpenCode. OAuth login stays with ``looplane auth login-mcp``.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable
from pathlib import Path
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

    from looplane.mcp_client import McpError, upsert_mcp_server
    from looplane.mcp_setup import (
        McpSetupError,
        build_server_payload,
        config_path_for_scope,
        parse_key_values,
    )

    if scope not in {"project", "user"}:
        raise typer.BadParameter(f"--scope must be project or user, got {scope!r}")
    try:
        payload = build_server_payload(
            url=url,
            command=trailing,
            env=parse_key_values(env_items, kind="env"),
            headers=parse_key_values(header_items, kind="header"),
            bearer_token_env_var=bearer_token_env_var,
        )
    except McpSetupError as exc:
        raise typer.BadParameter(str(exc)) from exc

    path = config_path_for_scope(repository, scope)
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
        from looplane.mcp_setup import setup_hint

        if hint := setup_hint(repository, surface="cli"):
            typer.echo(hint)
        return
    allowed = effective_mcp_allowlist()
    for entry in entries:
        config = entry.config
        if config.command is not None:
            transport = f"stdio: {config.command} (+{len(config.args)} args)"
        else:
            host = urlparse(config.url or "").hostname or "?"
            transport = f"http: {host} ({config.transport})"
        state = "allowlisted" if config.name in allowed else "not allowlisted"
        if not config.enabled:
            state += ", disabled in config"
        oauth = _oauth_status(config.name) if config.oauth is not None else "oauth: -"
        env_keys = ", ".join(sorted(config.env)) or "-"
        header_keys = ", ".join(sorted(config.headers)) or "-"
        filters = []
        if config.include_tools:
            filters.append(f"include: {', '.join(config.include_tools)}")
        if config.exclude_tools:
            filters.append(f"exclude: {', '.join(config.exclude_tools)}")
        extra = ""
        if filters:
            extra += f" · {' · '.join(filters)}"
        if config.required:
            extra += " · required"
        extra += (
            f" · startup {config.startup_timeout_sec:g}s / tool {config.tool_timeout_sec:g}s"
            if config.startup_timeout_sec != 10.0 or config.tool_timeout_sec != 30.0
            else ""
        )
        typer.echo(
            f"{config.name}  [{entry.scope}]  {transport}\n"
            f"    {state} · {oauth} · env: {env_keys} · headers: {header_keys}{extra}"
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


def mcp_import(
    names: list[str],
    *,
    repository: Path,
    scope: str,
    sources: list[str],
    import_all: bool,
    overwrite: bool,
) -> None:
    """Import MCP servers already configured for Codex, Claude Code, or OpenCode."""

    from looplane.mcp_setup import (
        EXTERNAL_SOURCES,
        McpSetupError,
        describe_candidate,
        discover_external_mcp_servers,
        import_external_servers,
        importable_candidates,
    )

    if scope not in {"project", "user"}:
        raise typer.BadParameter(f"--scope must be project or user, got {scope!r}")
    unknown_sources = [source for source in sources if source not in EXTERNAL_SOURCES]
    if unknown_sources:
        choices = ", ".join(EXTERNAL_SOURCES)
        raise typer.BadParameter(
            f"unknown --from {', '.join(unknown_sources)}; choose from {choices}"
        )
    selected_sources = tuple(sources) or EXTERNAL_SOURCES
    candidates = importable_candidates(repository, sources=selected_sources)
    if import_all:
        names = [server.name for server in candidates]
    if not names:
        if not candidates:
            typer.echo("No importable MCP servers found in Codex, Claude Code, or OpenCode config.")
        else:
            typer.echo("Importable MCP servers:")
            for server in candidates:
                typer.echo(f"  {describe_candidate(server)}")
            typer.echo("Import with: looplane mcp import <name> [<name>...]   (or --all)")
        skipped = [
            server
            for server in discover_external_mcp_servers(repository, sources=selected_sources)
            if not server.importable and server.name not in {c.name for c in candidates}
        ]
        for server in skipped:
            typer.echo(f"  skipped {server.name} ({server.source_label}): {server.skipped_reason}")
        return
    try:
        result = import_external_servers(
            repository, names, scope=scope, overwrite=overwrite, sources=selected_sources
        )
    except McpSetupError as exc:
        raise typer.BadParameter(str(exc)) from exc
    for server in result.imported:
        _allowlist_add(server.name)
        typer.echo(f"Imported {describe_candidate(server)} → {result.path} (allowlisted)")
        for note in server.notes:
            typer.echo(f"  note: {note}")
    for name in result.already_configured:
        typer.echo(f"Skipped {name}: already configured in looplane (use --overwrite to replace)")
    for server in result.skipped:
        typer.echo(f"Skipped {server.name} ({server.source_label}): {server.skipped_reason}")
    for name in result.unknown:
        typer.echo(f"Not found in other agents' config: {name}")
    if result.imported:
        typer.echo("New sessions (or the next TUI turn after /mcp) will load them.")
    if not result.imported and (result.unknown or result.skipped):
        raise typer.Exit(code=1)
