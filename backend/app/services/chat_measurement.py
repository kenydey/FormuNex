"""联网搜索批 0 度量（时效性占比 + 引用诚实性基线）。

方案：docs 见《FormuNex-主聊天联网搜索升级方案》批 0。
开关 ``chat_web_search_measurement_enabled`` 默认关；开启后主聊天每轮
打一行结构化日志（logger ``formunex.chat_measurement``），只记录、
不改变回答行为。离线汇总见 ``scripts/web_search_batch0_report.py``。

口径：
- 时效性需求：规则分类（中英关键词 + 年份引用），命中任一信号即
  ``timeliness=true`` 并记录命中的信号名。规则分类必有误差，批 0
  报告须抽样人工校准后报区间，不报伪精确数字。
- 引用诚实性基线：sources_audit summary 的 grade 分布；
  unsupported 率 = unsupported / 已判定 claim 数
  （supported+partial+unsupported+contradicted，unverified 不入分母）。
  无 audit（开关关/无 claim）时记 None，不记 0，避免污染基线。
- 问题原文不入日志（只记长度与哈希前缀），防日志泄漏业务内容。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re

logger = logging.getLogger("formunex.chat_measurement")

# 信号名 → 模式。顺序即记录顺序；新增信号须同步更新单测与批 0 报告口径。
_TIMELINESS_SIGNALS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("recent_time", re.compile(
        r"最新|最近|近期|今年|去年|明年|本月|上月|本周|今天|昨天|"
        r"latest|recent(ly)?|current(ly)?|this year|last year|today",
        re.IGNORECASE)),
    ("year_ref", re.compile(r"\b20(?:2[4-9]|3\d)\b|20(?:2[4-9]|3\d)年")),
    ("price_market", re.compile(
        r"价格|报价|行情|涨价|降价|市场价|售价|"
        r"\bprice\b|\bpricing\b|market (price|trend)",
        re.IGNORECASE)),
    ("regulation_change", re.compile(
        r"法规|新规|标准(更新|修订|发布)|生效|实施|限值(调整|更新)|"
        r"regulation|directive|effective (from|date)|new (rule|standard)",
        re.IGNORECASE)),
    ("news_event", re.compile(
        r"新闻|发布会|宣布|收购|合并|上市|投产|开工|"
        r"\bnews\b|announc\w+|acquisition|merger|launched",
        re.IGNORECASE)),
    ("version_release", re.compile(
        r"新版本|版本更新|升级版|第[一二三四五六七八九十\d]+版|"
        r"new version|release notes|changelog",
        re.IGNORECASE)),
    ("supplier_product", re.compile(
        r"供应商|厂家|品牌|型号|产品线|停产|"
        r"supplier|manufacturer|discontinued",
        re.IGNORECASE)),
)


def classify_timeliness(question: str) -> dict:
    """规则分类：返回 {timeliness: bool, signals: [命中信号名]}。"""
    q = question or ""
    signals = [name for name, pat in _TIMELINESS_SIGNALS if pat.search(q)]
    return {"timeliness": bool(signals), "signals": signals}


def unsupported_rate(sources_audit: dict | None) -> float | None:
    """unsupported / 已判定 claim；无 audit 或分母为 0 返回 None。"""
    if not isinstance(sources_audit, dict):
        return None
    summary = sources_audit.get("summary")
    if not isinstance(summary, dict):
        return None
    judged = sum(
        int(summary.get(k) or 0)
        for k in ("supported", "partial", "unsupported", "contradicted")
    )
    if judged <= 0:
        return None
    return int(summary.get("unsupported") or 0) / judged


def build_measurement_record(
    *,
    question: str,
    path: str,
    sources_audit: dict | None = None,
    reviewer: dict | None = None,
    data_sources: list | None = None,
    citation_count: int | None = None,
) -> dict:
    """构造一轮度量记录（纯函数，供在线埋点与离线脚本共用）。"""
    cls = classify_timeliness(question)
    summary = (sources_audit or {}).get("summary") if isinstance(sources_audit, dict) else None
    return {
        "schema_version": 1,
        "path": path,  # sync | stream
        "question_len": len(question or ""),
        "question_hash": hashlib.sha256((question or "").encode("utf-8")).hexdigest()[:12],
        "timeliness": cls["timeliness"],
        "signals": cls["signals"],
        "claims_summary": summary,
        "unsupported_rate": unsupported_rate(sources_audit),
        "reviewer_status": (reviewer or {}).get("status") if isinstance(reviewer, dict) else None,
        "data_sources": list(data_sources or []),
        "citation_count": citation_count,
    }


def record_chat_turn(settings, **kwargs) -> dict | None:
    """开关开时打一行 JSON 日志并返回记录；关时返回 None、零副作用。

    任何异常只 debug 记录，绝不影响回答路径。
    """
    try:
        if not getattr(settings, "chat_web_search_measurement_enabled", False):
            return None
        record = build_measurement_record(**kwargs)
        logger.info("chat_measurement %s", json.dumps(record, ensure_ascii=False))
        return record
    except Exception as exc:  # noqa: BLE001 - 度量绝不阻塞回答
        logger.debug("chat measurement skipped: %s", exc)
        return None


def summarize_records(records: list[dict]) -> dict:
    """离线汇总：时效性占比 + unsupported 率分布（批 0 报告口径）。"""
    n = len(records)
    timely = sum(1 for r in records if r.get("timeliness"))
    rates = [r["unsupported_rate"] for r in records
             if isinstance(r.get("unsupported_rate"), (int, float))]
    signal_counts: dict[str, int] = {}
    for r in records:
        for s in r.get("signals") or []:
            signal_counts[s] = signal_counts.get(s, 0) + 1
    return {
        "turns": n,
        "timely_turns": timely,
        "timeliness_ratio": (timely / n) if n else None,
        "signal_counts": signal_counts,
        "unsupported_rate_turns": len(rates),
        "unsupported_rate_mean": (sum(rates) / len(rates)) if rates else None,
    }
