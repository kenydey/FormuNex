"""OPSIN name→structure (形态 B 批 3): IUPAC English systematic name → SMILES.

First tier is the EBI OPSIN public API (``chem_opsin_backend="api"``):
zero deployment cost, but the name leaves the deployment — that egress is
why the gate ``chem_opsin_enabled`` defaults off and the tool/card label
the source explicitly. Packaging the OPSIN JAR (Java runtime in the
deployment surface) is a later decision gated on measured hit rate; the
``"jar"`` backend value therefore fails honestly instead of pretending.

OPSIN parses English systematic names only: Chinese names and trade names
are rejected up front (no network call) and unparseable names return the
API's FAILURE verbatim-ish — never a guessed structure. Returned SMILES
must pass RDKit validation (canonical form is what callers/cards see);
an unvalidatable SMILES is a failure, not a result.

Hit-rate observability: module counters + one structured log line per
attempt, so the API-tier trial can report a real hit rate before any JAR
decision. ``opsin_stats()`` exposes the counters.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any
from urllib.parse import quote

from .chem_common import cache_put
from .errors import degrade_return
from .http_safe import make_client

logger = logging.getLogger(__name__)

_API_BASE = "https://www.ebi.ac.uk/opsin/ws"
_TIMEOUT_S = 8.0
_MAX_NAME_CHARS = 300
_CJK_RE = re.compile(r"[一-鿿]")
_CACHE: dict[str, tuple[float, dict[str, Any] | None]] = {}
_TTL_SEC = 86400
_NEGATIVE_TTL_SEC = 300

_STATS = {"attempts": 0, "hits": 0, "misses": 0, "errors": 0, "rejected": 0}


def opsin_stats() -> dict[str, Any]:
    """Cumulative counters since process start (hit-rate trial evidence)."""
    out = dict(_STATS)
    decided = out["hits"] + out["misses"]
    out["hit_rate"] = (out["hits"] / decided) if decided else None
    return out


def _settings(settings: Any | None) -> Any:
    if settings is not None:
        return settings
    from ..config import get_settings

    return get_settings()


def opsin_enabled(settings: Any | None = None) -> bool:
    """Fail-closed: missing attr / settings error → off."""
    try:
        return bool(getattr(_settings(settings), "chem_opsin_enabled", False))
    except Exception as exc:
        return degrade_return(logger, exc, "opsin gate read failed", False)


def _cache_get(key: str) -> tuple[bool, dict[str, Any] | None]:
    entry = _CACHE.get(key)
    if not entry:
        return False, None
    ts, payload = entry
    ttl = _NEGATIVE_TTL_SEC if payload is None else _TTL_SEC
    if time.time() - ts > ttl:
        _CACHE.pop(key, None)
        return False, None
    return True, payload


def name_to_structure(
    name: str, settings: Any | None = None
) -> dict[str, Any] | None:
    """Resolve an English systematic name to a validated structure.

    Returns ``{name, smiles (RDKit-canonical), raw_smiles, inchikey,
    stdinchi, source: "opsin", backend: "api", validated: True}`` or
    ``None`` on gate-off / non-English name / API FAILURE / timeout /
    invalid SMILES. Every non-gate attempt is counted and logged.
    """
    query = (name or "").strip()
    if not query or not opsin_enabled(settings):
        return None
    cfg = _settings(settings)
    backend = str(getattr(cfg, "chem_opsin_backend", "api") or "api").strip().lower()
    if backend != "api":
        # JAR tier not bundled (later decision); fail honest, no fallback.
        _STATS["rejected"] += 1
        logger.info("opsin attempt name=%r outcome=rejected backend=%s", query, backend)
        return None
    if len(query) > _MAX_NAME_CHARS or _CJK_RE.search(query) or not query.isascii():
        _STATS["rejected"] += 1
        logger.info("opsin attempt name=%r outcome=rejected reason=non_english", query)
        return None

    key = query.lower()
    cached_hit, cached = _cache_get(key)
    if cached_hit:
        return dict(cached) if cached else None

    _STATS["attempts"] += 1
    url = f"{_API_BASE}/{quote(query, safe='')}.json"
    try:
        with make_client(timeout=_TIMEOUT_S) as client:
            resp = client.get(url)
        # OPSIN FAILURE arrives as HTTP 404 with a JSON body; parse either way.
        try:
            data = resp.json()
        except Exception:
            data = {}
        if resp.status_code != 200 or data.get("status") != "SUCCESS":
            _STATS["misses"] += 1
            logger.info(
                "opsin attempt name=%r outcome=miss http=%s message=%r stats=%s",
                query, resp.status_code, str(data.get("message") or "")[:160],
                opsin_stats(),
            )
            cache_put(_CACHE, key, None)
            return None
        raw_smiles = str(data.get("smiles") or "").strip()
        from .moljson import validate_smiles

        check = validate_smiles(raw_smiles)
        if not raw_smiles or not check.get("valid"):
            _STATS["errors"] += 1
            logger.info(
                "opsin attempt name=%r outcome=invalid_smiles raw=%r stats=%s",
                query, raw_smiles[:120], opsin_stats(),
            )
            cache_put(_CACHE, key, None)
            return None
        result = {
            "name": query,
            "smiles": check["smiles"],
            "raw_smiles": raw_smiles,
            "inchikey": data.get("stdinchikey") or None,
            "stdinchi": data.get("stdinchi") or None,
            "source": "opsin",
            "backend": "api",
            "validated": True,
        }
        _STATS["hits"] += 1
        logger.info("opsin attempt name=%r outcome=hit stats=%s", query, opsin_stats())
        cache_put(_CACHE, key, result)
        return dict(result)
    except Exception as exc:
        _STATS["errors"] += 1
        logger.info("opsin attempt name=%r outcome=error stats=%s", query, opsin_stats())
        return degrade_return(logger, exc, "opsin api failed", None)
