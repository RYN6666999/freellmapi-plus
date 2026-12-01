# llm-failover-proxy

輕量級 OpenAI 相容多層 Failover Proxy，專為 **OpenBot / OpenCode 等 Agent 客戶端串接免費 LLM API 池**而打磨。

遇到 `429` 限流、`402` 額度耗盡、`413` 請求過大、`401/403` 金鑰失效、`5xx`（含 `529` 過載）或首字超時（TTFB Timeout）時，會在同一個 HTTP 請求內無縫切換到下一個可用供應商，並對失敗節點分級冷卻。

---

## 核心特色

- **TTFB 首字超時切換**：預設 `6s` 未吐出首字即斷開切換，避免卡死在無回應的上游節點。
- **能力感知路由（Tools / Vision）**：
  - 請求帶 `tools` 時，自動過濾掉不支援 Tool Calling 的路線（`supports_tools: false`）。
  - 請求帶圖片或指定 `"model": "vision"` 時，自動路由到視覺模型（`supports_vision: true`）。
- **跨模型對話歷史清洗（解決 Agent 接力 `400` 痛點）**：
  - 自動剝除上一輪模型留下的 `reasoning_content` 與 `extra_content`，防止 Groq 等嚴格端點報 `400`。
  - 對純文字路線自動將 `[{"type": "text", ...}]` 陣列壓平成純字串，避免 `content must be a string`。
  - 支援 `max_tokens_cap`（例如 Groq 限制 `16384`），自動截斷過大的 `max_tokens` / `max_completion_tokens`。
- **完整錯誤碼 Failover 與分級冷卻**：
  - `401 / 402 / 403`：冷卻 `3600s`（1 小時）
  - `404 / 410`：冷卻 `600s`（10 分鐘）
  - `400 / 422`：冷卻 `300s`（5 分鐘，避免不相容端點反覆拖慢請求）
  - `413 / 429`：冷卻 `120s`（或依 `Retry-After`）
  - 所有 `500–599`（含 `529` Overloaded）與超時：立即切換並冷卻 `30s`

---

## 快速啟動

```bash
cp config.example.json config.json
# 填入你自己的各家 API Key（config.json 已在 .gitignore 中，不會進版控）
./start.sh
```

預設監聽 `http://127.0.0.1:8799`（OpenAI 相容 Base URL：`http://127.0.0.1:8799/v1`）。

### 常用端點

- `POST /v1/chat/completions`：支援 `stream: true/false`；可傳 `"model": "auto"`（自動走順位）或 `"model": "vision"`（強制走看圖路線）
- `GET /v1/models`：回傳 `auto`、`vision` 與各路線預設模型
- `GET /api/version`：相容客戶端版本探測（避免 404）
- `GET /health`：即時查看每條路線的 `cooling` 狀態、剩餘冷卻秒數、`ok_count`、`fail_count` 與 `last_error`
- `POST /admin/reload`：免重啟熱重載 `config.json`

### 回應標頭

每次成功回應都會附上：
- `X-Failover-Route`：實際處理這次請求的上游名稱
- `X-Failover-Attempts`：嘗試次數（`1` 代表首次命中，`>1` 代表觸發了無縫切換）

---

## OpenBot / OpenCode 實戰踩坑與 Debug 精華

把免費 API 池接進 OpenBot / OpenCode 跑多輪 Agent 與生圖工具時，最容易遇到以下 4 個坑，本專案已內建對應解法：

### 1. 同一對話生圖後，下一句就跳「該模型無法讀取對話中的檔案或圖片」
- **原因**：對話內已經透過工具生成圖片，客戶端下一輪會把圖片紀錄一併送給自訂模型；若該模型勾選了「接受圖片」但後端剛好切到純文字模型或遇到工具相容問題，就會整串中斷。
- **最佳實踐（雙模型分流）**：在客戶端自訂服務商底下設定兩個模型指向同一個 Proxy：
  - `auto`：在客戶端「接受（Accept）」設定中**取消勾選「圖片」** → 專心跑日常對話與重複生圖／改圖（無限次不卡關）。
  - `vision`：在客戶端「接受（Accept）」設定中**勾選「圖片」** → 需要上傳圖片提問時再切換使用，Proxy 會自動只派給 `supports_vision: true` 路線。

### 2. 長對話切到 Groq 突然回 `413 Request too large` 卻沒往下切
- **原因**：Groq 免費方案有嚴格的每分鐘輸入 Token 上限（ITPM），長對話會回 `HTTP 413`，若 Proxy 只攔截 `429` 就不會 Failover。
- **解法**：Proxy 已將 `413` 納入可切換狀態碼，遇到超過上限時立刻切往大上下文模型（如 NVIDIA NIM / OpenRouter），不把 `413` 吐回客戶端。

### 3. 客戶端卡在 `attempt 7` 轉圈圈、體感極慢
- **原因**：
  1. 上游回傳 `HTTP 529`（過載）卻沒被當成 `5xx` 重試，導致客戶端自己乾等重試。
  2. `400` 冷卻太短（原本 30 秒），導致不吃特定訊息格式的路線每隔 30 秒又被試一次、浪費好幾輪 RTT。
  3. 重型推理模型（如 550B）排在輕量 Flash 模型前面。
- **解法**：將所有 `500–599`（含 `529`）納入即時切換、把 `400/422` 冷卻拉長到 5 分鐘、將快模型（Flash 系列）排在最前面，並把 TTFB 超時壓到 `6s`。

### 4. 換路線接力後突發 `400: property 'reasoning_content' is unsupported`
- **原因**：部分推理模型（如 DeepSeek / NVIDIA）會在歷史訊息附上 `reasoning_content`，切到 Groq 等端點時會被拒絕。
- **解法**：Proxy 轉發前統一剝除歷史訊息中的 `reasoning_content` 與 `extra_content`。

---

## 實戰 API Key 申請避坑指南（省時間精華）

實測跑 OpenBot / OpenCode 這類高 Token、重 Tool Calling 的 Agent 時，**不需要把市面上所有免費 Key 都申請一輪**，很多申請了也跑不動：

### 真正值得申請（主力必備）
- **NVIDIA NIM（1 把 Key 通吃多模型）**：最推薦。同時支援長上下文、Tool Calling 與 VL 視覺模型（`glm-5.3-flash`、`minimax-m3.1-flash`、`nemotron-3-ultra`、`nemotron-3.5-super-vl`），是免費池中最穩的主力。
- **OpenRouter（`openrouter/free`）**：1 把 Key 即可聚合多條免費路線並支援 Tool Calling，適合做中後段備援。
- **Google Gemini（`gemini-3-flash`）**：看圖能力強，適合獨立接在 `vision` 路線；但若與其他廠牌模型混用同一段 Tool Calling 對話，容易因缺少 `thought_signature` 報 `400`。
- **Cerebras**：免費額度在線時極快，適合放最前面當高速前鋒；但高頻 Agent 容易快速耗盡額度觸發 `402`。

### 不用浪費時間申請（Agent 場景實測踩雷）
- **Cloudflare Workers AI**：對 OpenCode / OpenAI 多輪工具訊息格式相容性差，實測頻繁回 `400`（`Type mismatch`），不建議特別申請來接 Agent。
- **Groq（長對話 Agent 場景）**：免費層的每分鐘輸入上限（ITPM）偏低（例如 `7,000` tokens），Agent 隨便帶入系統提示與工具定義就破萬直接吃 `413`，只適合短問答。
- **Kilo Gateway / OVHcloud**：本身免 Key 即可當備援，不需要另外註冊申請（其中 OVHcloud 不支援 Tool Calling，僅能純文字墊底）。
- **其他已淘汰來源**：如零餘額直接 `402`、頻繁 `503` 或 15–20 秒超時的免費聚合站，不建議花時間申請。

