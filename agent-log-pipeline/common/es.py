"""Elasticsearch 連線設定（兩個 service 與 setup 共用）。

ES_URL               http://elasticsearch:9200
ES_API_KEY           建議正式環境用 API key（每個 service 各一把、權限最小化）
ES_USERNAME / ES_PASSWORD   或用 basic auth
ES_CA_CERT           自簽憑證的 CA 路徑（ECK 預設是自簽）
ES_VERIFY_CERTS      true / false
ES_REQUEST_TIMEOUT   秒
"""
from __future__ import annotations

import os

LOG_INDEX_PREFIX = os.getenv("LOG_INDEX_PREFIX", "log-")
REGISTRY_INDEX = os.getenv("ARTIFACT_REGISTRY_INDEX", "artifact-registry")


def env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def client_kwargs() -> dict:
    kwargs: dict = {
        "hosts": [os.getenv("ES_URL", "http://localhost:9200")],
        "request_timeout": float(os.getenv("ES_REQUEST_TIMEOUT", "30")),
    }
    if os.getenv("ES_API_KEY"):
        kwargs["api_key"] = os.environ["ES_API_KEY"]
    elif os.getenv("ES_USERNAME"):
        kwargs["basic_auth"] = (os.environ["ES_USERNAME"], os.getenv("ES_PASSWORD", ""))
    if os.getenv("ES_CA_CERT"):
        kwargs["ca_certs"] = os.environ["ES_CA_CERT"]
    if not env_bool("ES_VERIFY_CERTS", True):
        kwargs["verify_certs"] = False
        kwargs["ssl_show_warn"] = False
    return kwargs


def make_async_client():
    from elasticsearch import AsyncElasticsearch

    return AsyncElasticsearch(**client_kwargs())


def make_sync_client():
    from elasticsearch import Elasticsearch

    return Elasticsearch(**client_kwargs())
