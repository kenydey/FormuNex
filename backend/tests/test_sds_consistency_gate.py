"""形态 B 批 5: SDS 一致性校验规则 + PLM 发布门（先警告后拦截）+ 模式内工具。

规则借鉴 sdsconv 的校验思想（H/P 有效性、H↔象形图↔信号词一致性、
CAS 校验位、成分行对齐），实现全部自有：期望值从 GHS 引擎现有表
（hazard_classes + label_elements）推导，词表用仓内 GB 30000 语句表，
CAS 复用 regulatory.cas。不引 Rust 核心。
"""
from __future__ import annotations

import itertools
from types import SimpleNamespace

from app.domain.gate_input import DocumentData, FormulationData, GateInput
from app.services.chat_chem_tools import (
    build_tool_context,
    execute_tool,
    openai_tool_schemas,
    structured_tool_data,
    summarize_tool_result,
)
from app.services.plm.ghs.label_elements import build_label
from app.services.plm.ghs.model import HazardOutcome
from app.services.plm.regulatory.hazard_classes import HAZARD_CLASSES
from app.services.plm.release import gate
from app.services.plm.sds_consistency import check_sds_consistency

GOOD = dict(h_codes=["H226", "H315"], p_codes=["P210", "P280"],
            pictograms=["GHS02", "GHS07"], signal_word="警告",
            components=[{"name": "二甲苯", "cas": "1330-20-7", "pct": 50.0}])


def _codes(result, severity):
    return {f["code"] for f in result["findings"] if f["severity"] == severity}


def test_consistent_draft_passes_clean():
    result = check_sds_consistency(**GOOD)
    assert result["ok"] is True
    assert result["findings"] == []


def test_deterministic_errors():
    result = check_sds_consistency(
        h_codes=["H999", "X1"], p_codes=["P999", "bad"], pictograms=["GHS99"],
        signal_word="注意",
        components=[{"name": "x", "cas": "1330-20-8", "pct": 120}])
    assert result["ok"] is False
    assert _codes(result, "error") == {
        "unknown_h_code", "invalid_h_code", "unknown_p_code", "invalid_p_code",
        "unknown_pictogram", "invalid_signal_word", "invalid_cas",
        "pct_out_of_range"}


def test_consistency_warnings_never_errors():
    result = check_sds_consistency(
        h_codes=["H314", "H319"], p_codes=["P101"], pictograms=["GHS09"],
        signal_word="警告")
    assert result["ok"] is True  # warnings only — nothing deterministic wrong
    assert {"pictogram_unjustified", "pictogram_missing",
            "signal_word_too_weak", "redundant_h",
            "p_code_unassociated"} <= _codes(result, "warning")


def test_signal_word_possibility_sets():
    # H228 is flammable solid 1 （危险） or 2 （警告）: both words are fine.
    for word in ("危险", "警告", "Danger", "Warning"):
        r = check_sds_consistency(h_codes=["H228"], pictograms=["GHS02"],
                                  signal_word=word)
        assert not [f for f in r["findings"]
                    if f["code"].startswith("signal_word")], word
    # H362 (lactation) carries no signal word and no pictogram.
    r = check_sds_consistency(h_codes=["H362"], pictograms=[],
                              signal_word="警告")
    assert "signal_word_unjustified" in _codes(r, "warning")


def test_component_rows():
    r = check_sds_consistency(components=[
        {"name": "甲", "cas": "1330-20-7", "pct": 60},
        {"name": "乙", "cas": "1330-20-7", "pct": 60},
        {"name": "丙", "pct": 1},
    ])
    assert {"duplicate_component_cas", "component_without_cas",
            "component_total_over_100"} <= _codes(r, "warning")
    assert check_sds_consistency()["findings"][0]["code"] == "empty_input"


def test_engine_replay_zero_false_positives():
    """回放误拦验证：现有 GHS 引擎生成的全部单项与两两组合标签要素
    （103 + 5253 组）经校验零发现——block 档不会误拦引擎自产文档。"""
    outcomes = [
        HazardOutcome(hazard_class=hc.code, category=cat, h_codes=[h],
                      basis="calculation")
        for hc in HAZARD_CLASSES
        for cat, h in (hc.h_codes or {}).items() if h
    ]
    assert len(outcomes) == 103
    groups = [[o] for o in outcomes] + [list(p) for p in
                                        itertools.combinations(outcomes, 2)]
    for group in groups:
        label = build_label(group)
        result = check_sds_consistency(
            h_codes=label["h_codes"], p_codes=label["p_codes"],
            pictograms=[p["code"] for p in label["pictograms"]],
            signal_word=label["signal_word"])
        assert result["findings"] == [], (group, label, result["findings"])


# ── 发布门 G8 接线 ────────────────────────────────────────────────────────

def _gate_input(facts, ingredients):
    doc = DocumentData(
        id="d1", doc_type="sds", lang="zh-CN", version_no=1, status="approved",
        batch_id=None, regulation="CN",
        content={"meta": {"facts": facts}, "header": {"revision_date": "2026-01-01"}})
    return GateInput(
        revision_id="rev-1", product_code="P-1", rev="A",
        formulation=FormulationData(snapshot={"ingredients": ingredients}),
        items=[], documents=[doc], document_problems=[], acceptance=[],
        measured={}, picks={}, winning_experiment_id=None, waivers={})


BAD_FACTS = {"pictograms": ["GHS07"], "signal_word": "警告",
             "h_codes": ["H314", "H999"], "p_codes": ["P210"]}
BAD_INGREDIENTS = [{"name": "x", "cas_no": "1330-20-8", "weight_pct": 100.0}]


def _sds_label_check(result):
    return next(c for c in result["checks"] if c["key"] == "sds_label")


def _patch_settings(monkeypatch, **kw):
    settings = SimpleNamespace(
        plm_release_required_docs="sds:zh-CN",
        plm_sds_consistency_gate_enabled=False,
        plm_sds_consistency_gate_mode="warn")
    for k, v in kw.items():
        setattr(settings, k, v)
    monkeypatch.setattr(gate, "get_settings", lambda: settings)


def test_gate_default_off_zero_behaviour_change(monkeypatch):
    _patch_settings(monkeypatch)
    check = _sds_label_check(gate.evaluate_input(
        _gate_input(BAD_FACTS, BAD_INGREDIENTS)))
    assert check["status"] == "pass"
    assert "sds_consistency" not in check["evidence"]
    assert not any("SDS 一致性" in n for n in check["notes"])


def test_gate_warn_mode_records_without_blocking(monkeypatch):
    _patch_settings(monkeypatch, plm_sds_consistency_gate_enabled=True)
    check = _sds_label_check(gate.evaluate_input(
        _gate_input(BAD_FACTS, BAD_INGREDIENTS)))
    assert check["status"] == "pass"  # 先警告：只留痕不拦截
    assert check["evidence"]["sds_consistency"]["mode"] == "warn"
    assert check["evidence"]["sds_consistency"]["errors"] >= 2
    assert any("SDS 一致性警告" in n for n in check["notes"])


def test_gate_block_mode_fails_on_deterministic_errors_only(monkeypatch):
    _patch_settings(monkeypatch, plm_sds_consistency_gate_enabled=True,
                    plm_sds_consistency_gate_mode="block")
    check = _sds_label_check(gate.evaluate_input(
        _gate_input(BAD_FACTS, BAD_INGREDIENTS)))
    assert check["status"] == "fail"
    messages = [i["message"] for i in check["items"]]
    assert any("H999" in m for m in messages)          # unknown H blocks
    assert any("校验位" in m for m in messages)         # CAS check digit blocks
    assert not any("象形图" in m for m in messages)     # consistency stays warning
    assert all(i["waivable"] is False for i in check["items"])


def test_gate_block_mode_clean_document_passes(monkeypatch):
    _patch_settings(monkeypatch, plm_sds_consistency_gate_enabled=True,
                    plm_sds_consistency_gate_mode="block")
    facts = {"pictograms": GOOD["pictograms"], "signal_word": "警告",
             "h_codes": GOOD["h_codes"], "p_codes": GOOD["p_codes"]}
    ingredients = [{"name": "二甲苯", "cas_no": "1330-20-7", "weight_pct": 100.0}]
    check = _sds_label_check(gate.evaluate_input(_gate_input(facts, ingredients)))
    assert check["status"] == "pass"
    assert check["evidence"]["sds_consistency"] == {
        "mode": "block", "errors": 0, "warnings": 0}


# ── 模式内工具 ────────────────────────────────────────────────────────────

def _ctx(enabled):
    return build_tool_context(
        structure=None, attachment_source_ids=[],
        settings=SimpleNamespace(
            plm_sds_consistency_gate_enabled=enabled))


def test_tool_gated_by_same_flag():
    off_names = {t["function"]["name"] for t in openai_tool_schemas(_ctx(False))}
    on_names = {t["function"]["name"] for t in openai_tool_schemas(_ctx(True))}
    assert "sds_consistency_check" not in off_names
    assert "sds_consistency_check" in on_names
    denied = execute_tool("sds_consistency_check", dict(GOOD), _ctx(False))
    assert denied["ok"] is False


def test_tool_executes_and_card_data():
    result = execute_tool("sds_consistency_check", dict(GOOD), _ctx(True))
    assert result["ok"] is True
    assert result["sds_consistency"]["findings"] == []
    assert "错误 0 项" in summarize_tool_result("sds_consistency_check", result)
    data = structured_tool_data("sds_consistency_check", result)
    assert data["sds_consistency"]["ok"] is True
