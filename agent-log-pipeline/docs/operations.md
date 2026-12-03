# 日常維運

日常的維運工作大多只要改設定，不用動程式碼。

| 事件 | 要做什麼 |
|---|---|
| [新團隊加入](#新團隊加入) | 在 `AGENT_TOKENS` 加一組 agent 和 token |
| [換 token](#換-token輪替) | 新舊 token 並存，對方切換後刪掉舊的 |
| [來源網址改變](#修改白名單) | 改 `allowlist.env`，然後 `kubectl apply -k` |
| [修改保留天數或 replica](#修改-es-設定保留天數replicatemplate) | 改 `config.env`，然後重跑 es-setup |
| [換 ES API key](#換-es-api-key) | `ROTATE_API_KEYS=1` 執行 bootstrap 腳本 |
| [下載失敗要重下](#重新下載失敗的-artifact) | 把 registry 的狀態改回 `pending` |
| [ES 升級到 9](#es-升級) | requirements 升一個套件版本 |

---

## 新團隊加入

1. agent 名稱只能用 `[a-z0-9_.]`，**不能用 `-` 或大寫**，例如 `order_bot`。
2. 取得目前的 `AGENT_TOKENS`，加入新的 agent：

   ```bash
   kubectl get secret ingest-api-secrets -n agent-logs -o jsonpath='{.data.AGENT_TOKENS}' | base64 -d
   ```

   用 `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'` 產生新的 token，加進上面取得的 JSON。

3. 寫回 Secret，並重啟 ingest-api。Secret 改變不會觸發自動滾動更新，所以要手動重啟：

   假設修改後的 JSON 存在 `new-tokens.json`（ES_API_KEY 沿用原本的值）：

   ```bash
   kubectl create secret generic ingest-api-secrets -n agent-logs --from-file=AGENT_TOKENS=new-tokens.json --from-literal=ES_API_KEY="$(kubectl get secret ingest-api-secrets -n agent-logs -o jsonpath='{.data.ES_API_KEY}' | base64 -d)" --dry-run=client -o yaml | kubectl apply -f -
   ```

   改完記得刪掉 `new-tokens.json`。

   ```bash
   kubectl rollout restart deploy/ingest-api -n agent-logs
   ```

   有啟用 Logstash 備案的話，也要執行 `kubectl rollout restart statefulset/logstash -n agent-logs`。

4. 把 token 和 [api.md](api.md) 交給對方。第一次寫入時，ES 會自動建立 `log-{agent}` 這個 data stream。

## 換 token（輪替）

`AGENT_TOKENS` 的值可以是陣列，新舊 token 會同時有效：

```json
{"agenta": ["新 token", "舊 token"]}
```

更新 Secret 並重啟 → 對方換成新 token → 從陣列刪掉舊 token → 再更新一次並重啟。整個過程不會中斷服務。

## 修改白名單

1. 修改 `k8s/app/allowlist.env`。
2. 執行：

   ```bash
   kubectl apply -k k8s/app
   ```

ConfigMap 名稱帶有內容 hash，所以 ingest-api、artifact-worker、Logstash（有啟用的話）會**自動滾動更新**。

- **縮小白名單**：已經在 queue 裡的舊項目，worker 下載前會重新檢查，不在新白名單內的會被標成 `dead`。
- **格式寫錯**：服務會在啟動時就失敗，新的 pod 起不來，但舊的 pod 會繼續服務（`maxUnavailable: 0`）。可以用 `kubectl rollout status` 確認。

## 修改 ES 設定（保留天數、replica、template）

1. 修改 `k8s/app/config.env`。
2. 刪掉舊的 Job，再重新 apply。Job 的 spec 不可修改，所以一定要先刪：

   ```bash
   kubectl delete job es-setup -n agent-logs
   ```

   ```bash
   kubectl apply -k k8s/app
   ```

- **template** 只會套用到之後**新建立**的 backing index，也就是下一次 rollover 之後。
- **ILM policy** 會立刻套用到所有 index。
- 改了 `LOG_RETENTION_DAYS`，記得把 `ARTIFACT_RETENTION_DAYS` 改成一樣的值。

## 換 ES API key

```bash
ROTATE_API_KEYS=1 ./k8s/scripts/bootstrap-secrets.sh
```

```bash
kubectl rollout restart deploy/ingest-api deploy/artifact-worker -n agent-logs
```

確認新的 key 正常運作後，在 Kibana Dev Tools 註銷舊的 key：`GET /_security/api_key?name=agent-logs-*` 查出 id，再 `DELETE /_security/api_key` 帶入 `{"ids": [...]}`。

## 重新下載失敗的 artifact

`dead` 的項目不會自動重試。如果確認來源已經恢復，可以把它們改回 `pending`：

```json
POST artifact-registry/_update_by_query
{
  "query": {"bool": {"filter": [
    {"term": {"status": "dead"}},
    {"term": {"url_host": "minio.team-a.svc"}}
  ]}},
  "script": {"source": "ctx._source.status='pending'; ctx._source.attempts=0; ctx._source.next_attempt_at=ctx._source.updated_at"}
}
```

---

## 監控

在 Kibana Dev Tools 執行。

**各狀態的數量**：`pending` 一直增加，代表 worker 跟不上或已經掛了。

```json
GET artifact-registry/_search?size=0
{"aggs": {"status": {"terms": {"field": "status"}}}}
```

**最舊一筆待處理的項目已經等了多久**：

```json
GET artifact-registry/_search
{"size": 1, "sort": [{"first_seen_at": "asc"}],
 "query": {"terms": {"status": ["pending", "failed"]}},
 "_source": ["url", "first_seen_at", "attempts", "last_error"]}
```

**最近的失敗原因**：

```json
GET artifact-registry/_search
{"size": 20, "sort": [{"updated_at": "desc"}],
 "query": {"term": {"status": "dead"}}, "_source": ["url", "last_error", "agent"]}
```

**各 agent 的 log 量**（最近 1 天）：

```json
GET log-*/_search?size=0
{"query": {"range": {"@timestamp": {"gte": "now-1d"}}},
 "aggs": {"agent": {"terms": {"field": "agent.name", "size": 100}}}}
```

**服務的 log**：

```bash
kubectl logs -n agent-logs deploy/ingest-api
```

```bash
kubectl logs -n agent-logs deploy/artifact-worker
```

---

## 擴展

- **收 log 太慢**：
  - HPA 會依 CPU 自動擴展 ingest-api（2～6 個）。
  - 如果瓶頸在 ES，429 和 503 會變多，要從 ES 端處理。
- **下載跟不上**：
  - 調高 artifact-worker 的 `replicas`，或調高 `WORKER_CONCURRENCY`。
  - 暫存空間的需求是 `WORKER_CONCURRENCY × MAX_ARTIFACT_BYTES`，要確認 `ephemeral-storage` 和 `scratch` 的 `sizeLimit` 夠用。
- **ES 空間不夠**：
  - 擴充 PVC，前提是 storage class 支援擴充。
  - 增加節點：改 `count`。
  - 縮短保留天數。

## 疑難排解

| 症狀 | 原因與處理 |
|---|---|
| `log-xxx` 是一般 index，不是 data stream | template 還沒建好就寫入了。先刪除這個 index：`DELETE log-xxx`（資料會一起刪掉），確認 template 存在，再重新寫入。正常部署有 initContainer 擋著，不會發生 |
| 呼叫端一直收到 401 | 確認 header 是 `Authorization: Bearer <token>`，而且 `AGENT_TOKENS` 更新後有重啟 ingest-api |
| `rejected_refs` 有值 | URL 不在白名單內。檢查 host、port、scheme、路徑前綴是否完全符合 |
| registry 一直是 `pending` | 確認 worker 在跑：`kubectl get pods -l app=artifact-worker`；檢查 NetworkPolicy 是否允許 worker 連到 ES |
| `dead`：`HTTP 403` | 常見原因是 presigned URL 已過期。請對方延長有效期 |
| `dead`：`url not in allowlist` | 白名單縮小了，或 redirect 轉到白名單外的位置 |
| worker 一直重啟 | liveness 檢查 heartbeat：主迴圈超過 3 分鐘沒更新就會被重啟。看 log 確認卡在哪裡（通常是 ES 連不到） |

## ES 升級

ES client 目前是 8.x。叢集升級到 ES 9 時：
1. 把 `ingest_api/requirements.txt` 和 `artifact_worker/requirements.txt` 改成 `elasticsearch[async]==9.*`。
2. 跑一次測試。
3. 重新 build image。
