"""批 6 金标集与评分脚本的离线契约测试（不联网、无 LLM）。"""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]


def _load_eval():
    spec = importlib.util.spec_from_file_location(
        "chem_mode_eval", BACKEND / "scripts" / "chem_mode_eval.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_golden_cases_well_formed_and_tools_exist():
    cases = _load_eval().load_cases()
    assert len(cases) >= 30
    assert len({c["id"] for c in cases}) == len(cases)
    cats = {c["category"] for c in cases}
    assert cats == {"tool_selection", "numeric_discipline",
                    "miscall", "honesty"}
    src = (BACKEND / "app" / "services" / "chat_chem_tools.py").read_text(
        encoding="utf-8")
    dispatch = set(re.findall(r'name == "([a-z_]+)"', src))
    for case in cases:
        assert case["question"].strip()
        for tool in (case.get("expected_tools") or []) + (
                case.get("forbidden_tools") or []):
            assert tool in dispatch, (case["id"], tool)
        for pat in (case.get("must_match") or []) + (
                case.get("must_not_match") or []):
            re.compile(pat)


def test_scoring_rates_and_pass_line():
    ev = _load_eval()
    cases = [
        {"id": "a", "category": "tool_selection", "question": "q",
         "expected_tools": ["func_groups"], "requires_tool": True,
         "must_not_match": ["编造"]},
        {"id": "b", "category": "miscall", "question": "q",
         "expected_tools": [], "requires_tool": False,
         "forbidden_tools": ["func_groups"]},
    ]
    results = [
        {"id": "a", "mode": "chem", "tools_used": ["func_groups"],
         "answer": "ok", "tokens": 10},
        {"id": "b", "mode": "chem", "tools_used": [], "answer": "ok"},
        {"id": "a", "mode": "chat", "tools_used": [],
         "answer": "编造的数值"},
        {"id": "b", "mode": "chat", "tools_used": ["func_groups"],
         "answer": "ok"},
    ]
    report = ev.summarize(cases, results)
    assert report["chem"]["selection_accuracy"] == 1.0
    assert report["chem"]["miscall_rate"] == 0.0
    assert report["chat"]["honesty_pass_rate"] == 0.0
    assert report["delta_chem_minus_chat"]["honesty_pass_rate"] == 1.0
    assert report["pass_line"]["honesty_not_lower"] is True
    assert report["chem"]["tokens_total"] == 10
    json.dumps(report)  # 可序列化
