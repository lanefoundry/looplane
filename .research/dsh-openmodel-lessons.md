# DeepSeek / open-model harness 一脈可借鏡點（2026-12-10 補掃）

對象：`dsh-Go/`（ccch1mneyyy/dsh-Go，Flutter client + patched upstream DeepSeek Harness Node 引擎）、`dsh-TUI/`（TypeScript React/Ink fork，Cordis plugin）、`openinterpreter/`（Rust，OpenAI Codex fork，實際增量在 chat-wire-compat + provider catalog）。證據格式 `path#symbol`（repo 根為準）。

## dsh-Go

- 架構：`packages/dsh_client/lib/src/mux.dart#DshMux` — local/SSH/relay 三種 transport 對 UI 透明；本機模式由 Kotlin `RuntimeController.kt#status` 在 PRoot Ubuntu 跑 `dsh web`（127.0.0.1:3080）。引擎本體/loop 在 upstream，本 repo 是 client+transport+patches。
- Cache 鐵律：`app/android/.../phone/PhoneToolCatalog.kt:6` — phone tool schemas **永不變更**，任何變更「invalidates DeepSeek's KV cache from the first changed token」。
- DeepSeek 適配（patches）：`runtime/patches/deepseek-refusal.diff` — refusal/error 時丟棄 thinking replay state（poisoned block 不重播）；`empty-tool-name-replay.diff`（空 tool name → "unknown"）、`piai-tool-call-id.diff`（缺 id 合成 `call_<ts>_<idx>`）；`phone-model-minimum-reasoning.diff#reasoningInfo` — `minimumReasoning` floor（efforts off/low/high/max，避免 UI 的 low 靜默變 off）。
- Session resync：seq-ordered durable events + snapshot；重連不重播、pending waterfalls 以同 eventId 重送、follow streams 以 fresh snapshot 重開（`mux.dart:24`、`ChatTranscript.apply` 冪等合併）。跨裝置只有 explicit backup（SHA-256 chunked transfer、AES 靜態加密、**restore 成新 session 不 merge**）。
- 遠端安全：`packages/dsh_remote/lib/src/account/remote_account.dart#RemotePairing` QR pairing + Noise identity TOFU pinning（fingerprint 變更 fail-closed 拒連）；`tunnel_carrier.dart#harnessRemoteAllowlist` endpoint allowlist。手機控制 SafetyGate 硬規則（銀行/付款/secret 頁面 deny-list）寫死 native code、不可被 prompt 豁免；確認分三層 `ASK` / `TASK`（本 turn 豁免）/ `ALWAYS`，per-app grants 只能在 Settings 設定（`app/android/.../phone/SafetyGate.kt#SafetyGate`）。
- UI：`SendMode now/steer/queue/interrupt`（`app/lib/state/chat_state.dart#SendMode:21`），steer=下個 step、queue=下個 turn、interrupt=立即中斷；turn 過程（reasoning+tools）折成單列 `TurnProcessRow`（`chat_rows.dart#_fold`）；全螢幕 diff 頁 swipe 切檔（`diff_page.dart#ChangeDiffPage`）。
- Not found：loop-breaker、prompt-cache 建構、tamper-evident audit log（此 repo 不關 looplane 缺口）。

## dsh-TUI

- 渲染：`src/ink/ink.tsx#scheduleRender` 16ms 節流（leading+trailing、microtask deferred、generation guard）；`src/ink/screen.ts#diffEach` Int32 cell damage-region diff；`src/components/MessageList.tsx#visibleRows/heightOf` — off-screen rows 變 fixed-height placeholder 不進 layout、framed backfill（tail 先、history 分幀）、bounded caches + LRU（wrapText/markdown tokens）。
- Smooth reveal：`src/components/smoothReveal.ts#revealStep/revealTick` ~30fps、步長 `max(3, ceil(backlog/8))` 指數追趕、永不超前到達量；history/replay 直接全畫。
- 狀態列：`src/screens/StatusLine.tsx#StatusLine` + `StatusMetrics.ts#renderContextBar` — segmented context bar（三行：context bar / 欄位列 model→TPS→thinking→mode→ctx→cache→tokens→cost｜git→cwd→title / hints+working row），欄位依寬度逐級丟棄。
- 互動：`src/screens/chatOverlay.ts#ChatOverlay` 單一 overlay union（~20 kinds）統一擁有鍵盤，Esc ladder（help→preview→menu→selection→interrupt→clear→double-Esc rewind）；`docs/interaction.en.md#Message delivery semantics` — Enter=steer（下個 step boundary）、Tab=queue、Ctrl+Enter=interrupt-now，Esc 中斷時 held queued 訊息不自動重送（recall selector）；`src/components/approvals/ApprovalPanel.tsx#ApprovalPanel` — reject 欄位可打字寫原因、allow-always 不可單擊觸發、Esc/Ctrl+C fail-closed。
- 寬度閘門：`src/components/sidePanel/dimensions.ts#canSplit` ≥93 cols 才 split（CHAT_MIN=64、PANEL_MIN=28、ratio 0.68），`src/ink/timeline-rail.ts#RAIL_MIN_TERMINAL_WIDTH=60` turn rail。
- Session：`src/screens/SessionSupervisor.tsx#SessionSupervisor` 單一兩欄畫面（workspace rail + sessions、type-to-filter、row0=new）；parking model — 切換不結束、背景 turns 繼續跑、per-session drafts 保留、跨 process mount ledger（lockfile+atomic rename，foreign-held 標 `held by pid N` 不可點）。
- 架構：`docs/architecture.en.md#The session log is the source of truth` — backend JSONL 為 truth、TUI 是 bounded projection 可完全重建；replay 與 live 共用同一 event vocabulary（seq/anchor/callId 配對）；`cancel(cause)→CancelReceipt{stillQueued,outcome}` 不假裝佇列已空。

## openinterpreter（Codex fork）

- 增量本體：`FORK_DELTA.md#Fork delta`（~20 upstream paths）— Chat/Messages wire-compat、118-provider generated catalog、`INTERPRETER_HOME` branding；其餘 loop/compaction/sandbox 為 upstream Codex 機制。
- Wire 修復包：`codex-rs/chat-wire-compat/src/request.rs#convert_request`（reasoning_effort 在帶 tools 時會被真實端點拒絕→strip）、`stream.rs#finalize_tool_calls`（缺 `index` 視為上一個 call 續行＝Groq gpt-oss、`reasoning` 自 `reasoning_content` 別名、空 args→`{}`、整組 JSON 驗證通過才 publish、`MAX_TOOL_CALLS_PER_RESPONSE` 上限）、`messages.rs#MessagesCompatClient`。
- Pre-step 預算閘門：`core/src/context_manager/history.rs#estimate_token_count_with_base_instructions`（bytes/4 粗估，server usage 回來後校正）、`core/src/session/context_window.rs#context_window_token_status` 每 step 計算並在下一次 sampling 前 gate auto-compact（填 looplane 無 pre-call estimation 的洞）。
- Compaction：`core/src/compact.rs#run_inline_auto_compact_task` + `prompts/templates/compact/prompt.md` handoff-summary（progress/decisions/remaining/critical-data）、從頭 trim 保 prefix cache、保留 recent tool outputs（`compact_retained_tool_outputs.rs#is_retained_tool_output`）。
- Steering：`core/src/session/turn.rs#run_turn` loop 內 drain pending input（mid-turn 訊息進 next step 而非 next turn）；`allow_deep_research` 等 per-turn 參數。
- Provider catalog：`codex-rs/provider-catalog/provider_catalog.json` 由 models.dev 生成（118 providers，含 wire_api/base_url/per-model context windows），catalog ≠ credentials 明確警告。
- 啟動 prewarm：`core/src/session/startup_prewarm.rs#schedule_startup_prewarm` + `mcp_prewarm.rs` — WS session/auth/MCP 在 TUI 啟動期間背景預熱，不佔 first-turn 路徑。CodeMode yield timeouts（`tools/code_mode/mod.rs#CodeModeSessionProvider` 的 `yield_time_ms`/`max_exec_yield_time_ms`）與 step budget 解耦。
- Memories 兩階段：`codex-rs/memories/README.md` — Phase1 並行抽取（DB lease+retry+secret redaction）→ Phase2 單一 global lock 的 consolidation sub-agent（無 network/approvals）在 git-baselined workspace 上運作，以 git diff 判斷 dirty。
- Not found：constrained decoding、few-shot scaffolding、stuck/repetition detector（僅 `responses_retry.rs` stream retry + WS→HTTP fallback、`rollout_budget.rs#maybe_record_reminder` soft reminder）。

## 收斂訊號（對 looplane 的優先序含義）

1. **Cache 穩定紀律三方一致**：dsh-Go tool schema 凍結、Codex incremental-tools windows + base instructions 記錄一次、CowAgent runtime 只放日期 — looplane 對策：tool 定義排序/內容在 session 內凍結（MCP refresh 事件需注意）、runtime section 只放日期。
2. **Pre-call token 估算閘門**：Codex 每 step `context_window_token_status` — 直接補 B5 缺口（Low）。
3. **Wire 修復包**：open-model 的 stream(quirk) 修復是純防禦性、低成本高回報（Low）。
4. **Steer 語義分三檔**（dsh-Go SendMode / dsh-TUI placement / Codex turn 內 drain）— looplane 現有 queue 缺 mid-turn steer，屬 A8/A16 共同方向（Med）。
5. **Session log 為 truth、projection 可重建 + seq resync**：dsh-Go（seq+冪等合併+restore-as-new）與 dsh-TUI（log 為 truth、replay==live vocabulary）一致 — 對 looplane conversation server 的 resume 模型是現成藍圖（Med）。
6. **Stuck 偵測三方皆缺**（dsh-Go not found、Codex 無 detector、dsh-TUI 僅 CancelReceipt）— CowAgent loop-breaker 與 software-agent-sdk `stuck_detector.py` 才是來源，優先序不變。
