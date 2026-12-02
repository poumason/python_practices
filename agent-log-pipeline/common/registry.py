"""artifact-registry：每個 artifact URL 一筆文件，同時是「持久化的下載 queue」。

狀態流轉：

    pending ──claim──▶ downloading ──成功──▶ done
       ▲                   │
       │                   ├─暫時性錯誤（5xx、逾時）──▶ failed ──(next_attempt_at 到了)──▶ 再被 claim
       │                   └─永久性錯誤（4xx、超過大小、不在白名單）或重試用完──▶ dead
       └── downloading 但 lease 過期（worker 掛掉）也會被重新 claim
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone

PENDING = "pending"
DOWNLOADING = "downloading"
DONE = "done"
FAILED = "failed"
DEAD = "dead"


def artifact_id(url: str) -> str:
    """同一個 URL 永遠得到同一個 id → 用 op_type=create 天然去重。"""
    return hashlib.sha256(url.strip().encode("utf-8")).hexdigest()


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_registry_doc(*, url: str, agent: str, source_index: str, now: datetime) -> dict:
    from urllib.parse import urlsplit

    ts = iso(now)
    return {
        "artifact_id": artifact_id(url),
        "url": url.strip(),
        "url_host": (urlsplit(url.strip()).hostname or "").lower(),
        "agent": agent,
        "source_index": source_index,
        "status": PENDING,
        "attempts": 0,
        "first_seen_at": ts,
        "updated_at": ts,
        "next_attempt_at": ts,
    }
