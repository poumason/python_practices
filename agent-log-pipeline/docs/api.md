# API（給 log provider）

## 用 Swagger UI 測試

打開 `http://<ingest-api>/docs`：

1. 按右上角 **Authorize**，填入 token（不用加 `Bearer ` 前綴），再按 Authorize。
2. 展開 `POST /v1/logs`，從 Examples 選一個範本（一筆、多筆、沒有 ref），修改後按 **Execute**。

Swagger UI 由 `swagger-ui-py` 提供，JS/CSS 都包在套件裡，由 ingest-api 自己提供，**不會連到任何 CDN**，所以在擋外網的環境也能用。OpenAPI 定義在 `/docs/swagger.json`。FastAPI 內建的 `/docs`、`/redoc` 已經關閉，因為它們會從 CDN 載入。

## `POST /v1/logs`

```http
POST /v1/logs
Authorization: Bearer <token>
Content-Type: application/json

[
  {"@timestamp": "2026-12-02T10:00:00Z", "message": "build finished", "ref": "http://minio.team-a.svc:9000/bucket/build.log"},
  {"message": "eval done", "ref": ["https://files.internal.example.com/agents/a.json", "https://files.internal.example.com/agents/b.json"]}
]
```

**請求格式**

- body 可以是一筆 JSON object，或 JSON array。預設每次最多 1,000 筆、5MB。
- `@timestamp`：可省略，省略時用伺服器收到的時間。
- `ref`：字串或字串陣列，放 artifact 的 URL。URL 必須在白名單內才會被下載。
- 其他欄位可以自由加，例如 `level`、`trace_id`、自訂物件。沒定義的字串欄位一律存成 `keyword`。
- 寫入的 index 一律是 `log-{token 對應的 agent}`，**由 token 決定，呼叫端無法指定**。`agent.name` 也會被覆寫成同一個值。

**Response**

```json
{
  "agent": "agenta",
  "index": "log-agenta",
  "accepted": 2,
  "failed": [],
  "artifacts": [
    {"artifact_id": "26b9…", "url": "http://minio.team-a.svc:9000/bucket/build.log", "status": "queued"}
  ],
  "rejected_refs": []
}
```

- `artifacts[].status`：
  - `queued`：已放進下載 queue。
  - `duplicate`：這個 URL 之前就收過，不會重複下載。
- `rejected_refs`：不在白名單內、不會被下載的 URL。log 本身照樣會存。

**HTTP 狀態碼**

| HTTP | 意思 | 呼叫端該做什麼 |
|---|---|---|
| 200 | 全部寫入 | — |
| 207 | 部分失敗 | 只重送 `failed` 裡 `retryable: true` 的那幾筆（`position` 是原陣列的索引） |
| 400 | 格式錯誤 | 修正後再送，**不要重試** |
| 401 | token 錯誤 | 確認 token |
| 413 | body 太大或筆數太多 | 分批送 |
| 422 | 有 ref 不在白名單（只在 `ON_DISALLOWED_REF=reject` 時） | 修正 ref |
| 429 / 503 | 太忙，或 ES 暫時無法使用 | **依 `Retry-After` 做指數退避重試** |

## `GET /healthz`、`GET /readyz`

給 k8s probe 用：
- `healthz`：只檢查 process 是否活著。
- `readyz`：會檢查 ES 連線。ES 連不到時回 503，pod 會被移出 Service，不再接收流量。

---

## 串接範例

### curl

```bash
curl -X POST https://agent-logs.example.com/v1/logs \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"message": "hello", "ref": "http://minio.team-a.svc:9000/bucket/a.log"}'
```

### Python（含重試）

```python
import time, httpx

def send_logs(logs: list[dict], token: str, url="http://ingest-api.agent-logs.svc/v1/logs"):
    pending = logs
    for attempt in range(6):
        r = httpx.post(url, json=pending, headers={"Authorization": f"Bearer {token}"}, timeout=30)
        if r.status_code == 200:
            return
        if r.status_code == 207:
            failed = [f for f in r.json()["failed"] if f["retryable"]]
            if not failed:
                return  # 剩下的是不可重試的錯誤（例如欄位格式），記錄後放棄
            pending = [pending[f["position"]] for f in failed]
        elif r.status_code in (429, 503):
            pass  # 整批重送
        else:
            r.raise_for_status()  # 400 / 401 / 413 / 422：不要重試
        time.sleep(min(int(r.headers.get("Retry-After", 1)) * 2 ** attempt, 60))
    raise RuntimeError("give up sending logs")
```

### Fluent Bit（`http` output）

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
