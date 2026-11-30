"""Link document chunks to normalized KG entities and mentions."""
from __future__ import annotations

import logging
import re
import uuid

from sqlalchemy.orm import Session

from ...config import Settings, get_settings
from ...db.chunk_store import get_chunk_store
from ...db.entity_store import get_entity_store
from ...db.models import KGEntity, KGMention, SourceDocument
from ...db.session_utils import commit_session
from ...db.source_store import get_source_store
from ...domain.kg_schemas import KGLinkReport, KGRebuildReport
from ...domain.knowledge import RAW_MATERIALS, TRADE_ALIASES, resolve_material_name
from ..errors import degrade_return

logger = logging.getLogger(__name__)

_CAS_RE = re.compile(r"^(\d{2,7}-\d{2}-\d)$")


def _chem_entity_id_cas(cas: str) -> str:
    return f"chem:cas:{cas}"


def _trade_entity_id(norm_key: str) -> str:
    return f"tp:{norm_key}"


def _catalog_entity_id(catalog_key: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9]+", "_", catalog_key.lower())[:80]
    return f"chem:catalog:{safe}"


# KB-01（2026-11-30 全面审查）：通用中文材料类名。
# 目录 RAW_MATERIALS 只覆盖具体物质/牌号（且 25/41 条无 zh_name），真实中文
# chunk 里高频的类名（环氧树脂/硅烷/铬酸盐/聚酰胺/固化剂…）在任何提及来源
# 里都不存在，致关系抽取提及饥饿、边恒为 0。
# 此表只含类名本身，不附 CAS/分子式/组成断言；建出的实体 kind="material"、
# composition_status="unknown"，提及 extractor="generic_material"。工艺/性能
# 词（防腐/盐雾/颜料/树脂…）不在此表，避免把泛词当实体。
_GENERIC_MATERIAL_TERMS: tuple[str, ...] = (
    "硅烷偶联剂",
    "环氧树脂",
    "丙烯酸树脂",
    "醇酸树脂",
    "聚酯树脂",
    "聚氨酯",
    "丙烯酸",
    "硅烷",
    "铬酸盐",
    "磷酸盐",
    "钼酸盐",
    "聚酰胺",
    "固化剂",
    "交联剂",
)


def _generic_material_entity_id(term: str) -> str:
    return f"chem:material:{term}"


def link_source(
    source_id: str,
    *,
    settings: Settings | None = None,
    force_entities: bool = False,
) -> KGLinkReport:
    """Link one source's chunks to KG entities (and, if enabled, relations).

    The ``*_on_ingest`` flags only say what the *automatic* ingest hook does.
    On-demand callers (``POST /api/kg/link-source``, ``rebuild_all``) pass
    ``force_entities=True``: an explicit "rebuild" must not silently do nothing
    just because the user turned the ingest-time pass off to keep uploads fast.
    """
    settings = settings or get_settings()
    if not settings.kg_enabled:
        return KGLinkReport(source_id=source_id)
    # 关系提取依赖实体提及（mentions 是关系的锚点），所以关系开则实体也开。
    do_relations = settings.kg_relations_on_ingest and settings.kg_relation_extract_enabled
    do_entities = force_entities or settings.kg_entities_on_ingest or do_relations
    try:
        store = get_entity_store()
        if do_entities:
            store.delete_mentions_for_source(source_id)
        if do_relations:
            store.delete_links_for_source(source_id)
        chunks = get_chunk_store().get_by_source(source_id) if (do_entities or do_relations) else []
        touched: set[str] = set()
        links = 0
        mentions = 0
        entities = 0
        relations_upserted = 0

        with commit_session(store._session_factory) as session:
            for chunk in chunks:
                if do_entities:
                    n, eids, ln = _link_chunk(session, chunk, source_id, settings)
                    mentions += n
                    links += ln
                    touched.update(eids)
                if do_relations:
                    relations_upserted += _extract_relations_for_chunk(
                        session, chunk, source_id, settings
                    )

        entities = len(touched)
        if touched:
            store.refresh_counts(list(touched))

        _maybe_link_source_guide(source_id, settings)

        return KGLinkReport(
            source_id=source_id,
            entities_upserted=entities,
            mentions_upserted=mentions,
            links_created=links,
            relations_upserted=relations_upserted,
        )
    except Exception as exc:
        degrade_return(logger, exc, f"kg link_source failed for {source_id}", None)
        return KGLinkReport(source_id=source_id)


def rebuild_all(*, project_id: str | None = None, settings: Settings | None = None) -> KGRebuildReport:
    settings = settings or get_settings()
    report = KGRebuildReport()
    if not settings.kg_enabled:
        return report
    try:
        source_store = get_source_store()
        with source_store._session_factory() as session:
            q = session.query(SourceDocument.id)
            if project_id:
                q = q.filter(
                    (SourceDocument.project_id == project_id)
                    | (SourceDocument.project_id.is_(None))
                )
            source_ids = [r[0] for r in q.all()]
        for sid in source_ids:
            try:
                lr = link_source(sid, settings=settings, force_entities=True)
            except Exception as exc:  # one bad source must not truncate the rebuild
                report.failed_sources += 1
                degrade_return(logger, exc, f"kg rebuild: link_source failed for {sid}", None)
                continue
            report.linked_sources += 1
            report.entities_upserted += lr.entities_upserted
            report.mentions_upserted += lr.mentions_upserted
            report.links_created += lr.links_created
            report.relations_upserted += lr.relations_upserted
        return report
    except Exception as exc:
        degrade_return(logger, exc, "kg rebuild_all failed", None)
        return report


def rebuild_relations(
    source_ids: list[str] | None = None,
    *,
    settings: Settings | None = None,
    limit: int | None = None,
    force: bool = True,
) -> dict:
    """重跑关系提取，不重跑实体提及（mentions 已在库）。

    Top-5′ #4: 按需补齐路径默认 ``force=True``，**不**要求
    ``kg_relation_extract_enabled``（该旗标只闸 *入库同步* 路径）。
    ``limit`` 限制处理源数量（API 成本帽）；None = 不切帽。
    KB-01 例外：某 chunk 提及不足 2 个时，关系抽取前会就地补通用中文
    材料类名提及（否则修复前链接的旧 chunk 永远产不出关系边）。
    """
    settings = settings or get_settings()
    if not settings.kg_enabled:
        return {"rebuilt_sources": 0, "relations_upserted": 0, "skipped": "kg_disabled"}
    if not force and not settings.kg_relation_extract_enabled:
        return {
            "rebuilt_sources": 0,
            "relations_upserted": 0,
            "skipped": "relation_extract_disabled",
        }
    store = get_entity_store()
    if source_ids is None:
        with store._session_factory() as session:
            source_ids = [r[0] for r in session.query(KGMention.source_id).distinct().all()]
    total_candidates = len(source_ids)
    if limit is not None and int(limit) > 0:
        source_ids = list(source_ids)[: int(limit)]
    total = 0
    for sid in source_ids:
        store.delete_links_for_source(sid)
        chunks = get_chunk_store().get_by_source(sid)
        n = 0
        with commit_session(store._session_factory) as session:
            for chunk in chunks:
                n += _extract_relations_for_chunk(
                    session, chunk, sid, settings, force=force
                )
        total += n
    return {
        "rebuilt_sources": len(source_ids),
        "relations_upserted": total,
        "candidate_sources": total_candidates,
        "limit": limit,
    }


def _link_chunk(session: Session, chunk, source_id: str, settings: Settings) -> tuple[int, set[str], int]:
    store = get_entity_store()
    touched: set[str] = set()
    mention_count = 0
    link_count = 0
    meta = chunk.meta or {}

    for item in meta.get("chem") or []:
        etype = item.get("type")
        value = item.get("value") or ""
        if not value:
            continue
        if etype == "cas" and _CAS_RE.match(value):
            eid = _chem_entity_id_cas(value)
            store.upsert_entity(
                session,
                id=eid,
                kind="chemical",
                canonical_name=value,
                cas_no=value,
                composition_status="resolved",
            )
            store.add_mention(
                session,
                entity_id=eid,
                source_id=source_id,
                chunk_id=chunk.id,
                surface_form=value,
                extractor="chem_extract",
                meta=item,
            )
            touched.add(eid)
            mention_count += 1
        elif etype == "formula":
            # B5（2026-11-26 全面审查）：与 chem_extract 同款拒绝规则 ——
            # 专利号/IPC 形态的 token 不建实体（31/176 提及为此类噪声）。
            # 只记 debug 日志，不建实体、不计提及；存量清理须 Cheng 定。
            from ..chem_extract import is_patent_or_ipc_token

            if is_patent_or_ipc_token(value):
                logger.debug(
                    "entity_linker: rejected patent/IPC-like formula %r (source %s)",
                    value, source_id,
                )
                continue
            eid = f"chem:formula:{value}"
            symbols = _element_symbols_from_formula(value)
            store.upsert_entity(
                session,
                id=eid,
                kind="chemical",
                canonical_name=value,
                formula=value,
                element_symbols=symbols,
                composition_status="partial",
            )
            store.add_mention(
                session,
                entity_id=eid,
                source_id=source_id,
                chunk_id=chunk.id,
                surface_form=value,
                extractor="chem_extract",
                meta=item,
            )
            touched.add(eid)
            mention_count += 1
        elif etype == "smiles":
            eid = f"chem:smiles:{uuid.uuid5(uuid.NAMESPACE_URL, value).hex[:16]}"
            store.upsert_entity(
                session,
                id=eid,
                kind="chemical",
                canonical_name=value[:80],
                smiles=value,
                composition_status="resolved",
            )
            store.add_mention(
                session,
                entity_id=eid,
                source_id=source_id,
                chunk_id=chunk.id,
                surface_form=value[:80],
                extractor="chem_extract",
                meta=item,
            )
            touched.add(eid)
            mention_count += 1

    for prod in meta.get("products") or []:
        trade = (prod.get("trade_name") or "").strip()
        if not trade:
            continue
        from ...db.product_store import norm_key

        nk = norm_key(trade, prod.get("grade") or "")
        eid = _trade_entity_id(nk)
        store.upsert_entity(
            session,
            id=eid,
            kind="trade_product",
            canonical_name=trade,
            grade=prod.get("grade") or "",
            supplier=prod.get("supplier") or "",
            linked_product_key=nk,
            composition_status="unknown",
        )
        store.add_mention(
            session,
            entity_id=eid,
            source_id=source_id,
            chunk_id=chunk.id,
            surface_form=trade,
            extractor="product_store",
            meta=prod,
        )
        touched.add(eid)
        mention_count += 1
        link_count += _maybe_catalog_alias_link(
            session, eid, trade, source_id, chunk.id, settings
        )

    _link_catalog_in_text(session, chunk, source_id, touched, store)
    _link_generic_material_terms(session, chunk, source_id, touched, store)
    mention_count = (
        session.query(KGMention)
        .filter(KGMention.chunk_id == chunk.id)
        .count()
    )

    return mention_count, touched, link_count


def _extract_relations_for_chunk(
    session: Session,
    chunk,
    source_id: str,
    settings: Settings,
    *,
    force: bool = False,
) -> int:
    from .relation_extractor import extract_relations_from_chunk

    store = get_entity_store()
    mentions = (
        session.query(KGMention)
        .filter(KGMention.chunk_id == chunk.id, KGMention.source_id == source_id)
        .all()
    )
    if len(mentions) < 2:
        # KB-01：提及不足时先就地补提及再判 —— 该 chunk 若在修复前已链接
        # （如 rebuild_relations 重跑旧提及），通用类名提及缺失会让关系
        # 抽取永无原料；补完仍不足 2 个才放弃。
        _link_generic_material_terms(session, chunk, source_id, set(), store)
        mentions = (
            session.query(KGMention)
            .filter(KGMention.chunk_id == chunk.id, KGMention.source_id == source_id)
            .all()
        )
        if len(mentions) < 2:
            return 0
    entities: dict[str, KGEntity] = {}
    for mention in mentions:
        ent = session.get(KGEntity, mention.entity_id)
        if ent is not None:
            entities[mention.entity_id] = ent
    extracted = extract_relations_from_chunk(
        chunk.text or "",
        mentions,
        entities,
        source_id=source_id,
        chunk_id=chunk.id,
        settings=settings,
        force=force,
    )
    saved = 0
    for rel in extracted:
        if rel.confidence < settings.kg_relation_min_confidence:
            continue
        evidence_ref = {
            "source_id": source_id,
            "chunk_id": chunk.id,
            "sentence": rel.sentence,
            "confidence": rel.confidence,
            "extraction_method": rel.extraction_method,
        }
        if store.merge_semantic_link(
            session,
            src_entity_id=rel.source_entity_id,
            dst_entity_id=rel.target_entity_id,
            link_type=rel.relation_type.value,
            confidence=rel.confidence,
            evidence_ref=evidence_ref,
            extraction_method=rel.extraction_method,
        ):
            saved += 1
    return saved


def _element_symbols_from_formula(formula: str) -> list[str]:
    return list({m.group(1) for m in re.finditer(r"([A-Z][a-z]?)", formula or "")})


def _link_catalog_in_text(session: Session, chunk, source_id: str, touched: set[str], store) -> None:
    text = chunk.text or ""
    lower = text.lower()
    for name, spec in RAW_MATERIALS.items():
        if len(name) < 4:
            continue
        zh_name = spec.get("zh_name") or ""
        # ``"" in text`` is always true: without the truthiness guard a catalog entry that
        # has no Chinese name (30 of 46) matched *every* chunk.
        if name.lower() not in lower and not (zh_name and zh_name in text):
            continue
        eid = _catalog_entity_id(name)
        store.upsert_entity(
            session,
            id=eid,
            kind="chemical",
            canonical_name=name,
            cas_no=spec.get("cas_no"),
            formula=spec.get("formula"),
            role=spec.get("role") or "",
            zh_name=spec.get("zh_name") or "",
            linked_catalog_key=name,
            composition_status="resolved",
        )
        store.add_mention(
            session,
            entity_id=eid,
            source_id=source_id,
            chunk_id=chunk.id,
            surface_form=name,
            extractor="catalog",
        )
        touched.add(eid)


def _link_generic_material_terms(
    session: Session, chunk, source_id: str, touched: set[str], store
) -> None:
    """KB-01：通用中文材料类名提及。

    最长优先、非重叠匹配；类名若落在目录已命中的具体物质中文名/英文名
    跨度内（如“双酚A型环氧树脂”里的“环氧树脂”），不再另建类实体，
    避免同一跨度产生双提及。
    """
    text = chunk.text or ""
    if not text:
        return
    lower = text.lower()
    covered: list[tuple[int, int]] = []
    for name, spec in RAW_MATERIALS.items():
        for surface in (name, spec.get("zh_name") or ""):
            if not surface:
                continue
            needle = surface.lower()
            start = 0
            while True:
                idx = lower.find(needle, start)
                if idx < 0:
                    break
                covered.append((idx, idx + len(surface)))
                start = idx + len(surface)
    matched: list[tuple[int, int]] = []
    for term in sorted(_GENERIC_MATERIAL_TERMS, key=len, reverse=True):
        start = 0
        while True:
            idx = text.find(term, start)
            if idx < 0:
                break
            span = (idx, idx + len(term))
            start = idx + len(term)
            if any(span[0] < c[1] and c[0] < span[1] for c in covered + matched):
                continue
            matched.append(span)
            eid = _generic_material_entity_id(term)
            store.upsert_entity(
                session,
                id=eid,
                kind="material",
                canonical_name=term,
                zh_name=term,
                composition_status="unknown",
            )
            store.add_mention(
                session,
                entity_id=eid,
                source_id=source_id,
                chunk_id=chunk.id,
                surface_form=term,
                extractor="generic_material",
            )
            touched.add(eid)


def _maybe_catalog_alias_link(
    session: Session,
    trade_eid: str,
    trade: str,
    source_id: str,
    chunk_id: str,
    settings: Settings,
) -> int:
    catalog = TRADE_ALIASES.get(trade.lower()) or resolve_material_name(trade)
    if catalog == trade or catalog not in RAW_MATERIALS:
        return 0
    dst_id = _catalog_entity_id(catalog)
    spec = RAW_MATERIALS[catalog]
    store = get_entity_store()
    store.upsert_entity(
        session,
        id=dst_id,
        kind="chemical",
        canonical_name=catalog,
        cas_no=spec.get("cas_no"),
        formula=spec.get("formula"),
        linked_catalog_key=catalog,
        composition_status="resolved",
    )
    if settings.kg_trade_product_link_min_conf > 0.95:
        return 0
    store.add_link(
        session,
        src_entity_id=trade_eid,
        dst_entity_id=dst_id,
        link_type="catalog_alias",
        confidence=0.95,
        evidence_refs=[{"source_id": source_id, "chunk_id": chunk_id}],
    )
    return 1


def _maybe_link_source_guide(source_id: str, settings: Settings) -> None:
    if not settings.kg_llm_product_hint:
        return
    try:
        from ...db.source_store import get_source_store

        with get_source_store()._session_factory() as session:
            doc = session.get(SourceDocument, source_id)
            if not doc or not doc.source_guide:
                return
            products = doc.source_guide.get("products") or []
        store = get_entity_store()
        with commit_session(store._session_factory) as session:
            for p in products:
                trade = (p.get("trade_name") or "").strip()
                if not trade:
                    continue
                from ...db.product_store import norm_key

                eid = _trade_entity_id(norm_key(trade, p.get("grade") or ""))
                hints = p.get("generic_name") or p.get("generic_name_hint") or ""
                store.upsert_entity(
                    session,
                    id=eid,
                    kind="trade_product",
                    canonical_name=trade,
                    generic_name_hint=hints[:256],
                    composition_status="partial" if hints else "unknown",
                )
    except Exception as exc:
        degrade_return(logger, exc, "source_guide kg hint failed", None)
