"""Temporal workflow 定義。

workflow 程式碼必須是 deterministic：不能做 I/O、不能讀時間或亂數（要用 workflow.now()），
所有對外的動作（ES、下載、MinIO）都放在 activity 裡。

1. ArtifactDownloadWorkflow：一個 artifact 一個 workflow，ID = artifact-{agent}-{artifact_id}
       mark_downloading → download_and_store（Temporal 負責重試）→ mark_done
                                  └─ 永久性錯誤或重試用完 → mark_dead → workflow 以 Failed 結束
   在 Temporal UI 對 Failed 的 workflow 按 Reset，就會從頭重新下載。

2. ArtifactDispatcherWorkflow：全域只有一個（固定 ID），長期執行。
       每輪：dispatch_pending（把 registry 裡 pending 的項目各建立一個下載 workflow）
             → 沒有積壓就 sleep → 到時間就 cleanup_registry
   跑滿 iterations_per_run 輪就 continue-as-new，event history 不會無限變長。
"""
from __future__ import annotations

import dataclasses
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from artifact_temporal.models import (
        ARTIFACT_DEAD_ERROR_TYPE,
        CLEANUP_REGISTRY,
        DISPATCH_PENDING,
        DOWNLOAD_AND_STORE,
        MARK_DEAD,
        MARK_DONE,
        MARK_DOWNLOADING,
        PERMANENT_ERROR_TYPE,
        ArtifactInput,
        DispatcherConfig,
        MarkDeadInput,
        MarkDoneInput,
        StoredArtifact,
    )

# 更新 ES 的小 activity：ES 暫時不通時無限重試（最多每分鐘一次），恢復後自動接續
_BOOKKEEPING = dict(
    start_to_close_timeout=timedelta(seconds=30),
    retry_policy=RetryPolicy(initial_interval=timedelta(seconds=1), maximum_interval=timedelta(minutes=1)),
)


@workflow.defn(name="ArtifactDownloadWorkflow")
class ArtifactDownloadWorkflow:
    def __init__(self) -> None:
        self._step = "starting"

    @workflow.query
    def step(self) -> str:
        """在 Temporal UI 的 Queries 分頁可以查目前進行到哪一步。"""
        return self._step

    @workflow.run
    async def run(self, inp: ArtifactInput) -> StoredArtifact:
        r = inp.retry
        self._step = MARK_DOWNLOADING
        await workflow.execute_activity(MARK_DOWNLOADING, inp, **_BOOKKEEPING)

        self._step = DOWNLOAD_AND_STORE
        try:
            stored = await workflow.execute_activity(
                DOWNLOAD_AND_STORE,
                inp,
                result_type=StoredArtifact,
                # 單次嘗試的上限：下載逾時 + 上傳 MinIO 的餘裕
                start_to_close_timeout=timedelta(seconds=r.download_timeout_seconds + 60),
                # pod 掛掉時，30 秒沒收到 heartbeat 就換其他 worker 重試（取代原本的 lease）
                heartbeat_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(
                    initial_interval=timedelta(seconds=r.initial_interval_seconds),
                    backoff_coefficient=2.0,
                    maximum_interval=timedelta(seconds=r.max_interval_seconds),
                    maximum_attempts=r.max_attempts,
                    non_retryable_error_types=[PERMANENT_ERROR_TYPE],
                ),
            )
        except ActivityError as exc:
            if is_cancelled_exception(exc):
                raise  # workflow 被取消：不標成 dead
            reason = _root_message(exc)
            self._step = MARK_DEAD
            await workflow.execute_activity(MARK_DEAD, MarkDeadInput(inp.artifact_id, reason), **_BOOKKEEPING)
            self._step = "dead"
            # 讓 workflow 以 Failed 結束：在 UI 用 ExecutionStatus="Failed" 就能列出所有下載失敗的 artifact
            raise ApplicationError(
                f"artifact {inp.artifact_id} is dead: {reason}",
                type=ARTIFACT_DEAD_ERROR_TYPE,
                non_retryable=True,
            ) from exc

        self._step = MARK_DONE
        await workflow.execute_activity(MARK_DONE, MarkDoneInput(inp.artifact_id, stored), **_BOOKKEEPING)
        self._step = "done"
        return stored


@workflow.defn(name="ArtifactDispatcherWorkflow")
class ArtifactDispatcherWorkflow:
    @workflow.run
    async def run(self, cfg: DispatcherConfig) -> None:
        last_cleanup = cfg.last_cleanup_epoch
        for _ in range(cfg.iterations_per_run):
            dispatched = await workflow.execute_activity(
                DISPATCH_PENDING, cfg, result_type=int,
                start_to_close_timeout=timedelta(minutes=2),
                heartbeat_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_interval=timedelta(minutes=1)),  # 無限重試
            )

            now = workflow.now().timestamp()
            if cfg.cleanup_interval_seconds > 0 and now - last_cleanup >= cfg.cleanup_interval_seconds:
                await workflow.execute_activity(
                    CLEANUP_REGISTRY, start_to_close_timeout=timedelta(minutes=10),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
                last_cleanup = now

            if workflow.info().is_continue_as_new_suggested():
                break
            if dispatched < cfg.batch_size:  # 沒撈滿 = 沒有積壓，休息一下
                await workflow.sleep(timedelta(seconds=cfg.poll_interval_seconds))

        workflow.continue_as_new(dataclasses.replace(cfg, last_cleanup_epoch=last_cleanup))


def _root_message(exc: BaseException) -> str:
    """ActivityError → ApplicationError（activity 丟出的原始錯誤）的訊息。"""
    cause = exc
    while getattr(cause, "cause", None) is not None:
        cause = cause.cause
    # FailureError.message 是原始訊息；str() 會在前面加上 error type
    return getattr(cause, "message", None) or str(cause) or type(cause).__name__
