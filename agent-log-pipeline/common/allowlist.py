"""Artifact 來源網址白名單（env: ARTIFACT_URL_ALLOWLIST）。

格式：以逗號或換行分隔，每一項可以是：

    minio.storage.svc            主機名稱（任何 port）
    minio.storage.svc:9000       主機名稱 + 指定 port
    *.files.internal             子網域萬用字元（不含 files.internal 本身）
    https://fs.internal/agents/  URL 前綴：scheme + host + port + 路徑前綴都要符合

空白清單 = 全部拒絕（deny by default）。
"""
from __future__ import annotations

import posixpath
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

ALLOWED_SCHEMES = ("http", "https")
DEFAULT_PORTS = {"http": 80, "https": 443}


@dataclass(frozen=True)
class _Target:
    scheme: str
    host: str
    port: int
    path: str


@dataclass(frozen=True)
class _Rule:
    raw: str
    host: str  # 小寫；可能以 "*." 開頭
    port: int | None  # None = 任何 port（只有主機名稱規則會是 None）
    scheme: str | None = None  # 只有 URL 前綴規則才有
    path_prefix: str | None = None

    def matches(self, t: _Target) -> bool:
        if not _host_matches(self.host, t.host):
            return False
        if self.port is not None and self.port != t.port:
            return False
        if self.scheme is not None and self.scheme != t.scheme:
            return False
        if self.path_prefix is not None:
            prefix = self.path_prefix
            if prefix.endswith("/"):
                return t.path.startswith(prefix) or t.path + "/" == prefix
            # "/artifacts" 只符合 /artifacts 與 /artifacts/...，不符合 /artifacts-secret
            return t.path == prefix or t.path.startswith(prefix + "/")
        return True


def _host_matches(pattern: str, host: str) -> bool:
    if pattern.startswith("*."):
        suffix = pattern[1:]  # ".files.internal"
        return host.endswith(suffix) and len(host) > len(suffix)
    return host == pattern


def _normalize_path(raw_path: str) -> str:
    # 先 unquote 再 normpath，避免用 %2e%2e 或 ../ 繞過路徑前綴
    path = posixpath.normpath("/" + unquote(raw_path).lstrip("/"))
    return "/" if path in ("", ".") else path


def _parse_target(url: str) -> _Target | None:
    try:
        parts = urlsplit(url.strip())
        scheme = parts.scheme.lower()
        if scheme not in ALLOWED_SCHEMES or not parts.hostname:
            return None
        if parts.username is not None or parts.password is not None:
            return None  # 拒絕 http://allowed@evil/ 這類 userinfo 技巧
        port = parts.port or DEFAULT_PORTS[scheme]
    except ValueError:  # 非法 port 等
        return None
    return _Target(scheme, parts.hostname.lower(), port, _normalize_path(parts.path))


def _parse_rule(entry: str) -> _Rule:
    if "://" in entry:
        parts = urlsplit(entry)
        scheme = parts.scheme.lower()
        if scheme not in ALLOWED_SCHEMES or not parts.hostname:
            raise ValueError(f"invalid allowlist entry: {entry!r}")
        port = parts.port or DEFAULT_PORTS[scheme]
        prefix = _normalize_path(parts.path) + ("/" if parts.path.endswith("/") and parts.path != "/" else "")
        return _Rule(entry, parts.hostname.lower(), port, scheme, prefix)

    parts = urlsplit("//" + entry)
    if not parts.hostname or parts.path or parts.query or parts.username:
        raise ValueError(f"invalid allowlist entry: {entry!r}")
    host = parts.hostname.lower()
    if "*" in host and not (host.startswith("*.") and host.count("*") == 1):
        raise ValueError(f"wildcard only allowed as leading '*.': {entry!r}")
    return _Rule(entry, host, parts.port)


class Allowlist:
    def __init__(self, rules: list[_Rule]):
        self._rules = rules

    @classmethod
    def parse(cls, raw: str | None) -> "Allowlist":
        entries = [e.strip() for e in (raw or "").replace("\n", ",").split(",")]
        return cls([_parse_rule(e) for e in entries if e])

    @property
    def entries(self) -> list[str]:
        return [r.raw for r in self._rules]

    def match(self, url: str) -> str | None:
        """回傳符合的規則原文；不允許時回傳 None。"""
        target = _parse_target(url)
        if target is None:
            return None
        for rule in self._rules:
            if rule.matches(target):
                return rule.raw
        return None

    def allows(self, url: str) -> bool:
        return self.match(url) is not None
