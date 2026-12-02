"""上傳到自己的 MinIO。minio-py 是同步 API，用 asyncio.to_thread 包起來。"""
from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import unquote, urlsplit

log = logging.getLogger("artifact_worker.storage")

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def object_key(*, agent: str, first_seen_at: str, artifact_id: str, url: str) -> str:
    """{agent}/{YYYY}/{MM}/{DD}/{artifact_id}/{檔名}

    以 agent 開頭：方便依 agent 設定權限或 lifecycle；artifact_id 保證唯一，檔名只是方便人看。
    """
    day = (first_seen_at or "")[:10].replace("-", "/") or "unknown"
    name = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    name = _SAFE.sub("_", name).strip("._")[:128] or "artifact"
    return f"{agent}/{day}/{artifact_id}/{name}"


class MinioStorage:
    def __init__(self, *, endpoint: str, access_key: str, secret_key: str, secure: bool, bucket: str):
        from minio import Minio

        self.bucket = bucket
        self._client = Minio(endpoint, access_key=access_key, secret_key=secret_key, secure=secure)

    async def ensure_bucket(self, retention_days: int) -> None:
        await asyncio.to_thread(self._ensure_bucket, retention_days)

    def _ensure_bucket(self, retention_days: int) -> None:
        from minio.commonconfig import ENABLED, Filter
        from minio.lifecycleconfig import Expiration, LifecycleConfig, Rule

        if not self._client.bucket_exists(self.bucket):
            self._client.make_bucket(self.bucket)
            log.info("created bucket %s", self.bucket)
        if retention_days > 0:
            # 與 ES 的 log 保留天數對齊，避免 log 刪了檔案還在
            self._client.set_bucket_lifecycle(
                self.bucket,
                LifecycleConfig([
                    Rule(ENABLED, rule_filter=Filter(prefix=""), rule_id="expire-artifacts",
                         expiration=Expiration(days=retention_days)),
                ]),
            )
            log.info("bucket %s lifecycle: expire after %sd", self.bucket, retention_days)

    async def put_file(self, *, key: str, path: str, content_type: str, metadata: dict[str, str]) -> None:
        await asyncio.to_thread(
            self._client.fput_object, self.bucket, key, path,
            content_type=content_type, metadata=metadata,
        )
