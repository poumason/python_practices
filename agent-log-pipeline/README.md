# Agent Log Pipeline

讓其他團隊的 agent 用 HTTP POST 把 log 送進 Elasticsearch，並把 log 中 `ref` 欄位指向的 artifact 下載到自己的 MinIO。

- **每個 agent 一個 data stream**（`log-{agent}`），由 ILM 自動 rollover 和刪除。
- **artifact 非同步下載**：log 照常寫入，下載交給獨立的 worker；有來源網址白名單、重試和去重。
- **兩個服務分開部署**：對外的 ingest-api 不會發出任何下載請求；會連外的 worker 不接受任何連入。
- 可以部署到 k8s（ECK 3 節點 ES、MinIO、app），本機則用 docker compose 測試。

```
 log provider（其他團隊）
      │  POST /v1/logs   Authorization: Bearer <token>
      ▼
 ┌──────────────────────┐  1. artifact-registry（status=pending）
 │ ingest-api（2～6 個） │─────────────────────────────────┐
 │ • token → agent      │  2. log-{agent}（data stream）    │
 │ • ref 白名單檢查      │──────────────┐                   │
 └──────────────────────┘              ▼                   ▼
                              ┌──────────────────────────────────┐
                              │ Elasticsearch（ECK，3 節點）      │
                              │  log-agenta / log-agentb …        │
                              │  artifact-registry（下載 queue）   │
                              └──────────────────────────────────┘
                                               ▲  撈 pending → 認領 → 更新結果
 ┌──────────────────────┐                      │
 │ artifact-worker（2 個）│──────────────────────┘
 │ • 每一跳都重查白名單   │── 下載 ──▶ 對方的 MinIO / 內部 file service
 │ • 大小、時間上限       │── 上傳 ──▶ 自己的 MinIO：{agent}/{YYYY/MM/DD}/{artifact_id}/{檔名}
 └──────────────────────┘
```

兩個服務之間不直接溝通，只透過 ES 的 `artifact-registry` 交接。它同時是持久化的下載 queue，所以任一個 pod 掛掉都不會掉資料，也不需要另外架 Redis 或 Kafka。

---

## 文件

| 文件 | 內容 |
|---|---|
| [docs/design-decisions.md](docs/design-decisions.md) | **為什麼這樣設計**：data stream vs 每日 index、為什麼不在 ES 裡觸發下載、自己寫 vs Logstash、為什麼分開部署、queue 設計、寫入順序、白名單、ES 容量 |
| [docs/elasticsearch-basics.md](docs/elasticsearch-basics.md) | 給不熟 ES 的人：data stream 與 ILM 是什麼、會不會刪到正在寫的 log、實際保留幾天 |
| [docs/api.md](docs/api.md) | **給 log provider**：API 格式、HTTP 狀態碼、重試方式、curl / Python / Fluent Bit 範例 |
| [docs/deploy-k8s.md](docs/deploy-k8s.md) | **部署到 k8s**：步驟、已有 ES / MinIO 時怎麼接、API key 權限、用 kind 在本機驗證 |
| [docs/configuration.md](docs/configuration.md) | 所有環境變數，以及白名單語法 |
| [docs/operations.md](docs/operations.md) | 日常維運：新增團隊、換 token、改白名單、重新下載、監控查詢、疑難排解 |
| [docs/logstash-alternative.md](docs/logstash-alternative.md) | 備案：只有團隊不能用 POST 時，才啟用 Logstash 入口 |
| [docs/temporal-worker.md](docs/temporal-worker.md) | **Temporal 版 artifact worker**：架構評估、每個 artifact 一個 workflow、在 Temporal UI 重跑失敗的下載 |

---

## 本機快速開始（docker compose）

需要 Docker。會啟動以下服務：
- 單節點 ES（關閉 security）
- MinIO
- 模擬內部 file service 的 nginx
- ingest-api 和 artifact-worker

```bash
docker compose up -d --build
```

```bash
./samples/send_logs.sh
```

這個腳本會送出以下幾種 log，並印出 ES 和 registry 的結果：
- 沒有 ref 的 log
- 白名單內的 artifact
- 重複的 URL
- 白名單外的 URL
- 不存在的檔案

| 服務 | 位址 |
|---|---|
| ingest-api | http://localhost:8080 （測試 token：`dev-token-agenta-000000`） |
| Swagger UI | http://localhost:8080/docs （按 Authorize 填 token 後，可直接 Try it out；靜態檔由服務自己提供，不連外網） |
| Elasticsearch | http://localhost:9200 |
| MinIO console | http://localhost:9001 （minioadmin / minioadmin） |
| 模擬 file service | http://localhost:8081/files/ （compose 內部位址：`http://fileserver/files/`） |
| Kibana（選用） | `docker compose --profile kibana up -d` → http://localhost:5601 |
| Logstash 備案（選用） | `docker compose --profile logstash up -d` → http://localhost:8090 |

**修改白名單**：把 `.env.example` 複製成 `.env` 並修改，然後執行 `docker compose up -d`，兩個服務會一起重建。

**單元測試**（不需要 Docker）：

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements-dev.txt
```

```bash
.venv/bin/python -m pytest -q
```

**關閉並清除資料**：

```bash
docker compose --profile logstash --profile kibana down -v
```

---

## 部署到 k8s

完整步驟見 [docs/deploy-k8s.md](docs/deploy-k8s.md)。簡要流程：

1. 安裝 ECK，部署 ES（已有 ES 的話跳過）：

   ```bash
   kubectl apply -k k8s/infra/elasticsearch
   ```

2. 部署 MinIO（已有 MinIO 的話跳過）：

   ```bash
   kubectl apply -k k8s/infra/minio
   ```

3. 建立 API key、token、MinIO 帳號和 CA：

   ```bash
   AGENTS=agenta,agentb ./k8s/scripts/bootstrap-secrets.sh
   ```

4. 修改 `k8s/app/config.env`、`k8s/app/allowlist.env`，以及 `kustomization.yaml` 裡的 image，然後部署：

   ```bash
   kubectl apply -k k8s/app
   ```

---

## 目錄結構

```
agent-log-pipeline/
├── common/             # 兩個服務共用：白名單、ES 連線、registry 狀態、wait_for_setup
├── ingest_api/         # FastAPI 入口；Dockerfile、requirements.txt
├── artifact_worker/    # 下載 worker；Dockerfile、requirements.txt
├── artifact_temporal/  # Temporal 版下載 worker（workflow + activity，重用 artifact_worker 的下載與上傳）
├── es_setup/           # 建立 ILM / pipeline / template / registry（包在 ingest-api 的 image 裡）
├── k8s/
│   ├── app/            # 應用程式：ingest-api、artifact-worker、es-setup Job、NetworkPolicy
│   ├── infra/          # ECK Elasticsearch + Kibana、MinIO（已經有的話可以跳過）
│   ├── optional/       # Logstash 備案、Temporal 版 worker（kustomize Component）
│   ├── overlays/kind/  # 本機 kind 驗證用
│   └── scripts/        # bootstrap-secrets.sh
├── docs/
├── samples/            # send_logs.sh、模擬 file service 的檔案、Logstash 本機 output
├── tests/              # 單元測試
├── docker-compose.yml
└── docker-compose.temporal.yml  # 疊加：Temporal dev server + Temporal 版 worker
```

---

## 已知限制

- **同一個檔案用不同的 presigned URL 送來，會被當成不同的 artifact**，因為 `artifact_id` 是對完整 URL 做 hash。
- **`dead` 的項目不會自動重試**。（改用 [Temporal 版 worker](docs/temporal-worker.md) 的話，可以在 Temporal UI 按 Reset 重跑。）確認來源恢復後，要手動改回 `pending`，方法見 [operations.md](docs/operations.md#重新下載失敗的-artifact)。
- **來源需要認證時**（例如內部 file service 要求 token），目前不支援。可以在 worker 加上「依 host 帶 header」的設定。
- **改白名單要重建 pod**。kustomize 會自動觸發滾動更新，但不是不重啟的熱更新。
- **目前沒有 Prometheus metrics**，只能用 ES 查詢來監控，查詢範例見 [operations.md](docs/operations.md#監控)。
- **ES client 是 8.x**。ES 9 叢集需要升級 client 版本。
