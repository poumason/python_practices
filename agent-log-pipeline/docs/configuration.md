# 設定（環境變數）

所有設定都來自環境變數。在 k8s 中的來源如下：

| 來源 | 內容 | 修改後 |
|---|---|---|
| `k8s/app/config.env` → ConfigMap `agent-log-config` | ES / MinIO 位址、保留天數、replica | `kubectl apply -k k8s/app`，Deployment 會自動滾動更新（es-setup 要另外重跑） |
| `k8s/app/allowlist.env` → ConfigMap `artifact-allowlist` | `ARTIFACT_URL_ALLOWLIST` | `kubectl apply -k k8s/app`，會自動滾動更新 |
| Secret（由 `bootstrap-secrets.sh` 建立） | API key、`AGENT_TOKENS`、MinIO 帳密 | 需要手動 `kubectl rollout restart` |
| Deployment 的 `env` | 各服務的調校參數 | `kubectl apply -k k8s/app` |

---

## 來源網址白名單：`ARTIFACT_URL_ALLOWLIST`

ingest-api、artifact-worker、Logstash 備案都讀這個值，**三者共用同一個 ConfigMap**。

格式：逗號或換行分隔。

| 寫法 | 意思 |
|---|---|
| `minio.storage.svc` | 這個主機，任何 port |
| `minio.storage.svc:9000` | 這個主機的指定 port |
| `*.files.internal` | 所有子網域（不含 `files.internal` 本身） |
| `https://fs.internal/agents/` | scheme、主機、port 都要一致，而且路徑在 `/agents/` 底下 |

- 清單是空的 → **全部拒絕**。
- 格式寫錯時，**服務啟動就直接失敗**，不會帶著錯誤設定上線。
- 白名單外的 ref 怎麼處理，由 `ON_DISALLOWED_REF` 決定：
  - `mark`（預設）：log 照存，被擋的 URL 寫入 `artifact_rejected_refs` 欄位，也會出現在 response 的 `rejected_refs`。
  - `reject`：整個請求回 422。

---

## 共用

| 變數 | 預設 | 說明 |
|---|---|---|
| `ES_URL` | `http://localhost:9200` | |
| `ES_API_KEY` | — | encoded 格式的 API key。每個服務用不同的 key |
| `ES_USERNAME` / `ES_PASSWORD` | — | 不用 API key 時改用 basic auth |
| `ES_CA_CERT` | — | CA 憑證路徑（ECK 預設是自簽憑證） |
| `ES_VERIFY_CERTS` | `true` | |
| `ES_REQUEST_TIMEOUT` | 30 | 秒 |
| `LOG_INDEX_PREFIX` | `log-` | |
| `ARTIFACT_REGISTRY_INDEX` | `artifact-registry` | |

## ingest-api

| 變數 | 預設 | 說明 |
|---|---|---|
| `AGENT_TOKENS` | `{}` | `{"agenta": "token", "agentb": ["新 token", "舊 token"]}`。token 至少 16 字元；agent 名稱只能用 `[a-z0-9_.]` |
| `ON_DISALLOWED_REF` | `mark` | `mark` / `reject` |
| `REF_FIELD` | `ref` | 放 artifact URL 的欄位名稱 |
| `MAX_BODY_BYTES` | 5MB | |
| `MAX_DOCS_PER_REQUEST` | 1000 | |
| `MAX_INFLIGHT_REQUESTS` | 64 | 每個 pod 同時處理的請求上限，超過回 429 |

## artifact-worker

| 變數 | 預設 | 說明 |
|---|---|---|
| `MINIO_ENDPOINT` | `localhost:9000` | |
| `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` | — | |
| `MINIO_SECURE` | `false` | 是否使用 https |
| `MINIO_BUCKET` | `agent-artifacts` | |
| `MINIO_MANAGE_BUCKET` | `true` | 啟動時建立 bucket 並設定 lifecycle；沒有這個權限時設為 `false` |
| `ARTIFACT_RETENTION_DAYS` | 30 | MinIO lifecycle 和 registry 清理的天數；**請與 `LOG_RETENTION_DAYS` 對齊** |
| `WORKER_CONCURRENCY` | 8 | 同時下載的數量 |
| `WORKER_BATCH_SIZE` | 20 | 每次從 registry 撈幾筆 |
| `WORKER_POLL_INTERVAL_SECONDS` | 2 | 沒有積壓時的輪詢間隔，也就是下載的最大延遲 |
| `WORKER_LEASE_SECONDS` | 300 | 必須比 `DOWNLOAD_TIMEOUT_SECONDS` 多 30 秒以上 |
| `WORKER_MAX_ATTEMPTS` | 5 | |
| `WORKER_BACKOFF_BASE_SECONDS` / `WORKER_BACKOFF_MAX_SECONDS` | 30 / 1800 | 指數退避，加上 ±20% jitter |
| `DOWNLOAD_TIMEOUT_SECONDS` | 120 | 單一檔案的總下載時間 |
| `MAX_ARTIFACT_BYTES` | 500MB | |
| `MAX_REDIRECTS` | 3 | 每一跳都會重新檢查白名單 |
| `DOWNLOAD_TMP_DIR` | 系統 tmp | 需要的容量是 `WORKER_CONCURRENCY` × `MAX_ARTIFACT_BYTES` |
| `CLEANUP_INTERVAL_SECONDS` | 3600 | 多久清理一次 registry 裡過期的 `done` / `dead` 紀錄 |

## Temporal 版 artifact worker

與 artifact-worker 共用上面的變數（lease、batch、poll 除外），另外加上 `TEMPORAL_*` 和 `DISPATCH_*`，見 [temporal-worker.md](temporal-worker.md#設定)。

## es-setup

| 變數 | 預設 | 說明 |
|---|---|---|
| `LOG_RETENTION_DAYS` | 30 | rollover 後幾天刪除 |
| `LOG_ROLLOVER_MAX_AGE` | `1d` | |
| `LOG_ROLLOVER_MAX_PRIMARY_SHARD_SIZE` | `30gb` | |
| `LOG_NUMBER_OF_REPLICAS` | 1 | 3 節點用 1；單節點用 0 |
| `REGISTRY_NUMBER_OF_REPLICAS` | 1 | |

## Logstash 備案

| 變數 | 說明 |
|---|---|
| `ES_API_KEY_RAW` | `id:api_key` 格式（Logstash 的要求），由 `WITH_LOGSTASH=1` 的 bootstrap 腳本建立 |
| `AGENT_TOKENS`、`ARTIFACT_URL_ALLOWLIST`、`ES_URL` | 與 ingest-api 共用 |
