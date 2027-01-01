"""Hansen solubility parameter (HSP) compatibility engine (形态 B 批 2).

Pure deterministic calculations, written from the published Hansen
definitions (Ra² = 4·ΔδD² + ΔδP² + ΔδH², RED = Ra/R0).  No third-party
code and **no bundled solvent dataset**: HSPiPy/hspcore code is MIT, but
neither project states a separate licence/provenance for solvent data
tables, so all δ values here are caller-supplied (user's own data or
values they cite).  Results are model estimates, not measurements.
"""
from __future__ import annotations

import math
from typing import Any

# RED bands: <1 inside the solubility sphere (predicted compatible),
# 0.9–1.1 treated as borderline because input δ values carry uncertainty.
_BORDERLINE_LO, _BORDERLINE_HI = 0.9, 1.1


def _point(raw: Any, label: str) -> tuple[float, float, float]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} 须为含 d/p/h 的对象")
    vals = []
    for key in ("d", "p", "h"):
        v = raw.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError(f"{label}.{key} 须为数值（MPa^0.5）")
        v = float(v)
        if not math.isfinite(v) or v < 0 or v > 60:
            raise ValueError(f"{label}.{key} 超出合理范围 0–60")
        vals.append(v)
    return vals[0], vals[1], vals[2]


def hansen_distance(a: Any, b: Any) -> float:
    """Ra between two HSP points {d,p,h} (MPa^0.5)."""
    ad, ap, ah = _point(a, "a")
    bd, bp, bh = _point(b, "b")
    return math.sqrt(4.0 * (ad - bd) ** 2 + (ap - bp) ** 2 + (ah - bh) ** 2)


def blend_hsp(components: Any) -> dict[str, float]:
    """Volume-fraction-weighted HSP of a solvent blend.

    Each component: {d,p,h,volume_fraction}.  Fractions are normalised
    (so 70/30 and 0.7/0.3 both work); the normalisation is reported by
    the caller via the returned weights sum check if needed.
    """
    if not isinstance(components, list) or not components:
        raise ValueError("blend components 须为非空列表")
    if len(components) > 20:
        raise ValueError("blend components 最多 20 项")
    total = 0.0
    acc = [0.0, 0.0, 0.0]
    for i, comp in enumerate(components):
        d, p, h = _point(comp, f"components[{i}]")
        frac = comp.get("volume_fraction") if isinstance(comp, dict) else None
        if isinstance(frac, bool) or not isinstance(frac, (int, float)):
            raise ValueError(f"components[{i}].volume_fraction 须为数值")
        frac = float(frac)
        if not math.isfinite(frac) or frac <= 0:
            raise ValueError(f"components[{i}].volume_fraction 须为正数")
        total += frac
        acc[0] += d * frac
        acc[1] += p * frac
        acc[2] += h * frac
    return {"d": acc[0] / total, "p": acc[1] / total, "h": acc[2] / total}


def _verdict(red: float) -> str:
    if red < _BORDERLINE_LO:
        return "compatible"
    if red <= _BORDERLINE_HI:
        return "borderline"
    return "incompatible"


def evaluate_compatibility(target: Any, solvents: Any) -> dict[str, Any]:
    """Rank caller-supplied solvents/blends against a target sphere.

    target: {name?, d, p, h, radius} — resin/polymer HSP centre + R0.
    solvents: [{name, d,p,h} | {name, components:[{d,p,h,volume_fraction}]}]
    Returns ranked results (RED ascending) with estimate labelling.
    """
    td, tp, th = _point(target, "target")
    radius = target.get("radius") if isinstance(target, dict) else None
    if isinstance(radius, bool) or not isinstance(radius, (int, float)):
        raise ValueError("target.radius（溶解球半径 R0）须为数值")
    radius = float(radius)
    if not math.isfinite(radius) or radius <= 0 or radius > 60:
        raise ValueError("target.radius 超出合理范围 (0, 60]")
    if not isinstance(solvents, list) or not solvents:
        raise ValueError("solvents 须为非空列表")
    if len(solvents) > 50:
        raise ValueError("solvents 最多 50 项")

    results = []
    for i, sol in enumerate(solvents):
        if not isinstance(sol, dict):
            raise ValueError(f"solvents[{i}] 须为对象")
        name = str(sol.get("name") or f"solvent_{i + 1}")[:80]
        if sol.get("components") is not None:
            point = blend_hsp(sol["components"])
            kind = "blend"
        else:
            d, p, h = _point(sol, f"solvents[{i}]")
            point = {"d": d, "p": p, "h": h}
            kind = "solvent"
        ra = hansen_distance({"d": td, "p": tp, "h": th}, point)
        red = ra / radius
        results.append({
            "name": name,
            "kind": kind,
            "hsp": {k: round(v, 3) for k, v in point.items()},
            "ra": round(ra, 3),
            "red": round(red, 3),
            "verdict": _verdict(red),
        })
    results.sort(key=lambda r: r["red"])
    return {
        "target": {
            "name": str(target.get("name") or "target")[:80],
            "d": td, "p": tp, "h": th, "radius": radius,
        },
        "results": results,
        "estimate": True,
        "basis": "Hansen RED=Ra/R0，δ 值为调用方提供；模型估算，非实测溶解性",
        "data_source": "caller_supplied",
    }


def check_formulation_solvents(target: Any, solvents: Any) -> list[str]:
    """配方侧可选校验：返回警告列表（空=无警告），复用同一引擎。

    RED>1.1 的溶剂/混合溶剂判为与目标树脂不相容风险；临界带提示
    复核。输入非法时返回单条警告而非抛错（配方校验 fail-open 口径，
    与 chem_validate 一致）。
    """
    try:
        out = evaluate_compatibility(target, solvents)
    except ValueError as exc:
        return [f"HSP 校验输入无效: {exc}"]
    warnings = []
    for r in out["results"]:
        if r["verdict"] == "incompatible":
            warnings.append(
                f"HSP 不相容风险: {r['name']} RED={r['red']}（>1.1，模型估算）"
            )
        elif r["verdict"] == "borderline":
            warnings.append(
                f"HSP 临界: {r['name']} RED={r['red']}（0.9–1.1，建议实测复核）"
            )
    return warnings


def fit_solubility_sphere(samples: Any) -> dict[str, Any]:
    """Fit sphere centre+R0 from labelled solvent tests (good/bad).

    samples: [{d,p,h,good: bool}] (>=4, both classes present).
    Deterministic coordinate-descent maximising classification accuracy
    with a small radius penalty; no randomness, reproducible result.
    """
    if not isinstance(samples, list) or len(samples) < 4:
        raise ValueError("samples 至少 4 项")
    if len(samples) > 200:
        raise ValueError("samples 最多 200 项")
    pts: list[tuple[float, float, float, bool]] = []
    for i, s in enumerate(samples):
        d, p, h = _point(s, f"samples[{i}]")
        if not isinstance(s, dict) or not isinstance(s.get("good"), bool):
            raise ValueError(f"samples[{i}].good 须为布尔")
        pts.append((d, p, h, s["good"]))
    goods = [q for q in pts if q[3]]
    if not goods or len(goods) == len(pts):
        raise ValueError("samples 须同时含 good 与 bad 两类")

    def score(center: list[float], radius: float) -> float:
        correct = 0
        for d, p, h, good in pts:
            ra = math.sqrt(
                4.0 * (d - center[0]) ** 2
                + (p - center[1]) ** 2
                + (h - center[2]) ** 2
            )
            if (ra <= radius) == good:
                correct += 1
        return correct / len(pts) - 0.001 * radius

    center = [sum(q[i] for q in goods) / len(goods) for i in range(3)]
    radius = max(
        1.0,
        max(
            math.sqrt(
                4.0 * (q[0] - center[0]) ** 2
                + (q[1] - center[1]) ** 2
                + (q[2] - center[2]) ** 2
            )
            for q in goods
        ),
    )
    best = score(center, radius)
    step = 2.0
    while step > 0.01:
        improved = False
        for idx in range(4):
            for sign in (1.0, -1.0):
                cand_c, cand_r = list(center), radius
                if idx < 3:
                    cand_c[idx] += sign * step
                    if cand_c[idx] < 0:
                        continue
                else:
                    cand_r += sign * step
                    if cand_r <= 0:
                        continue
                s = score(cand_c, cand_r)
                if s > best + 1e-12:
                    center, radius, best = cand_c, cand_r, s
                    improved = True
        if not improved:
            step /= 2.0
    accuracy = round(best + 0.001 * radius, 4)
    return {
        "center": {"d": round(center[0], 3), "p": round(center[1], 3),
                   "h": round(center[2], 3)},
        "radius": round(radius, 3),
        "accuracy": accuracy,
        "n_samples": len(pts),
        "estimate": True,
        "basis": "由调用方 good/bad 溶剂试验拟合；模型估算，非实测",
        "data_source": "caller_supplied",
    }
