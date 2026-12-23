"""联网搜索批 0 度量单测：分类口径、unsupported 率、开关零副作用、汇总。"""
from __future__ import annotations

from types import SimpleNamespace

from app.services.chat_measurement import (
    build_measurement_record,
    classify_timeliness,
    record_chat_turn,
    summarize_records,
    unsupported_rate,
)


def test_timeliness_signals_zh():
    assert classify_timeliness("最新的磷化液价格是多少")["timeliness"]
    assert "price_market" in classify_timeliness("磷化液价格")["signals"]
    assert "regulation_change" in classify_timeliness("VOC 限值调整何时生效")["signals"]
    assert "year_ref" in classify_timeliness("2026年卷材涂料标准")["signals"]


def test_timeliness_signals_en():
    assert classify_timeliness("latest price of zinc phosphate")["timeliness"]
    assert classify_timeliness("new version release notes")["timeliness"]


def test_non_timely_question():
    result = classify_timeliness("磷化膜的成膜机理是什么")
    assert result == {"timeliness": False, "signals": []}


def test_unsupported_rate_denominator_excludes_unverified():
    audit = {"summary": {"supported": 6, "partial": 2, "unsupported": 2,
                          "contradicted": 0, "unverified": 5}}
    assert unsupported_rate(audit) == 0.2


def test_unsupported_rate_none_when_no_audit_or_no_judged():
    assert unsupported_rate(None) is None
    assert unsupported_rate({"summary": {"unverified": 3}}) is None
    assert unsupported_rate({}) is None


def test_record_excludes_question_text():
    record = build_measurement_record(
        question="最新价格 secret-question", path="sync",
        sources_audit={"summary": {"supported": 1, "unsupported": 1}},
        reviewer={"status": "warning"}, data_sources=["kb"], citation_count=3)
    assert "secret-question" not in str(record)
    assert record["unsupported_rate"] == 0.5
    assert record["path"] == "sync" and record["citation_count"] == 3


def test_record_turn_flag_off_is_noop():
    settings = SimpleNamespace(chat_web_search_measurement_enabled=False)
    assert record_chat_turn(settings, question="最新价格", path="sync") is None


def test_record_turn_flag_on_returns_record():
    settings = SimpleNamespace(chat_web_search_measurement_enabled=True)
    record = record_chat_turn(settings, question="最新价格", path="stream")
    assert record is not None and record["timeliness"] is True


def test_record_turn_never_raises():
    settings = SimpleNamespace(chat_web_search_measurement_enabled=True)
    assert record_chat_turn(settings, question=None, path="sync") is not None


def test_summarize_records():
    records = [
        {"timeliness": True, "signals": ["price_market"], "unsupported_rate": 0.2},
        {"timeliness": False, "signals": [], "unsupported_rate": None},
        {"timeliness": True, "signals": ["price_market", "year_ref"], "unsupported_rate": 0.4},
    ]
    summary = summarize_records(records)
    assert summary["turns"] == 3 and summary["timely_turns"] == 2
    assert abs(summary["timeliness_ratio"] - 2 / 3) < 1e-9
    assert summary["signal_counts"] == {"price_market": 2, "year_ref": 1}
    assert abs(summary["unsupported_rate_mean"] - 0.3) < 1e-9


def test_summarize_empty():
    summary = summarize_records([])
    assert summary["timeliness_ratio"] is None
    assert summary["unsupported_rate_mean"] is None
