"""统一出站取页：Chrome TLS 指纹 + 有限重试。

用 curl_cffi 代替 requests：同样的请求头，Python 的 TLS 指纹（JA3）才是
反爬真正看的东西。这里只负责把响应拿回来，正文抽取仍由各 scraper 处理。

重试只覆盖「换一次请求就可能好」的失败：连接错误、DNS、截断，以及
429/5xx。超时不重试——单个通道 60s 的超时再翻倍，会把整批抓取拖死。
"""
import logging
import time
from typing import Mapping, Optional

from charset_normalizer import from_bytes
from curl_cffi import requests as curl_requests
from curl_cffi.requests import exceptions as curl_exceptions

from src import config

logger = logging.getLogger(__name__)

# curl_cffi 会自动生成与该浏览器版本匹配的 UA / sec-ch-ua / TLS 指纹
IMPERSONATE = "chrome"

# 服务器临时性问题，重试一次通常能过
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})

# 连接层失败；Timeout 刻意不在内（见模块说明）
RETRYABLE_ERRORS = (
    curl_exceptions.ConnectionError,
    curl_exceptions.DNSError,
    curl_exceptions.IncompleteRead,
    curl_exceptions.ChunkedEncodingError,
)

RETRY_DELAY = 0.5


def get(
    url: str,
    headers: Optional[Mapping[str, str]] = None,
    retries: Optional[int] = None,
):
    """GET ``url`` with browser impersonation and bounded retries.

    ``retries`` 是「额外重试次数」，默认取 JIM_SEARCH_SCRAPE_RETRIES。
    返回 curl_cffi 的 Response，调用方仍需自行 ``raise_for_status()``。
    """
    extra = config.SCRAPE_RETRIES if retries is None else max(0, int(retries))
    attempts = extra + 1
    last_error: Optional[Exception] = None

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
            if attempt + 1 >= attempts:
                raise
            logger.info(
                "Fetch retry %d/%d for %s: %s", attempt + 1, extra, url, exc
            )
            time.sleep(RETRY_DELAY * (attempt + 1))
            continue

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

        return resp

    # 理论上到不了：循环内要么 return 要么 raise
    raise last_error or RuntimeError(f"Fetch failed for {url}")


def response_text(resp) -> str:
    """按响应头 charset 还原文本，缺省时用 charset_normalizer 探测。

    curl_cffi 没有 requests 的 ``apparent_encoding``；中文站响应头不带
    charset 时若直接按 UTF-8 解码，登录墙/反爬特征词会匹配不上。
    """
    content = getattr(resp, "content", b"") or b""
    if not content:
        return ""

    encoding = getattr(resp, "encoding", None)
    if encoding:
        try:
            return content.decode(encoding, errors="replace")
        except (LookupError, UnicodeDecodeError):
            pass

    # 只用前 128KB 探测编码，避免整页扫描；再用探测结果解码全文
    best = from_bytes(content[:131072]).best()
    detected = best.encoding if best else "utf-8"
    return content.decode(detected, errors="replace")
