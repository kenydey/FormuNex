"""M4 QA-01 + QA-27（2026-11-30 审查批 1）：流式结构化路径引用绑定与 done 统一。

- QA-01：流式结构化分支此前完全跳过 ``postprocess_evidence_answer``（DOI
  后处理）与 ``_bind_citations``（fail-closed scrub），幻觉 ``[^n]`` 可随
  summary 直达用户，且 done 缺 7 个字段。修复后：与同步路径同条件
  （``evidence_mode_active or selected_skills or selected_mcp_servers``）、
  同顺序做 DOI 后处理 + 引用绑定，fix-loop 修后答案再 scrub 一次，
  ``structured.summary`` 与最终答案同步。
- QA-27：paperqa / 结构化 / 图表三处内联 done 已统一为
  ``_stream_done_payload``；本文件断言结构化 done 含此前缺失的 7 个字段。

沙箱无 LLM key：检索 / 结构化生成 / claim 核验 / Reviewer 均 mock，
不断言任何 LLM 输出内容。
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.domain.chat_schemas import StructuredAnswer
from app.domain.schemas import Evidence
from app.main import app

# done 此前缺失的 7 个字段（QA-01）。
MISSING_SEVEN = (
    "mode",
    "doi_results",
    "citation_expand",
    "citation_binding",
    "evidence_provenance",
    "entity_resolution",
    "kg_retrieval_stats",
)


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("FORMUNEX_API_AUTH_ENABLED", "false")
    monkeypatch.setenv("FORMUNEX_DEEPSEEK_API_KEY", "sk-test-qa01")
    monkeypatch.setenv("FORMUNEX_LLM_PROVIDER", "deepseek")
    from app.config import get_settings

    get_settings.cache_clear()
    yield TestClient(app)
    get_settings.cache_clear()


def _ev():
    return Evidence(
        source="kb",
        identifier="kb:1#c0",
        title="t",
        snippet="盐雾试验达到 5000 h。",
        relevance=0.9,
    )


def _plan(req, settings=None):
    return {
        "question": getattr(req, "question", "q"),
        "prompt": "p",
        "sources": [_ev()],
        "kb_used": 1,
        "entity_resolution": None,
        "kg_stats": None,
        "clarification": None,
        "rewritten_query": None,
        "relevant": [_ev()],
        "rerank": {"applied": False, "backend": "none", "reason": "chat_rerank_disabled"},
        "mode": req.mode,
        "selected_skills": [],
        "selected_mcp_servers": [],
        "data_sources": ["kb_evidence"],
    }


def _events(body: str) -> list[dict]:
    return [
        json.loads(block.strip()[6:])
        for block in body.split("\n\n")
        if block.strip().startswith("data: ")
    ]


def _setup_structured_stream(monkeypatch, *, reviewer_status="pass", fix_loop=None):
    import app.services.chat_claims as cc_mod
    import app.services.chat_orchestration as chat_mod
    import app.services.chat_structured as cs_mod

    monkeypatch.setattr(chat_mod, "_stream_answer_plan", _plan)
    monkeypatch.setattr(
        cs_mod,
        "generate_structured_answer",
        lambda *a, **k: (
            StructuredAnswer(summary="结论成立[^99]，另见[^1]。", key_findings=["结论成立"]),
            None,
            [_ev()],
        ),
    )
    # 核验走 mock：不断言 LLM 核验内容，只让 claims/gates 链路跑通。
    monkeypatch.setattr(chat_mod, "verify_answer_claims", lambda *a, **k: [])
    monkeypatch.setattr(chat_mod, "build_sourced_claims", lambda *a, **k: [])
    monkeypatch.setattr(
        chat_mod, "_run_evidence_review", lambda *a, **k: {"status": reviewer_status}
    )
    if fix_loop is not None:
        import app.services.reviewer_fix_loop as rfl_mod

        monkeypatch.setattr(rfl_mod, "run_fix_loop", fix_loop)


def _post_structured(client, *, mode="evidence"):
    resp = client.post(
        "/api/chat/stream",
        json={
            "question": "结论是否成立?",
            "sources": [],
            "response_format": "structured",
            "mode": mode,
        },
    )
    assert resp.status_code == 200
    events = _events(resp.text)
    assert events[-1]["type"] == "done", events[-1]
    return events[-1]


def test_structured_stream_binds_citations_and_returns_full_done_fields(
    monkeypatch, client
):
    """QA-01：evidence 模式下幻觉 [^99] 被 scrub，done 含此前缺失的 7 字段。"""
    _setup_structured_stream(monkeypatch)
    done = _post_structured(client, mode="evidence")

    assert "[^99]" not in done["answer"]
    assert "[^1]" in done["answer"]
    # structured 对象与答案同步：幻觉标记不得经 structured.summary 绕行。
    assert done["structured"]["summary"] == done["answer"]
    assert "[^99]" not in done["structured"]["summary"]
    for field in MISSING_SEVEN:
        assert field in done, f"done 缺字段 {field}"
    assert done["mode"] == "evidence"
    # doi_results == [] 证明 postprocess_evidence_answer 确实跑过
    # （门控跳过时该字段保持 None）。
    assert done["doi_results"] == []
    assert done["citation_binding"] is not None
    assert (
        done["citation_binding"]["stats"]["dropped_out_of_range"] == 1
    ), "越界 [^99] 应被 scrub 并计数"


def test_structured_stream_rebinds_after_fix_loop_repair(monkeypatch, client):
    """QA-01：fix-loop 修后答案带新的 [^99] 时，最终答案须再 scrub 一次。"""
    import app.services.chat_orchestration as chat_mod

    def fake_fix_loop(*, question, answer, citations, review, settings,
                      repair_fn, max_rounds, project_id=None):
        # repair 重生成的新答案又带幻觉 [^99]；run_id 使影子 ReviewRun 跳过。
        return (
            "修复后结论[^99]，另见[^1]。",
            {
                "findings": {"status": "warning"},
                "citations": list(citations),
                "run_id": "test-run-id",
            },
        )

    _setup_structured_stream(
        monkeypatch, reviewer_status="warning", fix_loop=fake_fix_loop
    )
    done = _post_structured(client, mode="evidence")

    assert "[^99]" not in done["answer"]
    assert "[^1]" in done["answer"]
    assert done["structured"]["summary"] == done["answer"]
    assert done["citation_binding"] is not None
    assert done["citation_binding"]["stats"]["dropped_out_of_range"] == 1


def test_structured_stream_binding_gated_like_sync(monkeypatch, client):
    """QA-01 门控与同步路径一致：mode=chat 且无 skills/MCP 时不绑定。

    但 done 的 7 个字段仍须存在（QA-27：字段齐全与证据门控无关）。
    """
    _setup_structured_stream(monkeypatch)
    done = _post_structured(client, mode="chat")

    for field in MISSING_SEVEN:
        assert field in done, f"done 缺字段 {field}"
    assert done["citation_binding"] is None
    assert done["doi_results"] is None
    assert "[^99]" in done["answer"]


def test_stream_done_payload_optional_keys_only_when_provided():
    """QA-27：structured / chart_vlm / rag_backend 仅提供方才含键。

    尤其 chart_vlm 不得无条件出现——主 token 流 done 须不含该键
    （test_chart_vlm_hook_zero_overhead_when_disabled 的既有断言）。
    """
    import app.services.chat_orchestration as chat_mod
    from types import SimpleNamespace

    req = SimpleNamespace(mode="chat")
    plan = {
        "data_sources": ["kb_evidence"],
        "entity_resolution": None,
        "kg_stats": None,
        "clarification": None,
        "rewritten_query": None,
    }
    base = chat_mod._stream_done_payload(
        answer="a", citations=[], kb_used=0, plan=plan, req=req
    )
    assert "structured" not in base
    assert "chart_vlm" not in base
    assert "tools_used" not in base
    assert base["rag_backend"]

    with_structured = chat_mod._stream_done_payload(
        answer="a",
        citations=[],
        kb_used=0,
        plan=plan,
        req=req,
        structured={"summary": "a"},
    )
    assert with_structured["structured"] == {"summary": "a"}

    with_chart = chat_mod._stream_done_payload(
        answer="a",
        citations=[],
        kb_used=0,
        plan=plan,
        req=req,
        chart_vlm={"pages_used": [1], "image_tokens": 1, "model": "m"},
    )
    assert with_chart["chart_vlm"]["pages_used"] == [1]

    paperqa = chat_mod._stream_done_payload(
        answer="a", citations=[], kb_used=0, plan=plan, req=req,
        rag_backend="paperqa",
    )
    assert paperqa["rag_backend"] == "paperqa"
