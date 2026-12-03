# 備案：Logstash 入口

**預設不使用。** 只有在某個團隊**不能用 HTTP POST**，例如只能用 Beats 或既有的 Logstash 送 log 時，才啟用這條路線。

為什麼主要入口是自己寫的 ingest-api 而不是 Logstash，見 [design-decisions.md](design-decisions.md#3-入口自己寫-ingest-api不用-logstash)。

```
團隊 A、B（HTTP POST） ──▶ ingest-api ─┐
                                       ├──▶ ES：log-{agent}、artifact-registry ◀── artifact-worker（不用改）
團隊 C（只能用 Logstash） ─▶ Logstash ──┘
```

Logstash 寫入同樣的 `log-{agent}` 和 `artifact-registry`，所以 **artifact-worker 完全不用改**。它也和 ingest-api 共用同一份白名單和同一組 `AGENT_TOKENS`。

---

## 與 ingest-api 的差異

| | ingest-api | Logstash 備案 |
|---|---|---|
| 認證 header | `Authorization: Bearer <token>` | **`X-Agent-Token: <token>`**（token 的值相同） |
| token 錯誤 | 回 401 | **回 200，事件被丟掉**，呼叫端不會知道 |
| ref 被白名單擋下 | 回應裡有 `rejected_refs` | 只記錄在 log 的 `artifact_rejected_refs` 欄位，呼叫端不會知道 |
| 寫入失敗 | 回 207 / 503，呼叫端可以重送 | 回 200，由 Logstash 自己重試（persistent queue + 無限重試） |
| 不掉資料的方式 | ES 確認後才回 200 | persistent queue 存在 PVC，所以要用 StatefulSet |
| 白名單邏輯 | `common/allowlist.py` | `ruby/agent_logs.rb`（Python 版的 Ruby 翻寫）⚠️ **修改其中一邊時，另一邊要同步修改** |

**為什麼不能用 Bearer**：Logstash 的 `http` input 會把 `Authorization` header 整個丟掉，pipeline 根本拿不到。這是實測確認過的行為，所以改用自訂 header。

---

## 啟用

1. 建立 Logstash 用的 ES API key。它和 ingest-api 共用同一把 key，只是 Logstash 要求的格式是 `id:api_key`：

   ```bash
   WITH_LOGSTASH=1 ./k8s/scripts/bootstrap-secrets.sh
   ```

2. 在 `k8s/app/kustomization.yaml` 打開這兩行：

   ```yaml
   components:
     - ../optional/logstash
   ```

3. 部署：

   ```bash
   kubectl apply -k k8s/app
   ```

4. 對方送到 `http://logstash.agent-logs.svc/`，header 帶 `X-Agent-Token`。

   如果對方用的是 Logstash，可以用 `http` output：

   ```ruby
   output {
     http {
       url => "http://logstash.agent-logs.svc/"
       http_method => "post"
       format => "json_batch"
       headers => { "X-Agent-Token" => "<token>" }
     }
   }
   ```

## 檔案

```
k8s/optional/logstash/
├── kustomization.yaml       # kustomize Component（namespace 固定為 agent-logs）
├── logstash.yaml            # StatefulSet（PVC 放 persistent queue）+ Service + PDB + NetworkPolicy
├── config/
│   ├── logstash.yml         # persistent queue、DLQ、ECS v8
│   └── pipelines.yml        # 只載入 [0-9]*.conf，不含 image 內建的 logstash.conf
├── pipeline/
│   ├── 10-input.conf        # http input（port 8080，json codec）
│   ├── 20-filter.conf       # 呼叫 ruby script
│   └── 30-output.conf       # 先寫 registry，再寫 log
└── ruby/agent_logs.rb       # token → agent、白名單、artifact_id、registry 事件
```

## 本機測試

```bash
docker compose --profile logstash up -d
```

```bash
curl -X POST localhost:8090 -H 'X-Agent-Token: dev-token-agentb-000000' -H 'Content-Type: application/json' -d '{"message":"via logstash","ref":"http://fileserver/files/build.log"}'
```

compose 版的 output 設定在 `samples/logstash/30-output.local.conf`。因為本機 ES 沒開 security，它不帶 api_key 和 TLS，其他部分與 k8s 版相同。

### 驗證紀錄（docker compose）

- ✅ 正確的 token 寫進 `log-agentb`，`agent.name` 以 token 為準（呼叫端偽造的值會被覆寫）。
- ✅ http input 自動加上的欄位（`http`、`url`、`user_agent`、`host`、`event.original`）在寫入前已移除。
- ✅ 白名單擋下 `169.254.169.254`，以及 `fileserver@169.254.169.254` 這種 userinfo 繞過寫法。
- ✅ `artifact_id` 與 ingest-api 算出來的完全相同。同一個 URL 只有一筆 registry，重複的 409 由 Logstash 記一行 warning 後略過。
- ✅ Logstash 寫入的 registry 項目，worker 正常處理（下載成功或標成 `dead`）。
- ✅ token 錯誤的事件被丟棄，不會寫入 ES。
### 驗證紀錄（kind）

- ✅ StatefulSet 跑到 Ready，只載入 `10-`、`20-`、`30-` 這 3 個設定檔。
- ✅ 用 `ES_API_KEY_RAW`（`id:api_key` 格式）加上 ECK 的 CA，透過 TLS 寫入 ES。
- ✅ 正確的 token 寫進 `log-agentb`，白名單外的 ref 記錄在 `artifact_rejected_refs`，token 錯誤的事件被丟棄（呼叫端照樣收到 200）。
- ✅ 和 ingest-api 共用 `artifact-registry`：ingest-api 已經收過的 URL，Logstash 再送一次時拿到 409，registry 裡只有一筆紀錄。
