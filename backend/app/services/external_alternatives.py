"""External (networked) alternative materials via PubChem similarity.

Used by material substitution to supplement the local catalog pool. Failures
degrade to an empty list — a PubChem failure never raises into the substitutes API path.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from loguru import logger

from ..config import get_settings
from .chem_common import _match_catalog, cache_get, cache_put
from .chemical_lookup import _to_float
from .errors import degrade_return
from .http_safe import make_client

_CAS_RE = re.compile(r"^\d{2,7}-\d{2}-\d$")
_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_TTL_SEC = 86400
_PUBCHEM = "https://pubchem.ncbi.nlm.nih.gov/rest/pug"


def external_substitutes_enabled() -> bool:
    return get_settings().external_substitutes


def _cache_get(key: str) -> list[dict[str, Any]] | None:
    return cache_get(_CACHE, key, _TTL_SEC)


def _cache_put(key: str, payload: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return cache_put(_CACHE, key, payload)


def clear_external_cache() -> None:
    _CACHE.clear()


def resolve_slot_identity(
    material: str,
    spec: dict[str, Any] | None = None,
    *,
    network: bool = True,
) -> dict[str, Any]:
    """Resolve CAS / SMILES for a formulation slot material.

    ``network=False`` stays catalog-only (used when external search is off).
    """
    display = (material or "").strip()
    row = dict(spec or {})
    cas = str(row.get("cas_no") or "").strip()
    smiles = str(row.get("smiles") or "").strip()
    source = "catalog" if (cas or smiles) else "none"

    if network and (not cas or not smiles):
        try:
            from .chemical_lookup import lookup_chemical

            hit = lookup_chemical(display) or {}
        except Exception as exc:
            hit = degrade_return(logger, exc, "identity lookup failed", {}) or {}
        if hit.get("found"):
            if not cas and hit.get("cas"):
                cas = str(hit.get("cas") or "").strip()
            if not smiles and hit.get("smiles"):
                smiles = str(hit.get("smiles") or "").strip()
            source = str(hit.get("source") or source)

    # BUG-01 (review 2026-11-30): the query CID used to be hardcoded to
    # None, so the CID self-exclusion in pubchem_similar_by_smiles never
    # fired and the query compound itself came back as an "alternative".
    # Resolve the real CID by structure identity (fastidentity/smiles);
    # network=False stays catalog-only and keeps cid None. A lookup
    # failure degrades to None — the canonical-SMILES second layer in
    # pubchem_similar_by_smiles still applies, and fetch refuses to
    # return rows when neither layer can verify self-exclusion.
    cid: int | None = None
    if network and smiles:
        try:
            cid = _pubchem_cid_for_smiles(smiles)
        except Exception as exc:
            logger.debug("query CID resolution failed ({})", exc)
            cid = None

    return {
        "query": display,
        "cas_no": cas,
        "smiles": smiles or None,
        "cid": cid,
        "source": source if (cas or smiles) else "none",
        "resolved": bool(cas or smiles),
    }


def _canonical_smiles(smiles: str) -> str | None:
    """RDKit-canonical SMILES, or None when it cannot be computed.

    Used as the local (no-network) second layer of query self-exclusion:
    the PUG ``ConnectivitySMILES`` is canonical while the query string
    usually is not, so a raw string comparison cannot tell them apart.
    None means "unverifiable" (RDKit missing or SMILES unparseable),
    never "different".
    """
    smi = (smiles or "").strip()
    if not smi:
        return None
    try:
        from rdkit import Chem  # type: ignore
    except Exception:
        return None
    try:
        mol = Chem.MolFromSmiles(smi)
        if mol is None:
            return None
        return str(Chem.MolToSmiles(mol))
    except Exception:
        return None


def _pubchem_cid_for_smiles(smiles: str) -> int | None:
    """Resolve the PubChem CID of a structure via fastidentity.

    ``fastidentity/smiles`` matches by structure identity, so a
    non-canonical query SMILES still resolves to the same CID that the
    similarity endpoint returns for the query compound itself (live
    verified 2026-12-01: ``CC(=O)Oc1ccccc1C(=O)O`` → CID 2244).
    This resolves identity only — it never touches CAS selection (the
    multi-RN primary-CAS question is a separate pending decision).
    Any failure (unreachable, unknown compound, bad SMILES) degrades
    to None; the caller must not treat None as "not the query".
    """
    smi = (smiles or "").strip()
    if not smi:
        return None
    encoded = quote(smi, safe="")
    data = _http_get_json(f"{_PUBCHEM}/compound/fastidentity/smiles/{encoded}/cids/JSON")
    if not data:
        return None
    try:
        cids = ((data or {}).get("IdentifierList") or {}).get("CID") or []
        return int(cids[0]) if cids else None
    except (TypeError, ValueError, IndexError):
        return None


def _http_get_json(url: str, *, timeout: float = 12.0) -> dict[str, Any] | None:
    try:
        with make_client(timeout=timeout) as client:
            resp = client.get(url)
            if resp.status_code != 200:
                return None
            return resp.json()
    except Exception as exc:
        return degrade_return(logger, exc, "pubchem GET failed", None)


def _cas_map_for_cids(cids: list[int]) -> dict[int, str]:
    """Best-effort CAS from PubChem synonyms (RegistryNumber xref is unreliable)."""
    out: dict[int, str] = {}
    if not cids:
        return out
    chunk = ",".join(str(c) for c in cids[:25])
    data = _http_get_json(f"{_PUBCHEM}/compound/cid/{chunk}/synonyms/JSON")
    if not data:
        return out
    for info in (data.get("InformationList") or {}).get("Information") or []:
        try:
            cid_i = int(info.get("CID"))
        except (TypeError, ValueError):
            continue
        chosen = ""
        for syn in info.get("Synonym") or []:
            s = str(syn).strip()
            if _CAS_RE.match(s):
                chosen = s
                break
        if chosen:
            out[cid_i] = chosen
    return out


def pubchem_similar_by_smiles(
    smiles: str,
    *,
    threshold: int = 85,
    limit: int = 8,
    exclude_cid: int | None = None,
) -> list[dict[str, Any]]:
    """PubChem fastsimilarity_2d → property rows."""
    smiles = (smiles or "").strip()
    if not smiles:
        return []
    thr = max(60, min(100, int(threshold)))
    lim = max(1, min(25, int(limit)))
    cache_key = f"sim:{smiles}:{thr}:{lim}:{exclude_cid or 0}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return list(cached)

    encoded = quote(smiles, safe="")
    # Request a few extras so we can drop the query compound itself.
    max_records = min(25, lim + 3)
    url = (
        f"{_PUBCHEM}/compound/fastsimilarity_2d/smiles/{encoded}/property/"
        f"Title,IUPACName,MolecularFormula,MolecularWeight,CanonicalSMILES,ConnectivitySMILES"
        f"/JSON?Threshold={thr}&MaxRecords={max_records}"
    )
    data = _http_get_json(url, timeout=18.0)
    if not data:
        return _cache_put(cache_key, [])

    props = (data.get("PropertyTable") or {}).get("Properties") or []
    prelim: list[dict[str, Any]] = []
    for row in props:
        cid = row.get("CID")
        if cid is None:
            continue
        try:
            cid_i = int(cid)
        except (TypeError, ValueError):
            continue
        if exclude_cid is not None and cid_i == exclude_cid:
            continue
        smi = (
            str(row.get("CanonicalSMILES") or row.get("ConnectivitySMILES") or "").strip()
            or None
        )
        title = str(row.get("Title") or row.get("IUPACName") or f"CID:{cid_i}").strip()
        iupac = str(row.get("IUPACName") or "").strip() or None
        # Similarity score is not always returned by this endpoint; use threshold
        # as a lower-bound proxy when absent.
        sim_raw = row.get("Similarity") or row.get("Score")
        try:
            similarity = float(sim_raw) / (100.0 if float(sim_raw) > 1.0 else 1.0)
        except (TypeError, ValueError):
            similarity = thr / 100.0
        prelim.append(
            {
                "name": title,
                "iupac_name": iupac,
                "cas_no": None,
                "smiles": smi,
                "cid": cid_i,
                "formula": str(row.get("MolecularFormula") or "") or None,
                # dshchem follow-up fix 2: PUG returns MolecularWeight as a
                # string ("46.07"); normalise at the source like A2 did for
                # chemical_lookup — a raw string leaking into molar_mass
                # breaks numeric downstream use.
                "molar_mass": _to_float(row.get("MolecularWeight")),
                "similarity": round(similarity, 4),
                "source": "pubchem_similar",
                "in_catalog": False,
                "catalog_name": None,
                "role_hint": None,
                # P2-2 (review 2026-11-26): external rows are never
                # compliance-screened — they carry similarity only, no
                # feasibility, no red-line check, no GHS preview. Mark
                # them explicitly so no consumer can mistake them for
                # screened catalog candidates.
                "screened": False,
                "advisory": True,
                "note": "结构相似；未做配方 Δ 预测（入库后可再算）",
            }
        )
        if len(prelim) >= max_records:
            break

    cas_map = _cas_map_for_cids([int(r["cid"]) for r in prelim])
    out: list[dict[str, Any]] = []
    for row in prelim:
        cas = cas_map.get(int(row["cid"]), "")
        row["cas_no"] = cas or None
        in_cat, cat_name = _match_catalog(cas, row.get("smiles") or "", row["name"])
        row["in_catalog"] = in_cat
        row["catalog_name"] = cat_name
        out.append(row)

    # Drop the query structure itself. Two independent layers (BUG-01):
    # (a) the CID exclusion above, effective now that the query CID is
    # really resolved; (b) canonical-SMILES comparison, which still
    # applies when the CID was unresolvable (PubChem unreachable for the
    # identity call, or the compound unknown to PubChem) — the PUG
    # ConnectivitySMILES is canonical while the query string usually is
    # not, so a raw string comparison cannot be trusted here. The old
    # ``(filtered or out)`` fallback is gone on purpose: when every
    # returned row is the query itself, the correct answer is an empty
    # list, not the query compound reintroduced as its own alternative.
    query_canonical = _canonical_smiles(smiles)
    if query_canonical is not None:
        filtered = [
            r
            for r in out
            if _canonical_smiles(str(r.get("smiles") or "")) != query_canonical
        ]
    else:
        # RDKit unavailable or query SMILES unparseable: keep the exact
        # string comparison as a last resort (it still drops the
        # verbatim-self row). Rows whose SMILES cannot be canonicalised
        # are kept — an unparseable row cannot be proven to be the query.
        filtered = [r for r in out if (r.get("smiles") or "") != smiles]
    out = filtered[:lim]

    return _cache_put(cache_key, out)


def fetch_external_alternatives(
    *,
    material: str,
    spec: dict[str, Any] | None = None,
    limit: int = 8,
    threshold: int = 85,
    role_hint: str | None = None,
) -> dict[str, Any]:
    """Resolve identity and (when possible) return PubChem-similar externals."""
    if not external_substitutes_enabled():
        return {
            "identity": {
                "query": material,
                "cas_no": "",
                "smiles": None,
                "cid": None,
                "source": "disabled",
                "resolved": False,
            },
            "external": [],
            "external_meta": {
                "enabled": False,
                "queried": False,
                "count": 0,
                "skipped_reason": "FORMUNEX_EXTERNAL_SUBSTITUTES=false",
                "provider": "pubchem_fastsimilarity_2d",
            },
        }

    identity = resolve_slot_identity(material, spec)
    smiles = identity.get("smiles") or ""
    if not smiles:
        return {
            "identity": identity,
            "external": [],
            "external_meta": {
                "enabled": True,
                "queried": False,
                "count": 0,
                "skipped_reason": "无法解析 SMILES（聚合物/商品名常见）；仅展示库内候选",
                "provider": "pubchem_fastsimilarity_2d",
            },
        }

    # BUG-01 degradation: when neither self-exclusion layer can verify
    # the query — no CID (identity lookup failed) and the query SMILES
    # cannot be canonicalised locally (RDKit missing / unparseable) —
    # do not return similarity rows at all. Returning them would risk
    # silently presenting the query compound as its own alternative.
    # This is fail-closed and explicit: the meta reason says why the
    # external layer was skipped instead of returning suspect rows.
    if identity.get("cid") is None and _canonical_smiles(smiles) is None:
        return {
            "identity": identity,
            "external": [],
            "external_meta": {
                "enabled": True,
                "queried": False,
                "count": 0,
                "skipped_reason": "无法确认查询物 CID 且本地无法规范化 SMILES，无法保证排除查询物本身；仅展示库内候选",
                "provider": "pubchem_fastsimilarity_2d",
            },
        }

    try:
        rows = pubchem_similar_by_smiles(
            smiles,
            threshold=threshold,
            limit=limit,
            exclude_cid=identity.get("cid"),
        )
    except Exception as exc:
        logger.debug("external alternatives failed ({})", exc)
        return {
            "identity": identity,
            "external": [],
            "external_meta": {
                "enabled": True,
                "queried": True,
                "count": 0,
                "skipped_reason": f"联网检索失败：{exc}",
                "provider": "pubchem_fastsimilarity_2d",
            },
        }

    if role_hint:
        for row in rows:
            row["role_hint"] = role_hint

    reason = None if rows else "PubChem 未返回相似结构（或超时）"
    return {
        "identity": identity,
        "external": rows,
        "external_meta": {
            "enabled": True,
            "queried": True,
            "count": len(rows),
            "skipped_reason": reason,
            "provider": "pubchem_fastsimilarity_2d",
        },
    }
