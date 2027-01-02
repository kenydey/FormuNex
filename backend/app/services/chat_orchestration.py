"""Chat orchestration, extracted from app/api/chat.py (stage 4 / SR-021).

Pure service layer: evidence/KB augmentation, answer gates, claims audit
and the SSE event generator. No FastAPI route lives here; the thin route
wrappers in app/api/chat.py own auth glue, HTTP mapping and the
StreamingResponse wrap.
"""
from __future__ import annotations

from ..domain.chat_schemas import ChatRequest
from ..domain.chat_schemas import ChatResponse
from ..domain.chat_schemas import StructuredAnswer
from ..domain.chat_schemas import structure_retrieval_context
from ..domain.kg_schemas import EntityResolutionSummary
from ..domain.kg_schemas import KGRetrieveStats
from ..domain.schemas import Evidence
from ..services.chat_claims import build_sourced_claims
from ..services.chat_claims import build_sources_audit
from ..services.chat_claims import verify_answer_claims
from ..services.citation_coords import claims_evidence as _claims_evidence
from ..services.citation_coords import reviewer_view as _reviewer_view
from ..services.errors import log_handled_exception
from ..services.llm import answer_question
from ..services.query_aware_compression import compress_evidence
from ..services.query_aware_compression import query_compress_enabled
from ..services.query_aware_compression import query_compress_token_budget
from fastapi import Request
import logging
from fastapi import HTTPException
from ..services.rag import active_rag_backend
from ..services.chat_clarify import apply_assumption_to_structured
from ..services.chat_clarify import detect_clarification
from ..services.chat_structured import generate_structured_answer
from ..services.chat_context import rewrite_query
from ..services.chat_context import trim_history

logger = logging.getLogger(__name__)



# ── B-7 reviewer 显错契约 ──────────────────────────────────────────────
# evidence_reviewer.review_answer 在配置了 evidence_reviewer_model 后失败会
# 抛 ReviewerModelError（"不静默回退，避免'以为审了'"）。调用方必须单独
# 捕获并返回显式的 reviewer error 状态，绝不 debug-only 吞掉。


def _run_evidence_review(question, answer, evidence, settings, source="chat", domain=None):
    """调用 evidence_reviewer.review_answer，B-7 显错封装。

    - ReviewerModelError → ``{"status": "error", "reviewer_error": ...}``
      （配置专用 reviewer 模型后失败必须显错，客户端绝不能误以为"已审"）；
    - 其他异常 → None（fail-open，沿用旧行为）。
    - 批 G：返回的非 pass 结果记一条浸泡采集日志行（source 标识调用点，
      domain 为请求自带的领域类别）。fix-loop 内部重审不走本函数，
      故同一问答最多记一行。
    """
    from ..services.evidence_reviewer import (
        ReviewerModelError,
        log_reviewer_shadow,
        review_answer,
    )

    try:
        result = review_answer(question, answer, evidence, settings=settings)
    except ReviewerModelError as exc:
        logger.error("reviewer 模型失败: %s", exc)
        result = {
            "status": "error",
            "reviewer_error": str(exc)[:500],
            "notes": [],
            "findings": [],
        }
    except Exception as exc:  # noqa: BLE001
        logger.debug("reviewer skipped: %s", exc)
        return None
    log_reviewer_shadow(result, source=source, domain=domain)
    return result



def _citation_date_notices(answer: str) -> list[dict]:
    """QA-06：聊天收尾的 citation_date guard（提示级，不拦截）。

    扫描最终答案正文里的脚注定义，对带日期语境的未来年份（如 LLM 编造
    的"2028 年发表"）各发一条 notice；无问题返回 []。fail-open：任何
    异常都返回 []，不阻断问答。同步 run_chat 与流式三条收尾（经
    _stream_done_payload 与两处整包 inline done）共用。
    """
    try:
        from ..services.citation_date_guard import future_dated_citation_notices

        return future_dated_citation_notices(answer or "")
    except Exception as exc:  # noqa: BLE001
        logger.debug("citation date guard skipped: %s", exc)
        return []


def _reviewer_failed(review) -> bool:
    """reviewer 是否处于显错状态（B-7）；是则跳过 fix-loop 与 auto-review。"""
    return isinstance(review, dict) and bool(review.get("reviewer_error"))



def _reviewer_notices(reviewer) -> list[dict]:
    """v16 P3-11: reviewer fail-open 时给用户可见提示（不再静默）。
    QA-01：warning / failure 状态同样进 notices（用户可见），不再只
    放在响应 JSON 里前端不看的字段上。
    返回 {"code", "message"} dict，与门 notices / 退化 notices 同型
    （ChatResponse.notices 是 list[dict]，str 会触发 pydantic 校验失败）。
    """
    if _reviewer_failed(reviewer):
        return [{
            "code": "reviewer_error",
            "message": "证据评审未完成（reviewer 异常），回答未经第二轮校验",
        }]
    # P2: reviewer 为 None（跳过）时也明确告知，不再静默
    if reviewer is None:
        return [{
            "code": "reviewer_skipped",
            "message": "证据评审未运行（已跳过），回答未经第二轮校验",
        }]
    status = ""
    if isinstance(reviewer, dict):
        status = (reviewer.get("status") or "pass").lower()
    if status == "failure":
        return [{
            "code": "reviewer_failure",
            "message": "证据评审未通过：回答存在证据支撑问题，请谨慎采信",
        }]
    if status == "warning":
        return [{
            "code": "reviewer_warning",
            "message": "证据评审提示：回答存在需要留意的证据问题，请谨慎采信",
        }]
    return []



def _bind_citations(answer: str, citations: list) -> tuple[str, dict | None]:
    """1-1：postprocess 之后接 ``bind_citations``（fail-closed  scrub）。

    从问答路径已有的 ``citations``（与答案 ``[^n]`` 同序，见
    ``llm._build_context``）构造 anchors；越界 ``[^n]`` 被清除并计数。
    返回 ``(answer, citation_binding)``，其中 ``citation_binding`` 为
    ``{"stats": {...}, "references": [...]}``，供响应元数据携带；
    绑定本身永不抛错——任何异常都 fail-open 返回原答案 + ``None``。
    """
    try:
        from ..services.citation_binder import (
            bind_citations,
            evidence_to_citation_anchors,
        )

        binding = bind_citations(
            answer or "",
            evidence_to_citation_anchors(citations or []),
            strict=True,
        )
        stats = dict(binding["stats"])
        if stats.get("dropped_out_of_range"):
            logger.info(
                "citation binder: dropped %d out-of-range [^n] marker(s) "
                "(total_anchors=%d, used=%d)",
                stats["dropped_out_of_range"],
                stats.get("total_anchors", 0),
                stats.get("used", 0),
            )
        return binding["answer"], {
            "stats": stats,
            "references": binding["references"],
        }
    except Exception as exc:  # noqa: BLE001
        logger.debug("citation binder skipped: %s", exc)
        return answer, None



def clamp_relevance(value: float) -> float:
    """Clamp a relevance score to [0, 1] (stage 4 / SR-054 public API; routes reuse it)."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return 0.5
    if n != n:
        return 0.5
    return max(0.0, min(1.0, n))



def sanitize_evidence(ev: Evidence) -> Evidence:
    """Normalise one evidence item's identifier/title/snippet (stage 4 / SR-054 public API)."""
    identifier = (ev.identifier or ev.title or "source").strip() or "source"
    title = (ev.title or identifier).strip() or identifier
    snippet = (ev.snippet or "").strip()
    return ev.model_copy(
        update={
            "source": (ev.source or "local").strip() or "local",
            "identifier": identifier,
            "title": title,
            "snippet": snippet or title,
            "relevance": clamp_relevance(ev.relevance),
        }
    )



def _augment_with_kb(
    question: str,
    sources: list[Evidence],
    *,
    project_id: str | None = None,
    include_entity_resolution: bool = False,
    wiki_mode: str | None = None,
) -> tuple[list[Evidence], int, EntityResolutionSummary | None, KGRetrieveStats | None]:
    from ..config import get_settings

    settings = get_settings()
    resolution: EntityResolutionSummary | None = None
    kg_stats: KGRetrieveStats | None = None
    wiki_added = 0

    # W3: blend Wiki condensed pages (flag-gated; prepended).
    # wiki_mode（批 4 路由器用）：仅 "wiki_first" 一档由调用方传入，透传给
    # blend（只改混入条数与排序，不改权重/封顶）；不传时沿用 settings。
    # KG/hybrid 分支以下一字未动（批 2 已阻塞，KG 扩展仍是空壳）。
    try:
        from ..services.wiki.retrieve import blend_wiki_evidence

        sources, wiki_added = blend_wiki_evidence(
            question, sources, project_id=project_id, mode=wiki_mode
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("wiki chat blend skipped: %s", exc)

    if settings.kg_enabled:
        from ..services.kg import retrieve as kg_retrieve
        from ..services.kg.retrieval import build_resolution_summary

        result = kg_retrieve(
            question,
            project_id=project_id,
            pre_evidence=sources,
            k_semantic=settings.kb_chat_top_k,
        )
        if include_entity_resolution:
            resolution = build_resolution_summary(question, project_id=project_id)
        kg_stats = result.stats
        added = max(0, len(result.evidence) - len(sources)) + wiki_added
        return result.evidence, added, resolution, kg_stats

    if not settings.kb_v2_enabled:
        return sources, wiki_added, resolution, kg_stats
    from ..services.kb_bilingual import search as bilingual_search

    hits = bilingual_search(
        question, k=settings.kb_chat_top_k, project_id=project_id
    )
    # 增量 #7: 子问题分解 —— 长问题拆成子问题，多路检索后合并。
    # opt-in（chat_subquestions_enabled），fail-open。
    if not hits and settings.chat_subquestions_enabled and len(question) > 40:
        try:
            from ..pipeline.subquestions import decompose, merge_evidence
            from ..services.kb_bilingual import search as _bi_search

            _subs = decompose(question, 3, domain="")
            _batches = []
            for _sq in _subs[1:]:  # [0] 是原问题，已检索过
                _batches.append(_bi_search(_sq, k=settings.kb_chat_top_k, project_id=project_id))
            if _batches:
                hits = merge_evidence([hits] + _batches)
        except Exception as exc:  # noqa: BLE001
            logger.debug("subquestions retrieval skipped: %s", exc)
    if not hits:
        return sources, wiki_added, resolution, kg_stats
    seen = {ev.identifier for ev in sources}
    added = [h for h in hits if h.identifier not in seen]
    return sources + added, len(added) + wiki_added, resolution, kg_stats



_REF_DOC_CHUNK_SCAN = 400



def _kb_source_of(ev: Evidence) -> str | None:
    """``kb:<source_id>#c<ord>`` → ``source_id`` (None for non-KB evidence)."""
    ident = ev.identifier or ""
    if not ident.startswith("kb:"):
        return None
    return ident[3:].split("#", 1)[0] or None



def _apply_ref_docs(
    question: str,
    sources: list[Evidence],
    ref_doc_ids: list[str] | None,
    *,
    k: int,
) -> tuple[list[Evidence], int]:
    """Restrict KB evidence to the documents the user ``@``-referenced.

    The best-matching chunks of each referenced KB document (token overlap
    with the question; every referenced document contributes at least its
    best chunk) are put first, and KB chunks from *other* documents are
    dropped. Caller-supplied, Wiki, KG and connector evidence is kept.
    Fail-open: unknown ids, an empty KB or any error leaves ``sources``
    untouched. Returns ``(sources, n_ref_chunks_added)``.
    """
    ids = [s.strip() for s in (ref_doc_ids or []) if s and s.strip()]
    if not ids:
        return sources, 0
    try:
        from ..db.chunk_store import get_chunk_store
        from ..services.kb_index import _chunk_to_evidence, _keyword_score, _source_meta, _tokens

        store = get_chunk_store()
        meta = _source_meta()
        q_tokens = _tokens(question)
        per_doc = max(1, k // len(ids)) if k > 0 else 1
        picked: list[tuple[float, object]] = []
        for sid in dict.fromkeys(ids):
            chunks = [c for c in store.get_by_source(sid, limit=_REF_DOC_CHUNK_SCAN) if (c.text or "").strip()]
            if not chunks:
                continue
            scored = sorted(
                ((_keyword_score(q_tokens, c.text or ""), -c.ord, c) for c in chunks),
                key=lambda t: (t[0], t[1]),
                reverse=True,
            )
            picked.extend((s, c) for s, _o, c in scored[:per_doc])
        if not picked:
            return sources, 0
        picked.sort(key=lambda t: t[0], reverse=True)
        ref_set = set(ids)
        ref_ev = [_chunk_to_evidence(c, meta, max(0.5, s)) for s, c in picked]
        seen = {e.identifier for e in ref_ev}
        kept = [
            e for e in sources
            if e.identifier not in seen
            and (_kb_source_of(e) is None or _kb_source_of(e) in ref_set)
        ]
        return ref_ev + kept, len(ref_ev)
    except Exception as exc:  # noqa: BLE001 - fail-open
        logger.debug("ref_doc_ids restriction skipped: %s", exc)
        return sources, 0



def _claims_and_audit(
    question: str,
    answer: str,
    citations: list[Evidence],
    *,
    structured: StructuredAnswer | None = None,
    settings=None,
):
    """Run claim verification once → (sourced_claims, sources_audit, verified).

    ``verified`` (raw :class:`VerifiedClaim` list) is returned for the P2
    runtime gates (numeric check / conflict section / abstention); None when
    claim-check is disabled.
    """
    from ..config import get_settings

    settings = settings or get_settings()
    evidence = _claims_evidence(citations)
    verified = verify_answer_claims(
        question,
        answer,
        evidence,
        structured=structured,
        settings=settings,
    )
    sourced_claims = build_sourced_claims(
        question,
        answer,
        evidence,
        structured=structured,
        settings=settings,
        verified=verified,
    )
    sources_audit = None
    if verified is not None and settings.sources_audit_enabled:
        try:
            # P1-l: 计算未验证 claim 数（答案总句数 - 实际验证数）。
            # _total 与 _extract_claims 同源（过滤后句数），否则孤立 [^n]
            # 等伪影被过滤后 _total 不变、n_unverified 会虚增（批 B）。
            from ..services.chat_claims import _claim_sentence_count

            _total = _claim_sentence_count(answer, structured)
            _n_unverified = max(0, _total - len(verified))
            sources_audit = build_sources_audit(
                evidence, verified=verified, enabled=True, n_unverified=_n_unverified
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("sources_audit skipped: %s", exc)
            sources_audit = None
    return sourced_claims, sources_audit, verified



# ── P2 运行时门（数值一致性 / 证据冲突透出 / 证据不足拒答）─────────────────
# 挂在 _claims_and_audit 之后、ChatResponse 组装之前。顺序：
#   1. P2-1 数值检查：标注 + claim 降级（不替换答案）；
#   2. P2-3 冲突段：答案尾追加（不替换答案）；
#   3. P2-2 拒答门：触发时整体替换为拒答模板（硬门）。
# v16: 同步与流式路径均调用此函数（旧注释"流式不经过"已过时）。

def _answer_data_sources(hybrid_out: dict, sources: list) -> list[str]:
    """Where an answer's material came from. ``hybrid_answer`` reports it truthfully - an empty list when it had neither SQL
    rows nor a retrieved passage (P1-b) - so an empty list must stay empty: the old ``or ["kb_evidence"]`` turned it back
    into a claim of grounding. Only when the hook did not run at all (no ``data_sources`` key) is it inferred from the sources."""
    if "data_sources" in hybrid_out:
        return list(hybrid_out["data_sources"] or [])
    return ["kb_evidence"] if sources else []



_ABSTAIN_TEMPLATE = (
    "证据不足，无法基于现有证据回答该问题。\n\n"
    "{reason}"
    "为避免误导，本次不生成确定性结论。建议补充相关文献、专利或实验数据后重试，或缩小问题范围。"
)


_ABSTAIN_REASON_NO_EVIDENCE = "未检索到任何可用证据"

_ABSTAIN_REASON_UNSUPPORTED = (
    "已检索到的证据不足以支撑可靠回答（{n_claims} 条论断中 {n_not_supported} 条"
    "未获充分证据支撑——缺乏支撑、证据不足或相互冲突），"
)


_RETRIEVAL_DEGRADED_MODES = ("degraded", "keyword", "stale")



def _plan_retrieval_query(req, settings, history):
    """流式 plan 的检索查询（改写 + 结构图上下文）。

    批 2 实时 step 把 web 搜索拆到 plan 前独立执行，预搜与 plan 必须
    用同一 retrieval_query，故抽为共用 helper（rewrite_query 的模块内
    import 保持既有 monkeypatch 点）。
    """
    from ..services.chat_context import rewrite_query

    question = (req.question or "").strip()
    retrieval_query, rewritten_query = rewrite_query(
        question, history, req.clarified_entities, settings=settings
    )
    struct_ctx = structure_retrieval_context(req.structure)
    if struct_ctx:
        retrieval_query = f"{struct_ctx} {retrieval_query}".strip()
        rewritten_query = rewritten_query or retrieval_query
    return retrieval_query, rewritten_query


def _prefetch_web_for_stream(req, settings) -> None:
    """plan 前独立联网搜索（批 2 实时 step）：结果挂 req._web_prefetch。

    只搜不合并——合并仍在 plan 内原位置（连接器证据后）做，sources
    顺序与 [^n] 同序不变量不变。永不抛：失败降级为 failed meta，
    plan 合并时原样透传、notices 明示。
    """
    from ..services.chat_context import trim_history

    retrieval_query, rewritten_query = _plan_retrieval_query(
        req, settings, trim_history(req.history)
    )
    try:
        from ..services.chat_web_search import augment_with_web

        hits, meta = augment_with_web(retrieval_query, [], settings=settings)
    except Exception as exc:  # noqa: BLE001 — 联网是增广，永不阻塞回答
        logger.debug("chat web search prefetch skipped: %s", exc)
        hits, meta = [], {
            "requested": True,
            "performed": False,
            "provider": None,
            "result_count": 0,
            "cited_count": 0,
            "cached": False,
            "date_min": None,
            "date_max": None,
            "date_approx": False,
            "degraded_reason": "failed",
            "latency_ms": None,
        }
    req._web_prefetch = {
        "hits": hits,
        "meta": meta,
        "retrieval_query": retrieval_query,
        "rewritten_query": rewritten_query,
    }


def _web_step_event(meta) -> dict:
    """联网搜索收尾 step 事件（title 为前端 i18n phase key 后缀）。"""
    meta = meta or {}
    reason = meta.get("degraded_reason")
    if reason in ("failed", "timeout"):
        title, status, detail = "web_search_failed", "error", None
    elif reason in ("empty", "empty_query") or not meta.get("performed"):
        title, status, detail = "web_search_empty", "done", None
    else:
        title, status = "web_search_done", "done"
        detail = f"{meta.get('provider') or 'web'} · {meta.get('result_count') or 0}"
    return {
        "type": "step",
        "id": "phase:web_search",
        "title": title,
        "status": status,
        "detail": detail,
    }


def _maybe_augment_with_web(req, settings, query, sources):
    """联网批 1 双管线共用接线：请求开关 + 总闸双开才搜。

    未请求 → (sources, None) 零行为变化；总闸关 → meta 明示 disabled
    但不发 notices（部署方决定）；搜索失败由 augment_with_web 降级。
    """
    if not getattr(req, "web_search", False):
        return sources, None
    if not getattr(settings, "chat_web_search_enabled", False):
        return sources, {
            "requested": True,
            "performed": False,
            "provider": None,
            "result_count": 0,
            "cited_count": 0,
            "cached": False,
            "date_min": None,
            "date_max": None,
            "date_approx": False,
            "degraded_reason": "disabled",
            "latency_ms": None,
        }
    prefetch = getattr(req, "_web_prefetch", None)
    if prefetch is not None:
        # 批 2：流式已在 plan 前搜完，此处只合并（去重对真实 sources）。
        from ..services.chat_web_search import merge_prefetched_web

        merged, meta = merge_prefetched_web(
            sources, prefetch.get("hits") or [], prefetch.get("meta")
        )
        return [sanitize_evidence(e) for e in merged], meta
    try:
        from ..services.chat_web_search import augment_with_web

        merged, meta = augment_with_web(query, sources, settings=settings)
        return [sanitize_evidence(e) for e in merged], meta
    except Exception as exc:  # noqa: BLE001 — 联网是增广，永不阻塞回答
        logger.debug("chat web search augment skipped: %s", exc)
        return sources, {
            "requested": True,
            "performed": False,
            "provider": None,
            "result_count": 0,
            "cited_count": 0,
            "cached": False,
            "date_min": None,
            "date_max": None,
            "date_approx": False,
            "degraded_reason": "failed",
            "latency_ms": None,
        }


def _web_done_fields(meta, citations, data_sources) -> dict:
    """done 负载的 web 三字段：meta 回填 cited_count、data_sources 含
    "web"（实际进 citations 才算）、联网状态 notices。"""
    from ..services.chat_web_search import finalize_web_meta, web_notices

    final_meta = finalize_web_meta(meta, citations)
    out_sources = list(data_sources or [])
    if final_meta and final_meta.get("cited_count") and "web" not in out_sources:
        out_sources.append("web")
    return {
        "web_search": final_meta,
        "data_sources": out_sources if data_sources is not None else None,
        "web_notices": web_notices(final_meta),
    }


def _retrieval_degradation_notices(kb_used: int, req: ChatRequest | None = None) -> list[dict]:
    """B-1: BM25-only 退化显式提示（另含深度模式的降级提示）。

    KB 实际参与检索（kb_used>0）但向量层退化/缺失时返回提示位，否则 []。
    探测失败时返回 []（不阻断问答）。
    """
    deep = list(getattr(req, "_deep_notices", None) or [])
    if not kb_used or kb_used <= 0:
        return deep
    notices = deep + _vector_degradation_notices()
    # QA-10：检索扫描触顶进 notices（与 BM25-only 退化提示同级，用户可见）。
    # hybrid_search_scored 每次扫描后刷新 _LAST_SCAN（见 last_scan_info）；
    # 此处只读最近一次扫描：本请求的 KB 检索刚跑过，读到的即本次扫描。
    # fail-open：读不到/异常时不追加，不阻断问答。
    try:
        from ..services.hybrid_search import last_scan_info

        scan = last_scan_info() or {}
        if scan.get("truncated"):
            notices.append(
                {
                    "code": "retrieval_scan_truncated",
                    "message": (
                        f"知识库扫描已达上限（已扫 {scan.get('scanned')}/"
                        f"{scan.get('limit')} 条），较早入库的内容可能未参与"
                        "本次检索，结果可能不完整。"
                    ),
                }
            )
    except Exception as exc:  # noqa: BLE001
        logger.debug("scan truncation notice skipped: %s", exc)
    return notices



def _vector_degradation_notices() -> list[dict]:
    try:
        from ..services.kb_index import kb_vector_notice

        vec = kb_vector_notice() or {}
        if vec.get("vector_mode") in _RETRIEVAL_DEGRADED_MODES:
            return [
                {
                    "code": "retrieval_degraded",
                    "message": vec.get("vector_hint")
                    or "知识库检索已退化为关键词匹配，语义排序不可用。",
                }
            ]
    except Exception as exc:  # noqa: BLE001
        logger.debug("retrieval degradation probe failed: %s", exc)
    return []



_NUMERIC_DOWNGRADE = {"supported": "weak", "weak": "unsupported"}



def _apply_answer_gates(
    question: str,
    answer: str,
    citations,
    sourced_claims,
    verified,
    settings,
    # D P2-4: paperqa 路径的引用格式非 [^n]，数值检查会误报，跳过。
    is_paperqa: bool = False,
    # QA-19: 结构化答案的 claim 计数以 key_findings 为准（与 _extract_claims
    # 同源），调用方有 structured 时传入；无则按 answer 文本计数。
    structured=None,
):
    """Apply P2-1/P2-3/P2-2 gates.

    Returns (answer, sourced_claims, abstained, notices). ``notices`` is a
    list of {"code", "message"} dicts for B-1 fail-open visibility: e.g. the
    numeric check being skipped (never silently ignored again).
    """
    from ..services.numeric_check import (
        check_answer_numbers,
        extract_numbers,
        format_numeric_note,
    )
    from ..pipeline.claim_checker import ClaimVerdict

    gated_answer = answer
    abstained = False
    notices: list[dict] = []

    # —— P2-1：数值一致性运行时检查 ——
    # D P2-4: paperqa 路径跳过（引用格式非 [^n]，会误报）。
    if settings.chat_numeric_check_enabled and citations and not is_paperqa:
        try:
            evidence_texts = [
                f"{c.title or ''} {c.snippet or ''}" for c in citations
            ]
            failures = check_answer_numbers(gated_answer, evidence_texts)
        except Exception as exc:  # noqa: BLE001
            logger.debug("numeric check skipped: %s", exc)
            # B-1: fail-open 降级必须显式提示用户，不再静默跳过。
            notices.append(
                {
                    "code": "numeric_check_skipped",
                    "message": "数值一致性检查未能执行，答案中的数字未经核验，请自行确认关键数值。",
                }
            )
            failures = []
        if failures:
            gated_answer = gated_answer + format_numeric_note(failures)
            if sourced_claims:
                import math as _math
                import re as _re

                def _hit(claim_text: str) -> bool:
                    cnums = extract_numbers(claim_text or "")
                    if not cnums:
                        return False
                    for f in failures:
                        m = _re.search(r"([0-9]+(?:\.[0-9]+)?)", f["claim"])
                        if not m:
                            continue
                        fv = float(m.group(1))
                        if any(
                            _math.isclose(fv, cv, rel_tol=1e-6, abs_tol=1e-9)
                            for cv, _ in cnums
                        ):
                            return True
                    return False

                for sc in sourced_claims:
                    if _hit(sc.text) and sc.status in _NUMERIC_DOWNGRADE:
                        sc.status = _NUMERIC_DOWNGRADE[sc.status]
    elif (
        is_paperqa
        and settings.chat_numeric_check_enabled
        and citations
    ):
        # QA-05（二选一之②）：paperqa 引用格式无法映射为 [^n]，数值检查
        # 会误报，故同步/流式两路统一跳过；跳过本身进 notices，不再静默。
        # （真实 PaperQA 输出格式未经有 key 环境核实前，不选方案①。）
        notices.append(
            {
                "code": "numeric_check_skipped",
                "message": "PaperQA 路径数值一致性检查已跳过（引用格式与 [^n] 不兼容），答案中的数字未经核验，请自行确认关键数值。",
            }
        )

    # —— P2-3：conflicting 判词显式透出 ——
    if (
        settings.chat_conflict_section_enabled
        and verified
    ):
        # P0-3: verified.evidence_indices 是相对 Wiki 过滤后列表的下标，
        # 渲染时必须映射回完整 citations 序号，否则引用错位。
        _filtered = _claims_evidence(citations)
        _full_idx = {id(e): i for i, e in enumerate(citations)}
        _f2f = [_full_idx[id(e)] for e in _filtered if id(e) in _full_idx]
        conflicts = [
            v for v in verified if v.verdict == ClaimVerdict.conflicting
        ]
        if conflicts:
            lines = ["\n\n【证据冲突】以下论断的证据相互矛盾，请谨慎采信："]
            for v in conflicts:
                refs = ", ".join(
                    f"[^{_f2f[i] + 1}]"
                    for i in (v.evidence_indices or [])
                    if 0 <= i < len(_f2f)
                )
                src = f"（相关证据 {refs} 结论不一致）" if refs else ""
                lines.append(f"- 「{v.text}」{src}")
            gated_answer = gated_answer + "\n".join(lines)

    # —— P2-2：证据不足拒答硬门 ——
    # B-5：门限按问答难度自适应 — 难题门限收紧（最多 20%），更容易拒答；
    # 简单问答恒等于 base，保持 pin 住的 0.5 边界行为。
    from ..services.gate_difficulty import (
        adaptive_abstention_threshold,
        estimate_difficulty,
    )

    base_threshold = float(settings.chat_abstention_threshold or 0.5)
    should_abstain = False
    n_claims, n_not_supported = 0, 0
    if not citations:
        should_abstain = True
    elif verified:
        n_claims = len(verified)
        # 审核批 1（05-chat #1）：分子计全部"未获充分支撑"的论断——
        # unsupported + insufficient（weak）+ conflicting。旧口径只数
        # unsupported，全 insufficient/conflicting 的答案不拒答。阈值
        # 本身不动（不放宽红线），只是计数口径补全；未知判词同样
        # 计入（fail-closed）。
        n_not_supported = sum(
            1 for v in verified if v.verdict != ClaimVerdict.supported
        )
    else:
        # P0-1: 拒答门去耦合 claim-check —— claim-check 关闭时不能静默放行。
        # 审核批 1（05-chat #1）：verified=[]（claim 抽取为空/结构化空）
        # 与 verified is None 同样回退引用启发式，旧代码两分支都不走、
        # 有 citations 即放行。
        # 回退到引用启发式：引用整体过弱（max relevance<0.3）或单条中等引用（<2条且<0.5）则拒答。
        # 单条强引用（≥0.5）仍放行，避免误杀。
        n_cit = len(citations)
        try:
            relevances = [
                float(c.get("relevance", 0.5) if isinstance(c, dict) else getattr(c, "relevance", 0.5))
                for c in citations
            ]
        except Exception:
            relevances = []
        max_rel = max(relevances) if relevances else 0.0
        if max_rel < 0.3 or (n_cit < 2 and max_rel < 0.5):
            should_abstain = True
            logger.info(
                "chat abstention gate fired (no verified claims, "
                "citation heuristic): citations=%d max_relevance=%.3f",
                n_cit, max_rel,
            )
    threshold = adaptive_abstention_threshold(
        base_threshold,
        estimate_difficulty(question=question, answer=gated_answer, n_claims=n_claims),
    )
    if not should_abstain and verified:
        if n_claims and n_not_supported / n_claims > threshold:
            should_abstain = True
    if should_abstain:
        if n_claims:
            reason = _ABSTAIN_REASON_UNSUPPORTED.format(
                n_claims=n_claims, n_not_supported=n_not_supported
            )
        else:
            reason = _ABSTAIN_REASON_NO_EVIDENCE + "，"
        gated_answer = _ABSTAIN_TEMPLATE.format(reason=reason)
        abstained = True
        # P1-c: 拒答时清空 claims —— 避免前端收到"证据不足"+被丢弃答案的 claims
        sourced_claims = []
        logger.info(
            "chat abstention gate fired: citations=%d claims=%d "
            "not_supported=%d threshold=%.2f",
            len(citations or []),
            n_claims,
            n_not_supported,
            threshold,
        )

    # QA-12：弱来源封顶的消费方——被封顶的 supported 论断进 notices，
    # 提示用户弱支撑；否则封顶只是无人消费的数字。审核批 1（05-chat
    # #11）：判定依据是 build_sourced_claims 显式标记的 capped_by，
    # 不再用 confidence 数值反推（web-only 封顶 0.5/0.6 曾误报为
    # wiki 封顶）。拒答时 claims 已清空，不会误报。
    try:
        if sourced_claims:
            from ..services.chat_claims import _clamped_cap

            n_wiki_capped = sum(
                1
                for sc in sourced_claims
                if sc.status == "supported"
                and getattr(sc, "capped_by", None) == "wiki"
            )
            if n_wiki_capped:
                cap = _clamped_cap(
                    getattr(settings, "wiki_claim_confidence_cap", None), 1.0
                )
                notices.append(
                    {
                        "code": "wiki_only_support_capped",
                        "message": (
                            f"{n_wiki_capped} 条论断仅由 Wiki 内容支撑，"
                            f"置信度已封顶为 {cap}，请结合原始文献复核后再采信。"
                        ),
                    }
                )
            n_mixed_capped = sum(
                1
                for sc in sourced_claims
                if sc.status == "supported"
                and getattr(sc, "capped_by", None) == "wiki+web"
            )
            if n_mixed_capped:
                notices.append(
                    {
                        "code": "wiki_web_support_capped",
                        "message": (
                            f"{n_mixed_capped} 条论断仅由 Wiki 与网页内容支撑，"
                            "置信度已按较弱来源封顶，请结合原始文献复核后再采信。"
                        ),
                    }
                )
    except Exception as exc:  # noqa: BLE001
        logger.debug("weak-source cap notice skipped: %s", exc)

    # QA-19：超 _MAX_CLAIMS（20 句）未验证的尾部论断进 notices（用户可见），
    # 不再只进 sources_audit JSON。只提示、不改拒答门分母、不改采样策略
    # （门禁行为变更需决策）。拒答时 claims 已清空、答案已替换，不再追加；
    # claim-check 关闭（verified is None）时无"已验证子集"概念，同样不追加。
    # 计数用原始 answer（门控追加的数值注记/冲突段不是待验证论断）与调用方
    # 传入的 structured，与 _extract_claims / _claim_sentence_count 同源。
    # 2026-11-27 修正：未验证尾部 = 超出 cap 的句数（total − 20），不是
    # total − len(verified)——verified 可能因核验未跑满而短于 total（如直接
    # 调用的 paperqa 路径传 verified=[]），那不是"超出上限未验证"，旧式子
    # 会对 1 句答案也误报 1 句未验证（test_qa05_paperqa_numeric_gate 回归）。
    try:
        if verified is not None and not abstained:
            from ..pipeline.claim_checker import _MAX_CLAIMS
            from ..services.chat_claims import _claim_sentence_count

            _total = _claim_sentence_count(answer, structured)
            _n_unverified = max(0, _total - _MAX_CLAIMS)
            if _n_unverified:
                notices.append(
                    {
                        "code": "claims_unverified",
                        "message": (
                            f"答案共 {_total} 句论断，其中 {_n_unverified} 句超出"
                            "核验上限（20 句）未验证，请结合原始文献复核尾部内容。"
                        ),
                    }
                )
    except Exception as exc:  # noqa: BLE001
        logger.debug("unverified claims notice skipped: %s", exc)

    return gated_answer, sourced_claims, abstained, notices




def _ensure_answer(text: str | None, *, fallback: str = "暂无可用回答。") -> str:
    cleaned = (text or "").strip()
    return cleaned or fallback



def _with_deep_evidence(req: ChatRequest, query: str, sources: list) -> tuple[list, list[dict]]:
    """深度模式: PageIndex stage-2 reads (page-anchored) go first; fail-open with a visible notice."""
    if not getattr(req, "deep", False):
        return sources, []
    from ..config import get_settings

    if not get_settings().pageindex_enabled:
        return sources, [{"code": "deep_mode_unavailable", "message": "深度模式未启用（pageindex_enabled 关闭），已按普通检索回答"}]
    try:
        from ..db.source_store import get_source_store
        from ..services.pageindex.two_stage import navigation_evidence, two_stage_retrieve

        result = two_stage_retrieve(query, project_id=req.project_id, deep=True)
        store = get_source_store()
        titles = {}
        for d in result.documents:
            doc = store.get(d.source_id)
            titles[d.source_id] = (doc.title if doc else "") or d.source_id
        deep = [sanitize_evidence(ev) for ev in navigation_evidence(result.documents, titles=titles)]
    except Exception as exc:  # noqa: BLE001 — fail-open, but say so
        log_handled_exception(logger, exc, "chat deep mode: PageIndex retrieval failed")
        return sources, [{"code": "deep_mode_failed", "message": "深度检索失败，已按普通检索回答"}]
    if not deep:
        return sources, [{"code": "deep_mode_empty", "message": "深度检索未找到可导航的长文档，已按普通检索回答"}]
    seen = {ev.identifier for ev in deep}
    return (deep + [ev for ev in sources if ev.identifier not in seen])[:50], []


def _with_routed_deep_evidence(req: ChatRequest, query: str, sources: list) -> tuple[list, list[dict]]:
    """批 4 路由器 deep 臂：PageIndex Stage 2 自动模式（deep=None）。

    与 ``_with_deep_evidence``（显式 deep=True）同构，只差一点：自动模式
    不绕页数门与分类器——分类器放行已由路由器判定，页数门与批 3-2 启发式
    升级在 ``two_stage_retrieve(deep=None)`` 内部再生效；LLM 导航只在
    分类器放行且有 LLM 时用（与 deepen_documents 既有规则一致）。
    fail-open，失败/无证据时返回原 sources + 可见 notice。
    """
    from ..config import get_settings

    if not get_settings().pageindex_enabled:
        return sources, [{"code": "routed_deep_unavailable", "message": "深度模式未启用（pageindex_enabled 关闭），已按普通检索回答"}]
    try:
        from ..db.source_store import get_source_store
        from ..services.pageindex.two_stage import navigation_evidence, two_stage_retrieve

        result = two_stage_retrieve(query, project_id=req.project_id, deep=None)
        store = get_source_store()
        titles = {}
        for d in result.documents:
            doc = store.get(d.source_id)
            titles[d.source_id] = (doc.title if doc else "") or d.source_id
        deep = [sanitize_evidence(ev) for ev in navigation_evidence(result.documents, titles=titles)]
    except Exception as exc:  # noqa: BLE001 — fail-open, but say so
        log_handled_exception(logger, exc, "chat routed deep mode: PageIndex retrieval failed")
        return sources, [{"code": "routed_deep_failed", "message": "深度检索失败，已按普通检索回答"}]
    if not deep:
        return sources, [{"code": "routed_deep_empty", "message": "路由深度检索未找到可导航的长文档，已按普通检索回答"}]
    seen = {ev.identifier for ev in deep}
    return (deep + [ev for ev in sources if ev.identifier not in seen])[:50], []


def run_chat(req: "ChatRequest", caller_id: str | None) -> ChatResponse:
    """POST /api/chat orchestration, extracted from the route (stage 4 / SR-021).

    The route wrapper owns auth glue (_bind_owner) and HTTP mapping; this
    function only logs and re-raises, never maps to HTTPException.
    """
    import time as _time
    _t0 = _time.time()
    _marks: list[str] = []

    def _mark(name: str) -> None:
        _marks.append(f"{name}={_time.time() - _t0:.1f}s")

    try:
        from ..config import get_settings

        settings = get_settings()
        # 化学模式总闸（批 0，fail-closed）：关时 chem 回落 chat，
        # 此后所有 req.mode 读取（响应 mode 字段等）均为实际模式。
        from ..services.chat_chem_tools import effective_chat_mode

        req.mode = effective_chat_mode(req.mode, settings)
        question = req.question.strip()
        history = trim_history(req.history)
        _mark("parse")

        retrieval_query, rewritten_query = rewrite_query(
            question,
            history,
            req.clarified_entities,
            settings=settings,
        )

        # 结构图上下文：相似材料名并入检索 query（增强命中），不污染展示文案。
        struct_ctx = structure_retrieval_context(req.structure)
        if struct_ctx:
            retrieval_query = f"{struct_ctx} {retrieval_query}".strip()
            rewritten_query = rewritten_query or retrieval_query

        sources = [sanitize_evidence(ev) for ev in req.sources]
        sources, req._deep_notices = _with_deep_evidence(req, retrieval_query, sources)
        # 批 4 确定性路由器（默认关，query_router_enabled）：在 _augment_with_kb
        # 之前选管道。显式 deep=true 已在上面走完（最高优先，不经路由）；
        # deep 臂调自动模式 Stage 2 并置顶导航证据，wiki_first 臂只把 blend
        # 切到已有的 wiki_first 模式（k=8 前置，权重/封顶不变），structured /
        # hybrid 臂不改现状（hybrid_answer 本就无条件调用、内部分类）。
        # 流式路径（_stream_answer_plan）本次不接路由器，保持现状叠加管线。
        wiki_mode: str | None = None
        if settings.query_router_enabled and not getattr(req, "deep", False):
            try:
                from ..services.query_router import route_query

                _decision = route_query(retrieval_query, project_id=req.project_id)
                logger.info(
                    "query router: route=%s reason=%s intent=%s pageindex=%s wiki_stable=%s",
                    _decision.route,
                    _decision.reason,
                    _decision.intent_route,
                    _decision.pageindex_allowed,
                    _decision.wiki_stable_hit,
                )
                if _decision.route == "deep":
                    sources, _routed_notices = _with_routed_deep_evidence(
                        req, retrieval_query, sources
                    )
                    req._deep_notices = list(req._deep_notices or []) + _routed_notices
                elif _decision.route == "wiki_first":
                    wiki_mode = "wiki_first"
            except Exception as exc:  # noqa: BLE001 — 路由失败即回退现状管线
                logger.debug("query router skipped: %s", exc)
        sources, kb_used, entity_resolution, kg_stats = _augment_with_kb(
            retrieval_query,
            sources,
            project_id=req.project_id,
            include_entity_resolution=req.include_entity_resolution,
            wiki_mode=wiki_mode,
        )
        # @-referenced KB documents restrict the KB half of the evidence (fail-open).
        sources, _ref_added = _apply_ref_docs(
            retrieval_query, sources, req.ref_doc_ids, k=settings.kb_chat_top_k
        )
        kb_used += _ref_added
        # B-1: BM25-only 退化显式提示。KB 实际参与检索（kb_used>0）但向量层
        # 退化/缺失时，语义排序已失效，用户必须看得见。
        retrieval_notices = _retrieval_degradation_notices(kb_used, req)
        try:
            from ..services.connectors_builtin import gather_connector_evidence

            extra = gather_connector_evidence(
                retrieval_query,
                list(req.selected_connectors or []),
                settings=settings,
            )
            if extra:
                sources = sources + [sanitize_evidence(e) for e in extra]
        except Exception as exc:  # noqa: BLE001
            logger.debug("connector enrich skipped: %s", exc)
        # 联网批 1：连接器证据之后、澄清之前；开关开 = 每轮必搜。
        sources, web_meta = _maybe_augment_with_web(
            req, settings, retrieval_query, sources
        )
        _mark("kb_augment")

        clarification = detect_clarification(
            question,
            history,
            req.clarified_entities,
            settings=settings,
        )
        _mark("clarify")

        structured: StructuredAnswer | None = None
        citations: list[Evidence]
        from ..services.evidence_synthesis import (
            evidence_mode_active,
            try_paperqa_answer,
            postprocess_evidence_answer,
        )

        use_evidence = evidence_mode_active(req.mode, settings)

        prompt_prefix = ""
        try:
            if settings.chat_skills_runtime_enabled and (
                use_evidence or req.selected_skills or req.selected_mcp_servers
            ):
                from ..services.evidence_synthesis import build_evidence_prompt_prefix

                prompt_prefix = build_evidence_prompt_prefix(
                    skill_ids=list(req.selected_skills or []),
                    mcp_server_ids=list(req.selected_mcp_servers or []),
                    settings=settings,
                    project_id=req.project_id,
                )
        except Exception as exc:  # noqa: BLE001
            logger.debug("sync skill/mcp prefix skipped: %s", exc)

        # C-3 — unified hybrid routing: one decision drives the SQL half and
        # the literature half (replaces the SQL-only structured_data_block).
        # chat already retrieved literature into `sources`, so pass it in —
        # hybrid_answer never re-retrieves. Fail-open: the hook never raises;
        # SQL failure falls back to the pure-literature path.
        hybrid_out: dict = {}
        try:
            from ..services.text2sql import hybrid_answer

            hybrid_out = hybrid_answer(
                retrieval_query,
                settings=settings,
                project_id=req.project_id,
                owner_id=getattr(req, "_owner_id", None),
                evidence=sources,
                include_evidence_text=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("hybrid_answer hook skipped: %s", exc)
        fused_block = hybrid_out.get("fused_context") or ""
        if fused_block:
            prompt_prefix = (
                f"{fused_block}\n\n{prompt_prefix}" if prompt_prefix else fused_block
            )
        data_sources = _answer_data_sources(hybrid_out, sources)

        # QA-13：会话内存与流式共享同一调用（project → global 回退，见
        # evidence_synthesis.memory_block_for_prompt）。不挂在上面的
        # chat_skills_runtime_enabled 门下——流式 enrich_chat_prompt 内
        # mem_block 同样不依赖该门（只 enrich 本身受门控）。
        try:
            from ..services.evidence_synthesis import memory_block_for_prompt

            _mem_block = memory_block_for_prompt(question, req.project_id)
            if _mem_block:
                prompt_prefix = (
                    f"{prompt_prefix}\n\n{_mem_block}" if prompt_prefix else _mem_block
                )
        except Exception as exc:  # noqa: BLE001
            logger.debug("sync memory block skipped: %s", exc)

        # 化学模式 persona（批 0）：同步路径无工具循环，persona/数值
        # 纪律经 prompt_prefix（markdown）/ prompt_prefix 参数
        # （structured）注入；非 chem 时为 None，零行为变化。
        chem_persona = None
        if req.mode == "chem":
            from ..services.chat_chem_tools import chem_mode_system_block

            chem_persona = chem_mode_system_block()
            prompt_prefix = (
                f"{chem_persona}\n\n{prompt_prefix}" if prompt_prefix else chem_persona
            )

        # QA-05：同步 paperqa 答案同样跳过数值门（与流式对齐，二选一之②）。
        is_paperqa_answer = False
        if req.response_format == "structured" and settings.chat_structured_enabled:
            structured, struct_err, eff_sources = generate_structured_answer(
                question,
                sources,
                history=history,
                domain=req.domain,
                settings=settings,
                prompt_prefix=chem_persona,
            )
            if structured is not None:
                structured = apply_assumption_to_structured(structured, clarification)
                answer = _ensure_answer(structured.summary)
                # P1-11: citations 取压缩后列表，与 LLM 所见 [n] 同序。
                citations = eff_sources[: min(8, len(eff_sources))]
            else:
                logger.warning("structured chat fallback: %s", struct_err)
                answer, citations = answer_question(
                    question,
                    sources,
                    domain=req.domain,
                    history=history,
                    structure=req.structure,
                    prompt_prefix=prompt_prefix or None,
                    retrieval_query=retrieval_query,
                )
                answer = _ensure_answer(answer)
            _mark("answer")
        else:
            # QA-05：同步 paperqa 答案同样跳过数值门（与流式 paperqa 分支
            # 对齐，二选一之②）；answer_question 内置 paperqa tier 与此
            # 无关——try_paperqa_answer 已先行尝试，同源失败时内置 tier 亦不可用。
            pq = try_paperqa_answer(question, sources) if use_evidence else None
            if pq:
                is_paperqa_answer = True
                answer, citations = pq
                answer = _ensure_answer(answer)
            else:
                answer, citations = answer_question(
                    question,
                    sources,
                    domain=req.domain,
                    history=history,
                    structure=req.structure,
                    prompt_prefix=prompt_prefix or None,
                    retrieval_query=retrieval_query,
                )
                answer = _ensure_answer(answer)
            _mark("answer")

        # D P2-3: 检查具体标记而非单字"按" —— "按"太常用（按照/按标准），
        # 单字检查导致澄清提示几乎恒被抑制。
        if clarification and clarification.possible_meanings and "（默认按" not in answer:
            hint = clarification.possible_meanings[0]
            answer = f"{answer}\n\n（默认按「{hint}」理解；如需其他含义请说明。）"

        doi_results = None
        citation_expand = None
        evidence_provenance = None
        evidence_reviewer = None
        reviewer_fix = None
        citation_binding = None
        mcp_permission_required = None
        mcp_tool_results = None
        if use_evidence or req.selected_skills or req.selected_mcp_servers:
            answer, emeta = postprocess_evidence_answer(answer, settings=settings)
            doi_results = emeta.get("doi_results")
            citation_expand = emeta.get("citation_expand") or None
            # 1-1：postprocess 之后接 bind_citations（fail-closed scrub）。
            answer, citation_binding = _bind_citations(answer, citations)
            # v24-fix: reviewer 坐标对齐 —— 重写答案 [^n] 到过滤后空间。
            _rev_answer, _rev_evidence = _reviewer_view(answer, citations)
            evidence_reviewer = _run_evidence_review(
                question,
                _rev_answer,
                _rev_evidence,
                settings,
                source="chat_sync",
                domain=req.domain,
            )
            if (
                evidence_reviewer
                and not _reviewer_failed(evidence_reviewer)
                and (evidence_reviewer.get("status") or "pass") != "pass"
            ):
                try:
                    from ..services.reviewer_fix_loop import run_fix_loop

                    def _repair(_q: str, auditor: str):
                        # P0-4: 返回 (answer, citations)，供 fix-loop 重绑引用。
                        repaired, cited = answer_question(
                            f"{question}\n\n{auditor}\n\n请输出修订后的完整回答：",
                            sources,
                            domain=req.domain,
                            history=history,
                            structure=req.structure,
                        )
                        return _ensure_answer(repaired), cited

                    answer, reviewer_fix = run_fix_loop(
                        question=question,
                        answer=answer,
                        # P0-4: 传完整 citations（答案 [^n] 与之对齐）；loop 内
                        # 部 review 时自行过滤 Wiki，重绑在完整空间做。
                        citations=citations,
                        review=evidence_reviewer,
                        settings=settings,
                        repair_fn=_repair,
                        max_rounds=3,
                        project_id=req.project_id,
                    )
                    if reviewer_fix and reviewer_fix.get("findings"):
                        evidence_reviewer = reviewer_fix["findings"]
                    # v13-1: 空列表也是合法重绑结果，用 is not None。
                    if reviewer_fix and reviewer_fix.get("citations") is not None:
                        citations = reviewer_fix["citations"]
                    # 1-1：repair 重生成的答案可能带新的越界 [^n]（fix-loop 内
                    # 的重绑刻意保留它们供 reviewer 标记）；review 已结束，
                    # 最终答案再 scrub 一次，stats 以最终答案为准。
                    if reviewer_fix is not None:
                        answer, _rebound = _bind_citations(answer, citations)
                        if _rebound is not None:
                            citation_binding = _rebound
                    # v17-3: 同步 structured.summary —— fix-loop 重生成了 answer，
                    # structured 对象仍是旧文本，两张皮。
                    # v18-2: 同步补全 —— key_findings 等文本字段清空（迫使
                    # _extract_claims 回退到按 answer 分句提取，避免验证过期文本）；
                    # formulation_hints 的 [n] 型 evidence_ref 清空（无 old_to_new
                    # 映射，错误编号比缺失更糟）。
                    if structured is not None and reviewer_fix:
                        try:
                            import re as _re

                            _hints = []
                            for _h in structured.formulation_hints or []:
                                _ref = _h.evidence_ref or ""
                                if _re.fullmatch(r"\[\d+\]", _ref.strip()):
                                    _h = _h.model_copy(update={"evidence_ref": ""})
                                _hints.append(_h)
                            structured = structured.model_copy(
                                update={
                                    "summary": answer,
                                    "key_findings": [],
                                    "data_conflicts": [],
                                    "uncertainty_notes": [],
                                    "assumptions": [],
                                    "formulation_hints": _hints,
                                }
                            )
                        except Exception:  # noqa: BLE001
                            pass
                except Exception as exc:  # noqa: BLE001
                    logger.debug("reviewer fix-loop skipped: %s", exc)

            # QA-01：warning-only 写影子 ReviewRun（不进 fix-loop）。
            # fix-loop 关时 run_fix_loop 不写 run；此处补写，使 warning /
            # failure 有可审计落盘记录；run_id 挂到 evidence_reviewer 上。
            if (
                evidence_reviewer
                and isinstance(evidence_reviewer, dict)
                and not _reviewer_failed(evidence_reviewer)
                and (evidence_reviewer.get("status") or "pass") != "pass"
                and (reviewer_fix is None or not reviewer_fix.get("run_id"))
            ):
                try:
                    from ..services.reviewer_fix_loop import write_shadow_review_run

                    _shadow = write_shadow_review_run(
                        question=question,
                        answer=answer,
                        review=evidence_reviewer,
                        settings=settings,
                        project_id=req.project_id,
                    )
                    if _shadow is not None:
                        evidence_reviewer = {
                            **evidence_reviewer,
                            "review_run_id": _shadow["run_id"],
                        }
                except Exception as exc:  # noqa: BLE001
                    logger.debug("shadow review run skipped: %s", exc)

        # MCP skill-doc inject is handled in evidence_synthesis; optional tool call path
        if req.selected_mcp_servers:
            try:
                from ..services.mcp_skill_docs import ensure_mcp_skill_docs
                from ..services.mcp_chat_tools import maybe_run_selected_mcp

                ensure_mcp_skill_docs(
                    server_ids=list(req.selected_mcp_servers or []),
                    settings=settings,
                    probe=True,
                )
                mcp_out = maybe_run_selected_mcp(
                    question,
                    list(req.selected_mcp_servers or []),
                    session_id=req.chat_session_id,
                    settings=settings,
                    owner_user_id=caller_id,
                )
                mcp_tool_results = mcp_out.get("results")
                mcp_permission_required = mcp_out.get("mcp_permission_required")
            except Exception as exc:  # noqa: BLE001
                logger.debug("mcp chat selection skipped: %s", exc)

        sourced_claims, sources_audit, _verified = _claims_and_audit(
            question,
            answer,
            citations,
            structured=structured,
            settings=settings,
        )
        # P2 运行时门：数值检查 → 冲突透出 → 拒答硬门（决策 A：同步路径）。
        # QA-05：paperqa 答案两路统一跳过数值门（is_paperqa=True）。
        answer, sourced_claims, _abstained, gate_notices = _apply_answer_gates(
            question,
            answer,
            citations,
            sourced_claims,
            _verified,
            settings,
            is_paperqa=is_paperqa_answer,
            structured=structured,
        )
        # QA-01：reviewer 状态（warning/failure/跳过/异常）进 notices，用户可见。
        # QA-06：citation_date guard 收尾（提示级）——答案脚注里的未来年份。
        notices = (
            list(retrieval_notices)
            + list(gate_notices or [])
            + _reviewer_notices(evidence_reviewer)
            + _citation_date_notices(answer)
        )
        # 联网批 1：meta 回填 cited_count + data_sources/notices 明示。
        _web_fields = _web_done_fields(web_meta, citations, data_sources)
        web_meta = _web_fields["web_search"]
        data_sources = _web_fields["data_sources"]
        notices = notices + _web_fields["web_notices"]
        try:
            from ..services.scholar_helpers import build_evidence_provenance

            evidence_provenance = build_evidence_provenance(
                doi_results=doi_results,
                sourced_claims=sourced_claims,
                enabled=settings.evidence_provenance_enabled,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("evidence_provenance skipped: %s", exc)
        _mark("claims")
        logger.info("chat 耗时分解: %s", " | ".join(_marks))

        # W2-8 (P1-12): turn-stop 自动审计；evidence 路径已内联 review 的 turn 跳过。
        if evidence_reviewer is None:
            _fire_auto_review(
                question=question,
                answer=answer,
                citations=citations,
                settings=settings,
                session_id=req.chat_session_id,
                project_id=req.project_id,
            )

        # 联网搜索批 0 度量（默认关；只记录不改变回答）。
        from ..services.chat_measurement import record_chat_turn

        record_chat_turn(
            settings,
            question=question,
            path="sync",
            sources_audit=sources_audit,
            reviewer=evidence_reviewer,
            data_sources=data_sources,
            citation_count=len(citations),
        )

        return ChatResponse(
            answer=answer,
            citations=[sanitize_evidence(c) for c in citations],
            rag_backend=active_rag_backend(),
            kb_chunks_used=kb_used,
            entity_resolution=entity_resolution,
            kg_retrieval_stats=kg_stats,
            structured=structured,
            clarification=clarification,
            rewritten_query=rewritten_query,
            sourced_claims=sourced_claims,
            sources_audit=sources_audit,
            mode=req.mode,
            doi_results=doi_results,
            citation_expand=citation_expand,
            evidence_provenance=evidence_provenance,
            evidence_reviewer=evidence_reviewer,
            reviewer_fix=reviewer_fix,
            citation_binding=citation_binding,
            mcp_permission_required=mcp_permission_required,
            mcp_tool_results=mcp_tool_results,
            data_sources=data_sources,
            notices=notices or None,
            web_search=web_meta,
        )
    except HTTPException:
        raise
    except Exception as exc:
        _mark("FAILED")
        logger.info("chat 耗时分解(失败): %s | %s", " | ".join(_marks), str(exc)[:200])
        logger.exception("chat failed")
        raise



# ── SSE 流式问答(2026-09-04)─────────────────────────────────────────────
# 事件协议(data: JSON 一行一个):
#   {"type":"phase","phase":"retrieval|answering|claims"}
#   {"type":"meta","kb_used":N,"rewritten_query":...}
#   {"type":"token","delta":"..."}                    # 主回答增量
#   {"type":"done", 完整 ChatResponse 字段}            # 收尾(含 citations/claims)
#   {"type":"error","message":"..."}
# 旧 /api/chat 保留(兼容/测试/结构化完整回退)。


def _stream_answer_plan(req: "ChatRequest", settings):
    """同步准备: 改写/检索/澄清/召回 → (question, prompt, ctx)。

    与 /api/chat 的准备逻辑一致(kb_augment + BM25 召回；精排与同步共用
    recall_and_rerank，默认 CE-only、LLM 精排需显式开关——2026-09-04
    实测 LLM 精排 30-76s/问，收益边际)。
    """
    from ..services import kb_index  # noqa: F401 (warm imports)
    from ..services.chat_context import trim_history
    from ..services.chat_clarify import detect_clarification
    from ..services.llm import _chat_prompt
    from ..services.rag import build_store

    # 化学模式总闸（批 0，fail-closed）：与 run_chat / stream 入口同
    # 解析（幂等），plan["mode"] 与 meta 事件均为实际模式。persona
    # 不在此注入 prompt——工具循环走 system 段、token 流回退在
    # stream_chat_events 注入，避免双份。
    from ..services.chat_chem_tools import effective_chat_mode

    req.mode = effective_chat_mode(req.mode, settings)
    question = (req.question or "").strip()
    history = trim_history(req.history)

    # 批 2：web 预搜已算好 retrieval_query 时直接复用，保证搜索与
    # KB 检索同查询；否则现算（与预搜共用 helper，口径一致）。
    _prefetch = getattr(req, "_web_prefetch", None)
    if _prefetch is not None:
        retrieval_query = _prefetch["retrieval_query"]
        rewritten_query = _prefetch["rewritten_query"]
    else:
        retrieval_query, rewritten_query = _plan_retrieval_query(
            req, settings, history
        )

    sources = [sanitize_evidence(ev) for ev in req.sources]
    sources, req._deep_notices = _with_deep_evidence(req, retrieval_query, sources)
    sources, kb_used, entity_resolution, kg_stats = _augment_with_kb(
        retrieval_query,
        sources,
        project_id=req.project_id,
        include_entity_resolution=req.include_entity_resolution,
    )
    sources, _ref_added = _apply_ref_docs(
        retrieval_query, sources, getattr(req, "ref_doc_ids", None), k=getattr(settings, "kb_chat_top_k", 20)
    )
    kb_used += _ref_added
    try:
        from ..services.connectors_builtin import gather_connector_evidence

        extra = gather_connector_evidence(
            retrieval_query,
            list(req.selected_connectors or []),
            settings=settings,
        )
        if extra:
            sources = sources + [sanitize_evidence(e) for e in extra]
    except Exception as exc:  # noqa: BLE001
        logger.debug("stream connector enrich skipped: %s", exc)
    # 联网：与同步同位置合并（批 2 流式为 plan 前预搜、此处合并），
    # web 证据随 sources 进 BM25/rerank，
    # [^n] 同序不变量（Fix B-Q1）天然保持。
    sources, web_meta = _maybe_augment_with_web(
        req, settings, retrieval_query, sources
    )

    clarification = detect_clarification(
        question, history, req.clarified_entities, settings=settings
    )

    # BM25 召回(与 answer_question 同款)。
    store = build_store()
    store.ingest(sources)
    candidates_n = min(settings.chat_rerank_candidates, max(1, len(sources)))
    recalled = store.query(retrieval_query, k=candidates_n) or sources[:candidates_n]
    # QA-03：与同步共用 recall_and_rerank（单一开关语义：默认 CE-only，
    # LLM 精排需显式开关；候选数截到 cross_encoder_max_candidates）。
    # 开关关时 helper 原样返回 BM25 序；meta 进 plan 供 done.meta 可观测。
    rerank_meta: dict = {
        "applied": False,
        "backend": "none",
        "reason": "not_run",
        "candidates": len(recalled),
        "truncated_to": candidates_n,
        "prefer": "cross_encoder",
    }
    try:
        from ..services.rag import recall_and_rerank

        reranked, rerank_meta = recall_and_rerank(
            retrieval_query, recalled, k=candidates_n, settings=settings
        )
        if rerank_meta.get("applied") and reranked:
            recalled = [r.evidence for r in reranked]
    except Exception as exc:  # noqa: BLE001
        logger.debug("chat rerank skipped: %s", exc)
    relevant = recalled[: settings.chat_rerank_top_k]

    # Up-3: 主路径接入 query 压缩（fail-open；压缩后 prompt 与 plan["relevant"]
    # 同序，Fix-1 的 [^n] 对齐不受影响）。
    if query_compress_enabled(settings) and relevant:
        try:
            budget = query_compress_token_budget(settings)
            relevant = compress_evidence(question, relevant, token_budget=budget)
        except Exception as exc:  # noqa: BLE001 - fail-open
            logger.debug("stream query compression skipped: %s", exc)

    # v21-fix: 过滤空 snippet（与 answer_question 的 v19-1 同构），
    # 否则 prompt 的 [^n] 与返回的 relevant 错位。
    relevant = [e for e in relevant if (e.snippet or "").strip()]
    prompt = _chat_prompt(
        question, relevant, req.domain, history=history, structure=req.structure
    )
    # C-3 — unified hybrid routing (same hook as /api/chat): one decision
    # drives the SQL half and the literature half. Fail-open, never blocks
    # the stream.
    hybrid_out: dict = {}
    try:
        from ..services.text2sql import hybrid_answer

        hybrid_out = hybrid_answer(
            retrieval_query,
            settings=settings,
            project_id=req.project_id,
            owner_id=getattr(req, "_owner_id", None),
            evidence=sources,
            include_evidence_text=False,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("stream hybrid_answer hook skipped: %s", exc)
    fused_block = hybrid_out.get("fused_context") or ""
    if fused_block:
        prompt = f"{fused_block}\n\n{prompt}"
    data_sources = _answer_data_sources(hybrid_out, sources)
    try:
        from ..services.evidence_synthesis import enrich_chat_prompt

        if settings.chat_skills_runtime_enabled:
            prompt = enrich_chat_prompt(
                prompt,
                mode=req.mode,
                skill_ids=list(req.selected_skills or []),
                mcp_server_ids=list(req.selected_mcp_servers or []),
                settings=settings,
                project_id=req.project_id,
            )
    except Exception as exc:  # noqa: BLE001
        logger.debug("evidence prompt enrich skipped: %s", exc)
    return {
        "question": question,
        "prompt": prompt,
        "sources": sources,
        # Fix B-Q1: prompt 用 BM25 重排后的 relevant 建 [^n] 序号，
        # stream done 的 citations 必须取同序的 relevant[:8]，
        # 否则 [^n] 与前端引用卡片错位。
        "relevant": relevant,
        "rerank": rerank_meta,
        "kb_used": kb_used,
        "entity_resolution": entity_resolution,
        "kg_stats": kg_stats,
        "clarification": clarification,
        "rewritten_query": rewritten_query,
        "mode": req.mode,
        "selected_skills": list(req.selected_skills or []),
        "selected_mcp_servers": list(req.selected_mcp_servers or []),
        "data_sources": data_sources,
        "web_search": web_meta,
    }



def _sse_default(o):
    """json fallback: pydantic models become JSON objects, not their repr().

    ``default=str`` turned every ``Evidence`` / ``SourcedClaim`` / structured
    answer in a ``done`` event into a ``"source='x' identifier=..."`` string,
    so the client received unusable citation cards.
    """
    dump = getattr(o, "model_dump", None)
    if callable(dump):
        return dump(mode="json")
    return str(o)



def _sse(obj: dict) -> str:
    import json

    return f"data: {json.dumps(obj, ensure_ascii=False, default=_sse_default)}\n\n"



def _fire_auto_review(
    *,
    question: str,
    answer: str,
    citations: list,
    settings,
    session_id: str | None,
    project_id: str | None,
) -> None:
    """W2-8 (P1-12): turn-stop 自动审计，后台线程触发，不阻塞响应。

    maybe_auto_review 内部做开关/幂等/防抖/修正轮抑制，这里只负责不阻塞。
    """
    try:
        if not settings.auto_audit_enabled:
            return
        import threading as _th
        import uuid as _uuid

        from ..services.citation_coords import reviewer_view
        from ..services.reviewer_fix_loop import maybe_auto_review

        # v25-fix: 坐标对齐 —— 传完整 citations，在内部做 mapping+remap
        #（与 4 处主调用点同构；之前这里传的是过滤后列表，reviewer 看到的编号错位）。
        _rev_answer, _rev_evidence = reviewer_view(answer, citations)
        kwargs = dict(
            turn_id=_uuid.uuid4().hex,
            question=question,
            answer=_rev_answer,
            citations=_rev_evidence,
            settings=settings,
            session_id=session_id,
            project_id=project_id,
        )
        _th.Thread(target=maybe_auto_review, kwargs=kwargs, daemon=True).start()
    except Exception as exc:  # noqa: BLE001
        logger.debug("auto review skipped: %s", exc)



def _finalize_evidence_fields(
    question: str,
    answer: str,
    citations: list,
    *,
    settings,
    mode: str | None,
    selected_skills: list[str] | None,
    project_id: str | None = None,
    sources: list | None = None,
    domain: str | None = None,
    history: list | None = None,
    structure: dict | None = None,
) -> tuple[str, dict | None, dict | None, dict | None, list | None, list]:
    """DOI annotate + optional reviewer + 1-round fix-loop.

    Returns (answer, doi_results, reviewer, reviewer_fix, citation_expand,
    citations, citation_binding). citations is the possibly re-bound table
    after fix-loop; citation_binding is the 1-1 binder metadata
    (``{"stats", "references"}``) or None when the evidence path was skipped.
    """
    from ..services.evidence_synthesis import evidence_mode_active, postprocess_evidence_answer

    doi_results = None
    citation_expand = None
    reviewer = None
    reviewer_fix = None
    citation_binding = None
    if evidence_mode_active(mode, settings) or selected_skills:
        answer, emeta = postprocess_evidence_answer(answer, settings=settings)
        doi_results = emeta.get("doi_results")
        citation_expand = emeta.get("citation_expand") or None
        # 1-1：postprocess 之后接 bind_citations（fail-closed scrub）。
        answer, citation_binding = _bind_citations(answer, citations)
        # v24-fix: reviewer 坐标对齐 —— 重写答案 [^n] 到过滤后空间。
        _rev_answer, _rev_evidence = _reviewer_view(answer, citations)
        reviewer = _run_evidence_review(
            question,
            _rev_answer,
            _rev_evidence,
            settings,
            source="chat_stream",
            domain=domain,
        )
        if (
            reviewer
            and not _reviewer_failed(reviewer)
            and (reviewer.get("status") or "pass") != "pass"
        ):
            try:
                from ..services.reviewer_fix_loop import run_fix_loop

                def _repair(_q: str, auditor: str):
                    # P0-4: 返回 (answer, citations)，供 fix-loop 重绑引用。
                    repaired, cited = answer_question(
                        f"{question}\n\n{auditor}\n\n请输出修订后的完整回答：",
                        list(sources or citations),
                        domain=domain,
                        history=history,
                        structure=structure,
                    )
                    return _ensure_answer(repaired), cited

                answer, reviewer_fix = run_fix_loop(
                    question=question,
                    answer=answer,
                    # P0-4: 传完整 citations（答案 [^n] 与之对齐）；loop 内
                    # 部 review 时自行过滤 Wiki，重绑在完整空间做。
                    citations=citations,
                    review=reviewer,
                    settings=settings,
                    repair_fn=_repair,
                    max_rounds=1,  # stream: at most 1 round
                    project_id=project_id,
                )
                if reviewer_fix and reviewer_fix.get("findings"):
                    reviewer = reviewer_fix["findings"]
                # v13-1: 空列表也是合法重绑结果，用 is not None。
                if reviewer_fix and reviewer_fix.get("citations") is not None:
                    citations = reviewer_fix["citations"]
                # 1-1：repair 重生成的答案可能带新的越界 [^n]；review 已结束，
                # 最终答案再 scrub 一次，stats 以最终答案为准。
                if reviewer_fix is not None:
                    answer, _rebound = _bind_citations(answer, citations)
                    if _rebound is not None:
                        citation_binding = _rebound
            except Exception as exc:  # noqa: BLE001
                logger.debug("stream fix-loop skipped: %s", exc)
        # QA-01：warning-only 写影子 ReviewRun（不进 fix-loop）；run_id 挂到 reviewer 上。
        if (
            reviewer
            and isinstance(reviewer, dict)
            and not _reviewer_failed(reviewer)
            and (reviewer.get("status") or "pass") != "pass"
            and (reviewer_fix is None or not reviewer_fix.get("run_id"))
        ):
            try:
                from ..services.reviewer_fix_loop import write_shadow_review_run

                _shadow = write_shadow_review_run(
                    question=question,
                    answer=answer,
                    review=reviewer,
                    settings=settings,
                    project_id=project_id,
                )
                if _shadow is not None:
                    reviewer = {**reviewer, "review_run_id": _shadow["run_id"]}
            except Exception as exc:  # noqa: BLE001
                logger.debug("stream shadow review run skipped: %s", exc)
    return answer, doi_results, reviewer, reviewer_fix, citation_expand, citations, citation_binding

def _stream_done_payload(
    *,
    answer,
    citations,
    kb_used,
    plan,
    req,
    claims=None,
    sources_audit=None,
    gate_notices=None,
    doi_results=None,
    citation_expand=None,
    evidence_provenance=None,
    reviewer=None,
    reviewer_fix=None,
    citation_binding=None,
    tools_used=None,
) -> dict:
    """QA-02：三条流式收尾（化学工具失败 / 化学工具成功 / 主 token 流）
    共用的 done 负载构造器，防再次漂移。

    字段与主 token 流对齐：doi_results / citation_expand /
    evidence_provenance / evidence_reviewer / reviewer_fix /
    citation_binding / mode + 退化 notices + 门 notices + reviewer notices。
    tools_used 仅化学工具路径传（主 token 流不含该键）。
    """
    _web_fields = _web_done_fields(
        plan.get("web_search"), citations, plan.get("data_sources")
    )
    # 化学模式总闸（批 0）：入口已解析 req.mode，此处再解析一次防
    # 直调本构造器时回显未生效的 chem（幂等，chat/evidence 不变）。
    from ..config import get_settings as _get_settings
    from ..services.chat_chem_tools import effective_chat_mode

    _effective_mode = effective_chat_mode(req.mode, _get_settings())
    payload: dict = {
        "type": "done",
        "answer": answer,
        "citations": citations,
        "rag_backend": active_rag_backend(),
        "kb_chunks_used": kb_used,
        "data_sources": _web_fields["data_sources"],
        "entity_resolution": plan["entity_resolution"],
        "kg_retrieval_stats": plan["kg_stats"],
        "clarification": plan["clarification"],
        "rewritten_query": plan["rewritten_query"],
        "sourced_claims": claims,
        "sources_audit": sources_audit,
        "mode": _effective_mode,
        "doi_results": doi_results,
        "citation_expand": citation_expand,
        "evidence_provenance": evidence_provenance,
        "evidence_reviewer": reviewer,
        "reviewer_fix": reviewer_fix,
        "citation_binding": citation_binding,
        # B-1: BM25-only 退化提示位 + P2 门 notices + v16 P3-11 reviewer fail-open。
        # QA-06：citation_date guard 收尾（提示级）——答案脚注里的未来年份。
        # QA-10：扫描截断提示由 _retrieval_degradation_notices 内含。
        "notices": (
            list(_retrieval_degradation_notices(kb_used, req) or [])
            + list(gate_notices or [])
            + _reviewer_notices(reviewer)
            + _citation_date_notices(answer)
            + _web_fields["web_notices"]
        ) or None,
        "web_search": _web_fields["web_search"],
    }
    if tools_used is not None:
        payload["tools_used"] = tools_used
    # 联网搜索批 0 度量（默认关；三条流式收尾共用此构造器，一处埋点全覆盖）。
    from ..config import get_settings
    from ..services.chat_measurement import record_chat_turn

    record_chat_turn(
        get_settings(),
        # 防御：度量 fail-open 须含实参求值——req 缺 question 字段
        # （如测试 SimpleNamespace）不得打断 done 负载构造。
        question=getattr(req, "question", None) or plan.get("question") or "",
        path="stream",
        sources_audit=sources_audit,
        reviewer=reviewer,
        data_sources=_web_fields["data_sources"],
        citation_count=len(citations or []),
    )
    return payload


def stream_chat_events(req: "ChatRequest", request: Request = None):
    # Stage 4 / SR-021: extracted from the route. Returns the event
    # generator; the route wrapper owns the StreamingResponse. ``request``
    # is used only for is_disconnected checks.
    """SSE 流式问答: 检索阶段提示 → 主回答逐 token → done(含引用/claims)。

    结构化(StructuredAnswer)请求暂不走 token 流(需整包 JSON 校验),
    完整生成后单发 done; markdown 请求全流式。
    """
    import asyncio
    import threading
    from ..config import get_settings
    from ..services.llm import (
        _openai_compatible_stream,
        effective_setting as _es,
        _resolve_openai_base_url,
    )

    settings = get_settings()
    # 化学模式总闸（批 0，fail-closed）：关时 chem 回落 chat，此后
    # meta/done 的 mode 字段与工具门控均为实际模式。
    from ..services.chat_chem_tools import effective_chat_mode

    req.mode = effective_chat_mode(req.mode, settings)
    provider = _es(settings, "llm_provider")
    api_key = settings.get_active_api_key() or ""

    async def gen():
        import time

        # P2-3: 后端总 deadline（10 分钟）—— 缓慢但持续的流不会无限占线程
        _deadline = time.monotonic() + 600
        # 批 2 实时 step：请求开关 + 总闸双开才有 web_search phase。
        _web_on = bool(
            getattr(req, "web_search", False)
            and getattr(settings, "chat_web_search_enabled", False)
        )
        if not api_key:
            # Running without a key is a supported mode (QUICKSTART: "with no key, everything still runs via the
            # offline rule engine") and POST /api/chat answers it with an excerpt of the loaded sources. The UI only
            # ever streams, so refusing here made that path unreachable from it. Same pipeline, one `done` event.
            # 无 key 路径不拆预搜（run_chat 内同位置搜索），只报 phase/step。
            yield _sse(
                {"type": "phase", "phase": "web_search" if _web_on else "retrieval"}
            )
            try:
                resp = await asyncio.to_thread(run_chat, req, None)
            except HTTPException as exc:
                yield _sse({"type": "error", "message": str(exc.detail)})
                return
            payload = resp.model_dump(mode="json")
            payload["notices"] = [
                {
                    "code": "llm_offline",
                    "message": "未配置 LLM API Key：以下是已加载资料的摘录，不是模型生成的回答。",
                },
                *(payload.get("notices") or []),
            ]
            if _web_on:
                yield _sse(_web_step_event(payload.get("web_search")))
            yield _sse({"type": "phase", "phase": "answering"})
            yield _sse({"type": "token", "delta": payload["answer"]})
            yield _sse({"type": "done", **payload})
            return

        try:
            if _web_on:
                # 批 2：web 搜索拆为 plan 前独立步骤，用户实时看到
                # 「联网搜索中 → 完成 · n 条」；合并仍在 plan 原位置。
                yield _sse({"type": "phase", "phase": "web_search"})
                await asyncio.to_thread(_prefetch_web_for_stream, req, settings)
                yield _sse(
                    _web_step_event(
                        (getattr(req, "_web_prefetch", None) or {}).get("meta")
                    )
                )
            yield _sse({"type": "phase", "phase": "retrieval"})
            plan = await asyncio.to_thread(_stream_answer_plan, req, settings)
            question = plan["question"]
            prompt = plan["prompt"]
            sources = plan["sources"]
            kb_used = plan["kb_used"]

            yield _sse(
                {
                    "type": "meta",
                    "kb_used": kb_used,
                    "rewritten_query": plan["rewritten_query"],
                    "source_count": len(sources),
                    "mode": plan.get("mode") or req.mode,
                    # QA-03：精排 applied/backend 可观测。
                    "rerank": plan.get("rerank"),
                    # 联网：搜索 meta 回显（实时 step 已在 plan 前发出）。
                    "web_search": plan.get("web_search"),
                }
            )

            # P3-2: opt-in VLM chart fallback. Chart questions are answered from
            # stored page thumbnails instead of the pure-text path. Default off
            # (vlm_fallback_enabled=False) = zero overhead: the check below
            # short-circuits before any vision call. Fail-open — no thumbnails,
            # no vision backend, or any error falls through to the normal
            # token stream below.
            chart_hit = False
            try:
                from ..services.page_thumbnails import (
                    answer_chart_question,
                    is_chart_question,
                )

                if settings.vlm_fallback_enabled and is_chart_question(question):
                    _chart_source_id = (
                        sources[0].identifier if sources else None
                    )
                    if _chart_source_id:
                        _chart = await asyncio.to_thread(
                            answer_chart_question, question, _chart_source_id, None
                        )
                        if _chart is not None and _chart.answer:
                            chart_hit = True
                            _chart_web = _web_done_fields(
                                plan.get("web_search"), [], plan.get("data_sources")
                            )
                            yield _sse({"type": "phase", "phase": "chart_vlm"})
                            yield _sse({"type": "token", "delta": _chart.answer})
                            yield _sse(
                                {
                                    "type": "done",
                                    "answer": _chart.answer,
                                    # P2-3: chart 路径显式 notices 字段（前端防御性处理）
                                    "citations": [],
                                    "chart_vlm": {
                                        "pages_used": _chart.pages_used,
                                        "image_tokens": _chart.image_tokens,
                                        "model": _chart.model,
                                    },
                                    "kb_chunks_used": kb_used,
                                    "data_sources": _chart_web["data_sources"],
                                    "web_search": _chart_web["web_search"],
                                    "mode": req.mode,
                                    "notices": _chart_web["web_notices"] or None,
                                    "clarification": plan["clarification"],
                                }
                            )
            except Exception as exc:  # noqa: BLE001
                logger.debug("chat/stream chart vlm hook skipped: %s", exc)
            if chart_hit:
                return
        except Exception as exc:
            logger.warning("chat/stream 准备失败: %s", exc)
            # P1-h: 错误消息泛化 —— 内部细节只记日志，不发前端
            yield _sse({"type": "error", "code": "retrieval_failed", "message": "检索失败，请重试"})
            return

        # Evidence mode: try PaperQA async before token stream.
        try:
            from ..services.evidence_synthesis import (
                evidence_mode_active,
                try_paperqa_answer_async,
            )

            if evidence_mode_active(req.mode, settings):
                pq = await try_paperqa_answer_async(question, sources)
                if pq:
                    answer, citations = pq
                    answer = _ensure_answer(answer)
                    yield _sse({"type": "phase", "phase": "answering"})
                    yield _sse({"type": "token", "delta": answer})
                    yield _sse({"type": "phase", "phase": "claims"})
                    # Crossref + LLM reviewer + repair loop: seconds of blocking
                    # I/O — never on the event loop.
                    # v13-1: 取回重绑后的 citations，后续 claims/gates/done 用新表。
                    answer, doi_results, reviewer, reviewer_fix, citation_expand, citations, citation_binding = (
                        await asyncio.to_thread(
                            _finalize_evidence_fields,
                            question,
                            answer,
                            citations,
                            settings=settings,
                            mode=req.mode,
                            selected_skills=list(req.selected_skills or []),
                            project_id=req.project_id,
                            sources=list(sources),
                            domain=req.domain,
                            history=list(req.history or []),
                            structure=req.structure,
                        )
                    )
                    claims, sources_audit = None, None
                    gate_notices = []
                    try:
                        claims, sources_audit, _verified = await asyncio.to_thread(
                            _claims_and_audit,
                            question,
                            answer,
                            citations,
                            settings=settings,
                        )
                        # P2 运行时门（paperqa 整包路径，决策 A）。
                        answer, claims, _abstained, gate_notices = _apply_answer_gates(
                            question,
                            answer,
                            citations,
                            claims,
                            _verified,
                            settings,
                            is_paperqa=True,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("chat/stream paperqa claims: %s", exc)
                    evidence_provenance = None
                    try:
                        from ..services.scholar_helpers import build_evidence_provenance

                        evidence_provenance = build_evidence_provenance(
                            doi_results=doi_results,
                            sourced_claims=claims,
                            enabled=settings.evidence_provenance_enabled,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    _pq_web = _web_done_fields(
                        plan.get("web_search"), citations, plan.get("data_sources")
                    )
                    yield _sse(
                        {
                            "type": "done",
                            "answer": answer,
                            "citations": [sanitize_evidence(c) for c in citations],
                            "rag_backend": "paperqa",
                            "kb_chunks_used": kb_used,
                            "data_sources": _pq_web["data_sources"],
                            "web_search": _pq_web["web_search"],
                            "entity_resolution": plan["entity_resolution"],
                            "kg_retrieval_stats": plan["kg_stats"],
                            "clarification": plan["clarification"],
                            "rewritten_query": plan["rewritten_query"],
                            "sourced_claims": claims,
                            "sources_audit": sources_audit,
                            "mode": req.mode,
                            "doi_results": doi_results,
                            "citation_expand": citation_expand,
                            "evidence_provenance": evidence_provenance,
                            "evidence_reviewer": reviewer,
                            "reviewer_fix": reviewer_fix,
                            "citation_binding": citation_binding,
                            # P1-j: 补 degradation notices（与其他路径对齐）
                            # QA-06：citation_date guard 收尾（提示级）。
                            "notices": list(_retrieval_degradation_notices(kb_used, req) or [])
                            + list(gate_notices or [])
                            + _reviewer_notices(reviewer)
                            + _citation_date_notices(answer)
                            + _pq_web["web_notices"] or None,
                        }
                    )
                    return
        except Exception as exc:  # noqa: BLE001
            logger.debug("paperqa stream path skipped: %s", exc)

        # 结构化请求 → 整包答案(非 token 流)。
        try:
            if req.response_format == "structured" and settings.chat_structured_enabled:
                from ..services.chat_structured import generate_structured_answer

                _chem_persona = None
                if req.mode == "chem":
                    from ..services.chat_chem_tools import chem_mode_system_block

                    _chem_persona = chem_mode_system_block()
                structured, struct_err, eff_sources = await asyncio.to_thread(
                    generate_structured_answer,
                    question,
                    plan["sources"],
                    history=req.history,
                    domain=req.domain,
                    settings=settings,
                    prompt_prefix=_chem_persona,
                )
                if structured is None:
                    # Falls through to the markdown stream below (the sync endpoint does the same).
                    logger.warning("structured stream fallback: %s", struct_err)
                answer = ""
                citations: list = []
                gate_notices: list = []
                if structured is not None:
                    structured = apply_assumption_to_structured(
                        structured, plan["clarification"]
                    )
                    assert structured is not None
                    answer = _ensure_answer(structured.summary)
                    # P1-11: citations 取压缩后列表，与 LLM 所见 [n] 同序。
                    citations = eff_sources[: min(8, len(eff_sources))]
                    # P1-4: 整包 structured 同样走 claims/gates —— 与同步路径同口径，
                    # 否则数值门/冲突节弃权等全部静默缺席。
                    _claims: list = []
                    _audit: dict = {}
                    try:
                        _claims, _audit, _verified = await asyncio.to_thread(
                            _claims_and_audit,
                            question,
                            answer,
                            citations,
                            structured=structured,
                            settings=settings,
                        )
                        answer, _claims, _abstained, gate_notices = _apply_answer_gates(
                            question,
                            answer,
                            citations,
                            _claims,
                            _verified,
                            settings,
                            structured=structured,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("chat/stream structured claims: %s", exc)
                    # 风险5 复核补齐：同步 structured 路径会跑 evidence_reviewer
                    #（use_evidence/skills/MCP 门控），stream 整包路径此前完全缺席。
                    # 只跑 review 不跑 fix-loop —— fix-loop 的 repair 重生成 markdown
                    # 会破坏 structured 对象契约；fail-open。
                    evidence_reviewer = None
                    try:
                        from ..services.evidence_synthesis import evidence_mode_active

                        if (
                            evidence_mode_active(req.mode, settings)
                            or req.selected_skills
                            or req.selected_mcp_servers
                        ):
                            # v24-fix: reviewer 坐标对齐 —— 重写答案 [^n] 到过滤后空间。
                            _rev_answer, _rev_evidence = _reviewer_view(answer, citations)
                            evidence_reviewer = await asyncio.to_thread(
                                _run_evidence_review,
                                question,
                                _rev_answer,
                                _rev_evidence,
                                settings,
                                "chat_structured",
                                req.domain,
                            )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("chat/stream structured reviewer: %s", exc)
                        evidence_reviewer = None
                    # v16 P2-1: structured 路径补 fix-loop（仅修 summary 文本，
                    # 不重生成 structured 对象 —— 保持对象契约）。
                    reviewer_fix = None
                    _answer_before = answer  # v23-fix: 初始化，避免 try 提前异常导致 NameError
                    if (
                        evidence_reviewer
                        and not _reviewer_failed(evidence_reviewer)
                        and (evidence_reviewer.get("status") or "pass") != "pass"
                    ):
                        try:
                            from ..services.reviewer_fix_loop import run_fix_loop

                            def _repair_summary(q: str, hint: str):
                                # 用 answer_question 重生成 summary 文本；
                                # v18-8: 返回 (repaired, cited) 元组，与同步路径
                                # _repair 一致，否则 fix-loop 拿不到重排后的
                                # citations，导致 [^n] 错位。
                                from ..services.llm import answer_question

                                repaired, cited = answer_question(
                                    f"{question}\n\n{hint}\n\n请输出修订后的摘要：",
                                    citations,
                                    domain=req.domain,
                                    history=req.history,
                                )
                                return _ensure_answer(repaired), cited

                            answer, reviewer_fix = await asyncio.to_thread(
                                run_fix_loop,
                                question=question,
                                answer=answer,
                                citations=citations,
                                review=evidence_reviewer,
                                settings=settings,
                                repair_fn=_repair_summary,
                                max_rounds=1,
                                project_id=req.project_id,
                            )
                            # 同步 structured，保持对象契约一致。
                            # v17-3: 同时重绑 citations —— reviewer_fix 可能重排了引用，
                            # 只同步 summary 会导致答案与引用表脱钩（v11 P0-4 变体）。
                            # v18-2: 同步补全（同同步路径）——清空过期文本字段。
                            if structured is not None and reviewer_fix:
                                try:
                                    import re as _re2

                                    _hints2 = []
                                    for _h2 in structured.formulation_hints or []:
                                        _ref2 = _h2.evidence_ref or ""
                                        if _re2.fullmatch(r"\[\d+\]", _ref2.strip()):
                                            _h2 = _h2.model_copy(update={"evidence_ref": ""})
                                        _hints2.append(_h2)
                                    structured = structured.model_copy(
                                        update={
                                            "summary": answer,
                                            "key_findings": [],
                                            "data_conflicts": [],
                                            "uncertainty_notes": [],
                                            "assumptions": [],
                                            "formulation_hints": _hints2,
                                        }
                                    )
                                    if reviewer_fix.get("citations") is not None:
                                        citations = reviewer_fix["citations"]
                                except Exception:  # noqa: BLE001
                                    pass
                        except Exception as exc:  # noqa: BLE001 - fail-open
                            logger.warning("chat/stream structured fix-loop: %s", exc)
                    # QA-01：warning-only 写影子 ReviewRun（不进 fix-loop）。
                    if (
                        evidence_reviewer
                        and isinstance(evidence_reviewer, dict)
                        and not _reviewer_failed(evidence_reviewer)
                        and (evidence_reviewer.get("status") or "pass") != "pass"
                        and (reviewer_fix is None or not reviewer_fix.get("run_id"))
                    ):
                        try:
                            from ..services.reviewer_fix_loop import write_shadow_review_run

                            _shadow = write_shadow_review_run(
                                question=question,
                                answer=answer,
                                review=evidence_reviewer,
                                settings=settings,
                                project_id=req.project_id,
                            )
                            if _shadow is not None:
                                evidence_reviewer = {
                                    **evidence_reviewer,
                                    "review_run_id": _shadow["run_id"],
                                }
                        except Exception as exc:  # noqa: BLE001
                            logger.debug("stream structured shadow run skipped: %s", exc)
                    _degr_notices = _retrieval_degradation_notices(kb_used, req) or []
                    # v21-fix: fix-loop 可能修改答案，重算 claims/audit（与同步路径对齐）。
                    # v22-fix: 用答案文本比较触发（"repaired" 键不存在，v21-5 死代码）。
                    if reviewer_fix and answer != _answer_before:
                        try:
                            _claims, _audit, _verified = await asyncio.to_thread(
                                _claims_and_audit,
                                question,
                                answer,
                                citations,
                                structured=structured,
                            )
                        except Exception:  # noqa: BLE001
                            pass
                    _struct_web = _web_done_fields(
                        plan.get("web_search"), citations, plan.get("data_sources")
                    )
                    yield _sse(
                        {
                            "type": "done",
                            "answer": answer,
                            "citations": [sanitize_evidence(c) for c in citations],
                            "rag_backend": active_rag_backend(),
                            "kb_chunks_used": kb_used,
                            "data_sources": _struct_web["data_sources"],
                            "web_search": _struct_web["web_search"],
                            "mode": req.mode,
                            "structured": structured,
                            "clarification": plan["clarification"],
                            "rewritten_query": plan["rewritten_query"],
                            # 风险5：reviewer 结果透出（与 paperqa 整包路径同字段）。
                            "evidence_reviewer": evidence_reviewer,
                            # v16 P2-1: fix-loop 结果透出。
                            "reviewer_fix": reviewer_fix,
                            # v7 问答-4: claims/audit 进 SSE（与 paperqa 整包路径同字段），
                            # 否则前端无法展示。
                            "sourced_claims": _claims,
                            "sources_audit": _audit,
                            # B-1: BM25-only 退化提示位 + P1-4 门 notices 合并。
                            # v16 P3-11: reviewer fail-open 提示位。
                            # QA-06：citation_date guard 收尾（提示级）。
                            "notices": list(_degr_notices) + list(gate_notices or []) + _reviewer_notices(evidence_reviewer) + _citation_date_notices(answer) + _struct_web["web_notices"] or None,
                        }
                    )
                    return

            # markdown 主回答 — 可选 chem tool loop，否则 token 流。
            from ..services.chat_chem_tools import (
                build_chat_messages,
                build_tool_context,
                openai_tool_schemas,
                run_tool_loop_events,
                should_enable_tools,
                should_offer_chem_tools,
            )

            # 化学模式工具子集门控（批 0）：总闸关与现状一致；总闸开
            # 时普通 chat 不再常驻化学工具 schema，chem 用化学子集。
            use_tools = should_enable_tools(
                provider, settings
            ) and should_offer_chem_tools(req.mode, settings)
            ctx = build_tool_context(
                structure=req.structure,
                attachment_source_ids=list(req.attachment_source_ids or []),
                settings=settings,
            )
            tools_used: list[str] = []

            if use_tools and openai_tool_schemas(ctx):
                yield _sse({"type": "phase", "phase": "tools"})
                loop = asyncio.get_running_loop()
                queue: asyncio.Queue = asyncio.Queue(maxsize=256)
                result_holder: dict = {}

                def tools_worker() -> None:
                    try:
                        base_url = _resolve_openai_base_url(
                            provider, _es(settings, "llm_base_url")
                        )
                        messages = build_chat_messages(
                            prompt=prompt, ctx=ctx, mode=req.mode
                        )
                        answer_acc = ""
                        used: list[str] = []
                        for ev in run_tool_loop_events(
                            messages=messages,
                            ctx=ctx,
                            api_key=api_key,
                            model=_es(settings, "llm_model"),
                            base_url=base_url,
                            max_tokens=2048,
                            settings=settings,
                        ):
                            if ev["type"] == "token":
                                answer_acc += ev.get("delta") or ""
                            if ev["type"] == "loop_done":
                                answer_acc = ev.get("answer") or answer_acc
                                used = list(ev.get("tools_used") or [])
                            try:
                                loop.call_soon_threadsafe(queue.put_nowait, ("ev", ev))
                            except RuntimeError:
                                return
                        result_holder["text"] = answer_acc
                        result_holder["tools_used"] = used
                    except Exception as exc:  # noqa: BLE001
                        result_holder["error"] = str(exc)[:300]
                    finally:
                        try:
                            loop.call_soon_threadsafe(queue.put_nowait, ("end", None))
                        except RuntimeError:
                            pass

                t = threading.Thread(target=tools_worker, daemon=True)
                t.start()
                parts: list[str] = []
                try:
                    while True:
                        # P0-2: 客户端断开检测 —— 用户关页面后不再空转烧 token
                        # P2-3: 总 deadline 检查
                        if request is not None and await request.is_disconnected():
                            logger.info("chat_stream: client disconnected, aborting chem-tools loop")
                            break
                        if time.monotonic() > _deadline:
                            yield _sse({"type": "error", "code": "deadline_exceeded", "message": "回答超时，请重试"})
                            break
                        kind, payload = await asyncio.wait_for(queue.get(), timeout=240)
                        if kind == "ev":
                            ev = payload
                            if ev["type"] in ("phase", "tool_start", "tool_result"):
                                yield _sse(ev)
                            elif ev["type"] == "token":
                                parts.append(ev.get("delta") or "")
                                yield _sse({"type": "token", "delta": ev.get("delta") or ""})
                            elif ev["type"] == "loop_done":
                                tools_used = list(ev.get("tools_used") or [])
                        else:
                            break
                except asyncio.TimeoutError:
                    yield _sse(
                        {
                            "type": "error",
                            "message": "回答超时(含化学工具), 请重试",
                        }
                    )
                    return
                finally:
                    t.join(timeout=0.2)

                if "error" in result_holder:
                    logger.warning(
                        "chat/stream chem tools failed, fallback direct: %s",
                        result_holder["error"],
                    )
                    # fall through to legacy stream below by not returning —
                    # only if we got no answer yet
                    if not (result_holder.get("text") or "".join(parts).strip()):
                        use_tools = False
                    else:
                        answer = (result_holder.get("text") or "".join(parts)).strip()
                        yield _sse({"type": "phase", "phase": "claims"})
                        cites = [
                            sanitize_evidence(c)
                            for c in plan["relevant"]
                        ]
                        # v16: chem-tools 路径接入 reviewer+fix-loop+DOI（与主 token 流对齐）。
                        answer, doi_results, reviewer, reviewer_fix, citation_expand, cites, citation_binding = (
                            await asyncio.to_thread(
                                _finalize_evidence_fields,
                                question,
                                answer,
                                cites,
                                settings=settings,
                                mode=req.mode,
                                selected_skills=list(req.selected_skills or []),
                                project_id=req.project_id,
                                sources=list(plan["sources"]),
                                domain=req.domain,
                                history=list(req.history or []),
                                structure=req.structure,
                            )
                        )
                        claims, sources_audit = None, None
                        try:
                            claims, sources_audit, _verified = await asyncio.to_thread(
                                _claims_and_audit,
                                question,
                                answer,
                                cites,
                                settings=settings,
                            )
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("chat/stream claims 失败: %s", exc)
                            _verified = None
                        # P2 运行时门（与同步 /chat 对齐）：数值检查 → 冲突透出 → 拒答硬门。
                        # 前端 done 用 ev.answer 替换流式内容，门触发时最终展示门控后答案。
                        answer, claims, _abstained, _gate_notices = _apply_answer_gates(
                            question,
                            answer,
                            cites,
                            claims,
                            _verified,
                            settings,
                        )
                        evidence_provenance = None
                        try:
                            from ..services.scholar_helpers import build_evidence_provenance

                            evidence_provenance = build_evidence_provenance(
                                doi_results=doi_results,
                                sourced_claims=claims,
                                enabled=settings.evidence_provenance_enabled,
                            )
                        except Exception:  # noqa: BLE001
                            pass
                        # QA-02：done 负载走三条收尾共用的构造器（与主 token 流对齐）。
                        yield _sse(
                            _stream_done_payload(
                                answer=answer,
                                citations=cites,
                                kb_used=kb_used,
                                plan=plan,
                                req=req,
                                claims=claims,
                                sources_audit=sources_audit,
                                gate_notices=_gate_notices,
                                doi_results=doi_results,
                                citation_expand=citation_expand,
                                evidence_provenance=evidence_provenance,
                                reviewer=reviewer,
                                reviewer_fix=reviewer_fix,
                                citation_binding=citation_binding,
                                tools_used=tools_used or result_holder.get("tools_used") or [],
                            )
                        )
                        return
                else:
                    answer = (result_holder.get("text") or "".join(parts)).strip()
                    tools_used = result_holder.get("tools_used") or tools_used
                    yield _sse({"type": "phase", "phase": "claims"})
                    cites = [
                        sanitize_evidence(c)
                        for c in plan["relevant"]
                    ]
                    # QA-02：成功分支此前缺收尾——补 _finalize_evidence_fields
                    #（DOI / reviewer / fix-loop / 引用绑定），与失败分支对齐；
                    # 取回重绑后的 citations 再跑 claims/gates。
                    answer, doi_results, reviewer, reviewer_fix, citation_expand, cites, citation_binding = (
                        await asyncio.to_thread(
                            _finalize_evidence_fields,
                            question,
                            answer,
                            cites,
                            settings=settings,
                            mode=req.mode,
                            selected_skills=list(req.selected_skills or []),
                            project_id=req.project_id,
                            sources=list(plan["sources"]),
                            domain=req.domain,
                            history=list(req.history or []),
                            structure=req.structure,
                        )
                    )
                    claims, sources_audit = None, None
                    try:
                        claims, sources_audit, _verified = await asyncio.to_thread(
                            _claims_and_audit,
                            question,
                            answer,
                            cites,
                            settings=settings,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("chat/stream claims 失败: %s", exc)
                        _verified = None
                    # P2 运行时门（与同步 /chat 对齐）：数值检查 → 冲突透出 → 拒答硬门。
                    answer, claims, _abstained, _gate_notices = _apply_answer_gates(
                        question,
                        answer,
                        cites,
                        claims,
                        _verified,
                        settings,
                    )
                    evidence_provenance = None
                    try:
                        from ..services.scholar_helpers import build_evidence_provenance

                        evidence_provenance = build_evidence_provenance(
                            doi_results=doi_results,
                            sourced_claims=claims,
                            enabled=settings.evidence_provenance_enabled,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    yield _sse(
                        _stream_done_payload(
                            answer=answer,
                            citations=cites,
                            kb_used=kb_used,
                            plan=plan,
                            req=req,
                            claims=claims,
                            sources_audit=sources_audit,
                            gate_notices=_gate_notices,
                            doi_results=doi_results,
                            citation_expand=citation_expand,
                            evidence_provenance=evidence_provenance,
                            reviewer=reviewer,
                            reviewer_fix=reviewer_fix,
                            citation_binding=citation_binding,
                            tools_used=tools_used,
                        )
                    )
                    return

            # markdown 主回答 — token 流（无 tools 或 tools 失败回退）。
            if req.mode == "chem":
                # 化学模式 persona（批 0）：未走工具循环（provider 不
                # 支持工具/工具禁用/循环失败回退）时在此注入，工具
                # 循环路径已走 system 段、不会到达这里，无双份。
                from ..services.chat_chem_tools import chem_mode_system_block

                prompt = f"{chem_mode_system_block()}\n\n{prompt}"
            yield _sse({"type": "phase", "phase": "answering"})
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue = asyncio.Queue(maxsize=256)
            result_holder: dict = {}

            def worker() -> None:
                def on_delta(piece: str) -> None:
                    try:
                        loop.call_soon_threadsafe(queue.put_nowait, ("tok", piece))
                    except RuntimeError:
                        pass  # loop 已关(客户端断开)

                try:
                    from ..services.llm import _OPENAI_COMPAT_PROVIDERS, call_llm

                    if (provider or "").strip().lower() not in _OPENAI_COMPAT_PROVIDERS:
                        # anthropic / gemini have no OpenAI-compatible endpoint
                        # (and the default provider is anthropic): streaming
                        # through the OpenAI SDK sent the Anthropic key to
                        # api.openai.com. Use the provider-aware blocking call
                        # and emit the answer as a single delta.
                        text = call_llm(prompt, 2048, disable_thinking=True)
                        if not text:
                            raise RuntimeError("LLM 未返回内容")
                        on_delta(text)
                    else:
                        base_url = _resolve_openai_base_url(
                            provider, _es(settings, "llm_base_url")
                        )
                        text = _openai_compatible_stream(
                            prompt,
                            api_key,
                            _es(settings, "llm_model"),
                            2048,
                            base_url,
                            on_delta=on_delta,
                            disable_thinking=True,
                        )
                    result_holder["text"] = text
                except Exception as exc:  # noqa: BLE001
                    result_holder["error"] = str(exc)[:300]
                finally:
                    try:
                        loop.call_soon_threadsafe(queue.put_nowait, ("end", None))
                    except RuntimeError:
                        pass

            t = threading.Thread(target=worker, daemon=True)
            t.start()

            parts: list[str] = []
            try:
                while True:
                    # P0-2: 客户端断开检测
                    # P2-3: 总 deadline 检查
                    if request is not None and await request.is_disconnected():
                        logger.info("chat_stream: client disconnected, aborting token loop")
                        break
                    if time.monotonic() > _deadline:
                        yield _sse({"type": "error", "code": "deadline_exceeded", "message": "回答超时，请重试"})
                        break
                    kind, payload = await asyncio.wait_for(queue.get(), timeout=120)
                    if kind == "tok":
                        parts.append(payload)
                        # v29 M-17: 拒答门前置 —— 先缓冲不直接 yield，
                        # 门触发时直接发拒答，避免"先出字后闪烁替换"。
                        # （门在 answer 完整后判定，此处仅缓冲）
                    else:
                        break
            except asyncio.TimeoutError:
                yield _sse(
                    {
                        "type": "error",
                        "message": "回答超时(120s 无输出), 请重试",
                    }
                )
                return
            finally:
                t.join(timeout=0.2)

            if "error" in result_holder:
                err = result_holder["error"]
                logger.warning("chat/stream LLM 失败: %s", err)
                # P1-h: 错误消息泛化
                yield _sse({"type": "error", "code": "generation_failed", "message": "生成失败，请重试"})
                return

            answer = "".join(parts).strip()
            if not answer:
                answer = result_holder.get("text") or ""

            citations = [
                sanitize_evidence(c) for c in plan["relevant"]
            ]
            # v13-1: 取回重绑后的 citations，后续 claims/gates/done 用新表。
            answer, doi_results, reviewer, reviewer_fix, citation_expand, citations, citation_binding = (
                await asyncio.to_thread(
                    _finalize_evidence_fields,
                    question,
                    answer,
                    citations,
                    settings=settings,
                    mode=req.mode,
                    selected_skills=list(req.selected_skills or []),
                    project_id=req.project_id,
                    sources=list(plan["sources"]),
                    domain=req.domain,
                    history=list(req.history or []),
                    structure=req.structure,
                )
            )

            # claims 收尾(12s 硬超时 → offline 降级)。
            yield _sse({"type": "phase", "phase": "claims"})
            claims, sources_audit = None, None
            try:
                claims, sources_audit, _verified = await asyncio.to_thread(
                    _claims_and_audit,
                    question,
                    answer,
                    citations,
                    settings=settings,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("chat/stream claims 失败: %s", exc)
                _verified = None
            # P2 运行时门（与同步 /chat 对齐）：数值检查 → 冲突透出 → 拒答硬门。
            # v29 M-17: 门在流式前判定 —— 门通过才 yield tokens，门触发直接发拒答，
            # 不再"先出字后闪烁替换"。
            answer, claims, _abstained, _gate_notices = _apply_answer_gates(
                question,
                answer,
                citations,
                claims,
                _verified,
                settings,
            )

            # 门通过：补发缓冲的 tokens（保持流式体验）；门触发：不发 tokens
            if not _abstained:
                for tok in parts:
                    yield _sse({"type": "token", "delta": tok})

            evidence_provenance = None
            try:
                from ..services.scholar_helpers import build_evidence_provenance

                evidence_provenance = build_evidence_provenance(
                    doi_results=doi_results,
                    sourced_claims=claims,
                    enabled=settings.evidence_provenance_enabled,
                )
            except Exception:  # noqa: BLE001
                pass

            # QA-02：done 负载走三条收尾共用的构造器。
            yield _sse(
                _stream_done_payload(
                    answer=answer,
                    citations=citations,
                    kb_used=kb_used,
                    plan=plan,
                    req=req,
                    claims=claims,
                    sources_audit=sources_audit,
                    gate_notices=_gate_notices,
                    doi_results=doi_results,
                    citation_expand=citation_expand,
                    evidence_provenance=evidence_provenance,
                    reviewer=reviewer,
                    reviewer_fix=reviewer_fix,
                    citation_binding=citation_binding,
                )
            )
            # W2-8 (P1-12): turn-stop 自动审计；evidence 路径已内联 review 的 turn 跳过。
            if reviewer is None:
                _fire_auto_review(
                    question=question,
                    answer=answer,
                    citations=citations,
                    settings=settings,
                    session_id=req.chat_session_id,
                    project_id=req.project_id,
                )
        except Exception as exc:  # noqa: BLE001
            logger.exception("chat/stream failed")
            yield _sse({"type": "error", "message": "问答处理失败"})
            return

    return gen()
