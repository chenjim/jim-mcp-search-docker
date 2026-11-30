"""Unit tests for src.scrapers.local (trafilatura main-content extraction)."""
from src.scrapers import local as local_scraper


class FakeResp:
    def __init__(
        self,
        text: str,
        url: str,
        content_type: str = "text/html; charset=utf-8",
        raw=None,
        charset_encoding="utf-8",
    ):
        self.content = raw if raw is not None else text.encode("utf-8")
        self.encoding = "utf-8"
        self.charset_encoding = charset_encoding
        self.status_code = 200
        self.url = url
        self.headers = {"content-type": content_type}

    def raise_for_status(self):
        pass


def _patch(
    monkeypatch,
    html="<html><main>article</main></html>",
    extracted=None,
    resp_url=None,
    content_type="text/html; charset=utf-8",
    raw=None,
    charset_encoding="utf-8",
):
    captured = {}

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return FakeResp(
            html,
            resp_url or url,
            content_type=content_type,
            raw=raw,
            charset_encoding=charset_encoding,
        )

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


def test_local_returns_plain_text_without_extracting(monkeypatch, real_local_scrape):
    monkeypatch.setattr(local_scraper, "scrape", real_local_scrape)
    body = "# History\n\n" + "entry " * 100
    captured = _patch(
        monkeypatch,
        html=body,
        extracted="SHOULD NOT BE USED",
        content_type="text/plain; charset=utf-8",
    )

    result = local_scraper.scrape("https://raw.githubusercontent.com/a/b/main/history.md")

    assert result.source == "local"
    assert result.markdown == body.strip()
    # 纯文本不经过 trafilatura
    assert "content" not in captured


def test_local_returns_json_even_when_short(monkeypatch, real_local_scrape):
    monkeypatch.setattr(local_scraper, "scrape", real_local_scrape)
    body = '{"ok": true}'
    _patch(monkeypatch, html=body, content_type="application/json")

    result = local_scraper.scrape("https://api.example.com/status")

    assert result.markdown == body
    assert result.error is None


def test_local_uses_url_extension_when_content_type_missing(monkeypatch, real_local_scrape):
    monkeypatch.setattr(local_scraper, "scrape", real_local_scrape)
    body = '{"items": [1, 2, 3]}'
    _patch(monkeypatch, html=body, content_type="")

    result = local_scraper.scrape("https://example.com/data.json")

    assert result.markdown == body


def test_local_ignores_plain_text_extension_for_html_response(monkeypatch, real_local_scrape):
    monkeypatch.setattr(local_scraper, "scrape", real_local_scrape)
    captured = _patch(
        monkeypatch,
        html="<html><main>article</main></html>",
        extracted="extracted body " * 30,
        content_type="text/html; charset=utf-8",
    )

    result = local_scraper.scrape("https://example.com/readme.md")

    assert result.markdown == ("extracted body " * 30).strip()
    assert "content" in captured


def test_local_rejects_empty_plain_text(monkeypatch, real_local_scrape):
    monkeypatch.setattr(local_scraper, "scrape", real_local_scrape)
    _patch(monkeypatch, html="   \n", content_type="text/plain")

    result = local_scraper.scrape("https://example.com/empty.txt")

    assert result.markdown is None
    assert result.error == "Empty body"


def test_local_rejects_blocked_plain_text(monkeypatch, real_local_scrape):
    monkeypatch.setattr(local_scraper, "scrape", real_local_scrape)
    _patch(monkeypatch, html="环境异常，完成验证后即可继续访问", content_type="text/plain")

    result = local_scraper.scrape("https://example.com/blocked.txt")

    assert result.markdown is None
    assert result.error == "Blocked by anti-scraping page"


def test_local_ignores_xhtml_markup(monkeypatch, real_local_scrape):
    monkeypatch.setattr(local_scraper, "scrape", real_local_scrape)
    captured = _patch(
        monkeypatch,
        html="<html xmlns='http://www.w3.org/1999/xhtml'><body>article</body></html>",
        extracted="extracted xhtml " * 20,
        content_type="application/xhtml+xml",
    )

    result = local_scraper.scrape("https://example.com/page")

    assert result.markdown == ("extracted xhtml " * 20).strip()
    assert "content" in captured


def test_local_ignores_svg_markup(monkeypatch, real_local_scrape):
    monkeypatch.setattr(local_scraper, "scrape", real_local_scrape)
    captured = _patch(
        monkeypatch,
        html="<svg><path d='M0 0'/></svg>",
        extracted="extracted svg " * 20,
        content_type="image/svg+xml",
    )

    result = local_scraper.scrape("https://example.com/icon.svg")

    assert result.markdown == ("extracted svg " * 20).strip()
    assert "content" in captured


def test_local_returns_other_text_subtypes(monkeypatch, real_local_scrape):
    monkeypatch.setattr(local_scraper, "scrape", real_local_scrape)
    body = "def main():\n    return 1\n"
    _patch(monkeypatch, html=body, content_type="text/x-python")

    result = local_scraper.scrape("https://example.com/demo.py")

    assert result.markdown == body.strip()


def test_local_detects_login_wall_in_gbk_page(monkeypatch, real_local_scrape):
    monkeypatch.setattr(local_scraper, "scrape", real_local_scrape)
    body = "<html><body>" + "请先登录后查看完整内容。" * 30 + "</body></html>"
    _patch(
        monkeypatch,
        html=body,
        raw=body.encode("gbk"),
        content_type="text/html",
        charset_encoding=None,
    )

    result = local_scraper.scrape("https://example.com/post")

    assert result.markdown is None
    assert "login/visitor wall" in result.error


def test_local_sniffs_html_when_content_type_missing(monkeypatch, real_local_scrape):
    monkeypatch.setattr(local_scraper, "scrape", real_local_scrape)
    captured = _patch(
        monkeypatch,
        html="<!DOCTYPE html><html><body>article</body></html>",
        extracted="extracted html " * 20,
        content_type="",
    )

    result = local_scraper.scrape("https://example.com/readme.md")

    assert result.markdown == ("extracted html " * 20).strip()
    assert "content" in captured
