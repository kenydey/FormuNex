"""Unit tests for PubChem external alternative helpers (mocked HTTP)."""
from __future__ import annotations

from app.services import external_alternatives as ext


def test_disabled_env_skips_network(monkeypatch):
    monkeypatch.setattr(ext, "external_substitutes_enabled", lambda: False)
    out = ext.fetch_external_alternatives(material="Ethanol", spec={"smiles": "CCO"})
    assert out["external"] == []
    assert out["external_meta"]["enabled"] is False


def test_no_smiles_skips_with_reason(monkeypatch):
    monkeypatch.setattr(ext, "external_substitutes_enabled", lambda: True)
    monkeypatch.setattr(
        ext,
        "resolve_slot_identity",
        lambda *a, **k: {
            "query": "Mystery Polymer X",
            "cas_no": "",
            "smiles": None,
            "cid": None,
            "source": "none",
            "resolved": False,
        },
    )
    out = ext.fetch_external_alternatives(material="Mystery Polymer X", spec={})
    assert out["external"] == []
    assert "SMILES" in (out["external_meta"]["skipped_reason"] or "")


def test_pubchem_similar_parses_property_table(monkeypatch):
    monkeypatch.setattr(ext, "external_substitutes_enabled", lambda: True)
    ext.clear_external_cache()

    def fake_get(url: str, *, timeout: float = 12.0):
        if "fastsimilarity_2d" in url and "/property/" in url:
            return {
                "PropertyTable": {
                    "Properties": [
                        {
                            "CID": 702,
                            "Title": "Ethanol",
                            "IUPACName": "ethanol",
                            "MolecularFormula": "C2H6O",
                            "MolecularWeight": 46.07,
                            "CanonicalSMILES": "CCO",
                        },
                        {
                            "CID": 887,
                            "Title": "Methanol",
                            "IUPACName": "methanol",
                            "MolecularFormula": "CH4O",
                            "MolecularWeight": 32.04,
                            "CanonicalSMILES": "CO",
                        },
                    ]
                }
            }
        if "RegistryNumber" in url or "synonyms" in url:
            return {
                "InformationList": {
                    "Information": [
                        {"CID": 887, "Synonym": ["Methyl alcohol", "67-56-1", "MeOH"]},
                    ]
                }
            }
        return None

    monkeypatch.setattr(ext, "_http_get_json", fake_get)
    rows = ext.pubchem_similar_by_smiles("CCO", threshold=85, limit=5)
    # Query SMILES CCO dropped; methanol remains.
    assert len(rows) == 1
    assert rows[0]["name"] == "Methanol"
    assert rows[0]["cas_no"] == "67-56-1"
    assert rows[0]["source"] == "pubchem_similar"


def test_pubchem_similar_molar_mass_string_normalised(monkeypatch):
    # dshchem follow-up fix 2: PUG returns MolecularWeight as a string;
    # the row must carry a float, same normalisation A2 applied in
    # chemical_lookup (unparseable / missing degrades to None).
    monkeypatch.setattr(ext, "external_substitutes_enabled", lambda: True)
    ext.clear_external_cache()

    def fake_get(url: str, *, timeout: float = 12.0):
        if "fastsimilarity_2d" in url and "/property/" in url:
            return {
                "PropertyTable": {
                    "Properties": [
                        {
                            "CID": 702,
                            "Title": "Ethanol",
                            "IUPACName": "ethanol",
                            "MolecularFormula": "C2H6O",
                            "MolecularWeight": "46.07",  # string on the wire
                            "CanonicalSMILES": "CCO",
                        },
                        {
                            "CID": 887,
                            "Title": "Methanol",
                            "IUPACName": "methanol",
                            "MolecularFormula": "CH4O",
                            "MolecularWeight": "n/a",  # unparseable -> None
                            "CanonicalSMILES": "CO",
                        },
                    ]
                }
            }
        if "RegistryNumber" in url or "synonyms" in url:
            return {
                "InformationList": {
                    "Information": [
                        {"CID": 887, "Synonym": ["Methyl alcohol", "67-56-1", "MeOH"]},
                    ]
                }
            }
        return None

    monkeypatch.setattr(ext, "_http_get_json", fake_get)
    # Query with an unrelated SMILES so neither fixture row is dropped
    # as "the query compound itself".
    rows = ext.pubchem_similar_by_smiles("CCC", threshold=85, limit=5)
    assert len(rows) == 2
    assert rows[0]["name"] == "Ethanol"
    assert rows[0]["molar_mass"] == 46.07
    assert isinstance(rows[0]["molar_mass"], float)
    assert rows[1]["name"] == "Methanol"
    assert rows[1]["molar_mass"] is None


# ── BUG-01 (review 2026-11-30): the query compound itself must never ──
# come back as an "alternative". Live probe: non-canonical aspirin
# SMILES CC(=O)Oc1ccccc1C(=O)O → fastsimilarity_2d returns CID 2244
# (Aspirin itself) with canonical ConnectivitySMILES, which the old
# raw-string self-filter could not recognise.

_ASPIRIN_QUERY = "CC(=O)Oc1ccccc1C(=O)O"  # non-canonical, as in the catalog
_ASPIRIN_CANONICAL = "CC(=O)OC1=CC=CC=C1C(=O)O"


def _aspirin_similarity_rows(*, include_self: bool = True):
    rows = []
    if include_self:
        rows.append(
            {
                "CID": 2244,
                "Title": "Aspirin",
                "IUPACName": "2-acetyloxybenzoic acid",
                "MolecularFormula": "C9H8O4",
                "MolecularWeight": 180.16,
                "CanonicalSMILES": _ASPIRIN_CANONICAL,
                "ConnectivitySMILES": _ASPIRIN_CANONICAL,
            }
        )
    rows.append(
        {
            "CID": 338,
            "Title": "Salicylic acid",
            "IUPACName": "2-hydroxybenzoic acid",
            "MolecularFormula": "C7H6O3",
            "MolecularWeight": 138.12,
            "CanonicalSMILES": "C1=CC=C(C(=C1)C(=O)O)O",
        }
    )
    return {"PropertyTable": {"Properties": rows}}


def _make_bug01_fake_get(*, cid=2244, similarity_rows=None):
    def fake_get(url: str, *, timeout: float = 12.0):
        if "fastidentity" in url:
            return {"IdentifierList": {"CID": [cid]}} if cid is not None else None
        if "fastsimilarity_2d" in url and "/property/" in url:
            if similarity_rows is not None:
                return similarity_rows
            return _aspirin_similarity_rows()
        if "synonyms" in url:
            return {
                "InformationList": {
                    "Information": [
                        {"CID": 338, "Synonym": ["Salicylic acid", "69-72-7"]},
                    ]
                }
            }
        return None

    return fake_get


def test_resolve_slot_identity_resolves_real_cid(monkeypatch):
    # Spec carries cas + non-canonical SMILES, so lookup_chemical is
    # skipped; the CID must come from structure identity, not be None.
    monkeypatch.setattr(ext, "_http_get_json", _make_bug01_fake_get(cid=2244))
    identity = ext.resolve_slot_identity(
        "Aspirin", {"cas_no": "50-78-2", "smiles": _ASPIRIN_QUERY}
    )
    assert identity["cid"] == 2244
    assert identity["smiles"] == _ASPIRIN_QUERY
    assert identity["cas_no"] == "50-78-2"  # CAS selection untouched
    assert identity["resolved"] is True


def test_resolve_slot_identity_cid_none_when_pubchem_unreachable(monkeypatch):
    monkeypatch.setattr(ext, "_http_get_json", lambda url, *, timeout=12.0: None)
    identity = ext.resolve_slot_identity(
        "Aspirin", {"cas_no": "50-78-2", "smiles": _ASPIRIN_QUERY}
    )
    assert identity["cid"] is None
    assert identity["resolved"] is True  # SMILES still resolved; no raise


def test_resolve_slot_identity_network_false_skips_cid_lookup(monkeypatch):
    seen: list[str] = []

    def fake_get(url: str, *, timeout: float = 12.0):
        seen.append(url)
        return None

    monkeypatch.setattr(ext, "_http_get_json", fake_get)
    identity = ext.resolve_slot_identity(
        "Aspirin", {"cas_no": "50-78-2", "smiles": _ASPIRIN_QUERY}, network=False
    )
    assert identity["cid"] is None
    assert seen == []


def test_fetch_excludes_query_compound_by_cid(monkeypatch):
    monkeypatch.setattr(ext, "external_substitutes_enabled", lambda: True)
    ext.clear_external_cache()
    monkeypatch.setattr(ext, "_http_get_json", _make_bug01_fake_get(cid=2244))
    out = ext.fetch_external_alternatives(
        material="Aspirin",
        spec={"cas_no": "50-78-2", "smiles": _ASPIRIN_QUERY},
    )
    assert out["identity"]["cid"] == 2244
    cids = [row["cid"] for row in out["external"]]
    assert 2244 not in cids
    assert cids == [338]


def test_self_excluded_by_canonical_smiles_when_cid_unresolved(monkeypatch):
    # Degradation layer (b): the identity call fails, so exclude_cid is
    # None — the canonical-SMILES comparison must still drop CID 2244,
    # whose ConnectivitySMILES differs from the query string.
    monkeypatch.setattr(ext, "external_substitutes_enabled", lambda: True)
    ext.clear_external_cache()
    monkeypatch.setattr(ext, "_http_get_json", _make_bug01_fake_get(cid=None))
    out = ext.fetch_external_alternatives(
        material="Aspirin",
        spec={"cas_no": "50-78-2", "smiles": _ASPIRIN_QUERY},
    )
    assert out["identity"]["cid"] is None
    cids = [row["cid"] for row in out["external"]]
    assert 2244 not in cids
    assert cids == [338]


def test_all_self_rows_return_empty_not_self(monkeypatch):
    # The old ``(filtered or out)`` fallback resurrected the query
    # compound when it was the only row; now the answer is empty.
    monkeypatch.setattr(ext, "external_substitutes_enabled", lambda: True)
    ext.clear_external_cache()
    # Direct call with no CID exclusion and only the self row present.
    monkeypatch.setattr(
        ext,
        "_http_get_json",
        _make_bug01_fake_get(
            similarity_rows={
                "PropertyTable": {
                    "Properties": [
                        {
                            "CID": 2244,
                            "Title": "Aspirin",
                            "IUPACName": "2-acetyloxybenzoic acid",
                            "MolecularFormula": "C9H8O4",
                            "MolecularWeight": 180.16,
                            "CanonicalSMILES": _ASPIRIN_CANONICAL,
                        }
                    ]
                }
            },
        ),
    )
    rows = ext.pubchem_similar_by_smiles(_ASPIRIN_QUERY, threshold=85, limit=5)
    assert rows == []


def test_fetch_skips_external_when_self_exclusion_unverifiable(monkeypatch):
    # Fail-closed degradation: no CID and no local canonicalisation
    # (simulated RDKit absence) means self-exclusion cannot be verified,
    # so no similarity rows may be returned — and the reason must say so.
    monkeypatch.setattr(ext, "external_substitutes_enabled", lambda: True)
    ext.clear_external_cache()
    monkeypatch.setattr(ext, "_http_get_json", _make_bug01_fake_get(cid=None))
    monkeypatch.setattr(ext, "_canonical_smiles", lambda smiles: None)
    out = ext.fetch_external_alternatives(
        material="Aspirin",
        spec={"cas_no": "50-78-2", "smiles": _ASPIRIN_QUERY},
    )
    assert out["external"] == []
    assert out["identity"]["cid"] is None
    assert "CID" in (out["external_meta"]["skipped_reason"] or "")
