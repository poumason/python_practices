"""Temporal 版 artifact worker 的測試。

- workflow：用 Temporal 的 time-skipping 測試環境（重試的等待時間會被跳過），activity 換成假的。
- activity：用 ActivityEnvironment 直接呼叫，ES / MinIO / HTTP 都是假的。
"""
import uuid
from collections import Counter

import httpx
import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import Worker

from artifact_temporal.activities import ArtifactActivities
from artifact_temporal.config import Settings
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
    RetryConfig,
    StoredArtifact,
)
from artifact_temporal.workflows import ArtifactDispatcherWorkflow, ArtifactDownloadWorkflow
from common import registry as R
from common.allowlist import Allowlist
from elasticsearch import ConflictError

TASK_QUEUE = "test-artifact-download"
STORED = StoredArtifact("agent-artifacts", "agenta/k", "sha", "text/plain", 3)


# ====================================================================== workflow

@pytest.fixture
async def env():
    async with await WorkflowEnvironment.start_time_skipping() as e:
        yield e


def fake_activities(download_behaviour):
    """回傳 (activities, calls)。download_behaviour(attempt) 決定第幾次嘗試要成功或丟什麼錯。"""
    calls: list[str] = []

    @activity.defn(name=MARK_DOWNLOADING)
    async def mark_downloading(inp: ArtifactInput) -> None:
        calls.append(MARK_DOWNLOADING)

    @activity.defn(name=DOWNLOAD_AND_STORE)
    async def download_and_store(inp: ArtifactInput) -> StoredArtifact:
        calls.append(DOWNLOAD_AND_STORE)
        return download_behaviour(activity.info().attempt)

    @activity.defn(name=MARK_DONE)
    async def mark_done(inp: MarkDoneInput) -> None:
        calls.append(MARK_DONE)

    @activity.defn(name=MARK_DEAD)
    async def mark_dead(inp: MarkDeadInput) -> None:
        calls.append(f"{MARK_DEAD}:{inp.error}")

    return [mark_downloading, download_and_store, mark_done, mark_dead], calls


async def run_download(env, download_behaviour, retry=RetryConfig(max_attempts=3)):
    acts, calls = fake_activities(download_behaviour)
    async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[ArtifactDownloadWorkflow], activities=acts):
        handle = await env.client.start_workflow(
            ArtifactDownloadWorkflow.run, ArtifactInput("aid", "agenta", retry),
            id=f"artifact-test-{uuid.uuid4()}", task_queue=TASK_QUEUE,
        )
        try:
            result = await handle.result()
        except WorkflowFailureError as exc:
            return None, calls, exc
        return result, calls, None


async def test_workflow_success(env):
    result, calls, err = await run_download(env, lambda attempt: STORED)
    assert err is None
    assert result == STORED
    assert calls == [MARK_DOWNLOADING, DOWNLOAD_AND_STORE, MARK_DONE]


async def test_workflow_transient_errors_are_retried_by_temporal(env):
    def flaky(attempt):
        if attempt < 3:
            raise ApplicationError("HTTP 503", type="TransientError")
        return STORED

    result, calls, err = await run_download(env, flaky)
    assert err is None and result == STORED
    assert Counter(calls)[DOWNLOAD_AND_STORE] == 3
    assert calls[-1] == MARK_DONE


async def test_workflow_permanent_error_marks_dead_without_retry(env):
    def not_found(attempt):
        raise ApplicationError("HTTP 404", type=PERMANENT_ERROR_TYPE, non_retryable=True)

    result, calls, err = await run_download(env, not_found)
    assert result is None
    assert calls == [MARK_DOWNLOADING, DOWNLOAD_AND_STORE, f"{MARK_DEAD}:HTTP 404"]
    assert isinstance(err.cause, ApplicationError) and err.cause.type == ARTIFACT_DEAD_ERROR_TYPE


async def test_workflow_gives_up_after_max_attempts(env):
    def always_down(attempt):
        raise ApplicationError("HTTP 503", type="TransientError")

    result, calls, err = await run_download(env, always_down, RetryConfig(max_attempts=3))
    assert err is not None
    assert Counter(calls)[DOWNLOAD_AND_STORE] == 3
    assert calls[-1] == f"{MARK_DEAD}:HTTP 503"


async def test_dispatcher_loops_and_cleans_up(env):
    dispatch_calls, cleanup_calls = [], []

    @activity.defn(name=DISPATCH_PENDING)
    async def dispatch(cfg: DispatcherConfig) -> int:
        dispatch_calls.append(1)
        return 0

    @activity.defn(name=CLEANUP_REGISTRY)
    async def cleanup() -> int:
        cleanup_calls.append(1)
        return 0

    cfg = DispatcherConfig(task_queue=TASK_QUEUE, poll_interval_seconds=10, cleanup_interval_seconds=3600,
                           iterations_per_run=3)
    async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[ArtifactDispatcherWorkflow],
                      activities=[dispatch, cleanup]):
        handle = await env.client.start_workflow(
            ArtifactDispatcherWorkflow.run, cfg, id=f"dispatcher-{uuid.uuid4()}", task_queue=TASK_QUEUE,
        )
        for _ in range(100):  # 跑過 continue-as-new（每個 run 3 輪）
            if len(dispatch_calls) >= 7:
                break
            await env.sleep(10)
        await handle.terminate()
    assert len(dispatch_calls) >= 7
    assert len(cleanup_calls) == 1  # 第一輪清一次，之後 70 秒內不到 1 小時，不會再清（跨 run 也記得）


# ====================================================================== activity

class FakeES:
    def __init__(self, docs: dict[str, dict]):
        self.docs = docs
        self.seq = {k: 0 for k in docs}
        self.conflict_ids: set[str] = set()

    async def search(self, index, query, sort, size, seq_no_primary_term):
        status = query["term"]["status"]
        hits = [{"_id": k, "_source": v, "_seq_no": self.seq[k], "_primary_term": 1}
                for k, v in self.docs.items() if v["status"] == status][:size]
        return {"hits": {"hits": hits}}

    async def get(self, index, id):
        return {"_source": self.docs[id]}

    async def update(self, index, id, doc, if_seq_no=None, if_primary_term=None):
        if id in self.conflict_ids:
            raise ConflictError("conflict", meta=None, body=None)
        self.docs[id].update(doc)
        self.seq[id] += 1


class FakeClient:
    def __init__(self, already_started=()):
        self.started: list[tuple[str, str]] = []
        self.already_started = set(already_started)

    async def start_workflow(self, name, arg, *, id, task_queue, id_reuse_policy):
        if id in self.already_started:
            raise WorkflowAlreadyStartedError(id, name)
        self.started.append((id, arg.artifact_id))


class FakeStorage:
    bucket = "agent-artifacts"

    def __init__(self):
        self.put: list[str] = []

    async def put_file(self, *, key, path, content_type, metadata):
        with open(path, "rb") as fh:
            assert fh.read() == b"hello"
        self.put.append(key)


def settings(**kw) -> Settings:
    return Settings(allowlist=Allowlist.parse("fileserver"), minio_endpoint="x", minio_access_key="",
                    minio_secret_key="", **kw)


def registry_doc(url, status=R.PENDING):
    return {"url": url, "agent": "agenta", "status": status, "first_seen_at": "2026-12-06T00:00:00.000Z"}


def http_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)


async def test_dispatch_starts_workflows_and_marks_queued():
    es = FakeES({"a": registry_doc("http://fileserver/a"), "b": registry_doc("http://fileserver/b"),
                 "c": registry_doc("http://fileserver/c", status=R.DONE)})
    client = FakeClient(already_started={"artifact-agenta-b"})
    acts = ArtifactActivities(settings(), es=es, storage=None, http=None, client=client)
    n = await ActivityEnvironment().run(acts.dispatch_pending, DispatcherConfig(task_queue="q"))
    assert n == 2
    assert client.started == [("artifact-agenta-a", "a")]  # b 已經在跑，不會重複建立
    assert es.docs["a"]["status"] == R.QUEUED and es.docs["a"]["workflow_id"] == "artifact-agenta-a"
    assert es.docs["b"]["status"] == R.QUEUED
    assert es.docs["c"]["status"] == R.DONE


async def test_dispatch_does_not_overwrite_newer_status():
    es = FakeES({"a": registry_doc("http://fileserver/a")})
    es.conflict_ids.add("a")  # workflow 已經先把它改成 downloading
    acts = ArtifactActivities(settings(), es=es, storage=None, http=None, client=FakeClient())
    assert await ActivityEnvironment().run(acts.dispatch_pending, DispatcherConfig(task_queue="q")) == 1
    assert es.docs["a"]["status"] == R.PENDING


async def test_download_and_store_success():
    es = FakeES({"a": registry_doc("http://fileserver/files/build.log")})
    storage = FakeStorage()
    async with http_client(lambda req: httpx.Response(200, content=b"hello")) as http:
        acts = ArtifactActivities(settings(), es=es, storage=storage, http=http, client=None)
        stored = await ActivityEnvironment().run(acts.download_and_store, ArtifactInput("a", "agenta"))
    assert stored.size_bytes == 5 and stored.minio_key == storage.put[0]
    assert stored.minio_key.startswith("agenta/2026/12/06/a/")


async def test_download_permanent_error_is_non_retryable_and_recorded():
    es = FakeES({"a": registry_doc("http://fileserver/missing")})
    async with http_client(lambda req: httpx.Response(404)) as http:
        acts = ArtifactActivities(settings(), es=es, storage=FakeStorage(), http=http, client=None)
        with pytest.raises(ApplicationError) as exc_info:
            await ActivityEnvironment().run(acts.download_and_store, ArtifactInput("a", "agenta"))
    assert exc_info.value.type == PERMANENT_ERROR_TYPE and exc_info.value.non_retryable
    assert es.docs["a"]["attempts"] == 1 and "404" in es.docs["a"]["last_error"]


async def test_download_disallowed_url_is_permanent():
    es = FakeES({"a": registry_doc("http://169.254.169.254/latest/meta-data")})
    async with http_client(lambda req: httpx.Response(200, content=b"secret")) as http:
        acts = ArtifactActivities(settings(), es=es, storage=FakeStorage(), http=http, client=None)
        with pytest.raises(ApplicationError) as exc_info:
            await ActivityEnvironment().run(acts.download_and_store, ArtifactInput("a", "agenta"))
    assert exc_info.value.non_retryable


async def test_download_transient_error_is_retryable():
    es = FakeES({"a": registry_doc("http://fileserver/flaky")})
    async with http_client(lambda req: httpx.Response(503)) as http:
        acts = ArtifactActivities(settings(), es=es, storage=FakeStorage(), http=http, client=None)
        with pytest.raises(ApplicationError) as exc_info:
            await ActivityEnvironment().run(acts.download_and_store, ArtifactInput("a", "agenta"))
    assert not exc_info.value.non_retryable


async def test_mark_done_and_dead_update_registry():
    es = FakeES({"a": registry_doc("u", status=R.DOWNLOADING), "b": registry_doc("u", status=R.DOWNLOADING)})
    acts = ArtifactActivities(settings(), es=es, storage=None, http=None, client=None)
    await ActivityEnvironment().run(acts.mark_done, MarkDoneInput("a", STORED))
    await ActivityEnvironment().run(acts.mark_dead, MarkDeadInput("b", "HTTP 404"))
    assert es.docs["a"]["status"] == R.DONE and es.docs["a"]["minio_key"] == "agenta/k"
    assert es.docs["b"]["status"] == R.DEAD and es.docs["b"]["last_error"] == "HTTP 404"
