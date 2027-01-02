"""Hybrid BM25 + vector retrieval for the knowledge base.

Combines BM25Okapi sparse (keyword) scoring with dense embedding (cosine)
similarity via weighted linear combination.  No external service required —
purely local.

Task 2.5: hybrid 检索——BM25 + vector 混合排序 + 端点 + 3 测试
Dim-3: hybrid_search_scored exposes per-channel scores for /api/kb/query-test.

Post-A′ #3: latency ring (p50/p95) + scan/p95-gated BM25 candidate prefilter
before cosine (in-process; **not** Qdrant; **not** session ``rag.BM25FAISSStore``).

Option A stage-2: when the ANN gate is on and embedding dim ≥
``kb_hybrid_ann_matrix_min_dim``, score the BM25 candidate subset with a
process-local float32 matmul (still no external vector DB). Sticky hysteresis
keeps the gate warm for a few queries after p95 cools.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

import numpy as np
from rank_bm25 import BM25Okapi

from ..config import get_settings
from ..domain.schemas import DocumentChunkResponse
from . import kb_index
from .errors import degrade_return
from .text_tokenize import tokenize as _tokenize  # P1-1: unified tokenizer

logger = logging.getLogger(__name__)

# Ring buffer of recent hybrid_search wall times (ms). Process-local only.
_LATENCY_MS: deque[float] = deque(maxlen=128)
_LATENCY_LOCK = threading.Lock()
# QA-08（2026-11-26 审查第二波 Q2）：上一次重排策略层的结果摘要
# （阈值/降级/过滤计数），与 _LAST_SCAN 同款进程内观测位。
# apply_rerank_policy 每次返回前刷新；fail-open 旁路（策略层异常）
# 不刷新，保留上一次成功策略的摘要。
_LAST_RERANK: dict[str, Any] = {
    "threshold": None,
    "final_threshold": None,
    "degraded": False,
    "threshold_dropped": 0,
    "threshold_kept": 0,
    "selected": 0,
    "explicit_scope_fallback": False,
    "fusion": None,
    "scale": 1.0,
}
# cap. ``truncated`` means the scan hit the cap (len == limit): more rows
# may exist beyond it, so recall may silently drop older chunks. Recorded
# on every scan that gets past the initial load (both branches), so the
# flag always reflects the most recent search, not a stale warning.
# Early returns before the scan (no chunks at all) leave it untouched.
_LAST_SCAN: dict[str, Any] = {"scanned": 0, "limit": 0, "truncated": False}
_LAST_ANN_ACTIVE = False
_LAST_ANN_MATRIX = False
_LAST_ANN_FAISS = False
_ANN_STREAK = 0
_ANN_STICKY_REMAINING = 0


@dataclass(frozen=True)
class ScoredChunk:
    """Chunk plus normalized retrieval scores for the query-test probe."""

    chunk: object
    bm25_score: float
    cosine_score: float
    hybrid_score: float


def reset_latency_stats() -> None:
    """Test helper — clear the in-process latency ring."""
    global _LAST_ANN_ACTIVE, _LAST_ANN_MATRIX, _LAST_ANN_FAISS, _ANN_STREAK, _ANN_STICKY_REMAINING
    with _LATENCY_LOCK:
        _LATENCY_MS.clear()
        _LAST_ANN_ACTIVE = False
        _LAST_ANN_MATRIX = False
        _LAST_ANN_FAISS = False
        _ANN_STREAK = 0
        _ANN_STICKY_REMAINING = 0


def record_hybrid_latency_ms(ms: float) -> None:
    try:
        v = float(ms)
    except (TypeError, ValueError):
        return
    if v < 0:
        return
    # P2-3: 跳过冷启动样本 —— 首次查询含 embedding 模型加载（实测 2700ms+），
    # 会污染 p95 导致 ANN gate 误触发。正常查询远低于此阈值。
    if v > 2000.0:
        return
    with _LATENCY_LOCK:
        _LATENCY_MS.append(v)


def last_scan_info() -> dict[str, Any]:
    """Copy of the last completed scan's cap diagnostics (see _LAST_SCAN)."""
    with _LATENCY_LOCK:
        return dict(_LAST_SCAN)


def last_rerank_meta() -> dict[str, Any]:
    """Copy of the last rerank-policy summary (see _LAST_RERANK)."""
    with _LATENCY_LOCK:
        return dict(_LAST_RERANK)


def resolve_hybrid_alpha(
    query: str,
    alpha: float | None = None,
    *,
    settings=None,
) -> float:
    """QA-09：BM25/向量权重 alpha 的唯一解析点（探针与生产共用）。

    ``alpha is None`` → 取 ``kb_hybrid_alpha``；调用方显式传入静态默认
    值（== ``kb_hybrid_alpha``）同样视为"未指定"，仍可动态调优——此前
    ``search_chunks_hybrid`` 在调 ``hybrid_search_scored`` 之前已把 alpha
    解析为静态值再显式传入，``hybrid_search_scored`` 内的动态分支
    （只在 ``alpha is None`` 时执行）在生产链路上永不可达。显式传入与
    默认不同的 alpha 则原样尊重（调用方覆盖）。

    动态规则（S-4，原 ``hybrid_search_scored`` 内联逻辑，原样迁移）：
    中文查询 +0.1（偏向量）、短查询（≤3 词）−0.15（偏 BM25）、长查询
    （≥10 词）+0.1（偏向量）；结果钳制到 [0, 1]。开关关时返回静态值。
    """
    settings = settings or get_settings()
    base = float(settings.kb_hybrid_alpha)
    if alpha is None:
        alpha = base
        dynamic = True
    else:
        dynamic = float(alpha) == base
    if dynamic and settings.dynamic_alpha_enabled:
        try:
            q = (query or "").strip()
            words = len(q.split())
            has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in q)
            if has_cjk:
                alpha = min(1.0, alpha + 0.1)
            elif words <= 3:
                alpha = max(0.0, alpha - 0.15)
            elif words >= 10:
                alpha = min(1.0, alpha + 0.1)
        except Exception:
            pass
    return float(alpha)


def hybrid_latency_stats() -> dict[str, Any]:
    """p50/p95 over the recent ring; empty → zeros."""
    with _LATENCY_LOCK:
        samples = list(_LATENCY_MS)
        ann = bool(_LAST_ANN_ACTIVE)
        matrix = bool(_LAST_ANN_MATRIX)
        faiss = bool(_LAST_ANN_FAISS)
        streak = int(_ANN_STREAK)
    if not samples:
        return {
            "n": 0,
            "p50_ms": None,
            "p95_ms": None,
            "ann_last": ann,
            "ann_matrix_last": matrix,
            "ann_faiss_last": faiss,
            "ann_streak": streak,
            "note": "persistent hybrid_search ≠ rag.BM25FAISSStore (session RAG)",
        }
    arr = np.asarray(samples, dtype=float)
    return {
        "n": int(arr.size),
        "p50_ms": round(float(np.percentile(arr, 50)), 2),
        "p95_ms": round(float(np.percentile(arr, 95)), 2),
        "ann_last": ann,
        "ann_matrix_last": matrix,
        "ann_faiss_last": faiss,
        "ann_streak": streak,
        "note": "persistent hybrid_search ≠ rag.BM25FAISSStore (session RAG)",
    }


def _should_use_ann_gate(*, corpus_n: int, settings) -> bool:
    """Gate on scan pressure, elevated p95, or sticky hysteresis after a fire."""
    scan_limit = max(1, int(settings.kb_search_scan_limit or 5000))
    near_cap = corpus_n >= int(scan_limit * 0.9)
    p95_thresh = float(settings.kb_hybrid_ann_gate_p95_ms or 800.0)
    stats = hybrid_latency_stats()
    p95 = stats.get("p95_ms")
    hot = p95 is not None and float(p95) >= p95_thresh and int(stats.get("n") or 0) >= 5
    with _LATENCY_LOCK:
        sticky = _ANN_STICKY_REMAINING > 0
    return bool(near_cap or hot or sticky)


def _ann_gate_base(*, corpus_n: int, settings) -> bool:
    """Pressure/p95 only (no sticky) — used to refresh hysteresis budget."""
    scan_limit = max(1, int(settings.kb_search_scan_limit or 5000))
    near_cap = corpus_n >= int(scan_limit * 0.9)
    p95_thresh = float(settings.kb_hybrid_ann_gate_p95_ms or 800.0)
    stats = hybrid_latency_stats()
    p95 = stats.get("p95_ms")
    hot = p95 is not None and float(p95) >= p95_thresh and int(stats.get("n") or 0) >= 5
    return bool(near_cap or hot)




def _to_response(c) -> DocumentChunkResponse:
    return DocumentChunkResponse(
        id=c.id,
        source_id=c.source_id,
        ord=c.ord,
        text=c.text,
        heading_path=c.heading_path or "",
        page=c.page_no,
        paragraph=c.paragraph_idx
        if c.paragraph_idx is not None
        else (c.meta or {}).get("paragraph_idx"),
        offset_start=c.offset_start
        if c.offset_start is not None
        else (c.meta or {}).get("offset_start"),
        offset_end=c.offset_end
        if c.offset_end is not None
        else (c.meta or {}).get("offset_end"),
        meta=c.meta,
    )


def _null_model_second_pass(
    chunks: list,
    indices: list[int],
    cosine_scores: np.ndarray,
    model_cols: set[str],
    query: str,
) -> None:
    """v25-fix: NULL-model chunk 第二遍（ANN-gate / 非 gate 路径共享）。

    legacy 行（embedding_model IS NULL）在第一遍中永远不会被打分
    （第一遍只处理 ``c.embedding_model == mname`` 的行，含矩阵路径），
    所以这里只处理 NULL-model 行，无需浮点哨兵。query 向量按模型预计算一次。

    v27 P1-7: 全 legacy 语料时 model_cols 为空 —— 回退当前默认模型，
    否则 query 向量根本不生成，向量通道静默失效。
    """
    from .rag import bge_query_prefix, embed_model_name

    null_idx = [i for i in indices if not getattr(chunks[i], "embedding_model", None)]
    if not null_idx:
        return
    if not model_cols:
        model_cols = {embed_model_name()}
    qv_by_model: dict[str, tuple[list[float], int]] = {}
    for mname in sorted(model_cols):
        vecs = kb_index._embed_texts([bge_query_prefix(mname) + query], mname)
        if not vecs or not vecs[0]:
            continue
        qv_by_model[mname] = (vecs[0], len(vecs[0]))
    for i in null_idx:
        c = chunks[i]
        for mname, (qv, dim) in qv_by_model.items():
            # U-2: comparable_embedding 返回 (ok, vec)，不再二次反序列化
            ok, cemb = kb_index.comparable_embedding(c, dim, mname)
            if ok and cemb:
                cosine_scores[i] = kb_index._dot(qv, cemb)
                break


def _cosine_on_indices(
    query: str,
    chunks: list,
    indices: list[int],
    cosine_scores: np.ndarray,
    *,
    use_matrix: bool = False,
    matrix_min_dim: int = 512,
) -> bool:
    """Fill cosine_scores only for ``indices`` (ANN / prefilter path).

    Returns True when the float32 matmul path was used for at least one model.
    """
    subset = [chunks[i] for i in indices]
    model_cols: set[str] = {
        c.embedding_model for c in subset if getattr(c, "embedding_model", None)
    }
    used_matrix = False
    for mname in sorted(model_cols):
        from .rag import bge_query_prefix

        vecs = kb_index._embed_texts([bge_query_prefix(mname) + query], mname)
        if not vecs or not vecs[0]:
            continue
        qv = vecs[0]
        dim = len(qv)
        if use_matrix and dim >= int(matrix_min_dim):
            if _cosine_matrix_for_model(qv, chunks, indices, cosine_scores, mname, dim):
                used_matrix = True
                continue
        for i in indices:
            c = chunks[i]
            if c.embedding_model == mname:
                # U-2: comparable_embedding 返回 (ok, vec)，不再二次反序列化
                ok, cemb = kb_index.comparable_embedding(c, dim, mname)
                if ok and cemb:
                    cosine_scores[i] = kb_index._dot(qv, cemb)
    # v25-fix: NULL-model 第二遍抽为共享函数（gate/非 gate 路径统一），
    # 与 comparable_embedding docstring 承诺对齐。
    _null_model_second_pass(chunks, indices, cosine_scores, model_cols, query)
    return used_matrix


def _cosine_matrix_for_model(
    qv: list[float],
    chunks: list,
    indices: list[int],
    cosine_scores: np.ndarray,
    mname: str,
    dim: int,
) -> bool:
    """Score comparable rows for one model via ``mat @ q`` (normalized vectors)."""
    rows: list[list[float]] = []
    valid: list[int] = []
    for i in indices:
        c = chunks[i]
        if c.embedding_model != mname:
            continue
        # U-2: comparable_embedding 返回 (ok, vec)，不再二次反序列化
        ok, emb = kb_index.comparable_embedding(c, dim, mname)
        if not ok or not emb or len(emb) != dim:
            continue
        rows.append(emb)
        valid.append(i)
    if not rows:
        return False
    mat = np.asarray(rows, dtype=np.float32)
    q = np.asarray(qv, dtype=np.float32)
    scores = mat @ q
    for i, s in zip(valid, scores):
        cosine_scores[i] = float(s)
    return True


def _faiss_vector_scores(
    query: str,
    settings,
    *,
    top_k: int,
    project_id: str | None,
    include_global: bool,
) -> dict[str, float] | None:
    """C-1: full-corpus ANN vector scores, ``{chunk_id: cosine}``.

    Searches each faiss model bucket with a query vector embedded by that
    bucket's model (same per-model rule as the brute-force path). Returns
    ``None`` on *any* failure — missing package, disabled setting, empty
    index, embedding failure — so the caller transparently falls back to
    the pre-C-1 path. Never raises.
    """
    try:
        if not settings.kb_ann_enabled:
            return None
        from .kb_ann import ensure_index
        from .kb_ann import search as ann_search
        from .rag import bge_query_prefix

        idx = ensure_index()
        if not idx.get("ready"):
            return None
        buckets = (idx.get("buckets") or {}).get("buckets", {})
        if not buckets:
            return None
        pool = max(
            top_k * 4,
            int(settings.kb_hybrid_ann_candidate_pool or 800),
        )
        # v18-20: 项目隔离查询时全局 ANN 命中被稀释 —— pool 放大 3 倍，
        # 确保项目过滤后仍有足够候选（否则向量通道名存实亡）。
        if project_id:
            pool = pool * 3
        out: dict[str, float] = {}
        for model in buckets:
            # C P2-1: 跳过 "" bucket —— embedding_model 为 NULL 的行混在
            # 默认模型 bucket 里，维度对但模型身份不明，cosine 是垃圾。
            # 这些行走暴力/keyword 兜底。
            if not model:
                continue
            vecs = kb_index._embed_texts(
                [bge_query_prefix(model) + query], model or None
            )
            if not vecs or not vecs[0]:
                continue
            hits = ann_search(model, vecs[0], pool)
            if not hits:
                continue
            for cid, score in hits:
                if cid not in out or score > out[cid]:
                    out[cid] = float(score)
        return out or None
    except Exception as exc:  # noqa: BLE001
        logger.debug("kb_ann vector path failed, falling back: %s", exc)
        return None


def apply_wiki_weight(
    combined: "np.ndarray",
    chunks: list,
    wiki_ids: set[str],
    weight: float,
) -> "np.ndarray":
    """Down-weight wiki chunks in fused scores (Batch 2, Q3=A).

    Wiki evidence competes below equal-relevance literature instead of being
    dropped by the retrieval gate. ``weight`` 1.0 (or empty wiki set) leaves
    scores untouched. Pure function — unit-testable without the store.
    """
    if weight == 1.0 or not wiki_ids:
        return combined
    out = combined.copy()
    for i, ch in enumerate(chunks):
        if getattr(ch, "source_id", "") in wiki_ids:
            out[i] = float(out[i]) * weight
    return out


def apply_rerank_policy(
    order: list[int],
    combined: Any,
    chunks: list,
    *,
    threshold: float = 0.2,
    degrade_factor: float = 0.7,
    degrade_floor: float = 0.3,
    mmr_lambda: float = 0.7,
    max_candidates: int = 200,
    top_k: int = 10,
    explicit_scope: bool = False,
    scale: float = 1.0,
    fusion: str | None = None,
) -> list[int]:
    """WeKnora 第一批 2.2：纯分数重排策略层（阈值 + 降级 + 保底 + MMR）。

    纯函数：不读 settings、不碰 DB。``order`` 须已按 combined 降序排好
    （门禁之后）；返回的是 ``order`` 的子集 / 重排，不改任何分数口径。

    关键：阈值作用于**按融合的理论上限归一化后**的 combined——
    weighted 融合的理论上限约 1（BM25 已按最大值归一化、cosine 在 0–1），
    RRF 融合的理论上限是 2 / (rrf_k + 1)（k=60 时约 0.0328，调用方
    以 ``scale`` 传入）。阈值直接作用于原始值会在 RRF 路径下清空一切；
    而除以 batch 最大值则会让最高分恒为 1.0，使降级与保底永远触发不了，
    因此不用 batch 最大值归一化。

    QA-08：每次调用把摘要写进模块级 ``_LAST_RERANK``（``last_rerank_meta()``
    读取）：阈值、降级后阈值、是否降级、阈值滤掉/保留条数、是否走
    explicit_scope 保底、fusion/scale。调用方（hybrid_search_scored）
    按 fusion 传不同的阈值（weighted 用 ``kb_rerank_threshold``，
    RRF 用 ``kb_rerank_threshold_rrf``）。
    """
    meta: dict[str, Any] = {
        "threshold": float(threshold),
        "final_threshold": float(threshold),
        "degraded": False,
        "threshold_dropped": 0,
        "threshold_kept": 0,
        "selected": 0,
        "explicit_scope_fallback": False,
        "fusion": fusion,
        "scale": float(scale) if scale else 1.0,
    }
    selected: list[int] = []
    try:
        if not order or top_k <= 0:
            return []
        if not scale or scale <= 0:
            scale = 1.0
            meta["scale"] = 1.0
        norm = {i: float(combined[i]) / scale for i in order}
        if max(norm.values()) <= 0.0:
            selected = list(order)
            meta["threshold_kept"] = len(selected)
            return selected

        def _filter(thr: float) -> list[int]:
            return [i for i in order if norm[i] >= thr]

        kept = _filter(threshold)
        # 降级重试：逐级乘 degrade_factor，直到地板为止（最多 10 级防浮点死循环）。
        thr = threshold
        for _ in range(10):
            if kept or thr <= degrade_floor:
                break
            thr = max(thr * degrade_factor, degrade_floor)
            kept = _filter(thr)
        meta["final_threshold"] = float(thr)
        meta["degraded"] = bool(thr < threshold)
        meta["threshold_kept"] = len(kept)
        meta["threshold_dropped"] = len(order) - len(kept)
        if not kept and explicit_scope:
            kept = [max(order, key=lambda i: norm[i])]
            meta["explicit_scope_fallback"] = True
            meta["threshold_kept"] = len(kept)
            meta["threshold_dropped"] = len(order) - len(kept)
        if not kept:
            return []

        pool = kept[: max(1, int(max_candidates))]
        if len(pool) <= 1:
            selected = pool
            return selected

        def _tokens(text: str) -> set[str]:
            try:
                return {t for t in _tokenize(text or "") if t}
            except Exception:  # noqa: BLE001 - fail-open: tokenize failure = no overlap
                return set()

        token_sets = {i: _tokens(getattr(chunks[i], "text", "") or "") for i in pool}
        picked: list[int] = []
        remaining = list(pool)
        while remaining and len(picked) < top_k:
            best_i: int | None = None
            best_val = float("-inf")
            for i in remaining:
                if picked:
                    sim = max(
                        (
                            len(token_sets[i] & token_sets[j])
                            / len(token_sets[i] | token_sets[j])
                            if (token_sets[i] | token_sets[j])
                            else 0.0
                        )
                        for j in picked
                    )
                else:
                    sim = 0.0
                val = mmr_lambda * norm[i] - (1.0 - mmr_lambda) * sim
                if val > best_val:
                    best_val = val
                    best_i = i
            assert best_i is not None
            picked.append(best_i)
            remaining.remove(best_i)
        selected = picked
        return selected
    finally:
        meta["selected"] = len(selected)
        with _LATENCY_LOCK:
            _LAST_RERANK.update(meta)


def hybrid_search_scored(
    query: str,
    top_k: int = 10,
    alpha: float | None = None,
    *,
    project_id: str | None = None,
    include_global: bool = True,
    explicit_scope: bool = False,
) -> list[ScoredChunk]:
    """BM25 + vector hybrid retrieval with bm25/cosine/hybrid scores retained.

    ``include_global`` only applies when ``project_id`` is set (ChunkStore
    semantics matching Hub source listing). When ``alpha`` is omitted, uses
    ``settings.kb_hybrid_alpha`` so the retrieval probe and recommend path share
    one knobs.

    When scan is near cap or recent p95 exceeds threshold (or sticky
    hysteresis), cosine is only computed on the top-N BM25 candidates. For
    embedding dim ≥ ``kb_hybrid_ann_matrix_min_dim``, that subset is scored
    with a process-local float32 matmul (Option A; still not Qdrant).
    """
    global _LAST_ANN_ACTIVE, _LAST_ANN_MATRIX, _LAST_ANN_FAISS, _ANN_STREAK, _ANN_STICKY_REMAINING
    settings = get_settings()
    # QA-09：alpha 解析走唯一共享函数（动态调优见 resolve_hybrid_alpha）。
    # 此前这里只在 alpha is None 时动态调优，而生产调用方（search_chunks_hybrid
    # / hybrid_search）总把静态默认值显式传入，动态分支永不可达。
    alpha = resolve_hybrid_alpha(query, alpha, settings=settings)
    if alpha < 0.0 or alpha > 1.0:
        raise ValueError(f"alpha must be in [0, 1], got {alpha}")

    if not kb_index.kb_enabled() or not (query or "").strip() or top_k <= 0:
        return []

    t0 = time.perf_counter()
    ann_active = False
    ann_matrix = False
    ann_base = False
    ann_faiss = False
    try:
        from ..db.chunk_store import get_chunk_store

        scan_limit = max(1, int(settings.kb_search_scan_limit or 5000))
        chunks = get_chunk_store().all_chunks(
            limit=scan_limit,
            project_id=project_id,
            include_global=include_global,
        )
        if not chunks:
            return []
        truncated = len(chunks) >= scan_limit
        with _LATENCY_LOCK:
            _LAST_SCAN.update(
                {"scanned": len(chunks), "limit": scan_limit, "truncated": truncated}
            )
        if truncated:
            logger.warning(
                "hybrid_search scan at cap: n=%d limit=%d project_id=%s "
                "include_global=%s — recall may truncate older chunks",
                len(chunks),
                scan_limit,
                project_id or "-",
                include_global,
            )

        # C-1: faiss ANN over the full vector corpus (bypasses the 5000 cap
        # for the vector half). Fail-open: None -> pre-C-1 brute-force path.
        faiss_scores = _faiss_vector_scores(
            query,
            settings,
            top_k=top_k,
            project_id=project_id,
            include_global=include_global,
        )
        ann_faiss = faiss_scores is not None
        if ann_faiss:
            have_ids = {c.id for c in chunks}
            extra_ids = [cid for cid in faiss_scores if cid not in have_ids]
            if extra_ids:
                extras = get_chunk_store().chunks_by_ids(
                    extra_ids,
                    project_id,
                    include_global=include_global,
                )
                if extras:
                    chunks = chunks + extras

        # v19-fix: 空 token 但有向量的 chunk 不丢弃（BM25 得 0，但 cosine 可得分）。
        # 否则向量再相关也搜不到 —— 静默召回损失。
        tokenized = [
            (c, t)
            for c, t in zip(chunks, (_tokenize(c.text) for c in chunks))
            if t or getattr(c, "embedding", None)
        ]
        if not tokenized:
            return []
        chunks = [c for c, _ in tokenized]
        corpus_tokens = [t for _, t in tokenized]
        n = len(chunks)

        bm25 = BM25Okapi(corpus_tokens)
        bm25_raw: np.ndarray = bm25.get_scores(_tokenize(query)).astype(float)

        ann_base = _ann_gate_base(corpus_n=n, settings=settings)
        ann_active = _should_use_ann_gate(corpus_n=n, settings=settings)
        cosine_scores = np.zeros(n, dtype=float)

        if ann_faiss:
            # C-1: exact ANN scores (IndexFlatIP over normalised vectors ==
            # brute-force cosine). Chunks absent from the faiss result keep 0.
            for i, c in enumerate(chunks):
                cosine_scores[i] = float(faiss_scores.get(c.id, 0.0) or 0.0)
        elif ann_active:
            pool = max(
                top_k * 4,
                int(settings.kb_hybrid_ann_candidate_pool or 800),
            )
            pool = min(pool, n)
            # Top-BM25 indices for cosine (keep zeros elsewhere → BM25-only for tail).
            # v29 Phase3 B-6: 双池 —— 空 token chunk（bm25=0）此前在 ANN gate 下
            # cosine 恒 0（静默召回损失）。现把零 token chunk 也纳入 cosine 池，
            # 用向量通道补召回。
            top_idx = np.argsort(-bm25_raw)[:pool].tolist()
            # 零 token 但有 embedding 的 chunk：bm25=0，纳入 cosine 池
            zero_token_idx = [
                i for i in range(n)
                if not corpus_tokens[i] and i not in top_idx
            ]
            if zero_token_idx:
                # 限制数量，避免池爆炸：最多补 pool 大小
                zero_token_idx = zero_token_idx[:pool]
                top_idx = top_idx + zero_token_idx
            matrix_min = int(
                settings.kb_hybrid_ann_matrix_min_dim or 512
            )
            ann_matrix = _cosine_on_indices(
                query,
                chunks,
                top_idx,
                cosine_scores,
                use_matrix=True,
                matrix_min_dim=matrix_min,
            )
        else:
            model_cols: set[str] = {
                c.embedding_model for c in chunks if getattr(c, "embedding_model", None)
            }
            for mname in sorted(model_cols):
                from .rag import bge_query_prefix

                vecs = kb_index._embed_texts([bge_query_prefix(mname) + query], mname)
                if not vecs or not vecs[0]:
                    continue
                qv = vecs[0]
                dim = len(qv)
                for i, c in enumerate(chunks):
                    if c.embedding_model == mname:
                        # U-2: comparable_embedding 返回 (ok, vec)，不再二次反序列化
                        ok, cemb = kb_index.comparable_embedding(c, dim, mname)
                        if ok and cemb:
                            cosine_scores[i] = kb_index._dot(qv, cemb)
            # v25-fix: 非 gate 路径也补 NULL-model 第二遍（v23 只修了 gate 路径）。
            _null_model_second_pass(chunks, list(range(len(chunks))), cosine_scores, model_cols, query)

        bm25_scores = bm25_raw.copy()
        bm25_max = float(bm25_scores.max()) if bm25_scores.size else 0.0
        if bm25_max > 0.0:
            bm25_scores = bm25_scores / bm25_max

        # v3 检索调优：cosine 按 embedding 模型分组归一化。
        # 不同模型的分数来自不同向量空间，不可比（如 MiniLM 对中文 query
        # 系统性偏低）；联合归一化会系统性压制某一语言的文档，导致 RRF/
        # weighted 融合失真。分组归一化后，每组分数为"在自己空间内相对
        # 最优的相似度"，组间可比。单模型语料只有一组，行为不变。
        # A-1 复核（2026-10-10）：曾尝试全局归一化，但导致 numeric recall@10
        # 1.0→0.9583 回归 —— 跨语言场景下英文 chunk 的 MiniLM 分数系统性偏低，
        # 分组归一化恰好补偿了这种偏差。恢复分组归一化。
        _model_groups: dict[str, list[int]] = {}
        for _i, _c in enumerate(chunks):
            _model_groups.setdefault(
                getattr(_c, "embedding_model", None) or "__none__", []
            ).append(_i)
        if len(_model_groups) > 1:
            for _idxs in _model_groups.values():
                _gmax = float(cosine_scores[_idxs].max()) if _idxs else 0.0
                if _gmax > 0.0:
                    cosine_scores[_idxs] = cosine_scores[_idxs] / _gmax
        else:
            cosine_max = float(cosine_scores.max()) if cosine_scores.size else 0.0
            if cosine_max > 0.0:
                cosine_scores = cosine_scores / cosine_max

        # P2 A/B: kb_hybrid_entity_boost —— 化学实体加成移到融合前。
        # legacy search_chunks 是 cosine 0-1 尺度上的加性 0.2/0.3；直接加到
        # RRF 融合分（~0.02）上会主导排序。此处对归一化分量（0-1 尺度）做
        # 加性 boost（与 legacy 同量级），再进融合，而非加到融合后的 RRF 分上。
        # 默认关，A/B 验证后再决定。
        if settings.kb_hybrid_entity_boost:
            try:
                qctx = kb_index._query_chem_context(query)
                if qctx["cas"] or qctx["formulas"] or qctx["smiles"] or qctx["products"]:
                    boosts = np.array(
                        [kb_index._entity_boost(c, qctx) for c in chunks],
                        dtype=float,
                    )
                    bm25_scores = bm25_scores + boosts
                    cosine_scores = cosine_scores + boosts
            except Exception:  # noqa: BLE001
                logger.debug("hybrid entity boost skipped (fail-open)", exc_info=True)

        # PageIndex 借鉴 A3: heading 粗召回 bonus —— "先读目录再定位"思想的
        # 非 agent 版本。chunk.heading_path 已入库但此前不参与排序（v1 注释）；
        # 对 distinct heading 做一次 in-process BM25（<10ms，无 LLM），命中
        # 章节的 chunk 在融合前加性 bonus。rerank 救不了没进候选集的 chunk，
        # 所以信号必须加在检索阶段。默认关，golden A/B 验证后再决定。
        if settings.kb_heading_boost:
            try:
                _h_paths = [c.heading_path or "" for c in chunks]
                _distinct = sorted({h for h in _h_paths if h.strip()})
                if _distinct:
                    _h_tokens = [_tokenize(h) for h in _distinct]
                    _h_bm25 = BM25Okapi(_h_tokens)
                    _q_tokens = _tokenize(query)
                    _h_scores = _h_bm25.get_scores(_q_tokens)
                    _h_map = dict(zip(_distinct, _h_scores))
                    _hmax = max(_h_scores) if len(_h_scores) else 0.0
                    if _hmax > 0.0:
                        _boosts = np.array(
                            [(_h_map.get(h, 0.0) / _hmax) for h in _h_paths],
                            dtype=float,
                        )
                        _w = settings.kb_heading_boost_weight
                        bm25_scores = bm25_scores + _boosts * _w
                        cosine_scores = cosine_scores + _boosts * _w
            except Exception:  # noqa: BLE001
                logger.debug("hybrid heading boost skipped (fail-open)", exc_info=True)

        fusion = (settings.kb_hybrid_fusion or "weighted").strip().lower()
        if fusion == "rrf":
            # Wave D: Reciprocal Rank Fusion (k=60). Scores stored as RRF mass
            # for hybrid_score; channel scores remain normalized BM25/cosine.
            rrf_k = 60.0
            bm25_rank = np.argsort(-bm25_scores)
            cos_rank = np.argsort(-cosine_scores)
            bm25_pos = {int(idx): rank for rank, idx in enumerate(bm25_rank)}
            cos_pos = {int(idx): rank for rank, idx in enumerate(cos_rank)}
            combined = np.zeros(n, dtype=float)
            for i in range(n):
                combined[i] = 1.0 / (rrf_k + bm25_pos[i] + 1) + 1.0 / (
                    rrf_k + cos_pos[i] + 1
                )
        else:
            combined = alpha * bm25_scores + (1.0 - alpha) * cosine_scores

        # Batch 2 (Q3=A): wiki admission with down-weight. The gate no longer
        # drops wiki chunks when wiki_retrieval_enabled; they rank below
        # equal-relevance literature by wiki_evidence_weight.
        if getattr(settings, "wiki_retrieval_enabled", False):
            try:
                from .kb_retrieval_gate import wiki_source_ids

                combined = apply_wiki_weight(
                    combined,
                    chunks,
                    wiki_source_ids(),
                    float(getattr(settings, "wiki_evidence_weight", 1.0) or 1.0),
                )
            except Exception:  # noqa: BLE001 - fail-open: weight skipped
                logger.debug("hybrid wiki weight skipped (fail-open)", exc_info=True)

        # 批 5-4：lint-flagged 页的影子 chunk 降权或排除（直到 flag 清除）。
        # downweight 再乘 wiki_flagged_weight；exclude 置 0（并在下方的
        # 空结果 fallback 里同样排除，避免 fallback 把已排除的块捞回来）。
        # off（默认）时零成本：不查 flag、不动分数。
        _flagged_mode = (getattr(settings, "wiki_flagged_mode", "off") or "off").strip().lower()
        _flagged_ids: set[str] = set()
        if _flagged_mode in ("downweight", "exclude"):
            try:
                from .wiki.retrieve import flagged_wiki_source_ids

                _flagged_ids = flagged_wiki_source_ids()
            except Exception:  # noqa: BLE001 - fail-open: flagged handling skipped
                logger.debug("hybrid flagged wiki lookup skipped (fail-open)", exc_info=True)
            if _flagged_ids:
                if _flagged_mode == "exclude":
                    for i, ch in enumerate(chunks):
                        if getattr(ch, "source_id", "") in _flagged_ids:
                            combined[i] = 0.0
                else:
                    _fw = float(getattr(settings, "wiki_flagged_weight", 0.5) or 0.5)
                    for i, ch in enumerate(chunks):
                        if getattr(ch, "source_id", "") in _flagged_ids:
                            combined[i] = float(combined[i]) * _fw

        order = [i for i in range(n) if float(combined[i]) > 0.0]
        order.sort(key=lambda i: float(combined[i]), reverse=True)

        from_fallback = False
        if not order:
            # v7: fallback 按 token 交集大小排序（此前按全≤0 的 combined 排，无意义）。
            qtoks = set(_tokenize(query))
            _overlap = [(len(qtoks & set(corpus_tokens[i])), i) for i in range(n)]
            _overlap = [(ov, i) for ov, i in _overlap if ov > 0]
            if _flagged_mode == "exclude" and _flagged_ids:
                _overlap = [
                    (ov, i)
                    for ov, i in _overlap
                    if getattr(chunks[i], "source_id", "") not in _flagged_ids
                ]
            _overlap.sort(reverse=True)
            order = [i for _, i in _overlap]
            from_fallback = True

        # Corpus quality gate (blocked origin_url / garbage / wiki) — shared by
        # Hub retrieval probe and recommend hybrid fuse. Fills top_k after drops.
        from .kb_retrieval_gate import gate_chunk_indices

        order = gate_chunk_indices(chunks, order, top_k=top_k)

        # WeKnora 第一批 2.2：重排策略层。v7 fallback 路径旁路（不把已降级
        # 路径再降级一遍）；策略层异常 fail-open 回门禁后原 order。
        # QA-08：分 fusion 给阈值（weighted 用 kb_rerank_threshold，
        # RRF 用 kb_rerank_threshold_rrf，见 config 注释的金标校准）；
        # 策略摘要（过滤条数/是否降级）由 apply_rerank_policy 写进
        # _LAST_RERANK，本函数取一份记入检索日志（见 finally）。
        rerank_meta: dict[str, Any] | None = None
        if getattr(settings, "kb_rerank_enabled", True) and not from_fallback:
            try:
                # RRF 理论上限 2 / (k + 1)，k=60；weighted 理论上限约 1。
                _scale = (2.0 / 61.0) if fusion == "rrf" else 1.0
                _thr = (
                    float(settings.kb_rerank_threshold_rrf)
                    if fusion == "rrf"
                    else float(settings.kb_rerank_threshold)
                )
                order = apply_rerank_policy(
                    order,
                    combined,
                    chunks,
                    threshold=_thr,
                    degrade_factor=float(settings.kb_rerank_degrade_factor),
                    degrade_floor=float(settings.kb_rerank_degrade_floor),
                    mmr_lambda=float(settings.kb_mmr_lambda),
                    max_candidates=int(settings.kb_rerank_max_candidates),
                    top_k=top_k,
                    explicit_scope=bool(explicit_scope),
                    scale=_scale,
                    fusion=fusion,
                )
                rerank_meta = last_rerank_meta()
            except Exception:  # noqa: BLE001 - fail-open: policy never blocks retrieval
                logger.debug("hybrid rerank policy skipped (fail-open)", exc_info=True)

        return [
            ScoredChunk(
                chunk=chunks[i],
                bm25_score=round(float(bm25_scores[i]), 6),
                cosine_score=round(float(cosine_scores[i]), 6),
                hybrid_score=round(float(combined[i]), 6),
            )
            for i in order
        ]
    except Exception as exc:
        return degrade_return(logger, exc, "hybrid search scored failed", [])
    finally:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        record_hybrid_latency_ms(elapsed_ms)
        # v29 Phase4: per-query 检索日志 —— query→候选数→各通道 top 分数→耗时。
        # 问题定位从小时级降到分钟级。DEBUG 级别避免生产日志爆炸。
        _loc = locals()
        def _top(name: str) -> float:
            try:
                arr = _loc.get(name)
                return round(float(np.max(arr)), 4) if arr is not None else 0.0
            except Exception:
                return 0.0
        logger.debug(
            "hybrid_search query=%r n=%d top_bm25=%.4f top_cosine=%.4f top_hybrid=%.4f "
            "fusion=%s ann=%s rerank=%s elapsed_ms=%.1f",
            (query or "")[:80],
            _loc.get("n", 0),
            _top("bm25_scores"),
            _top("cosine_scores"),
            _top("combined"),
            (settings.kb_hybrid_fusion or "weighted"),
            _loc.get("ann_active", False),
            _loc.get("rerank_meta"),
            elapsed_ms,
        )
        # v29 Phase4: 慢查询告警 —— 单次超 2s 打 warning
        _slow_ms = float(getattr(settings, "kb_hybrid_slow_query_ms", 2000) or 2000)
        if elapsed_ms > _slow_ms:
            logger.warning(
                "hybrid_search 慢查询: query=%r elapsed_ms=%.1f > %.0fms n=%d ann=%s",
                (query or "")[:80],
                elapsed_ms,
                _slow_ms,
                _loc.get("n", 0),
                _loc.get("ann_active", False),
            )
        sticky_budget = int(
            settings.kb_hybrid_ann_sticky_queries or 3
        )
        with _LATENCY_LOCK:
            _LAST_ANN_ACTIVE = ann_active
            _LAST_ANN_MATRIX = ann_matrix
            _LAST_ANN_FAISS = ann_faiss
            if ann_active:
                _ANN_STREAK += 1
            else:
                _ANN_STREAK = 0
            if ann_base:
                _ANN_STICKY_REMAINING = max(0, sticky_budget)
            elif _ANN_STICKY_REMAINING > 0:
                _ANN_STICKY_REMAINING -= 1


def hybrid_search(
    query: str,
    top_k: int = 10,
    alpha: float | None = None,
    *,
    project_id: str | None = None,
    include_global: bool = True,
) -> list[DocumentChunkResponse]:
    """BM25 + vector hybrid retrieval over the persistent KB chunk store.

    Returns the unscored DocumentChunkResponse list. ``alpha`` defaults to
    ``kb_hybrid_alpha``; ``project_id``/``include_global`` filter the corpus.

    Note: this is **not** the session-level ``rag.BM25FAISSStore`` used by chat.
    """
    # QA-09：wrapper 只在 alpha 省略时补静态默认值（旧行为）；动态调优
    # 由下游 hybrid_search_scored 内的 resolve_hybrid_alpha 统一做——
    # 它把"显式传入静态默认值"也视为未指定，故生产链路与探针共用同一
    # 解析函数，wrapper 在此提前解析会改变传给 scored 的观测值。
    if alpha is None:
        alpha = get_settings().kb_hybrid_alpha
    if alpha < 0.0 or alpha > 1.0:
        raise ValueError(f"alpha must be in [0, 1], got {alpha}")

    if not kb_index.kb_enabled() or not (query or "").strip() or top_k <= 0:
        return []

    try:
        scored = hybrid_search_scored(
            query,
            top_k=top_k,
            alpha=alpha,
            project_id=project_id,
            include_global=include_global,
        )
        responses = [_to_response(s.chunk) for s in scored]
        # S-1: 跨语言扩展 —— 中文查询翻译为英文并行检索，结果融合
        try:
            responses = _augment_with_crosslingual(query, responses, top_k,
                                                   alpha, project_id, include_global)
        except Exception:
            pass
        # 结构相似搜索增强：查询含 SMILES 时并入结构索引结果（fail-open）
        try:
            responses = _augment_with_structure_search(
                query, responses, top_k, project_id, include_global)
        except Exception:
            pass
        # S-6: 无结果时 LLM 改写查询重试一次
        if not responses and get_settings().query_rewrite_on_empty_enabled:
            try:
                responses = _retry_with_rewritten_query(
                    query, top_k, alpha, project_id, include_global)
            except Exception:
                pass
        return responses
    except Exception as exc:
        return degrade_return(logger, exc, "hybrid search failed", [])


def _retry_with_rewritten_query(query: str, top_k: int, alpha: float,
                                project_id: str | None,
                                include_global: bool) -> list:
    """S-6: LLM 改写查询（同义词/上位词）重试。fail-open。"""
    try:
        from . import llm as _llm
        prompt = (
            "将以下检索查询改写为更通用的表达（同义词替换、术语泛化），"
            "只输出改写后的查询，不要解释：\n" + (query or "")
        )
        rewritten = _llm._call_with_deadline(
            lambda: _llm.call_llm(prompt), 15.0,
        )
        if not rewritten:
            return []
        rewritten = str(rewritten).strip().strip('"').strip()
        if not rewritten or rewritten == query.strip():
            return []
        scored = hybrid_search_scored(
            rewritten, top_k=top_k, alpha=alpha,
            project_id=project_id, include_global=include_global,
        )
        return [_to_response(s.chunk) for s in scored]
    except Exception:
        return []


def _augment_with_crosslingual(query: str, responses: list, top_k: int,
                               alpha: float, project_id: str | None,
                               include_global: bool) -> list:
    """S-1: 中文查询翻译为英文，并行检索后融合（去重）。fail-open。"""
    settings = get_settings()
    if not settings.crosslingual_expand_enabled:
        return responses
    # 仅中文查询触发
    if not any('\u4e00' <= ch <= '\u9fff' for ch in (query or "")):
        return responses
    try:
        from .query_translate import translate_query_zh_to_en
        en_query = translate_query_zh_to_en(query)
        if not en_query or en_query.strip() == query.strip():
            return responses
        # 英文查询并行检索
        en_scored = hybrid_search_scored(
            en_query, top_k=top_k, alpha=alpha,
            project_id=project_id, include_global=include_global,
        )
        seen_ids = {getattr(r, "id", None) for r in responses}
        for s in en_scored:
            resp = _to_response(s.chunk)
            cid = getattr(resp, "id", None)
            if cid not in seen_ids:
                seen_ids.add(cid)
                responses.append(resp)
                if len(responses) >= top_k:
                    break
    except Exception:
        pass
    return responses[:top_k]


def _augment_with_structure_search(query: str, responses: list,
                                   top_k: int,
                                   project_id: str | None = None,
                                   include_global: bool = True) -> list:
    """查询含 SMILES 时，用 Tanimoto 相似搜索补充结果（去重后截断 top_k）。

    KB26-01: 结构索引本身无项目维度，命中 chunk 必须经
    ``chunks_by_ids(project_id=..., include_global=...)`` 回查过滤，
    与 faiss extras 路径同口径——否则带 project_id 的 hybrid_search
    只要查询含 SMILES 就会并入其他项目的 chunk 全文。
    """
    from .chem_extract import extract_smiles
    from .structure_index import search_similar_structures, rdkit_available
    if not rdkit_available():
        return responses
    smiles_list = extract_smiles(query or "")
    if not smiles_list:
        return responses
    seen_ids = {getattr(r, "id", None) for r in responses}
    extra = []
    for s in smiles_list[:2]:  # 最多取 2 个 SMILES
        smi = s.get("canonical") or s.get("raw")
        if not smi:
            continue
        for hit in search_similar_structures(smi, threshold=0.7, limit=5):
            if hit["chunk_id"] not in seen_ids:
                seen_ids.add(hit["chunk_id"])
                extra.append(hit)
    if not extra:
        return responses
    # 将结构命中转为 response（需查 chunk 文本）
    try:
        from ..db.chunk_store import get_chunk_store
        store = get_chunk_store()
        chunk_ids = [h["chunk_id"] for h in extra]
        chunks = {
            c.id: c
            for c in store.chunks_by_ids(
                chunk_ids, project_id, include_global=include_global
            )
        }
        for hit in extra:
            chunk = chunks.get(hit["chunk_id"])
            if chunk:
                responses.append(_to_response(chunk))
    except Exception:
        pass
    return responses[:top_k]
