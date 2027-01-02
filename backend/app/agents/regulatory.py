"""Read-only regulatory agent (方案 §5.6).

Four tools, all strictly read-only: they query the substance database, run the
GB 30000 engine in-memory, or retrieve KB evidence. Nothing here inserts,
updates or deletes any row — in particular no locked classification, no
document and no release state is ever touched. The agent never persists a
classification result (``service.persist`` is deliberately not called).

Intents: ``substance`` (look up one substance's classifications + sources),
``explain`` (explain a composition's classification from its trace),
``substitute`` (lower-hazard replacements for the worst contributors),
``standard`` (GB / national-standard Q&A from KB evidence restricted to
regulatory sources), ``auto`` (keyword routing).
"""
from __future__ import annotations

import re
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..db.models_regulatory import SubstanceClassificationRow, SubstanceRow
from ..services.plm.ghs.model import severity
from ..services.plm.regulatory import cas as cas_mod
from ..services.plm.regulatory.source_priority import effective

_CAS_RE = re.compile(r"\d{2,7}-\d{2}-\d")
# KB evidence counts as a regulatory source when its title / snippet mentions one of these.
_REGULATORY_PATTERNS = ("GB", "GB/T", "GBZ", "国标", "法规", "标准", "化学品安全", "GHS", "危险化学品",
                        "安全技术说明书", "SDS", "分类", "标签")
_SUBSTANCE_STOPWORDS = ("查一下", "查询", "查找", "请问", "的分类", "分类是什么", "有哪些危害", "危害",
                        "物质", "化学品", "是什么", "？", "?", "，", ",", "。", "、", "的", "一下")

# Contributors this severe (category 2 or worse) are substitution targets.
_SEVERE_THRESHOLD = severity("2")


def _classification_dicts(rows: list[SubstanceClassificationRow]) -> list[dict[str, Any]]:
    return [{"hazard_class": r.hazard_class, "category": r.category, "h_code": r.h_code, "source": r.source,
             "is_minimum": r.is_minimum, "locked": r.locked_at is not None} for r in effective(rows)]


def _substance_filter(query: str):
    """Stage 5 / SR-100: the lookup filter, shared by the list and the
    count so the page's total can never disagree with its rows."""
    q = (query or "").strip()
    if not q:
        return None
    norm = cas_mod.normalize(q)
    if norm:
        return SubstanceRow.cas_no == norm
    # Escape LIKE wildcards: a query of "%" / "_" is literal text, not a
    # pattern that matches the whole library (审核批1#21).
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    like = f"%{escaped}%"
    return or_(SubstanceRow.name_zh.like(like, escape="\\"),
               SubstanceRow.name_en.ilike(like, escape="\\"))


def count_substances(session: Session, query: str) -> int:
    """Total matches for the lookup filter, without the row payload."""
    cond = _substance_filter(query)
    if cond is None:
        return 0
    return session.execute(select(func.count()).select_from(SubstanceRow).where(cond)).scalar_one()


def lookup_substance(session: Session, query: str, limit: int = 10) -> list[dict[str, Any]]:
    """Substance classifications + sources (same query logic as GET /api/plm/substances)."""
    cond = _substance_filter(query)
    if cond is None:
        return []
    if cas_mod.normalize((query or "").strip()):
        stmt = select(SubstanceRow).where(cond).limit(limit)
    else:
        stmt = (select(SubstanceRow)
                .where(cond)
                .order_by(SubstanceRow.hazardous_catalog_no.is_(None), SubstanceRow.name_zh)
                .limit(limit))
    subs = session.execute(stmt).scalars().all()
    return _substance_dicts(session, subs)


def _substance_dicts(session: Session, subs: list[SubstanceRow]) -> list[dict[str, Any]]:
    if not subs:
        return []
    ids = [s.id for s in subs]
    cls_rows = session.execute(
        select(SubstanceClassificationRow).where(SubstanceClassificationRow.substance_id.in_(ids))).scalars().all()
    by_sub: dict[str, list] = {}
    for r in cls_rows:
        by_sub.setdefault(r.substance_id, []).append(r)
    return [{"id": s.id, "cas_no": s.cas_no, "name_zh": s.name_zh, "name_en": s.name_en,
             "hazardous_catalog_no": s.hazardous_catalog_no, "highly_toxic": s.highly_toxic,
             "precursor_control": s.precursor_control, "explosive_precursor": s.explosive_precursor,
             "classifications": _classification_dicts(by_sub.get(s.id, []))} for s in subs]


def _norm_name(name: str) -> str:
    return " ".join((name or "").split()).casefold()


def _exact_candidate(session: Session, name: str,
                     cas_no: str | None) -> tuple[dict[str, Any] | None, str]:
    """Verify a substitution candidate's identity by exact CAS or exact name.

    Returns ``(row, "exact")`` only for an unambiguous exact match. A fuzzy
    substring hit is reported as ``fuzzy_only`` and never used as evidence —
    it may be a different substance entirely (审核批1#21). Duplicate exact
    names are ``ambiguous``: picking one row would be arbitrary endorsement.
    """
    cas = cas_mod.normalize(cas_no) if cas_no else cas_mod.normalize((name or "").strip())
    if cas_no and not cas:
        return None, "not_found"  # supplied CAS is not a valid CAS RN: unverifiable
    if cas:
        subs = session.execute(
            select(SubstanceRow).where(SubstanceRow.cas_no == cas)).scalars().all()
        if len(subs) == 1:
            return _substance_dicts(session, subs)[0], "exact"
        return None, "ambiguous" if subs else "not_found"
    norm = _norm_name(name)
    if not norm:
        return None, "not_found"
    subs = session.execute(select(SubstanceRow).where(or_(
        func.lower(SubstanceRow.name_zh) == norm,
        func.lower(SubstanceRow.name_en) == norm))).scalars().all()
    # Re-check in Python: DB lower() and casefold() disagree on some Unicode,
    # and only a true exact (modulo case/whitespace) name may endorse.
    subs = [s for s in subs if norm in (_norm_name(s.name_zh), _norm_name(s.name_en))]
    if len(subs) == 1:
        return _substance_dicts(session, subs)[0], "exact"
    if len(subs) > 1:
        return None, "ambiguous"
    return None, "fuzzy_only" if lookup_substance(session, name, limit=1) else "not_found"


def _substitution_verdict(target_hazards: list[dict[str, Any]],
                          row: dict[str, Any]) -> tuple[str, str]:
    """Judge an exactly-matched candidate against the target's hazards.

    ``lower`` requires evidence: classification records exist, no new hazard
    class is introduced (category numbers are not comparable across classes),
    every candidate class is strictly less severe than the target's same
    class, and no high-toxicity flag / minimum-category floor undermines the
    comparison. No classification record means ``unknown`` — an empty record
    is as likely a data gap as an assessed non-classification, so it never
    supports a "safer" claim (审核批1#21).
    """
    if row.get("highly_toxic"):
        return "comparable", "候选物带剧毒标记，不判定为危害更低，不建议替换。"
    cand_hazards = row["classifications"]
    if not cand_hazards:
        return "unknown", "物质库中无该候选物的分类记录，无法判定其危害（空记录可能是数据缺口），不宣称更安全，替换前需法规专员评估。"
    target_by_class: dict[str, int] = {}
    for h in target_hazards:
        hc = h.get("hazard_class") or ""
        target_by_class[hc] = min(target_by_class.get(hc, 99), severity(h.get("category") or ""))
    new_classes = sorted({h.get("hazard_class") or "" for h in cand_hazards} - set(target_by_class))
    if new_classes:
        return "comparable", (f"候选物引入目标组分没有的新增危害类（{'、'.join(new_classes)}），"
                              "跨危害类的类别数字不可比，不判定为危害更低。")
    for h in cand_hazards:
        if severity(h.get("category") or "") <= target_by_class[h.get("hazard_class") or ""]:
            return "comparable", "候选物在某一危害类上的分类不低于目标组分，不建议替换。"
    if any(h.get("is_minimum") for h in cand_hazards):
        return "unknown", "候选物的分类为最低分类（实际类别可能更严重），无法判定危害更低，替换前需法规专员评估。"
    return "lower", "精确匹配物质的分类在目标组分已有危害类上均严格更低，且无新增危害类。"


def explain_classification(session: Session, components: list[dict[str, Any]],
                           properties: dict[str, Any] | None = None) -> dict[str, Any]:
    """Classify a composition and explain each outcome from the engine trace (in-memory only)."""
    from ..services.plm.ghs import service

    result, _built = service.build_and_classify(session, components, properties or {}, cached=True)
    response = service.to_response(session, result, cached=True)
    explanations = [{
        "hazard_class": t.hazard_class, "outcome": t.outcome, "rule": t.rule, "standard_ref": t.standard_ref,
        "explanation": t.explanation,
        "contributors": [{"name": c.name, "cas": c.cas, "pct": c.pct, "category": c.category, "note": c.note}
                         for c in t.contributors],
        "numbers": t.numbers,
    } for t in result.trace]
    if result.classified:
        outcomes = "、".join(f"{h.hazard_class} {h.category}（{','.join(h.h_codes) or '无 H 编码'}）"
                             for h in result.hazards)
        summary = f"该配方按 GB 30000 分类为：{outcomes}。信号词：{result.signal_word or '无'}。"
    else:
        summary = "该配方按 GB 30000 未分类为危险化学品。"
    if result.data_gaps:
        summary += f" 数据缺口 {len(result.data_gaps)} 项：" + "；".join(g.message for g in result.data_gaps[:3])
    return {"classification": response, "explanations": explanations,
            "data_gaps": [{"code": g.code, "hazard_class": g.hazard_class, "message": g.message,
                           "severity": g.severity} for g in result.data_gaps],
            "summary": summary}


def suggest_substitutions(session: Session, components: list[dict[str, Any]],
                          properties: dict[str, Any] | None = None, limit: int = 5) -> dict[str, Any]:
    """Lower-hazard replacements for the composition's worst contributors.

    Candidates come from the chemist-rules table only (``allow_llm=False``:
    deterministic, no external call). Each candidate is verified against the
    substance database by exact CAS / exact name only (fuzzy substring hits
    never endorse), and counts as ``lower`` only with classification records
    that are strictly less severe in every shared hazard class and introduce
    no new hazard class. Candidates absent from the database, matched only
    fuzzily, ambiguously named, or without classification records are
    reported as ``unknown`` — never claimed safer without evidence.
    """
    from ..services.llm_alternatives import fetch_llm_alternatives
    from ..services.plm.ghs import service

    result, built = service.build_and_classify(session, components, properties or {}, cached=True)
    response = service.to_response(session, result, cached=True)

    # Worst contributors: components with a category-2-or-worse hazard, ranked by severity then share.
    roles = {str(c.get("name") or ""): c.get("role") for c in components}
    targets = []
    for comp in built.components:
        if not comp.hazards:
            continue
        worst = min(severity(h.category) for h in comp.hazards)
        if worst <= _SEVERE_THRESHOLD:
            targets.append({"component": comp, "worst": worst})
    targets.sort(key=lambda t: (t["worst"], -t["component"].pct))
    targets = targets[: max(1, limit)]

    suggestions = []
    for t in targets:
        comp = t["component"]
        target_hazards = [{"hazard_class": h.hazard_class, "category": h.category, "h_code": h.h_code,
                           "source": h.source} for h in comp.hazards]
        cands = fetch_llm_alternatives(material=comp.name, role_hint=roles.get(comp.name),
                                       limit=3, known_names=[c.get("name") or "" for c in components],
                                       allow_llm=False).get("llm") or []
        alternatives = []
        for cand in cands:
            name = cand.get("name") or ""
            row, match = _exact_candidate(session, name, cand.get("cas_no") or cand.get("cas"))
            if row is None:
                verdict = "unknown"
                note = {
                    "fuzzy_only": "物质库中仅有名称模糊相近的物质，未精确匹配到该候选物，不以其他物质的分类背书，替换前需法规专员评估。",
                    "ambiguous": "物质库中有多个同名物质，无法确定候选物身份，不任选其一背书，替换前需法规专员评估。",
                }.get(match, "该候选物不在物质库中，未验证其危害，替换前需法规专员评估。")
                cand_hazards: list[dict[str, Any]] = []
            else:
                cand_hazards = row["classifications"]
                verdict, note = _substitution_verdict(target_hazards, row)
            alternatives.append({"name": name, "cas_no": row["cas_no"] if row else None,
                                 "verdict": verdict, "note": note,
                                 "classifications": cand_hazards,
                                 "rationale": cand.get("rationale") or "",
                                 "source": cand.get("source") or "chemist_rules"})
        suggestions.append({
            "target": {"name": comp.name, "cas": comp.cas, "pct": comp.pct, "hazards": target_hazards},
            "alternatives": alternatives,
        })
    return {"classification": response, "suggestions": suggestions,
            "data_gaps": [{"code": g.code, "message": g.message} for g in result.data_gaps],
            "summary": ("未找到类别 2 及以上的危害组分，无需替换。"
                        if not suggestions else
                        f"找到 {len(suggestions)} 个高危害组分（类别 2 及以上），共 {sum(len(s['alternatives']) for s in suggestions)} 个候选替代物。")}


def answer_standard_question(session: Session, question: str, k: int = 5) -> dict[str, Any]:
    """GB / national-standard Q&A: KB retrieval restricted to regulatory sources, extractive only.

    No LLM synthesis: the answer quotes the retrieved snippets with their
    source titles. When no regulatory source matches, it says so instead of
    answering from general documents.
    """
    try:
        from ..services.kb_index import retrieve_evidence

        evidence = retrieve_evidence(question, k=k, include_global=True)
    except Exception:  # noqa: BLE001 - KB unavailable: fail open with an explicit "not found" answer
        evidence = []
    reg = []
    for ev in evidence or []:
        hay = f"{ev.title or ''} {ev.snippet or ''} {ev.source or ''}"
        if any(p in hay for p in _REGULATORY_PATTERNS):
            reg.append({"title": ev.title, "snippet": ev.snippet, "source": ev.source,
                        "relevance": ev.relevance, "page": ev.page})
    if not reg:
        return {"evidence": [],
                "summary": "知识库中未找到与该问题相关的法规类文档（GB / 国标 / 法规 / 标准）。请提供法规文档编号（如 GB 30000.7）或联系法规专员。"}
    lines = [f"[{i + 1}] {e['title']}（{e['source'] or ''}）: {e['snippet']}" for i, e in enumerate(reg[:3])]
    return {"evidence": reg,
            "summary": "根据知识库中的法规类文档，相关内容如下：\n" + "\n".join(lines)}


def _extract_substance_query(question: str) -> str:
    m = _CAS_RE.search(question or "")
    if m:
        return m.group(0)
    q = question or ""
    for w in _SUBSTANCE_STOPWORDS:
        q = q.replace(w, "")
    return q.strip() or question


def ask(session: Session, *, question: str, intent: str = "auto",
        components: list[dict[str, Any]] | None = None,
        properties: dict[str, Any] | None = None, limit: int = 5) -> dict[str, Any]:
    """Route one regulatory question to the right read-only tool(s)."""
    q = (question or "").strip()
    if intent == "auto":
        if components and any(k in q for k in ("替代", "替换", "降低", "降危害", "更安全", "换成")):
            intent = "substitute"
        elif components and any(k in q for k in ("为什么", "解释", "依据", "分类", "怎么算", "如何判定", "判定")):
            intent = "explain"
        elif _CAS_RE.search(q) or any(k in q for k in ("物质", "CAS", "查一下", "查询")):
            intent = "substance"
        elif any(k in q for k in ("GB", "国标", "标准", "条款", "法规", "要求", "规定", "GHS", "标签")):
            intent = "standard"
        elif components:
            intent = "explain"
        else:
            intent = "standard"

    if intent == "substance":
        rows = lookup_substance(session, _extract_substance_query(q), limit=limit)
        if not rows:
            answer = f"物质库中未找到与“{q}”匹配的物质。请用 CAS 号（如 1330-20-7）重试，或确认物质名。"
        else:
            parts = []
            for r in rows:
                cls = r["classifications"]
                desc = ("无分类记录（无法判定是否未分类）" if not cls else "、".join(
                    f"{c['hazard_class']} {c['category']}（{c['h_code'] or ''}，来源：{c['source']}）" for c in cls))
                parts.append(f"{r['name_zh'] or r['name_en']}（CAS {r['cas_no'] or '无'}）：{desc}")
            answer = "；".join(parts)
        return {"intent": intent, "question": question, "answer": answer, "tools_used": ["lookup_substance"],
                "evidence": rows}

    if intent == "explain":
        if not components:
            return {"intent": intent, "question": question, "answer": "解释分类需要提供配方组分（components）。",
                    "tools_used": ["explain_classification"], "evidence": []}
        out = explain_classification(session, components, properties)
        return {"intent": intent, "question": question, "answer": out["summary"],
                "tools_used": ["explain_classification"], "evidence": out["explanations"],
                "classification": out["classification"], "data_gaps": out["data_gaps"]}

    if intent == "substitute":
        if not components:
            return {"intent": intent, "question": question, "answer": "给出降危害建议需要提供配方组分（components）。",
                    "tools_used": ["suggest_substitutions"], "evidence": []}
        out = suggest_substitutions(session, components, properties, limit=limit)
        return {"intent": intent, "question": question, "answer": out["summary"],
                "tools_used": ["suggest_substitutions"], "evidence": out["suggestions"],
                "classification": out["classification"], "suggestions": out["suggestions"],
                "data_gaps": out["data_gaps"]}

    # standard
    out = answer_standard_question(session, q, k=limit)
    return {"intent": intent, "question": question, "answer": out["summary"],
            "tools_used": ["answer_standard_question"], "evidence": out["evidence"]}
