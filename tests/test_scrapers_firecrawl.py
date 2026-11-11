"""Unit tests for the Firecrawl scrape provider."""
from src.scrapers import firecrawl


class _FakeResponse:
    def raise_for_status(self):
        pass

    def json(self):
        return {"success": True, "data": {"markdown": "x" * 500}}


def test_scrape_uses_v2_endpoint(monkeypatch):
    monkeypatch.setattr(firecrawl.config, "FIRECRAWL_API_KEY", "test-key")
    captured = {}

    def fake_post(url, headers=None, json=None, proxies=None, timeout=None):
        captured["url"] = url
        captured["payload"] = json
        return _FakeResponse()

    monkeypatch.setattr(firecrawl.requests, "post", fake_post)
    # 全 mock，不发真实请求；用 .test 保留域名只为读起来像示例。
    result = firecrawl.scrape("https://firecrawl.test/doc")

    assert captured["url"] == "https://api.firecrawl.dev/v2/scrape"
    assert captured["payload"] == {
        "url": "https://firecrawl.test/doc",
        "formats": ["markdown"],
        "onlyMainContent": True,
    }
    assert result.source == "firecrawl"
    assert result.markdown == "x" * 500
