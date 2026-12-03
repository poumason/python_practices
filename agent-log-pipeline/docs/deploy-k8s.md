# 部署到 Kubernetes

- [目錄結構](#目錄結構)
- [部署步驟](#部署步驟)
- [已經有 Elasticsearch / MinIO 時](#已經有-elasticsearch--minio-時)
- [開放給叢集外的團隊](#開放給叢集外的團隊)
- [用 kind 在本機驗證](#用-kind-在本機驗證)
- [移除](#移除)

---

## 目錄結構

```
k8s/
├── app/                       # 應用程式（必裝）：kubectl apply -k k8s/app
│   ├── kustomization.yaml     #   ← 在這裡改 image
│   ├── config.env             #   ← ES / MinIO 位址、保留天數、replica 數
│   ├── allowlist.env          #   ← artifact 來源白名單
│   ├── namespace.yaml         #   agent-logs
│   ├── es-setup-job.yaml      #   建 ILM / pipeline / template / registry
│   ├── ingest-api.yaml        #   Deployment + Service + HPA + PDB
│   ├── artifact-worker.yaml   #   Deployment + PDB（不開 port）
│   ├── networkpolicy.yaml     #   egress 限制
│   ├── ingress.yaml           #   （選用）叢集外的團隊要送 log 時
│   └── secrets.example.yaml   #   Secret 的格式參考（不會被 apply）
├── infra/                     # 基礎設施（已經有的話可以跳過）
│   ├── elasticsearch/         #   ECK：3 節點 ES + Kibana
│   └── minio/                 #   單節點 MinIO
├── optional/logstash/         # 備案：Logstash 入口（kustomize Component）
├── overlays/kind/             # 本機 kind 驗證用
└── scripts/
    └── bootstrap-secrets.sh   # 建 API key、token、MinIO 帳號、複製 CA
```

| 元件 | 種類 | 數量 | 說明 |
|---|---|---|---|
| Elasticsearch | ECK `Elasticsearch` | 3 個節點 | master + data + ingest，強制分散在不同 node |
| Kibana | ECK `Kibana` | 1 | 查 log 用 |
| MinIO | StatefulSet | 1 | 已有 MinIO 時不用裝 |
| es-setup | Job | — | 一次性；可重複執行 |
| ingest-api | Deployment + HPA | 2～6 | 對外入口 |
| artifact-worker | Deployment | 2 | 不開 port |
| Logstash（備案） | StatefulSet + PVC | 2 | 預設不裝 |

---

## 部署步驟

### 0. 準備

- 需要：`kubectl`（內建 kustomize）、`python3`、`openssl`。
- 叢集要有預設的 StorageClass。
- NetworkPolicy 需要 CNI 支援（例如 Calico、Cilium）。不支援時這些物件不會生效，但也不會造成錯誤。

### 1. Build 並推送 image

build context 都是 `agent-log-pipeline/` 目錄：

```bash
docker build -f ingest_api/Dockerfile -t your-registry/agent-log-ingest-api:0.1.0 .
```

```bash
docker build -f artifact_worker/Dockerfile -t your-registry/agent-log-artifact-worker:0.1.0 .
```

```bash
docker push your-registry/agent-log-ingest-api:0.1.0 && docker push your-registry/agent-log-artifact-worker:0.1.0
```

然後修改 `k8s/app/kustomization.yaml` 的 `images`，填入實際的 registry 和 tag。

### 2. 部署 Elasticsearch（已經有的話跳到下一節）

先安裝 ECK operator。這是 cluster 層級的安裝，只需要做一次：

```bash
kubectl create -f https://download.elastic.co/downloads/eck/2.16.1/crds.yaml
```

```bash
kubectl apply -f https://download.elastic.co/downloads/eck/2.16.1/operator.yaml
```

部署 ES 之前，先依需求修改 `k8s/infra/elasticsearch/elasticsearch.yaml`：
- `resources`
- `storage`（容量估算見 [design-decisions.md](design-decisions.md#8-elasticsearch3-節點-ha-與容量)）
- `storageClassName`

```bash
kubectl apply -k k8s/infra/elasticsearch
```

```bash
kubectl get elasticsearch -n elastic -w
```

等到 `HEALTH` 變成 `green`。

> **node 少於 3 台時**：ES 的 3 個 pod 被設定成「一定要在不同 node」，node 不夠會有 pod 一直 Pending。可以改成 `preferred`，寫法參考 `k8s/overlays/kind`。不過這樣就失去「單一 node 故障不影響服務」的保證。

### 3. 部署 MinIO（已經有的話跳過）

```bash
kubectl apply -k k8s/infra/minio
```

MinIO pod 會先停在 `CreateContainerConfigError`，因為 root 帳密要等下一步才會建立。這是正常的。

### 4. 建立 Secret

```bash
AGENTS=agenta,agentb ./k8s/scripts/bootstrap-secrets.sh
```

這支腳本會做這些事：
- 從 ECK 複製 CA 憑證到 `agent-logs` namespace（Secret `es-ca`）。
- 用 `elastic` 帳號建立 **3 把權限最小化的 API key**，分別給 es-setup、ingest-api、artifact-worker。
- 為每個 agent 產生 token，寫到 `./agent-tokens.json`（檔案權限 600）。**交給各團隊後請刪除，不要 commit。**
- 使用 `k8s/infra/minio` 時：產生 MinIO 的 root 帳密，再建立 worker 專用帳號，這個帳號**只能存取 `agent-artifacts` 這個 bucket**。

腳本可以重複執行。API key 和 token 已經存在時會沿用，除非設了 `ROTATE_API_KEYS=1`，或重新給了 `AGENTS`。

如果腳本停在「MinIO 還沒就緒」，等 `minio-0` 起來後再執行一次（第二次不用再給 `AGENTS`）。

### 5. 設定並部署應用程式

先修改兩個設定檔：
- `k8s/app/config.env`：`ES_URL`、`MINIO_ENDPOINT`、保留天數、replica 數。
- `k8s/app/allowlist.env`：artifact 來源白名單。

然後部署：

```bash
kubectl apply -k k8s/app
```

部署後會依序發生：
1. es-setup Job 建立 ES 物件。
2. ingest-api 和 artifact-worker 的 initContainer 等到 Job 完成後，才啟動主程式。

### 6. 驗證

```bash
kubectl get pods -n agent-logs
```

用其中一個 agent 的 token 送一筆測試 log：

```bash
kubectl run curl --rm -it --restart=Never -n agent-logs --image=curlimages/curl -- \
  curl -s -X POST http://ingest-api/v1/logs -H "Authorization: Bearer <token>" \
  -H 'Content-Type: application/json' -d '{"message":"hello from k8s"}'
```

到 Kibana 查詢，或在 ES pod 內查：

```bash
kubectl port-forward -n elastic svc/kibana-kb-http 5601
```

打開 https://localhost:5601，帳號是 `elastic`，密碼在 Secret `elasticsearch-es-elastic-user` 裡。在 Discover 建立 data view `log-*`。

---

## 已經有 Elasticsearch / MinIO 時

- **不用部署 `k8s/infra`**，只要修改 `k8s/app/config.env` 的 `ES_URL`、`MINIO_ENDPOINT`。
- **bootstrap 腳本**預設會在 ECK 的 ES pod 裡呼叫 API。不是 ECK 管理的 ES，請改成手動建立 Secret，格式見 `k8s/app/secrets.example.yaml`：
  - `es-ca`：ES 的 CA 憑證。如果是公開 CA 簽的憑證，可以刪掉 `ES_CA_CERT` 和對應的 volume。
  - 3 把 API key：在 Kibana Dev Tools 用 `POST /_security/api_key` 建立，`role_descriptors` 照下面設定，取回應裡的 `encoded` 值。
  - MinIO 帳密：設定 `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` 後執行腳本也可以，腳本會直接使用這組帳密。
- **NetworkPolicy**：修改 `networkpolicy.yaml` 裡的 namespace 名稱（`elastic`、`my-storage`），或改用 `ipBlock` 指定網段。

### API key 權限（每個服務一把，權限最小化）

```json
// es-setup
{"es_setup": {"cluster": ["monitor", "manage_ilm", "manage_index_templates", "manage_pipeline"],
              "indices": [{"names": ["artifact-registry"], "privileges": ["create_index", "manage", "view_index_metadata"]}]}}

// ingest-api（Logstash 備案也用這把）
{"ingest_api": {"cluster": ["monitor"],
                "indices": [{"names": ["log-*"], "privileges": ["create_doc", "auto_configure"]},
                            {"names": ["artifact-registry"], "privileges": ["create_doc", "view_index_metadata"]}]}}

// artifact-worker
{"artifact_worker": {"cluster": ["monitor"],
                     "indices": [{"names": ["artifact-registry"], "privileges": ["read", "write", "delete", "view_index_metadata"]}]}}
```

- ingest-api 只能**新增**資料，不能讀、改、刪任何 log。
- worker 完全碰不到 log，只能存取 `artifact-registry`。
- `artifact-registry` 裡存有原始 URL，其中可能含有 presigned 簽章，**不要開放給一般使用者讀取**。

---

## 開放給叢集外的團隊

在 `k8s/app/kustomization.yaml` 打開 `- ingress.yaml`，並修改 `ingress.yaml` 裡的 host、`ingressClassName`、TLS secret。

`proxy-body-size` 要和 `MAX_BODY_BYTES` 對齊（預設 5MB）。

---

## 用 kind 在本機驗證

`k8s/overlays/kind` 會把整套一起部署，再加上一個模擬「其他團隊 file service」的 nginx。

這個 overlay 是用來驗證**接線**的，包括 API key 權限、TLS、NetworkPolicy、白名單、initContainer 的啟動順序。它**不驗證 HA**，所以做了這些縮減：
- ES 縮成 1 個節點、replica 0。
- Logstash 預設 0 個 replica。

**資源需求**：Docker 至少要分配 6GB 記憶體給這個 cluster。如果同一台 Docker 上還有其他 kind cluster，記憶體會不夠，kubelet 可能失去回應。

1. 建立 cluster：

   ```bash
   kind create cluster --name agent-logs-test
   ```

2. Build image：

   ```bash
   docker build -f ingest_api/Dockerfile -t agent-log-ingest-api:dev . && docker build -f artifact_worker/Dockerfile -t agent-log-artifact-worker:dev .
   ```

3. 載入 image：

   ```bash
   kind load docker-image --name agent-logs-test agent-log-ingest-api:dev agent-log-artifact-worker:dev
   ```

4. 安裝 ECK：

   ```bash
   kubectl create -f https://download.elastic.co/downloads/eck/2.16.1/crds.yaml && kubectl apply -f https://download.elastic.co/downloads/eck/2.16.1/operator.yaml
   ```

5. 部署：

   ```bash
   kubectl apply -k k8s/overlays/kind
   ```

6. 等 ES 變成 green：

   ```bash
   kubectl wait --for=jsonpath='{.status.health}'=green elasticsearch/elasticsearch -n elastic --timeout=600s
   ```

7. 建立 Secret：

   ```bash
   AGENTS=agenta,agentb WITH_LOGSTASH=1 ./k8s/scripts/bootstrap-secrets.sh
   ```

8. 送測試 log（token 在 `./agent-tokens.json`）。白名單內的來源是 `http://fileserver.artifact-source.svc/files/build.log`：

   ```bash
   kubectl run curl --rm -it --restart=Never -n agent-logs --image=curlimages/curl -- curl -s -X POST http://ingest-api/v1/logs -H "Authorization: Bearer <agenta 的 token>" -d '{"message":"hi","ref":"http://fileserver.artifact-source.svc/files/build.log"}'
   ```

9. 測完刪除：

   ```bash
   kind delete cluster --name agent-logs-test
   ```

注意：`kind create cluster` 會把 kubectl 目前的 context 切到新 cluster，測完記得切回原本的 context。

### 驗證紀錄

在一台 8GB Docker 的 Mac 上實際跑過：

**3 節點版本**（`infra/elasticsearch` 原設定，反親和改成 preferred）：
- ✅ ECK 3 節點 ES 達到 green。

**kind overlay**（1 個 ES 節點；整個測試 cluster 約用 2.1GB 記憶體）：
- ✅ bootstrap 腳本建立 API key、token、MinIO 專用帳號、CA。腳本重複執行時會沿用既有的值。
- ✅ es-setup Job 用權限最小化的 API key 成功執行。
- ✅ 兩個服務的 initContainer 都等到 setup 完成才啟動，並透過 TLS 連上 ES。
- ✅ 完整流程：
  - POST 之後，`log-agenta` 被建成 data stream，並掛上 ILM policy。
  - 白名單內的檔案下載後，用「只能存取一個 bucket」的 MinIO 帳號上傳成功（`done`）。
  - 不存在的檔案標成 `dead`（HTTP 404）。
  - `169.254.169.254` 被擋下；同一個 URL 只下載一次；token 錯誤回 401。
  - MinIO 的 lifecycle 規則已設定。
- ✅ NetworkPolicy（kind 內建的 kindnet 會執行這些規則）：

  | 連線 | 結果 |
  |---|---|
  | ingest-api → artifact 來源 | 被擋（符合預期） |
  | ingest-api → 其他服務 | 被擋（符合預期） |
  | worker → artifact 來源 | 可連 |
  | worker → MinIO | 可連 |
  | worker → 其他服務 | 被擋（符合預期） |
  | 沒有套用規則的對照 pod → 同一個目標 | 可連，證明被擋確實是 NetworkPolicy 造成的 |

- ✅ Logstash 備案（擴成 1 個 replica 後測試）：用 API key 加 TLS 寫入 ES；token 錯誤的事件被丟棄；和 ingest-api 共用 registry，同一個 URL 只有一筆紀錄。

---

## 移除

```bash
kubectl delete -k k8s/app
```

```bash
kubectl delete -k k8s/infra/minio && kubectl delete -k k8s/infra/elasticsearch
```

**PVC 不會被自動刪除**（ES 和 MinIO 的資料都在 PVC 裡）。確定不要這些資料時，再手動刪除：

```bash
kubectl get pvc -n elastic
```

```bash
kubectl get pvc -n my-storage
```
