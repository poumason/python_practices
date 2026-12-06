"""Temporal 版 artifact worker 的設定，全部來自環境變數。

下載相關的變數（白名單、MinIO、大小上限…）與 artifact_worker 相同；
重試由 Temporal 負責，所以沒有 lease、batch、poll 這類設定。
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from artifact_temporal.models import DispatcherConfig, RetryConfig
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
    minio_manage_bucket: bool = True
    registry_index: str = REGISTRY_INDEX

    # --- Temporal
    temporal_address: str = "localhost:7233"
    temporal_namespace: str = "default"
    task_queue: str = "artifact-download"
    temporal_tls: bool = False
    temporal_tls_ca: str | None = None      # 自簽 CA 的路徑
    temporal_tls_cert: str | None = None    # mTLS client 憑證
    temporal_tls_key: str | None = None
    temporal_api_key: str | None = None     # Temporal Cloud / 有開 API key 驗證時
    start_dispatcher: bool = True           # 啟動時確保 dispatcher workflow 在跑

    # --- 執行
    concurrency: int = 8                    # 同時執行的 activity 數（= 同時下載數）
    dispatch_batch_size: int = 100
    dispatch_interval_seconds: int = 10     # 沒有積壓時多久檢查一次 pending
    max_attempts: int = 5
    backoff_base_seconds: int = 30
    backoff_max_seconds: int = 1800
    download_timeout_seconds: int = 120
    max_artifact_bytes: int = 500 * 1024 * 1024
    max_redirects: int = 3
    artifact_retention_days: int = 30
    cleanup_interval_seconds: int = 3600
    tmp_dir: str | None = None
    heartbeat_file: str = "/tmp/worker-heartbeat"

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            allowlist=Allowlist.parse(os.getenv("ARTIFACT_URL_ALLOWLIST", "")),
            minio_endpoint=os.getenv("MINIO_ENDPOINT", "localhost:9000"),
            minio_access_key=os.environ.get("MINIO_ACCESS_KEY", ""),
            minio_secret_key=os.environ.get("MINIO_SECRET_KEY", ""),
            minio_bucket=os.getenv("MINIO_BUCKET", "agent-artifacts"),
            minio_secure=env_bool("MINIO_SECURE", False),
            minio_manage_bucket=env_bool("MINIO_MANAGE_BUCKET", True),
            temporal_address=os.getenv("TEMPORAL_ADDRESS", "localhost:7233"),
            temporal_namespace=os.getenv("TEMPORAL_NAMESPACE", "default"),
            task_queue=os.getenv("TEMPORAL_TASK_QUEUE", "artifact-download"),
            temporal_tls=env_bool("TEMPORAL_TLS", False),
            temporal_tls_ca=os.getenv("TEMPORAL_TLS_CA") or None,
            temporal_tls_cert=os.getenv("TEMPORAL_TLS_CERT") or None,
            temporal_tls_key=os.getenv("TEMPORAL_TLS_KEY") or None,
            temporal_api_key=os.getenv("TEMPORAL_API_KEY") or None,
            start_dispatcher=env_bool("TEMPORAL_START_DISPATCHER", True),
            concurrency=int(os.getenv("WORKER_CONCURRENCY", "8")),
            dispatch_batch_size=int(os.getenv("DISPATCH_BATCH_SIZE", "100")),
            dispatch_interval_seconds=int(os.getenv("DISPATCH_INTERVAL_SECONDS", "10")),
            max_attempts=int(os.getenv("WORKER_MAX_ATTEMPTS", "5")),
            backoff_base_seconds=int(os.getenv("WORKER_BACKOFF_BASE_SECONDS", "30")),
            backoff_max_seconds=int(os.getenv("WORKER_BACKOFF_MAX_SECONDS", "1800")),
            download_timeout_seconds=int(float(os.getenv("DOWNLOAD_TIMEOUT_SECONDS", "120"))),
            max_artifact_bytes=int(os.getenv("MAX_ARTIFACT_BYTES", str(500 * 1024 * 1024))),
            max_redirects=int(os.getenv("MAX_REDIRECTS", "3")),
            artifact_retention_days=int(os.getenv("ARTIFACT_RETENTION_DAYS", "30")),
            cleanup_interval_seconds=int(os.getenv("CLEANUP_INTERVAL_SECONDS", "3600")),
            tmp_dir=os.getenv("DOWNLOAD_TMP_DIR") or None,
        )

    def retry_config(self) -> RetryConfig:
        return RetryConfig(
            max_attempts=self.max_attempts,
            initial_interval_seconds=self.backoff_base_seconds,
            max_interval_seconds=self.backoff_max_seconds,
            download_timeout_seconds=self.download_timeout_seconds,
        )

    def dispatcher_config(self) -> DispatcherConfig:
        return DispatcherConfig(
            task_queue=self.task_queue,
            batch_size=self.dispatch_batch_size,
            poll_interval_seconds=self.dispatch_interval_seconds,
            cleanup_interval_seconds=self.cleanup_interval_seconds if self.artifact_retention_days > 0 else 0,
            retry=self.retry_config(),
        )
