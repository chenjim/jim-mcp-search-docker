"""Unit tests for the Firecrawl search provider."""
from src.providers import firecrawl


class _FakeResponse:
    def raise_for_status(self):
        pass

    def json(self):
        return {
            "success": True,
            "data": {
                "web": [
                    {
                        "title": "A",
                        "url": "https://a.com",
                        "description": "search snippet",
                    }
                ]
            },
        }


def test_search_uses_native_snippet_without_scraping_markdown(monkeypatch):
    monkeypatch.setattr(firecrawl.config, "FIRECRAWL_API_KEY", "test-key")
    captured = {}

    def fake_post(url, headers=None, json=None, proxies=None, timeout=None):
        captured["url"] = url
        captured["payload"] = json
        return _FakeResponse()

    monkeypatch.setattr(firecrawl.requests, "post", fake_post)
    results = firecrawl.search("q", count=5)

    assert captured["url"] == "https://api.firecrawl.dev/v2/search"
    assert captured["payload"] == {"query": "q", "limit": 5}
    assert "scrapeOptions" not in captured["payload"]
    assert results[0].snippet == "search snippet"


def test_search_accepts_legacy_flat_data_list(monkeypatch):
    """个别反代仍返回 v1 的 data 数组形态，解析不应崩。"""
    monkeypatch.setattr(firecrawl.config, "FIRECRAWL_API_KEY", "test-key")

    class _FlatResponse(_FakeResponse):
        def json(self):
            return {"success": True, "data": [{"title": "B", "url": "https://b.com"}]}

    monkeypatch.setattr(firecrawl.requests, "post", lambda *a, **kw: _FlatResponse())
    results = firecrawl.search("q", count=5)

    assert [r.url for r in results] == ["https://b.com"]
    assert results[0].snippet is None
