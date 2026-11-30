"""Direct HTTP scraper (Chrome TLS fingerprint) for sites that block crawler UA/IPs.

Three roles:
- dedicated channel for mp.weixin.qq.com (jina/Firecrawl both get the WeChat
  anti-scraping page, a plain browser request does not)
- cookie-bearing channel for domains listed in ``JIM_SEARCH_COOKIE_MAP``
- final fallback for every other domain

取页走 http_client（curl_cffi + Chrome 指纹 + 有限重试）；这里保留整页去标签
作为 trafilatura 抽不出正文时的兜底。
"""
import html as html_lib
import logging
import re
from urllib.parse import urlparse

from src import config, http_client
from src.scrapers import ScrapeResult

logger = logging.getLogger(__name__)

# 命中即视为抓取到了反爬/占位页，而非真实正文
BLOCKED_MARKERS = ("环境异常", "完成验证", "captcha", "访问过于频繁", "zse-ck")

# 反爬/占位页都是几百字节到几 KB 的壳页。长页面里出现 captcha 之类的词，
# 多半只是站内 JS 的变量名（实测今日头条正常页面也含），不能据此判失败。
BLOCKED_MAX_LEN = 3000

# 被重定向到登录/访客墙（cookie 过期时的典型表现，且常常返回 200）
AUTH_WALL_HOST_PREFIXES = ("login.", "passport.", "sso.", "auth.")
AUTH_WALL_MARKERS = ("Sina Visitor System", "请先登录", "登录后查看", "请登录后")


def _extract_article(html_text: str) -> str:
    """提取正文：优先 id=js_content 容器（div 深度配对），回退全页去标签。"""
    match = re.search(r'<div[^>]*id="js_content"[^>]*>(.*)', html_text, re.S)
    if match:
        rest = match.group(1)
        depth = 1
        i = 0
        while depth > 0 and i < len(rest):
            open_pos = rest.find("<div", i)
            close_pos = rest.find("</div>", i)
            if close_pos == -1:
                break
            if open_pos != -1 and open_pos < close_pos:
                depth += 1
                i = open_pos + 4
            else:
                depth -= 1
                i = close_pos + 6
        body = rest[:i]
    else:
        body = html_text

    body = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", body, flags=re.S | re.I)
    body = re.sub(r"<[^>]+>", " ", body)
    body = html_lib.unescape(body)
    return re.sub(r"\s+", " ", body).strip()


def looks_blocked(text: str) -> bool:
    """反爬/占位页判定：只有短页面命中特征词才算，避免误杀正常长页面。"""
    if not text or len(text) > BLOCKED_MAX_LEN:
        return False
    return any(marker in text for marker in BLOCKED_MARKERS)


def is_auth_wall(final_url: str, html_text: str) -> bool:
    """Cookie 过期时站点常返回 200 + 登录页，长度还超过阈值，需单独识别。"""
    host = (urlparse(final_url).hostname or "").lower()
    if any(host.startswith(prefix) for prefix in AUTH_WALL_HOST_PREFIXES):
        return True
    head = html_text[:4000]
    return any(marker in head for marker in AUTH_WALL_MARKERS)


def scrape(url: str, cookie: str = "", referer: str = "") -> ScrapeResult:
    """Fetch ``url`` directly. ``cookie``/``referer`` are injected when given."""
    # 微信只认 https：http 链接在部分出口上直接返回 501（curl_cffi 实测），
    # 而 https 同一路径正常，所以进入通道前先升级。
    if urlparse(url).hostname == "mp.weixin.qq.com" and url.startswith("http://"):
        url = "https://" + url[len("http://") :]

    headers = {}
    if cookie:
        headers["Cookie"] = cookie
    if referer:
        headers["Referer"] = referer

    try:
        resp = http_client.get(url, headers=headers)
        resp.raise_for_status()
        text = http_client.response_text(resp)
    except Exception as exc:
        logger.warning("Direct scrape failed for %s: %s", url, exc)
        return ScrapeResult(markdown=None, source="direct", error=str(exc))

    if is_auth_wall(resp.url, text):
        host = urlparse(resp.url).hostname
        logger.warning("Direct scrape hit login wall for %s -> %s", url, host)
        return ScrapeResult(
            markdown=None,
            source="direct",
            error=f"Redirected to login/visitor wall ({host}); cookie likely expired",
        )

    # 纯文本/JSON/XML 不能做整页去标签：会删掉 Markdown 里的 HTML 示例、
    # 把段落压成一行。直接返回原文，与 local 通道保持一致。
    if http_client.is_plain_text(resp):
        plain = text.strip().lstrip("\ufeff")
        if looks_blocked(plain):
            return ScrapeResult(
                markdown=None, source="direct", error="Blocked by anti-scraping page"
            )
        if not plain:
            return ScrapeResult(markdown=None, source="direct", error="Empty body")
        return ScrapeResult(markdown=plain, source="direct")

    markdown = _extract_article(text)
    if looks_blocked(markdown):
        return ScrapeResult(markdown=None, source="direct", error="Blocked by anti-scraping page")
    if len(markdown) < config.MIN_CONTENT_LENGTH:
        return ScrapeResult(
            markdown=None,
            source="direct",
            error=f"Content too short ({len(markdown)} chars)",
        )
    return ScrapeResult(markdown=markdown, source="direct")
