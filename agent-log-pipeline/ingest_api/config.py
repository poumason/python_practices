"""ingest-api 設定，全部來自環境變數（k8s：ConfigMap + Secret）。"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass

from common.allowlist import Allowlist
from common.es import LOG_INDEX_PREFIX, REGISTRY_INDEX

# 小寫英數字、底線、點；不用 "-"，避免 log-order* 同時查到 log-order-bot
AGENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.]{0,62}$")


def parse_agent_tokens(raw: str) -> dict[str, str]:
    """AGENT_TOKENS='{"agenta": "token-a", "agentb": ["new-token", "old-token"]}'

    agent -> token（或 token 陣列，方便輪替）。回傳 token -> agent。
    """
    data = json.loads(raw or "{}")
    if not isinstance(data, dict):
        raise ValueError("AGENT_TOKENS must be a JSON object: {agent: token | [tokens]}")
    token_to_agent: dict[str, str] = {}
    for agent, tokens in data.items():
        if not AGENT_NAME_RE.match(agent):
            raise ValueError(f"invalid agent name {agent!r}: use [a-z0-9_.], no '-' or uppercase")
        for token in [tokens] if isinstance(tokens, str) else tokens:
            if not isinstance(token, str) or len(token) < 16:
                raise ValueError(f"token for {agent!r} must be a string of >= 16 chars")
            if token in token_to_agent:
                raise ValueError(f"duplicate token for {agent!r} and {token_to_agent[token]!r}")
            token_to_agent[token] = agent
    return token_to_agent


@dataclass(frozen=True)
class Settings:
    token_to_agent: dict[str, str]
    allowlist: Allowlist
    ref_field: str = "ref"
    on_disallowed_ref: str = "mark"  # mark：照存 log、記錄被擋的 URL；reject：整個請求回 422
    max_body_bytes: int = 5 * 1024 * 1024
    max_docs_per_request: int = 1000
    max_inflight_requests: int = 64
    log_index_prefix: str = LOG_INDEX_PREFIX
    registry_index: str = REGISTRY_INDEX

    @classmethod
    def from_env(cls) -> "Settings":
        on_disallowed = os.getenv("ON_DISALLOWED_REF", "mark").strip().lower()
        if on_disallowed not in ("mark", "reject"):
            raise ValueError("ON_DISALLOWED_REF must be 'mark' or 'reject'")
        return cls(
            token_to_agent=parse_agent_tokens(os.getenv("AGENT_TOKENS", "{}")),
            allowlist=Allowlist.parse(os.getenv("ARTIFACT_URL_ALLOWLIST", "")),
            ref_field=os.getenv("REF_FIELD", "ref"),
            on_disallowed_ref=on_disallowed,
            max_body_bytes=int(os.getenv("MAX_BODY_BYTES", str(5 * 1024 * 1024))),
            max_docs_per_request=int(os.getenv("MAX_DOCS_PER_REQUEST", "1000")),
            max_inflight_requests=int(os.getenv("MAX_INFLIGHT_REQUESTS", "64")),
        )
