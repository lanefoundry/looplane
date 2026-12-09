# MCP 管理：競品模式調查（2026-12，coding-agent-reference）

調查來源：`~/Projects/coding-agent-reference/` 五個專案原始碼。

## Claude Code（claude-code-source/）

- CLI：`src/commands/mcp/addCommand.ts#registerMcpAddCommand` — `mcp add <name> <commandOrUrl> [args...]`，`-s/--scope local|user|project`（預設 local）、`-t/--transport stdio|sse|http`、`-e/--env`、`-H/--header`、OAuth 旗標（`--client-id` 等，僅 http/sse）。
- 寫入位置：`src/services/mcp/config.ts#addMcpConfig` — project → cwd `.mcp.json`；user → `~/.claude.json`；local → 同檔案的 per-project 區段。
- Project 核准：`.mcp.json` server 首次使用跳核准（`src/services/mcpServerApproval.tsx#handleMcpjsonServerApprovals`），決定存 `.claude/settings.local.json` 的 `enabledMcpjsonServers`/`disabledMcpjsonServers`/`enableAllProjectMcpServers`；未核准的 project server 直接跳過不 spawn（`src/services/mcp/config.ts#getClaudeCodeMcpConfigs`）。`mcp reset-project-choices` 可清除決定。
- TUI `/mcp`：`src/commands/mcp/mcp.tsx#call` — 無參數開狀態面板，子參數 `reconnect/enable/disable`；狀態值 connected/connecting/needs-auth/failed/disabled（`src/services/mcp/types.ts#MCPServerConnection`）；選單有 View tools/Reconnect/Authenticate/Enable-Disable。
- 優先序：plugin < user < project(approved) < local < dynamic。
- Schema：stdio `{command,args,env}`；http/sse `{url,headers,oauth}`；env 插值用 `${VAR}` 而非欄位（`envExpansion.ts#expandEnvVarsInString`）。

## Codex（codex/codex-rs/）

- CLI：`cli/src/mcp_cmd.rs#McpCli/#McpSubcommand` — `list/get/add/remove/login/logout`。`add` 只寫全域 `~/.codex/config.toml` 的 `[mcp_servers.<name>]`（`run_add` → `ConfigEditsBuilder::replace_mcp_servers`），旗標：`-- <COMMAND>...`、`--env`，或 `--url`、`--bearer-token-env-var`、OAuth 旗標；add 沒有 scope/header 旗標。
- Schema：`config/src/mcp_types.rs#RawMcpServerConfig/#McpServerConfig` — 明文 `bearer_token` 被拒絕，只能用 `bearer_token_env_var`。
- 無逐 server spawn 核准：只有 `enabled:false` 跳過；project 層由 project trust 閘門控制。TUI `/mcp` 僅唯讀列出狀態（`tui/src/history_cell/mcp.rs#new_mcp_tools_output_from_statuses`），無 reconnect/auth 動作。

## OpenCode（opencode/）

- 設定：`opencode.json` 的 `mcp` 鍵（`packages/core/src/config/mcp.ts#Local/#Remote`）：local `{type,command[],environment,disabled}`、remote `{type,url,headers,oauth}`。
- CLI：`packages/opencode/src/cli/cmd/mcp.ts#McpCommand` — `add/list/auth/logout/debug`；無 name 時互動精靈，具名時 `--url` 或 `-- <command...>` 加 `--env/--header` 非互動寫入。
- TUI：`/mcps`（`packages/tui/src/app.tsx#mcp.list`）開對話框（`component/dialog-mcp.tsx#DialogMcp`），Space 切換 enabled。
- 無核准閘門：project 設定裡的 server 直接 spawn。

## Pi / OMP

- Pi：無內建 MCP，官方哲學明寫 "No MCP"（`pi-mono/packages/coding-agent/README.md#Philosophy`），靠 extension（外部 `pi-mcp-adapter`）。
- OMP：有完整 MCP client（`oh-my-pi/packages/coding-agent/src/mcp/`），設定位於 user `~/.omp/agent/mcp.json` 與 project `.omp/mcp.json`，形狀同 Claude 的 `mcpServers`；無獨立 CLI 子指令，TUI `/mcp` 控制器（`modes/controllers/mcp-command-controller.ts#MCPCommandController`）包辦 add（精靈/快速新增）/list/remove/test/reauth/enable/disable；閘門是 settings `mcp.enableProjectConfig`（預設 true，opt-out 式）。

## 對 looplane 的結論

looplane 現況：project `.mcp.json` + `LOOPLANE_MCP_ALLOWLIST` env（預設空，手續過多）、`auth login-mcp` 做 OAuth、無 `/mcp`、無 `mcp add`。

採用 Claude Code 的核准概念 + OpenCode/Codex 的 CLI 手感，保留 looplane「顯式允許才 spawn」模型：

1. allowlist 持久化進 `CliConfig.mcp_allowlist`，runtime 與 env 聯集（免每次 export）。
2. `looplane mcp add/list/remove/enable/disable`；scope 分 project（`.mcp.json`）/user（`~/.config/looplane/mcp.json`），`add` 自動加入 allowlist（等同操作者核准動作）。
3. TUI `/mcp`：selector 列出所有 server 與狀態，選取切換 allowlist（仿 OpenCode `/mcps`）。
