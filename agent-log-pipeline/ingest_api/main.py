"""ingest-api：給 log provider 呼叫的入口。

POST /v1/logs   Authorization: Bearer <token>
body：一筆 log（JSON object）或多筆（JSON array）

流程（順序很重要）：
  1. 驗 token → 決定 agent（index = log-{agent}，不由呼叫端決定）
  2. 檢查 ref 是否在白名單（ARTIFACT_URL_ALLOWLIST）
  3. 先寫 artifact-registry（status=pending）── 失敗就回 503，log 一筆都還沒寫，呼叫端整批重送即可
  4. 再寫 log ── 逐筆檢查 bulk 結果，有失敗回 207 並標示哪幾筆可重試
  5. ES 確認寫入後才回 200（不在記憶體緩衝，pod 掛掉不會掉資料）

本服務不下載任何東西；下載由 artifact-worker 從 registry 撈 pending 處理。
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from elasticsearch import ApiError, TransportError
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from swagger_ui import api_doc

from common.es import make_async_client
from ingest_api.config import Settings
from ingest_api.plan import (
    RETRYABLE_STATUSES,
    build_plan,
    bulk_item_results,
    log_operations,
    registry_operations,
)

log = logging.getLogger("ingest_api")

# body 是自己串流讀取的（才能在超過 MAX_BODY_BYTES 時提早中斷），
# FastAPI 看不到它，所以要手動寫進 OpenAPI，Swagger 才會出現可編輯的 request body。
_LOG_EXAMPLE = {
    "message": "build finished",
    "level": "info",
    "ref": ["http://fileserver/files/build.log"],
}
INGEST_REQUEST_BODY = {
    "required": True,
    "content": {
        "application/json": {
            "schema": {
                "oneOf": [
                    {"type": "object", "additionalProperties": True},
                    {"type": "array", "minItems": 1, "items": {"type": "object", "additionalProperties": True}},
                ],
            },
            "examples": {
                "single": {"summary": "一筆 log", "value": _LOG_EXAMPLE},
                "batch": {
                    "summary": "多筆 log",
                    "value": [_LOG_EXAMPLE, {"message": "no artifact", "level": "debug"}],
                },
                "no_ref": {"summary": "沒有 ref", "value": {"message": "hello"}},
            },
        }
    },
}

bearer_scheme = HTTPBearer(auto_error=False, description="AGENT_TOKENS 裡的 token")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


def create_app(settings: Settings | None = None, es=None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings or Settings.from_env()
        app.state.es = es if es is not None else make_async_client()
        app.state.inflight = asyncio.Semaphore(app.state.settings.max_inflight_requests)
        s = app.state.settings
        log.info(
            "ingest-api ready: agents=%s allowlist=%s on_disallowed_ref=%s",
            sorted(set(s.token_to_agent.values())), s.allowlist.entries, s.on_disallowed_ref,
        )
        if not s.allowlist.entries:
            log.warning("ARTIFACT_URL_ALLOWLIST is empty: every ref will be rejected")
        yield
        if es is None:
            await app.state.es.close()

    # FastAPI 內建的 /docs、/redoc 會從 CDN 載入 JS/CSS，在擋外網的環境打不開；
    # 改用 swagger-ui-py，靜態檔包在套件裡，由本服務自己提供。
    app = FastAPI(title="agent-log ingest-api", lifespan=lifespan, docs_url=None, redoc_url=None)

    def authenticate(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    ) -> str:
        if credentials is None or not credentials.credentials:
            raise HTTPException(401, "missing bearer token", headers={"WWW-Authenticate": "Bearer"})
        token = credentials.credentials
        agent = None
        # 逐一 compare_digest，避免用 dict 查詢造成的時序差異
        for known, name in request.app.state.settings.token_to_agent.items():
            if hmac.compare_digest(known.encode(), token.encode()):
                agent = name
        if agent is None:
            raise HTTPException(401, "invalid token", headers={"WWW-Authenticate": "Bearer"})
        return agent

    async def read_limited_body(request: Request, limit: int) -> bytes:
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > limit:
            raise HTTPException(413, f"body larger than {limit} bytes")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > limit:
                raise HTTPException(413, f"body larger than {limit} bytes")
        return bytes(body)

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(request: Request):
        try:
            if await request.app.state.es.ping():
                return {"status": "ready"}
        except Exception:  # noqa: BLE001
            pass
        return JSONResponse({"status": "elasticsearch unreachable"}, status_code=503)

    @app.post(
        "/v1/logs",
        summary="寫入 log",
        description="body 可以是一筆 log（JSON object）或多筆（JSON array）。"
        "先按右上角 Authorize 填入 token（不用加 Bearer 前綴）。",
        openapi_extra={"requestBody": INGEST_REQUEST_BODY},
    )
    async def ingest(request: Request, agent: str = Depends(authenticate)):
        s: Settings = request.app.state.settings
        es = request.app.state.es

        body = await read_limited_body(request, s.max_body_bytes)
        try:
            payload = json.loads(body)
        except ValueError:
            raise HTTPException(400, "body must be JSON") from None
        docs = [payload] if isinstance(payload, dict) else payload
        if not isinstance(docs, list) or not docs:
            raise HTTPException(400, "body must be a JSON object or a non-empty array of objects")
        if len(docs) > s.max_docs_per_request:
            raise HTTPException(413, f"at most {s.max_docs_per_request} logs per request")
        if not all(isinstance(d, dict) for d in docs):
            raise HTTPException(400, "every log must be a JSON object")

        now = datetime.now(timezone.utc)
        plan = build_plan(
            agent=agent, docs=docs, allowlist=s.allowlist, ref_field=s.ref_field,
            index_prefix=s.log_index_prefix, now=now,
        )
        if plan.rejected_refs and s.on_disallowed_ref == "reject":
            raise HTTPException(422, {"error": "ref not in allowlist", "rejected_refs": plan.rejected_refs})

        sem: asyncio.Semaphore = request.app.state.inflight
        if sem.locked():
            raise HTTPException(429, "too many concurrent requests", headers={"Retry-After": "1"})

        async with sem:
            try:
                artifact_status = await write_registry(es, plan, s.registry_index, now)
                log_results = bulk_item_results(await es.bulk(operations=log_operations(plan)))
            except _Retryable as exc:
                raise HTTPException(503, str(exc), headers={"Retry-After": "5"}) from None
            except ApiError as exc:
                code = 429 if exc.meta.status == 429 else 503
                log.warning("elasticsearch error: %s", exc)
                raise HTTPException(code, "elasticsearch rejected the request", headers={"Retry-After": "5"}) from None
            except TransportError as exc:
                log.warning("elasticsearch unreachable: %s", exc)
                raise HTTPException(503, "elasticsearch unreachable", headers={"Retry-After": "5"}) from None

        failed = [
            {"position": i, "status": r["status"], "retryable": r["status"] in RETRYABLE_STATUSES, "error": r["error"]}
            for i, r in enumerate(log_results)
            if r["status"] not in (200, 201)
        ]
        response = {
            "agent": agent,
            "index": plan.index,
            "accepted": len(log_results) - len(failed),
            "failed": failed,
            "artifacts": [
                {"artifact_id": aid, "url": url, "status": artifact_status[aid]}
                for aid, url in plan.artifacts.items()
            ],
            "rejected_refs": plan.rejected_refs,
        }
        if not failed:
            status_code = 200
        elif len(failed) == len(log_results) and all(f["retryable"] for f in failed):
            status_code = 503
        else:
            status_code = 207  # 部分成功：呼叫端只重送 failed 裡 retryable=true 的那幾筆
        log.info(
            "agent=%s accepted=%d failed=%d artifacts=%d rejected_refs=%d",
            agent, response["accepted"], len(failed), len(plan.artifacts), len(plan.rejected_refs),
        )
        return JSONResponse(response, status_code=status_code)

    # 必須在所有 route 定義完之後呼叫，app.openapi() 才會包含它們
    api_doc(
        app,
        config=app.openapi(),
        url_prefix="/docs",
        title="agent-log ingest-api",
        host_inject=False,  # OpenAPI 3 不使用 host；注入反而讓 Swagger 報錯
        parameters={"persistAuthorization": "true", "tryItOutEnabled": "true"},
    )
    return app


class _Retryable(Exception):
    pass


async def write_registry(es, plan, registry_index: str, now: datetime) -> dict[str, str]:
    """回傳 artifact_id -> queued（新建）| duplicate（之前就在 registry）。"""
    if not plan.artifacts:
        return {}
    resp = await es.bulk(operations=registry_operations(plan, registry_index=registry_index, now=now))
    status: dict[str, str] = {}
    for aid, result in zip(plan.artifacts, bulk_item_results(resp)):
        if result["status"] == 201:
            status[aid] = "queued"
        elif result["status"] == 409:
            status[aid] = "duplicate"
        else:
            # registry 沒寫進去就不能寫 log，否則這個 artifact 會永遠沒人下載
            log.error("registry write failed for %s: %s", aid, result)
            raise _Retryable("artifact registry write failed, retry the whole request")
    return status


app = create_app()
