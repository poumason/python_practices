import hashlib
import os

import httpx
import pytest
from elasticsearch import ConflictError

from artifact_worker.config import Settings
from artifact_worker.fetcher import PermanentError, TransientError, fetch_to_file
from artifact_worker.main import Worker, backoff_seconds
from artifact_worker.storage import object_key
from common import registry as R
from common.allowlist import Allowlist

AL = Allowlist.parse("files.internal")
CONTENT = b"hello artifact\n" * 100


def transport(routes: dict):
    def handler(request: httpx.Request):
        status, headers, body = routes.get(str(request.url), (404, {}, b""))
        return httpx.Response(status, headers=headers, content=body)

    return httpx.MockTransport(handler)


async def fetch(url, routes, **kw):
    async with httpx.AsyncClient(transport=transport(routes), follow_redirects=False) as client:
        return await fetch_to_file(client, url, allowlist=AL, max_bytes=kw.get("max_bytes", 10_000),
                                   max_redirects=2, timeout=5)


async def test_fetch_ok_and_redirect_within_allowlist():
    routes = {
        "http://files.internal/a": (302, {"location": "/b"}, b""),
        "http://files.internal/b": (200, {"content-type": "text/plain; charset=utf-8"}, CONTENT),
    }
    f = await fetch("http://files.internal/a", routes)
    try:
        assert f.size == len(CONTENT)
        assert f.sha256 == hashlib.sha256(CONTENT).hexdigest()
        assert f.content_type == "text/plain"
    finally:
        os.unlink(f.path)


async def test_redirect_outside_allowlist_is_blocked():
    routes = {"http://files.internal/a": (302, {"location": "http://169.254.169.254/"}, b"")}
    with pytest.raises(PermanentError, match="allowlist"):
        await fetch("http://files.internal/a", routes)


@pytest.mark.parametrize("status,exc", [(404, PermanentError), (403, PermanentError),
                                        (503, TransientError), (429, TransientError)])
async def test_status_classification(status, exc):
    with pytest.raises(exc):
        await fetch("http://files.internal/x", {"http://files.internal/x": (status, {}, b"")})


async def test_size_limit():
    with pytest.raises(PermanentError, match="limit"):
        await fetch("http://files.internal/x", {"http://files.internal/x": (200, {}, CONTENT)}, max_bytes=100)


def test_object_key_and_backoff():
    key = object_key(agent="agenta", first_seen_at="2026-12-02T10:00:00.000Z", artifact_id="abc",
                     url="http://f/x/My%20Report (1).json?sig=1")
    assert key == "agenta/2026/12/02/abc/My_Report_1_.json"
    assert 24 <= backoff_seconds(1, 30, 1800) <= 36
    assert backoff_seconds(10, 30, 1800) <= 1800 * 1.2


# ---------- Worker.handle：用假的 ES / storage ----------

class FakeES:
    def __init__(self, doc):
        self.doc = dict(doc)
        self.seq_no = 1

    async def update(self, *, index, id, doc, if_seq_no, if_primary_term):
        if if_seq_no != self.seq_no:
            raise ConflictError("conflict", meta=type("M", (), {"status": 409})(), body={})
        self.doc.update(doc)
        self.seq_no += 1
        return {"_seq_no": self.seq_no, "_primary_term": 1}


class FakeStorage:
    bucket = "agent-artifacts"

    def __init__(self):
        self.objects = {}

    async def put_file(self, *, key, path, content_type, metadata):
        with open(path, "rb") as fh:
            self.objects[key] = fh.read()


def settings(**kw):
    return Settings(allowlist=AL, minio_endpoint="x", minio_access_key="", minio_secret_key="", **kw)


def hit(url, es, attempts=0):
    src = {"url": url, "agent": "agenta", "first_seen_at": "2026-12-02T00:00:00Z", "attempts": attempts,
           "status": R.PENDING}
    es.doc.update(src)
    return {"_id": "aid1", "_seq_no": es.seq_no, "_primary_term": 1, "_source": src}


async def run_handle(url, routes, attempts=0, **kw):
    es, storage = FakeES({}), FakeStorage()
    async with httpx.AsyncClient(transport=transport(routes), follow_redirects=False) as http:
        worker = Worker(settings(**kw), es, storage, http)
        status = await worker.handle(hit(url, es, attempts))
    return status, es.doc, storage


async def test_handle_success_uploads_and_marks_done():
    status, doc, storage = await run_handle("http://files.internal/r.log",
                                            {"http://files.internal/r.log": (200, {}, CONTENT)})
    assert status == R.DONE
    assert doc["minio_key"] == "agenta/2026/12/02/aid1/r.log"
    assert storage.objects[doc["minio_key"]] == CONTENT
    assert doc["lease_until"] is None and doc["attempts"] == 1


async def test_handle_transient_then_gives_up():
    routes = {"http://files.internal/r": (503, {}, b"")}
    status, doc, _ = await run_handle("http://files.internal/r", routes, attempts=0, max_attempts=3)
    assert status == R.FAILED and doc["next_attempt_at"]
    status, doc, _ = await run_handle("http://files.internal/r", routes, attempts=2, max_attempts=3)
    assert status == R.DEAD and "gave up" in doc["last_error"]


async def test_handle_permanent_error_is_dead():
    status, doc, _ = await run_handle("http://files.internal/gone", {})
    assert status == R.DEAD and "404" in doc["last_error"]


async def test_claim_conflict_skips():
    es = FakeES({})
    h = hit("http://files.internal/r", es)
    es.seq_no += 1  # 另一個 worker 先認領了
    async with httpx.AsyncClient(transport=transport({})) as http:
        assert await Worker(settings(), es, FakeStorage(), http).handle(h) is None
