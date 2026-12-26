<div align="center">

# looplane

**AI agent 值得信賴的 Python-first 編碼代理。**

[![CI](https://github.com/lanefoundry/looplane/actions/workflows/python-ci.yml/badge.svg)](https://github.com/lanefoundry/looplane/actions/workflows/python-ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
![Status](https://img.shields.io/badge/status-early_preview-orange.svg)

[快速開始](#quick-start) · [日常使用](#daily-cli) · [雲端控制平面](#cloudflare-control-plane) · [文件](#documentation)

[English](README.md) · [繁體中文](README.zh-TW.md)

</div>

looplane 是給本機 repository 使用的 Python-first coding agent。它把模型能碰到的工具面縮小，所有修改都先進到固定 commit 的 disposable clone，留下可稽核的事件與 artifact，最後以實際 verification 結果作為是否完成的依據。

looplane 可當作互動式的日常 CLI 使用，同時保持有界、可稽核的無頭模式供 CI 與未來的 Cloudflare 執行使用。它有兩條並行的執行路徑：本專案自己實現的原生 harness，擁有 loop、approval、sessions、tools、verification 與 model API adapters；以及明確選定的外部 coding CLI runtime（Claude Code、Codex CLI、OpenCode、Pi、OMP、OpenClaw、Hermes Agent），它們各自擁有 agent loop，但共享 looplane 的對話 UI、workspace safety、patch audit 與 verification boundary。兩條路徑從不互相偽裝。

> [!IMPORTANT]
> looplane 目前是早期預覽版（`0.1.0`），工具契約與部署行為仍可能調整。目標中的 OSS V1 Stable Release 是 operator-hosted open-source product。looplane 不是 CAPTCHA solver，也不保證繞過所有反爬機制。

專案提供 provider-neutral 的 `ModelProvider` 契約，包含規範化的訊息、工具呼叫、能力、使用量與分類錯誤。它支援 OpenAI-compatible APIs、Ollama、Anthropic、Gemini、Cloudflare Workers AI，以及明確標成 experimental 的 app-owned ChatGPT/Codex OAuth。外部 runtime 是明確 opt-in 的本機 delegation——它們擁有自己的登入與 agent loop，但 looplane 仍提供對話 UI、disposable clone、patch audit 與 final checks。

## What Works Today / 目前能力

- 全螢幕 `looplane` TUI，支援 runtime/model 選擇、inline slash commands、approval、streaming tool activity、transcript scrollback、`/new`、`/resume`、`/history`、`/usage`、`/context` 與 cooperative stop。
- Headless `looplane exec` / `looplane -p` 支援 path allowlists、精確 check commands、deterministic run bundles，以及 `looplane resume` 驗證 non-terminal runs。
- Provider-neutral 原生 loop，支援 OpenAI-compatible APIs、Ollama、Anthropic、Gemini、Cloudflare Workers AI，以及明確標成 experimental 的 app-owned ChatGPT/Codex OAuth。
- 首次運行的 provider 設定、本地 Ollama 發現、provider credential 儲存、即時 credential 驗證，以及支援動態模型列表。
- 外部 runtime adapters 支援官方 Claude Code、官方 Codex CLI、OpenCode、Pi、OMP、OpenClaw、Hermes Agent，都在 disposable clones 內運行。
- 儲存庫本地的 `.looplane/skills/*.md`、opt-in blocking hooks、plugin manifests、IDE/LSP snapshots，以及 `editors/vscode` 下的 VS Code bridge 雛形。
- 原生 MCP client 支援 looplane 擁有的 OAuth grants 與 MCP tools/resources 的 approval 分類。
  - `looplane mcp import [name...|--all]`（TUI：`/mcp import`）匯入在 Codex、Claude Code、OpenCode 已設定的 server；`looplane mcp add`／`/mcp add <name> <url>` 新增。兩者都會順便加入允許清單。
  - `env` 與 `headers` 支援 `${VAR}`、`${VAR:-default}`（`command`、`args`、`url` 不展開）；變數未設定時該 server 直接失敗，不會送出空值。
  - MCP 審批可選「Always allow <tool>」「Always allow every <server> tool」，存成 `mcp__server__tool`／`mcp__server` allow rule。宣告 `readOnlyHint` 的工具直接執行。
  - Server 設定可加 `startupTimeoutSec`（預設 10）、`toolTimeoutSec`（預設 30）、`includeTools`/`excludeTools`（glob；exclude 優先）、`required`（啟動失敗即讓整輪失敗，不略過）、`transport`（`auto`｜`http`｜`sse`）。
  - 某個 server 啟動失敗會被隔離：run 繼續，TUI 會顯示失敗訊息，並以退避方式自動重試。`/mcp reconnect [name]` 立即重試。`looplane mcp list` 會顯示 transport、篩選與逾時。
  - 舊版 SSE server：`transport: "auto"` 先用 Streamable HTTP，只有 server 回 400/404/405 拒絕時才退回 SSE；退回後這條連線都用 SSE。
- 程式化 subagent 派遣與原生有界 `dispatch_subagents` fan-out，適用於 general 與 coder 子工作空間。
- 跨 session memory，提供 `save_memory` 與 `recall_memory` 工具、自動從對話萃取 memory，並透過 `agent/context.py` 組裝進 prompt。
- 對話持久化、WebSocket attach（含多 tab 獨立 session、共享唯讀 workspace context、斷線 resume）、deterministic replay/fork helpers、SDK facade、session usage summaries、cost estimates 與 OpenTelemetry GenAI export。
- `cloudflare/` 下的 Cloudflare Worker/Sandbox 控制平面，支援非同步、text-source-map 遠端執行，提供 durable status、event、approval、cancel 與 artifact routes。

中文摘要：

- `looplane` 會開全螢幕 TUI，支援 runtime/model 選擇、slash commands、approval、tool stream、scrollback、resume/history、usage/context 與可控停止。
- `looplane exec` 和 `looplane -p` 可做 headless run，保留 path allowlist、精準 check command、run bundle 與可恢復的 non-terminal session。
- 原生 loop 支援 OpenAI-compatible、Ollama、Anthropic、Gemini、Cloudflare Workers AI，以及明確標成 experimental 的 app-owned ChatGPT/Codex OAuth。
- 外部 runtime 可接 Claude Code、Codex CLI、OpenCode、Pi、OMP；它們只改 disposable clone，looplane 仍負責 patch audit 和 final checks。
- 目前也有 repository-local skills/hooks/plugins、IDE/LSP snapshot、VS Code bridge、MCP client、subagents、conversation persistence（含多 tab 獨立 session、共享唯讀 workspace context、斷線 resume）、SDK、usage/cost、OTel export，以及 `cloudflare/` remote control plane。

## Quick start

需求：Python 3.11+、uv 與 Git。

```bash
uv sync --extra dev
uv run pytest
uv run ruff check .
```

安裝或更新可編輯的每日指令：

```bash
scripts/install-dev-cli
looplane --help
```

可編輯指令會立即讀取來源變更，但獨立的工具環境不會在依賴項變更時自動更新。變更 `pyproject.toml` 或 `uv.lock` 後請重新跑 `scripts/install-dev-cli`。

沒有 `requirements.txt`；依賴項聲明在 `pyproject.toml` 並鎖定在 `uv.lock`。

開發環境使用 `uv`。`.venv/` 由 `uv` 管理；如果改了 `pyproject.toml` 或 `uv.lock`，重新跑 `scripts/install-dev-cli`，讓全域 `looplane` 指令同步到目前 lock 檔。

## Daily CLI / 日常使用

```bash
# 在目前 Git repository 開啟全螢幕對話。
looplane

# 從命令列提問或執行任務。
looplane "Explain the failing test."
looplane "Fix the failing test without changing its intent." --check "pytest -q"
looplane -C /path/to/repo "Explain and fix the failure."

# 非互動模式，輸出 JSON。
looplane -p "Summarize this repository."

# Headless coding run，明確指定驗證命令。
looplane exec "Fix the bounded bug and keep existing behavior." \
  -C /absolute/path/to/repo \
  --allowed-path "src/**" \
  --allowed-path "tests/**" \
  --check "pytest -q" \
  --tool-calling \
  --unsafe-local-exec

# 給受限 terminal 或 SSH troubleshooting 使用的 plain mode。
looplane --plain
```

`looplane [PROMPT]` 是互動式的。`looplane -p [PROMPT]` 和 `looplane exec [PROMPT]` 是非互動模式。`looplane run`、`--task`、`--repo` 仍保留作相容 alias。`-p` 現在是 `--print`，provider 請用 `--provider` 或 `looplane config` 設定。

`looplane [PROMPT]` 走互動式流程；`looplane -p [PROMPT]` 和 `looplane exec [PROMPT]` 是非互動模式。`looplane run`、`--task`、`--repo` 仍保留作相容 alias。`-p` 現在是 `--print`，provider 請用 `--provider` 或 `looplane config` 設定。

常用指令：

```bash
looplane config --interactive
looplane sessions
looplane resume last
looplane export-otel <run-id> -o run.otel.json
looplane gateway --provider ollama --model qwen3:4b --port 8788
looplane conversation-server --help
looplane policy --help
```

## 對話服務

`looplane conversation-server` 透過 WebSocket attach 協議對外提供原生對話 runtime。多個 tab 或 client 可以同時連線，各自取得獨立的 session（隔離的 controller、history、workspace）。

```bash
# 在目前 repository 啟動 server。
looplane conversation-server

# 指定 runtime、model 與 port。
looplane conversation-server --runtime codex-cli --model auto --port 8788
```

Client 透過 WebSocket 連到 `/v1/conversation/attach`，可在 query string 帶 `conversation_id` 指定 session：

```
ws://localhost:8788/v1/conversation/attach?conversation_id=my-tab-1
```

- **沒帶 `conversation_id`** — server 自動產生。
- **新的 `conversation_id`** — 建立全新 session。
- **已存在的 `conversation_id`（已斷線）** — resume，對話歷史完整保留。
- **已存在的 `conversation_id`（仍在線）** — 拒絕第二條連線（code 1008）。

連線成功後 server 會先推一個 `session_context` 訊息，包含共享的 repo 快照：

```json
{
  "type": "session_context",
  "conversation_id": "my-tab-1",
  "resumed": false,
  "base_sha": "a1b2c3...",
  "source_was_dirty": true,
  "context_version": "sha256...",
  "source_snapshot_warning": "The source repository had uncommitted changes..."
}
```

斷線後 session 保留 5 分鐘（idle timeout），超時後才清除。每個 session 在自己的 disposable workspace clone 裡運作；共享 context（HEAD commit、dirty 狀態）是唯讀的，server 啟動時算一次。

### SDK 用法

```python
from looplane.sdk import ConversationWebSocketApp, SharedWorkspaceContext

# 多 session 模式：每個 conversation_id 各自取得獨立 session。
shared_ctx = await SharedWorkspaceContext.create(repo_path)
app = ConversationWebSocketApp(
    session_factory=my_session_factory,
    shared_context=shared_ctx,
)

# 單一 session 模式（向後相容）。
app = ConversationWebSocketApp(my_session)
```

## Runtime And Provider Setup / Runtime 與 Provider 設定

設定非 secret 預設值：

```bash
looplane config --provider ollama --model qwen3:4b
looplane config --provider openai-compatible --model your-model \
  --api-url https://gateway.example/v1
```

儲存 looplane 擁有的 API credentials：

```bash
looplane auth set-key openai-compatible
looplane auth set-key anthropic
looplane auth set-key gemini
looplane auth set-key workers-ai
looplane auth list
looplane auth list --verify
```

支援的原生 providers：

| Provider | CLI value | Credential source |
| --- | --- | --- |
| OpenAI or compatible endpoint | `openai-compatible` | `OPENAI_API_KEY`、儲存的金鑰、選用的 `OPENAI_BASE_URL` |
| Ollama | `ollama` | 本機 loopback 不需要金鑰；遠端 HTTPS 可使用 `OLLAMA_API_KEY` |
| Anthropic | `anthropic` | `ANTHROPIC_API_KEY` 或儲存的金鑰 |
| Gemini | `gemini` | `GEMINI_API_KEY`、`GOOGLE_API_KEY` 或儲存的金鑰 |
| Cloudflare Workers AI | `workers-ai` | 帳戶 ID 和 API token |
| ChatGPT/Codex 訂閱 | `openai-codex` | 透過 `looplane auth login-codex` 的 app-owned OAuth |

ChatGPT/Codex 訂閱路徑是明確且實驗性的：

Provider/model/API URL 等非 secret 設定存在 looplane config；API key 和 OAuth grant 則由 looplane 自己的 auth store 或環境變數提供。ChatGPT/Codex subscription 路徑是 explicit experimental 功能，和官方 Codex CLI runtime 不是同一條路。

```bash
looplane auth login-codex
looplane auth status-codex
looplane --provider openai-codex --model <supported-codex-model> \
  --experimental-subscription
```

looplane 會為該路徑建立自己的 credential。它不會讀取 `~/.codex`、Claude Code、Pi、OpenCode、OMP 或其他 CLI 的 credential 檔案。

### 單輪效能

在任務中或結束後輸入 `/perf` 查看當下統計。原生執行器顯示首次收到非空白串流文字的等待時間、
有排隊時的等待秒數，以及工具執行時間（並行重疊部分只計一次）。有效速率以回報的輸出 token
（含推理）除以已完成請求的總時間，包含排隊、處理輸入及重試。破折號代表缺少資料或未回報快取命中。
每輪重新計算，累計用量請用 `/usage`。

### 工具模式

在原生代理輸入 `/tools-mode` 開啟選單，或直接輸入下列指令。設定從下一輪生效，切換供應商或退出後重設。

- `/tools-mode fast` 先載入常用開發工具。Muse 使用 low 推理。
- `/tools-mode balanced` 依照本輪需求，用本機規則預載記憶、網頁、子代理、GitHub 或明確點名的工具。
- `/tools-mode full` 載入全部可用工具。

Muse 和 Qwen4 預設 Balanced，其他供應商預設 Full。Fast 和 Balanced 可用 `tool_search` 每次補查最多五項工具，可能多花一輪推論並使快取失效。查找不會增加執行權限。歷史壓縮後可能需要重新查找。

可在啟動前設定 `LOOPLANE_TOOL_MODE` 為 `fast`、`balanced` 或 `full`。未指定模式時，舊設定 `LOOPLANE_TOOL_SEARCH=1` 對應 Fast，`0` 對應 Full。

### 在 Apple Silicon 使用 Qwen4

安裝支援 Qwen4 和 Metal 的 `llama-server`，再把兩個
[UD-IQ4_XS GGUF 分片](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/tree/main/UD-IQ4_XS)
放進 `~/.looplane/models/qwen4/`，或將 `LOOPLANE_QWEN4_MODEL` 設為第一個分片的絕對路徑。
重新開啟 Looplane，在原生代理輸入 `/model qwen4`，無須 API 金鑰或 Ollama。
第一次請求會啟動 `127.0.0.1:11442`，使用 16,384 token 上下文、單一推論槽與 120 秒閒置休眠。
用 `/thinking` 選擇 `off`（預設）、`low`、`high` 或 `xhigh`。
本機思考力度依模型分別儲存，重啟後仍有效。用 `/thinking default` 還原預設，`/status` 查看實際檔位。
設定 `LOOPLANE_QWEN4_PREFETCH=0` 可停用預讀明確要求讀取的檔案。請避免同時載入兩個大型模型。可用 `/perf` 查看耗時，目前沒有串流預覽。

### 在 Apple Silicon 使用 Muse Glimmer 1.5

本機須已在 `~/muse-glimmer-test/meta/` 安裝可信任的 `serve.sh` 與
`metal-int4-text/model.pte`。啟動腳本須接受 `PORT=11441` 和 `--context 16384`，
並在本機回環位址提供 `glimmer_1_5`。開啟 `looplane`，用 `/provider` 或 Ctrl+L
選 Muse，第一個任務會在需要時自動啟動 Metal 服務，無須 API 金鑰。推理預設為 `low`，
可用 `/thinking medium` 或 `/thinking high` 調整推理強度。Fast 暫時使用 `low`，保留你原先的選擇。

關閉 Looplane 後仍可重用模型，預設閒置五分鐘後釋放。啟動前可用
`LOOPLANE_MUSE_KEEP_ALIVE` 指定閒置秒數（1–86400），設為 0 則在結束
Looplane 時關閉這次啟動的服務。已在執行的服務沿用原本的設定。

macOS 記憶體壓力達警告或危急時，Looplane 會將自管服務的閒置上限縮短為 60 或 15 秒，
並在啟動時透過 `--prefix-cache-entries` 將快取快照數量限制為 4 或 2。
正在推論時不會因閒置而回收，外部服務維持原設定。

若只想討論，請以 `不用工具：` 或 `No tools:` 開頭。這一輪 Muse 不會呼叫工具，
終端會逐段顯示公開回覆。一般開發任務帶有工具定義，本機服務可能等到回合結束才傳回文字。
編輯完成後，Muse 可直接交給 Looplane 依照原有權限執行指定驗證。

記憶體壓力正常時，以 Muse 開啟互動介面或切換到 Muse 可在背景啟動 Metal，不送測試提示。
設定 `LOOPLANE_MUSE_WARMUP=0` 可停用。同一使用者的 Looplane 工作階段會逐次排隊使用 Muse，
等待時可以取消，順序不保證先到先執行。

Fast 和 Balanced 會對獨立問候及可辨識的概念題自動省略工具，Full 則保留工具。
明確要求如「讀取 seats.js 和 seats.test.js，修正 seats.js」時，可在推論前依原有權限預讀
最多三個小檔案，單檔上限 2 KiB，原始檔案總預算 4 KiB。設定 `LOOPLANE_MUSE_PREFETCH=0` 可停用。

## External Coding Runtimes / 外部 Coding Runtime

外部 runtime 是明確 opt-in 的本機 delegation。子 CLI 只編輯 disposable clone；looplane 獨立審計 path-bounded patch 並執行宣告的 final verification。

```bash
looplane backend codex-cli \
  --repo /path/to/trusted/repo \
  --task "Fix the failing test." \
  --allowed-path "src/**" \
  --check "pytest -q" \
  --experimental-subscription \
  --allow-external-modify \
  --unsafe-local-exec

looplane backend claude-code \
  --repo /path/to/trusted/repo \
  --task "Fix the failing test." \
  --allowed-path "src/**" \
  --check "pytest -q" \
  --experimental-subscription \
  --allow-external-modify \
  --unsafe-local-exec

looplane backend opencode \
  --repo /path/to/trusted/repo \
  --task "Fix the failing test." \
  --allowed-path "src/**" \
  --check "pytest -q" \
  --model "ollama/gemma4" \
  --allow-external-modify \
  --unsafe-local-exec
```

外部 runtime 支援是為可信任的本地儲存庫設計的。它不是 hostile-code sandbox。Codex CLI 增加自己的 `workspace-write` sandbox；Claude Code 路徑限制啟用的文件工具，但官方子 CLI 仍使用自己的本地認證環境。

外部 runtime 是明確 opt-in 的本機 delegation。Claude Code、Codex CLI、OpenCode、Pi、OMP 各自擁有登入與 agent loop；looplane 只交給它們 disposable clone，並在結束後重新檢查 path-bounded patch 與 verification。這是 trusted local repo 的工作流，不是 hostile-code sandbox。

## Safety Boundary / 安全邊界

looplane 的預設本地邊界是 disposable Git workspace 加上 Python policy checks：

- 原始 worktrees 不會直接被編輯；
- 變更的文件必須符合 allowed path 策略；
- 修改與執行在互動模式下需要 approval；
- verification 命令是 exact argv，不是 shell string；
- run bundles 包含 request、events、checkpoint、session、verification、patch、test log、result 與 workspace artifacts；
- provider credentials 留在 coordinator process 中，不會轉交給 repository checks。

`--unsafe-local-exec` 允許在 host 上執行可信任 repository 的檢查。如果有可用的 `--sandbox-checks`，可提供額外的 verification-command 隔離。在 macOS 上使用平台 sandbox wrapper；在 Linux 上，`sandbox_backend` 可選擇 `auto`、`bubblewrap` 或 `landlock`。

本機預設安全邊界是 disposable Git workspace 加上 Python policy checks。互動模式下修改與執行需要 approval；verification command 是 exact argv，不是 shell string；provider credential 留在 coordinator process，不會轉交給 repository checks。`--unsafe-local-exec` 表示你同意在 host 上跑 trusted repo 的檢查。

使用者明確要求 push 時，本機原生 runtime 可透過 `publish_changes` 發布，沿用 EXECUTE approval policy。工具只接受分支與已設定的 remote 名稱（預設 `origin`），從來源 repository 解析推送目標，再將稽核過的 patch 套用到另一個臨時 checkout、建立 commit、重跑全部宣告的檢查，通過後才推送指定 commit 與分支，不使用 force push。副本的 detached HEAD 與沒有 remote 是正常隔離狀態；來源工作區與本機分支維持原狀。只有 host Git 發布程序使用主機認證，repository checks 使用清理過的環境。缺少 remote、檢查失敗與推送失敗會分別回報；push 成功也不代表遠端 CI 或部署完成。遠端 Cloudflare 執行、子代理與外部 CLI runtime 不提供這個工具。

一般啟動 `looplane`，使用本機原生 runtime 後就能要求推送到指定分支，不需要額外旗標。發布檢查沿用 session 的 sandbox profile、backend 與 read roots；sandbox 無法執行時會停止發布，不會改成無 sandbox 重試。只有最後使用認證的 Git 操作在 host 執行。宣告的檢查必須能在乾淨 checkout 執行，包含所需的依賴安裝步驟。

`--edit-real-repo`（只影響 native `looplane-agent` runtime）是明確的 opt-in：關掉 disposable clone，讓 agent 直接改這個 repo 的真實 working tree，改完立刻反映在 `git status`/`git diff`，不用再手動 `git apply` run 結束後的 `changes.patch`。每次檔案變更前仍會顯示 diff 給你核准；repo 原本就有的未提交變更會被排除在回報的 patch 之外、也不會被 allowed-path policy 卡住，並會在丟給 model 的 context 裡加一段警告。`--edit-real-repo` 跟 `--dangerous` 疊加使用時，需要額外一次獨立的互動確認（或設定 `LOOPLANE_ACCEPT_DANGEROUS_MODE=1`）。外部 runtime（Claude Code、Codex CLI、OpenCode、Pi、OMP）與 Cloudflare 遠端 sandbox 不受這個 flag 影響，仍維持上述 disposable clone／patch audit 邊界。

`--dangerous` 自動核准 read、modify 與 execute 等級的工具呼叫（改檔、shell 指令、MCP 工具），不再逐一詢問——等同 Claude Code 的 `--dangerously-skip-permissions`。首次使用需要互動確認對話框，接受後記錄到 `~/.local/state/looplane/dangerous-mode-accepted-v2`，之後不再詢問。非互動環境可設定 `LOOPLANE_ACCEPT_DANGEROUS_MODE=1` 跳過對話框。`--dangerous` 下仍然生效的防護：

- **Deny rules 是權威層。** `--deny-tool` 規則（如 `--deny-tool 'shell(rm *)'`）、critical command floor（`rm -rf /`、`curl … | sh` 等）與 timeout-deny 的可疑指令在 auto-approve 分支之前被評估，無法被覆蓋。
- **推送到遠端仍需核准。** `publish_changes` 會寫到 disposable workspace 之外，一律詢問。
- **保護路徑仍需核准。** 透過改檔工具或 shell 指令寫入 `.git/`、`.looplane/`、`.claude/`、`.codex/`、`.vscode/`、`.mcp.json`、shell 啟動檔（`.bashrc`、`.zshrc` 等）、`.gitconfig`、`.envrc` 等位置時一律詢問，即使有 allow rule 也一樣。這是盡力而為的文字檢查，不是 sandbox。
- **Root/sudo 直接拒絕。** 以 root 身份執行 `--dangerous` 會直接退出，除非在 sandbox 內（`LOOPLANE_SANDBOX=1`）。

與 `--dangerous` 無關：只由已知唯讀程式（`ls`、`cat`、`head`、`rg`、`git status/log/diff` 等）組成的 shell 指令，即使用 `;`、`&&`、`|` 串接也不會詢問。

```bash
# 自動核准改檔與 shell 指令
looplane chat --dangerous "重構 auth 模組"

# 搭配直接編輯 repo（需額外一次確認）
looplane chat --dangerous --edit-real-repo "修復失敗的測試"

# 非互動 / CI
LOOPLANE_ACCEPT_DANGEROUS_MODE=1 looplane chat --dangerous -p "更新依賴"
```

## Cloudflare Control Plane / Cloudflare 控制平面

`cloudflare/` 在 Worker 和 Cloudflare Sandbox 背後封裝 Python runtime。Worker 擁有 HTTP auth 與 provider credentials，階段化一個有界的純文字原始碼樹，開始一個非同步 run，暴露 durable status 與 events，處理 approvals/cancel，並提供有界 artifacts。

它不接受 Git URLs、archives、shell strings、provider credentials、consumer subscription tokens、自訂的 caller-selected upstreams 或任意 model IDs。有關精確的 API 與證據邊界，請見 [cloudflare/README.md](cloudflare/README.md) 與 [docs/stages/m6-cloudflare-sandbox-service.md](docs/stages/m6-cloudflare-sandbox-service.md)。

`cloudflare/` 是遠端 Worker/Sandbox control plane。Worker 負責 HTTP auth 與 provider credential，Sandbox 收到的是 bounded text-source-map 和 run-scoped capability。它不接受 Git URL、archive、shell string、caller provider credential、subscription token、任意 upstream 或任意 model ID。

### Hosted provider 快速設定

Hosted control plane 使用 operator-managed profiles。使用者呼叫 run 時只能選 `modelProfile`，不能指定 endpoint、API key 或任意 model。管理者則可以用一份 manifest 和一份 secrets 檔，一次設定全部 providers，不必逐筆回答問題或執行多次 `wrangler secret put`。

先安裝 Cloudflare 子專案依賴；建置 Sandbox image 時也需要可用的 Docker runtime，正式套用前則要先完成 Wrangler authentication：

```bash
npm --prefix cloudflare ci
(cd cloudflare && npx wrangler whoami)
cp cloudflare/providers.example.json cloudflare/providers.json
```

`cloudflare/providers.json` 是可追蹤的非機密設定。已知 provider 只需填 `provider` 和 `model`：

```json
{
  "default": "openrouter-primary",
  "profiles": {
    "openrouter-primary": {
      "provider": "openrouter",
      "model": "your-openrouter-model-id"
    },
    "groq-fast": {
      "provider": "groq",
      "model": "your-groq-model-id"
    }
  }
}
```

把所有 keys 集中放進已由 `.gitignore` 排除的 `cloudflare/.env.cloudflare`：

```dotenv
# 新 Worker 第一次設定時一併提供；既有部署可以省略這兩項。
CONTROL_PLANE_TOKEN=replace-with-at-least-16-bytes
RUN_TOKEN_SECRET=replace-with-at-least-32-bytes

OPENROUTER_API_KEY=replace-me
GROQ_API_KEY=replace-me
```

限制檔案權限後，先 dry-run，再用相同 manifest 一次套用：

```bash
chmod 600 cloudflare/.env.cloudflare
uv run looplane cloudflare providers apply cloudflare/providers.json \
  --secrets-env cloudflare/.env.cloudflare \
  --dry-run
uv run looplane cloudflare providers apply cloudflare/providers.json \
  --secrets-env cloudflare/.env.cloudflare
```

`apply` 會先完整驗證 manifest 與所有必要 keys，再透過 stdin 執行一次 `wrangler secret bulk`，接著建置 runtime 並部署 profile catalog。Secret 不會寫進 manifest、process arguments 或暫存檔。缺少多個 keys 時會一次列出全部缺項，而且不會先做部分遠端修改。`--dry-run` 仍會讀取並檢查 manifest 中所有 provider keys，但不會把它們送到 Cloudflare。

內建快速格式支援 `openrouter`、`deepseek`、`groq`、`moonshotai`、`zai`、`xai`、`nvidia-nim`、`opencode-zen`、`ollama-cloud`；endpoint 與 Worker binding 會由 looplane 固定推導。自訂 OpenAI-compatible endpoint 必須提供完整 routing 欄位，並明確加上 `--allow-custom-endpoint`。Hosted phase 1 僅支援 OpenAI-compatible Chat Completions；Anthropic Messages、Gemini native API 和 Responses API 仍需要個別 protocol adapter。

| `provider` | dotenv key |
| --- | --- |
| `openrouter` | `OPENROUTER_API_KEY` |
| `deepseek` | `DEEPSEEK_API_KEY` |
| `groq` | `GROQ_API_KEY` |
| `moonshotai` | `MOONSHOT_API_KEY` |
| `zai` | `ZAI_API_KEY` |
| `xai` | `XAI_API_KEY` |
| `nvidia-nim` | `NVIDIA_API_KEY` |
| `opencode-zen` | `OPENCODE_ZEN_API_KEY` |
| `ollama-cloud` | `OLLAMA_CLOUD_API_KEY` |

部署後先呼叫 authenticated `GET /v1/model-profiles`，確認選用的 profile 顯示 `ready: true`。這只代表 secret binding 非空；仍需再送一個實際 `/v1/runs` smoke run，才能確認 API key、model ID 與 provider endpoint 確實可用。

完整 API、named Wrangler environment 與安全邊界見 [cloudflare/README.md](cloudflare/README.md)。

## Development Checks / 開發檢查

一般檢查：

```bash
uv run pytest
uv run ruff check .
git diff --check
```

離線 loop 證明：

```bash
uv run python scripts/demo_fixture.py
```

可重複的真 provider 評估：

```bash
eval_root=$(mktemp -d /tmp/looplane-live-eval.XXXXXX)
uv run python scripts/eval_live_provider.py \
  --provider ollama \
  --model qwen3:4b \
  --output-dir "$eval_root/ollama-qwen3-4b"
```

TUI 佈局變更需要專注的幾何測試與渲染檢視圖像：

```bash
uv run pytest tests/test_tui.py -q
uv run python scripts/render_tui_screenshot.py --width 120 --height 36 --name wide
uv run python scripts/render_tui_screenshot.py --width 60 --height 22 --name narrow
uv run python scripts/render_tui_screenshot.py --state thinking --name loading
```

在將 TUI 變更視為完成之前，請審查生成的 `.artifacts/tui/*.png` 圖像。

TUI 改動除了測試，也要產生寬版、窄版與 loading 狀態截圖，實際看過 `.artifacts/tui/*.png` 後才算完成。

## Documentation Map / 文件地圖

- [docs/progress.md](docs/progress.md)：里程碑狀態、acceptance criteria 與專案邊界。
- [docs/stages](docs/stages/README.md)：可重複的里程碑記錄與驗證證據。
- [docs/sdk.md](docs/sdk.md)：SDK facade、WebSocket attach、replay/fork API、role lanes 與 policy boundaries。
- [docs/session-format.md](docs/session-format.md)：run events、session schema 與使用量指標。
- [docs/startup-performance-playbook.md](docs/startup-performance-playbook.md)：啟動預算與 lazy-import 指引。
- [docs/agent-diff-report.md](docs/agent-diff-report.md)：對參考 coding-agent 架構的目前能力差距/backlog。

`docs/agent-diff-report.md` 中的 backlog 項目不是實作證據。在宣稱某個能力已完成之前，請先檢查實際程式路徑、測試結果，以及目前 stage/progress record。

`docs/agent-diff-report.md` 是 backlog，不是完成證據。要宣稱某個能力已完成，請先檢查實際程式路徑、測試結果，以及目前 stage/progress record。

## Documentation / 文件

- [Cloudflare 部署](cloudflare/README.md)

## Contributing and support

一般 bug 與功能提案請使用 [GitHub Issues](https://github.com/lanefoundry/looplane/issues)。

## 授權

looplane 使用 [Apache License 2.0](LICENSE) 授權。
