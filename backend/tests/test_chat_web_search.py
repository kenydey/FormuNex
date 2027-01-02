"""联网搜索批 1 单测：开关零调用、证据注入、日期、降级、封顶、缓存。"""
from __future__ import annotations

import time
from datetime import date
from types import SimpleNamespace

import pytest

from app.domain.chat_schemas import ChatRequest
from app.domain.schemas import Evidence
from app.services import chat_web_search as cws


def _settings(**over):
    base = {
        "chat_web_search_enabled": True,
        "chat_web_search_limit": 5,
        "chat_web_search_timeout_sec": 8.0,
        "chat_web_search_cache_ttl_sec": 900.0,
        "web_claim_confidence_cap": 0.6,
        "web_claim_confidence_cap_undated": 0.5,
        "wiki_claim_confidence_cap": 0.6,
        "chat_claim_check_enabled": True,
    }
    base.update(over)
    return SimpleNamespace(**base)


def _web(identifier="https://example.com/a", pub_date="2026-12-20"):
    return Evidence(
        source="Tavily",
        identifier=identifier,
        title="Web hit",
        snippet="web snippet body",
        relevance=0.9,
        pub_date=pub_date,
    )


@pytest.fixture(autouse=True)
def _clear_cache():
    cws._clear_web_search_cache()
    yield
    cws._clear_web_search_cache()


# ── 日期解析 ────────────────────────────────────────────────────────────────


def test_parse_pub_date_absolute_and_relative():
    today = date(2026, 12, 23)
    assert cws.parse_pub_date("2026-12-20", today=today) == ("2026-12-20", False)
    assert cws.parse_pub_date("2026-12-20T10:00:00Z", today=today) == (
        "2026-12-20",
        False,
    )
    assert cws.parse_pub_date("3 days ago", today=today) == ("2026-12-20", True)
    assert cws.parse_pub_date("2天前", today=today) == ("2026-12-21", True)
    assert cws.parse_pub_date("Dec 20, 2026", today=today) == ("2026-12-20", False)
    assert cws.parse_pub_date("garbage", today=today) == (None, False)
    assert cws.parse_pub_date(None, today=today) == (None, False)
    # 未来日期是坏元数据，丢弃不编造。
    assert cws.parse_pub_date("2027-01-01", today=today) == (None, False)


def test_is_web_evidence_markers_and_cnipa_exempt():
    assert cws.is_web_evidence(_web())
    assert cws.is_web_evidence(
        Evidence(source="SerpAPI (web)", identifier="u", title="t",
                 snippet="s", relevance=0.5)
    )
    assert cws.is_web_evidence(
        Evidence(source="DuckDuckGo", identifier="u", title="t",
                 snippet="s", relevance=0.5)
    )
    assert not cws.is_web_evidence(
        Evidence(source="CNIPA (web)", identifier="u", title="t",
                 snippet="s", relevance=0.5)
    )
    assert not cws.is_web_evidence(
        Evidence(source="SerpAPI Scholar", identifier="u", title="t",
                 snippet="s", relevance=0.5)
    )
    assert not cws.is_web_evidence(
        Evidence(source="kb", identifier="kb:1", title="t",
                 snippet="s", relevance=0.5)
    )


# ── augment：注入 / 去重 / 缓存 / 降级 ─────────────────────────────────────


def test_augment_injects_and_meta(monkeypatch):
    monkeypatch.setattr(
        "app.services.literature.search_internet",
        lambda q, limit=5: [_web(), _web("https://example.com/b", "2026-12-22")],
    )
    sources, meta = cws.augment_with_web("最新价格", [], settings=_settings())
    assert len(sources) == 2
    assert meta["performed"] and meta["provider"] == "Tavily"
    assert meta["result_count"] == 2
    assert meta["date_min"] == "2026-12-20" and meta["date_max"] == "2026-12-22"
    assert meta["degraded_reason"] is None
    notices = cws.web_notices(meta)
    assert notices[0]["code"] == "web_search_performed"
    assert "Tavily" in notices[0]["message"]


def test_augment_dedupes_against_existing(monkeypatch):
    monkeypatch.setattr(
        "app.services.literature.search_internet",
        lambda q, limit=5: [_web(), _web("https://example.com/b")],
    )
    existing = [_web("https://example.com/a/")]
    sources, meta = cws.augment_with_web("q", existing, settings=_settings())
    assert len(sources) == 2 and meta["result_count"] == 1


def test_augment_cache_hit_skips_provider(monkeypatch):
    calls = []

    def fake(q, limit=5):
        calls.append(q)
        return [_web()]

    monkeypatch.setattr("app.services.literature.search_internet", fake)
    cws.augment_with_web("Same Query", [], settings=_settings())
    _sources, meta = cws.augment_with_web("same   query", [], settings=_settings())
    assert len(calls) == 1
    assert meta["cached"] is True and meta["result_count"] == 1


def test_augment_empty_and_failure_degrade(monkeypatch):
    monkeypatch.setattr(
        "app.services.literature.search_internet", lambda q, limit=5: []
    )
    sources, meta = cws.augment_with_web("q", [], settings=_settings())
    assert sources == [] and meta["degraded_reason"] == "empty"
    assert cws.web_notices(meta)[0]["code"] == "web_search_empty"

    def boom(q, limit=5):
        raise RuntimeError("provider down")

    monkeypatch.setattr("app.services.literature.search_internet", boom)
    sources, meta = cws.augment_with_web("q2", [], settings=_settings())
    assert sources == [] and meta["degraded_reason"] == "failed"
    assert cws.web_notices(meta)[0]["code"] == "web_search_failed"


def test_augment_timeout_degrades(monkeypatch):
    import threading

    release = threading.Event()

    def slow(q, limit=5):
        release.wait(timeout=2.0)
        return [_web()]

    monkeypatch.setattr("app.services.literature.search_internet", slow)
    t0 = time.monotonic()
    try:
        sources, meta = cws.augment_with_web(
            "q", [], settings=_settings(chat_web_search_timeout_sec=0.1)
        )
        elapsed = time.monotonic() - t0
    finally:
        release.set()
    assert sources == [] and meta["degraded_reason"] == "timeout"
    # 审核批1#22：超时须真返回，不能被 executor shutdown(wait=True) 抵消
    # 到 provider 结束（旧实现此处耗时≈2s）。
    assert elapsed < 1.0


def test_augment_undated_notice_says_unknown(monkeypatch):
    monkeypatch.setattr(
        "app.services.literature.search_internet",
        lambda q, limit=5: [
            Evidence(source="DuckDuckGo", identifier="https://x.example",
                     title="t", snippet="s", relevance=0.5)
        ],
    )
    _sources, meta = cws.augment_with_web("q", [], settings=_settings())
    assert meta["date_min"] is None
    assert "日期未知" in cws.web_notices(meta)[0]["message"]


# ── 编排接线：开关关零调用 ─────────────────────────────────────────────────


def test_gate_off_and_not_requested_zero_call(monkeypatch):
    from app.services import chat_orchestration as co

    calls = []
    monkeypatch.setattr(
        "app.services.literature.search_internet",
        lambda q, limit=5: calls.append(q) or [_web()],
    )
    # 未请求：meta None，零行为变化。
    sources, meta = co._maybe_augment_with_web(
        ChatRequest(question="q"), _settings(), "q", []
    )
    assert sources == [] and meta is None
    # 请求了但总闸关：忽略不搜，meta 明示 disabled，无 notices。
    sources, meta = co._maybe_augment_with_web(
        ChatRequest(question="q", web_search=True),
        _settings(chat_web_search_enabled=False),
        "q",
        [],
    )
    assert sources == [] and meta["degraded_reason"] == "disabled"
    assert cws.web_notices(meta) == []
    assert calls == []


def test_stream_plan_injects_web(monkeypatch):
    """流式 plan 与同步同位置注入（双管线同接）。"""
    from app.services import chat_orchestration as co

    monkeypatch.setattr(
        "app.services.literature.search_internet",
        lambda q, limit=5: [_web()],
    )
    monkeypatch.setattr(
        "app.services.chat_context.rewrite_query",
        lambda q, h, e, settings=None: (q, None),
    )
    monkeypatch.setattr(co, "_with_deep_evidence", lambda req, q, s: (s, []))
    monkeypatch.setattr(
        co, "_augment_with_kb",
        lambda q, s, **kw: (s, 0, None, None),
    )
    monkeypatch.setattr(co, "_apply_ref_docs", lambda q, s, ids, k=20: (s, 0))
    monkeypatch.setattr(
        "app.services.chat_clarify.detect_clarification",
        lambda *a, **kw: None,
    )

    class _Store:
        def ingest(self, sources):
            self.sources = sources

        def query(self, q, k=5):
            return self.sources[:k]

    monkeypatch.setattr("app.services.rag.build_store", lambda: _Store())
    monkeypatch.setattr(
        "app.services.llm._chat_prompt",
        lambda q, ev, domain, history=None, structure=None: "PROMPT",
    )
    settings = _settings(
        kb_chat_top_k=20,
        chat_rerank_candidates=10,
        chat_rerank_top_k=8,
        chat_skills_runtime_enabled=False,
        query_compress_enabled=False,
    )
    plan = co._stream_answer_plan(
        ChatRequest(question="最新价格", web_search=True), settings
    )
    assert plan["web_search"]["performed"] is True
    assert any(cws.is_web_evidence(e) for e in plan["relevant"])
    # done payload 回填 cited_count + data_sources 含 web + notices 明示。
    payload = co._stream_done_payload(
        answer="答 [^1]。",
        citations=plan["relevant"],
        kb_used=0,
        plan=plan,
        req=ChatRequest(question="最新价格", web_search=True),
    )
    assert payload["web_search"]["cited_count"] == 1
    assert "web" in payload["data_sources"]
    assert any(
        n["code"] == "web_search_performed" for n in payload["notices"]
    )


# ── claim 封顶 ──────────────────────────────────────────────────────────────


def _claims_for(sources, indices):
    from app.pipeline.claim_checker import ClaimVerdict, VerifiedClaim
    from app.services.chat_claims import build_sourced_claims

    verified = [
        VerifiedClaim(
            text="论断。", verdict=ClaimVerdict.supported,
            evidence_indices=indices,
        )
    ]
    return build_sourced_claims(
        "q", "论断。", sources, settings=_settings(), verified=verified
    )


def test_web_only_claim_capped_dated_and_undated():
    assert _claims_for([_web()], [0])[0].confidence == 0.6
    undated = Evidence(
        source="DuckDuckGo", identifier="https://x.example", title="t",
        snippet="s", relevance=0.5,
    )
    assert _claims_for([undated], [0])[0].confidence == 0.5


def test_mixed_kb_web_claim_not_capped():
    kb = Evidence(
        source="kb", identifier="kb:1", title="t", snippet="s", relevance=0.9
    )
    assert _claims_for([kb, _web()], [0, 1])[0].confidence == 0.9


def test_sources_audit_locator_marks_web():
    from app.services.chat_claims import build_sources_audit

    audit = build_sources_audit([_web()], sourced_claims=_claims_for([_web()], [0]))
    locator = audit["rows"][0]["locators"][0]
    assert locator["source_type"] == "web"
    assert locator["pub_date"] == "2026-12-20"


# ── prompt 分级标记 ─────────────────────────────────────────────────────────


def test_llm_context_web_label_and_guidance():
    from app.services.llm import _build_context, _chat_prompt

    ctx = _build_context([_web()])
    assert "[网页 · Tavily · 2026-12-20 · 未经全文核验]" in ctx
    prompt = _chat_prompt("q", [_web()], None)
    assert "Web evidence rules" in prompt
    kb = Evidence(
        source="kb", identifier="kb:1", title="t", snippet="s", relevance=0.9
    )
    assert "Web evidence rules" not in _chat_prompt("q", [kb], None)
    assert "原始摘录" in _build_context([kb])


# ── provider 日期回填 ───────────────────────────────────────────────────────


def test_tavily_pub_date_filled(monkeypatch):
    from app.config import get_settings
    from app.services.runtime_secrets import get_runtime_secrets
    from app.services.search_providers import search_tavily
    from app.services.secrets_store import reload_settings

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "results": [
                    {
                        "url": "https://example.com",
                        "title": "Web hit",
                        "content": "body",
                        "published_date": "2026-12-20T08:00:00Z",
                    },
                    {
                        "url": "https://example.com/2",
                        "title": "No date",
                        "content": "body",
                    },
                ]
            }

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None):
            return FakeResp()

    monkeypatch.setattr("httpx.Client", lambda **kw: FakeClient())
    get_settings.cache_clear()
    reload_settings()
    get_runtime_secrets().set("tavily_api_key", "tvly-test")
    hits = search_tavily("防腐涂料", limit=2, settings=get_settings())
    assert hits[0].pub_date == "2026-12-20" and hits[0].pub_year == 2026
    assert hits[1].pub_date is None


def test_serpapi_web_relative_date_filled(monkeypatch):
    from app.config import get_settings
    from app.services import search_providers as sp

    monkeypatch.setenv("FORMUNEX_SERPAPI_API_KEY", "sk-serp")
    get_settings.cache_clear()
    monkeypatch.setattr(
        sp,
        "_serpapi_search",
        lambda engine, q, key, limit, offset, extra_params=None: {
            "organic_results": [
                {
                    "link": "https://blog.example/x",
                    "title": "SEO blog",
                    "snippet": "waterborne epoxy",
                    "date": "3 days ago",
                }
            ]
        },
    )
    hits = sp.search_serpapi_web("waterborne epoxy", limit=3)
    assert hits and hits[0].pub_date is not None
    assert hits[0].pub_year == int(hits[0].pub_date[:4])
    get_settings.cache_clear()


# ── 批 2：流式实时 step（plan 前预搜拆分） ──────────────────────────────────


def test_merge_prefetched_dedupes_against_sources():
    existing = [_web("https://example.com/a/")]
    hits = [_web(), _web("https://example.com/b")]
    meta = {"performed": True, "provider": "Tavily", "result_count": 2,
            "degraded_reason": None}
    merged, out = cws.merge_prefetched_web(existing, hits, meta)
    assert len(merged) == 2 and out["result_count"] == 1
    assert out["degraded_reason"] is None


def test_merge_prefetched_all_duplicate_marks_duplicate():
    existing = [_web()]
    meta = {"performed": True, "provider": "Tavily", "result_count": 1,
            "degraded_reason": None}
    merged, out = cws.merge_prefetched_web(existing, [_web()], meta)
    assert len(merged) == 1 and out["result_count"] == 0
    assert out["degraded_reason"] == "duplicate"


def test_merge_prefetched_failed_meta_passthrough():
    meta = {"performed": False, "provider": None, "result_count": 0,
            "degraded_reason": "failed"}
    merged, out = cws.merge_prefetched_web([], [], meta)
    assert merged == [] and out == meta


def test_web_step_event_three_states():
    from app.services.chat_orchestration import _web_step_event

    done = _web_step_event({"performed": True, "provider": "Tavily",
                            "result_count": 5, "degraded_reason": None})
    assert done["id"] == "phase:web_search"
    assert done["title"] == "web_search_done" and done["status"] == "done"
    assert done["detail"] == "Tavily · 5"
    empty = _web_step_event({"performed": True, "result_count": 0,
                             "degraded_reason": "empty"})
    assert empty["title"] == "web_search_empty" and empty["status"] == "done"
    failed = _web_step_event({"performed": False,
                              "degraded_reason": "timeout"})
    assert failed["title"] == "web_search_failed"
    assert failed["status"] == "error"


@pytest.fixture()
def _stream_client(monkeypatch):
    monkeypatch.setenv("FORMUNEX_API_AUTH_ENABLED", "false")
    monkeypatch.setenv("FORMUNEX_DEEPSEEK_API_KEY", "test-dummy-key")
    monkeypatch.setenv("FORMUNEX_LLM_PROVIDER", "deepseek")
    from app.config import get_settings

    get_settings.cache_clear()
    from fastapi.testclient import TestClient

    from app.main import app

    yield TestClient(app)
    get_settings.cache_clear()


def _stream_events(client, monkeypatch, *, gate_on):
    """驱动 /api/chat/stream（假 LLM + 假 plan），返回 (events, plan_req)。"""
    import json

    import app.services.chat_claims as cc_mod
    import app.services.chat_orchestration as chat_mod
    import app.services.llm as llm_mod
    from app.config import get_settings

    if gate_on:
        monkeypatch.setenv("FORMUNEX_CHAT_WEB_SEARCH_ENABLED", "true")
        get_settings.cache_clear()
    searched = []
    monkeypatch.setattr(
        "app.services.literature.search_internet",
        lambda q, limit=5: searched.append(q) or [_web()],
    )
    monkeypatch.setattr(
        llm_mod, "_openai_compatible_stream",
        lambda prompt, api_key, model, max_tokens, base_url=None, *,
        on_delta=None, disable_thinking=False: (
            on_delta("答") if on_delta else None, "答")[1],
    )
    seen = {}

    def fake_plan(req, settings):
        seen["prefetch"] = getattr(req, "_web_prefetch", None)
        return {
            "question": req.question, "prompt": "p", "sources": [],
            "kb_used": 0, "entity_resolution": None, "kg_stats": None,
            "clarification": None, "rewritten_query": None, "relevant": [],
            "web_search": (seen["prefetch"] or {}).get("meta"),
            "data_sources": [],
        }

    monkeypatch.setattr(chat_mod, "_stream_answer_plan", fake_plan)
    monkeypatch.setattr(cc_mod, "build_sourced_claims", lambda *a, **k: [])
    resp = client.post(
        "/api/chat/stream",
        json={"question": "最新价格？", "sources": [], "web_search": True,
              "response_format": "markdown"},
    )
    assert resp.status_code == 200
    events = [json.loads(line[6:]) for line in resp.text.splitlines()
              if line.startswith("data: ")]
    return events, seen, searched


def test_stream_web_phase_before_plan(monkeypatch, _stream_client):
    events, seen, searched = _stream_events(
        _stream_client, monkeypatch, gate_on=True)
    assert searched, "总闸开 + 请求开必须预搜"
    assert seen["prefetch"]["hits"], "预搜 hits 须挂到 req 供 plan 合并"
    head = [(e["type"], e.get("phase") or e.get("title")) for e in events[:4]]
    assert head == [
        ("phase", "web_search"),
        ("step", "web_search_done"),
        ("phase", "retrieval"),
        ("meta", None),
    ]
    assert events[1]["detail"] == "Tavily · 1"
    assert events[3]["web_search"]["performed"] is True
    assert events[-1]["type"] == "done"


def test_stream_web_gate_off_no_phase_no_search(monkeypatch, _stream_client):
    events, seen, searched = _stream_events(
        _stream_client, monkeypatch, gate_on=False)
    assert searched == [], "总闸关零搜索"
    assert seen["prefetch"] is None
    assert not any(e.get("phase") == "web_search" for e in events)
    assert events[0] == {"type": "phase", "phase": "retrieval"}


def test_maybe_augment_merges_prefetch_without_research(monkeypatch):
    """plan 合并预搜 hits：不二次搜索，去重对真实 sources。"""
    from types import SimpleNamespace as NS

    from app.services import chat_orchestration as co

    monkeypatch.setattr(
        "app.services.literature.search_internet",
        lambda q, limit=5: (_ for _ in ()).throw(AssertionError("不应再搜")),
    )
    req = NS(web_search=True, _web_prefetch={
        "hits": [_web(), _web("https://example.com/b")],
        "meta": {"performed": True, "provider": "Tavily", "result_count": 2,
                 "degraded_reason": None},
        "retrieval_query": "q", "rewritten_query": None,
    })
    sources, meta = co._maybe_augment_with_web(
        req, _settings(), "q", [_web("https://example.com/a/")])
    assert len(sources) == 2 and meta["result_count"] == 1
