from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from looplane import cli
from looplane.mcp_client import load_native_mcp_server_configs, mcp_user_config_path
from looplane.mcp_setup import (
    McpSetupError,
    discover_external_mcp_servers,
    import_external_servers,
    importable_candidates,
    parse_add_arguments,
    setup_hint,
)


def _write_codex(text: str) -> Path:
    path = Path(os.environ["CODEX_HOME"]) / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_claude(payload: dict) -> Path:
    path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".claude.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_opencode(text: str) -> Path:
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "opencode" / "opencode.jsonc"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _saved_allowlist() -> list[str]:
    path = Path(os.environ["LOOPLANE_CONFIG"])
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8")).get("mcp_allowlist", [])


@pytest.fixture(autouse=True)
def _no_env_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOPLANE_MCP_ALLOWLIST", raising=False)


def test_discovers_codex_claude_and_opencode_servers(tmp_path: Path) -> None:
    _write_codex(
        """
[mcp_servers.groundlane]
url = "https://ground.example/mcp"
http_headers = { "Authorization" = "Bearer literal-token" }

[mcp_servers.docs]
command = "npx"
args = ["-y", "docs-mcp"]
env = { MODE = "x" }

[mcp_servers.off]
command = "x"
enabled = false

[mcp_servers.relative]
command = "./bin/srv"
cwd = "."
"""
    )
    _write_claude(
        {
            "mcpServers": {
                "fetch": {"type": "stdio", "command": "node", "args": ["f.mjs"], "env": {}},
                "legacy": {"type": "sse", "url": "https://sse.example/mcp"},
            },
            "projects": {
                str(tmp_path.resolve()): {
                    "mcpServers": {
                        "remote": {
                            "type": "http",
                            "url": "https://r.example/mcp",
                            "headers": {"Authorization": "Bearer ${R_TOKEN}"},
                        }
                    }
                }
            },
        }
    )
    _write_opencode(
        """{
  // comment
  "mcp": {
    "oc": { "type": "local", "command": ["uvx", "oc-mcp"], "environment": {"A": "1"}, },
    "oc-env": { "type": "remote", "url": "https://oc.example/mcp",
                "headers": { "X-Key": "{env:OC_KEY}" } },
  },
}"""
    )

    found = {server.name: server for server in discover_external_mcp_servers(tmp_path)}

    assert found["groundlane"].payload == {
        "url": "https://ground.example/mcp",
        "headers": {"Authorization": "Bearer literal-token"},
    }
    assert found["docs"].payload == {
        "command": "npx",
        "args": ["-y", "docs-mcp"],
        "env": {"MODE": "x"},
    }
    assert found["off"].skipped_reason == "disabled in Codex"
    assert "cwd" in (found["relative"].skipped_reason or "")
    assert found["fetch"].payload == {"command": "node", "args": ["f.mjs"]}
    assert "SSE" in (found["legacy"].skipped_reason or "")
    assert found["remote"].payload == {
        "url": "https://r.example/mcp",
        "bearerTokenEnvVar": "R_TOKEN",
    }
    assert found["oc"].payload == {"command": "uvx", "args": ["oc-mcp"], "env": {"A": "1"}}
    assert found["oc-env"].payload == {
        "url": "https://oc.example/mcp",
        "headers": {"X-Key": "${OC_KEY}"},
    }


def test_import_writes_user_config_and_skips_existing(tmp_path: Path) -> None:
    _write_codex('[mcp_servers.docs]\ncommand = "npx"\nargs = ["docs"]\n')

    result = import_external_servers(tmp_path, ["docs", "missing"])

    assert [server.name for server in result.imported] == ["docs"]
    assert result.unknown == ("missing",)
    data = json.loads(mcp_user_config_path().read_text(encoding="utf-8"))
    assert data["mcpServers"]["docs"] == {"command": "npx", "args": ["docs"]}
    assert importable_candidates(tmp_path) == ()
    again = import_external_servers(tmp_path, ["docs"])
    assert again.already_configured == ("docs",)


def test_parse_add_arguments_accepts_url_and_stdio_forms() -> None:
    assert parse_add_arguments(["g", "https://g.example/mcp", "--bearer-token-env-var", "TOK"]) == (
        "g",
        {"url": "https://g.example/mcp", "bearerTokenEnvVar": "TOK"},
    )
    assert parse_add_arguments(["s", "--", "npx", "-y", "srv"]) == (
        "s",
        {"command": "npx", "args": ["-y", "srv"]},
    )
    with pytest.raises(McpSetupError):
        parse_add_arguments(["bad"])
    with pytest.raises(McpSetupError, match="loopback"):
        parse_add_arguments(["x", "http://remote.example/mcp"])
    with pytest.raises(McpSetupError, match="unexpected argument"):
        parse_add_arguments(["x", "npx", "srv"])


def test_setup_hint_explains_dormant_and_importable_servers(tmp_path: Path) -> None:
    assert setup_hint(tmp_path) is None

    _write_codex('[mcp_servers.groundlane]\nurl = "https://g.example/mcp"\n')
    hint = setup_hint(tmp_path)
    assert hint is not None
    assert "groundlane" in hint and "Codex" in hint and "/mcp import groundlane" in hint
    assert "looplane mcp import groundlane" in (setup_hint(tmp_path, surface="cli") or "")

    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"mem": {"command": "npx"}}}), encoding="utf-8"
    )
    dormant = setup_hint(tmp_path)
    assert dormant is not None and "mem configured but not enabled" in dormant


def test_cli_import_lists_then_imports_and_allowlists(tmp_path: Path) -> None:
    _write_codex(
        '[mcp_servers.groundlane]\nurl = "https://g.example/mcp"\n'
        'bearer_token_env_var = "G_TOKEN"\n'
    )
    runner = CliRunner()

    listed = runner.invoke(cli.app, ["mcp", "import", "--repo", str(tmp_path)])
    assert listed.exit_code == 0, listed.output
    assert "groundlane · Codex · http https://g.example/mcp" in listed.output
    assert _saved_allowlist() == []

    imported = runner.invoke(cli.app, ["mcp", "import", "groundlane", "--repo", str(tmp_path)])
    assert imported.exit_code == 0, imported.output
    assert "allowlisted" in imported.output
    assert _saved_allowlist() == ["groundlane"]
    configs = load_native_mcp_server_configs(tmp_path)
    assert [config.name for config in configs] == ["groundlane"]
    assert configs[0].bearer_token_env_var == "G_TOKEN"

    missing = runner.invoke(cli.app, ["mcp", "import", "nope", "--repo", str(tmp_path)])
    assert missing.exit_code == 1
    bad_source = runner.invoke(cli.app, ["mcp", "import", "--from", "vim", "--repo", str(tmp_path)])
    assert bad_source.exit_code != 0


def test_cli_list_points_to_import_when_nothing_configured(tmp_path: Path) -> None:
    _write_codex('[mcp_servers.docs]\ncommand = "npx"\n')
    listed = CliRunner().invoke(cli.app, ["mcp", "list", "--repo", str(tmp_path)])
    assert listed.exit_code == 0, listed.output
    assert "looplane mcp import docs" in listed.output


def test_import_converts_codex_env_forwarding_and_keeps_env_references(tmp_path: Path) -> None:
    _write_codex(
        """
[mcp_servers.notion]
command = "npx"
args = ["notion-mcp"]
env = { NOTION_TOKEN = "${NOTION_TOKEN}" }

[mcp_servers.pg]
command = "node"
env_vars = ["PGURL"]

[mcp_servers.remote]
url = "https://r.example/mcp"
env_http_headers = { "X-Api-Key" = "R_KEY" }

[mcp_servers.script]
command = "bash"
args = ["-lc", "TOKEN=${NOTION_TOKEN} exec npx notion"]
"""
    )
    found = {server.name: server for server in discover_external_mcp_servers(tmp_path)}
    assert found["notion"].payload == {
        "command": "npx",
        "args": ["notion-mcp"],
        "env": {"NOTION_TOKEN": "${NOTION_TOKEN}"},
    }
    assert found["pg"].payload == {"command": "node", "env": {"PGURL": "${PGURL}"}}
    assert found["remote"].payload == {
        "url": "https://r.example/mcp",
        "headers": {"X-Api-Key": "${R_KEY}"},
    }
    assert found["script"].payload == {
        "command": "bash",
        "args": ["-lc", "TOKEN=${NOTION_TOKEN} exec npx notion"],
    }
    _write_claude({"mcpServers": {"cl": {"command": "${BIN}", "args": []}}})
    claude = {s.name: s for s in discover_external_mcp_servers(tmp_path, sources=("claude",))}
    assert "command, args, or url" in (claude["cl"].skipped_reason or "")


def test_env_references_expand_with_defaults_and_fail_loudly_when_unset() -> None:
    from looplane.mcp_client import McpError, expand_env_references

    env = {"TOKEN": "secret", "EMPTY": ""}
    assert expand_env_references(
        {"A": "Bearer ${TOKEN}", "B": "${MISSING:-fallback}", "C": "plain $TOKEN"},
        server="s",
        environ=env,
    ) == {"A": "Bearer secret", "B": "fallback", "C": "plain $TOKEN"}
    with pytest.raises(McpError, match="'MISSING' is not set"):
        expand_env_references({"A": "${MISSING}"}, server="s", environ=env)
    with pytest.raises(McpError, match="'EMPTY' is not set"):
        expand_env_references({"A": "${EMPTY}"}, server="s", environ=env)


def test_setup_hint_can_be_hidden_per_repository(tmp_path: Path, monkeypatch) -> None:
    from looplane.mcp_setup import dismiss_setup_hint

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    _write_codex('[mcp_servers.docs]\ncommand = "npx"\n')
    repo = tmp_path / "repo"
    other = tmp_path / "other"
    repo.mkdir()
    other.mkdir()
    assert "/mcp hide-hint" in (setup_hint(repo) or "")
    dismiss_setup_hint(repo)
    assert setup_hint(repo) is None
    assert setup_hint(other) is not None
    assert "looplane mcp import docs" in (setup_hint(repo, surface="cli") or "")
