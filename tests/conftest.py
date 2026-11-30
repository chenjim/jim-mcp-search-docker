"""Shared test fixtures.

The local main-content channel performs a real HTTP request, so it is disabled by
default. Tests that exercise it can restore the real function via ``real_local_scrape``.
"""
import pytest

from src import url_guard
from src.scrapers import ScrapeResult
from src.scrapers import local as local_scraper

_REAL_LOCAL_SCRAPE = local_scraper.scrape


@pytest.fixture(autouse=True)
def _allow_external_urls(monkeypatch):
    """单元测试默认放行 URL；需要测内网拦截时在用例里覆盖 check_url。"""
    monkeypatch.setattr(url_guard, "check_url", lambda url: "")


@pytest.fixture(autouse=True)
def _disable_local_scraper(monkeypatch):
    monkeypatch.setattr(
        local_scraper,
        "scrape",
        lambda url, cookie="", referer="": ScrapeResult(
            markdown=None, source="local", error="disabled in tests"
        ),
    )


@pytest.fixture
def real_local_scrape():
    return _REAL_LOCAL_SCRAPE
