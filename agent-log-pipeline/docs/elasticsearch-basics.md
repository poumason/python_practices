# Elasticsearch 基礎：data stream 與 ILM

給不熟 Elasticsearch 的人看，說明本專案用到的兩個核心概念。

---

## Data stream 是什麼

**Data stream 是 ES 內建的「自動換新 index」機制。** 你對外只看到一個名稱，背後由 ES 自動建立、切換、刪除很多個實際的 index。

```
          寫入、查詢都只用這個名稱
                     │
                log-agenta                      ← data stream
                     │
     ┌───────────────┼────────────────┐
     ▼               ▼                ▼
.ds-log-agenta-   .ds-log-agenta-   .ds-log-agenta-   ← 背後真正的 index（ES 自動建立）
2026.12.01-000001 2026.12.02-000002 2026.12.03-000003
  (舊，唯讀)        (舊，唯讀)         (目前寫入中)
```

可以把它想成一本**活頁筆記本**：
- 你只管往最後一頁寫。
- 寫滿了，它會自動加一頁新的。
- 太舊的頁會自動被撕掉。
- 翻閱時是整本一起看。

**限制**：data stream 是為「只會新增、幾乎不修改」的時間序列資料設計的，例如 log 和 metrics。

| 規定 | 本專案怎麼處理 |
|---|---|
| 每筆資料都要有 `@timestamp` | ingest-api 自動補上 |
| 只能新增（`create`），不能用同一個 id 覆蓋 | ingest-api 一律用 `create` 寫入 |
| 修改或刪除單筆很麻煩 | 需要更新狀態的下載紀錄另外放在一般 index `artifact-registry` |

**一定要先建 index template**：ES 是靠 index template 的名稱規則，來判斷「這個名稱要建成 data stream」。如果 template 還沒建好就寫入 `log-agenta`，ES 會把它建成一般 index，之後只能刪掉重建。

---

## ILM 是什麼

**ILM（Index Lifecycle Management）是 index 的生命週期政策。** 它決定兩件事：什麼時候換新的 index（rollover），以及什麼時候刪除舊的 index。

本專案的政策 `agent-logs-policy`：

```
hot：   寫入中。超過 1 天或 30GB（先到先觸發）就 rollover，換一個新的 index 來寫
delete：rollover 之後滿 LOG_RETENTION_DAYS 天，就刪除整個 index
```

### 會刪到正在寫的 log 嗎？

**不會**，原因有兩個：
1. 刪除的倒數從 **rollover 那一刻**才開始計算。還在寫入的 index 尚未 rollover，所以倒數還沒開始。
2. ES 不允許刪除 data stream 目前正在寫入的 index。

### 實際會保留幾天？

刪除是以整個 index 為單位，所以實際保留天數是一個**區間**：

```
rollover 1 天、delete 7 天：

Day 0        Day 1                        Day 8
 │────────────│────────────────────────────│
 [ 000001 寫入中 ]
              ↑ rollover：000001 變成唯讀，開始倒數 7 天
                                           ↑ 000001 被刪除

Day 0 寫入的資料保留 8 天；Day 0.99 寫入的資料保留約 7 天。
```

**實際保留天數 = delete 天數 ～ delete 天數 + rollover 週期。** 想要「至少保留 N 天」，就把 delete 設成 N。

### 為什麼 rollover 一定要設 `max_age`

如果只設 `max_primary_shard_size: 30gb`，量很小的 agent 永遠寫不到 30GB，結果會是：
- 永遠不會 rollover，
- 刪除倒數永遠不會開始，
- 資料**永遠不會被刪掉**。

所以兩個條件都要設，先到先觸發。

**注意**：ILM 預設每 10 分鐘才檢查一次，所以 rollover 和刪除都不會精準發生在設定的時間點，這是正常的。

---

## 常用查詢

```bash
# 列出所有 data stream，以及它背後的 index
GET _data_stream/log-*

# 查某個 index 目前處於 ILM 的哪個階段
GET log-agenta/_ilm/explain

# 查單一 agent 的 log
GET log-agenta/_search?q=message:error

# 一次查所有 agent
GET log-*/_search?q=level:error

# 手動 rollover（測試用）
POST log-agenta/_rollover
```
