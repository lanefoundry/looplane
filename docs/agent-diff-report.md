# Agent Architecture Diff Report

**Target**: /Users/xiaoxu/Projects/looplane
**Date**: 2026-12-09
**Overall Score**: 119/195 (61%)
**Reference clones refreshed**: pi-mono / oh-my-pi / opencode / codex pulled to 2026-12-09 tips before this analysis; claude-code-source unchanged upstream since 2026-03-31.

## Summary

| Category | Score | Max | % |
|----------|-------|-----|---|
| Harness Engineering | 71 | 115 | 62% |
| Context Engineering | 34 | 50 | 68% |
| Prompt Engineering | 14 | 30 | 47% |
| **Overall** | **119** | **195** | **61%** |

最近兩個已合併的變更已反映在本評分：TUI `/provider` 重選換 API key（A6/A2 證據）、原生 MCP 管理（`looplane mcp add/list/remove/enable/disable`、持久化 allowlist、TUI `/mcp`，A13 由舊報告的低分升至 4/5）。

## Top Gaps (Highest Impact)

1. **Version Migration** (A20: 1/5) — schema 凍在 `Literal[1]`，無 migration chain、無自動升級。
2. **Tone, Style & User Adaptation** (C6: 1/5) — response_style 參數存在但未接線，無具名 output styles。
3. **Computer Use** (A23: 1/5) — 只有 `take_screenshot` 擷圖，無 click/type 互動（對 coding agent 實用價值低）。
4. **Planning & Task Management** (A12: 2/5) — 無 task tools、無 plan mode、計畫只存在於 subagent dispatch 內部。
5. **Background Execution** (A8: 2/5) — 背景行程在 process 內、session 結束即死，無 supervisor/detach。

以下三項分數雖 ≥3，但實務影響高，列為優先處理候選：worktree isolation 未接線（A10，功能缺口）、compaction 單次觸發不可遞迴（B9/A5，長對話痛點）、MCP `instructions` 未注入 prompt（A13）。

## Detailed Analysis

### A. Harness Engineering — 71/115

#### A1. Hooks / Lifecycle — Score: 4/5
**Status**: Advanced
**Evidence**:
- `src/looplane/hooks.py:28` 5 events（pre_tool_use / post_tool_use / approval_request / pre_compact / post_compact）；exact-argv hooks、JSON stdin/stdout、僅能 deny；per-hook timeout（5s 預設 / 30s 上限）、timeout/非零 exit fail-closed deny（:151-165）；`.looplane/hooks.json`（strict、max 16/event）、plugin hooks 併入、需 `LOOPLANE_ENABLE_PROJECT_HOOKS=1`
- `agent/tool_scheduler.py:165,252` PRE/POST_TOOL_USE 接線；`agent/runner.py:533,490` approval_request 可強制 DENY、hook 例外 fail-closed 並留稽核 event
**Action Plan**:
- 新增 async hook 模式（fire-and-observe 供 PostToolUse/Notification），與 blocking deny 並存
- HookDecision 增加 `updated_input`/`additional_context` 欄位與 SessionStart/UserPromptSubmit events
Top-up to 5 needs: async hooks、10+ events、agent/http hook types。
**Effort**: Medium

#### A2. Permission Model — Score: 4/5
**Status**: Advanced
**Evidence**:
- `src/looplane/permissions.py:347` deny-first PermissionGuard（critical floor + deny rules 永遠優先）；:220 Tool(content) allow/deny 規則 exact/prefix/wildcard；:108 約 17 條 critical floor（`rm -rf /`、`curl|sh`、mkfs、fork bomb）+ suspicious ASK 分類（:147-217）
- `policy_config.py:87,120` 多來源 precedence（critical > user deny > org deny > project deny > allows；org 經 `LOOPLANE_ORG_POLICY`）
- `policy.py:13` SafePathPolicy（workspace containment、allowed_paths glob、symlink/.git 拒絕）；`runtime_semantics.py:260,319-327` ask/accept-edits/read-only，read-only 為 hard ceiling
- `permissions.py:35,459,488-515` ApprovalMode 與 dangerous 分離（只自動批准至 MODIFY、EXECUTE 仍閘門、拒 root/非 TTY）
- `approvals.py:37` 可稽核 ApprovalRequest；MCP allowlist 持久化+env 聯集 fail-closed（`mcp_client.py:388-410`）；TUI `/permissions` 與 `/mcp` toggle（`terminal/app.py:1582-1635,1730`）
**Action Plan**:
- 依 SafePathPolicy roots 加 per-directory permission overrides
- 新增 alwaysAskRules 與 session-scoped rule source，讓 `/permissions` grants 變可稽核規則而非僅 process-local
**Effort**: High

#### A3. Tool System — Score: 4/5
**Status**: Advanced
**Evidence**:
- `contracts.py:115` canonical ToolDefinition；`tooling/definitions.py:6` 約 40 個 builtin definitions（嚴格 JSON schema、`additionalProperties:false`、read_only/concurrency_safe 旗標）
- `tooling/executor.py:811,816` dispatch 前 schema 驗證消毒；`timeout_seconds` 拒絕（harness 控制）：105> 結果預算（200K 字元總限、per-tool 上限）；:338 MCP tools 正規化併入並可 diff refresh
- `agent/tool_scheduler.py:124,326` 並行批處理只允許 read_only + concurrency_safe + READ effect 的 asyncio.gather
**Action Plan**:
- ToolDefinition 加 `should_defer` + `search_hint`，MCP/背景/media 工具走 ToolSearch 式延遲載入（目前每 turn 全送，會隨 MCP 工具數膨脹）
- 加 `destructive` 旗標餵給 ApprovalRequest preview；MCP 工具遮蔽 builtin 名稱時去重
**Effort**: Medium

#### A4. Configuration Layering — Score: 3/5
**Status**: Implemented
**Evidence**:
- `cli_config.py:53` user config.json（strict frozen pydantic、secrets 除外、含 `mcp_allowlist` 驗證）；:254 env 層（LOOPLANE_CONFIG/XDG/legacy fallback）
- `project_config.py:57` project `looplane.toml` deep-merge；`policy_config.py:149` org policy + project policy.json 明確 precedence、無效 fail-closed
- `hooks.py:187` 第四個 config 家族（hooks.json，env opt-in）；`mcp_client.py:399` MCP allowlist=env∪持久化、project 覆蓋 user
**Action Plan**:
- 統一 Settings loader（文件化 precedence：CliConfig + ProjectConfig + policy），保留 per-source 驗證
- 設定 watcher：來源變更時重新驗證並 per-turn 套用非 session 設定（目前多在 startup 讀取）
**Effort**: Medium

#### A5. Error Handling & Resilience — Score: 4/5
**Status**: Advanced
**Evidence**:
- `agent/model_calls.py:45` 指數退避 ±15% jitter（1s→30s，Retry-After 優先上限 300s）；:220 每 candidate 5 次重試、auth/invalid-request 立即拋出；:282 fallback chain 換 candidate 時發 `model.fallback` 並重置預算
- `runtime_semantics.py:85,102-118` 85% context 預壓提醒與觸發；`agent/runner.py:978` deterministic span-replacement compaction + PRE/POST_COMPACT hooks
- `tooling/executor.py:537,571-575` shell critical-pattern 拒絕、輸出有界、secret redaction 掃描
**Action Plan**:
- Compaction 迴圈化：仍超預算時遞迴 recompact（目前 `already_applied` guard 單次，見 B9）
- Post-compact 還原 top-N 最近讀取檔案（token 預算內），而非僅路徑清單
**Effort**: Medium

#### A6. Multi-Model Support — Score: 4/5
**Status**: Advanced
**Evidence**:
- `cli_config.py:14,33-35` 15 providers / 6 runtimes；`models.py:614` 每 wire protocol 獨立 provider class + ModelCapabilities
- `provider_catalog.py:23,190-198` 固定 base-URL catalog + Responses 特殊模型；`agent/model_calls.py:242` 自動 fallback chain（fresh budget、event 可見）
- `commands/bootstrap.py:412,445-467` fallback spec 支援 provider/model 與 `@role` alias、reviewer lane；`agent/subagent_dispatch.py:816` per-agent model override 繼承
- `terminal/app.py:1454-1532`（已合併）`/provider` 重選目前 provider 強制換 key 並重建 session；切換 provider 自動選新 catalog 預設模型並持久化
**Action Plan**:
- 把 `provider_catalog.role_candidates`（:152）接進 compaction summarizer / memory extraction，讓 cheap/fast lane 真的走 mini 模型（目前 roles 只用於 fallback/reviewer）
- 以 ModelCapabilities 做 feature gating 取代 provider 名字串檢查；cost-aware routing（TOKEN_PRICING 已存在但只用於估計）
**Effort**: High

#### A7. Operational Modes — Score: 3/5
**Status**: Implemented
**Evidence**:
- `runtime_semantics.py:260` ask/accept-edits/read-only 三模式（read-only hard ceiling）；`permissions.py:35` dangerous 為第二軸（僅 read+modify、拒 root/非 TTY）
- `sandbox/launcher.py:14` verification 專用 sandbox（macOS sandbox-exec / Linux bwrap+landlock）；`cli_config.py:48` thinking levels 七級可切換
- `tooling/executor.py:84,342-347` 工具可用性模式（background/pty/media 旗標）；`commands/bootstrap.py:522` native vs external runtime 軸
**Action Plan**:
- 引入組合式 Mode 列舉（permission+sandbox+toolset）：plan = read-only + 禁 shell + plan 檔寫入例外，單一 transition point
- 優先序：plan mode 是競品標配且與 A12 共用基礎建設
**Effort**: Medium

#### A8. Background Execution — Score: 2/5
**Status**: Partial
**Evidence**:
- `tooling/background.py:46,97,137` BackgroundProcessManager（in-process asyncio subprocess、ring buffer 2000 行、max 3、list/read/stop/wait 工具齊全）；`agent/async_tool_dispatch.py:31` 背景/PTY/LSP 走 async dispatch；`tooling/pty_session.py:71` fork+setsid PTY sessions
- `runtime_semantics.py:386` TaskLane 背景狀態僅 data contract，`background_task_management` capability 預設 False（:68）
**Action Plan**:
- 行程抽到 detached supervisor（helper process 寫 ring buffer + metadata 到 run dir），支援跨 TUI 重啟的 list/read/stop/attach、排程工作、輸出落盤
- 把 `BackgroundConfig.max_processes` 真正接進 manager（目前寫死 3；`_DEFAULT_IDLE_MINUTES` 未用於回收）
**Effort**: High

#### A9. Skills/Plugins — Score: 3/5
**Status**: Implemented
**Evidence**:
- `skills.py:15` project skills（`.looplane/skills/*.md`，MAX 16、32KiB、symlink 拒絕）；`agent/skill_dispatch.py:18-54` `invoke_skill` 按需載入、description 僅列 metadata
- `plugins.py:90-97,142-201` ProjectPlugin manifest（型別化 skills refs、hooks dict、discovery metadata + URL 驗證）；local-path install 複製到 `.looplane/plugins/`；`commands/plugins.py:11,64` plugin list/install CLI
**Action Plan**:
- manifest 增加型別化 `agents`/`tools`/`mcp_servers` refs 並接線 discovery（目前只宣告 skills+hooks）
- user-scope discovery（`~/.looplane/skills|plugins`）+ project 覆蓋 user 的 precedence 與撞名警告；`hooks` 欄位型別化
**Effort**: Medium

#### A10. Agent Dispatch — Score: 3/5
**Status**: Implemented
**Evidence**:
- `agent/agent_definitions.py:195-216` agents 多來源（bundled < user < project）；:36-51 AgentDefinition 載 tools allowlist/model/max_steps/allow_modify/allow_execute/isolation/spawns
- `agent/subagent_dispatch.py:107-122,840-843` per-agent 工具過濾 + HeadlessApprovalPolicy 權限隔離；:468 child allowed_paths 須 ⊆ parent；:238-326 wave DAG scheduler（depends_on、cycle detection、max 8、handoff）
- 缺口證據：`create_agent_worktree`（`agent/worktree.py:23`）**零 production callers**（僅 `subagents.py:71-74` re-export）；`isolation: worktree` 只切 `allow_direct_repo_edit=False`（:818,846）
**Action Plan**:
- 【優先】把 `create_agent_worktree()/remove_agent_worktree()` 接進 `run_one()`：`spec.isolation=="worktree"` 時以 worktree 為 child repo 並在結果回報 branch。目前並行子代理人在同一個 clone 改檔，有衝突風險。
- Optional background dispatch（立即回傳 handle + `subagent_status` 輪詢）
**Effort**: Medium

#### A11. Output Control — Score: 2/5
**Status**: Partial
**Evidence**:
- `prompts.py:73-74` 回應風格寫死在 system prompt（concise + markdown + `path:line`）；:193-204 `render_interaction_prompt_context(response_style=...)` 參數存在但唯一 caller（`agent/context.py:256`）用預設值
- `terminal/app.py:925-931` Ctrl+O 全域 tool-detail verbosity toggle（僅 TUI 渲染層，不影響模型行為）
**Action Plan**:
- Style registry：bundled 具名 styles（concise/explanatory/learning）+ `.looplane/output_styles/*.md`，CliConfig/TUI `/style` 可選 — 參數已存在，接線成本低
- Ctrl+O 偏好寫入 CliConfig 以跨 session 保存
**Effort**: Medium

#### A12. Planning & Task Management — Score: 2/5
**Status**: Partial
**Evidence**:
- 結構化分解只存在於 subagent dispatch（`depends_on` DAG + wave events，`subagent_dispatch.py:238-326,876-901`）
- `runtime_semantics.py:1753` READ_ONLY 模式可作 plan 雛形，但無 plan tool / plan 檔；`contracts.py:56` TaskContract 是單次 run contract 非多任務清單
- src/ 內 `createTask|TaskCreate|EnterPlan|blockedBy` 零命中（`todo_list` 僅 codex_backend 的外部 passthrough）
**Action Plan**:
- 原生 task tools（`task_create/list/update/get`），per-session 持久化 store（status + `blocked_by`），TUI transcript 呈現
- plan tool pair 寫 `.looplane/plans/<session>.md`，期間 session 切 READ_ONLY（與 A7 Mode 抽象共用）
**Effort**: Medium

#### A13. MCP Integration — Score: 4/5（本輪 PR #5 後）
**Status**: Advanced
**Evidence**:
- `mcp_client.py:645,964,1115-1131` stdio + Streamable HTTP 雙 transport、pagination、SSE response parsing、session-id
- `mcp_client.py:280-378,559-560` 嚴格 config 驗證（command XOR url、loopback-only plain HTTP、禁 url 內嵌 credentials）+ 工具正規化 `mcp__server__tool`、resources/prompts bridged
- `mcp_client.py:388-484` user+project 雙 scope 合併（project 優先）；fail-closed allowlist（持久化 CliConfig ∪ env）
- `commands/mcp.py:57,135,167,193` `mcp add/list/remove/enable/disable`；`cli_config.py:74` 持久化 allowlist；`terminal/app.py:1545-1635` TUI `/mcp` toggle
- `mcp_client.py:145-262` OAuth PKCE + 0600 credential store；bearer-env auth；protected-resource metadata discovery；trust flags 由 annotations 推導（:573-584）
**Action Plan**:
- 【優先】捕捉 `initialize` 的 server `instructions` 並注入 prompt（scoped InjectedContext），compaction 後 delta 重新注入（目前 `_initialize` :828-843 直接丟棄）
- `discover()` 改 per-server fault isolation（壞掉的 server skip+log，不要拖垮全部）；MCP tools 延遲載入（見 A3）
**Effort**: Medium

#### A14. Security & Privacy — Score: 4/5
**Status**: Advanced
**Evidence**:
- `secret_scan.py:25-87` secret patterns + 對 patch/shell/check/export 的 redaction（`tooling/executor.py:574`、`verification.py:167-168`、`otel_export.py:121`）
- `permissions.py:1-9,108-120` deny-first critical floor；`sandbox/launcher.py:31-66` OS sandbox（macOS SBPL / Linux bwrap+landlock 含 network namespace 移除）
- `policy_config.py:87-127` org policy 層（高於 project/user、無效 fail-closed）；`prompts.py:31` untrusted-data framing；MCP/OAuth 0600+symlink 拒絕、allowlist fail-closed
**Action Plan**:
- Prompt 層補 injection-awareness（偵測到可疑 tool output 應向使用者標示而非服從）與 OWASP 安全編碼指引；tool output 輕量 injection heuristic 發 warning event
- Managed policy 路徑（`/etc/looplane/policy.json` 或 XDG managed）+ `telemetry: off|on` 隱私開關
**Effort**: Medium

#### A15. Observability & Cost Tracking — Score: 3/5
**Status**: Implemented
**Evidence**:
- `runtime_semantics.py:28-82` ContextTelemetry 分離 input/output/cached/reasoning + cache hit rate；`pricing.py:46-64` per-model 成本估計（含 cache 價）
- `terminal/app.py:687-720` statusline 即時 cache-hit %、累計成本、token/window；`otel_export.py:49-114` OTLP-JSON GenAI export（`looplane export-otel`）
- `startup_trace.py:1` startup phase telemetry
**Action Plan**:
- OTLP span 時間戳目前寫死 0（`otel_export.py:89-90`），改用 run manifest 時間並補 per-model-call/tool/subagent child spans；可選 live OTLP HTTP push
- CliConfig 加 per-session spend budget（statusline/TUI 門檻警告）；feature flags 檔支援
**Effort**: Medium

#### A16. IDE & External Integration — Score: 2/5
**Status**: Partial
**Evidence**:
- `editors/vscode/src/extension.ts:37-49,71-89,172-209` VS Code extension 推 diagnostics/open-files（atomic 寫 `.looplane/ide/*.json` + 可選 WebSocket）
- `ide.py:154-200,251-306` bounded、symlink-rejecting file-bridge 載入並注入 prompt；`agent/context.py:476,505` 中途更新 IDE context；`ide.py:309-336` 產生 `vscode://` deep links
- `lsp.py:57` + `tooling/definitions.py:355-422` managed LSP supervisor 與 4 個 LSP 語意工具
**Action Plan**:
- Extension 雙向化：persistent WebSocket 處理 agent→IDE 請求（publish diagnostics、reveal/open file、selection query）
- 註冊 `looplane://` URI handler（目前僅產生 `vscode://` 字串）
**Effort**: Medium

#### A17. Command System — Score: 3/5
**Status**: Implemented
**Evidence**:
- `cli.py:12,99-112` Typer CLI（root/auth/backend/policy/plugin/mcp/cloudflare 子群）；`slash_commands.py:17-41` 22 個 SlashCommand；:52-94 CommandMetadata（description/argument_expectation/aliases/invocation）；:139-210 Registry resolve/complete/parse
- `terminal/app.py:248-263` Textual BINDINGS 硬編碼（ctrl+c/l/o、q），無 keybindings.json loader
**Action Plan**:
- CommandMetadata 加 `is_enabled`；Registry 加 `register()`，啟動時載入 plugin/skill 定義的 slash commands（目前 `DEFAULT_COMMANDS` 是 hardcoded Final tuple）
- `~/.config/looplane/keybindings.json` loader 覆寫 Textual BINDINGS
**Effort**: Medium

#### A18. SDK / Programmatic API — Score: 4/5
**Status**: Advanced
**Evidence**:
- `sdk.py:1-5,176-281` 型別化 facade（~100 exports）；:134-150 async `run_task`；:54,179 `ConversationWebSocketApp`/`SharedWorkspaceContext` bridge
- `sdk.py:153-173` `replay_run_events`/`fork_run_at_event`；`cli.py:317-320` `-p` JSON 輸出；`docs/sdk.md:20-44` WebSocket attach 協議文件
**Action Plan**:
- 1.0 前凍結 SDK surface + deprecation policy（目前明示 0.x 可能變，`sdk.py:131`）；加 sync `run_task_sync` wrapper 與 EventSink callback 範例/整合測試
**Effort**: Medium

#### A19. Concurrency Management — Score: 4/5
**Status**: Advanced
**Evidence**:
- `contracts.py:122` per-tool `concurrency_safe`；`agent/tool_scheduler.py:124-132,326-328` 並行批處理條件 + asyncio.gather
- `agent/subagent_dispatch.py:878` parallel waves；`conversation_controller.py:58,127-128` TurnLimiter semaphore + lifecycle lock；`session.py:206`/`conversation.py:375` flock writer locks；`execution/local_process.py:29` BoundedSemaphore(8)
**Action Plan**:
- Hooks 並行執行（per-hook timeout）取代序貫 await
- MCP request path 加 bounded queue + backpressure
**Effort**: Medium

#### A20. Version Migration — Score: 1/5
**Status**: Partial
**Evidence**:
- `conversation.py:25,107,156` `SCHEMA_VERSION = 1`、`Literal[1]`；`session.py:33,76,82-84` 同為 v1（僅一處關於 `m2-unversioned-patch` 的保留註解）
- 無 `migrations/` 目錄、無 `runMigrations`/migrate 程式碼（grep migrate 僅註解）
- `cli.py:1374-1402` `looplane update` 委派 uv/pipx，無 startup 版本檢查
**Action Plan**:
- 建立 `src/looplane/migrations/` chain（v1→v2 起），載入 manifest 前執行升級 + backup/rollback — 趁還在 Literal[1]、成本最低時把骨架建好
- Startup 版本檢查（對齊 `looplane update`）；breaking-change 流程文件化
**Effort**: Medium

#### A21. File Operation Safety — Score: 4/5
**Status**: Advanced
**Evidence**:
- `tooling/read_versions.py:17-23` read-before-edit 強制 + hash mismatch 拒絕；`tooling/snapshots.py:29-49` temp+fsync+`os.replace`+dir fsync
- `tooling/snapshots.py:52-97` WorkspaceSnapshots capture/restore；`tooling/transactions.py:264-283` `tool_transaction` 任一步失敗全部 rollback；`tooling/patching.py:257` git patch rollback
- `agent/tool_scheduler.py:95-117` 執行前 approval diff/patch preview；`session.py:67-98` ApprovalAuditRecord 稽核軌跡；disposable clone 為外層 rollback 邊界
**Action Plan**:
- 【Low effort】持久化跨 turn file-history log（path、before/after hash、diff），提供使用者可見的跨 turn undo/稽核檢視（snapshots 目前僅 per-transaction in-memory）
- Approval preview 對 destructive ops 附 safer alternative 建議
**Effort**: Low

#### A22. Sandbox Execution Environment — Score: 3/5
**Status**: Implemented
**Evidence**:
- `sandbox/policy.py:43-71` CommandSandbox + `resolve_command_sandbox`（filesystem read/write roots 限制、單一 `verification` profile，:55 拒絕其他）
- `sandbox/launcher.py:14-66` macOS sandbox-exec / Linux bwrap+landlock argv 包裝；`sandbox/macos.py:42-56` SBPL `(deny default)`；`sandbox/linux.py:19-30` bwrap `--unshare-all --die-with-parent`（network namespace 移除）
- `tooling/executor.py:549-567` shell 工具與 verification checks 套用；SDK sandbox checks 預設開（`sdk.py:140`）
**Action Plan**:
- Landlock 補 explicit network deny/allowlist 與 macOS/profile 一致；加 memory/CPU rlimit quotas
- 支援具名 profiles 超出 `verification`；opt-out 需明確 flag（fail-closed 預設）
**Effort**: High

#### A23. Computer Use — Score: 1/5
**Status**: Partial
**Evidence**:
- `tooling/media.py:111-157` `take_screenshot(url, selector, ...)`（headless Playwright Chromium 擷圖，CSS selector 選區）；`tooling/definitions.py:577-611` 僅在裝 Playwright 時註冊
- 無 pyautogui/selenium/puppeteer、無桌面截圖、無 click/type 工具
**Action Plan**:
- （若列入範圍）`browser_act`（以 CSS selector click/type/select 後回傳截圖驗證）取代純擷圖；桌面控制需 session lock + escape 機制
**Effort**: High

### B. Context Engineering — 34/50

#### B1. Context Assembly Pipeline — Score: 3/5
**Status**: Implemented
**Evidence**:
- `prompts.py:81,89` PromptSection（name/content/cache_stable）+ `render_prompt_sections()` 有序渲染與驗證；:105 `build_coding_agent_system_prompt()` 組 8 sections（core/tool/interaction stable 在前，runtime/instructions/skills/workspace/memory dynamic 在後，:124-141）
- `cache_strategy.py:188-203` Anthropic cache_control 落在最後 stable section；:134 `cache_aware_prompt_ordering()` 有 trace-gated stable-prefix 重排但**無 production caller**（僅 sdk re-export + tests），實務靠建構順序
- `agent/context.py:202-277` sections 依序抓取（memory/instructions/skills/tools/workspace/interaction/runtime），:26 每 section 上限 16k 字元
**Action Plan**:
- 把 `cache_aware_prompt_ordering()` 接進 model-call path（或刪掉死代碼）；sections 用 content-hash memoization（見 B10）
- Memory/skills/workspace git status/IDE 等獨立 sections 並行解析；build 函式加 priority/override 參數
**Effort**: Medium

#### B2. Instruction Layering & Merging — Score: 4/5
**Status**: Advanced
**Evidence**:
- `instructions.py:13-15` AGENTS.md/LOOPLANE.md + `.override.md` 變體，scope 型別 user/project/project_override
- :40 user instructions（`LOOPLANE_USER_INSTRUCTIONS` 或 `$XDG_CONFIG_HOME/looplane/instructions.md`）；:63 root→leaf 階層探索；:138 更深的 `*.override.md` 壓制所有較早 project 層並產出 suppressed/active diagnostics（:143-163,:211）
- :48 驗證（non-symlink、64KB、strict UTF-8）；:194 SHA-256 fingerprint；`agent/context.py:536` + `agent/runner.py:1534` 每 turn 檢測 fingerprint 變化並 mid-run 注入重載 bundle
**Action Plan**:
- `PROJECT_INSTRUCTION_FILENAMES` 加入 `CLAUDE.md`（目前 native loader 不讀，僅 external_runner 提及）與定義其 vs AGENTS.md precedence；subagent per-agent instruction files
- `build_coding_agent_system_prompt()` 加 override-vs-append 參數；衝突時 user scope 真正勝出而非僅排序在前
**Effort**: Medium

#### B3. Memory System — Score: 3/5
**Status**: Implemented
**Evidence**:
- `memory.py:15,47` 型別化 memories（user_preference/project_fact/project_preference/session_summary），Markdown+YAML frontmatter memdir；:163 另有 legacy JSONL store（`/remember`）
- :279 `_relevance_score`（description+body keyword overlap + type boost + recency），但僅在 candidates>上限且有 instruction 時才評分（:308-312），否則回最近 N 筆；`RELEVANCE_THRESHOLD`（:287）定義未使用
- `agent/context.py:203` proactive injection 只在 run 開始時；`agent/memory_dispatch.py:138` `recall_memory` tool 不收 query（recency-only）
- `agent/memory_extraction.py:73` deterministic no-LLM session extraction（1500 字上限），compaction summary 寫入（:142 → `runner.py:1000`）
**Action Plan**:
- `recall_memory` 加 query 參數並一律依 description 相關性評分（用掉或移除 RELEVANCE_THRESHOLD）；mtime-decay 權重；注入前 drift check（引用的 path/symbol 是否還存在）
- save/extraction 加 negative rules（不存 code patterns/git 歷史/短暫狀態）；JSONL 舊 store 與 memdir 統一
**Effort**: High

#### B4. Conversation History Management — Score: 4/5
**Status**: Advanced
**Evidence**:
- `session.py:73` SessionManifest v1 持久化 full messages/usage/step/phase/verification/approval history，atomic writes + single-writer flock（:197-215,271-283）
- :285 `claim_and_validate_resume()` 驗證 request.json 連續性、workspace git root/base_sha、不確定副作用/terminal sessions 拒絕 resume
- `conversation.py:330` Ask conversations 的 ConversationStore（lease、append events、resume :805）；`commands/session_index.py:41` cross-session substring search + prefix 解析
- Compaction boundary 靠掃描 summary marker 重建（`agent/state.py:62`），無專用 boundary message type；`prompt_history.py:18` prompt history 為純字串 JSONL（cap 500、無 timestamp/dedup）
**Action Plan**:
- 引入型別化的 CompactBoundary conversation item（SessionManifest + ConversationManifest），ContextState flags 由它推導取代內容掃描
- prompt_history 加 timestamp+dedup，TUI 提供 Ctrl+R 式跨 session 搜尋
**Effort**: Medium

#### B5. Token Budget & Allocation — Score: 3/5
**Status**: Implemented
**Evidence**:
- `contracts.py:195,46` Usage 分 input/output/cached/reasoning，Limits 含 `max_total_tokens`（預設 None 無限）、`max_tool_output_bytes=200_000`、max_steps/wall_time
- `providers` 解析 cached tokens（`models.py:1095`）、cost 分 cached/uncached（`provider_catalog.py:173`）
- `runtime_semantics.py:85,102,121` 85% 壓提醒與 compaction 觸發；`agent/runner.py:943` `_token_budget_error()` 為事後檢查（hard stop 在 turn 後）
-  absence：native loop 零 pre-call token estimation（grep `countTokens|estimateTokens` 無結果；唯一估算是 conversation_controller 的 `len//4`）；uniform 200k byte cap 非 per-tool budget；無 per-model context-window 表（native providers 的 window 只透過 Codex telemetry 得到）
**Action Plan**:
- Pre-call 粗估（chars/4 或 provider tokenizer）against `context_window − reserved output`，並建 per-model window 表
- Per-tool maxResult budgets + aggregate tool-result token cap；compaction 後仍 ≥85% 允許第二 pass（見 B9）
**Effort**: Medium

#### B6. Dynamic Injection — Score: 3/5
**Status**: Implemented
**Evidence**:
- `contracts.py:171-185` `InjectedContext` 獨立 ConversationItem 型別（source + bounded NUL-free content）
- `agent/runner.py:1534-1541` 7 個 between-step 注入源（instruction reload/project-context reload/context-pressure/workspace reminder/runtime providers/IDE files/IDE diagnostics）；`context_providers.py:89-134` 外部 opt-in commands 回 schema-checked `RuntimeInjectedContext`（bounded）
- `conversation_controller.py:158-174,600-637` app-server inject queue（caps 16/queue、64 pending）per-turn 渲染
- 缺口證據：`hooks.py:36-41,55-57` HookDecision 只有 deny+reason（「cannot grant approval」），grep `additionalContext` 零命中；MCP connect/disconnect 無 instruction 注入
**Action Plan**:
- HookDecision 加 bounded `additional_context`（重用 context-provider schema），`_run_hook` callers 附加為 InjectedContext
- `post_tool_use` hooks 允許回傳 bounded `updated_output` 取代模型看到的 observation；MCP instructions 注入（見 A13）
**Effort**: Medium

#### B7. Information Retrieval Strategy — Score: 4/5
**Status**: Advanced
**Evidence**:
- `tooling/definitions.py:9-23,54-75` `list_files`（500 entries bounded）+ `search_text`（literal/regex、case、glob filter，rg 優先 + Python fallback 100-result cap，`tooling/search.py:88-189`）
- :24-53 `read_file` offset/limit + 指示 search-then-read 工作流；`tooling/filesystem.py:28-78` `_ReadCache` LRU（100 entries/25MB、mtime 驗證、unchanged 短路）
- :366-437 LSP 語意工具（symbols/references/definition/diagnostics，已設定 LSP 時）；:263-315 `web_fetch/web_search`；subagents 預設 read-only 工具子集
**Action Plan**:
- 新增 bounded glob tool（pattern→mtime-sorted paths，共用 `WorkspaceFiles.walk` + policy 過濾）
- Post-compact restoration 改由 `_ReadCache` 還原內容（見 B9）；新增 read-only `explore` agent definition（目前 agents/ 只有 coder/general）
**Effort**: Medium

#### B8. Multimodal Input — Score: 4/5
**Status**: Advanced
**Evidence**:
- `attachment_manager.py:14-16,101-104,181-233` 媒體型別（png/jpg/gif/webp/svg + PDF binary + ~80 text/code 副檔名）、20MB/512KB/10-per-message/5-per-session 上限、binary base64
- :281-370 `read_clipboard_image()`（macOS pngpaste/osascript、Linux xclip/wl-paste）；`terminal/composer.py:52-57,108-132,177-179` drag-drop `FileDropped`、paste 攔截、Ctrl+V clipboard image
- `tooling/media.py:26-46,82-85,111-157` `view_image`（Pillow LANCZOS resize）+ Playwright `take_screenshot`；`models.py:422-449` images 原生送各 dialect、PDF 僅 Responses dialect `input_file`、非圖附件在 Anthropic 降級為 text
**Action Plan**:
- PDF 文字抽取（pypdf）+ 頁範圍選取與 `read_pdf` paging 工具（目前 PDF 為不透明 binary）
- `.ipynb` 附件渲染為有序 code/output cells 而非拒絕；clipboard 檔案/PDF 支援
**Effort**: High

#### B9. Context Eviction & Compression — Score: 3/5
**Status**: Implemented
**Evidence**:
- `runtime_semantics.py:85-99` 85% auto-compact 觸發；`slash_commands.py:261-262` `/compact` 手動指令；`conversation_controller.py:176-246` interactive compaction（PRE/POST_COMPACT hooks、local checkpoint fallback last-20 snippets、external 等待 `CompactionCompletedEvent`）
- `runtimes/codex/session.py:178,361-374` Codex native compaction 委派 RPC
- `runtime_semantics.py:121-185` + `prompts.py:332-366` native-loop fallback span（protected head 2 + retained tail 4、deterministic bounded summary）；`agent/runner.py:978-1023` splice + persist + hooks
- `prompts.py:392-459` + `agent/context.py:388-424` post-compaction workspace reminder（changed files/check status/paths/constraints，4K 上限）— metadata 非內容還原
**Action Plan**:
- 【優先】遞迴 recompact：`already_applied` guard（`runtime_semantics.py:134-135`）改為 N turns 後清除並在仍超標時重套；summarized spans 中的圖片附件 strip/downsample（目前 base64 圖片會殘留在 post-compact history）
- Post-compact reminder 還原 top recent paths 的 bounded excerpts（重用 B7 `_ReadCache`）；接上既有 `SUMMARIZER` role（`provider_catalog.py:54`）做 LLM summarization 取代 extractive truncation；hooks 允許自訂 summary/restoration（目前 deny-only）
**Effort**: Medium

#### B10. Cache Strategy — Score: 3/5
**Status**: Implemented
**Evidence**:
- `prompts.py:80-102,124-141` PromptSection `cache_stable` metadata、渲染 emits stable/dynamic 邊界、system prompt stable-first 建構
- `cache_strategy.py:188-203` Anthropic `cache_control: ephemeral` 落最後 stable block；:69-81 provider mapping（cache_control / prompt_cache_key）；:206-232 affinity key = sha256(stable sections + tool schemas) 排除 dynamic
- `models.py:711,852,1062` 三 dialect 都呼叫 `apply_provider_cache_defaults` + trace；trace 對 missing cache_control/key 警告（`cache_strategy.py:244-265`）並 per-call 記錄
- 缺口證據：`prompts.py/cache_strategy.py` grep `memoize|lru_cache` 零命中（sections 每 call 重算）；`cache_aware_prompt_ordering` 無 production caller（見 B1）；僅 ephemeral scope，無 global scope
**Action Plan**:
- 【Low effort】把 `cache_aware_prompt_ordering(mode=TRACE_READY)` 接進 model-call path（用上面已記錄的 ProviderCacheTrace）
- Section rendering content-hash memoization（key 含 name/content/cache_stable）；Anthropic `global` scope 適用於 org-stable prefix；trace 補 hit/miss 計數
**Effort**: Low

### C. Prompt Engineering — 14/30

#### C1. Instruction Writing Patterns — Score: 3/5
**Status**: Adequate
**Evidence**:
- `prompts.py:30,36,38,60` "Priority rules:"、"Never read or expose credentials..."、push 情境條件規則、read-only 情境條件（明確 conditionals）
- `dialect.py:132,137` MUST/NEVER 強語言範式（核心 prompt 只有句首 "Never"，強度分級不一致）
- `CLAUDE.md:7` import-linter 強制（專案層紀律強，model-facing prompt 層弱）
**Action Plan**:
- CODING_AGENT_SYSTEM_PROMPT priority rules 加 IMPORTANT:/MUST NOT 分級（mirror dialect.py 用法）
- `prompts.py` Examples（:63-71，僅 4 項）改為 Don't/Do anti-pattern table（replace_text/apply_patch/shell 繞過/過早驗證）
- `agents/*.md`（general.md:13、coder.md:13 皆單句）補 scope 邊界與 when-NOT；skill template 要求 priority-ordered rules
**Effort**: Medium

#### C2. Tool Description Quality — Score: 3/5
**Status**: Adequate
**Evidence**:
- `tooling/definitions.py:12-13,28,80-82,100` list/read/replace/create 有 when 與 when-NOT（"Do not use it for new files..."、"Prefer this over hand-writing a unified..."）與唯一性/格式約束
- 缺口：search_text（:56-60）、shell（:129-135）、git_diff、web_*、LSP/背景工具僅 1-3 句、無 when-NOT；高風險參數（query、old_text/new_text、content、patch）無 description 欄位；無 input example（replace_text 一處除外）；shell 未寫 "prefer dedicated tools over shell"
**Action Plan**:
- search_text/shell/git_diff/web_*/LSP 補 when-NOT 與 Prefer-X-over-Y 子句；每個參數加 description（old_text 唯一性、patch hunk 要求、query literal-vs-regex）
- 每個 mutating tool 一個正確 input 範例；ToolDefinition 加 search-hint（接 A3）
**Effort**: Medium

#### C3. Few-Shot & Example Design — Score: 2/5
**Status**: Basic
**Evidence**:
- `prompts.py:64,66` 正確/錯誤 replace_text flow 成對範例（唯一成對者）；`tooling/definitions.py:81` 一行正確範例；`dialect.py:146,149` invoke 格式範例（toy：`src/main.py`）
- 缺口：apply_patch 只有形狀描述無具體 diff 範例；無 edge cases（duplicate old_text、驗證失敗、truncated read、denied shell、publish_changes 不可用）；無 final answer / reviewer verdict / subagent handoff 的 output templates；repo 內無 bundled/example skills
**Action Plan**:
- 補 apply_patch 具體 unified-diff 範例 + ambiguous old_text 範例；edge-case 範例（驗證失敗恢復、read-only 直接回答、depends_on handoff）
- Final answer 與 reviewer verdict 的 output templates（files checked、risks、verdict）
- Ship 1-2 個 example skills（`.looplane/skills/`）錨定 skill 撰寫格式
**Effort**: Medium

#### C4. Reasoning & Thinking Guidance — Score: 2/5
**Status**: Basic
**Evidence**:
- `agent/thinking_classifier.py:11,51,60` THINKING_BUDGETS + keyword/length/deep-loop 自動分類（harness 側完備）
- `prompts.py:45-46` 僅驗證時機條件句；PromptSections 無 investigate→analyze→hypothesize→implement 階段結構；thinking 分級邏輯對模型不透明、coder agent 無 phase 指引
**Action Plan**:
- CODING_AGENT_SYSTEM_PROMPT 加簡短 Reasoning section（先 reproduce/diagnose、陳述假說、改後驗證）
- coder agent definition 加 inspect→plan→implement→verify 階段指引；`cli_config` thinking_level 語義文件化讓使用者可理解
**Effort**: High

#### C5. Guardrails & Boundary Control — Score: 3/5
**Status**: Adequate
**Evidence**:
- `prompts.py:31,36,42,75` untrusted-data framing、credential/scope 禁令、push 情境的誠實申報（不假稱已嘗試/CI 成功）、「未被要求不改檔」
- `external_runner.py:847-848` disposable clone 邊界句；`skills.py:115` skill 優先級低於 system/policy
- 缺口：prompt 無 dangerous-operations 清單（rm -rf/force-push/DROP TABLE，enforcement 只在 permissions.py 程式碼，模型看不見）；無 YAGNI/minimal-change 明文（僅「不需改則不改」）；injection 僅隱含 framing、無「flag 可疑 injection 給使用者」規則；無 OWASP/可逆性檢查
**Action Plan**:
- Prompt 層加 dangerous-operations 清單（mirror `permissions.py` CRITICAL_COMMAND_PATTERNS）+ safer alternative 指引
- 加 YAGNI 一行與 blast-radius 檢查；明文 injection 規則（標示給使用者而非服從）
- 安全 bullet：不引入 command injection/XSS/SQL injection，優先 parameterized/safe APIs
**Effort**: Medium

#### C6. Tone, Style & User Adaptation — Score: 1/5
**Status**: Minimal
**Evidence**:
- `prompts.py:74,195` 單行風格常數 "Be concise and markdown-aware..."、`response_style` 預設字串；`terminal/app.py:925-931` Ctrl+O 僅影響 TUI 顯示
- `render_interaction_prompt_context(response_style=/ask_mode=)` 參數存在但 `agent/context.py` 一律呼叫預設；無具名 styles、無 locale、無 emoji/header 政策、無依使用者專業程度的適應
**Action Plan**:
- 【接線成本低】`response_style`/`ask_mode` 接 CliConfig（既有參數未接使用者設定），per-session 可選
- 2-3 個具名 styles（concise/explanatory/learning）注入 interaction_policy section；interaction context 加語言偏好事實（以使用者語言回應）與 emoji/header 政策行；verbosity 指引補「何時展開（高風險變更/需解釋）vs 一句話」
- 與 A11 共用 style registry（一次做完兩維）
**Effort**: Medium

## Action Plan (Priority Order)

排序原則：低分優先、同分位 Low effort 優先；A10/A12/B9/B10/A13 依實務影響提前（理由見備註）。

| Priority | Dimension | Current | Target | Effort | Impact / 備註 |
|----------|-----------|---------|--------|--------|--------|
| 1 | B10 Cache Strategy（接線 ordering + memoization） | 3 | 5 | Low | 死代碼接線即可，直接省 token 成本 |
| 2 | A21 File-history 持久化 | 4 | 5 | Low | 跨 turn undo/稽核，in-memory snapshots 已有基礎 |
| 3 | A20 Migration chain 骨架 | 1 | 3 | Medium | 趁 Literal[1] 成本最低時建；晚做schema 成本指數上升 |
| 4 | C6+A11 Output styles 接線 | 1/2 | 3/3 | Medium | response_style 參數已存在，接 CliConfig+`/style` 即可 |
| 5 | A10 Worktree isolation 接線 | 3 | 4 | Medium | flag 已存在但從未建 worktree，並行子代理人衝突風險（功能缺口） |
| 6 | B9 遞迴 compaction + 圖片 strip + 內容還原 | 3 | 4 | Medium | 長對話必撞牆；接 SUMMARIZER role 做 LLM summarization |
| 7 | A12 Task tools + Plan mode | 2 | 4 | Medium | 競品標配；與 A7 Mode 抽象一起設計 |
| 8 | A13 MCP instructions 注入 + discover fault isolation | 4 | 5 | Medium | 剛合併 MCP 管理的直接延伸，`initialize.instructions` 目前被丟棄 |
| 9 | A4 統一 Settings loader + watcher | 3 | 4 | Medium | 4+ loaders 碎片化；env 散落各處 |
| 10 | B5 Pre-call token estimation + per-tool budgets | 3 | 4 | Medium | 目前純事後反應；與 6 一起處理 compaction 觸發精度 |
| 11 | A3 ToolSearch 延遲載入 | 4 | 5 | Medium | MCP 工具增多後每 turn schema 膨脹的解法 |
| 12 | B3 Memory 相關性打分常態化 + decay/drift | 3 | 4 | High | RELEVANCE_THRESHOLD 未用、recall 不收 query |
| 13 | A8 Background supervisor | 2 | 4 | High | 大工程，依使用者需求（長時間任務）再排 |
| 14 | A23 Computer Use、A6 per-task role routing、A22 sandbox profiles/quotas | 1/4/3 | 3/5/4 | High | 產品定位決定是否投入 |

---
*本報告由 agent-diff skill 六個平行 subagent 於 2026-12-09 產生，證據 anchored 於當下程式碼。`docs/agent-diff-report.md` 舊版 backlog 依賴未實作聲明者，以本版分數為準。*
