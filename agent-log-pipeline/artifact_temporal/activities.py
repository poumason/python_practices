"""Temporal activity：所有對外的動作（ES、下載、MinIO、建立 workflow）都在這裡。

activity 可能被重試多次，所以每一個都要能安全地重複執行：
- 更新 registry：寫入的內容固定，重複寫結果相同。
- 上傳 MinIO：同一個 artifact 的 object key 固定，重複上傳只是覆寫成相同內容。
- 建立 workflow：workflow ID 固定，重複建立會拿到 WorkflowAlreadyStartedError，直接略過。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from datetime import datetime, timezone

from elasticsearch import ConflictError, NotFoundError
from temporalio import activity
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError

from artifact_temporal.config import Settings
from artifact_temporal.models import (
    CLEANUP_REGISTRY,
    DISPATCH_PENDING,
    DOWNLOAD_AND_STORE,
    DOWNLOAD_WORKFLOW,
    MARK_DEAD,
    MARK_DONE,
    MARK_DOWNLOADING,
    PERMANENT_ERROR_TYPE,
    ArtifactInput,
    DispatcherConfig,
    MarkDeadInput,
    MarkDoneInput,
    StoredArtifact,
    download_workflow_id,
)
from artifact_worker.fetcher import PermanentError, fetch_to_file
from artifact_worker.storage import object_key
from common import registry as R

log = logging.getLogger("artifact_temporal")


def _now() -> str:
    return R.iso(datetime.now(timezone.utc))


class ArtifactActivities:
    def __init__(self, settings: Settings, *, es, storage, http, client: Client | None):
        self.s = settings
        self.es = es
        self.storage = storage
        self.http = http
        self.client = client

    def all(self) -> list:
        return [self.dispatch_pending, self.cleanup_registry, self.mark_downloading,
                self.download_and_store, self.mark_done, self.mark_dead]

    # ---------- dispatcher ----------
    @activity.defn(name=DISPATCH_PENDING)
    async def dispatch_pending(self, cfg: DispatcherConfig) -> int:
        """把 registry 裡 status=pending 的項目各建立一個下載 workflow，然後標成 queued。

        先建立 workflow 再改 registry：中間掛掉的話，下一輪會再建立一次，
        但 workflow ID 固定，Temporal 會擋掉重複的，不會下載兩次。
        """
        resp = await self.es.search(
            index=self.s.registry_index,
            query={"term": {"status": R.PENDING}},
            sort=[{"first_seen_at": "asc"}],
            size=cfg.batch_size,
            seq_no_primary_term=True,
        )
        hits = resp["hits"]["hits"]
        for i, hit in enumerate(hits):
            aid = hit["_id"]
            agent = hit["_source"].get("agent") or "unknown"
            wid = download_workflow_id(agent, aid)
            try:
                await self.client.start_workflow(
                    DOWNLOAD_WORKFLOW,
                    ArtifactInput(artifact_id=aid, agent=agent, retry=cfg.retry),
                    id=wid,
                    task_queue=cfg.task_queue,
                    # 之前跑完的（done / dead）被手動改回 pending 時，允許用同一個 ID 再跑一次
                    id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                )
            except WorkflowAlreadyStartedError:
                pass  # 已經在跑：只補上 registry 的狀態
            try:
                # 條件更新：workflow 已經跑得比我們快（改成 downloading / done）就不要蓋回 queued
                await self.es.update(
                    index=self.s.registry_index, id=aid,
                    if_seq_no=hit["_seq_no"], if_primary_term=hit["_primary_term"],
                    doc={"status": R.QUEUED, "workflow_id": wid, "queued_at": _now(), "updated_at": _now()},
                )
            except (ConflictError, NotFoundError):
                pass
            activity.heartbeat(i)
        if hits:
            log.info("dispatched %d artifact workflows", len(hits))
        return len(hits)

    @activity.defn(name=CLEANUP_REGISTRY)
    async def cleanup_registry(self) -> int:
        if self.s.artifact_retention_days <= 0:
            return 0
        resp = await self.es.delete_by_query(
            index=self.s.registry_index, conflicts="proceed", wait_for_completion=True,
            query={"bool": {"filter": [
                {"terms": {"status": [R.DONE, R.DEAD]}},
                {"range": {"updated_at": {"lt": f"now-{self.s.artifact_retention_days}d"}}},
            ]}},
        )
        deleted = int(resp.get("deleted", 0))
        if deleted:
            log.info("cleanup: removed %d old registry entries", deleted)
        return deleted

    # ---------- 單一 artifact 的步驟 ----------
    @activity.defn(name=MARK_DOWNLOADING)
    async def mark_downloading(self, inp: ArtifactInput) -> None:
        info = activity.info()
        await self._update(inp.artifact_id, {
            "status": R.DOWNLOADING,
            "workflow_id": info.workflow_id,
            "last_error": None,
            "updated_at": _now(),
        })

    @activity.defn(name=DOWNLOAD_AND_STORE)
    async def download_and_store(self, inp: ArtifactInput) -> StoredArtifact:
        """下載到暫存檔 → 上傳 MinIO。兩步放在同一個 activity：暫存檔只存在這個 pod 上。"""
        attempt = activity.info().attempt
        try:
            src = (await self.es.get(index=self.s.registry_index, id=inp.artifact_id))["_source"]
        except NotFoundError:
            raise ApplicationError("registry entry not found", type=PERMANENT_ERROR_TYPE, non_retryable=True)
        url = src["url"]

        heartbeat = asyncio.create_task(_heartbeat_forever())
        fetched = None
        try:
            fetched = await fetch_to_file(
                self.http, url, allowlist=self.s.allowlist, max_bytes=self.s.max_artifact_bytes,
                max_redirects=self.s.max_redirects, timeout=self.s.download_timeout_seconds,
                tmp_dir=self.s.tmp_dir,
            )
            key = object_key(agent=src.get("agent", inp.agent), first_seen_at=src.get("first_seen_at", ""),
                             artifact_id=inp.artifact_id, url=url)
            await self.storage.put_file(
                key=key, path=fetched.path, content_type=fetched.content_type,
                metadata={"artifact-id": inp.artifact_id, "agent": inp.agent, "sha256": fetched.sha256},
            )
        except PermanentError as exc:
            await self._record_attempt(inp.artifact_id, attempt, str(exc))
            raise ApplicationError(str(exc), type=PERMANENT_ERROR_TYPE, non_retryable=True) from None
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 網路、5xx、MinIO 錯誤：交給 Temporal 重試
            await self._record_attempt(inp.artifact_id, attempt, str(exc))
            raise ApplicationError(str(exc), type=type(exc).__name__) from None
        finally:
            heartbeat.cancel()
            if fetched is not None:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(fetched.path)

        return StoredArtifact(
            minio_bucket=self.storage.bucket, minio_key=key, content_sha256=fetched.sha256,
            content_type=fetched.content_type, size_bytes=fetched.size, attempts=attempt,
        )

    @activity.defn(name=MARK_DONE)
    async def mark_done(self, inp: MarkDoneInput) -> None:
        st = inp.stored
        await self._update(inp.artifact_id, {
            "status": R.DONE,
            "attempts": st.attempts,
            "last_error": None,
            "minio_bucket": st.minio_bucket, "minio_key": st.minio_key,
            "content_sha256": st.content_sha256, "content_type": st.content_type,
            "size_bytes": st.size_bytes, "done_at": _now(), "updated_at": _now(),
        })
        log.info("artifact %s -> done", inp.artifact_id)

    @activity.defn(name=MARK_DEAD)
    async def mark_dead(self, inp: MarkDeadInput) -> None:
        await self._update(inp.artifact_id, {"status": R.DEAD, "last_error": inp.error, "updated_at": _now()})
        log.warning("artifact %s -> dead: %s", inp.artifact_id, inp.error)

    # ---------- helpers ----------
    async def _record_attempt(self, aid: str, attempt: int, error: str) -> None:
        """每次下載失敗都把次數與錯誤寫回 registry，不開 Temporal UI 也查得到。"""
        with contextlib.suppress(Exception):  # 記錄失敗不影響重試
            await self._update(aid, {"attempts": attempt, "last_error": error, "updated_at": _now()})

    async def _update(self, aid: str, doc: dict) -> None:
        try:
            await self.es.update(index=self.s.registry_index, id=aid, doc=doc)
        except NotFoundError:
            log.warning("registry entry %s disappeared, skip update", aid)


async def _heartbeat_forever(interval: float = 10.0) -> None:
    """下載期間定期 heartbeat：worker 掛掉時 Temporal 才能在 heartbeat_timeout 後改派給其他 worker。"""
    while True:
        activity.heartbeat()
        await asyncio.sleep(interval)
