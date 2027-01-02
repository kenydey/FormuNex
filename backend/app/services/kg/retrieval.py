"""KG retrieval fusion kernel — shared by Chat and CRAG."""
from __future__ import annotations

import logging
import re
from collections import defaultdict

from ...config import Settings, get_settings
from ...domain.kg_schemas import (
    EntityResolutionSummary,
    KGRetrieveResponse,
    KGRetrieveStats,
    RetrievalPlan,
)
from ...domain.schemas import Evidence, EvidenceEntityRef
from ..errors import degrade_return
from .entity_resolver import resolve_query
from .prompts import TRADE_PRODUCT_DISCLAIMER

logger = logging.getLogger(__name__)

_IMPLEMENT_RE = re.compile(r"实施例|embodiment|example|formulation", re.IGNORECASE)


def kg_enabled() -> bool:
    return get_settings().kg_enabled


def retrieve(
    query: str,
    *,
    mode: str = "auto",
    project_id: str | None = None,
    scan_limit: int | None = None,
    chunk_cap: int | None = None,
    llm_cap: int | None = None,
    max_sources: int | None = None,
    k_semantic: int | None = None,
    pre_evidence: list[Evidence] | None = None,
    settings: Settings | None = None,
) -> KGRetrieveResponse:
    settings = settings or get_settings()
    if not settings.kg_enabled:
        from ..kb_bilingual import search as bilingual_search

        hits = bilingual_search(
            query, k=k_semantic or settings.kb_chat_top_k, project_id=project_id
        )
        pre = list(pre_evidence or [])
        seen = {e.identifier for e in pre}
        merged = pre + [h for h in hits if h.identifier not in seen]
        return KGRetrieveResponse(
            plan=RetrievalPlan(mode="semantic", entity_ids=[]),
            evidence=merged[: k_semantic or settings.kb_chat_top_k],
            stats=KGRetrieveStats(semantic_hits=len(hits)),
        )

    resolved = resolve_query(query, settings=settings, project_id=project_id)
    plan_mode = mode if mode != "auto" else resolved.mode
    if plan_mode == "auto":
        plan_mode = "semantic"

    scan_limit = scan_limit if scan_limit is not None else settings.kg_enumerative_scan_limit
    chunk_cap = chunk_cap if chunk_cap is not None else settings.kg_enumerative_chunk_cap
    llm_cap = llm_cap if llm_cap is not None else settings.kg_enumerative_llm_cap
    max_sources = max_sources if max_sources is not None else settings.kg_enumerative_max_sources

    plan = RetrievalPlan(
        mode=plan_mode,
        entity_ids=resolved.expanded_entity_ids,
        trade_only=resolved.trade_only,
    )

    mention_evs: list[tuple[float, Evidence, str]] = []
    scan_total = 0
    truncated = False

    if plan_mode in ("enumerative", "hybrid") and resolved.expanded_entity_ids:
        mention_evs, scan_total, truncated = _mention_evidence(
            resolved.expanded_entity_ids,
            project_id=project_id,
            scan_limit=scan_limit,
            chunk_cap=chunk_cap,
            trade_only=resolved.trade_only,
        )

    sem_k = k_semantic or (
        settings.kg_hybrid_semantic_k if plan_mode == "hybrid" else settings.kb_chat_top_k
    )
    from ..kb_bilingual import search as bilingual_search

    semantic = bilingual_search(query, k=sem_k, project_id=project_id)

    # 批 5-1：Wiki 页间链接一跳扩展（wikilink 边与实体边同等对待，同受
    # 1 跳上限；开关默认关）。种子是问句命中的稳定概念页，邻居页以
    # wiki Evidence 进池；实体侧扩展仍在 resolve_query 内（边表空时恒为空）。
    wikilink_evs: list[tuple[float, Evidence, str]] = []
    wikilink_seeds = 0
    if getattr(settings, "wiki_graph_expansion_enabled", False):
        wikilink_evs, wikilink_seeds = _wikilink_expansion(
            query, project_id=project_id
        )

    # QA-04：先按通道归一化再合并（mention / semantic 各自除本轮最大值，
    # 权重默认各 0.5；pre 固定 1.0），同一 chunk 两路只留一份。
    entries: list[tuple[str, float, Evidence, str]] = [
        ("mention", score, ev, cid) for score, ev, cid in mention_evs
    ]
    entries.extend(
        ("semantic", score, ev, cid) for score, ev, cid in wikilink_evs
    )
    for ev in semantic:
        entries.append(
            ("semantic", float(ev.relevance), ev, _chunk_id_from_identifier(ev.identifier))
        )

    if pre_evidence:
        for ev in pre_evidence:
            entries.append(
                ("pre", 1.0, ev, _chunk_id_from_identifier(ev.identifier))
            )

    pool = _normalize_and_merge_pool(entries, settings=settings)

    if plan_mode == "hybrid":
        pool.sort(key=lambda x: x[0], reverse=True)
        enum_part = [p for p in pool if p[0] >= 0.5][: settings.kg_hybrid_enumerative_k]
        sem_part = [p for p in pool if p not in enum_part][: settings.kg_hybrid_semantic_k]
        pool = enum_part + sem_part

    capped, dedupe_count, sent_trunc = _apply_caps(
        pool,
        llm_cap=llm_cap,
        max_sources=max_sources,
        trade_only=resolved.trade_only,
    )

    truncated = truncated or sent_trunc or dedupe_count > chunk_cap

    if settings.kg_chat_entity_refs_on_evidence:
        evidence = [_attach_entity_refs(ev, cid) for ev, cid in capped]
    else:
        evidence = [ev for ev, _ in capped]

    stats = KGRetrieveStats(
        scan_total=scan_total,
        chunks_after_dedupe=dedupe_count,
        chunks_sent_to_llm=len(evidence),
        mention_hits=len(mention_evs),
        semantic_hits=len(semantic),
        truncated=truncated,
        trade_only=resolved.trade_only,
        wikilink_seeds=wikilink_seeds,
        wikilink_hits=len(wikilink_evs),
    )

    return KGRetrieveResponse(plan=plan, evidence=evidence, stats=stats)


_WIKILINK_EXPANSION_RELEVANCE = 0.5


def _wikilink_expansion(
    query: str, *, project_id: str | None = None
) -> tuple[list[tuple[float, Evidence, str]], int]:
    """批 5-1：Wiki 页间链接一跳扩展。

    种子 = 问句命中的稳定概念页（与批 4 路由器同一信号
    ``_wiki_blend_hits`` + 同一 kind 白名单 ``STABLE_WIKI_KINDS``）；
    扩展 = 每颗种子在 [[wikilink]] 图上的 1 跳邻居（无向），邻居页以
    wiki Evidence（relevance 0.5，低于直接命中）进检索池。实体侧不
    在此函数内——它仍在 ``resolve_query`` 的 ``linked_dst_ids`` 一跳
    扩展里，两路在探针中分开度量。任一步失败即 fail-open 返回空。
    """
    try:
        from ..query_router import STABLE_WIKI_KINDS
        from ...db.wiki_store import get_wiki_store
        from ..wiki.page_graph import wikilink_neighbors
        from ..wiki.retrieve import _wiki_blend_hits
        from ..wiki.schema import extract_summary, parse_front_matter
    except Exception:  # noqa: BLE001 - fail-open: no expansion
        return [], 0
    try:
        seed_hits = _wiki_blend_hits(query, k=5, project_id=project_id)
    except Exception:  # noqa: BLE001 - fail-open: no expansion
        return [], 0
    try:
        store = get_wiki_store()
        seed_paths: list[str] = []
        for ev in seed_hits:
            path = (ev.identifier or "").removeprefix("wiki:")
            if not path or path in seed_paths:
                continue
            row = store.get_by_path(path)
            if row is None or (row.kind or "") not in STABLE_WIKI_KINDS:
                continue
            seed_paths.append(path)
        if not seed_paths:
            return [], 0
        neighbors = wikilink_neighbors(seed_paths, project_id=project_id)
        seen = {f"wiki:{p}" for p in seed_paths}
        out: list[tuple[float, Evidence, str]] = []
        for seed in seed_paths:
            for nbr in neighbors.get(seed, []):
                ident = f"wiki:{nbr}"
                if ident in seen:
                    continue
                seen.add(ident)
                row = store.get_by_path(nbr)
                if row is None or (row.kind or "") not in STABLE_WIKI_KINDS:
                    continue
                md = store.read_markdown(nbr) or ""
                _, body = parse_front_matter(md)
                summary = extract_summary(body) or (row.title or nbr)
                out.append(
                    (
                        _WIKILINK_EXPANSION_RELEVANCE,
                        Evidence(
                            source="wiki",
                            identifier=ident,
                            title=f"[Wiki/{row.kind}] {(row.title or nbr).strip()}",
                            snippet=summary[:800],
                            relevance=_WIKILINK_EXPANSION_RELEVANCE,
                            url=None,
                        ),
                        "",
                    )
                )
        return out, len(seed_paths)
    except Exception:  # noqa: BLE001 - fail-open: no expansion
        return [], 0


def build_resolution_summary(
    query: str, resolved=None, *, project_id: str | None = None
) -> EntityResolutionSummary:
    if resolved is None:
        resolved = resolve_query(query, project_id=project_id)
    return EntityResolutionSummary(
        query=query,
        chemicals=resolved.chemicals,
        trade_products=resolved.trade_products,
        top_relations=resolved.top_relations,
        mode=resolved.mode,
        truncated=False,
    )


def trade_product_prompt_suffix(evidence: list[Evidence]) -> str:
    for ev in evidence:
        for ref in ev.entity_refs or []:
            if ref.composition_status in ("unknown", "proprietary", "mixture"):
                return "\n\n" + TRADE_PRODUCT_DISCLAIMER
    return ""


def _mention_evidence(
    entity_ids: list[str],
    *,
    project_id: str | None,
    scan_limit: int,
    chunk_cap: int,
    trade_only: bool,
) -> tuple[list[tuple[float, Evidence, str]], int, bool]:
    from ...db.chunk_store import get_chunk_store
    from ...db.entity_store import get_entity_store
    from ...db.models import SourceDocument

    store = get_entity_store()
    mentions, scan_total, truncated = store.fetch_mentions_for_entities(
        entity_ids, scan_limit=scan_limit, project_id=project_id
    )
    chunk_ids: list[str] = []
    seen_chunk: set[str] = set()
    for m in mentions:
        if m.chunk_id in seen_chunk:
            continue
        seen_chunk.add(m.chunk_id)
        chunk_ids.append(m.chunk_id)
        if len(chunk_ids) >= chunk_cap:
            break

    chunks = {c.id: c for c in get_chunk_store().all_chunks(limit=None) if c.id in chunk_ids}
    source_titles: dict[str, tuple[str, str]] = {}
    try:
        from ...db.source_store import get_source_store

        with get_source_store()._session_factory() as session:
            for sid in {m.source_id for m in mentions}:
                doc = session.get(SourceDocument, sid)
                if doc:
                    source_titles[sid] = (doc.title or doc.filename, doc.source_kind or "local")
    except Exception as exc:
        degrade_return(logger, exc, "mention source titles failed", None)

    mention_by_chunk: dict[str, list] = defaultdict(list)
    for m in mentions:
        mention_by_chunk[m.chunk_id].append(m)

    out: list[tuple[float, Evidence, str]] = []
    for cid in chunk_ids:
        chunk = chunks.get(cid)
        if not chunk:
            continue
        title, kind = source_titles.get(chunk.source_id, ("KB chunk", "local"))
        score = 0.7
        ms = mention_by_chunk.get(cid) or []
        if trade_only and any(m.surface_form for m in ms):
            score += 1.0
        if _IMPLEMENT_RE.search(chunk.text or ""):
            score += 0.5
        ev = Evidence(
            source=kind,
            # QA-04：mention 标识规范化为 kb:{source_id}#c{ord}，与语义路
            # _chunk_to_evidence 同形，同一 chunk 两路可去重；tuple 第 3 元
            # 仍是 chunk uuid（实体引用挂接用），不受标识改写影响。
            identifier=f"kb:{chunk.source_id}#c{chunk.ord}",
            title=title,
            snippet=(chunk.text or "")[:800],
            relevance=min(score / 2.5, 1.0),
        )
        out.append((score, ev, cid))
    out.sort(key=lambda x: x[0], reverse=True)
    return out, scan_total, truncated


# QA-04：同一 chunk 的规范去重键 + 多通道归一化合并。
#
# 根因：mention 分（0.7，trade +1.0、实施例 +0.5，最高 2.2）与语义分
# （hybrid 融合分，约 0–1）量纲不同却直接比大小；且 mention 标识
# kb:<uuid> 与语义标识 kb:{source_id}#c{ord} 各说各话，去重失效。
_KB_CANONICAL_RE = re.compile(r"^kb:[^#]+#c\d+$")


def _canonical_chunk_key(ev: Evidence, cid: str) -> str:
    """同一 chunk 的规范去重键。

    规范 ``kb:{source_id}#c{ord}`` 本身即键；遗留 ``kb:<uuid>`` 用 uuid
    兜底（与 mention 路的 chunk id 同源）；其余标识用 identifier 本身，
    为空时回退 cid。
    """
    ident = (ev.identifier or "").strip()
    if _KB_CANONICAL_RE.match(ident):
        return ident
    if ident.startswith("kb:") and "#" not in ident[3:]:
        return f"kb-uuid:{cid or ident[3:]}"
    return ident or (cid or "")


def _normalize_and_merge_pool(
    entries: list[tuple[str, float, Evidence, str]],
    *,
    settings=None,
) -> list[tuple[float, Evidence, str]]:
    """多通道分数归一化 + 同 chunk 合并。

    - mention / semantic 两通道各自除以本轮最大值归一化到 [0, 1]；
    - 同一 chunk（规范键见 ``_canonical_chunk_key``）合并为一条，
      分数 = mention_weight * norm_mention + semantic_weight * norm_semantic
      （缺失通道计 0；权重默认各 0.5，可由
      ``kg_hybrid_mention_weight`` / ``kg_hybrid_semantic_weight`` 覆盖）；
    - pre 通道（调用方已给证据）固定 1.0 置顶，不参与归一化；
    - 合并后保留单通道最高归一化分对应的 Evidence；cid 优先取 mention
      路的 chunk uuid（实体引用挂接用），其次任一非空 cid。
    """
    mention_w = 0.5
    semantic_w = 0.5
    if settings is not None:
        try:
            mention_w = float(getattr(settings, "kg_hybrid_mention_weight", 0.5) or 0.5)
            semantic_w = float(getattr(settings, "kg_hybrid_semantic_weight", 0.5) or 0.5)
        except (TypeError, ValueError):
            mention_w, semantic_w = 0.5, 0.5
    m_max = max((s for ch, s, _, _ in entries if ch == "mention"), default=0.0)
    s_max = max((s for ch, s, _, _ in entries if ch == "semantic"), default=0.0)
    merged: dict[str, dict] = {}
    order: list[str] = []
    for channel, raw, ev, cid in entries:
        key = _canonical_chunk_key(ev, cid) or f"\x00anon:{len(order)}"
        slot = merged.get(key)
        if slot is None:
            slot = {
                "mention": 0.0,
                "semantic": 0.0,
                "pre": False,
                "ev": ev,
                "cid": cid or "",
                "best": -1.0,
            }
            merged[key] = slot
            order.append(key)
        if channel == "mention":
            norm = (raw / m_max) if m_max > 0 else 0.0
            if norm > slot["mention"]:
                slot["mention"] = norm
            if norm > slot["best"]:
                slot["best"] = norm
                slot["ev"] = ev
            if cid:
                slot["cid"] = cid
        elif channel == "semantic":
            norm = (raw / s_max) if s_max > 0 else 0.0
            if norm > slot["semantic"]:
                slot["semantic"] = norm
            if norm > slot["best"]:
                slot["best"] = norm
                slot["ev"] = ev
            if cid and not slot["cid"]:
                slot["cid"] = cid
        elif channel == "pre":
            slot["pre"] = True
            if not slot["cid"] and cid:
                slot["cid"] = cid
    out: list[tuple[float, Evidence, str]] = []
    for key in order:
        slot = merged[key]
        if slot["pre"]:
            score = 1.0
        else:
            score = mention_w * slot["mention"] + semantic_w * slot["semantic"]
        out.append((score, slot["ev"], slot["cid"]))
    return out


def _apply_caps(
    pool: list[tuple[float, Evidence, str]],
    *,
    llm_cap: int,
    max_sources: int,
    trade_only: bool,
    inherit_enabled: bool | None = None,
) -> tuple[list[tuple[Evidence, str]], int, bool]:
    # WeKnora 第一批 2.4：inherit_enabled=None 时读 settings（生产调用
    # 不传参即走开关）；直接调用的测试可显式传 True / False。
    if inherit_enabled is None:
        try:
            inherit_enabled = bool(get_settings().kb_image_inherit_enabled)
        except Exception:  # noqa: BLE001 - fail-open: inherit off, caps unchanged
            inherit_enabled = False
    from ..evidence_merge import inherit_image_evidence

    seen_id: dict[str, int] = {}
    deduped: list[tuple[float, Evidence, str]] = []
    for score, ev, cid in sorted(pool, key=lambda x: x[0], reverse=True):
        # QA-04：去重键用规范 chunk 身份（kb:{source_id}#c{ord}），
        # 同一 chunk 的 mention 版与语义版在此处只留一份。
        key = _canonical_chunk_key(ev, cid)
        if key in seen_id:
            # 2.4：按 identifier 去重丢弃时，保留方继承丢弃方的图像证据
            # （排序不变，继承发生在丢弃那一刻）。
            if inherit_enabled:
                idx = seen_id[key]
                s0, kept, c0 = deduped[idx]
                deduped[idx] = (s0, inherit_image_evidence(kept, ev), c0)
            continue
        seen_id[key] = len(deduped)
        deduped.append((score, ev, cid))

    by_source: dict[str, list[tuple[float, Evidence, str]]] = defaultdict(list)
    for item in deduped:
        sid = item[1].source or "local"
        by_source[sid].append(item)

    final: list[tuple[Evidence, str]] = []
    sources_used: set[str] = set()
    truncated = len(deduped) > llm_cap

    while len(final) < llm_cap and by_source:
        progressed = False
        for sid in sorted(by_source.keys(), key=lambda s: max(x[0] for x in by_source[s]), reverse=True):
            if len(final) >= llm_cap:
                break
            if sid not in sources_used and len(sources_used) >= max_sources:
                continue
            bucket = by_source.get(sid) or []
            if not bucket:
                continue
            score, ev, cid = bucket.pop(0)
            final.append((ev, cid))
            sources_used.add(sid)
            progressed = True
            if not bucket:
                del by_source[sid]
        if not progressed:
            break

    # 2.4 TopKKeepingKept：kept_by 非空项不计入 llm_cap 的轮询截断——
    # 轮询结束后，把剩余桶里 kept_by 非空的项 append 到 ranked 组之后；
    # kept 组同样受 max_sources 约束（新源只有在名额内才进）。
    if inherit_enabled:
        leftovers = sorted(
            (item for bucket in by_source.values() for item in bucket),
            key=lambda x: x[0],
            reverse=True,
        )
        for _score, ev, cid in leftovers:
            if not getattr(ev, "kept_by", None):
                continue
            sid = ev.source or "local"
            if sid not in sources_used and len(sources_used) >= max_sources:
                continue
            final.append((ev, cid))
            sources_used.add(sid)

    # QA-04：轮询只决定"取哪些"（保每源多样性），最终输出按分数序——
    # hybrid 的 sort 不再被轮询顺序丢弃，top-k 按分排列。
    _scores = {id(ev): s for s, ev, _ in deduped}
    final.sort(key=lambda item: _scores.get(id(item[0]), 0.0), reverse=True)

    return final, len(deduped), truncated


def _chunk_id_from_identifier(identifier: str) -> str:
    if identifier.startswith("kb:"):
        rest = identifier[3:]
        # QA-04：规范 kb:{source_id}#c{ord} 不含 chunk uuid，不可反推；
        # 返回 ""（mention 路 tuple 自带 uuid；语义路此前返回的
        # "source#cOrd" 当 chunk id 查实体引用恒为空，属静默错值）。
        if "#" in rest:
            return ""
        return rest
    return ""


def _attach_entity_refs(ev: Evidence, chunk_id: str) -> Evidence:
    if not chunk_id:
        return ev
    from ...db.entity_store import get_entity_store
    from ...db.models import KGMention, KGEntity

    store = get_entity_store()
    refs: list[EvidenceEntityRef] = []
    try:
        with store._session_factory() as session:
            rows = (
                session.query(KGMention, KGEntity)
                .join(KGEntity, KGMention.entity_id == KGEntity.id)
                .filter(KGMention.chunk_id == chunk_id)
                .limit(12)
                .all()
            )
            for mention, ent in rows:
                refs.append(
                    EvidenceEntityRef(
                        entity_id=ent.id,
                        kind=ent.kind,
                        display_name=ent.canonical_name,
                        composition_status=ent.composition_status or "unknown",
                        surface_form=mention.surface_form or None,
                    )
                )
    except Exception as exc:
        degrade_return(logger, exc, "attach entity_refs failed", None)
    if not refs:
        return ev
    return ev.model_copy(update={"entity_refs": refs})
