"""artifact-worker 設定，全部來自環境變數。"""
from __future__ import annotations

import os
import socket
from dataclasses import dataclass

from common.allowlist import Allowlist
from common.es import REGISTRY_INDEX, env_bool


@dataclass(frozen=True)
class Settings:
    allowlist: Allowlist
    minio_endpoint: str
    minio_access_key: str
    minio_secret_key: str
    minio_bucket: str = "agent-artifacts"
    minio_secure: bool = False
    minio_manage_bucket: bool = True  # 啟動時建立 bucket 並設定 lifecycle（需要較高權限）
    registry_index: str = REGISTRY_INDEX
    worker_id: str = "worker"
    batch_size: int = 20
    concurrency: int = 8
    poll_interval_seconds: float = 2.0
    lease_seconds: int = 300
    max_attempts: int = 5
    backoff_base_seconds: int = 30
    backoff_max_seconds: int = 1800
    download_timeout_seconds: float = 120.0
    max_artifact_bytes: int = 500 * 1024 * 1024
    max_redirects: int = 3
    artifact_retention_days: int = 30  # MinIO lifecycle + registry 清理；0 = 不清
    cleanup_interval_seconds: int = 3600
    tmp_dir: str | None = None
    heartbeat_file: str = "/tmp/worker-heartbeat"

    @classmethod
    def from_env(cls) -> "Settings":
        s = cls(
            allowlist=Allowlist.parse(os.getenv("ARTIFACT_URL_ALLOWLIST", "")),
            minio_endpoint=os.getenv("MINIO_ENDPOINT", "localhost:9000"),
            minio_access_key=os.environ.get("MINIO_ACCESS_KEY", ""),
            minio_secret_key=os.environ.get("MINIO_SECRET_KEY", ""),
            minio_bucket=os.getenv("MINIO_BUCKET", "agent-artifacts"),
            minio_secure=env_bool("MINIO_SECURE", False),
            minio_manage_bucket=env_bool("MINIO_MANAGE_BUCKET", True),
            worker_id=os.getenv("HOSTNAME") or socket.gethostname(),
            batch_size=int(os.getenv("WORKER_BATCH_SIZE", "20")),
            concurrency=int(os.getenv("WORKER_CONCURRENCY", "8")),
            poll_interval_seconds=float(os.getenv("WORKER_POLL_INTERVAL_SECONDS", "2")),
            lease_seconds=int(os.getenv("WORKER_LEASE_SECONDS", "300")),
            max_attempts=int(os.getenv("WORKER_MAX_ATTEMPTS", "5")),
            backoff_base_seconds=int(os.getenv("WORKER_BACKOFF_BASE_SECONDS", "30")),
            backoff_max_seconds=int(os.getenv("WORKER_BACKOFF_MAX_SECONDS", "1800")),
            download_timeout_seconds=float(os.getenv("DOWNLOAD_TIMEOUT_SECONDS", "120")),
            max_artifact_bytes=int(os.getenv("MAX_ARTIFACT_BYTES", str(500 * 1024 * 1024))),
            max_redirects=int(os.getenv("MAX_REDIRECTS", "3")),
            artifact_retention_days=int(os.getenv("ARTIFACT_RETENTION_DAYS", "30")),
            cleanup_interval_seconds=int(os.getenv("CLEANUP_INTERVAL_SECONDS", "3600")),
            tmp_dir=os.getenv("DOWNLOAD_TMP_DIR") or None,
        )
        if s.download_timeout_seconds + 30 > s.lease_seconds:
            raise ValueError("WORKER_LEASE_SECONDS must exceed DOWNLOAD_TIMEOUT_SECONDS by >= 30s")
        return s
