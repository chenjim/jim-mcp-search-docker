"""统一出站取页：Chrome TLS 指纹 + 有限重试。

用 curl_cffi 代替 requests：同样的请求头，Python 的 TLS 指纹（JA3）才是
反爬真正看的东西。这里只负责把响应拿回来，正文抽取仍由各 scraper 处理。

重试只覆盖「换一次请求就可能好」的失败：连接错误、DNS、截断、5xx，
以及 429（固定等 1s，最多重试一次）。超时不重试——单个通道 60s 的超时
再翻倍，会把整批抓取拖死。
"""
import logging
import time
from typing import Mapping, Optional
from urllib.parse import urlparse

from charset_normalizer import from_bytes
from curl_cffi import requests as curl_requests
from curl_cffi.requests import exceptions as curl_exceptions

from src import config, url_guard

logger = logging.getLogger(__name__)

# curl_cffi 会自动生成与该浏览器版本匹配的 UA / sec-ch-ua / TLS 指纹
IMPERSONATE = "chrome"

# 服务器临时性问题，按剩余重试次数退避重试
RETRY_STATUS = frozenset({500, 502, 503, 504})

# 429 单独处理：限流重试间隔固定 1s，且整次请求最多只重试一次
RATE_LIMIT_STATUS = 429
RATE_LIMIT_DELAY = 1.0

# 连接层失败；Timeout 刻意不在内（见模块说明）。SSLError 是 ConnectionError
# 的子类，但证书/协议错误重试一次也不会好，单独排除。
RETRYABLE_ERRORS = (
    curl_exceptions.ConnectionError,
    curl_exceptions.DNSError,
    curl_exceptions.IncompleteRead,
    curl_exceptions.ContentDecodingError,
    curl_exceptions.ProxyError,
)
NON_RETRYABLE_ERRORS = (
    curl_exceptions.SSLError,
    curl_exceptions.CertificateVerifyError,
)

RETRY_DELAY = 0.5

# 可直接当正文的纯文本类型；XHTML/SVG 虽然以 +xml 结尾，但属于标记文档，
# 仍应交给正文抽取，不能把整页标签当正文返回。
_TEXT_CONTENT_TYPES = {"application/json", "application/xml", "application/yaml"}
_TEXT_TYPE_SUFFIXES = ("+json", "+xml")
_MARKUP_XML_TYPES = {"application/xhtml+xml", "image/svg+xml"}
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


def is_plain_text(resp) -> bool:
    """响应是不是可直接当正文的纯文本（而非 HTML/XHTML）。"""
    headers = getattr(resp, "headers", None) or {}
    ctype = (headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ctype in _TEXT_CONTENT_TYPES:
        return True
    if ctype.startswith("text/") and ctype != "text/html":
        return True
    if ctype.endswith(_TEXT_TYPE_SUFFIXES) and ctype not in _MARKUP_XML_TYPES:
        return True
    if ctype not in _OPAQUE_CONTENT_TYPES:
        return False
    path = urlparse(getattr(resp, "url", "") or "").path.lower()
    if not path.endswith(_TEXT_URL_EXTENSIONS):
        return False
    # 有些老站点不给 Content-Type，路径却以 .md/.txt 结尾；正文以 < 开头
    # 说明仍是 HTML，不能当纯文本原样返回。
    sample = (getattr(resp, "content", b"") or b"")[:512].lstrip()
    return not sample.startswith(b"<")


def _ensure_safe_final_url(requested: str, resp) -> None:
    """跟随重定向后，最终 URL 也要过一遍内网黑名单。"""
    final_url = getattr(resp, "url", "") or ""
    if not final_url or final_url == requested:
        return
    guard_error = url_guard.check_url(final_url)
    if guard_error:
        raise url_guard.UnsafeURLError(
            f"Redirected to blocked URL: {guard_error}"
        )


def get(
    url: str,
    headers: Optional[Mapping[str, str]] = None,
    retries: Optional[int] = None,
):
    """GET ``url`` with browser impersonation and bounded retries.

    ``retries`` 是「额外重试次数」，默认取 JIM_SEARCH_SCRAPE_RETRIES。
    返回 curl_cffi 的 Response，调用方仍需自行 ``raise_for_status()``。
    """
    extra = max(
        0, int(config.SCRAPE_RETRIES if retries is None else retries)
    )
    attempts = extra + 1
    last_error: Optional[Exception] = None
    rate_limit_retried = False

    guard_error = url_guard.check_url(url)
    if guard_error:
        raise url_guard.UnsafeURLError(guard_error)

    for attempt in range(attempts):
        try:
            resp = curl_requests.get(
                url,
                headers=dict(headers) if headers else None,
                impersonate=IMPERSONATE,
                proxies=config.PROXIES or None,
                timeout=config.SCRAPE_TIMEOUT,
                allow_redirects=True,
            )
        except RETRYABLE_ERRORS as exc:
            last_error = exc
            if isinstance(exc, NON_RETRYABLE_ERRORS):
                raise
            if attempt + 1 >= attempts:
                raise
            logger.info(
                "Fetch retry %d/%d for %s: %s", attempt + 1, extra, url, exc
            )
            time.sleep(RETRY_DELAY * (attempt + 1))
            continue

        if resp.status_code == RATE_LIMIT_STATUS:
            # 429 固定等 1s，且不重复重试；没有剩余次数或已重试过就返回，
            # 交给上层 fallback，避免反复撞限流。
            if not rate_limit_retried and extra > 0 and attempt + 1 < attempts:
                rate_limit_retried = True
                logger.info(
                    "Rate limited (429) by %s, retry once after %.0fs",
                    url,
                    RATE_LIMIT_DELAY,
                )
                time.sleep(RATE_LIMIT_DELAY)
                continue
            _ensure_safe_final_url(url, resp)
            return resp

        if resp.status_code in RETRY_STATUS and attempt + 1 < attempts:
            logger.info(
                "Fetch retry %d/%d for %s: HTTP %d",
                attempt + 1,
                extra,
                url,
                resp.status_code,
            )
            time.sleep(RETRY_DELAY * (attempt + 1))
            continue

        _ensure_safe_final_url(url, resp)
        return resp

    # 理论上到不了：循环内要么 return 要么 raise
    raise last_error or RuntimeError(f"Fetch failed for {url}")


_MISSING = object()


def response_text(resp) -> str:
    """按响应头声明还原文本，缺省时用 charset_normalizer 探测。

    不能直接用 curl_cffi 的 ``encoding``：它在响应头没有 charset 时会回落到
    ``default_encoding``（默认 utf-8），永远不为空，GBK 页面会被静默解成乱码，
    登录墙/反爬特征词也就匹配不上。``charset_encoding`` 只反映响应头声明。
    """
    content = getattr(resp, "content", b"") or b""
    if not content:
        return ""

    declared = getattr(resp, "charset_encoding", _MISSING)
    if declared is _MISSING:
        # 兼容 requests 风格、没有 charset_encoding 的 Response（测试桩/其他实现）
        declared = getattr(resp, "encoding", None)
    if declared:
        try:
            return content.decode(declared, errors="replace")
        except (LookupError, UnicodeDecodeError):
            pass

    # 只用前 128KB 探测编码，避免整页扫描；再用探测结果解码全文
    best = from_bytes(content[:131072]).best()
    detected = best.encoding if best else "utf-8"
    return content.decode(detected, errors="replace")
