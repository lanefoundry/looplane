# OpenClaw / Hermes Agent 可借鏡點（2026-12-10 補掃）

對照 looplane agent-diff 缺口（A8 背景/排程、B3 記憶、A1 hooks 注入、B9 壓縮、A9 skills、A6 模型路由、A16 多介面）。證據格式 `path#symbol`，路徑以各 repo 根目錄為準。

## Hermes Agent（hermes-agent/）

### B9 三層壓縮（最大收益）
- `agent/context_compressor_prune.py#prune_tool_results_only` — 第一層：只 stub 舊 tool results，零 LLM，先省再說。
- `agent/micro_compaction.py#_micro_compact` — 第二層：一次只摘要一個舊 exchange（rolling）。
- `agent/context_compressor.py#ContextCompressor._walk_tail_budget` — 第三層：便宜aux model 摘要中段，head+tail 受 token 預算保護，iterative summaries；`agent/memory_manager.py#on_pre_compress` 讓 memory provider 先 flush。
- Borrowable：prune→micro→full 三層取代 looplane 一次性 extractive（Med）。

### A1 Hooks 超越 deny-only
- `agent/turn_context.py#_collect_pre_llm_call_context` — `pre_llm_call` 可回 `{"context": str}` 注入 user turn。
- `agent/turn_finalizer.py:556` `transform_llm_output` first-wins 改寫最終文字（held-stream variant fail-closed 為固定 withheld notice）；`transform_tool_result`/`transform_terminal_output` 改寫工具輸出；`pre_tool_call` 可 block 或改 args；`pre_verify` 可強制再驗一輪。
- `agent/shell_hooks.py#_make_callback` — shell hooks 用 stdin JSON → stdout JSON directive（block/context），Python plugins 才能做完整 transform。
- Borrowable：`HookDecision` 加 `additional_context`（注入 InjectedContext）+ `transform_tool_result`/`updated_output`（Low-Med）。

### A9 Skills 生命週期
- `agent/background_review.py` — 每 turn 後 fork 一個 cache-parity agent（工具白名單、`skill_manage`+memory 寫入、`_SKILL_REVIEW_PROMPT` umbrella 規則）問「要不要存成 skill/memory」。
- `agent/curator.py#maybe_run_curator` + `#apply_automatic_transitions` — idle 觸發（≥7d、≥2h idle、無 daemon），deterministic active→stale(14d)→archived(30d)，pinned/locked/cron 引用豁免，只 archive 不刪，state 存 `skills/.curator_state`；LLM umbrella consolidation 為 opt-in（`DEFAULT_CONSOLIDATION=False`）。
- `tools/skills_tool.py#_skill_readiness` — frontmatter `required_environment_variables`/`required_credential_files` 在 `skill_view` 時檢查（缺 secrets 會 prompt 並註冊 env passthrough）；bin gating 未強制（`prerequisites.commands` 存在但回傳空）。
- `agent/prompt_builder.py#build_skills_index` — 索引（name+desc 約 60 字）常駐 prompt、body 按需 `skill_view` 載入（looplane 已接近，補 desc clipping 即可）。
- Borrowable：background-review fork（Med）、curator deterministic transitions（Low-Med）、env/credential-file gating（Low）。

### B3 Memory
- `tools/memory_tool_store.py#MemoryStore` — char-budget `MEMORY.md`(2200)/`USER.md`(1375)、`§` 分隔條目、全文注入 system prompt；overflow 時 error 帶 live entries 讓模型自己 consolidate（`#_failure_with_entries`，≤3 次/turn），非 timer、非靜默截斷。
- `agent/memory_provider.py#MemoryProvider` — 外部 memory provider ABC（prefetch/sync_turn/on_session_end/on_pre_compress），一次一個。
- Borrowable：overflow→模型自整理（Low）；pre_compress flush hook（Low，接 B9）。

### A8 Cron
- `cron/jobs.py#JOBS_FILE`（JSON + flock + auto-repair）與 `cron/executions.py#_initialize_schema`（SQLite ledger，含 missed/cancelled rows）分離。
- `cron/missed_runs.py` — per-job `catch_up`/`grace_minutes` 或全域設定；recurring misses 塌陷為一次 catch-up（`missed ×N` 記帳）；one-shot 超 grace(120s) 不補；跳過的 slot 必留 ledger row。
- `cron/scheduler.py#_is_cron_silence_response` — `[SILENT]` sentinel 抑制投遞、script jobs 以 `wakeAgent=false` gate、failure alert-once + repeat throttle（`#_failure_repeat_alert_hours`）。
- Borrowable：jobs+ledger 雙檔、missed 政策表、`[SILENT]` 抑制（Med/Low）。Hermes 在 gateway process 內 tick，不另開 supervisor daemon。

### A6 Credential pools / fallback
- `agent/credential_pool.py#CredentialPool` — 每 provider 多 key，strategies fill_first/round_robin/least_used/random（`agent/credential_pool_selection.py#_strategy_pick`）、exhausted cooldown+TTL、OAuth refresh/rotation、per-model cooldown。
- `agent/agent_init_fallback.py#_init_fallback_chain` + `agent/fallback_cooldown.py#switch_deferred_by_reset`（reset-aware 不 thrash 限流主模型）；per-model `reasoning_effort` 覆寫並 clamp 到宣告支援範圍（`agent/reasoning_effort.py#clamp_effort`）。
- Borrowable：provider slot 內 key rotation+cooldown（Med）；efforts clamp（Low）。

### A3/A7 Toolsets + A22 Terminal backends
- `tools/toolsets.py#TOOLSETS` — `{description, tools, includes}` 命名 bundles，per platform/session 解析（`#_get_platform_tools`）；webhook 平台取得 read-only 安全子集（`_HERMES_WEBHOOK_SAFE_TOOLS`）。
- `terminal_backends/environment.py#BaseEnvironment` ABC（execute/persistent sessions/file fetch）；backends：local/docker/ssh/modal/daytona/vercel_sandbox/device + plugin envs（`terminal_backends/backends.py#_BACKEND_SPECS`）。
- Borrowable：命名 toolsets per surface（Low-Med）；`BaseEnvironment` 介面 + docker 第二 backend（Med）。

### A16 ACP adapter（編輯器整合）
- `acp_adapter/server.py#HermesACPAgent` stdio JSON-RPC：`new/load/resume/fork/list_sessions`、`cancel`、排隊 prompt drain + interrupt-rewrite、`set_session_model/mode/config_option`。
- `acp_adapter/edit_approval.py#EditProposal` — 編輯提案含 diff payload + approval modes（ask/workspace-session/session，sensitive paths 永遠 ask）；`acp_adapter/permissions.py#await_permission`（含 allow-permanent）；`acp_adapter/elicitation.py` clarify 走 MCP elicitation。
- `acp_adapter/events.py#_build_plan_update_from_todo_result`（todo→plan panel 事件合成）、`_build_usage_update`、per-session MCP attach（`#_register_session_mcp_servers`）。
- Borrowable：edit-proposal approval 模式（Med）、todo→plan panel（Low）、elicitation clarify（Low-Med）。

### B8 Voice
- `speech/transcription/local.py#_load_local_whisper_model`（faster-whisper、CUDA→CPU fallback、idle-unload）、`whisper_cpp.py`、`local_command` 任意 CLI 逃生門（`speech/transcription/`）；TTS local Piper/NeuTTS/KittenTTS + cloud plugins，registry 模式（`agent/transcription_registry.py`、`../tts_registry.py`）。
- `speech/voice/mode.py` push-to-talk（RMS silence auto-stop），TUI/Gateway 共用。
- Borrowable：`local_command` STT escape hatch 先行（Low）；完整 PTT-in-TUI（High）。

## OpenClaw（openclaw/）

### A8 Cron 狀態保真
- `src/cron/types.ts#CronJobState` — `scheduleActivatedAtMs` fence 讓 schedule 編輯不虛構 missed work；`#startupCatchupAtMs/pacedNextRunAtMs`。
- `src/cron/store.ts#saveCronJobsStoreChanges` — revision-checked saves；quarantined-job side store 保留壞 job 不丟棄。
- `src/cron/service/startup-run-repair.ts#markInterruptedStartupRun` — 重啟時中斷的 run 標 `STARTUP_INTERRUPTED` 但不 fail job；uncertain one-shots 永不重放、recurring slots 保留。
- `src/cron/pacing.ts#parseCronPacingBounds` — `{min,max}` pacing clamp 產生 jittered self-rescheduling。
- Borrowable：exact-slot catch-up + interrupted repair（Med）；pacing clamp（Low）。

### B9 Context engine 合約 + 迭代摘要
- `src/context-engine/types.ts#ContextEngine` — `assemble/ingest/bootstrap/compact` 生命週期；`AssembleResult.requestCompaction` 在下一個 settled tool boundary mid-turn 請 host 壓縮；`ownsCompaction` 讓 host 每 request 重查 admission。
- `packages/agent-core/src/harness/compaction/compaction.ts#prepareCompaction` — `keepRecentTokens`（預設 20000）+ **previous-summary 欄位做 iterative updates**；`file-operations.ts#mergeSummaryFileOperations` 把 read/modified file lists 折進 summary；`compaction-cut-point.ts#findCutPoint` 只切 turn 邊界。
- Borrowable：iterative re-compaction（prevSummary+filesTouched+tail）取代 one-shot（Med）；immutable-transcript successor rotation（Med）。

### B3 Memory dreaming
- `extensions/memory-core/src/flush-plan.ts#buildMemoryFlushPlan` — compaction 前 flush turn（~4000 tok soft threshold）只寫 dated `memory/YYYY-MM-DD.md`，bootstrap 唯讀。
- `extensions/memory-core/src/dreaming-phases.ts#prepareLightDreaming/#prepareRemDreaming` — light→REM→deep 分階段 dreaming；`dreaming-cron.ts#reconcileShortTermDreamingCronJob` 讓 dreaming 本身成為 declaratively 管理的 cron job。
- `src/.../short-term-promotion.ts#rankShortTermPromotionCandidates` — promotion scoring：frequency/relevance/unique-query diversity/recency half-life decay/consolidation/concept tags，`minScore/minRecallCount/minUniqueQueries/maxAgeDays` 閘門後才升長期記憶。
- `extensions/active-memory/recall.ts` — 每 turn 前 subagent recall（cache + circuit-breaker）。
- Borrowable：pre-compaction dated flush（Low）；promotion scoring + half-life decay（Med）。

### A1 Plugin turn-context 注入 + tool rewrite
- `src/plugins/host-hook-turn-types.ts#PluginNextTurnInjection` — 佇列式注入（`idempotencyKey`、`ttlMs`、`prepend_context|append_context`），`src/agents/plugin-turn-context.ts#resolvePluginTurnContext` drain 並與 hook 結果合併。
- `src/plugins/hook-before-tool-call-result.ts#PluginHookBeforeToolCallResult` — hook 可改寫 `params` 不只是 block。
- Borrowable：next-turn injection queue（TTL/idempotency）（Low）；before_tool_call param rewrite（Low）。

### A14 Exec approvals UX
- `src/node-host/exec-policy.ts#resolveNodeExecConfigPolicy` 分層 global→agent；`#evaluateSystemRunPolicy` typed denials（`security=deny`/`approval-required`/`allowlist-miss`）；決策 `allow-once|allow-always`。
- `src/node-host/invoke-system-run-allowlist.ts#evaluateSystemRunAllowlist` — shell pipeline 逐 segment argv 分析；trusted skill bins 為 `autoAllowSkills`（預設 false）。
- `src/infra/exec-approvals-config.ts#createFailClosedExecApprovalsFallback` — fail-closed 預設 store。
- Borrowable：pattern-scoped standing grants + segment 分析（Med）；fail-closed store（Low）。

### A6/A16 Routing 與 channels
- `src/routing/resolve-route.ts#resolveAgentRoute` — bindings 以 channel/account/peer/guild/team/roles 路由到 agent+session key；`src/channels/model-overrides.ts#ChannelModelOverride` per-channel/group/parent-session 模型覆寫鏈。
- `src/agents/model-fallback-candidates.ts` + `model-fallback-runner.ts` — ordered ladder、per-provider cooldown/sticky、不消耗 fallback 於 local coordination failures；`src/agents/failover/classify-core.ts#classifyFailoverReasonCore` 先分類 auth/billing/rate-limit/timeout。
- `src/channels/plugins/types.plugin.ts#ChannelPlugin` — config/pairing/security/outbound/gateway/lifecycle/streaming/threading/message/heartbeat/agentTools 選填 adapters 組成；`src/pairing/pairing-challenge.ts#issuePairingChallenge` + `allow-from.ts#mergeDmAllowFromSources/#isSenderIdAllowed`；`src/channels/message/ingress-queue.types.ts#ChannelIngressQueue` durable ingress（claim/release/complete/dead-letter、backoff 1s→3min×8、24h dead-letter）；`src/infra/delivery-queue-sqlite-claim.kernel.ts` SQLite outbox UUID-fenced leases + may-have-sent 去重（`send.ts#durableMessageBatchMayHaveReachedRecipient`）。
- Borrowable：reason-classified fallback + cooldown（Med）；per-surface 模型覆寫鏈（Low）；pairing/allowlist merge（Low）；claim-fenced outbox（Med，多介面時）。

### A9 Skills gating（與 QwenPaw 收斂）
- `src/skills/types.ts#OpenClawSkillMetadata.requires{bins,anyBins,env,config}` + `os`/`always`；`src/skills/loading/config.ts#shouldIncludeSkill/#evaluateRuntimeEligibility` 不符合者直接不進 prompt。
- `src/skills/loading/skill-precedence.ts#mergeSkillRecords` last-wins + collision logging。
- Borrowable：requires gating + shadow warning（Low）。

## 跨專案收斂訊號（多個專案獨立做出相同機制）

1. **Memory consolidation「dream」**：NanoBot Dream（cursor+git）、QwenPaw auto_dream、OpenClaw staged dreaming+promotion scoring、Hermes background review+curator、Khoj LLM create/delete — 五方收斂，應列 looplane B3 第一優先。
2. **Durable cron 執行層**：Hermes（jobs.json+SQLite ledger、missed 塌陷、[SILENT]）、NanoBot（jobs.json+outbox SQLite）、OpenClaw（exact-slot、interrupted repair、pacing）、Khoj（NL→cron+should_notify gate）、QwenPaw（JobsFile v2+history cap）— missed-run 語義與「agent 主動跳過通知」是共識。
3. **Hook 注入 context**：Hermes `pre_llm_call→{context}`、OpenClaw next-turn injection queue、QwenPaw modes 的 prompt contributors — looplane deny-only hooks 是明顯落後點。
4. **壓縮分層/迭代**：Hermes prune→micro→full、OpenClaw iterative prevSummary+filesTouched、NanoBot accepted-prefix 增量（commit-after-fit）— 都優於 looplane 一次性 extractive。
5. **Skills requires gating**：OpenClaw/QwenPaw/Hermes(env) 三方收斂 — Low effort 先行項。
6. **Fallback 分類學**：QwenPaw pre-output eligible、NanoBot error-kind+circuit breaker、OpenClaw reason-classified+cooldown、Hermes credential pools — looplane 已有 chain，缺分類與 key 層 rotation。
