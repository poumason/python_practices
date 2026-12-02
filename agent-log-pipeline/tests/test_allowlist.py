import pytest

from common.allowlist import Allowlist

AL = Allowlist.parse(
    "minio.storage.svc:9000, fileserver\n*.files.internal, https://fs.example.com/agents/, http://fs2/artifacts"
)


@pytest.mark.parametrize("url", [
    "http://minio.storage.svc:9000/bucket/a.log?X-Amz-Signature=abc",
    "http://fileserver/files/a.log",
    "http://fileserver:8080/files/a.log",          # 只寫 host = 任何 port
    "http://FILESERVER/x",                          # host 不分大小寫
    "https://a.files.internal/x",
    "https://a.b.files.internal/x",
    "https://fs.example.com/agents/x/y.json",
    "https://fs.example.com:443/agents/x",
    "http://fs2/artifacts",
    "http://fs2/artifacts/x",
])
def test_allowed(url):
    assert AL.allows(url)


@pytest.mark.parametrize("url", [
    "http://minio.storage.svc/bucket/a.log",        # port 不符（預設 80）
    "http://minio.storage.svc:9001/bucket",
    "https://files.internal/x",                     # *.files.internal 不含自己
    "https://evilfiles.internal/x",
    "http://fs.example.com/agents/x",               # scheme 不符
    "https://fs.example.com/other/x",
    "https://fs.example.com/agents/../admin",       # 路徑穿越
    "https://fs.example.com/agents/%2e%2e/admin",
    "http://fs2/artifacts-secret/x",                # 前綴不能只比字串
    "http://fileserver@169.254.169.254/",           # userinfo 技巧
    "http://169.254.169.254/latest/meta-data/",
    "file:///etc/passwd",
    "ftp://fileserver/x",
    "not a url",
    "http://fileserver:99999/x",                    # 非法 port
])
def test_denied(url):
    assert not AL.allows(url)


def test_empty_allowlist_denies_everything():
    assert not Allowlist.parse("").allows("http://fileserver/x")


@pytest.mark.parametrize("bad", ["foo/bar", "*foo.com", "a.*.com", "ftp://x/"])
def test_invalid_entries_fail_fast(bad):
    with pytest.raises(ValueError):
        Allowlist.parse(bad)
