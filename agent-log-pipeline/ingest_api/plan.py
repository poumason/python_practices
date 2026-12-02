"""把一批 log 轉成 ES bulk 操作（純函式，方便測試）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from common.allowlist import Allowlist
from common.registry import artifact_id, iso, new_registry_doc

RETRYABLE_STATUSES = {429, 502, 503, 504}


@dataclass
class Plan:
    agent: str
    index: str
    log_docs: list[dict]
    artifacts: dict[str, str] = field(default_factory=dict)  # artifact_id -> url（保留順序）
    rejected_refs: list[str] = field(default_factory=list)


def extract_refs(value) -> list[str]:
    """ref 可以是字串或字串陣列；其他型別忽略。"""
    if isinstance(value, str):
        candidates = [value]
    elif isinstance(value, list):
        candidates = [v for v in value if isinstance(v, str)]
    else:
        return []
    return [v.strip() for v in candidates if v.strip()]


def build_plan(
    *,
    agent: str,
    docs: list[dict],
    allowlist: Allowlist,
    ref_field: str,
    index_prefix: str,
    now: datetime,
) -> Plan:
    plan = Plan(agent=agent, index=f"{index_prefix}{agent}", log_docs=[])
    for doc in docs:
        doc.setdefault("@timestamp", iso(now))  # data stream 必須有 @timestamp
        agent_field = doc.get("agent") if isinstance(doc.get("agent"), dict) else {}
        doc["agent"] = {**agent_field, "name": agent}  # 以 token 對應的 agent 為準，不信任請求內容

        refs = extract_refs(doc.get(ref_field))
        ids, rejected = [], []
        for url in refs:
            if allowlist.allows(url):
                aid = artifact_id(url)
                ids.append(aid)
                plan.artifacts.setdefault(aid, url)
            else:
                rejected.append(url)
        if ids:
            doc["artifact_ids"] = ids  # 用這個欄位把 log 和 artifact-registry 串起來
        if rejected:
            doc["artifact_rejected_refs"] = rejected
            plan.rejected_refs.extend(rejected)
        plan.log_docs.append(doc)
    return plan


def registry_operations(plan: Plan, *, registry_index: str, now: datetime) -> list[dict]:
    ops: list[dict] = []
    for aid, url in plan.artifacts.items():
        # create + 固定 _id：同一個 URL 第二次進來會得到 409，代表已經在 queue 裡
        ops.append({"create": {"_index": registry_index, "_id": aid}})
        ops.append(new_registry_doc(url=url, agent=plan.agent, source_index=plan.index, now=now))
    return ops


def log_operations(plan: Plan) -> list[dict]:
    ops: list[dict] = []
    for doc in plan.log_docs:
        ops.append({"create": {"_index": plan.index}})  # data stream 只接受 create
        ops.append(doc)
    return ops


def bulk_item_results(resp: dict) -> list[dict]:
    """把 bulk 回應整理成 [{status, error}]，順序與送出的文件相同。"""
    results = []
    for item in resp.get("items", []):
        (_, result), = item.items()
        error = result.get("error")
        if isinstance(error, dict):
            error = {"type": error.get("type"), "reason": error.get("reason")}
        results.append({"status": result.get("status"), "error": error})
    return results
