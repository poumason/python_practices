"""Temporal worker 進入點：python -m artifact_temporal

1. 連到 Temporal（公司既有的 server），在 task queue 上執行 workflow 與 activity。
2. 啟動時確保 dispatcher workflow 在跑（固定 ID，多個 pod 同時啟動也只會有一個）。
3. 收到 SIGTERM：停止接新的工作，等手上的 activity 做完（最多 graceful_shutdown_timeout）；
   沒做完的由 Temporal 在 heartbeat timeout 後改派給其他 worker。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time
from datetime import timedelta
from pathlib import Path

import httpx
from temporalio.client import Client, TLSConfig
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.worker import Worker

from artifact_temporal.activities import ArtifactActivities
from artifact_temporal.config import Settings
from artifact_temporal.models import DISPATCHER_WORKFLOW, DISPATCHER_WORKFLOW_ID
from artifact_temporal.workflows import ArtifactDispatcherWorkflow, ArtifactDownloadWorkflow
from artifact_worker.storage import MinioStorage
from common.es import make_async_client

log = logging.getLogger("artifact_temporal")


async def connect(s: Settings) -> Client:
    tls: TLSConfig | bool = False
    if s.temporal_tls or s.temporal_tls_cert or s.temporal_tls_ca:
        read = lambda p: Path(p).read_bytes() if p else None  # noqa: E731
        tls = TLSConfig(
            server_root_ca_cert=read(s.temporal_tls_ca),
            client_cert=read(s.temporal_tls_cert),
            client_private_key=read(s.temporal_tls_key),
        )
    return await Client.connect(
        s.temporal_address, namespace=s.temporal_namespace, tls=tls, api_key=s.temporal_api_key,
    )


async def ensure_dispatcher(client: Client, s: Settings) -> bool:
    """dispatcher 不在跑就建立。回傳 True 表示這次有建立。"""
    try:
        await client.start_workflow(
            DISPATCHER_WORKFLOW, s.dispatcher_config(), id=DISPATCHER_WORKFLOW_ID, task_queue=s.task_queue,
        )
    except WorkflowAlreadyStartedError:
        return False
    log.info("started dispatcher workflow %s", DISPATCHER_WORKFLOW_ID)
    return True


async def keep_dispatcher_running(client: Client, s: Settings, interval: float = 60.0) -> None:
    """定期確認 dispatcher 還在（被 Terminate 或意外結束時自動補上）。"""
    while True:
        try:
            await ensure_dispatcher(client, s)
        except Exception:  # noqa: BLE001 - Temporal 暫時連不上：下一輪再試
            log.exception("failed to ensure dispatcher workflow")
        await asyncio.sleep(interval)


def build_worker(client: Client, s: Settings, activities: ArtifactActivities) -> Worker:
    return Worker(
        client,
        task_queue=s.task_queue,
        workflows=[ArtifactDownloadWorkflow, ArtifactDispatcherWorkflow],
        activities=activities.all(),
        max_concurrent_activities=s.concurrency,
        graceful_shutdown_timeout=timedelta(seconds=60),
    )


async def _write_heartbeat_file(path: str) -> None:
    """給 k8s livenessProbe 用：event loop 卡住時這個檔案就不會再更新。"""
    while True:
        with contextlib.suppress(OSError):
            Path(path).write_text(str(int(time.time())))
        await asyncio.sleep(30)


async def amain() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("elastic_transport").setLevel(logging.WARNING)  # dispatcher 每幾秒查一次 ES，太吵
    s = Settings.from_env()
    if not s.allowlist.entries:
        log.warning("ARTIFACT_URL_ALLOWLIST is empty: every artifact will be marked dead")

    storage = MinioStorage(endpoint=s.minio_endpoint, access_key=s.minio_access_key,
                           secret_key=s.minio_secret_key, secure=s.minio_secure, bucket=s.minio_bucket)
    if s.minio_manage_bucket:
        await storage.ensure_bucket(s.artifact_retention_days)

    client = await connect(s)
    es = make_async_client()
    # follow_redirects=False：redirect 由 fetcher 自己處理，才能每一跳都檢查白名單
    http = httpx.AsyncClient(follow_redirects=False, timeout=httpx.Timeout(30.0, connect=10.0),
                             headers={"User-Agent": "artifact-temporal-worker/1.0"})
    activities = ArtifactActivities(s, es=es, storage=storage, http=http, client=client)
    worker = build_worker(client, s, activities)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    background = [asyncio.create_task(_write_heartbeat_file(s.heartbeat_file))]
    log.info("temporal worker started: address=%s namespace=%s task_queue=%s allowlist=%s concurrency=%d",
             s.temporal_address, s.temporal_namespace, s.task_queue, s.allowlist.entries, s.concurrency)
    try:
        async with worker:
            if s.start_dispatcher:
                background.append(asyncio.create_task(keep_dispatcher_running(client, s)))
            await stop.wait()
            log.info("shutting down, waiting for running activities")
    finally:
        for task in background:
            task.cancel()
        await http.aclose()
        await es.close()


def main() -> None:
    asyncio.run(amain())


if __name__ == "__main__":
    main()
