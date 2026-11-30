"""Core search & scrape logic shared by the HTTP API and the MCP server.

Keeping this transport-agnostic lets `main.py` (FastAPI) and `mcp_server.py`
(FastMCP) reuse the exact same provider/scraper fallback chains.
"""
import logging
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time as dtime, timedelta
from functools import partial
from typing import List, Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from src import config, cookies, recorder, routing, url_guard
from src.providers import ProviderQuotaError, SearchResult, normalize_url
from src.providers import (
    brave,
    firecrawl as firecrawl_search,
    tavily,
    parallel,
    duckduckgo,
    baidu,
    deepseek,
)
from src.scrapers import ScrapeResult
from src.scrapers import (
    local as local_scraper,
    jina as jina_scraper,
    deepseek as deepseek_scraper,
    parallel as parallel_scraper,
    firecrawl as firecrawl_scraper,
    direct as direct_scraper,
)

logger = logging.getLogger(__name__)

# Upper bounds mirroring the HTTP layer's pydantic limits, so the MCP entry
# point (which has no pydantic validation) is guarded the same way.
MAX_RESULTS = 20
MAX_SCRAPE_URLS = 20


class SearchError(Exception):
    """Raised when every search provider fails or returns nothing."""


_REGISTRY = {
    "brave": brave.search,
    "firecrawl": firecrawl_search.search,
    "tavily": tavily.search,
    "parallel": parallel.search,
    "baidu": baidu.search,
    "deepseek": deepseek.search,
    "duckduckgo": duckduckgo.search,
}

# Paid providers, in the fixed order used by the ``sequential`` mode.
# 兜底源（deepseek）不在这里：它只在主链全部失败后才被调用，见 FALLBACK_PROVIDERS。
_PAID_PROVIDERS = ("brave", "firecrawl", "tavily", "parallel", "baidu")

# Config attribute holding each provider's API key. Providers absent from this
# map (DuckDuckGo) have no key and are always considered configured.
_PROVIDER_KEY_ATTR = {
    "brave": "BRAVE_API_KEY",
    "firecrawl": "FIRECRAWL_API_KEY",
    "tavily": "TAVILY_API_KEY",
    "parallel": "PARALLEL_API_KEY",
    "baidu": "BAIDU_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
}

# Provider name -> timestamp it recovers after an auth/quota failure. Guarded by
# a lock because concurrent requests mutate it from worker threads.
_COOLDOWN_UNTIL: dict[str, float] = {}
_COOLDOWN_LOCK = threading.Lock()


def _local_timezone() -> ZoneInfo:
    try:
        return ZoneInfo(config.TIMEZONE)
    except Exception:
        logger.warning("Unknown timezone %r, falling back to UTC", config.TIMEZONE)
        return ZoneInfo("UTC")


def _next_midnight_ts() -> float:
    """Timestamp of the next local midnight, when a tripped provider recovers."""
    now = datetime.now(_local_timezone())
    tomorrow = now.date() + timedelta(days=1)
    return datetime.combine(tomorrow, dtime.min, tzinfo=now.tzinfo).timestamp()


def _trip_breaker(name: str) -> None:
    """Disable a provider until the next local midnight."""
    until = _next_midnight_ts()
    with _COOLDOWN_LOCK:
        _COOLDOWN_UNTIL[name] = until
    logger.warning(
        "Provider %s disabled until %s after quota/auth error",
        name,
        datetime.fromtimestamp(until).isoformat(timespec="seconds"),
    )


def _is_cooling(name: str) -> bool:
    with _COOLDOWN_LOCK:
        return time.time() < _COOLDOWN_UNTIL.get(name, 0.0)


def _is_available(name: str) -> bool:
    """Available = API key configured and not tripped by the daily breaker."""
    attr = _PROVIDER_KEY_ATTR.get(name)
    if attr and not getattr(config, attr, None):
        return False
    return not _is_cooling(name)


def _fallback_names(names: List[str]) -> List[str]:
    """``JIM_SEARCH_FALLBACK_PROVIDERS`` 中可用、且不在主链里的源。"""
    extra: List[str] = []
    for name in config.FALLBACK_PROVIDERS:
        if not name or name in names or name in extra:
            continue
        if name not in _REGISTRY:
            logger.warning("Unknown fallback provider %r in JIM_SEARCH_FALLBACK_PROVIDERS", name)
            continue
        if not _is_available(name):
            logger.info("Fallback provider %s skipped (no key or tripped)", name)
            continue
        extra.append(name)
    return extra


def _configured_chain() -> List[str]:
    """``JIM_SEARCH_PROVIDER_ORDER`` 展开出的基础顺序（路由关闭时的完整链）。"""
    setting = (config.SEARCH_PROVIDER_ORDER or "random").strip().lower()
    names: List[str]
    shuffled = False
    if setting.startswith("shuffle:"):
        setting = setting.split(":", 1)[1].strip()
        shuffled = True
    if setting == "random":
        names = [name for name in _PAID_PROVIDERS if _is_available(name)]
        random.shuffle(names)
        logger.info("Random provider order: %s", names)
    elif setting == "sequential":
        names = [name for name in _PAID_PROVIDERS if _is_available(name)]
    else:
        names = []
        for raw in setting.split(","):
            name = raw.strip()
            if not name:
                continue
            if name not in _REGISTRY:
                logger.warning("Unknown search provider %r in JIM_SEARCH_PROVIDER_ORDER", name)
                continue
            if name not in names:
                names.append(name)
        if shuffled and names:
            random.shuffle(names)
    return names


def _provider_chain(query: Optional[str] = None):
    """Build the ordered provider chain.

    开启 ``JIM_SEARCH_ROUTING``（默认）且给了 query 时，链首由
    ``routing.classify`` 按类型决定（中文政策→DeepSeek、英文文档→Parallel 等），
    再按 ``JIM_SEARCH_PROVIDER_ORDER`` 的顺序补齐剩余源；关掉路由则完全沿用
    下面的基础顺序。

    ``random`` shuffles the *available* paid providers to spread free quota
    evenly; ``sequential`` keeps the fixed Brave → Firecrawl → Tavily → Parallel
    order. An explicit comma-separated list (e.g. ``tavily,brave``) is honoured
    as-is — those providers are tried even when unconfigured or tripped, since
    the user named them. A ``shuffle:`` prefixed list (e.g.
    ``shuffle:brave,tavily,parallel,baidu``) restricts membership to the named
    providers but randomises their order per request, spreading free quota
    evenly across exactly that set.

    ``JIM_SEARCH_FALLBACK_PROVIDERS`` (default empty; e.g. ``deepseek``) is
    appended after the main chain and before DuckDuckGo, so a cheap backstop is
    only billed when the primary sources fail or return nothing. Fallbacks are
    skipped when unconfigured or tripped.

    DuckDuckGo is always appended last as the zero-cost fallback unless it is
    listed explicitly.
    """
    base = _configured_chain()
    route = None
    if config.ROUTING_ENABLED and query:
        route = routing.classify(query)
        routed = [name for name in routing.providers_for(query) if _is_available(name)]
        setting = (config.SEARCH_PROVIDER_ORDER or "random").strip().lower()
        if setting not in ("random", "sequential"):
            # 显式列表和 shuffle 同时是白名单：路由只调整名单内优先级。
            allowed = set(base)
            routed = [name for name in routed if name in allowed]
        names = routed + [name for name in base if name not in routed]
    else:
        names = list(base)

    names.extend(name for name in _fallback_names(names) if name not in names)
    if "duckduckgo" not in names:
        names.append("duckduckgo")
    logger.info("Provider order (%s): %s", route or "no-route", names)
    return [(name, _REGISTRY[name]) for name in names]


def _attempt_record(
    name: str,
    ms: int,
    *,
    ok: bool,
    error: Optional[str] = None,
    count: Optional[int] = None,
    chars: Optional[int] = None,
    quota: bool = False,
    blocked: bool = False,
) -> dict:
    """search/scrape 共用的 attempts 结构，便于用同一套脚本分析。

    核心字段固定为 provider/ms/ok/error；搜索额外 count，抓取额外 chars；
    配额失败带 quota，反爬页带 blocked。
    """
    record = {"provider": name, "ms": int(ms), "ok": bool(ok), "error": error}
    if count is not None:
        record["count"] = int(count)
    if chars is not None:
        record["chars"] = int(chars)
    if quota:
        record["quota"] = True
    if blocked:
        record["blocked"] = True
    return record


def search(query: str, top: int = 10, freshness: Optional[str] = None) -> dict:
    """Search the web and return results (title/url/snippet) without scraping."""
    top = max(1, min(int(top), MAX_RESULTS))
    logger.info("Search request: q=%s top=%d freshness=%s", query, top, freshness)

    chain = _provider_chain(query)
    route = routing.classify(query) if config.ROUTING_ENABLED else None
    started = time.monotonic()
    raw_results: List[SearchResult] = []
    search_chain_used: List[str] = []
    attempts: List[dict] = []
    last_error: Optional[str] = None

    for name, provider_fn in chain:
        attempt_started = time.monotonic()
        try:
            results = provider_fn(query, count=top, freshness=freshness)
        except ProviderQuotaError as exc:
            # Auth/quota failure: stop wasting a fallback attempt per request today.
            _trip_breaker(name)
            last_error = str(exc)
            ms = int((time.monotonic() - attempt_started) * 1000)
            attempts.append(
                _attempt_record(
                    name, ms, ok=False, error=str(exc), count=0, quota=True
                )
            )
            continue
        except Exception as exc:
            logger.warning("Provider %s raised exception: %s", name, exc)
            last_error = str(exc)
            ms = int((time.monotonic() - attempt_started) * 1000)
            attempts.append(
                _attempt_record(name, ms, ok=False, error=str(exc), count=0)
            )
            continue

        usable_results = [r for r in results if normalize_url(r.url)]
        ms = int((time.monotonic() - attempt_started) * 1000)
        attempts.append(
            _attempt_record(
                name, ms, ok=bool(usable_results), count=len(results)
            )
        )
        if usable_results:
            raw_results = usable_results
            search_chain_used.append(name)
            break
        logger.info("Provider %s returned no usable results", name)

    # Deduplicate by normalized URL and trim to top
    seen: set[str] = set()
    results_out: List[dict] = []
    for r in raw_results:
        key = normalize_url(r.url)
        if key and key not in seen:
            seen.add(key)
            results_out.append({"title": r.title, "url": r.url, "snippet": r.snippet})
        if len(results_out) >= top:
            break

    entry = {
        "event": "search",
        "query": query,
        "top": top,
        "freshness": freshness,
        "route": route,
        "chain_planned": [name for name, _ in chain],
        "attempts": attempts,
        "chain_used": search_chain_used,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "result_count": len(results_out),
        "results": [
            {"rank": i + 1, "title": r["title"], "url": r["url"], "snippet": r["snippet"]}
            for i, r in enumerate(results_out)
        ],
    }
    if not results_out:
        entry["error"] = last_error or "All search providers returned no results"
    recorder.record("search", entry)

    if not results_out:
        raise SearchError(
            f"All search providers failed or returned no results. Last error: {last_error}"
        )

    return {
        "query": query,
        "search_chain_used": search_chain_used,
        "results": results_out,
        "metadata": {"total_results": len(results_out), "route": route},
    }


def _truncate(markdown: str, max_chars: Optional[int]) -> str:
    limit = config.MAX_CHARS if max_chars is None else max(0, int(max_chars))
    if limit and limit > 0 and len(markdown) > limit:
        return markdown[:limit]
    return markdown


def _is_wechat(url: str) -> bool:
    """mp.weixin.qq.com 走专用直连通道，绕过 jina/Firecrawl 的反爬拦截。"""
    try:
        return urlparse(url).hostname == "mp.weixin.qq.com"
    except ValueError:
        return False


def _is_blocked(markdown: str) -> bool:
    """命中反爬/占位页特征词即视为抓取失败，继续 fallback。

    判定与 direct 通道共用：反爬页都是短壳页，长页面里的 captcha 字样
    通常只是站内 JS 变量名（实测今日头条正常页面也含），不能据此判失败。
    """
    return direct_scraper.looks_blocked(markdown)


def _finish(result: ScrapeResult, max_chars: Optional[int]) -> ScrapeResult:
    if result.markdown:
        return result.model_copy(
            update={"markdown": _truncate(result.markdown, max_chars)}
        )
    return result


def _run_channel(name: str, call, attempts: List[dict]):
    """Run one scrape channel, append its attempt record, return (result, ok).

    记录每个通道而不只是最终命中源：没有这张表，就无法回答「local 占比
    涨了多少、jina 是不是又被白烧一次」。
    """
    started = time.monotonic()
    try:
        result = call()
    except Exception as exc:
        logger.warning("Scraper %s raised: %s", name, exc)
        result = ScrapeResult(markdown=None, source=name, error=str(exc))

    blocked = _is_blocked(result.markdown)
    ok = bool(result.markdown) and not blocked
    attempts.append(
        _attempt_record(
            name,
            ms=int((time.monotonic() - started) * 1000),
            ok=ok,
            error=result.error,
            chars=len(result.markdown or ""),
            blocked=blocked,
        )
    )
    return result, ok


def scrape_one(
    url: str,
    max_chars: Optional[int] = None,
    attempts: Optional[List[dict]] = None,
) -> ScrapeResult:
    """Scrape a single URL.

    通道选择：
    - 微信域名 → direct 专用通道（jina/Firecrawl 都拿不到微信正文）
    - JINA_ONLY_DOMAINS（默认 zhihu.com）→ 跳过本地抽取与 direct，直连注定过不了 JS 挑战
    - 配了 cookie 的域名 → 优先带 cookie 的本地正文抽取；抽不出正文（论坛/列表页）再带 cookie 直连
    - 其余 → 本地 HTML 正文抽取（trafilatura，丢掉 header/footer/nav）
    - 便宜通道失败、过短或命中反爬 → jina → DeepSeek Fetch → Parallel → Firecrawl 兜底
    - 非 cookie 域名最后还有 direct 整页兜底

    反爬/占位页内容（短壳页命中特征词）会被判失败并继续 fallback。

    ``attempts`` 传入一个列表时，每个通道的 provider/ms/chars/ok/error 会追加
    进去，供 ``_safe_scrape_one`` 写进 JSONL；不传则只返回结果。
    """
    attempts = [] if attempts is None else attempts

    guard_error = url_guard.check_url(url)
    if guard_error:
        logger.warning("Scrape blocked for %s: %s", url, guard_error)
        return ScrapeResult(markdown=None, source="", error=guard_error)

    if _is_wechat(url):
        result, _ = _run_channel(
            "direct", lambda: direct_scraper.scrape(url), attempts
        )
        return _finish(result, max_chars)

    jina_only = cookies.matches_domain(url, config.JINA_ONLY_DOMAINS)
    cookie_name = "" if jina_only else cookies.cookie_name_for(url, config.COOKIE_MAP)
    cookie = cookies.load_cookie(cookie_name) if cookie_name else ""
    cheap_tried = False

    if cookie and config.COOKIE_FIRST:
        cheap_tried = True
        referer = cookies.referer_for(url)
        # trafilatura 只擅长文章页；论坛/列表页抽不出正文时退回旧的整页去标签，
        # 避免 cookie 通道在非文章页上直接白丢，落到 jina 烧额度。
        for name, scraper in (("local", local_scraper), ("direct", direct_scraper)):
            result, ok = _run_channel(
                name,
                partial(scraper.scrape, url, cookie=cookie, referer=referer),
                attempts,
            )
            if ok:
                return _finish(result, max_chars)
            logger.info("Cookie %s scrape missed for %s: %s", name, url, result.error)
    elif not jina_only:
        result, ok = _run_channel(
            "local", lambda: local_scraper.scrape(url), attempts
        )
        if ok:
            return _finish(result, max_chars)
        logger.info("Local scrape missed for %s: %s", url, result.error)

    for name, scraper in (
        ("jina", jina_scraper),
        ("deepseek", deepseek_scraper),
        ("parallel", parallel_scraper),
        ("firecrawl", firecrawl_scraper),
    ):
        if scraper is parallel_scraper:
            call = partial(scraper.scrape, url, max_chars=max_chars)
        else:
            call = partial(scraper.scrape, url)
        result, ok = _run_channel(name, call, attempts)
        if ok:
            return _finish(result, max_chars)
        logger.info("Scraper %s skipped for %s: %s", name, url, result.error)

    if jina_only or cheap_tried:
        reason = "jina-only domain, direct skipped" if jina_only else "cookie channels already tried"
        return ScrapeResult(markdown=None, source="", error=f"All channels failed ({reason})")
    result, _ = _run_channel(
        "direct", lambda: direct_scraper.scrape(url), attempts
    )
    return _finish(result, max_chars)


def _safe_scrape_one(url: str, max_chars: Optional[int]) -> ScrapeResult:
    """Wrap scrape_one so a single failure can't abort the whole batch."""
    started = time.monotonic()
    attempts: List[dict] = []
    try:
        result = scrape_one(url, max_chars, attempts)
    except Exception as exc:
        logger.warning("Scrape raised for %s: %s", url, exc)
        result = ScrapeResult(markdown=None, source="", error=str(exc))

    recorder.record(
        "scrape",
        {
            "event": "scrape",
            "url": url,
            "status": "ok" if result.markdown else "failed",
            "source": result.source or None,
            "chars": len(result.markdown or ""),
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "attempts": attempts,
            "error": result.error,
        },
    )
    return result


def scrape_urls(
    urls: List[str],
    concurrency: Optional[int] = None,
    max_chars: Optional[int] = None,
) -> dict:
    """Scrape multiple URLs concurrently, preserving input order."""
    urls = list(urls)[:MAX_SCRAPE_URLS]
    if not urls:
        return {
            "scrape_chain_used": [],
            "results": [],
            "metadata": {"scraped_count": 0, "failed_count": 0},
        }

    workers = concurrency or config.SCRAPE_CONCURRENCY
    workers = max(1, min(workers, len(urls), MAX_SCRAPE_URLS))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda u: _safe_scrape_one(u, max_chars), urls))

    scrape_chain_used: List[str] = []
    out: List[dict] = []
    scraped_count = 0
    failed_count = 0

    for url, result in zip(urls, results):
        ok = bool(result.markdown)
        if ok:
            scraped_count += 1
            if result.source and result.source not in scrape_chain_used:
                scrape_chain_used.append(result.source)
        else:
            failed_count += 1

        out.append(
            {
                "url": url,
                "markdown": result.markdown,
                "scrape_source": result.source if ok else None,
                "status": "ok" if ok else "failed",
                "error": None if ok else result.error,
            }
        )

    return {
        "scrape_chain_used": scrape_chain_used,
        "results": out,
        "metadata": {"scraped_count": scraped_count, "failed_count": failed_count},
    }
