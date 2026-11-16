"""本地正文抽取通道：直接取 HTML，用 trafilatura 丢掉 header/footer/nav。

放在 jina 之前：文档站、新闻站的 HTML 通常已包含正文，直接抽取既能拿到完整
内容，又不会把整站导航转成 markdown（实测 aliyun 帮助页 57k 字符里 25k 是导航）。
SPA、反爬或登录墙导致抽取为空/过短时，由 service 继续走 jina 等通道。
"""
import logging
import re
from urllib.parse import urlparse

import requests
import trafilatura

from src import config
from src.scrapers import ScrapeResult
from src.scrapers import direct as direct_scraper

logger = logging.getLogger(__name__)


def scrape(url: str, cookie: str = "", referer: str = "") -> ScrapeResult:
    """Fetch ``url`` and extract the main article as markdown."""
    headers = {"User-Agent": direct_scraper.BROWSER_UA}
    if cookie:
        headers["Cookie"] = cookie
    if referer:
        headers["Referer"] = referer

    try:
        resp = requests.get(
            url,
            headers=headers,
            proxies=config.PROXIES,
            timeout=config.SCRAPE_TIMEOUT,
            allow_redirects=True,
        )
        resp.raise_for_status()
        html = resp.content
    except Exception as exc:
        logger.warning("Local scrape failed for %s: %s", url, exc)
        return ScrapeResult(markdown=None, source="local", error=str(exc))

    # 响应头未声明 charset 时 requests 默认按 ISO-8859-1 解码，中文站会整页乱码；
    # trafilatura 对 bytes 自带编码检测，登录墙特征词按探测编码还原后再匹配。
    page_text = html.decode(resp.apparent_encoding or "utf-8", errors="replace")

    if direct_scraper.is_auth_wall(resp.url, page_text):
        host = urlparse(resp.url).hostname
        logger.warning("Local scrape hit login wall for %s -> %s", url, host)
        return ScrapeResult(
            markdown=None,
            source="local",
            error=f"Redirected to login/visitor wall ({host}); cookie likely expired",
        )

    try:
        markdown = trafilatura.extract(
            html,
            url=resp.url,
            output_format="markdown",
            include_tables=True,
            include_links=True,
            include_formatting=True,
        )
    except Exception as exc:
        logger.warning("Local extraction failed for %s: %s", url, exc)
        return ScrapeResult(markdown=None, source="local", error=f"Extraction failed: {exc}")
    markdown = re.sub(r"\n{3,}", "\n\n", (markdown or "")).strip()

    if direct_scraper.looks_blocked(markdown):
        return ScrapeResult(markdown=None, source="local", error="Blocked by anti-scraping page")
    if len(markdown) < config.MIN_CONTENT_LENGTH:
        return ScrapeResult(
            markdown=None,
            source="local",
            error=f"Content too short ({len(markdown)} chars)",
        )
    logger.info("Local extracted %d chars from %s", len(markdown), url)
    return ScrapeResult(markdown=markdown, source="local")
