"""Unit tests for the Tavily search provider."""
from src.providers import tavily


def test_search_uses_configured_timeout(monkeypatch):
    captured = {}

    class FakeClient:
        def __init__(self, api_key, timeout):
            captured["api_key"] = api_key
            captured["timeout"] = timeout

        def search(self, **kwargs):
            return {"results": []}

    monkeypatch.setattr(tavily.config, "TAVILY_API_KEY", "test-key")
    monkeypatch.setattr(tavily.config, "SEARCH_TIMEOUT", 17)
    monkeypatch.setattr(tavily, "TavilyClient", FakeClient)

    assert tavily.search("q") == []
    assert captured == {"api_key": "test-key", "timeout": 17}
