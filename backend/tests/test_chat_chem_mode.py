"""化学模式形态 B 批 0：后端模式接线单测。

契约（前端批 1 同步按此）：
- ChatMode 扩 "chem"；旧客户端不传 mode 即 chat。
- 总闸 chat_chem_mode_enabled 默认关、进 FLAG_REGISTRY（env-flags
  通道供前端获知，与联网滑块同通道）；关时后端忽略 chem 回落 chat
  （fail-closed），响应 mode 字段反映实际模式。
- 总闸开且 mode=chem：注入化学 persona/数值纪律，工具集为
  chat_chem_tools 全集（KB/文献证据由上游检索并入 prompt，不在
  工具循环内）；普通 chat 不再常驻化学工具 schema；evidence 保持现状。
- tool_result 事件新增 data 字段：工具关键数值 dict 白名单透传
  （卡片数据契约），失败为 None，旧前端忽略未知字段。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import app.services.chat_orchestration as chat_mod
from app.config import Settings, get_settings
from app.domain.chat_schemas import ChatRequest
from app.domain.schemas import Evidence
from app.main import app
from app.services import chat_chem_tools as cct

# 化学子集定版清单（批 0）：chat_chem_tools 全集 16 + 条件工具 1。
EXPECTED_CHEM_TOOLS = [
    "name_to_smiles", "name_to_cas", "func_groups", "mol_descriptors",
    "mol_similarity", "synthetic_accessibility", "patent_check",
    "explosive_check", "safety_flags", "chemical_profile",
    "validate_smiles", "substructure_search", "scaffold_substitutes",
    "surechembl_lookup", "surechembl_similar", "surechembl_search",
]


def _settings(gate: bool) -> Settings:
    return Settings(chat_chem_mode_enabled=gate)


# ── ChatMode / 旧客户端兼容 ─────────────────────────────────────────────


def test_chat_request_accepts_chem_and_defaults_to_chat():
    assert ChatRequest(question="q", mode="chem").mode == "chem"
    # 旧客户端不传 mode → chat，零破坏。
    assert ChatRequest(question="q").mode == "chat"
    with pytest.raises(ValidationError):
        ChatRequest(question="q", mode="bogus")


def test_gate_defaults_off_and_is_in_flag_registry():
    assert Settings().chat_chem_mode_enabled is False
    from app.services.env_flags import FLAG_REGISTRY, list_env_flags

    assert "chat_chem_mode_enabled" in {f.attr for f in FLAG_REGISTRY}
    # 前端经 GET /api/settings/env-flags 获知总闸（与联网滑块同通道）。
    entry = next(
        f for f in list_env_flags() if f["attr"] == "chat_chem_mode_enabled"
    )
    assert entry["env_key"] == "FORMUNEX_CHAT_CHEM_MODE_ENABLED"
    assert entry["value"] is False
    assert entry["default"] is False


# ── 总闸关回落 / fail-closed ────────────────────────────────────────────


def test_effective_mode_falls_back_when_gate_off():
    off, on = _settings(False), _settings(True)
    assert cct.effective_chat_mode("chem", off) == "chat"
    assert cct.effective_chat_mode("chem", on) == "chem"
    assert cct.effective_chat_mode("chat", on) == "chat"
    assert cct.effective_chat_mode("evidence", off) == "evidence"
    assert cct.effective_chat_mode("evidence", on) == "evidence"
    assert cct.effective_chat_mode(None, on) == "chat"
    assert cct.chem_mode_active("chem", off) is False
    assert cct.chem_mode_active("chem", on) is True
    assert cct.chem_mode_active("chat", on) is False
    # settings 缺属性（测试 SimpleNamespace）按关处理，绝不默认放行。
    assert cct.effective_chat_mode("chem", SimpleNamespace()) == "chat"
    assert cct.chem_mode_active("chem", SimpleNamespace()) is False


# ── 工具子集门控 ────────────────────────────────────────────────────────


def test_should_offer_chem_tools_matrix():
    off, on = _settings(False), _settings(True)
    # 总闸关：所有模式与现状一致（常驻），零行为变化。
    for mode in ("chat", "evidence", "chem"):
        assert cct.should_offer_chem_tools(mode, off) is True
    # 总闸开：chem 给子集、普通 chat 不再常驻、evidence 保持现状。
    assert cct.should_offer_chem_tools("chem", on) is True
    assert cct.should_offer_chem_tools("chat", on) is False
    assert cct.should_offer_chem_tools("evidence", on) is True


def test_chem_tool_subset_is_full_registry():
    s = _settings(True)
    ctx = cct.build_tool_context(structure=None, attachment_source_ids=[], settings=s)
    names = [t["function"]["name"] for t in cct.openai_tool_schemas(ctx)]
    assert names == EXPECTED_CHEM_TOOLS
    # 有结构图附件时追加 recognize_structure（条件工具，仍属子集）。
    ctx_img = cct.build_tool_context(
        structure={"image_sha": "deadbeef"}, attachment_source_ids=[], settings=s
    )
    names_img = [t["function"]["name"] for t in cct.openai_tool_schemas(ctx_img)]
    assert names_img == EXPECTED_CHEM_TOOLS + ["recognize_structure"]


# ── persona 注入 ────────────────────────────────────────────────────────


def test_persona_injected_only_in_chem_mode():
    s = _settings(True)
    ctx = cct.build_tool_context(structure=None, attachment_source_ids=[], settings=s)
    chem_system = cct.build_chat_messages(prompt="p", ctx=ctx, mode="chem")[0]["content"]
    assert cct.CHEM_MODE_PERSONA in chem_system
    for phrase in ("必须来自本轮工具返回", "validate_smiles", "Crippen",
                   "XLogP3", "非实验测定", "不编造 CAS"):
        assert phrase in chem_system
    chat_system = cct.build_chat_messages(prompt="p", ctx=ctx, mode="chat")[0]["content"]
    assert cct.CHEM_MODE_PERSONA not in chat_system
    # 默认参数 = chat（旧调用方零变化）。
    default_system = cct.build_chat_messages(prompt="p", ctx=ctx)[0]["content"]
    assert default_system == chat_system


# ── 卡片数据契约：structured_tool_data ──────────────────────────────────


def test_structured_tool_data_whitelist():
    props = {"mol_wt": 46.0, "logp": -0.3, "tpsa": 20.0}
    data = cct.structured_tool_data(
        "mol_descriptors", {"ok": True, "properties": props}
    )
    assert data == {"properties": props}
    # validate_smiles：透传校验结论，不透传大体积 moljson。
    data = cct.structured_tool_data(
        "validate_smiles",
        {"ok": True, "valid": True, "smiles": "CCO", "moljson": {"atoms": []},
         "roundtrip_ok": True, "atom_count": 3, "ring_count": 0},
    )
    assert data == {"smiles": "CCO", "valid": True, "roundtrip_ok": True,
                    "atom_count": 3, "ring_count": 0}
    # 列表截断上限。
    data = cct.structured_tool_data(
        "substructure_search", {"ok": True, "hits": list(range(30))}
    )
    assert data == {"hits": list(range(10))}
    # 失败 / 无白名单字段 → None（前端据此不渲染卡片）。
    assert cct.structured_tool_data("mol_descriptors", {"ok": False, "hint": "x"}) is None
    assert cct.structured_tool_data("whatever", {"ok": True, "unknown": 1}) is None


def test_tool_loop_tool_result_carries_data(monkeypatch):
    s = Settings(chemtools_enabled=True, chat_chem_tools_enabled=True,
                 chat_chem_tools_max_rounds=4)
    ctx = cct.build_tool_context(structure=None, attachment_source_ids=[], settings=s)
    rounds = {"n": 0}

    def fake_complete(**kwargs):
        rounds["n"] += 1
        if rounds["n"] == 1:
            return {
                "kind": "tool_calls", "content": "",
                "tool_calls": [{"id": "1", "name": "mol_descriptors",
                                "arguments": {"smiles": "CCO"},
                                "arguments_raw": '{"smiles":"CCO"}'}],
            }
        return {"kind": "message", "content": "乙醇 LogP 约 -0.3。"}

    monkeypatch.setattr(cct, "complete_chat_with_tools", fake_complete)
    monkeypatch.setattr(
        cct, "execute_tool",
        lambda name, args, ctx: {"ok": True, "properties": {"logp": -0.3}},
    )
    events = list(cct.run_tool_loop_events(
        messages=[{"role": "user", "content": "乙醇 logp?"}],
        ctx=ctx, api_key="k", model="m", base_url=None,
        max_tokens=512, settings=s,
    ))
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["name"] == "mol_descriptors"
    assert result["ok"] is True
    assert result["summary"]
    assert result["data"] == {"properties": {"logp": -0.3}}


# ── 流式集成：总闸 × 模式 ───────────────────────────────────────────────


def _ev():
    return Evidence(source="kb", identifier="kb:s1#c0", title="t",
                    snippet="盐雾 720 h。", relevance=0.9)


def _plan(req, settings=None):
    return {
        "question": req.question, "prompt": "p", "sources": [],
        "kb_used": 1, "entity_resolution": None, "kg_stats": None,
        "clarification": None, "rewritten_query": None,
        "relevant": [_ev()], "rerank": {"applied": False},
        "mode": req.mode, "selected_skills": [], "selected_mcp_servers": [],
        "data_sources": ["kb_evidence"],
    }


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("FORMUNEX_API_AUTH_ENABLED", "false")
    monkeypatch.setenv("FORMUNEX_DEEPSEEK_API_KEY", "sk-test-chem-mode")
    monkeypatch.setenv("FORMUNEX_LLM_PROVIDER", "deepseek")
    get_settings.cache_clear()
    yield TestClient(app)
    get_settings.cache_clear()


def _parse_events(body: str) -> list[dict]:
    return [
        json.loads(block.strip()[6:])
        for block in body.split("\n\n")
        if block.strip().startswith("data: ")
    ]


def _stub_stream(monkeypatch, calls: dict):
    """工具循环与 token 流双桩，calls 记录实际走的路径。"""
    monkeypatch.setattr(chat_mod, "_stream_answer_plan", _plan)
    monkeypatch.setattr(
        chat_mod, "_claims_and_audit", lambda *a, **k: ([], None, None)
    )
    monkeypatch.setattr(cct, "should_enable_tools", lambda provider, settings: True)
    monkeypatch.setattr(
        cct, "openai_tool_schemas",
        lambda ctx: [{"type": "function", "function": {"name": "mol_descriptors"}}],
    )
    monkeypatch.setattr(cct, "build_tool_context", lambda **kw: SimpleNamespace())

    def fake_build_messages(prompt, ctx, mode="chat"):
        calls["build_mode"] = mode
        return [{"role": "user", "content": prompt}]

    monkeypatch.setattr(cct, "build_chat_messages", fake_build_messages)

    def fake_tool_loop(*, messages, ctx, api_key, model, base_url, max_tokens, settings):
        calls["tool_loop"] = True
        yield {"type": "tool_start", "name": "mol_descriptors"}
        yield {"type": "tool_result", "name": "mol_descriptors", "ok": True,
               "summary": "MW=46.0", "data": {"properties": {"mol_wt": 46.0}}}
        yield {"type": "token", "delta": "乙醇分子量 46.0。"}
        yield {"type": "loop_done", "answer": "乙醇分子量 46.0。",
               "tools_used": ["mol_descriptors"]}

    monkeypatch.setattr(cct, "run_tool_loop_events", fake_tool_loop)

    import app.services.llm as llm_mod

    def fake_stream(prompt, api_key, model, max_tokens, base_url, on_delta=None,
                    disable_thinking=False):
        calls["token_prompt"] = prompt
        on_delta("普通回答。")
        return "普通回答。"

    monkeypatch.setattr(llm_mod, "_openai_compatible_stream", fake_stream)


def test_stream_gate_off_chem_falls_back_to_chat(monkeypatch, client):
    monkeypatch.setenv("FORMUNEX_CHAT_CHEM_MODE_ENABLED", "false")
    get_settings.cache_clear()
    calls: dict = {}
    _stub_stream(monkeypatch, calls)
    resp = client.post("/api/chat/stream", json={
        "question": "乙醇分子量?", "sources": [], "mode": "chem",
    })
    assert resp.status_code == 200
    events = _parse_events(resp.text)
    meta = next(e for e in events if e["type"] == "meta")
    done = events[-1]
    assert meta["mode"] == "chat"  # 实际模式，非请求模式
    assert done["mode"] == "chat"
    # 总闸关零行为变化：工具照常常驻、persona 不注入。
    assert calls.get("tool_loop") is True
    assert calls["build_mode"] == "chat"


def test_stream_gate_on_chem_uses_tools_and_persona(monkeypatch, client):
    monkeypatch.setenv("FORMUNEX_CHAT_CHEM_MODE_ENABLED", "true")
    get_settings.cache_clear()
    calls: dict = {}
    _stub_stream(monkeypatch, calls)
    resp = client.post("/api/chat/stream", json={
        "question": "乙醇分子量?", "sources": [], "mode": "chem",
    })
    assert resp.status_code == 200
    events = _parse_events(resp.text)
    meta = next(e for e in events if e["type"] == "meta")
    done = events[-1]
    assert meta["mode"] == "chem"
    assert done["mode"] == "chem"
    assert calls.get("tool_loop") is True
    assert calls["build_mode"] == "chem"  # persona 经 system 段注入
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["data"] == {"properties": {"mol_wt": 46.0}}
    assert done["tools_used"] == ["mol_descriptors"]


def test_stream_gate_on_chat_drops_chem_tools(monkeypatch, client):
    monkeypatch.setenv("FORMUNEX_CHAT_CHEM_MODE_ENABLED", "true")
    get_settings.cache_clear()
    calls: dict = {}
    _stub_stream(monkeypatch, calls)
    resp = client.post("/api/chat/stream", json={
        "question": "乙醇分子量?", "sources": [], "mode": "chat",
    })
    assert resp.status_code == 200
    events = _parse_events(resp.text)
    done = events[-1]
    assert done["mode"] == "chat"
    # 普通 chat 不再常驻化学工具：走 token 流、无 tools_used、无 persona。
    assert "tool_loop" not in calls
    assert "tools_used" not in done
    assert cct.CHEM_MODE_PERSONA not in calls["token_prompt"]


def test_stream_gate_on_chem_token_fallback_gets_persona(monkeypatch, client):
    """chem 但工具不可用（provider 不支持）→ token 流仍注入 persona。"""
    monkeypatch.setenv("FORMUNEX_CHAT_CHEM_MODE_ENABLED", "true")
    get_settings.cache_clear()
    calls: dict = {}
    _stub_stream(monkeypatch, calls)
    monkeypatch.setattr(cct, "should_enable_tools", lambda provider, settings: False)
    resp = client.post("/api/chat/stream", json={
        "question": "乙醇分子量?", "sources": [], "mode": "chem",
    })
    assert resp.status_code == 200
    events = _parse_events(resp.text)
    assert events[-1]["mode"] == "chem"
    assert "tool_loop" not in calls
    assert calls["token_prompt"].startswith(cct.CHEM_MODE_PERSONA)


# ── 同步集成：run_chat 实际模式 + persona ───────────────────────────────


def _stub_sync_answer(monkeypatch, calls: dict):
    def fake_answer(question, sources, domain=None, history=None, structure=None,
                    prompt_prefix=None, retrieval_query=None):
        calls["prompt_prefix"] = prompt_prefix
        return "同步回答。", []

    monkeypatch.setattr(chat_mod, "answer_question", fake_answer)


def test_sync_gate_off_chem_falls_back(monkeypatch, client):
    monkeypatch.setenv("FORMUNEX_CHAT_CHEM_MODE_ENABLED", "false")
    get_settings.cache_clear()
    calls: dict = {}
    _stub_sync_answer(monkeypatch, calls)
    resp = client.post("/api/chat", json={
        "question": "乙醇分子量?", "sources": [], "mode": "chem",
    })
    assert resp.status_code == 200
    assert resp.json()["mode"] == "chat"
    assert cct.CHEM_MODE_PERSONA not in (calls["prompt_prefix"] or "")


def test_sync_gate_on_chem_injects_persona(monkeypatch, client):
    monkeypatch.setenv("FORMUNEX_CHAT_CHEM_MODE_ENABLED", "true")
    get_settings.cache_clear()
    calls: dict = {}
    _stub_sync_answer(monkeypatch, calls)
    resp = client.post("/api/chat", json={
        "question": "乙醇分子量?", "sources": [], "mode": "chem",
    })
    assert resp.status_code == 200
    assert resp.json()["mode"] == "chem"
    assert cct.CHEM_MODE_PERSONA in (calls["prompt_prefix"] or "")


def test_sync_old_client_without_mode(monkeypatch, client):
    monkeypatch.setenv("FORMUNEX_CHAT_CHEM_MODE_ENABLED", "true")
    get_settings.cache_clear()
    calls: dict = {}
    _stub_sync_answer(monkeypatch, calls)
    resp = client.post("/api/chat", json={"question": "乙醇分子量?", "sources": []})
    assert resp.status_code == 200
    assert resp.json()["mode"] == "chat"
    assert cct.CHEM_MODE_PERSONA not in (calls["prompt_prefix"] or "")
