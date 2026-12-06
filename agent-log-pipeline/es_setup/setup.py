"""建立 ES 端需要的物件（可重複執行，結果相同）：

1. ILM policy        agent-logs-policy   rollover + 依天數刪除
2. Ingest pipeline   agent-logs          補 event.ingested（ES 收到的時間）
3. Index template    agent-logs          log-* 一律建成 data stream
4. 一般 index        artifact-registry   下載狀態（需要 update，所以不用 data stream）

用法：python -m es_setup.setup     （需要管理權限的 ES 帳號 / API key）
"""
from __future__ import annotations

import logging
import os
import sys
import time

from common.es import LOG_INDEX_PREFIX, REGISTRY_INDEX, make_sync_client

log = logging.getLogger("es_setup")

ILM_POLICY = os.getenv("LOG_ILM_POLICY", "agent-logs-policy")
PIPELINE = os.getenv("LOG_PIPELINE", "agent-logs")
TEMPLATE = os.getenv("LOG_INDEX_TEMPLATE", "agent-logs")

LOG_RETENTION_DAYS = int(os.getenv("LOG_RETENTION_DAYS", "30"))
ROLLOVER_MAX_AGE = os.getenv("LOG_ROLLOVER_MAX_AGE", "1d")
ROLLOVER_MAX_SHARD_SIZE = os.getenv("LOG_ROLLOVER_MAX_PRIMARY_SHARD_SIZE", "30gb")
LOG_REPLICAS = int(os.getenv("LOG_NUMBER_OF_REPLICAS", "1"))
REGISTRY_REPLICAS = int(os.getenv("REGISTRY_NUMBER_OF_REPLICAS", "1"))


def ilm_policy() -> dict:
    return {
        "phases": {
            "hot": {
                "actions": {
                    # 兩個條件先到先觸發；一定要有 max_age，量小的 agent 才會 rollover、才會被刪
                    "rollover": {
                        "max_age": ROLLOVER_MAX_AGE,
                        "max_primary_shard_size": ROLLOVER_MAX_SHARD_SIZE,
                    }
                }
            },
            # min_age 從 rollover 那一刻開始算 → 實際保留 = retention ~ retention + max_age
            "delete": {"min_age": f"{LOG_RETENTION_DAYS}d", "actions": {"delete": {}}},
        }
    }


def pipeline_processors() -> list[dict]:
    return [
        {"set": {"field": "event.ingested", "value": "{{{_ingest.timestamp}}}"}},
    ]


def log_template() -> dict:
    return {
        "settings": {
            "index.lifecycle.name": ILM_POLICY,
            "index.default_pipeline": PIPELINE,
            "index.number_of_shards": 1,
            "index.number_of_replicas": LOG_REPLICAS,
            "index.codec": "best_compression",
            "index.refresh_interval": "5s",
            # 欄位型別不合（例如數字欄位收到字串）時忽略該欄位，而不是整筆 log 寫入失敗
            "index.mapping.ignore_malformed": True,
            "index.mapping.total_fields.limit": 2000,
        },
        "mappings": {
            # 沒定義的字串欄位一律當 keyword（不產生 text + keyword 兩份，省空間）
            "dynamic_templates": [
                {
                    "strings_as_keyword": {
                        "match_mapping_type": "string",
                        "mapping": {"type": "keyword", "ignore_above": 1024},
                    }
                }
            ],
            "properties": {
                "@timestamp": {"type": "date"},
                "event": {"properties": {"ingested": {"type": "date"}}},
                "agent": {"properties": {"name": {"type": "keyword"}}},
                "message": {"type": "text"},
                "level": {"type": "keyword"},
                "ref": {"type": "keyword", "ignore_above": 8191},
                "artifact_ids": {"type": "keyword"},
                "artifact_rejected_refs": {"type": "keyword", "ignore_above": 8191},
            },
        },
    }


REGISTRY_SETTINGS = {
    "index.number_of_shards": 1,
    "index.number_of_replicas": REGISTRY_REPLICAS,
    "index.refresh_interval": "1s",
}

REGISTRY_MAPPINGS = {
    "dynamic": "strict",
    "properties": {
        # Logstash 備案寫入時一定會帶這兩個欄位；ingest-api 不會寫
        "@timestamp": {"type": "date"},
        "@version": {"type": "keyword"},
        "artifact_id": {"type": "keyword"},
        "url": {"type": "keyword", "ignore_above": 8191},
        "url_host": {"type": "keyword"},
        "agent": {"type": "keyword"},
        "source_index": {"type": "keyword"},
        "status": {"type": "keyword"},
        "attempts": {"type": "integer"},
        "first_seen_at": {"type": "date"},
        "updated_at": {"type": "date"},
        "next_attempt_at": {"type": "date"},
        "lease_until": {"type": "date"},
        "lease_owner": {"type": "keyword"},
        "last_error": {"type": "text"},
        "minio_bucket": {"type": "keyword"},
        "minio_key": {"type": "keyword"},
        "content_sha256": {"type": "keyword"},
        "content_type": {"type": "keyword"},
        "size_bytes": {"type": "long"},
        "done_at": {"type": "date"},
        # Temporal 版：對應的 workflow，方便從 registry 跳到 Temporal UI
        "workflow_id": {"type": "keyword"},
        "queued_at": {"type": "date"},
    },
}


def wait_for_es(es, timeout: float = 120) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            es.cluster.health(wait_for_status="yellow", timeout="5s")
            return
        except Exception as exc:  # noqa: BLE001 - 啟動時 ES 可能還沒好
            if time.monotonic() > deadline:
                raise
            log.info("waiting for elasticsearch: %s", exc)
            time.sleep(3)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    es = make_sync_client()
    wait_for_es(es)

    es.ilm.put_lifecycle(name=ILM_POLICY, policy=ilm_policy())
    log.info("ILM policy %s: delete after %sd", ILM_POLICY, LOG_RETENTION_DAYS)

    es.ingest.put_pipeline(
        id=PIPELINE,
        description="agent logs: add event.ingested",
        processors=pipeline_processors(),
    )
    log.info("ingest pipeline %s", PIPELINE)

    es.indices.put_index_template(
        name=TEMPLATE,
        index_patterns=[f"{LOG_INDEX_PREFIX}*"],
        data_stream={},
        # ES 內建 logs-*-* template 的 priority 是 100，設高一點避免被蓋掉
        priority=200,
        template=log_template(),
        meta={"managed_by": "agent-log-pipeline"},
    )
    log.info("index template %s -> %s* (data stream)", TEMPLATE, LOG_INDEX_PREFIX)

    if es.indices.exists(index=REGISTRY_INDEX):
        es.indices.put_mapping(index=REGISTRY_INDEX, properties=REGISTRY_MAPPINGS["properties"])
        log.info("registry index %s exists, mapping updated", REGISTRY_INDEX)
    else:
        es.indices.create(index=REGISTRY_INDEX, settings=REGISTRY_SETTINGS, mappings=REGISTRY_MAPPINGS)
        log.info("registry index %s created", REGISTRY_INDEX)
    return 0


if __name__ == "__main__":
    sys.exit(main())
