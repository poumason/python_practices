"""下載 artifact 到暫存檔。

防 SSRF：
  * 每一跳都重新檢查白名單（不讓 httpx 自動 follow redirect，避免被導到白名單外）
  * 限制大小（Content-Length 與實際串流位元組都檢查）、限制總時間
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
from dataclasses import dataclass
from urllib.parse import urljoin

import httpx

from common.allowlist import Allowlist


class PermanentError(Exception):
    """重試也沒用：4xx、超過大小、不在白名單、redirect 太多。"""


class TransientError(Exception):
    """可以稍後重試：網路錯誤、逾時、5xx、408、429。"""


@dataclass
class Fetched:
    path: str
    sha256: str
    size: int
    content_type: str


async def fetch_to_file(
    client: httpx.AsyncClient,
    url: str,
    *,
    allowlist: Allowlist,
    max_bytes: int,
    max_redirects: int,
    timeout: float,
    tmp_dir: str | None = None,
) -> Fetched:
    try:
        return await asyncio.wait_for(
            _fetch(client, url, allowlist=allowlist, max_bytes=max_bytes,
                   max_redirects=max_redirects, tmp_dir=tmp_dir),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        raise TransientError(f"download exceeded {timeout:.0f}s") from None


async def _fetch(client, url, *, allowlist, max_bytes, max_redirects, tmp_dir) -> Fetched:
    current = url
    for _ in range(max_redirects + 1):
        if not allowlist.allows(current):
            raise PermanentError(f"url not in allowlist: {current}")
        try:
            async with client.stream("GET", current) as resp:
                if resp.is_redirect:
                    location = resp.headers.get("location")
                    if not location:
                        raise PermanentError(f"redirect without location (HTTP {resp.status_code})")
                    current = urljoin(current, location)
                    continue
                _raise_for_status(resp.status_code)
                declared = resp.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    raise PermanentError(f"artifact is {declared} bytes, limit {max_bytes}")
                return await _stream_to_file(resp, max_bytes, tmp_dir)
        except httpx.TimeoutException as exc:
            raise TransientError(f"timeout: {exc!r}") from None
        except httpx.TransportError as exc:
            raise TransientError(f"network error: {exc!r}") from None
    raise PermanentError(f"more than {max_redirects} redirects")


def _raise_for_status(status: int) -> None:
    if status < 400:
        return
    if status in (408, 429) or status >= 500:
        raise TransientError(f"HTTP {status}")
    # 403 常見於 presigned URL 過期；404/410 是檔案不在了 → 都不重試
    raise PermanentError(f"HTTP {status}")


async def _stream_to_file(resp: httpx.Response, max_bytes: int, tmp_dir: str | None) -> Fetched:
    digest = hashlib.sha256()
    size = 0
    fd, path = tempfile.mkstemp(prefix="artifact-", dir=tmp_dir)
    try:
        with os.fdopen(fd, "wb") as fh:
            async for chunk in resp.aiter_bytes(64 * 1024):
                size += len(chunk)
                if size > max_bytes:
                    raise PermanentError(f"artifact exceeds limit {max_bytes} bytes")
                digest.update(chunk)
                fh.write(chunk)
    except BaseException:
        os.unlink(path)
        raise
    content_type = resp.headers.get("content-type", "application/octet-stream").split(";")[0].strip()
    return Fetched(path=path, sha256=digest.hexdigest(), size=size, content_type=content_type)
