"""本地正文抽取通道：直接取 HTML，用 trafilatura 丢掉 header/footer/nav。

放在 jina 之前：文档站、新闻站的 HTML 通常已包含正文，直接抽取既能拿到完整
内容，又不会把整站导航转成 markdown（实测 aliyun 帮助页 57k 字符里 25k 是导航）。
SPA、反爬或登录墙导致抽取为空/过短时，由 service 继续走 jina 等通道。

取页走 http_client（curl_cffi 的 Chrome TLS 指纹），比裸 requests 更难被
按指纹拦掉；正文抽取仍交给 trafilatura，保持原有的低噪音。
"""
import logging
import re
from urllib.parse import urlparse

import trafilatura

from src import config, http_client
from src.scrapers import ScrapeResult
from src.scrapers import direct as direct_scraper

logger = logging.getLogger(__name__)

# 这些不是 HTML，trafilatura 抽不出正文；直接返回原文，别为了一个 .md 文件
# 再走一遍 jina / 付费通道。类型缺失时用扩展名兜底（raw.githubusercontent 等）。
_TEXT_CONTENT_TYPES = {
    "text/plain",
    "text/markdown",
    "text/x-markdown",
    "text/csv",
    "text/xml",
    "text/yaml",
    "application/json",
    "application/xml",
    "application/yaml",
}
_TEXT_TYPE_SUFFIXES = ("+json", "+xml")
_TEXT_URL_EXTENSIONS = (
    ".md",
    ".markdown",
    ".txt",
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
    ".xml",
    ".csv",
)
_OPAQUE_CONTENT_TYPES = ("", "application/octet-stream", "binary/octet-stream")


def _is_plain_text(resp) -> bool:
    """响应是不是可直接当正文的纯文本（而非 HTML）。"""
    headers = getattr(resp, "headers", None) or {}
    ctype = (headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ctype in _TEXT_CONTENT_TYPES or ctype.endswith(_TEXT_TYPE_SUFFIXES):
        return True
    if ctype not in _OPAQUE_CONTENT_TYPES:
        return False
    path = urlparse(getattr(resp, "url", "") or "").path.lower()
    return path.endswith(_TEXT_URL_EXTENSIONS)


def scrape(url: str, cookie: str = "", referer: str = "") -> ScrapeResult:
    """Fetch ``url`` and extract the main article as markdown."""
    headers = {}
    if cookie:
        headers["Cookie"] = cookie
    if referer:
        headers["Referer"] = referer

    try:
        resp = http_client.get(url, headers=headers)
        resp.raise_for_status()
        html = resp.content
    except Exception as exc:
        logger.warning("Local scrape failed for %s: %s", url, exc)
        return ScrapeResult(markdown=None, source="local", error=str(exc))

    # trafilatura 对 bytes 自带编码检测；登录墙特征词按响应 charset 还原后再匹配。
    page_text = http_client.response_text(resp)

    if direct_scraper.is_auth_wall(resp.url, page_text):
        host = urlparse(resp.url).hostname
        logger.warning("Local scrape hit login wall for %s -> %s", url, host)
        return ScrapeResult(
            markdown=None,
            source="local",
            error=f"Redirected to login/visitor wall ({host}); cookie likely expired",
        )

    if _is_plain_text(resp):
        text = page_text.strip().lstrip("\ufeff")
        if direct_scraper.looks_blocked(text):
            return ScrapeResult(
                markdown=None, source="local", error="Blocked by anti-scraping page"
            )
        if not text:
            return ScrapeResult(markdown=None, source="local", error="Empty body")
        logger.info("Local returned %d chars of plain text from %s", len(text), url)
        return ScrapeResult(markdown=text, source="local")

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
