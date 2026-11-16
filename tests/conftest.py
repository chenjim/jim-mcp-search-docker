"""Shared test fixtures.

The local main-content channel performs a real HTTP request, so it is disabled by
default. Tests that exercise it can restore the real function via ``real_local_scrape``.
"""
import pytest

from src.scrapers import ScrapeResult
from src.scrapers import local as local_scraper

_REAL_LOCAL_SCRAPE = local_scraper.scrape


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
