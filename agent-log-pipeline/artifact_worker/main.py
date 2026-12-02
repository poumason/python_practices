"""artifact-worker：從 artifact-registry 撈待下載的項目 → 下載 → 上傳 MinIO → 更新狀態。

多個 replica 可同時跑：每一筆先用 ES 樂觀鎖（if_seq_no / if_primary_term）「認領」，
搶輸的會拿到 409 直接跳過；認領時寫入 lease_until，pod 掛掉時 lease 過期就會被其他 worker 撿回來。
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
import signal
import time
from datetime import datetime, timedelta, timezone

import httpx
from elasticsearch import ConflictError, NotFoundError

from artifact_worker.config import Settings
from artifact_worker.fetcher import PermanentError, TransientError, fetch_to_file
from artifact_worker.storage import MinioStorage, object_key
from common import registry as R
from common.es import make_async_client

log = logging.getLogger("artifact_worker")


def claimable_query(now: datetime) -> dict:
    ts = R.iso(now)
    return {
        "bool": {
            "should": [
                {"bool": {"filter": [
                    {"terms": {"status": [R.PENDING, R.FAILED]}},
                    {"range": {"next_attempt_at": {"lte": ts}}},
                ]}},
                # 認領後 worker 掛掉：lease 過期就重新認領
                {"bool": {"filter": [
                    {"term": {"status": R.DOWNLOADING}},
                    {"range": {"lease_until": {"lt": ts}}},
                ]}},
            ],
            "minimum_should_match": 1,
        }
    }


def backoff_seconds(attempts: int, base: int, cap: int) -> float:
    delay = min(base * (2 ** max(attempts - 1, 0)), cap)
    return delay * random.uniform(0.8, 1.2)  # jitter，避免大家同時重試


class Worker:
    def __init__(self, settings: Settings, es, storage, http: httpx.AsyncClient):
        self.s = settings
        self.es = es
        self.storage = storage
        self.http = http
        self.stopping = asyncio.Event()
        self._sem = asyncio.Semaphore(settings.concurrency)
        self._last_cleanup = 0.0

    # ---------- 主迴圈 ----------
    async def run(self) -> None:
        log.info("worker %s started: allowlist=%s concurrency=%d",
                 self.s.worker_id, self.s.allowlist.entries, self.s.concurrency)
        while not self.stopping.is_set():
            self._heartbeat()
            try:
                handled = await self.poll_once()
                await self.maybe_cleanup()
            except Exception:  # noqa: BLE001 - ES 暫時不通之類，等一下再試
                log.exception("poll failed")
                handled = 0
            if handled < self.s.batch_size:  # 這批沒撈滿 = 目前沒有積壓，休息一下
                try:
                    await asyncio.wait_for(self.stopping.wait(), timeout=self.s.poll_interval_seconds)
                except asyncio.TimeoutError:
                    pass
        log.info("worker %s stopped", self.s.worker_id)

    async def poll_once(self) -> int:
        resp = await self.es.search(
            index=self.s.registry_index,
            query=claimable_query(datetime.now(timezone.utc)),
            sort=[{"next_attempt_at": "asc"}],
            size=self.s.batch_size,
            seq_no_primary_term=True,
        )
        hits = resp["hits"]["hits"]
        if hits:
            await asyncio.gather(*(self._guarded(h) for h in hits))
        return len(hits)

    async def _guarded(self, hit: dict) -> None:
        async with self._sem:
            try:
                await self.handle(hit)
            except Exception:  # noqa: BLE001 - 單筆失敗不影響其他筆
                log.exception("unexpected error on %s", hit["_id"])

    # ---------- 單筆處理 ----------
    async def handle(self, hit: dict) -> str | None:
        claim = await self.claim(hit)
        if claim is None:
            return None
        seq_no, primary_term = claim
        src = hit["_source"]
        aid, url = hit["_id"], src["url"]
        attempts = int(src.get("attempts", 0)) + 1

        fetched = None
        try:
            fetched = await fetch_to_file(
                self.http, url, allowlist=self.s.allowlist, max_bytes=self.s.max_artifact_bytes,
                max_redirects=self.s.max_redirects, timeout=self.s.download_timeout_seconds,
                tmp_dir=self.s.tmp_dir,
            )
            key = object_key(agent=src.get("agent", "unknown"), first_seen_at=src.get("first_seen_at", ""),
                             artifact_id=aid, url=url)
            await self.storage.put_file(
                key=key, path=fetched.path, content_type=fetched.content_type,
                metadata={"artifact-id": aid, "agent": src.get("agent", ""), "sha256": fetched.sha256},
            )
        except PermanentError as exc:
            return await self._finish(aid, seq_no, primary_term, status=R.DEAD, attempts=attempts, error=str(exc))
        except (TransientError, Exception) as exc:  # MinIO 錯誤也當暫時性
            if attempts >= self.s.max_attempts:
                return await self._finish(aid, seq_no, primary_term, status=R.DEAD, attempts=attempts,
                                          error=f"gave up after {attempts} attempts: {exc}")
            delay = backoff_seconds(attempts, self.s.backoff_base_seconds, self.s.backoff_max_seconds)
            next_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
            return await self._finish(aid, seq_no, primary_term, status=R.FAILED, attempts=attempts,
                                      error=str(exc), next_attempt_at=R.iso(next_at))
        finally:
            if fetched is not None:
                try:
                    os.unlink(fetched.path)
                except FileNotFoundError:
                    pass

        now = R.iso(datetime.now(timezone.utc))
        return await self._finish(
            aid, seq_no, primary_term, status=R.DONE, attempts=attempts, error=None,
            extra={
                "minio_bucket": self.storage.bucket, "minio_key": key,
                "content_sha256": fetched.sha256, "content_type": fetched.content_type,
                "size_bytes": fetched.size, "done_at": now,
            },
        )

    async def claim(self, hit: dict) -> tuple[int, int] | None:
        now = datetime.now(timezone.utc)
        try:
            resp = await self.es.update(
                index=self.s.registry_index, id=hit["_id"],
                if_seq_no=hit["_seq_no"], if_primary_term=hit["_primary_term"],
                doc={
                    "status": R.DOWNLOADING,
                    "lease_owner": self.s.worker_id,
                    "lease_until": R.iso(now + timedelta(seconds=self.s.lease_seconds)),
                    "updated_at": R.iso(now),
                },
            )
        except (ConflictError, NotFoundError):
            return None  # 被別的 worker 搶走，或剛被清理掉
        return resp["_seq_no"], resp["_primary_term"]

    async def _finish(self, aid, seq_no, primary_term, *, status, attempts, error,
                      next_attempt_at=None, extra=None) -> str:
        doc = {
            "status": status, "attempts": attempts, "last_error": error,
            "lease_owner": None, "lease_until": None,
            "updated_at": R.iso(datetime.now(timezone.utc)),
        }
        if next_attempt_at:
            doc["next_attempt_at"] = next_attempt_at
        doc.update(extra or {})
        try:
            await self.es.update(index=self.s.registry_index, id=aid,
                                 if_seq_no=seq_no, if_primary_term=primary_term, doc=doc)
        except ConflictError:
            # 處理太久、lease 過期被別人重新認領；以對方的結果為準（同一個 key 會覆寫成相同內容）
            log.warning("lost lease on %s, result %s discarded", aid, status)
            return status
        log_fn = log.info if status == R.DONE else log.warning
        log_fn("artifact %s -> %s (attempt %d)%s", aid, status, attempts, f": {error}" if error else "")
        return status

    # ---------- 清理 ----------
    async def maybe_cleanup(self) -> None:
        if self.s.artifact_retention_days <= 0:
            return
        if time.monotonic() - self._last_cleanup < self.s.cleanup_interval_seconds:
            return
        self._last_cleanup = time.monotonic()
        resp = await self.es.delete_by_query(
            index=self.s.registry_index, conflicts="proceed", wait_for_completion=True,
            query={"bool": {"filter": [
                {"terms": {"status": [R.DONE, R.DEAD]}},
                {"range": {"updated_at": {"lt": f"now-{self.s.artifact_retention_days}d"}}},
            ]}},
        )
        if resp.get("deleted"):
            log.info("cleanup: removed %s old registry entries", resp["deleted"])

    def _heartbeat(self) -> None:
        try:
            with open(self.s.heartbeat_file, "w") as fh:
                fh.write(str(int(time.time())))
        except OSError:
            pass


async def amain() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = Settings.from_env()
    if not settings.allowlist.entries:
        log.warning("ARTIFACT_URL_ALLOWLIST is empty: every artifact will be marked dead")

    storage = MinioStorage(endpoint=settings.minio_endpoint, access_key=settings.minio_access_key,
                           secret_key=settings.minio_secret_key, secure=settings.minio_secure,
                           bucket=settings.minio_bucket)
    if settings.minio_manage_bucket:
        await storage.ensure_bucket(settings.artifact_retention_days)

    es = make_async_client()
    # follow_redirects=False：redirect 由 fetcher 自己處理，才能每一跳都檢查白名單
    http = httpx.AsyncClient(follow_redirects=False, timeout=httpx.Timeout(30.0, connect=10.0),
                             headers={"User-Agent": "artifact-worker/1.0"})
    worker = Worker(settings, es, storage, http)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, worker.stopping.set)  # 收到 SIGTERM：做完手上這批再停
    try:
        await worker.run()
    finally:
        await http.aclose()
        await es.close()


def main() -> None:
    asyncio.run(amain())


if __name__ == "__main__":
    main()
