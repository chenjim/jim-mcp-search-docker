"""Unit tests for src.scrapers.local (trafilatura main-content extraction)."""
from src.scrapers import local as local_scraper


class FakeResp:
    def __init__(self, text: str, url: str):
        self.text = text
        self.content = text.encode("utf-8")
        self.encoding = "utf-8"
        self.status_code = 200
        self.url = url

    def raise_for_status(self):
        pass


def _patch(monkeypatch, html="<html><main>article</main></html>", extracted=None, resp_url=None):
    captured = {}

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return FakeResp(html, resp_url or url)

    def fake_extract(content, **kwargs):
        captured["content"] = content
        captured["extract"] = kwargs
        return extracted

    monkeypatch.setattr(local_scraper.http_client, "get", fake_get)
    monkeypatch.setattr(local_scraper.trafilatura, "extract", fake_extract)
    return captured


def test_local_extracts_main_content(monkeypatch, real_local_scrape):
    monkeypatch.setattr(local_scraper, "scrape", real_local_scrape)
    body = "# 正文\n\n" + "内容" * 200
    captured = _patch(monkeypatch, extracted=body)

    result = local_scraper.scrape("https://a.com/post", cookie="c=1", referer="https://a.com")

    assert result.source == "local"
    assert result.markdown == body
    # 传原始字节而非 resp.text：响应头缺 charset 时 requests 会按 ISO-8859-1 解出乱码
    assert isinstance(captured["content"], bytes)
    assert captured["headers"]["Cookie"] == "c=1"
    assert captured["headers"]["Referer"] == "https://a.com"
    assert captured["extract"]["output_format"] == "markdown"
    assert captured["extract"]["include_tables"] is True


def test_local_returns_none_when_extraction_is_short(monkeypatch, real_local_scrape):
    monkeypatch.setattr(local_scraper, "scrape", real_local_scrape)
    _patch(monkeypatch, extracted="太短")

    result = local_scraper.scrape("https://a.com/post")

    assert result.markdown is None
    assert "Content too short" in result.error


def test_local_returns_none_when_extractor_returns_none(monkeypatch, real_local_scrape):
    monkeypatch.setattr(local_scraper, "scrape", real_local_scrape)
    _patch(monkeypatch, extracted=None)

    result = local_scraper.scrape("https://a.com/post")

    assert result.markdown is None
    assert "Content too short" in result.error


def test_local_rejects_antibot_page(monkeypatch, real_local_scrape):
    monkeypatch.setattr(local_scraper, "scrape", real_local_scrape)
    _patch(monkeypatch, extracted="环境异常，完成验证后即可继续访问")

    result = local_scraper.scrape("https://a.com/post")

    assert result.markdown is None
    assert result.error == "Blocked by anti-scraping page"


def test_local_detects_login_wall(monkeypatch, real_local_scrape):
    monkeypatch.setattr(local_scraper, "scrape", real_local_scrape)
    _patch(monkeypatch, resp_url="https://login.example.com/redirect")

    result = local_scraper.scrape("https://a.com/post")

    assert result.markdown is None
    assert "login/visitor wall" in result.error


def test_local_reports_request_failure(monkeypatch, real_local_scrape):
    monkeypatch.setattr(local_scraper, "scrape", real_local_scrape)

    def boom(url, **kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(local_scraper.http_client, "get", boom)

    result = local_scraper.scrape("https://a.com/post")

    assert result.markdown is None
    assert result.error == "network down"


def test_local_reports_extraction_failure(monkeypatch, real_local_scrape):
    monkeypatch.setattr(local_scraper, "scrape", real_local_scrape)

    def boom(content, **kwargs):
        raise RuntimeError("bad html")

    monkeypatch.setattr(local_scraper.http_client, "get", lambda url, **kw: FakeResp("<html/>", url))
    monkeypatch.setattr(local_scraper.trafilatura, "extract", boom)

    result = local_scraper.scrape("https://a.com/post")

    assert result.markdown is None
    assert result.error == "Extraction failed: bad html"
