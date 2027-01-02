"""ColBERT persistent knowledge index with TF-IDF/embedding fallback.

When ``ragatouille`` is installed, uses ``colbert-ir/colbertv2.0`` late-interaction
retrieval. Otherwise persists an Evidence manifest on disk and re-ranks via
``rag.build_store()`` — same API surface for CRAG and recommend pipelines.
"""
from __future__ import annotations

import logging
from .errors import degrade_return, log_handled_exception
import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from ..config import Settings, get_settings
from ..domain.schemas import Evidence
from . import rag

logger = logging.getLogger(__name__)

SourceType = Literal["patents", "literature", "internet", "local"]

_LOCK = threading.Lock()
_MODEL_CACHE: dict[str, object] = {}

# v29 P0-1: 常驻检索器缓存 —— search() 每次重建 BM25 索引是秒级浪费。
# key: (collection, registry mtime_ns, doc_count, source_types_key)。
# index_evidence 写 registry 后 mtime 变化，缓存自动失效。
_STORE_CACHE: dict[tuple, object] = {}
_STORE_CACHE_LOCK = threading.Lock()


class ColbertDocMetadata(BaseModel):
    source_type: SourceType = "literature"
    identifier: str = ""
    title: str = ""
    indexed_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    # KB26-02: registry 项目维度。None = 全局语料（种子/公开文献）；
    # 非 None 时仅该项目（及 include_global 的全局条目）可检索。
    project_id: str | None = None
    # 来源 SourceDocument id，删源/归档时按此同步清理 registry。
    source_id: str | None = None


# 旧格式 registry 中 source_type=local 的条目无项目维度、归属不明：
# 隔离到哨兵项目下，任何检索都不可见，须重新入库才恢复（fail-closed，
# 不把历史私有上传继续当全局语料暴露）。
_LEGACY_UNKNOWN_PROJECT = "__legacy_unknown__"


class _RegistryEntry(BaseModel):
    evidence: Evidence
    project_id: str | None = None
    source_id: str | None = None


class ColbertDocument(BaseModel):
    doc_id: str
    text: str
    metadata: ColbertDocMetadata = Field(default_factory=ColbertDocMetadata)


class ColbertSearchHit(BaseModel):
    doc_id: str
    score: float
    passage: str
    evidence: Evidence


class IndexManifest(BaseModel):
    collection: str
    doc_count: int
    backend: str
    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


def colbert_available() -> bool:
    try:
        import ragatouille  # noqa: F401

        return True
    except Exception as exc:
        log_handled_exception(logger, exc, "optional feature check")
        return False


def colbert_available_gpu(settings: Settings | None = None) -> bool:
    """Check if PyLate + CUDA torch are available for GPU ColBERT retrieval."""
    from ..config import get_settings
    settings = settings or get_settings()
    if not settings.gpu_enabled:
        return False
    try:
        import torch
        if not torch.cuda.is_available():
            return False
        import pylate  # noqa: F401
        return True
    except ImportError:
        return False
    except Exception as exc:
        log_handled_exception(logger, exc, "GPU ColBERT availability check")
        return False


def _infer_source_type(ev: Evidence) -> SourceType:
    src = (ev.source or "").lower()
    ident = (ev.identifier or "").lower()
    if any(x in src for x in ("uspto", "epo", "patent", "wipo")) or ident.startswith(("us", "ep", "wo")):
        return "patents"
    if src == "local" or "upload" in src or "ingest" in src:
        return "local"
    if any(x in src for x in ("web", "duck", "internet", "chemcrow-web", "serp")):
        return "internet"
    if any(x in src for x in ("literature", "arxiv", "semantic", "paper", "doi", "seed")):
        return "literature"
    return "literature"


def _doc_id_for_evidence(ev: Evidence) -> str:
    key = (ev.identifier or ev.title or "doc").strip()
    key = re.sub(r"[^\w\-.:]+", "_", key)[:120]
    return key or "doc"


def _evidence_to_document(ev: Evidence) -> ColbertDocument:
    doc_id = _doc_id_for_evidence(ev)
    text = f"{ev.title}\n{ev.snippet}".strip()
    return ColbertDocument(
        doc_id=doc_id,
        text=text,
        metadata=ColbertDocMetadata(
            source_type=_infer_source_type(ev),
            identifier=ev.identifier,
            title=ev.title,
        ),
    )


def _collection_dir(settings: Settings, collection: str) -> Path:
    root = Path(settings.colbert_index_dir)
    return root / collection


def _manifest_path(settings: Settings, collection: str) -> Path:
    return _collection_dir(settings, collection) / "manifest.json"


def _evidence_registry_path(settings: Settings, collection: str) -> Path:
    return _collection_dir(settings, collection) / "evidence_registry.json"


def _load_registry(settings: Settings, collection: str) -> dict[str, _RegistryEntry]:
    path = _evidence_registry_path(settings, collection)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        out: dict[str, _RegistryEntry] = {}
        for k, v in raw.items():
            if isinstance(v, dict) and "evidence" in v:
                out[k] = _RegistryEntry.model_validate(v)
            else:
                # 旧格式：裸 Evidence，无项目维度。公开来源按全局语料
                # 迁移；local（上传/粘贴）归属不明，隔离不可见。
                ev = Evidence.model_validate(v)
                project_id = (
                    _LEGACY_UNKNOWN_PROJECT
                    if _infer_source_type(ev) == "local"
                    else None
                )
                out[k] = _RegistryEntry(evidence=ev, project_id=project_id)
        return out
    except Exception as exc:
        return degrade_return(logger, exc, "Failed to load evidence registry", {})


def _save_registry(
    settings: Settings, collection: str, registry: dict[str, _RegistryEntry]
) -> None:
    path = _evidence_registry_path(settings, collection)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {k: v.model_dump() for k, v in registry.items()}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    # v29 B-1: 写时失效 —— _STORE_CACHE 的指纹只含 doc_id 不含内容，
    # 不清缓存会导致文档更新后 search() 返回过期旧内容。
    with _STORE_CACHE_LOCK:
        _STORE_CACHE.clear()


def _get_ragatouille_model(settings: Settings):
    if settings.colbert_model in _MODEL_CACHE:
        return _MODEL_CACHE[settings.colbert_model]
    from ragatouille import RAGPretrainedModel

    logger.info("Loading ColBERT model %s", settings.colbert_model)
    model = RAGPretrainedModel.from_pretrained(settings.colbert_model)
    _MODEL_CACHE[settings.colbert_model] = model
    return model


def index_documents(
    docs: list[ColbertDocument],
    *,
    collection: str | None = None,
    settings: Settings | None = None,
    project_id: str | None = None,
    source_id: str | None = None,
) -> IndexManifest:
    """Persist documents into the ColBERT (or fallback) index."""
    settings = settings or get_settings()
    collection = collection or settings.colbert_collection
    if not docs:
        return IndexManifest(collection=collection, doc_count=0, backend=active_backend())

    with _LOCK:
        registry = _load_registry(settings, collection)
        for doc in docs:
            ev = Evidence(
                source=doc.metadata.source_type,
                identifier=doc.metadata.identifier or doc.doc_id,
                title=doc.metadata.title or doc.doc_id,
                snippet=doc.text[:500],
                relevance=0.5,
            )
            entry_project = doc.metadata.project_id or project_id
            entry_source = doc.metadata.source_id or source_id
            # v29 B-3: doc_id 唯一性 —— 直接覆盖会导致同名文档静默丢失。
            # 已存在且内容不同时追加后缀保证唯一。KB26-02: 内容相同但
            # 项目/来源维度不同同样不得覆盖（否则后写者改写先写者的
            # 可见范围），按独立条目追加后缀。
            doc_id = doc.doc_id
            if doc_id in registry:
                existing = registry[doc_id]
                if (
                    existing.evidence.snippet != ev.snippet
                    or existing.evidence.title != ev.title
                    or existing.project_id != entry_project
                    or existing.source_id != entry_source
                ):
                    n = 2
                    while f"{doc_id}#{n}" in registry:
                        n += 1
                    doc_id = f"{doc_id}#{n}"
                    logger.warning(
                        "doc_id 碰撞 '%s' → 重命名为 '%s'",
                        doc.doc_id,
                        doc_id,
                    )
            registry[doc_id] = _RegistryEntry(
                evidence=ev, project_id=entry_project, source_id=entry_source
            )

        backend = active_backend(settings)
        if backend == "colbert":
            try:
                model = _get_ragatouille_model(settings)
                index_path = str(_collection_dir(settings, collection))
                texts = [d.text for d in docs]
                doc_ids = [d.doc_id for d in docs]
                if Path(index_path).exists() and (_collection_dir(settings, collection) / ".ragatouille").exists():
                    model.add_to_index(index_name=collection, new_collection=docs)
                else:
                    _collection_dir(settings, collection).mkdir(parents=True, exist_ok=True)
                    model.index(
                        collection=texts,
                        index_name=collection,
                        max_document_length=256,
                        split_documents=False,
                        document_ids=doc_ids,
                    )
            except Exception as exc:
                logger.exception("ColBERT index failed, using fallback registry only: %s", exc)
                backend = "fallback"

        _save_registry(settings, collection, registry)
        manifest = IndexManifest(
            collection=collection,
            doc_count=len(registry),
            backend=backend,
        )
        _manifest_path(settings, collection).write_text(
            manifest.model_dump_json(indent=2), encoding="utf-8"
        )
        logger.info(
            "Indexed %s docs into collection=%s backend=%s total=%s",
            len(docs),
            collection,
            backend,
            len(registry),
        )
        return manifest


def index_evidence(
    evidence: list[Evidence],
    *,
    collection: str | None = None,
    settings: Settings | None = None,
    project_id: str | None = None,
    source_id: str | None = None,
) -> int:
    """Index evidence under a project scope (KB26-02).

    ``project_id=None`` means global corpus — callers indexing
    project-private material must pass the project, otherwise the
    snippet becomes visible to every project's search.
    """
    if not evidence:
        return 0
    docs = [_evidence_to_document(ev) for ev in evidence]
    manifest = index_documents(
        docs,
        collection=collection,
        settings=settings,
        project_id=project_id,
        source_id=source_id,
    )
    return manifest.doc_count


def remove_for_source(
    source_id: str,
    *,
    identifiers: list[str] | None = None,
    project_id: str | None = None,
    collection: str | None = None,
    settings: Settings | None = None,
) -> int:
    """Drop registry entries belonging to a deleted/archived source.

    Primary key is the stamped ``source_id``. Entries indexed before
    source stamping existed are matched by evidence identifier, but
    only within the same project scope, so deleting one project's
    ``paper.pdf`` cannot purge another project's same-named entry.
    Returns the number of entries removed. Never raises.
    """
    sid = (source_id or "").strip()
    if not sid and not identifiers:
        return 0
    settings = settings or get_settings()
    collection = collection or settings.colbert_collection
    idents = {str(i).strip() for i in (identifiers or []) if str(i).strip()}
    try:
        with _LOCK:
            registry = _load_registry(settings, collection)
            kept = {
                k: entry
                for k, entry in registry.items()
                if not (
                    entry.source_id == sid
                    or (
                        entry.source_id is None
                        and entry.project_id == project_id
                        and entry.evidence.identifier in idents
                    )
                )
            }
            removed = len(registry) - len(kept)
            if removed:
                _save_registry(settings, collection, kept)
            return removed
    except Exception as exc:  # noqa: BLE001 — cleanup must not break delete
        logger.warning("colbert remove_for_source failed for %s: %s", sid, exc)
        return 0


def restamp_source_project(
    source_id: str,
    project_id: str | None,
    *,
    collection: str | None = None,
    settings: Settings | None = None,
) -> int:
    """Move a source's registry entries to a new project scope."""
    sid = (source_id or "").strip()
    if not sid:
        return 0
    settings = settings or get_settings()
    collection = collection or settings.colbert_collection
    try:
        with _LOCK:
            registry = _load_registry(settings, collection)
            changed = 0
            for entry in registry.values():
                if entry.source_id == sid and entry.project_id != project_id:
                    entry.project_id = project_id
                    changed += 1
            if changed:
                _save_registry(settings, collection, registry)
            return changed
    except Exception as exc:  # noqa: BLE001
        logger.warning("colbert restamp failed for %s: %s", sid, exc)
        return 0


def _registry_fingerprint(settings: Settings, collection: str, registry: dict) -> tuple:
    """v29 P0-1: registry 指纹，用于常驻检索器缓存失效。"""
    try:
        path = _evidence_registry_path(settings, collection)
        mtime = path.stat().st_mtime_ns if path.exists() else 0
    except Exception:
        mtime = 0
    return (collection, mtime, len(registry))


# v29 Phase4: 缓存命中指标（可观测性）
_CACHE_HITS = 0
_CACHE_MISSES = 0


def cache_stats() -> dict[str, int]:
    """返回 _STORE_CACHE 命中统计。"""
    with _STORE_CACHE_LOCK:
        return {
            "hits": _CACHE_HITS,
            "misses": _CACHE_MISSES,
            "size": len(_STORE_CACHE),
        }


def _get_cached_store(
    settings: Settings,
    collection: str,
    filtered: list,
    source_types_key: str,
) -> object:
    """v29 P0-1: 获取或构建常驻检索器。registry 未变时复用，避免每次重建。"""
    # 指纹需要 registry，这里用 filtered 的长度 + collection 作为近似；
    # 精确指纹在调用方计算后传入。简化：用 filtered 的 id 列表哈希。
    import hashlib

    global _CACHE_HITS, _CACHE_MISSES
    doc_ids = sorted(_doc_id_for_evidence(ev) for ev in filtered)
    fp = hashlib.md5("|".join(doc_ids).encode()).hexdigest()[:16]
    key = (collection, fp, source_types_key, len(filtered))
    with _STORE_CACHE_LOCK:
        store = _STORE_CACHE.get(key)
        if store is not None:
            _CACHE_HITS += 1
            return store
        _CACHE_MISSES += 1
    store = rag.build_store()
    store.ingest(filtered)
    with _STORE_CACHE_LOCK:
        # 防止缓存无限增长：只保留最近 8 个
        if len(_STORE_CACHE) >= 8:
            _STORE_CACHE.pop(next(iter(_STORE_CACHE)))
        _STORE_CACHE[key] = store
    return store


def search(
    query: str,
    k: int | None = None,
    *,
    collection: str | None = None,
    source_types: list[str] | None = None,
    settings: Settings | None = None,
    project_id: str | None = None,
    include_global: bool = True,
) -> list[ColbertSearchHit]:
    """Search the knowledge index; returns ranked hits with scores.

    KB26-02 project scope: with ``project_id`` the visible set is that
    project's entries plus (when ``include_global``) global entries;
    without it only global entries are visible — an unscoped search
    must never surface another project's indexed snippets.
    """
    settings = settings or get_settings()
    collection = collection or settings.colbert_collection
    # v29 B-11: k 钳制 —— API 层有 le=1000 保护，但直接调用 search() 时无上限，
    # k=10**9 会全量返回。统一钳制到 1000。
    k = min(k or settings.colbert_top_k, 1000)

    # v29 Phase4: 超时保护 + 耗时可观测
    import time as _time
    _t0 = _time.perf_counter()
    _timeout_ms = float(getattr(settings, "colbert_search_timeout_ms", 10000) or 10000)

    registry = _load_registry(settings, collection)
    if not registry:
        logger.debug("Empty registry for collection %s", collection)
        return []

    scoped = {
        doc_id: entry
        for doc_id, entry in registry.items()
        if entry.project_id == project_id
        or (include_global and entry.project_id is None)
    } if project_id else {
        doc_id: entry
        for doc_id, entry in registry.items()
        if entry.project_id is None
    }
    if source_types:
        allowed = set(source_types)
        scoped = {
            doc_id: entry
            for doc_id, entry in scoped.items()
            if _infer_source_type(entry.evidence) in allowed
        }
    filtered: list[Evidence] = [entry.evidence for entry in scoped.values()]

    backend = active_backend(settings)
    hits: list[ColbertSearchHit] = []

    if backend == "colbert" and filtered:
        try:
            model = _get_ragatouille_model(settings)
            results = model.search(query, k=min(k, len(filtered)), index_name=collection)
            for rank, item in enumerate(results or []):
                doc_id = str(item.get("document_id") or item.get("doc_id") or rank)
                content = str(item.get("content") or item.get("text") or "")
                score = float(item.get("score", max(0.0, 1.0 - rank * 0.05)))
                # KB26-02: 真 ColBERT 索引无项目维度且删源不删索引，
                # 命中必须回查过滤后的 registry——查不到（已删/跨项目/
                # source_type 不符）直接丢弃，绝不用索引 content 合成
                # Evidence 让已删文档「复活」。
                entry = scoped.get(doc_id)
                if entry is None:
                    continue
                ev = entry.evidence.model_copy(
                    update={"relevance": min(1.0, max(0.0, score))}
                )
                hits.append(
                    ColbertSearchHit(
                        doc_id=doc_id,
                        score=score,
                        passage=content[:500] or ev.snippet,
                        evidence=ev,
                    )
                )
            if hits:
                return hits[:k]
        except Exception as exc:
            logger.warning("ColBERT search failed, falling back to rag store: %s", exc)

    store = _get_cached_store(
        settings, collection, filtered,
        source_types_key=(
            ",".join(sorted(source_types)) if source_types else ""
        )
        + f"|proj={project_id or ''}|global={int(include_global)}",
    )
    # v29 B-2: 用真实 hybrid 分数而非合成排名分。
    # 此前 score = max(0.1, 1.0 - i*0.08) 与内容无关，导致下游
    # research_graph 的 colbert_min_score=0.35 阈值实际变成固定砍 top-9。
    if hasattr(store, "query_scored"):
        scored = store.query_scored(query, k=min(k, len(filtered)))
        ranked = [(s, ev) for s, ev in scored]
    else:
        ranked = [(max(0.1, 1.0 - i * 0.08), ev)
                  for i, ev in enumerate(store.query(query, k=min(k, len(filtered))))]
    if not ranked:
        ranked = [(0.5, ev) for ev in filtered[:k]]
    for score, ev in ranked:
        doc_id = _doc_id_for_evidence(ev)
        score = min(1.0, max(0.0, float(score)))
        hits.append(
            ColbertSearchHit(
                doc_id=doc_id,
                score=score,
                passage=ev.snippet,
                evidence=ev.model_copy(update={"relevance": score}),
            )
        )
    # v29 Phase4: 耗时可观测 + 超时告警
    _elapsed_ms = (_time.perf_counter() - _t0) * 1000.0
    _stats = cache_stats()
    logger.debug(
        "colbert_store.search query=%r hits=%d elapsed_ms=%.1f cache=%s",
        (query or "")[:80],
        len(hits),
        _elapsed_ms,
        _stats,
    )
    if _elapsed_ms > _timeout_ms:
        logger.warning(
            "colbert_store.search 超时: query=%r elapsed_ms=%.1f > %.0fms",
            (query or "")[:80],
            _elapsed_ms,
            _timeout_ms,
        )
    return hits[:k]


def active_backend(settings: Settings | None = None) -> str:
    settings = settings or get_settings()
    # Explicit override always wins
    if settings.rag_backend not in ("auto", ""):
        return settings.rag_backend
    # GPU: PyLate ColBERT (only when gpu_enabled AND CUDA available)
    if settings.gpu_enabled and colbert_available_gpu(settings):
        return "pylate"
    # Legacy ColBERT only when gpu_enabled AND colbert_available
    if settings.gpu_enabled and colbert_available():
        return "colbert"
    # CPU default: BM25+FAISS (reliable, zero AVX2 requirement)
    return "bm25_faiss"


def bootstrap_seed_corpus(settings: Settings | None = None) -> int:
    """Index offline domain knowledge paragraphs on first run."""
    settings = settings or get_settings()
    registry = _load_registry(settings, settings.colbert_collection)
    if registry:
        return len(registry)

    from ..domain import knowledge

    evidence: list[Evidence] = []
    for name, props in list(knowledge.RAW_MATERIALS.items())[:40]:
        role = props.get("role", "material")
        snippet = f"{name}: role={role}"
        if props.get("cas_no"):
            snippet += f", CAS={props['cas_no']}"
        evidence.append(
            Evidence(
                source="seed",
                identifier=f"seed:{name}",
                title=name,
                snippet=snippet,
                relevance=0.4,
            )
        )
    count = index_evidence(evidence, settings=settings)
    logger.info("Bootstrapped seed corpus: %s documents", count)
    return count


def rerank_candidates(
    query: str,
    candidates: list[Evidence],
    *,
    settings: Settings | None = None,
) -> tuple[list[Evidence], dict]:
    """Candidate-scoped rerank through the colbert_store stack (plan §5.1.1 stage 1).

    Unlike :func:`search`, which ranks the whole persisted registry, this
    reorders exactly the ``candidates`` given — the PageIndex stage-1 chunks
    for one query. In-memory only: no registry writes, no temp collections.

    Backend: the same ``rag.build_store()`` machinery :func:`search` falls
    back to when ragatouille is absent (the operative path in this repo —
    ragatouille is an optional dependency). When ragatouille *is* installed,
    the persistent ColBERT index remains available via :func:`search`; this
    function still uses the in-memory store so a per-query rerank stays
    side-effect-free. Returns ``(reordered, meta)`` with ``meta["applied"]``
    False (and the input order) on any failure — never raises.

    Naming (QA-16): "ColBERT" in this function name / the
    ``pageindex_colbert_rerank`` switch is a historical name, not the
    algorithm actually run. This function reranks via
    ``rag.build_store()``: CPU 下为 BM25+FAISS 重打分；GPU 下
    ``build_store()`` has no colbert/pylate branch and 回落 TF-IDF
    (falls back to TF-IDF) — true ColBERT late-interaction never runs
    (it only runs when ``colbert_store.search()`` is called directly).
    ``meta["backend"]`` records the declared backend name from
    :func:`active_backend` (``bm25_faiss`` / ``pylate`` / ``colbert``);
    callers must not infer the algorithm from the name.
    """
    meta: dict = {"applied": False, "backend": active_backend(settings), "reason": ""}
    if not candidates:
        meta["reason"] = "empty"
        return [], meta
    if len(candidates) <= 1:
        meta["reason"] = "single"
        return list(candidates), meta
    try:
        store = rag.build_store()
        store.ingest(list(candidates))
        scored = store.query_scored(query, k=len(candidates))
    except Exception as exc:
        logger.warning("colbert rerank_candidates failed (%s); keeping input order", exc)
        meta["reason"] = f"failed: {exc}"
        return list(candidates), meta
    by_id = {id(c): c for c in candidates}
    by_identifier: dict[str, list] = {}
    for c in candidates:
        by_identifier.setdefault(c.identifier or "", []).append(c)
    order: list[Evidence] = []
    seen: set[int] = set()

    def _match(ev: Evidence) -> Evidence | None:
        orig = by_id.get(id(ev))
        if orig is not None and id(orig) not in seen:
            return orig
        # Some stores copy Evidence on ingest; fall back to identifier match.
        for cand in by_identifier.get(ev.identifier or "", []):
            if id(cand) not in seen:
                return cand
        return None

    for _score, ev in scored:
        orig = _match(ev)
        if orig is not None:
            seen.add(id(orig))
            order.append(orig)
    # query_scored may drop zero-score docs; keep them at the tail in input order.
    order.extend(c for c in candidates if id(c) not in seen)
    meta["applied"] = True
    meta["reason"] = "ok"
    return order, meta
