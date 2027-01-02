"""主聊天联网搜索增广（批 1 后端接线）。

开关开时每轮至多一次 ``search_internet``（Tavily → SerpAPI → DDG 兜底链），
结果只活在本轮 citations、不入库。任何失败都降级为原 sources + meta 里
明示 degraded_reason，绝不抛、绝不阻塞回答。
"""
from __future__ import annotations

import concurrent.futures as _cf
import hashlib
import logging
import re
import threading
import time
from collections import OrderedDict
from datetime import date, timedelta
from typing import Any

from ..domain.schemas import Evidence

logger = logging.getLogger(__name__)

# web 来源判据（与 literature._is_weblike / content_filter._is_weblike 同口径；
# CNIPA (web) 是专利内容，豁免）。SerpAPI 文献档（Scholar/Patents）不含
# "(web)" 标记，不会被误判为网页证据。
_WEB_SOURCE_MARKERS = ("tavily", "duckduckgo", "duck", "internet", "(web)")


def is_web_evidence(ev: Any) -> bool:
    """Evidence（或 dict）是否为通用网页搜索结果。"""
    if isinstance(ev, dict):
        source = str(ev.get("source") or "")
    else:
        source = str(getattr(ev, "source", "") or "")
    s = source.lower()
    if "cnipa" in s:
        return False
    return any(marker in s for marker in _WEB_SOURCE_MARKERS)


# ---------------------------------------------------------------------------
# 日期解析 / 归一（补 G2：pub_date 统一 ISO YYYY-MM-DD，解析失败存 None）
# ---------------------------------------------------------------------------

_RELATIVE_RE = re.compile(
    r"(\d+)\s*(minute|hour|day|week|month|year)s?\s+ago", re.IGNORECASE
)
_RELATIVE_ZH_RE = re.compile(r"(\d+)\s*(分钟|小时|天|周|个月|月|年)前")
_ABS_FORMATS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%Y.%m.%d",
    "%Y年%m月%d日",
    "%b %d, %Y",
    "%B %d, %Y",
    "%d %b %Y",
    "%d %B %Y",
)


def parse_pub_date(
    value: Any, *, today: date | None = None
) -> tuple[str | None, bool]:
    """把 provider 日期解析为 (ISO 日期, 是否近似)。失败返回 (None, False)。

    相对日期（"3 days ago" / "3天前" / "yesterday" / "昨天"）按抓取日
    换算并标近似；未来日期（> 明天）视为坏元数据丢弃。
    """
    if value is None:
        return None, False
    text = str(value).strip()
    if not text:
        return None, False
    today = today or date.today()

    lowered = text.lower()
    if lowered in ("yesterday", "昨天"):
        return (today - timedelta(days=1)).isoformat(), True
    if lowered in ("today", "今天"):
        return today.isoformat(), True

    m = _RELATIVE_RE.search(text)
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        days = {
            "minute": 0,
            "hour": 0,
            "day": n,
            "week": 7 * n,
            "month": 30 * n,
            "year": 365 * n,
        }[unit]
        return (today - timedelta(days=days)).isoformat(), True
    m = _RELATIVE_ZH_RE.search(text)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        days = {
            "分钟": 0,
            "小时": 0,
            "天": n,
            "周": 7 * n,
            "个月": 30 * n,
            "月": 30 * n,
            "年": 365 * n,
        }[unit]
        return (today - timedelta(days=days)).isoformat(), True

    # ISO datetime / date：取日期段。
    iso_head = text[:10]
    for fmt in _ABS_FORMATS:
        for candidate in (iso_head, text):
            try:
                parsed = date.fromisoformat(candidate) if fmt == "%Y-%m-%d" else None
            except ValueError:
                parsed = None
            if parsed is None:
                try:
                    from datetime import datetime

                    parsed = datetime.strptime(candidate, fmt).date()
                except ValueError:
                    continue
            if parsed > today + timedelta(days=1):
                return None, False
            return parsed.isoformat(), False
    return None, False


def normalize_evidence_date(ev: Evidence) -> Evidence:
    """归一单条证据的 pub_date/pub_year（无日期保持 None，不编造）。"""
    iso, _approx = parse_pub_date(getattr(ev, "pub_date", None))
    if iso is None:
        if getattr(ev, "pub_date", None):
            return ev.model_copy(update={"pub_date": None})
        return ev
    return ev.model_copy(
        update={"pub_date": iso, "pub_year": int(iso[:4])}
    )


# ---------------------------------------------------------------------------
# 进程内 TTL 缓存（同查询 15 分钟；失败/空结果不缓存）
# ---------------------------------------------------------------------------

_CACHE_MAX = 512
_cache: "OrderedDict[tuple[str, int], tuple[float, list[Evidence], dict]]" = (
    OrderedDict()
)
_cache_lock = threading.Lock()
# 进程级并发闸：多用户同开滑块时至多 4 路 provider 调用，超限排队至超时降级。
_search_semaphore = threading.BoundedSemaphore(4)


def _clear_web_search_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _cache_key(query: str, limit: int) -> tuple[str, int]:
    normalized = " ".join((query or "").strip().lower().split())
    return normalized, limit


def _cache_get(key: tuple[str, int]) -> tuple[list[Evidence], dict] | None:
    now = time.monotonic()
    with _cache_lock:
        entry = _cache.get(key)
        if entry is None:
            return None
        expires, hits, meta = entry
        if now >= expires:
            del _cache[key]
            return None
        _cache.move_to_end(key)
        return [h.model_copy() for h in hits], dict(meta)


def _cache_put(
    key: tuple[str, int], hits: list[Evidence], meta: dict, ttl_sec: float
) -> None:
    if ttl_sec <= 0 or not hits:
        return
    with _cache_lock:
        _cache[key] = (
            time.monotonic() + ttl_sec,
            [h.model_copy() for h in hits],
            dict(meta),
        )
        _cache.move_to_end(key)
        while len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)


# ---------------------------------------------------------------------------
# 增广主函数
# ---------------------------------------------------------------------------


def _base_meta() -> dict[str, Any]:
    return {
        "requested": True,
        "performed": False,
        "provider": None,
        "result_count": 0,
        "cited_count": 0,
        "cached": False,
        "date_min": None,
        "date_max": None,
        "date_approx": False,
        "degraded_reason": None,
        "latency_ms": None,
    }


def _dedupe_append(
    sources: list[Evidence], hits: list[Evidence]
) -> tuple[list[Evidence], int]:
    seen = {
        (e.identifier or "").strip().lower().rstrip("/")
        for e in sources
        if (e.identifier or "").strip()
    }
    out = list(sources)
    added = 0
    for hit in hits:
        ident = (hit.identifier or "").strip()
        if not ident or not (hit.snippet or "").strip():
            continue
        key = ident.lower().rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        out.append(hit)
        added += 1
    return out, added


def _meta_from_hits(meta: dict, hits: list[Evidence], added: int) -> dict:
    dates = sorted(h.pub_date for h in hits if h.pub_date)
    meta["performed"] = True
    meta["provider"] = hits[0].source if hits else None
    meta["result_count"] = added
    meta["date_min"] = dates[0] if dates else None
    meta["date_max"] = dates[-1] if dates else None
    return meta


def augment_with_web(
    query: str, sources: list[Evidence], *, settings: Any
) -> tuple[list[Evidence], dict]:
    """联网搜索并把结果并入 sources。返回 (sources, web_meta)，永不抛。

    调用方负责总闸与请求开关判定；本函数只做搜索本身。查询文本不入日志
    （只记哈希前缀，与批 0 度量同口径）。
    """
    meta = _base_meta()
    q = (query or "").strip()
    if not q:
        meta["degraded_reason"] = "empty_query"
        return sources, meta
    limit = max(1, min(10, int(getattr(settings, "chat_web_search_limit", 5) or 5)))
    timeout = float(getattr(settings, "chat_web_search_timeout_sec", 8.0) or 8.0)
    ttl = float(getattr(settings, "chat_web_search_cache_ttl_sec", 900) or 0)
    t0 = time.monotonic()

    key = _cache_key(q, limit)
    cached = _cache_get(key)
    if cached is not None:
        hits, cached_meta = cached
        merged, added = _dedupe_append(sources, hits)
        meta.update(cached_meta)
        meta["cached"] = True
        meta["result_count"] = added
        meta["latency_ms"] = round((time.monotonic() - t0) * 1000)
        _log(meta, q)
        return merged, meta

    def _call() -> list[Evidence]:
        # 信号量在 worker 内持有：超时放弃等待时，实际 provider 调用仍受
        # 并发上限约束，不会因孤儿线程打爆配额。
        if not _search_semaphore.acquire(timeout=max(timeout, 0.1)):
            raise TimeoutError("web search concurrency limit")
        try:
            from .literature import search_internet

            return search_internet(q, limit=limit)
        finally:
            _search_semaphore.release()

    # 不用 with：其 __exit__ 做 shutdown(wait=True)，会把超时等待抵消到
    # provider 调用真正结束（审核批1#22）。超时即降级返回；孤儿线程仍受
    # _search_semaphore 并发上限约束，结束后自行退出。
    executor = _cf.ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="chat-web-search"
    )
    try:
        hits = executor.submit(_call).result(timeout=max(timeout, 0.1))
    except _cf.TimeoutError:
        meta["degraded_reason"] = "timeout"
        meta["latency_ms"] = round((time.monotonic() - t0) * 1000)
        _log(meta, q)
        return sources, meta
    except Exception as exc:  # noqa: BLE001 — 降级明示，不阻塞回答
        logger.debug("chat web search failed: %s", exc)
        meta["degraded_reason"] = "failed"
        meta["latency_ms"] = round((time.monotonic() - t0) * 1000)
        _log(meta, q)
        return sources, meta
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    hits = [normalize_evidence_date(h) for h in (hits or [])[:limit]]
    meta["latency_ms"] = round((time.monotonic() - t0) * 1000)
    if not hits:
        meta["performed"] = True
        meta["degraded_reason"] = "empty"
        _log(meta, q)
        return sources, meta

    merged, added = _dedupe_append(sources, hits)
    _meta_from_hits(meta, hits, added)
    if added == 0:
        # 搜到了但与已有证据全重复：仍算 performed，条数如实为 0。
        meta["degraded_reason"] = "duplicate"
    _cache_put(key, hits, {k: meta[k] for k in (
        "performed", "provider", "date_min", "date_max", "date_approx",
    )}, ttl)
    _log(meta, q)
    return merged, meta


def merge_prefetched_web(
    sources: list[Evidence], hits: list[Evidence], meta: dict | None
) -> tuple[list[Evidence], dict]:
    """把 plan 前预搜的 hits 并入 sources（批 2 实时 step 拆分）。

    预搜时 sources 尚不存在（KB 检索在 plan 内），去重须在合并时对
    真实 sources 再做一遍，result_count 语义与 augment_with_web 一致
    （实际新增条数；全重复标 duplicate）。失败/空 meta 原样透传。
    """
    merged, added = _dedupe_append(sources, list(hits or []))
    out = dict(meta or {})
    if out.get("performed") and hits:
        out["result_count"] = added
        if added == 0 and not out.get("degraded_reason"):
            out["degraded_reason"] = "duplicate"
    return merged, out


def _log(meta: dict, query: str) -> None:
    logger.info(
        "chat web search: provider=%s count=%s cached=%s degraded=%s "
        "latency_ms=%s qhash=%s",
        meta.get("provider"),
        meta.get("result_count"),
        meta.get("cached"),
        meta.get("degraded_reason"),
        meta.get("latency_ms"),
        hashlib.sha256((query or "").encode("utf-8")).hexdigest()[:12],
    )


def web_notices(meta: dict | None) -> list[dict]:
    """联网状态 → 用户可见 notices（performed/empty/failed 三态明示）。"""
    if not meta or not meta.get("requested"):
        return []
    reason = meta.get("degraded_reason")
    if reason == "disabled":
        return []  # 部署方总闸关：前端本就不显示滑块，不报噪音
    if reason in ("failed", "timeout"):
        return [{
            "code": "web_search_failed",
            "message": "联网搜索失败，本轮仅用知识库回答",
        }]
    if reason in ("empty", "empty_query"):
        return [{
            "code": "web_search_empty",
            "message": "联网未找到相关结果，本轮仅用知识库回答",
        }]
    if meta.get("performed"):
        provider = meta.get("provider") or "web"
        count = meta.get("result_count") or 0
        date_min, date_max = meta.get("date_min"), meta.get("date_max")
        if date_min and date_max and date_min != date_max:
            dates = f"，日期 {date_min} 至 {date_max}"
        elif date_min:
            dates = f"，日期 {date_min}"
        else:
            dates = "，日期未知"
        return [{
            "code": "web_search_performed",
            "message": f"本轮已联网搜索（{provider}，{count} 条{dates}）",
        }]
    return []


def finalize_web_meta(meta: dict | None, citations: list) -> dict | None:
    """回填实际进 citations 的 web 条数（搜到未引比例供评测）。"""
    if not meta:
        return None
    out = dict(meta)
    out["cited_count"] = sum(1 for c in (citations or []) if is_web_evidence(c))
    return out
