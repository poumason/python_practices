import pytest
from fastapi.testclient import TestClient

from common.allowlist import Allowlist
from common.registry import artifact_id
from ingest_api.config import Settings, parse_agent_tokens
from ingest_api.main import create_app

TOKEN = "token-agenta-0000000000"


class FakeES:
    """記錄 bulk 呼叫；registry 用 _id 模擬 create 的 409。"""

    def __init__(self, log_status=201):
        self.registry: dict[str, dict] = {}
        self.logs: list[tuple[str, dict]] = []
        self.calls: list[str] = []
        self.log_status = log_status

    async def bulk(self, operations):
        items = []
        for action, doc in zip(operations[::2], operations[1::2]):
            meta = action["create"]
            if "_id" in meta:
                self.calls.append("registry")
                if meta["_id"] in self.registry:
                    items.append({"create": {"status": 409, "error": {"type": "version_conflict_engine_exception"}}})
                else:
                    self.registry[meta["_id"]] = doc
                    items.append({"create": {"status": 201}})
            else:
                self.calls.append("log")
                if self.log_status == 201:
                    self.logs.append((meta["_index"], doc))
                    items.append({"create": {"status": 201}})
                else:
                    items.append({"create": {"status": self.log_status, "error": {"type": "x", "reason": "y"}}})
        return {"errors": any(i["create"]["status"] >= 300 for i in items), "items": items}

    async def ping(self):
        return True


def make_client(es, **overrides):
    settings = Settings(
        token_to_agent={TOKEN: "agenta"},
        allowlist=Allowlist.parse("fileserver"),
        **overrides,
    )
    return TestClient(create_app(settings=settings, es=es))


def post(client, body, token=TOKEN):
    return client.post("/v1/logs", json=body, headers={"Authorization": f"Bearer {token}"})


def test_auth_required():
    with make_client(FakeES()) as c:
        assert c.post("/v1/logs", json={}).status_code == 401
        assert post(c, {}, token="wrong").status_code == 401


def test_single_log_without_ref():
    es = FakeES()
    with make_client(es) as c:
        r = post(c, {"message": "hi", "agent": {"name": "spoofed", "version": "1"}})
    assert r.status_code == 200, r.text
    assert r.json()["accepted"] == 1
    index, doc = es.logs[0]
    assert index == "log-agenta"
    assert doc["agent"] == {"name": "agenta", "version": "1"}  # 不信任呼叫端的 agent.name
    assert "@timestamp" in doc
    assert es.calls == ["log"]  # 沒 ref 就不碰 registry


def test_refs_are_queued_deduplicated_and_rejected():
    es = FakeES()
    good = "http://fileserver/files/a.log"
    bad = "http://169.254.169.254/latest"
    with make_client(es) as c:
        r = post(c, [{"message": "1", "ref": good}, {"message": "2", "ref": [good, bad]}])
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["artifacts"] == [{"artifact_id": artifact_id(good), "url": good, "status": "queued"}]
        assert body["rejected_refs"] == [bad]

        r2 = post(c, {"message": "3", "ref": good})
        assert r2.json()["artifacts"][0]["status"] == "duplicate"

    # 每個請求都是 registry 先寫、log 後寫（第一個請求有 2 筆 log）
    assert es.calls == ["registry", "log", "log", "registry", "log"]
    assert list(es.registry) == [artifact_id(good)]
    assert es.registry[artifact_id(good)]["status"] == "pending"
    docs = [d for _, d in es.logs]
    assert docs[1]["artifact_ids"] == [artifact_id(good)]
    assert docs[1]["artifact_rejected_refs"] == [bad]


def test_reject_mode_returns_422_and_writes_nothing():
    es = FakeES()
    with make_client(es, on_disallowed_ref="reject") as c:
        r = post(c, {"message": "x", "ref": "http://evil/x"})
    assert r.status_code == 422
    assert es.calls == []


def test_registry_failure_means_no_logs_written():
    class BrokenRegistry(FakeES):
        async def bulk(self, operations):
            if "_id" in operations[0]["create"]:
                return {"errors": True, "items": [{"create": {"status": 503, "error": {"type": "unavailable"}}}]}
            return await super().bulk(operations)

    es = BrokenRegistry()
    with make_client(es) as c:
        r = post(c, {"message": "x", "ref": "http://fileserver/a"})
    assert r.status_code == 503
    assert es.logs == []


@pytest.mark.parametrize("status,expected", [(429, 503), (400, 207)])
def test_log_write_failures(status, expected):
    with make_client(FakeES(log_status=status)) as c:
        r = post(c, [{"message": "a"}])
    assert r.status_code == expected
    assert r.json()["failed"][0]["retryable"] is (status == 429)


def test_body_validation():
    with make_client(FakeES(), max_docs_per_request=2, max_body_bytes=200) as c:
        assert post(c, []).status_code == 400
        assert post(c, ["not an object"]).status_code == 400
        assert post(c, [{}, {}, {}]).status_code == 413
        assert post(c, {"message": "x" * 500}).status_code == 413


def test_parse_agent_tokens():
    m = parse_agent_tokens('{"agenta": "aaaaaaaaaaaaaaaa", "agent_b": ["bbbbbbbbbbbbbbbb", "cccccccccccccccc"]}')
    assert m == {"aaaaaaaaaaaaaaaa": "agenta", "bbbbbbbbbbbbbbbb": "agent_b", "cccccccccccccccc": "agent_b"}
    for bad in ('{"Agent-A": "aaaaaaaaaaaaaaaa"}', '{"a": "short"}', '[1]'):
        with pytest.raises(ValueError):
            parse_agent_tokens(bad)


def test_openapi_exposes_body_and_bearer_for_swagger():
    with make_client(FakeES()) as c:
        spec = c.get("/docs/swagger.json").json()
        op = spec["paths"]["/v1/logs"]["post"]
        assert "application/json" in op["requestBody"]["content"]
        assert op["security"] == [{"HTTPBearer": []}]
        assert spec["components"]["securitySchemes"]["HTTPBearer"]["scheme"] == "bearer"
        assert "host" not in spec


def test_swagger_ui_served_locally_without_cdn():
    with make_client(FakeES()) as c:
        html = c.get("/docs").text
        assert "/docs/static/swagger-ui-bundle.js" in html
        assert "cdn.jsdelivr" not in html and "unpkg" not in html
        assert c.get("/docs/static/swagger-ui-bundle.js").status_code == 200
        assert c.get("/redoc").status_code == 404


def test_non_bearer_scheme_rejected():
    with make_client(FakeES()) as c:
        r = c.post("/v1/logs", json={}, headers={"Authorization": f"Basic {TOKEN}"})
        assert r.status_code == 401
