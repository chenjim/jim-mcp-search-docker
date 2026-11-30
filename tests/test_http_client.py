"""Unit tests for src.http_client (curl_cffi 取页 + 有限重试)."""
import pytest
from curl_cffi.requests import exceptions as curl_exceptions

from src import config, http_client


class FakeResp:
    def __init__(
        self,
        status_code=200,
        content=b"<html>ok</html>",
        encoding="utf-8",
        charset_encoding=None,
    ):
        self.status_code = status_code
        self.content = content
        self.encoding = encoding
        self.charset_encoding = charset_encoding
        self.url = "https://a.com/final"


def _no_sleep(monkeypatch):
    monkeypatch.setattr(http_client.time, "sleep", lambda _s: None)


def test_get_uses_chrome_impersonation_and_project_proxy(monkeypatch):
    captured = {}

    def fake_get(url, **kwargs):
        captured.update(kwargs)
        return FakeResp()

    monkeypatch.setattr(http_client.curl_requests, "get", fake_get)
    monkeypatch.setattr(config, "PROXIES", {"https": "http://127.0.0.1:7890"})

    resp = http_client.get("https://a.com/post", headers={"Cookie": "c=1"})

    assert resp.status_code == 200
    assert captured["impersonate"] == "chrome"
    assert captured["headers"] == {"Cookie": "c=1"}
    assert captured["proxies"] == {"https": "http://127.0.0.1:7890"}
    assert captured["allow_redirects"] is True
    assert captured["timeout"] == config.SCRAPE_TIMEOUT


def test_get_retries_connection_error_then_succeeds(monkeypatch):
    _no_sleep(monkeypatch)
    calls = []

    def fake_get(url, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise curl_exceptions.ConnectionError("reset by peer")
        return FakeResp()

    monkeypatch.setattr(http_client.curl_requests, "get", fake_get)
    monkeypatch.setattr(config, "SCRAPE_RETRIES", 1)

    resp = http_client.get("https://a.com/post")

    assert resp.status_code == 200
    assert len(calls) == 2


def test_get_does_not_retry_timeout(monkeypatch):
    _no_sleep(monkeypatch)
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        raise curl_exceptions.ReadTimeout("timed out")

    monkeypatch.setattr(http_client.curl_requests, "get", fake_get)
    monkeypatch.setattr(config, "SCRAPE_RETRIES", 1)

    try:
        http_client.get("https://a.com/post")
    except curl_exceptions.ReadTimeout:
        pass
    else:
        raise AssertionError("ReadTimeout should propagate")

    # 超时重试会让单通道耗时翻倍，刻意只请求一次
    assert len(calls) == 1


def test_get_retries_5xx_then_returns_last_response(monkeypatch):
    _no_sleep(monkeypatch)
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return FakeResp(status_code=502, content=b"bad gateway")

    monkeypatch.setattr(http_client.curl_requests, "get", fake_get)
    monkeypatch.setattr(config, "SCRAPE_RETRIES", 1)

    resp = http_client.get("https://a.com/post")

    assert len(calls) == 2
    assert resp.status_code == 502


def test_get_does_not_retry_403(monkeypatch):
    _no_sleep(monkeypatch)
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return FakeResp(status_code=403, content=b"forbidden")

    monkeypatch.setattr(http_client.curl_requests, "get", fake_get)
    monkeypatch.setattr(config, "SCRAPE_RETRIES", 1)

    resp = http_client.get("https://a.com/post")

    assert len(calls) == 1
    assert resp.status_code == 403


def test_get_honours_zero_retries(monkeypatch):
    _no_sleep(monkeypatch)
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        raise curl_exceptions.ConnectionError("reset by peer")

    monkeypatch.setattr(http_client.curl_requests, "get", fake_get)
    monkeypatch.setattr(config, "SCRAPE_RETRIES", 0)

    try:
        http_client.get("https://a.com/post")
    except curl_exceptions.ConnectionError:
        pass
    else:
        raise AssertionError("ConnectionError should propagate")

    assert len(calls) == 1


def test_get_clamps_negative_retries(monkeypatch):
    _no_sleep(monkeypatch)
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        raise curl_exceptions.ConnectionError("reset by peer")

    monkeypatch.setattr(http_client.curl_requests, "get", fake_get)
    monkeypatch.setattr(config, "SCRAPE_RETRIES", -1)

    try:
        http_client.get("https://a.com/post")
    except curl_exceptions.ConnectionError:
        pass
    else:
        raise AssertionError("ConnectionError should propagate")

    assert len(calls) == 1


def test_response_text_uses_declared_encoding():
    resp = FakeResp(
        content="中文正文".encode("gbk"), encoding="utf-8", charset_encoding="gbk"
    )

    assert http_client.response_text(resp) == "中文正文"


def test_response_text_ignores_default_utf8_when_header_has_no_charset():
    # curl_cffi 的 .encoding 在缺 charset 时会回落到 utf-8，不能拿它当声明
    text = "请先登录后查看完整内容。" * 20
    resp = FakeResp(content=text.encode("gbk"), encoding="utf-8", charset_encoding=None)

    decoded = http_client.response_text(resp)

    assert "请先登录" in decoded
    assert "\ufffd" not in decoded


def test_response_text_handles_empty_body():
    assert http_client.response_text(FakeResp(content=b"")) == ""


def test_get_does_not_retry_ssl_error(monkeypatch):
    _no_sleep(monkeypatch)
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        raise curl_exceptions.SSLError("certificate verify failed")

    monkeypatch.setattr(http_client.curl_requests, "get", fake_get)
    monkeypatch.setattr(config, "SCRAPE_RETRIES", 2)

    try:
        http_client.get("https://a.com/post")
    except curl_exceptions.SSLError:
        pass
    else:
        raise AssertionError("SSLError should propagate")

    assert len(calls) == 1


def test_get_retries_proxy_error(monkeypatch):
    _no_sleep(monkeypatch)
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise curl_exceptions.ProxyError("proxy reset")
        return FakeResp()

    monkeypatch.setattr(http_client.curl_requests, "get", fake_get)
    monkeypatch.setattr(config, "SCRAPE_RETRIES", 1)

    resp = http_client.get("https://a.com/post")

    assert len(calls) == 2
    assert resp.status_code == 200


def test_get_retries_429_once_after_one_second(monkeypatch):
    sleeps = []
    calls = []

    def fake_sleep(seconds):
        sleeps.append(seconds)

    def fake_get(url, **kwargs):
        calls.append(url)
        return FakeResp(status_code=429, content=b"slow down")

    monkeypatch.setattr(http_client.time, "sleep", fake_sleep)
    monkeypatch.setattr(http_client.curl_requests, "get", fake_get)
    monkeypatch.setattr(config, "SCRAPE_RETRIES", 3)

    resp = http_client.get("https://a.com/post")

    assert resp.status_code == 429
    assert len(calls) == 2
    assert sleeps == [1.0]


def test_get_does_not_retry_429_when_retries_disabled(monkeypatch):
    sleeps = []
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return FakeResp(status_code=429, content=b"slow down")

    monkeypatch.setattr(http_client.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(http_client.curl_requests, "get", fake_get)
    monkeypatch.setattr(config, "SCRAPE_RETRIES", 0)

    resp = http_client.get("https://a.com/post")

    assert resp.status_code == 429
    assert len(calls) == 1
    assert sleeps == []


def test_get_blocks_unsafe_initial_url(monkeypatch):
    monkeypatch.setattr(
        http_client.url_guard,
        "check_url",
        lambda url: "Blocked URL: private/reserved address 127.0.0.1",
    )
    called = []
    monkeypatch.setattr(
        http_client.curl_requests, "get", lambda *a, **k: called.append(1)
    )

    with pytest.raises(http_client.url_guard.UnsafeURLError):
        http_client.get("http://127.0.0.1/")

    assert called == []


def test_get_blocks_redirect_to_private_url(monkeypatch):
    checks = []

    def fake_check(url):
        checks.append(url)
        if len(checks) == 1:
            return ""
        return "Blocked URL: private/reserved address 10.0.0.5"

    monkeypatch.setattr(http_client.url_guard, "check_url", fake_check)
    resp = FakeResp()
    resp.url = "http://10.0.0.5/admin"
    monkeypatch.setattr(http_client.curl_requests, "get", lambda *a, **k: resp)

    with pytest.raises(http_client.url_guard.UnsafeURLError):
        http_client.get("https://a.com/post")

    assert checks == ["https://a.com/post", "http://10.0.0.5/admin"]
