# Agent Log Pipeline

讓其他團隊的 agent 把 log 送進 Elasticsearch，並把 log 中 `ref` 欄位指向的 artifact 下載到自己的 MinIO。

分成兩個獨立部署的 service：

| Service | 職責 | 對外 | 需要的權限 |
|---|---|---|---|
| **ingest-api** | 收 log、驗 token、檢查白名單、寫 ES | 開 HTTP port 給 log provider | ES：寫 `log-*`、建立 `artifact-registry` 文件 |
| **artifact-worker** | 下載 artifact、上傳 MinIO、更新狀態 | 不開任何 port | ES：讀寫 `artifact-registry`；MinIO；連到 artifact 來源 |

拆開的好處：對外開放的 ingest-api **完全不會發出下載請求**，也沒有 MinIO 憑證；會主動連外的 worker 則不接受任何連入。任一邊被攻破，影響範圍都比較小。

---

## 架構

```
 log provider（其他團隊的 agent）
      │  POST /v1/logs   Authorization: Bearer <token>
      ▼
 ┌──────────────────────┐   1. 寫 artifact-registry（status=pending）
 │ ingest-api（N 個）    │──────────────────────────────┐
 │ • token → agent      │   2. 寫 log-{agent}（data stream）│
 │ • ref 白名單檢查      │──────────────┐                │
 └──────────────────────┘              ▼                ▼
                              ┌──────────────────────────────────┐
                              │ Elasticsearch                     │
                              │  log-agenta / log-agentb …（DS）  │
                              │  artifact-registry（下載 queue）   │
                              └──────────────────────────────────┘
                                               ▲  撈 pending → 認領 → 更新結果
 ┌──────────────────────┐                      │
 │ artifact-worker（M 個）│──────────────────────┘
 │ • 每一跳都重查白名單   │── 下載 ──▶ 對方的 MinIO / 內部 file service
 │ • 大小、時間上限       │── 上傳 ──▶ 自己的 MinIO：{agent}/{YYYY/MM/DD}/{artifact_id}/{檔名}
 └──────────────────────┘
```

兩個 service 之間**不直接溝通**，只透過 ES 的 `artifact-registry` index 交接。這個 index 同時也是持久化的下載 queue：

- 任一個 pod 掛掉都不會掉資料，不需要另外架 Redis 或 Kafka。
- `artifact_id = sha256(url)`，搭配 `op_type=create` 寫入，同一個 URL 天然只會下載一次。

### 寫入順序（資料一致性的關鍵）

1. **先寫 registry，再寫 log。** registry 寫失敗就回 503，這時 log 一筆都還沒寫，呼叫端整批重送即可。反過來的話，會出現「log 有 ref、卻永遠沒人下載」的情況。
2. **ES 確認寫入後才回 200。** 不在記憶體裡緩衝，pod 重啟不會掉 log。
3. bulk 會逐筆檢查結果。部分失敗時回 **207**，並標示哪幾筆 `retryable`。

### artifact 狀態流轉

```
pending ──認領──▶ downloading ──成功──▶ done
   ▲                  │
   │                  ├─ 暫時性錯誤（5xx、408、429、逾時、MinIO 錯誤）──▶ failed ─(退避時間到)─▶ 重新認領
   │                  └─ 永久性錯誤（4xx、超過大小、白名單外、重試用完）──▶ dead
   └── downloading 但 lease 過期（worker 掛掉）→ 由其他 worker 重新認領
```

- **多個 worker 不會重複處理**：認領時用 ES 樂觀鎖（`if_seq_no` / `if_primary_term`），搶輸的拿到 409，直接跳過。
- **403 視為永久錯誤**：常見原因是 presigned URL 已過期，重試也沒有用。

---

## 來源網址白名單：`ARTIFACT_URL_ALLOWLIST`

兩個 service 都讀這個環境變數，**請讓兩者共用同一個值**（k8s 用同一個 ConfigMap，compose 用同一個 `.env`）。

- **ingest-api**：白名單外的 ref 不會進 queue。
- **artifact-worker**：下載時（包含每一次 redirect）再檢查一次。白名單縮小後，已在 queue 裡的舊項目也會被擋下，標成 `dead`。

格式：逗號或換行分隔。

| 寫法 | 意思 |
|---|---|
| `minio.storage.svc` | 這個主機，任何 port |
| `minio.storage.svc:9000` | 這個主機的指定 port |
| `*.files.internal` | 所有子網域（不含 `files.internal` 本身） |
| `https://fs.internal/agents/` | scheme、主機、port 都要一致，且路徑在 `/agents/` 底下 |

內建的防護：
- 清單是空的 → **全部拒絕**。
- 只允許 `http` / `https`。
- 拒絕含帳密的 URL（`http://allowed@evil/`）。
- 路徑會先 decode 再正規化，`../`、`%2e%2e` 都繞不過路徑前綴。
- 白名單格式寫錯時，**服務啟動就直接失敗**，不會帶著錯誤設定上線。

被擋下的 ref 要怎麼處理，由 `ON_DISALLOWED_REF` 決定：
- `mark`（預設）：log 照存，被擋的 URL 寫入 log 的 `artifact_rejected_refs` 欄位，也列在 response 的 `rejected_refs`。
- `reject`：整個請求回 422，一筆都不寫。

### 修改白名單

環境變數只在 process 啟動時讀取，所以**改完要重建 pod 才會生效**：

- **k8s**：修改 [k8s/allowlist.env](k8s/allowlist.env)，然後執行 `kubectl apply -k k8s/`。kustomize 的 `configMapGenerator` 會在 ConfigMap 名稱後面加上內容 hash，名稱一變，兩個 Deployment 就會**自動滾動更新**，不必手動 restart。
- **docker compose**：修改 `.env`（可從 `.env.example` 複製），然後執行 `docker compose up -d`。

---

## 本機快速開始

需要 Docker。會啟動以下服務：單節點 ES（關閉 security）、MinIO、模擬內部 file service 的 nginx、兩個 service。

```bash
cd agent-log-pipeline
docker compose up -d --build
```

```bash
./samples/send_logs.sh
```

這個腳本會送出以下幾種 log，並印出 ES 與 registry 的結果：
- 沒有 ref 的 log
- 白名單內的 artifact
- 重複的 URL
- 白名單外的 URL（169.254.169.254）
- 不存在的檔案

| 服務 | 位址 |
|---|---|
| ingest-api | http://localhost:8080 （測試 token：`dev-token-agenta-000000`） |
| Elasticsearch | http://localhost:9200 |
| MinIO console | http://localhost:9001 （minioadmin / minioadmin） |
| 模擬 file service | http://localhost:8081/files/ （compose 內部位址是 `http://fileserver/files/`） |
| Kibana（選用） | `docker compose --profile kibana up -d` → http://localhost:5601 |

單元測試（不需要 Docker）：

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements-dev.txt
```

```bash
.venv/bin/python -m pytest -q
```

---

## API

### `POST /v1/logs`

```http
POST /v1/logs
Authorization: Bearer <token>
Content-Type: application/json

[
  {"@timestamp": "2026-12-02T10:00:00Z", "message": "build finished", "ref": "http://fileserver/files/build.log"},
  {"message": "eval done", "ref": ["http://fileserver/files/a.json", "http://fileserver/files/b.json"]}
]
```

**請求格式**
- body 可以是一筆 JSON object，或 JSON array。
- `@timestamp` 可省略，省略時用伺服器收到的時間。
- `ref` 可以是字串或字串陣列。欄位名稱可用 `REF_FIELD` 修改。
- 寫入的 index 一律是 `log-{token 對應的 agent}`，**由 token 決定，呼叫端無法指定**。`agent.name` 也會被覆寫成這個值。

**Response**

```json
{
  "agent": "agenta",
  "index": "log-agenta",
  "accepted": 2,
  "failed": [],
  "artifacts": [{"artifact_id": "26b9…", "url": "http://fileserver/files/build.log", "status": "queued"}],
  "rejected_refs": []
}
```

`artifacts[].status`：`queued` 表示新進 queue；`duplicate` 表示這個 URL 之前就收過。

| HTTP | 意思 | 呼叫端該做什麼 |
|---|---|---|
| 200 | 全部寫入 | — |
| 207 | 部分失敗 | 只重送 `failed` 裡 `retryable: true` 的那幾筆（`position` 是原陣列的索引） |
| 400 / 413 | 格式錯誤、body 太大、筆數太多 | 修正後再送，不要重試 |
| 401 | token 錯誤 | — |
| 422 | `ON_DISALLOWED_REF=reject` 時 ref 不在白名單 | 修正 ref |
| 429 / 503 | 太忙，或 ES 暫時無法使用 | **依 `Retry-After` 做指數退避重試** |

### `GET /healthz`、`GET /readyz`

- `healthz`：只檢查 process 是否活著，給 liveness probe 用。
- `readyz`：會檢查 ES 連線，給 readiness probe 用。ES 連不到時，pod 會被移出 Service，不再接收流量。

### 給 log provider 的串接方式

- **自己寫程式**：直接 POST，並處理 207、429、503 的重試。
- **用 Fluent Bit**：使用 `http` output：

  ```ini
  [OUTPUT]
      Name    http
      Match   *
      Host    ingest-api.agent-logs.svc
      Port    80
      URI     /v1/logs
      Format  json
      json_date_key    @timestamp
      json_date_format iso8601
      Header  Authorization Bearer <token>
      Retry_Limit 10
  ```

---

## Elasticsearch 設計

由 `es_setup`（compose 中的 `es-setup` 服務，或 k8s 的 Job）建立。可以重複執行，結果相同。

| 物件 | 名稱 | 說明 |
|---|---|---|
| ILM policy | `agent-logs-policy` | rollover：`1d` 或 `30gb`，先到先觸發；rollover 後 `LOG_RETENTION_DAYS` 天刪除 |
| Ingest pipeline | `agent-logs` | 補 `event.ingested`（ES 收到資料的時間） |
| Index template | `agent-logs` | `log-*` 一律建成 **data stream**；priority 200，避開 ES 內建 `logs-*-*`（priority 100） |
| 一般 index | `artifact-registry` | 下載狀態。需要 update，所以不用 data stream；mapping 設為 `strict` |

Log index template 的重點設定：
- `best_compression`
- `refresh_interval: 5s`
- `ignore_malformed: true`：欄位型別不合時只忽略該欄位，不會讓整筆 log 寫入失敗。
- 未定義的字串欄位一律存成 `keyword`，不產生 text + keyword 兩份，節省空間。

**實際保留天數 = `LOG_RETENTION_DAYS` ～ `LOG_RETENTION_DAYS` + rollover 週期。** 因為是整個 index 一起刪，而刪除倒數從 rollover 時才開始算。

### 查詢範例

```bash
# 單一 agent 的 log
curl 'localhost:9200/log-agenta/_search?q=message:build'

# 從 log 找到它的 artifact 存在 MinIO 的哪裡
curl 'localhost:9200/artifact-registry/_doc/<artifact_ids 裡的值>'

# 下載失敗的項目
curl 'localhost:9200/artifact-registry/_search?q=status:dead'
```

---

## 部署到 k8s

```
k8s/
├── kustomization.yaml     # kubectl apply -k k8s/
├── allowlist.env          # ← 白名單，改這裡
├── namespace.yaml
├── es-setup-job.yaml      # 建 ILM / template / pipeline / registry
├── ingest-api.yaml        # Deployment + Service + HPA + PDB
├── artifact-worker.yaml   # Deployment + PDB
├── networkpolicy.yaml     # egress 限制（白名單之外的第二道防線）
└── secrets.example.yaml   # Secret 範例（不在 kustomization 裡）
```

部署步驟：

1. Build 並推送兩個 image（build context 都是本目錄）：

   ```bash
   docker build -f ingest_api/Dockerfile -t your-registry/agent-log-ingest-api:0.1.0 .
   ```

   ```bash
   docker build -f artifact_worker/Dockerfile -t your-registry/agent-log-artifact-worker:0.1.0 .
   ```

2. 修改 `kustomization.yaml` 的 `images`，以及各 manifest 裡的 `ES_URL`、`MINIO_ENDPOINT`、CA secret 名稱、NetworkPolicy 的 namespace。
3. 參考 `secrets.example.yaml`，建立三個 Secret（建議用 Sealed Secrets 或 External Secrets）。
4. 部署：

   ```bash
   kubectl apply -k k8s/
   ```

ES 是 3 節點時，`LOG_NUMBER_OF_REPLICAS` 和 `REGISTRY_NUMBER_OF_REPLICAS` 保持 `1`。本機單節點用 `0`。

### ES 權限（每個 service 一把 API key，權限最小化）

```json
// ingest-api
{"ingest_api": {"indices": [
  {"names": ["log-*"], "privileges": ["create_doc", "auto_configure"]},
  {"names": ["artifact-registry"], "privileges": ["create_doc"]}
]}}

// artifact-worker
{"artifact_worker": {"indices": [
  {"names": ["artifact-registry"], "privileges": ["read", "write", "delete"]}
]}}

// es-setup
{"es_setup": {"cluster": ["monitor", "manage_ilm", "manage_index_templates", "manage_pipeline"],
              "indices": [{"names": ["artifact-registry"], "privileges": ["create_index", "manage"]}]}}
```

建立方式：`POST /_security/api_key`，把上面的內容放在 `role_descriptors` 裡。

`artifact-registry` 會存放原始 URL，其中可能含有 presigned 簽章，所以**不要開放給一般使用者讀取**。

---

## 環境變數

### 共用

| 變數 | 預設 | 說明 |
|---|---|---|
| `ES_URL` | `http://localhost:9200` | |
| `ES_API_KEY` / `ES_USERNAME` + `ES_PASSWORD` | — | 擇一 |
| `ES_CA_CERT`、`ES_VERIFY_CERTS` | —、`true` | ECK 預設使用自簽憑證 |
| `ARTIFACT_URL_ALLOWLIST` | 空（全部拒絕） | 見上方「來源網址白名單」 |
| `LOG_INDEX_PREFIX` | `log-` | |
| `ARTIFACT_REGISTRY_INDEX` | `artifact-registry` | |

### ingest-api

| 變數 | 預設 | 說明 |
|---|---|---|
| `AGENT_TOKENS` | `{}` | `{"agenta": "token", "agentb": ["新 token", "舊 token"]}`。可以給陣列做輪替；token 至少 16 字元；agent 名稱只能用 `[a-z0-9_.]` |
| `ON_DISALLOWED_REF` | `mark` | `mark` / `reject` |
| `REF_FIELD` | `ref` | |
| `MAX_BODY_BYTES` | 5MB | |
| `MAX_DOCS_PER_REQUEST` | 1000 | |
| `MAX_INFLIGHT_REQUESTS` | 64 | 每個 pod 同時處理的請求上限，超過回 429 |

### artifact-worker

| 變數 | 預設 | 說明 |
|---|---|---|
| `MINIO_ENDPOINT`、`MINIO_ACCESS_KEY`、`MINIO_SECRET_KEY`、`MINIO_SECURE` | — | |
| `MINIO_BUCKET` | `agent-artifacts` | |
| `MINIO_MANAGE_BUCKET` | `true` | 啟動時建立 bucket 並設定 lifecycle；沒有這個權限時設為 `false` |
| `ARTIFACT_RETENTION_DAYS` | 30 | MinIO lifecycle 與 registry 清理的天數；**請與 `LOG_RETENTION_DAYS` 對齊** |
| `WORKER_CONCURRENCY` / `WORKER_BATCH_SIZE` | 8 / 20 | |
| `WORKER_POLL_INTERVAL_SECONDS` | 2 | 沒有積壓時的輪詢間隔，也就是下載的最大延遲 |
| `WORKER_LEASE_SECONDS` | 300 | 必須比 `DOWNLOAD_TIMEOUT_SECONDS` 多 30 秒以上 |
| `WORKER_MAX_ATTEMPTS` | 5 | |
| `WORKER_BACKOFF_BASE_SECONDS` / `WORKER_BACKOFF_MAX_SECONDS` | 30 / 1800 | 指數退避，加上 ±20% jitter |
| `DOWNLOAD_TIMEOUT_SECONDS` | 120 | 單一檔案的總下載時間 |
| `MAX_ARTIFACT_BYTES` | 500MB | |
| `MAX_REDIRECTS` | 3 | |
| `DOWNLOAD_TMP_DIR` | 系統 tmp | k8s 中掛 emptyDir；容量需要 `WORKER_CONCURRENCY` × `MAX_ARTIFACT_BYTES` |

### es-setup

`LOG_RETENTION_DAYS`（30）、`LOG_ROLLOVER_MAX_AGE`（1d）、`LOG_ROLLOVER_MAX_PRIMARY_SHARD_SIZE`（30gb）、`LOG_NUMBER_OF_REPLICAS`（1）、`REGISTRY_NUMBER_OF_REPLICAS`（1）

---

## 目錄結構

```
agent-log-pipeline/
├── common/             # 兩個 service 共用：白名單、ES 連線、registry 狀態
├── ingest_api/         # FastAPI；Dockerfile、requirements.txt
├── artifact_worker/    # 下載 worker；Dockerfile、requirements.txt
├── es_setup/           # 建立 ES 物件（ingest-api 的 image 內含這支程式）
├── k8s/
├── samples/            # send_logs.sh、模擬 file service 的檔案
├── tests/              # 單元測試（白名單、API、下載、worker 狀態流轉）
└── docker-compose.yml
```

---

## 已知限制與後續可以加的功能

- **同一個檔案用不同的 presigned URL 送來，會被當成不同的 artifact**，因為 `artifact_id` 是對完整 URL 做 hash。如果需要去重，可以改成對「去掉簽章參數後的 URL」做 hash。
- **URL 一旦是 `dead`，之後再送同一個 URL 也不會重新下載。** 需要重下時，刪除 registry 中的那筆，或把它改回 `pending`。
- **來源需要認證時**（例如內部 file service 要求 token）：目前不支援，可以在 worker 加上「依 host 帶 header」的設定，憑證放在 Secret。
- **改白名單需要重建 pod。** 如果要不重啟就熱更新，可以改成讀取掛載的 ConfigMap 檔案，並定期重新載入。
- **Metrics**：目前只有 log，可以再加 Prometheus metrics。值得監控的指標包括：每個 agent 的 QPS、bulk 失敗數、429 次數、pending 數量、最舊一筆 pending 等了多久、下載成功率。
- **ES client 是 8.x。** 如果你們的叢集是 ES 9，requirements 要一起升到 `elasticsearch[async]==9.*`。
