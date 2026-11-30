"""Unit tests for src.service (search/scrape core)."""
import pytest

from src import config, service
from src.providers import SearchResult
from src.scrapers import ScrapeResult
from src.scrapers import direct as direct_scraper


@pytest.fixture(autouse=True)
def _no_external_providers_by_default(monkeypatch):
    """默认清掉所有外部服务 key，避免本机环境让单元测试发真实请求。"""
    for attr in (
        "BRAVE_API_KEY",
        "FIRECRAWL_API_KEY",
        "TAVILY_API_KEY",
        "PARALLEL_API_KEY",
        "BAIDU_API_KEY",
        "DEEPSEEK_API_KEY",
    ):
        monkeypatch.setattr(config, attr, None)


def _provider(name, results):
    def _fn(query, count=10, freshness=None):
        return results

    return (name, _fn)


def test_search_dedups_and_keeps_snippet(monkeypatch):
    results = [
        SearchResult(title="A", url="https://a.com/x/", snippet="sa"),
        SearchResult(title="A dup", url="https://a.com/x", snippet="dup"),
        SearchResult(title="B", url="https://b.com", snippet="sb"),
    ]
    monkeypatch.setattr(service, "_provider_chain", lambda query=None: [_provider("brave", results)])

    out = service.search("q", top=10)
    assert out["search_chain_used"] == ["brave"]
    assert [r["url"] for r in out["results"]] == ["https://a.com/x/", "https://b.com"]
    assert out["results"][0]["snippet"] == "sa"
    assert out["metadata"]["total_results"] == 2


def test_search_falls_back_to_next_provider(monkeypatch):
    chain = [_provider("brave", []), _provider("tavily", [SearchResult(title="T", url="https://t.com")])]
    monkeypatch.setattr(service, "_provider_chain", lambda query=None: chain)

    out = service.search("q")
    assert out["search_chain_used"] == ["tavily"]
    assert out["results"][0]["url"] == "https://t.com"


def test_search_falls_back_when_provider_returns_only_empty_urls(monkeypatch):
    chain = [
        _provider("brave", [SearchResult(title="invalid", url="")]),
        _provider("tavily", [SearchResult(title="T", url="https://t.com")]),
    ]
    monkeypatch.setattr(service, "_provider_chain", lambda query=None: chain)

    out = service.search("q")
    assert out["search_chain_used"] == ["tavily"]
    assert out["results"][0]["url"] == "https://t.com"


def test_search_raises_when_all_results_have_empty_urls(monkeypatch):
    monkeypatch.setattr(
        service,
        "_provider_chain",
        lambda query=None: [_provider("brave", [SearchResult(title="invalid", url="")])],
    )
    with pytest.raises(service.SearchError):
        service.search("q")


def test_search_raises_when_all_fail(monkeypatch):
    def boom(query, count=10, freshness=None):
        raise RuntimeError("nope")

    monkeypatch.setattr(service, "_provider_chain", lambda query=None: [("brave", boom)])
    with pytest.raises(service.SearchError):
        service.search("q")


def test_scrape_one_uses_jina_and_truncates(monkeypatch):
    monkeypatch.setattr(
        service.jina_scraper, "scrape", lambda url: ScrapeResult(markdown="x" * 50, source="jina")
    )
    result = service.scrape_one("https://a.com", max_chars=10)
    assert result.source == "jina"
    assert result.markdown == "x" * 10


def test_scrape_one_falls_back_to_firecrawl(monkeypatch):
    monkeypatch.setattr(
        service.jina_scraper, "scrape",
        lambda url: ScrapeResult(markdown=None, source="jina", error="short"),
    )
    monkeypatch.setattr(
        service.firecrawl_scraper, "scrape",
        lambda url: ScrapeResult(markdown="fc content", source="firecrawl"),
    )
    result = service.scrape_one("https://a.com")
    assert result.source == "firecrawl"
    assert result.markdown == "fc content"


def test_scrape_one_wechat_goes_direct(monkeypatch):
    jina_called = False

    def fake_jina(url):
        nonlocal jina_called
        jina_called = True
        return ScrapeResult(markdown="jina", source="jina")

    monkeypatch.setattr(service.jina_scraper, "scrape", fake_jina)
    monkeypatch.setattr(
        service.direct_scraper, "scrape",
        lambda url: ScrapeResult(markdown="wx content", source="direct"),
    )
    result = service.scrape_one("https://mp.weixin.qq.com/s/abc")
    assert result.source == "direct"
    assert result.markdown == "wx content"
    assert not jina_called


def test_scrape_one_blocked_marker_falls_back(monkeypatch):
    monkeypatch.setattr(
        service.jina_scraper, "scrape",
        lambda url: ScrapeResult(markdown="环境异常，完成验证后即可继续访问", source="jina"),
    )
    monkeypatch.setattr(
        service.firecrawl_scraper, "scrape",
        lambda url: ScrapeResult(markdown="fc content", source="firecrawl"),
    )
    result = service.scrape_one("https://a.com")
    assert result.source == "firecrawl"
    assert result.markdown == "fc content"


def test_scrape_one_falls_back_to_direct(monkeypatch):
    monkeypatch.setattr(
        service.jina_scraper, "scrape",
        lambda url: ScrapeResult(markdown="环境异常", source="jina"),
    )
    monkeypatch.setattr(
        service.firecrawl_scraper, "scrape",
        lambda url: ScrapeResult(markdown=None, source="firecrawl", error="short"),
    )
    monkeypatch.setattr(
        service.direct_scraper, "scrape",
        lambda url: ScrapeResult(markdown="direct content", source="direct"),
    )
    result = service.scrape_one("https://a.com")
    assert result.source == "direct"
    assert result.markdown == "direct content"


def test_scrape_urls_isolates_single_failure(monkeypatch):
    def fake_scrape(url, max_chars=None, attempts=None):
        if url.endswith("boom"):
            raise RuntimeError("kaboom")
        return ScrapeResult(markdown="ok", source="jina")

    monkeypatch.setattr(service, "scrape_one", fake_scrape)
    out = service.scrape_urls(["https://a.com", "https://boom", "https://c.com"])

    assert [r["status"] for r in out["results"]] == ["ok", "failed", "ok"]
    assert out["results"][1]["error"] == "kaboom"
    assert out["metadata"] == {"scraped_count": 2, "failed_count": 1}


def test_scrape_urls_empty_returns_empty(monkeypatch):
    monkeypatch.setattr(service, "scrape_one", lambda url, max_chars=None, attempts=None: ScrapeResult())
    out = service.scrape_urls([])
    assert out["results"] == []
    assert out["metadata"] == {"scraped_count": 0, "failed_count": 0}


def test_scrape_urls_caps_url_count(monkeypatch):
    monkeypatch.setattr(
        service, "scrape_one", lambda url, max_chars=None, attempts=None: ScrapeResult(markdown="x", source="jina")
    )
    urls = [f"https://e.com/{i}" for i in range(service.MAX_SCRAPE_URLS + 5)]
    out = service.scrape_urls(urls)
    assert len(out["results"]) == service.MAX_SCRAPE_URLS


def test_search_clamps_top(monkeypatch):
    results = [SearchResult(title=f"T{i}", url=f"https://e.com/{i}") for i in range(50)]
    monkeypatch.setattr(service, "_provider_chain", lambda query=None: [_provider("brave", results)])
    out = service.search("q", top=999)
    assert len(out["results"]) == service.MAX_RESULTS


def test_scrape_urls_aggregates_and_preserves_order(monkeypatch):
    def fake_scrape(url, max_chars=None, attempts=None):
        if url.endswith("bad"):
            return ScrapeResult(markdown=None, source="firecrawl", error="failed")
        return ScrapeResult(markdown=f"content:{url}", source="jina")

    monkeypatch.setattr(service, "scrape_one", fake_scrape)
    out = service.scrape_urls(["https://a.com", "https://bad", "https://c.com"], concurrency=2)

    assert [r["url"] for r in out["results"]] == ["https://a.com", "https://bad", "https://c.com"]
    assert out["results"][1]["status"] == "failed"
    assert out["results"][1]["scrape_source"] is None
    assert out["results"][1]["error"] == "failed"
    assert out["metadata"] == {"scraped_count": 2, "failed_count": 1}
    assert out["scrape_chain_used"] == ["jina"]


def test_direct_extracts_js_content():
    html = (
        '<html><head><title>t</title></head><body>'
        '<div id="js_content"><div>foo</div><p>bar &nbsp;baz</p></div>'
        '<div class="rich_media_tool">ignored</div>'
        '</body></html>'
    )
    assert direct_scraper._extract_article(html) == "foo bar baz"


def test_direct_falls_back_to_full_page():
    html = "<html><body><p>plain content</p><script>var x=1;</script></body></html>"
    assert direct_scraper._extract_article(html) == "plain content"


def test_direct_upgrades_wechat_http_to_https(monkeypatch):
    captured = {}

    class FakeResp:
        content = ('<div id="js_content">' + "正文" * 200 + "</div>").encode("utf-8")
        encoding = "utf-8"
        url = "https://mp.weixin.qq.com/s/abc"

        def raise_for_status(self):
            pass

    def fake_get(url, **kwargs):
        captured["url"] = url
        return FakeResp()

    monkeypatch.setattr(direct_scraper.http_client, "get", fake_get)

    result = direct_scraper.scrape("http://mp.weixin.qq.com/s/abc")

    assert captured["url"] == "https://mp.weixin.qq.com/s/abc"
    assert result.source == "direct"
    assert result.markdown


def test_direct_marks_antibot_page_as_failed(monkeypatch):
    class FakeResp:
        text = '<div id="js_content">环境异常，完成验证后即可继续访问</div>'
        content = text.encode("utf-8")
        encoding = "utf-8"
        url = "https://mp.weixin.qq.com/s/abc"

        def raise_for_status(self):
            pass

    monkeypatch.setattr(
        direct_scraper.http_client, "get",
        lambda *a, **k: FakeResp(),
    )
    result = direct_scraper.scrape("https://mp.weixin.qq.com/s/abc")
    assert result.markdown is None
    assert result.error == "Blocked by anti-scraping page"


def test_scrape_one_prefers_local_main_content(monkeypatch):
    jina_called = False

    def fake_jina(url):
        nonlocal jina_called
        jina_called = True
        return ScrapeResult(markdown="jina body", source="jina")

    monkeypatch.setattr(
        service.local_scraper, "scrape",
        lambda url, cookie="", referer="": ScrapeResult(markdown="main body", source="local"),
    )
    monkeypatch.setattr(service.jina_scraper, "scrape", fake_jina)

    result = service.scrape_one("https://a.com")

    assert result.source == "local"
    assert result.markdown == "main body"
    assert not jina_called


def test_scrape_one_falls_back_to_jina_when_local_is_short(monkeypatch):
    monkeypatch.setattr(
        service.local_scraper, "scrape",
        lambda url, cookie="", referer="": ScrapeResult(
            markdown=None, source="local", error="Content too short (0 chars)"
        ),
    )
    monkeypatch.setattr(
        service.jina_scraper, "scrape",
        lambda url: ScrapeResult(markdown="jina body", source="jina"),
    )

    result = service.scrape_one("https://a.com")

    assert result.source == "jina"
    assert result.markdown == "jina body"


def test_scrape_one_skips_local_for_jina_only_domain(monkeypatch):
    monkeypatch.setattr(config, "JINA_ONLY_DOMAINS", ["zhihu.com"])
    local_calls = []

    def fake_local(url, **kwargs):
        local_calls.append(url)
        return ScrapeResult(markdown="local body", source="local")

    monkeypatch.setattr(service.local_scraper, "scrape", fake_local)
    monkeypatch.setattr(
        service.jina_scraper, "scrape",
        lambda url: ScrapeResult(markdown="jina body", source="jina"),
    )

    result = service.scrape_one("https://zhuanlan.zhihu.com/p/1")

    assert result.source == "jina"
    assert local_calls == []


def test_scrape_one_cookie_local_miss_falls_back_to_direct(monkeypatch):
    monkeypatch.setattr(config, "COOKIE_MAP", {"a.com": "a"})
    monkeypatch.setattr(config, "COOKIE_FIRST", True)
    monkeypatch.setattr(service.cookies, "load_cookie", lambda name: "sid=1")
    monkeypatch.setattr(
        service.local_scraper, "scrape",
        lambda url, cookie="", referer="": ScrapeResult(
            markdown=None, source="local", error="Content too short (0 chars)"
        ),
    )
    seen = {}

    def fake_direct(url, cookie="", referer=""):
        seen["cookie"] = cookie
        seen["referer"] = referer
        return ScrapeResult(markdown="direct body", source="direct")

    monkeypatch.setattr(service.direct_scraper, "scrape", fake_direct)
    jina_called = False

    def fake_jina(url):
        nonlocal jina_called
        jina_called = True
        return ScrapeResult(markdown="jina body", source="jina")

    monkeypatch.setattr(service.jina_scraper, "scrape", fake_jina)

    result = service.scrape_one("https://a.com/post")

    assert result.source == "direct"
    assert result.markdown == "direct body"
    assert seen["cookie"] == "sid=1"
    assert seen["referer"] == "https://a.com/"
    assert not jina_called


def test_scrape_one_jina_only_beats_cookie_channel(monkeypatch):
    monkeypatch.setattr(config, "JINA_ONLY_DOMAINS", ["zhihu.com"])
    monkeypatch.setattr(config, "COOKIE_MAP", {"zhihu.com": "zhihu"})
    monkeypatch.setattr(config, "COOKIE_FIRST", True)
    monkeypatch.setattr(service.cookies, "load_cookie", lambda name: "sid=1")
    calls = []

    def fake_cheap(name):
        def _fn(url, **kwargs):
            calls.append(name)
            return ScrapeResult(markdown=None, source=name, error="short")

        return _fn

    monkeypatch.setattr(service.local_scraper, "scrape", fake_cheap("local"))
    monkeypatch.setattr(service.direct_scraper, "scrape", fake_cheap("direct"))
    monkeypatch.setattr(
        service.jina_scraper, "scrape",
        lambda url: ScrapeResult(markdown="jina body", source="jina"),
    )

    result = service.scrape_one("https://zhuanlan.zhihu.com/p/1")

    assert result.source == "jina"
    assert calls == []


def test_search_records_query_attempts_and_results(monkeypatch):
    captured = []
    monkeypatch.setattr(
        service.recorder, "record", lambda kind, payload: captured.append((kind, payload))
    )
    chain = [
        _provider("brave", []),
        _provider("deepseek", [SearchResult(title="D", url="https://d.com", snippet="sd")]),
    ]
    monkeypatch.setattr(service, "_provider_chain", lambda query=None: chain)

    service.search("apple results", top=5, freshness="pw")

    assert len(captured) == 1
    kind, entry = captured[0]
    assert kind == "search"
    assert entry["query"] == "apple results"
    assert entry["freshness"] == "pw"
    assert entry["chain_used"] == ["deepseek"]
    assert [a["provider"] for a in entry["attempts"]] == ["brave", "deepseek"]
    assert entry["attempts"][0]["count"] == 0
    assert entry["attempts"][0]["ok"] is False
    assert entry["attempts"][0]["error"] is None
    assert entry["attempts"][1]["ok"] is True
    assert all({"provider", "ms", "ok", "error"} <= a.keys() for a in entry["attempts"])
    assert entry["result_count"] == 1
    assert entry["results"][0] == {
        "rank": 1,
        "title": "D",
        "url": "https://d.com",
        "snippet": "sd",
    }


def test_search_records_failure_with_error(monkeypatch):
    captured = []
    monkeypatch.setattr(
        service.recorder, "record", lambda kind, payload: captured.append(payload)
    )

    def boom(query, count=10, freshness=None):
        raise RuntimeError("nope")

    monkeypatch.setattr(service, "_provider_chain", lambda query=None: [("brave", boom)])
    with pytest.raises(service.SearchError):
        service.search("q")

    assert captured[0]["result_count"] == 0
    assert "nope" in captured[0]["error"]


def test_scrape_one_prefers_deepseek_after_jina(monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test-key")
    parallel_called = False

    def fake_parallel(url, max_chars=None):
        nonlocal parallel_called
        parallel_called = True
        return ScrapeResult(markdown="parallel", source="parallel")

    monkeypatch.setattr(
        service.jina_scraper, "scrape",
        lambda url: ScrapeResult(markdown=None, source="jina", error="blocked"),
    )
    monkeypatch.setattr(
        service.deepseek_scraper, "scrape",
        lambda url: ScrapeResult(markdown="ds content", source="deepseek"),
    )
    monkeypatch.setattr(service.parallel_scraper, "scrape", fake_parallel)

    result = service.scrape_one("https://a.com")
    assert result.source == "deepseek"
    assert result.markdown == "ds content"
    assert not parallel_called


def test_scrape_urls_records_each_url(monkeypatch):
    captured = []
    monkeypatch.setattr(
        service.recorder, "record", lambda kind, payload: captured.append((kind, payload))
    )
    monkeypatch.setattr(
        service, "scrape_one",
        lambda url, max_chars=None, attempts=None: ScrapeResult(
            markdown="x" * 10, source="jina"
        ),
    )

    service.scrape_urls(["https://a.com"])

    assert captured[0][0] == "scrape"
    assert captured[0][1]["url"] == "https://a.com"
    assert captured[0][1]["status"] == "ok"
    assert captured[0][1]["source"] == "jina"
    assert captured[0][1]["chars"] == 10


def test_search_records_route(monkeypatch):
    captured = []
    monkeypatch.setattr(
        service.recorder, "record", lambda kind, payload: captured.append(payload)
    )
    monkeypatch.setattr(service, "_provider_chain", lambda query=None: [_provider("brave", [])])

    with pytest.raises(service.SearchError):
        service.search("个人养老金 政策")

    assert captured[0]["route"] == "zh_policy"


def test_search_response_metadata_contains_route(monkeypatch):
    results = [SearchResult(title="A", url="https://a.com")]
    monkeypatch.setattr(service, "_provider_chain", lambda query=None: [_provider("brave", results)])
    out = service.search("PostgreSQL 18 release notes")
    assert out["metadata"]["route"] == "en_docs"


def test_scrape_one_records_each_channel_attempt(monkeypatch):
    monkeypatch.setattr(
        service.local_scraper, "scrape",
        lambda url, **kwargs: ScrapeResult(
            markdown=None, source="local", error="Content too short (0 chars)"
        ),
    )
    monkeypatch.setattr(
        service.jina_scraper, "scrape",
        lambda url: ScrapeResult(markdown="jina body", source="jina"),
    )

    attempts = []
    result = service.scrape_one("https://a.com", attempts=attempts)

    assert result.source == "jina"
    assert [a["provider"] for a in attempts] == ["local", "jina"]
    assert attempts[0]["ok"] is False
    assert "Content too short" in attempts[0]["error"]
    assert attempts[1]["ok"] is True
    assert attempts[1]["chars"] == len("jina body")
    assert attempts[1]["error"] is None


def test_scrape_one_marks_blocked_attempt(monkeypatch):
    monkeypatch.setattr(
        service.jina_scraper, "scrape",
        lambda url: ScrapeResult(markdown="环境异常", source="jina"),
    )
    monkeypatch.setattr(
        service.firecrawl_scraper, "scrape",
        lambda url: ScrapeResult(markdown="fc content", source="firecrawl"),
    )

    attempts = []
    result = service.scrape_one("https://a.com", attempts=attempts)

    assert result.source == "firecrawl"
    by_provider = {a["provider"]: a for a in attempts}
    assert by_provider["jina"]["blocked"] is True
    assert by_provider["jina"]["ok"] is False
    assert by_provider["firecrawl"]["ok"] is True


def test_safe_scrape_records_attempts(monkeypatch):
    captured = []
    monkeypatch.setattr(
        service.recorder, "record", lambda kind, payload: captured.append((kind, payload))
    )
    monkeypatch.setattr(
        service.local_scraper, "scrape",
        lambda url, **kwargs: ScrapeResult(
            markdown=None, source="local", error="Content too short (0 chars)"
        ),
    )
    monkeypatch.setattr(
        service.jina_scraper, "scrape",
        lambda url: ScrapeResult(markdown="jina body", source="jina"),
    )

    service._safe_scrape_one("https://a.com", None)

    entry = captured[0][1]
    assert [a["provider"] for a in entry["attempts"]] == ["local", "jina"]
    assert entry["attempts"][1]["ok"] is True


def test_scrape_one_continues_when_channel_raises(monkeypatch):
    def boom(url):
        raise RuntimeError("tls boom")

    monkeypatch.setattr(service.jina_scraper, "scrape", boom)
    monkeypatch.setattr(
        service.firecrawl_scraper, "scrape",
        lambda url: ScrapeResult(markdown="fc content", source="firecrawl"),
    )

    attempts = []
    result = service.scrape_one("https://a.com", attempts=attempts)

    assert result.source == "firecrawl"
    by_provider = {a["provider"]: a for a in attempts}
    assert by_provider["jina"]["ok"] is False
    assert "tls boom" in by_provider["jina"]["error"]
    assert by_provider["firecrawl"]["ok"] is True


def test_direct_returns_plain_text_as_is(monkeypatch):
    class FakeResp:
        content = b"# Title\n\n`<div>` should stay\n"
        encoding = "utf-8"
        charset_encoding = "utf-8"
        url = "https://a.com/readme.md"
        headers = {"content-type": "text/markdown"}

        def raise_for_status(self):
            pass

    monkeypatch.setattr(
        direct_scraper.http_client, "get", lambda *a, **k: FakeResp()
    )

    result = direct_scraper.scrape("https://a.com/readme.md")

    assert result.source == "direct"
    # 整页去标签会删掉 Markdown 里的 HTML 示例，纯文本必须原样返回
    assert result.markdown == "# Title\n\n`<div>` should stay"


def test_scrape_one_blocks_private_url(monkeypatch):
    monkeypatch.setattr(
        service.url_guard,
        "check_url",
        lambda url: "Blocked URL: private/reserved address 127.0.0.1",
    )
    jina_called = False

    def fake_jina(url):
        nonlocal jina_called
        jina_called = True
        return ScrapeResult(markdown="jina body", source="jina")

    monkeypatch.setattr(service.jina_scraper, "scrape", fake_jina)

    result = service.scrape_one("http://127.0.0.1/")

    assert result.markdown is None
    assert "Blocked URL" in result.error
    assert not jina_called


def test_direct_js_content_ignores_fake_div_and_comment():
    html = (
        '<div id="js_content">before<divx>fake</divx>'
        "<!-- <div> --><div>real</div>after</div><div>outside</div>"
    )

    result = direct_scraper._extract_article(html)

    assert "outside" not in result
    assert result == "before fake real after"


def test_direct_js_content_accepts_single_quoted_id():
    html = "<div id='js_content'>inside</div><div>outside</div>"

    result = direct_scraper._extract_article(html)

    assert "inside" in result
    assert "outside" not in result
