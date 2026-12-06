# Temporal 版 artifact worker

用 Temporal workflow 取代 `artifact_worker` 自己寫的輪詢迴圈。每個 artifact 對應一個 workflow，每個步驟是一個 activity。重試、退避、worker 掛掉後的接手，全部交給 Temporal 處理。下載失敗的 artifact 可以在 Temporal UI 按 **Reset** 重跑。

程式在 `artifact_temporal/`。它重用 `artifact_worker` 的下載邏輯（白名單、每一跳 redirect 重新檢查、大小上限）和 MinIO 上傳，**ingest-api 完全不用改**。

---

## 評估：這個架構適合嗎？

**適合，而且比原本的輪詢迴圈更穩定、更好管理。** 前提是公司已經有在維運 Temporal server。

| | 原本的 artifact-worker | Temporal 版 |
|---|---|---|
| 重試與退避 | 自己寫（`attempts`、`next_attempt_at`、jitter） | Temporal 的 RetryPolicy |
| worker 掛掉 | ES 樂觀鎖 + lease，過期後由別的 worker 認領 | activity heartbeat，30 秒沒回報就改派 |
| 看單一 artifact 的狀態 | 查 ES 的 registry | Temporal UI 可以看到每一步、每次嘗試的錯誤和耗時 |
| 失敗後重跑 | 手動把 registry 改回 `pending` | Temporal UI 按 Reset（改回 `pending` 也可以） |
| 同一個 artifact 不會同時下載兩次 | 樂觀鎖 | workflow ID 固定，Temporal 保證唯一 |
| 多一個依賴 | 無 | Temporal server |

### 為什麼不讓 ingest-api 直接建立 workflow

保留 `artifact-registry` 當作**收件匣（outbox）**，由 dispatcher 把 `pending` 的項目轉成 workflow：

```
ingest-api ──寫入──▶ artifact-registry（pending）            ← 和原本一模一樣
                          │
          dispatcher workflow 每幾秒撈一次 pending
                          ▼
           每個 artifact 建立一個 ArtifactDownloadWorkflow（ID = artifact-{agent}-{artifact_id}）
                          │
     mark_downloading → download_and_store → mark_done
                              └─ 永久性錯誤或重試用完 → mark_dead → workflow 以 Failed 結束
```

- **Temporal 停機時，收 log 不受影響。** ingest-api 照樣回 200，registry 裡的 `pending` 會累積，Temporal 恢復後 dispatcher 自動補上。如果改成 ingest-api 直接呼叫 Temporal，Temporal 一停機，對方送 log 就會失敗。
- **ES 的 registry 仍然是完整紀錄。** Temporal 的 workflow 歷史只保留 namespace retention 的天數（通常 3～30 天），registry 則跟 log 保留一樣久，Kibana 也能查。
- **Logstash 備案也能用。** Logstash 只會寫 registry，不會呼叫 Temporal。

### 穩定度的重點（範例已處理）

| 風險 | 處理方式 |
|---|---|
| 同一個 artifact 被建立兩次 workflow | workflow ID 固定（`artifact-{agent}-{artifact_id}`）。重複建立會拿到 `WorkflowAlreadyStartedError`，直接略過。 |
| dispatcher 建立 workflow 後、改 registry 前掛掉 | 下一輪會再建立一次，被上一條擋掉，只補上 registry 狀態。 |
| dispatcher 把已經完成的項目蓋回 `queued` | 用 `if_seq_no` 條件更新：workflow 已經先改過狀態，就不更新。 |
| 多個 worker pod 都想跑 dispatcher | dispatcher 也是固定 ID 的 workflow，全域只會有一個。 |
| dispatcher 被誤 Terminate | 每個 worker 每分鐘檢查一次，不在就重新建立。 |
| 下載到一半 pod 被砍 | 下載期間每 10 秒 heartbeat。超過 30 秒沒收到，Temporal 會讓別的 pod 重試。 |
| activity 被重複執行 | 每個 activity 都可以安全重跑：registry 寫入的內容固定，MinIO 的 object key 固定。 |
| 檔案太大塞進 Temporal | Temporal 只傳 metadata（artifact_id、MinIO key、大小）。檔案在同一個 activity 內完成下載和上傳，不經過 Temporal。 |
| **presigned URL 的簽章出現在 Temporal UI** | workflow 的輸入只有 `artifact_id`，URL 由 activity 自己從 registry 讀，所以不會寫進 Temporal 的 event history。（錯誤訊息裡如果帶到 URL，例如「不在白名單」，還是看得到。） |
| dispatcher 的 history 無限變長 | 每 200 輪，或 Temporal 建議時，就 continue-as-new。 |
| 4xx 一直重試 | 404、超過大小、不在白名單這類錯誤會設成 `non_retryable`，只試一次就標成 `dead`。 |

### 要注意的地方

- **兩種 worker 不要同時跑。** 啟用 Temporal 版時，原本的 artifact-worker 要設成 0 個。k8s component 和 compose 都已經處理。
- **workflow 程式碼有 bug 時，workflow 不會失敗，而是卡住一直重試。** 這是 Temporal 的設計：workflow task 失敗後會無限重試，等你修好程式再部署，它就會自己接著跑。這時 UI 上會顯示 workflow task failed。改 workflow 程式碼時，要注意 [determinism](https://docs.temporal.io/workflows#deterministic-constraints)：已經在跑的 workflow 會用新程式碼重播。這個範例的 workflow 很短（通常幾秒到幾分鐘），所以等舊的跑完再部署就好。
- **公司 Temporal 的設定**：需要一個 namespace（或共用一個）、task queue 名稱（預設 `artifact-download`），以及 TLS / mTLS 或 API key（如果有開）。
- **吞吐量**：每個 artifact 大約產生 20 個 history event，對 Temporal 來說很輕。每天幾十萬個 artifact 都沒問題，但要先跟維運 Temporal 的人確認 namespace 的 rate limit。

---

## 在 Temporal UI 操作

| 想做的事 | 做法 |
|---|---|
| 看某個 agent 所有的下載 | 搜尋 `WorkflowId STARTS_WITH "artifact-agenta-"` |
| 列出所有下載失敗的 | `WorkflowType="ArtifactDownloadWorkflow" AND ExecutionStatus="Failed"` |
| 看正在重試的 | 打開 Running 的 workflow，`download_and_store` 會顯示 attempt 次數和上一次的錯誤 |
| 看目前進行到哪一步 | workflow 頁面的 Queries → `step` |
| **重新下載失敗的** | 打開那個 Failed 的 workflow → **Reset** → 選第一個 Workflow Task → 填原因。會從頭再跑一次，registry 會從 `dead` 變回 `downloading`，再變成 `done`。 |
| 批次重跑 | 用 CLI：`temporal workflow reset --query 'ExecutionStatus="Failed" AND WorkflowType="ArtifactDownloadWorkflow"' --type FirstWorkflowTask --reason "..."` |
| 暫停全部下載 | 把 worker 縮成 0 個。Temporal 會保留所有工作，恢復後接著跑。 |

也可以不開 Temporal UI，直接把 registry 改回 `pending`（[operations.md](operations.md#重新下載失敗的-artifact) 的方法），dispatcher 會用同一個 workflow ID 再建立一次。

### registry 狀態

```
pending ──dispatcher──▶ queued ──▶ downloading ──▶ done
                                       └──────────▶ dead
```

- `workflow_id`：對應的 Temporal workflow，可以直接貼到 Temporal UI 搜尋。
- `attempts`、`last_error`：每次下載失敗都會更新，不開 Temporal UI 也查得到。

---

## 本機測試（docker compose）

```bash
docker compose -f docker-compose.yml -f docker-compose.temporal.yml up -d --build
```

```bash
./samples/send_logs.sh
```

打開 Temporal UI：http://localhost:8233

這會多啟動一個 Temporal dev server（含 UI），並把原本的 artifact-worker 設成 0 個。

### 驗證紀錄（docker compose，Temporal Server 1.32.2）

- ✅ 存在的檔案：`queued` → `downloading` → `done`，有上傳到 MinIO。workflow 狀態是 Completed。
- ✅ 不存在的檔案（404）：只試一次，registry 變成 `dead`，workflow 是 Failed，error type 為 `ArtifactDead`。
- ✅ 補上檔案後，對 Failed 的 workflow 做 Reset（FirstWorkflowTask）：重新下載，registry 變成 `done`，workflow 變成 Completed。
- ✅ 把 `done` 的項目改回 `pending`：dispatcher 用同一個 workflow ID 建立新的 run，又跑完一次。
- ✅ 單元測試（`tests/test_temporal.py`，Temporal time-skipping 測試環境）：成功、暫時性錯誤重試後成功、永久性錯誤不重試、重試用完標成 dead、dispatcher 的輪詢、清理與 continue-as-new，以及各 activity 的行為。

---

## 部署到 k8s

1. 修改 `k8s/optional/temporal-worker/temporal.env`：填公司 Temporal 的位址和 namespace。
2. 修改 `k8s/optional/temporal-worker/temporal-worker.yaml` 最後的 NetworkPolicy，把 Temporal frontend 的目的地改成實際的 namespace 或 IP。
3. Temporal 有開 TLS 時，建立 Secret `temporal-tls`（`ca.crt`、`tls.crt`、`tls.key`），並打開 `temporal.env` 裡的 TLS 設定。
4. 在 `k8s/app/kustomization.yaml` 打開：

   ```yaml
   components:
     - ../optional/temporal-worker
   ```

5. build image（`docker build -f artifact_temporal/Dockerfile .`）並修改 `kustomization.yaml` 的 image，然後部署：

   ```bash
   kubectl apply -k k8s/app
   ```

ES API key 和 MinIO 帳號與原本的 artifact-worker 共用（Secret `artifact-worker-secrets`），權限不用改。
es-setup 要重跑一次，registry 才會有 `workflow_id`、`queued_at` 這兩個欄位的 mapping（見 [operations.md](operations.md)「修改 ES 設定」）。

## 設定

除了下面這些，其他變數（白名單、MinIO、`DOWNLOAD_TIMEOUT_SECONDS`、`MAX_ARTIFACT_BYTES`、`WORKER_MAX_ATTEMPTS`、`WORKER_BACKOFF_*`、`ARTIFACT_RETENTION_DAYS`）都和原本的 artifact-worker 相同，見 [configuration.md](configuration.md)。

| 變數 | 預設 | 說明 |
|---|---|---|
| `TEMPORAL_ADDRESS` | `localhost:7233` | Temporal frontend 的 gRPC 位址 |
| `TEMPORAL_NAMESPACE` | `default` | |
| `TEMPORAL_TASK_QUEUE` | `artifact-download` | |
| `TEMPORAL_TLS` | `false` | 使用公開 CA 簽發的憑證時，設成 `true` 就夠了 |
| `TEMPORAL_TLS_CA` / `TEMPORAL_TLS_CERT` / `TEMPORAL_TLS_KEY` | — | 自簽 CA、mTLS 的檔案路徑 |
| `TEMPORAL_API_KEY` | — | 有開 API key 驗證時 |
| `TEMPORAL_START_DISPATCHER` | `true` | 啟動時確保 dispatcher workflow 在跑 |
| `WORKER_CONCURRENCY` | 8 | 每個 pod 同時執行的 activity 數 |
| `DISPATCH_BATCH_SIZE` | 100 | dispatcher 每輪最多建立幾個 workflow |
| `DISPATCH_INTERVAL_SECONDS` | 10 | 沒有積壓時多久檢查一次 `pending`，也就是開始下載前的最大延遲 |

`WORKER_MAX_ATTEMPTS`、`WORKER_BACKOFF_*`、`DOWNLOAD_TIMEOUT_SECONDS` 會在建立 workflow 時帶進去。修改後**只對之後建立的 workflow 生效**，已經在跑的照舊。
dispatcher 的設定（批次大小、間隔、重試策略）是在建立 dispatcher 時帶進去的，continue-as-new 也會沿用。改完設定、新的 worker 上線後，到 UI 上 Terminate `artifact-dispatcher`，worker 會在 1 分鐘內用新設定重新建立它。
（每個 worker 每分鐘都會檢查 dispatcher 還在不在，所以不小心 Terminate 掉也會自動恢復。）
