"""SDS label-element consistency checks (形态 B 批 5, sdsconv 规则借鉴).

Pure deterministic rules over the structured label elements of an SDS /
label draft — no Rust core, no copied code; the rule *ideas* (H/P validity,
H ↔ pictogram ↔ signal-word consistency, CAS check digit, component-row
alignment) are re-implemented against FormuNex's own bundled data:

* H/P code validity uses the bundled GB 30000 statement lists
  (``resources/regulatory/hazard_statements.json`` /
  ``precaution_statements.json``), the same lists the seed imports.
* H → pictogram / signal-word expectations are *derived* from the existing
  GHS engine tables (``regulatory.hazard_classes.HAZARD_CLASSES`` maps
  class+category → H code; ``ghs.label_elements`` maps class+category →
  pictogram / signal word), never a second hand-written mapping. An H code
  can come from several class/category pairs (H228 = flammable solid 1 or
  2), so expectations are possibility sets: a finding fires only when the
  draft is incompatible with *every* assignment.
* CAS validation reuses ``regulatory.cas.is_valid``.

Severity contract (先警告后拦截): deterministic errors — malformed or
unknown H/P codes, unknown pictogram codes, an unrecognised signal word,
CAS check-digit failures, out-of-range percentages — are ``error``;
consistency findings are ``warning``. The release gate decides what to do
with each level (warn mode records both, block mode fails on errors only);
this module never blocks anything by itself.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from .ghs.label_elements import H_TO_P, PICTOGRAM_NAMES, _pictogram, signal_word_for
from .regulatory.cas import is_valid as cas_is_valid
from .regulatory.hazard_classes import HAZARD_CLASSES

_RESOURCES = Path(__file__).resolve().parents[2] / "resources" / "regulatory"
_H_RE = re.compile(r"^H\d{3}[A-Z]?$")
_EUH_RE = re.compile(r"^EUH\d{3}$")
_P_RE = re.compile(r"^P\d{3}(\+P\d{3})*$")
_SIGNAL_WORDS = {"危险": "危险", "警告": "警告", "danger": "危险", "warning": "警告"}


@lru_cache(maxsize=1)
def _known_h_codes() -> frozenset[str]:
    data = json.loads((_RESOURCES / "hazard_statements.json").read_text(encoding="utf-8"))
    return frozenset(str(s["code"]).strip().upper() for s in data.get("statements") or [])


@lru_cache(maxsize=1)
def _known_p_codes() -> frozenset[str]:
    """Base P codes plus the combined forms the bundled list carries.

    The source list is messy (``P231+ P232``, embedded newlines, duplicate
    rows), so codes are whitespace-normalised and every combined code also
    registers its parts.
    """
    data = json.loads((_RESOURCES / "precaution_statements.json").read_text(encoding="utf-8"))
    out: set[str] = set()
    for s in data.get("statements") or []:
        code = re.sub(r"\s+", "", str(s.get("code") or "")).upper()
        if not _P_RE.match(code):
            continue
        out.add(code)
        out.update(code.split("+"))
    # The engine's own H→P table is authoritative for generated documents.
    for ps in H_TO_P.values():
        for p in ps:
            out.add(p)
            out.update(p.split("+"))
    return frozenset(out)


@lru_cache(maxsize=1)
def _h_expectations() -> dict[str, dict[str, frozenset]]:
    """H code → possible pictograms / signal words, from the engine tables."""
    pics: dict[str, set[str]] = {}
    words: dict[str, set[str | None]] = {}
    # Every assignment must carry the pictogram / a signal word for it to be
    # *required*; track the intersection alongside the union.
    pics_all: dict[str, set[str] | None] = {}
    for hc in HAZARD_CLASSES:
        for category, h in (hc.h_codes or {}).items():
            if not h:
                continue
            p = set(_pictogram(hc.code, category))
            pics.setdefault(h, set()).update(p)
            pics_all[h] = p if pics_all.get(h) is None else (pics_all[h] & p)  # type: ignore[operator]
            words.setdefault(h, set()).add(signal_word_for(hc.code, category))
    # STOT-SE category 3 is H335 and/or H336 depending on effect; the class
    # table carries one of them, so mirror the pair explicitly.
    for h in ("H335", "H336"):
        if h in pics:
            pics.setdefault("H336" if h == "H335" else "H335", set(pics[h]))
            words.setdefault("H336" if h == "H335" else "H335", set(words[h]))
            pics_all.setdefault("H336" if h == "H335" else "H335", set(pics_all[h] or set()))
    return {
        h: {
            "pictograms": frozenset(pics[h]),
            "pictograms_required": frozenset(pics_all.get(h) or set()),
            "signal_words": frozenset(words[h]),
        }
        for h in pics
    }


def _norm_codes(values: Any) -> list[str]:
    out = []
    for v in values or []:
        code = re.sub(r"\s+", "", str(v or "")).upper()
        if code:
            out.append(code)
    return out


def check_sds_consistency(
    *,
    h_codes: Any = None,
    p_codes: Any = None,
    pictograms: Any = None,
    signal_word: Any = None,
    components: Any = None,
) -> dict[str, Any]:
    """Check one SDS/label draft's label elements; returns findings dict.

    ``components`` rows are dicts with ``name`` / ``cas`` (or ``cas_no``) /
    ``pct`` (or ``weight_pct``). All inputs optional; an empty draft yields
    a single ``empty_input`` warning rather than a vacuous pass.
    """
    findings: list[dict[str, str]] = []

    def add(severity: str, code: str, subject: str, message: str) -> None:
        findings.append({"severity": severity, "code": code,
                         "subject": subject, "message": message})

    hs = _norm_codes(h_codes)
    ps = _norm_codes(p_codes)
    pics = _norm_codes(pictograms)
    # Pictograms may arrive as engine dicts ({"code": "GHS02", ...}).
    if pictograms and isinstance(pictograms, (list, tuple)):
        pics = _norm_codes([p.get("code") if isinstance(p, dict) else p for p in pictograms])
    comps = [c for c in (components or []) if isinstance(c, dict)]
    raw_signal = str(signal_word or "").strip()
    signal = _SIGNAL_WORDS.get(raw_signal.lower()) or _SIGNAL_WORDS.get(raw_signal)

    if not (hs or ps or pics or raw_signal or comps):
        add("warning", "empty_input", "", "未提供任何标签要素或成分行，无可校验内容")

    for label, codes in (("H", hs), ("P", ps), ("象形图", pics)):
        seen: set[str] = set()
        for code in codes:
            if code in seen:
                add("warning", "duplicate_code", code, f"{label} 代码 {code} 重复出现")
            seen.add(code)

    known_h, known_p = _known_h_codes(), _known_p_codes()
    valid_h: list[str] = []
    for h in dict.fromkeys(hs):
        if _EUH_RE.match(h):
            add("warning", "supplemental_h", h,
                f"{h} 为 EU 补充危害说明，不在 GB 30000 词表内，未做一致性判定")
        elif not _H_RE.match(h):
            add("error", "invalid_h_code", h, f"H 代码格式无效：{h}")
        elif h not in known_h:
            add("error", "unknown_h_code", h, f"H 代码不在 GB 30000 词表中：{h}")
        else:
            valid_h.append(h)
    for p in dict.fromkeys(ps):
        if not _P_RE.match(p):
            add("error", "invalid_p_code", p, f"P 代码格式无效：{p}")
        elif p not in known_p and not all(part in known_p for part in p.split("+")):
            add("error", "unknown_p_code", p, f"P 代码不在 GB 30000 词表中：{p}")
    for pic in dict.fromkeys(pics):
        if pic not in PICTOGRAM_NAMES:
            add("error", "unknown_pictogram", pic, f"象形图代码无效：{pic}（应为 GHS01–GHS09）")
    if raw_signal and signal is None:
        add("error", "invalid_signal_word", raw_signal,
            f"信号词无效：{raw_signal}（应为 危险/警告 或 Danger/Warning）")

    # ── H ↔ pictogram ↔ signal-word consistency (warnings only) ──────────
    expectations = _h_expectations()
    judged = [h for h in valid_h if h in expectations]
    if judged:
        possible_pics: set[str] = set()
        for h in judged:
            possible_pics.update(expectations[h]["pictograms"])
        for pic in dict.fromkeys(pics):
            if pic in PICTOGRAM_NAMES and pic not in possible_pics:
                add("warning", "pictogram_unjustified", pic,
                    f"象形图 {pic}（{PICTOGRAM_NAMES[pic]}）无对应 H 代码支撑"
                    f"（H 代码可支撑：{', '.join(sorted(possible_pics)) or '无'}）")
        for h in judged:
            for pic in sorted(expectations[h]["pictograms_required"]):
                # GHS07 absence is legitimate under the precedence rules
                # (GHS06/GHS05/GHS08 suppress it), so never require it.
                if pic != "GHS07" and pic not in pics:
                    add("warning", "pictogram_missing", pic,
                        f"{h} 应带象形图 {pic}（{PICTOGRAM_NAMES[pic]}），草稿中缺失")
        if "GHS06" in pics and "GHS07" in pics:
            add("warning", "pictogram_precedence", "GHS07",
                "已有 GHS06（骷髅和交叉骨）时不应再出现 GHS07（感叹号）")
        words = [expectations[h]["signal_words"] for h in judged]
        if signal == "警告" and any(w == {"危险"} for w in words):
            danger_h = [h for h, w in zip(judged, words, strict=True) if w == {"危险"}]
            add("warning", "signal_word_too_weak", "警告",
                f"信号词应为「危险」（{', '.join(danger_h)}），草稿为「警告」")
        elif signal == "危险" and not any("危险" in w for w in words):
            add("warning", "signal_word_too_strong", "危险",
                "信号词为「危险」，但全部 H 代码均只对应「警告」或无信号词")
        elif signal is None and not raw_signal and any(None not in w for w in words):
            add("warning", "signal_word_missing", "",
                "H 代码要求信号词，草稿未给出信号词")
        elif signal is not None and all(w == {None} for w in words):
            add("warning", "signal_word_unjustified", signal,
                f"全部 H 代码均无信号词，草稿却给出「{signal}」")
    elif signal is not None and not hs:
        add("warning", "signal_word_unjustified", signal,
            f"无 H 代码却给出信号词「{signal}」")

    if "H314" in valid_h:
        for redundant in ("H318", "H319", "H320"):
            if redundant in valid_h:
                add("warning", "redundant_h", redundant,
                    f"已有 H314 时 {redundant} 为冗余危害说明")

    # P codes with no association to any listed H (supplier SDSs legitimately
    # carry extras, hence warning, never error).
    if valid_h and ps:
        associated: set[str] = set()
        for h in valid_h:
            associated.update(H_TO_P.get(h, []))
        for p in dict.fromkeys(ps):
            if _P_RE.match(p) and p not in associated and not any(
                    part in associated for part in p.split("+")):
                add("warning", "p_code_unassociated", p,
                    f"防范说明 {p} 与所列 H 代码在 GHS 对应表中无关联")

    # ── component rows ────────────────────────────────────────────────────
    seen_cas: dict[str, int] = {}
    total_pct = 0.0
    pct_rows = 0
    for i, comp in enumerate(comps):
        name = str(comp.get("name") or "").strip()
        cas = str(comp.get("cas") or comp.get("cas_no") or "").strip()
        subject = name or cas or f"成分行 {i + 1}"
        if cas:
            if not cas_is_valid(cas):
                add("error", "invalid_cas", cas,
                    f"{subject}：CAS 号校验位无效：{cas}")
            seen_cas[cas] = seen_cas.get(cas, 0) + 1
        elif name:
            add("warning", "component_without_cas", subject,
                f"{subject}：成分行无 CAS 号")
        pct_raw = comp.get("pct", comp.get("weight_pct"))
        if pct_raw is not None:
            try:
                pct = float(pct_raw)
            except (TypeError, ValueError):
                add("error", "invalid_pct", subject, f"{subject}：含量不是数值：{pct_raw!r}")
            else:
                if pct < 0 or pct > 100:
                    add("error", "pct_out_of_range", subject,
                        f"{subject}：含量 {pct:g}% 超出 0–100% 范围")
                total_pct += pct
                pct_rows += 1
    for cas, n in seen_cas.items():
        if n > 1:
            add("warning", "duplicate_component_cas", cas,
                f"CAS {cas} 在成分表中出现 {n} 行")
    if pct_rows and total_pct > 100.5:
        add("warning", "component_total_over_100", "",
            f"成分含量合计 {total_pct:g}%，超过 100%")

    errors = [f for f in findings if f["severity"] == "error"]
    warnings = [f for f in findings if f["severity"] == "warning"]
    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "findings": findings,
        "checked": {"h_codes": len(hs), "p_codes": len(ps),
                    "pictograms": len(pics), "components": len(comps)},
        "source": "sds_consistency_rules",
    }
