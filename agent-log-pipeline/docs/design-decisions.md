# 設計決策

本文整理規劃階段討論過的問題、當時的選項，以及最後的決定和理由。日後要調整架構時，可以先回來看當初為什麼這樣選。

- [原始需求](#原始需求)
- [1. Index 怎麼切：data stream，不是每天一個 index](#1-index-怎麼切data-stream不是每天一個-index)
- [2. Artifact 下載：不能在 ES 裡觸發，改由服務處理](#2-artifact-下載不能在-es-裡觸發改由服務處理)
- [3. 入口：自己寫 ingest-api，不用 Logstash](#3-入口自己寫-ingest-api不用-logstash)
- [4. 兩個 service 分開部署](#4-兩個-service-分開部署)
- [5. 下載 queue 放在 ES 的 artifact-registry](#5-下載-queue-放在-es-的-artifact-registry)
- [6. 寫入順序與回應語意](#6-寫入順序與回應語意)
- [7. 來源網址白名單](#7-來源網址白名單)
- [8. Elasticsearch：3 節點 HA 與容量](#8-elasticsearch3-節點-ha-與容量)

---

## 原始需求

1. 每個 agent 有獨立的 index（例如 `{agent}-yyyy-mm-dd`），方便查詢單一 agent 的 log。
2. log 的 `ref` 欄位放的是 artifact 的 URL（來源可能是 MinIO 或內部 file service），每筆 log 進來時，要把 artifact 下載到自己的 MinIO。
3. 環境是 k8s，ES 有 3 個 pod 做 HA，擔心效能與儲存空間。
4. log 由其他團隊主動送過來，對方**只會用 HTTP POST**。

---

## 1. Index 怎麼切：data stream，不是每天一個 index

**原本的想法**：每個 agent 每天一個 index，例如 `agenta-2026-12-02`。

**問題：shard 會爆量。**
- 每個 index 至少 2 個 shard（1 primary + 1 replica）。
- 以 20 個 agent、保留 90 天來算：20 × 90 × 2 = 3,600 個 shard，平均每個節點 1,200 個。這已經超過預設上限 `cluster.max_shards_per_node=1000`。
- 大部分 agent 的 log 量不大，每天的 index 可能只有幾 MB，這種小 shard 很浪費 heap。官方建議每個 shard 在 10–50GB 左右。

**決定：每個 agent 一個 data stream，命名為 `log-{agent}`。**

Data stream 對外只有一個名稱，寫入和查詢都用它，ES 會在背後自動建立、切換、刪除實際的 index（`.ds-log-agenta-2026.12.02-000001`……）。

| 原本自己切 index | data stream |
|---|---|
| 寫入端要自己算日期 | 永遠寫 `log-agenta` |
| 查詢要用 `agenta-*` | 查 `log-agenta` |
| 刪舊資料要自己寫 cron | ILM 自動刪除 |
| 每天固定一個 index，量小也一樣 | 依大小或時間 rollover，量小的 agent 可以一個 index 用很多天 |

**細節**

- **命名規則**：
  - 全小寫。
  - agent 名稱只能用 `[a-z0-9_.]`，**不能用 `-`**，避免查 `log-order*` 時連 `log-order-bot` 一起查到。
  - 用 `log-` 而不是 `logs-`，以避開 ES 內建的 `logs-*-*` template。我們自己的 template priority 設為 200，比內建的 100 高。
- **必須先建 index template 再寫入**：
  - template 還沒建好就寫入，ES 會把 `log-xxx` 建成一般 index，之後只能刪掉重建。
  - 所以 k8s 部署時，兩個服務都有一個 initContainer，等 es-setup 完成才啟動。
- **寫入方式**：data stream 只接受新增（`create`），每筆一定要有 `@timestamp`。ingest-api 會自動補上這兩件事，呼叫端不用處理。

### ILM 刪除的語意

- **正在寫入的 index 不會被刪。** 刪除倒數從 rollover 那一刻才開始計算，而且 ES 不允許刪除 data stream 目前的 write index。
- **實際保留天數是一個區間**，等於 `delete 天數` 到 `delete 天數 + rollover 週期`。
  - 例如 rollover 設 1 天、delete 設 30 天，資料會保留 30～31 天。
- **rollover 一定要設 `max_age`。** 只設大小（例如 30GB）的話，量小的 agent 永遠寫不滿，永遠不會 rollover，資料也就永遠不會被刪。

目前的設定：rollover 為 `1d` 或 `30gb`（先到先觸發），delete 為 `LOG_RETENTION_DAYS`（預設 30 天）。

---

## 2. Artifact 下載：不能在 ES 裡觸發，改由服務處理

**曾經考慮的作法**：讓 ES 的 ingest pipeline 偵測到 `ref` 時，去呼叫我們的 download service。

**行不通的原因**：

- ingest pipeline 的 processor 都只能在 ES 內部處理文件。`script` processor 用的 Painless 跑在 sandbox 裡，**不能發 HTTP 請求**。
- `inference` processor 雖然能呼叫外部服務，但它是設計來產生 embedding 的。拿來觸發下載會：
  - **卡住寫入**：每筆 log 都要等下載服務回應。
  - **連帶失敗**：下載服務掛掉時，log 也寫不進去。
- ES 沒有 CDC，也就是沒有「資料寫入時通知外部」的機制。Watcher 可以定時查詢並呼叫 webhook，但需要付費授權，本質上也還是輪詢。

**比較過的方案**：

| 方案 | 說明 | 結果 |
|---|---|---|
| A. Kafka 架構 | agent → gateway → Kafka → (寫 ES / 下載 worker) | 功能最完整，但要多維護 Kafka，**太複雜** |
| B. 輪詢 ES | agent 直接寫 ES；下載服務定期查詢有 `ref` 的新 log | 不用額外元件，但有輪詢延遲，presigned URL 可能來不及下載；agent 直接寫 ES 也難以控管 |
| **C. 自己的入口服務** | agent → ingest-api → ES；下載交給 worker | ✅ **採用**：比 B 即時、權限可控，又比 A 簡單 |

---

## 3. 入口：自己寫 ingest-api，不用 Logstash

對方只會用 HTTP POST，所以比較了「自己寫 ingest-api」和「用 Logstash 的 http input」：

| 需求 | 自己寫 ingest-api | Logstash |
|---|---|---|
| 每個團隊一個 token，綁定只能寫自己的 `log-{agent}` | ✅ | ⚠️ 要靠 ruby filter；而且 http input **會丟掉 `Authorization` header**，只能改用自訂 header |
| token 錯誤時回 401 | ✅ | ❌ 收到就回 200，事件之後才會被丟掉，呼叫端不會知道 |
| 告訴呼叫端哪些 ref 被白名單擋下 | ✅ `rejected_refs` | ❌ |
| 逐筆回報寫入結果（207、哪幾筆可重試） | ✅ | ❌ |
| 不掉資料 | ✅ ES 確認後才回 200 | ⚠️ 要開 persistent queue，需要 PVC，所以要用 StatefulSet |
| 維運 | 無狀態 Deployment、Python 約 300 行 | JVM（heap 約 1GB 起跳）、PVC、plugin 版本管理，ruby filter 不好測試 |
| **下載 artifact** | ❌ 本來就要另外寫 worker | ❌ **一樣要另外寫 worker**（Logstash 的 http filter 是同步阻塞的，也沒有上傳檔案到 MinIO 的 output） |

**決定：自己寫 ingest-api。**

關鍵在最後一列：不管入口用什麼，artifact-worker 都得自己寫。加了 Logstash，**自己寫的服務一個都沒少，反而多了一套 JVM 服務要顧**。

**Logstash 作為備案**：只有在某個團隊不能用 POST、只能用 Beats 送 log 時才啟用。設定都已經準備好，見 [logstash-alternative.md](logstash-alternative.md)。它寫入同樣的 `log-{agent}` 和 `artifact-registry`，所以 artifact-worker 完全不用改。

---

## 4. 兩個 service 分開部署

ingest-api 和 artifact-worker 是**兩個獨立的 Deployment**，不是同一個 Pod 裡的兩個容器（sidecar）。

| 考量 | 分開部署 | 放在同一個 Pod |
|---|---|---|
| 安全隔離 | ingest-api 沒有 MinIO 帳密、不能連外；worker 不收任何連入。NetworkPolicy 可以各自設定 | 共用網路，NetworkPolicy 只能一起設，等於 ingest-api 也能連到 artifact 來源 |
| 擴展 | 收 log 和下載的量可以各自調整 | 只能一起增減 |
| 資源干擾 | 下載大檔不會影響收 log | 搶同一個 Pod 的資源，下載量大時可能被 OOM 或驅逐 |
| 故障影響 | worker 掛了，log 照收，待下載的項目留在 queue 等它恢復 | 連帶讓整個 Pod 不健康 |

兩者之間**不直接溝通**，只透過 ES 的 `artifact-registry` 交接，所以放在同一個 Pod 也換不到 localhost 通訊的好處。

---

## 5. 下載 queue 放在 ES 的 artifact-registry

**問題**：如果用記憶體當 queue（例如 `asyncio.Queue`），pod 重啟時，還沒下載的項目就會消失。

**決定**：`artifact-registry` 這個 index 同時就是持久化的 queue，不需要另外架 Redis 或 Kafka。

- **去重**：`_id = sha256(url)`，寫入時用 `op_type=create`。同一個 URL 第二次進來會得到 409，代表已經在 queue 裡了。
- **多個 worker 不會重複處理**：
  - worker 先用 ES 的樂觀鎖（`if_seq_no` / `if_primary_term`）把狀態改成 `downloading`，這個動作叫「認領」。
  - 搶輸的 worker 會拿到 409，直接跳過。
- **worker 掛掉時的恢復**：認領時會寫入 `lease_until`。worker 掛掉後 lease 會過期，其他 worker 就能重新認領。
- **用一般 index，不用 data stream**：因為狀態需要更新（update），data stream 是 append-only，不適合。
- **log 和 artifact 的關聯**：log 文件上有 `artifact_ids` 欄位，用它就能查到對應的 registry 文件，以及檔案在 MinIO 的位置。

狀態流轉：

```
pending ──認領──▶ downloading ──成功──▶ done
   ▲                  │
   │                  ├─ 暫時性錯誤（5xx、408、429、逾時、MinIO 錯誤）──▶ failed ─(退避時間到)─▶ 重新認領
   │                  └─ 永久性錯誤（其他 4xx、超過大小、白名單外、重試用完）──▶ dead
   └── downloading 但 lease 過期（worker 掛掉）→ 由其他 worker 重新認領
```

`403` 視為永久錯誤，因為最常見的原因是 presigned URL 已過期，重試也沒有用。

---

## 6. 寫入順序與回應語意

1. **先寫 registry，再寫 log。**
   - registry 寫入失敗就回 503，這時 log 一筆都還沒寫，呼叫端整批重送即可。
   - 如果順序反過來，就可能出現「log 上有 `artifact_ids`，卻永遠沒人去下載」的情況。
2. **ES 確認寫入後才回 200。** 不在記憶體裡緩衝，所以 pod 重啟不會掉資料。
3. **逐筆檢查 bulk 的結果。** 部分失敗時回 207，並標示每一筆失敗是否 `retryable`。
4. **背壓**：
   - 每個 pod 同時處理的請求數有上限，超過就回 429。
   - body 大小和每次的筆數也有上限，超過回 413。

---

## 7. 來源網址白名單

- **設定方式**：放在環境變數 `ARTIFACT_URL_ALLOWLIST`，因為來源網址隨時可能會改。
  - k8s：放在 kustomize 的 `configMapGenerator`。修改後重新 apply，ConfigMap 名稱就會改變（帶有內容 hash），兩個 Deployment 會**自動滾動更新**。
- **兩層檢查**：
  - ingest-api：白名單外的 URL 不會進 queue。
  - worker：下載時再檢查一次，**每一次 redirect 也會檢查**。所以白名單縮小後，已經在 queue 裡的舊項目也會被擋下。
- **防 SSRF**：
  - 清單是空的就全部拒絕。
  - 只允許 `http` / `https`。
  - 拒絕帶帳密的 URL（`http://allowed@evil/` 這種寫法）。
  - 路徑會先 decode 再正規化，`../` 或 `%2e%2e` 都繞不過路徑前綴的限制。
- **第二道防線**：NetworkPolicy 限制 worker 只能連到 ES、自己的 MinIO、artifact 來源，以及 DNS。

---

## 8. Elasticsearch：3 節點 HA 與容量

**3 個節點能提供 HA，但解決不了效能和儲存空間的問題。**

- **HA 的條件**：
  - 3 個節點都兼任 master、data、ingest，可以容忍 1 個節點掛掉。
  - 3 個 pod 必須分散在不同的 k8s node 上（required anti-affinity）。
  - ECK 會自動建立 PDB，一次最多停 1 個節點。
- **容量估算**：
  ```
  需要的磁碟 = 每日原始 log 量 × (1 + replica 數) × 1.1 × 保留天數 ÷ 0.85
  ```
  例如每天 50GB、replica 1、保留 30 天，大約需要 3.9TB，平均每個節點 1.3TB。
- **節省空間的設定**：
  - `best_compression`。
  - 沒定義的字串欄位一律存成 `keyword`，不會產生 text + keyword 兩份。
  - ILM 自動刪除舊資料。
  - 之後可以考慮把 snapshot 存到 MinIO 的 S3 repository（基本授權就能用）。
- **效能相關設定**：
  - 使用 SSD 或高 IOPS 的 storage class。
  - JVM heap 會依 memory limit 自動設成約 50%，上限 31GB。
  - `refresh_interval: 5s`。
  - 每次都用 bulk 寫入。
- **artifact 檔案的保留**：MinIO 的 lifecycle（`ARTIFACT_RETENTION_DAYS`）要和 log 的保留天數對齊，避免 log 已經刪了、檔案還留著。
