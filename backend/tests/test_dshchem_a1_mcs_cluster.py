"""dshchem A1: MCS 最大公共子结构 + Butina 聚类（替代物搜索增强）。

Covers the two pure functions in ``app.services.substitution`` plus their
call-site wiring in ``find_substitutes`` (MCS explanation + candidate
clustering, both on by default, both fail-open and additive-only):

- MCS golden fixture: aspirin vs salicylic acid is 10 atoms / 10 bonds
  (dshchem P6 report §1.4; SMARTS quoted verbatim from that report).
- Butina golden fixture: the 8 molecules from dshchem ``benchmark.mjs``
  §14 at cutoff 0.4 give 7 clusters with aspirin + salicylic acid in one
  cluster (dshchem P6 report §1.3).
- Switch-off runs return exactly the pre-A1 shape: same candidates in the
  same order, no A1 keys. The switch is the module flag
  ``STRUCTURE_ENRICHMENT_ENABLED`` (not a ``find_substitutes`` parameter):
  the P3-2 split test pins that function's signature and top-level keys,
  so A1 enrichment writes row-local keys only and never touches either.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.domain.schemas import ProductDomain, Requirement
from app.pipeline import reconstruct
from app.services.substitution import (
    cluster_candidates,
    find_substitutes,
    mcs_between,
)

ASPIRIN_SMILES = "CC(=O)Oc1ccccc1C(=O)O"
SALICYLIC_SMILES = "O=C(O)c1ccccc1O"
# dshchem P6 §1.4 SMARTS for aspirin vs salicylic acid (10 atoms / 10 bonds).
ASPIRIN_SALICYLIC_MCS_SMARTS = (
    "[#8&!R]=&!@[#6&!R](-&!@[#8&!R])-&!@[#6]1:&@[#6]:&@[#6]:&@[#6]:&@[#6]:&@[#6]:&@1-&!@[#8&!R]"
)
# dshchem benchmark.mjs §14: the 8 molecules clustered at cutoff 0.4 → 7 clusters.
GOLDEN_EIGHT = [
    "CC(=O)Oc1ccccc1C(=O)O",  # aspirin
    "O=C(O)c1ccccc1O",  # salicylic acid
    "CC(=O)Nc1ccc(O)cc1",  # acetaminophen
    "Oc1ccccc1",  # phenol
    "c1ccccc1",  # benzene
    "Cc1ccccc1",  # toluene
    "CCO",  # ethanol
    "CC(C)Cc1ccc(cc1)C(C)C(=O)O",  # ibuprofen
]


@pytest.fixture(autouse=True)
def _disable_external_network(monkeypatch):
    """Substitution integration tests must not hit PubChem / SureChEMBL."""
    monkeypatch.setattr(
        "app.services.external_alternatives.external_substitutes_enabled",
        lambda: False,
    )
    monkeypatch.setattr(
        "app.services.surechembl_client.surechembl_enabled",
        lambda: False,
    )


def _req() -> Requirement:
    return Requirement(domain=ProductDomain.anticorrosion_coating, voc_limit_gpl=420)


def _report(slot_role: str, **kwargs):
    genome = reconstruct.genome_from_requirement(_req())
    index = next(i for i, s in enumerate(genome.slots) if s.role == slot_role)
    return find_substitutes(
        genome,
        index,
        _req(),
        include_external=False,
        include_literature=False,
        include_surechembl=False,
        include_llm=False,
        **kwargs,
    )


# ── mcs_between ──────────────────────────────────────────────────────────────


def test_mcs_aspirin_salicylic_acid_golden():
    result = mcs_between(ASPIRIN_SMILES, SALICYLIC_SMILES)
    assert result["ok"] is True
    assert result["canceled"] is False
    assert result["num_atoms"] == 10
    assert result["num_bonds"] == 10
    assert result["smarts"] == ASPIRIN_SALICYLIC_MCS_SMARTS


def test_mcs_invalid_smiles_is_structured_failure_not_raise():
    bad_a = mcs_between("not-a-smiles", ASPIRIN_SMILES)
    assert bad_a == {"ok": False, "error": "invalid_smiles", "which": "a"}
    bad_b = mcs_between(ASPIRIN_SMILES, "")
    assert bad_b == {"ok": False, "error": "invalid_smiles", "which": "b"}
    bad_none = mcs_between(None, ASPIRIN_SMILES)  # type: ignore[arg-type]
    assert bad_none["ok"] is False
    assert bad_none["error"] == "invalid_smiles"


def test_mcs_timeout_is_clamped_not_rejected():
    # dshchem口径：timeout 钳制 1–300；越界值不报错，只钳制。
    assert mcs_between(ASPIRIN_SMILES, SALICYLIC_SMILES, timeout=0)["ok"] is True
    assert mcs_between(ASPIRIN_SMILES, SALICYLIC_SMILES, timeout=999)["ok"] is True
    assert mcs_between(ASPIRIN_SMILES, SALICYLIC_SMILES, timeout="bogus")["ok"] is True  # type: ignore[arg-type]


def test_mcs_timeout_returns_canceled_flag_not_raise(monkeypatch):
    def _canceled(*args, **kwargs):
        return SimpleNamespace(smartsString="", numAtoms=0, numBonds=0, canceled=True)

    monkeypatch.setattr("rdkit.Chem.rdFMCS.FindMCS", _canceled)
    result = mcs_between(ASPIRIN_SMILES, SALICYLIC_SMILES, timeout=1)
    assert result["ok"] is True
    assert result["canceled"] is True


# ── cluster_candidates ───────────────────────────────────────────────────────


def test_butina_eight_molecules_golden():
    result = cluster_candidates(GOLDEN_EIGHT, cutoff=0.4)
    assert result["ok"] is True
    assert result["num_clusters"] == 7
    assert result["num_singletons"] == 6
    assert result["num_valid"] == 8
    assert result["num_invalid"] == 0
    shared = next(c for c in result["clusters"] if c["size"] > 1)
    assert set(shared["members"]) == {ASPIRIN_SMILES, SALICYLIC_SMILES}
    assert shared["representative"] in shared["members"]


def test_butina_cutoff_direction():
    # Aspirin–salicylic Tanimoto is 0.4483: together at 0.4, apart at 0.5.
    together = cluster_candidates([ASPIRIN_SMILES, SALICYLIC_SMILES], cutoff=0.4)
    assert together["num_clusters"] == 1
    apart = cluster_candidates([ASPIRIN_SMILES, SALICYLIC_SMILES], cutoff=0.5)
    assert apart["num_clusters"] == 2


def test_butina_invalid_entries_skipped_not_fatal():
    result = cluster_candidates(["xyz", ASPIRIN_SMILES, SALICYLIC_SMILES], cutoff=0.4)
    assert result["ok"] is True
    assert result["num_valid"] == 2
    assert result["num_invalid"] == 1
    assert result["invalid"] == ["xyz"]
    assert result["num_clusters"] == 1


def test_butina_cutoff_out_of_range_raises():
    for bad in (0, 0.0, -0.1, 1.5):
        with pytest.raises(ValueError):
            cluster_candidates([ASPIRIN_SMILES, SALICYLIC_SMILES], cutoff=bad)
    # Upper bound is inclusive: at 1.0 only identical molecules cluster.
    strict = cluster_candidates([ASPIRIN_SMILES, SALICYLIC_SMILES], cutoff=1.0)
    assert strict["ok"] is True
    assert strict["num_clusters"] == 2


def test_butina_empty_and_all_invalid_are_structured_failures():
    empty = cluster_candidates([])
    assert empty["ok"] is False
    assert empty["error"] == "empty_smiles_list"
    all_bad = cluster_candidates(["xyz", "!!!"])
    assert all_bad["ok"] is False
    assert all_bad["error"] == "no_valid_smiles"
    assert all_bad["invalid"] == ["xyz", "!!!"]


def test_butina_single_string_rejected():
    with pytest.raises(TypeError):
        cluster_candidates(ASPIRIN_SMILES)  # type: ignore[arg-type]


# ── find_substitutes wiring ──────────────────────────────────────────────────


def test_find_substitutes_mcs_explain_and_clusters_on_by_default():
    report = _report("inhibitor")
    assert len(report["candidates"]) == 3
    for cand in report["candidates"]:
        assert cand["mcs"]["ok"] is True
        assert cand["mcs"]["canceled"] is False
        assert cand["mcs"]["num_atoms"] >= 0
        assert cand["cluster_representative"] is True
        assert cand["cluster_size"] == 1
    # All singletons here, so the deduped display (representatives only)
    # equals the full list.
    representatives = [
        c for c in report["candidates"] if c.get("cluster_representative") is not False
    ]
    assert [c["material"] for c in representatives] == [
        c["material"] for c in report["candidates"]
    ]


def test_find_substitutes_top_level_keys_unchanged():
    # P3-2 contract guard: A1 writes row-local keys only, never top-level ones.
    report = _report("inhibitor")
    assert set(report) == {
        "original", "original_in_catalog", "slot_index", "role", "substitute_group",
        "base_metrics", "candidates", "total_considered", "identity", "external",
        "external_meta", "literature", "literature_meta", "surechembl", "surechembl_meta",
        "llm", "llm_meta", "layers_used",
    }


def test_find_substitutes_switch_off_falls_back_to_existing_shape(monkeypatch):
    on = _report("inhibitor")
    assert any("mcs" in cand for cand in on["candidates"])
    monkeypatch.setattr(
        "app.services.substitution.STRUCTURE_ENRICHMENT_ENABLED", False
    )
    off = _report("inhibitor")
    # Same candidates, same order, same scores — only the A1 keys disappear.
    assert [c["material"] for c in off["candidates"]] == [
        c["material"] for c in on["candidates"]
    ]
    assert [c["structural_score"] for c in off["candidates"]] == [
        c["structural_score"] for c in on["candidates"]
    ]
    for cand in off["candidates"]:
        assert "mcs" not in cand
        assert "cluster_id" not in cand
        assert "cluster_representative" not in cand
    assert "candidate_clusters" not in off
    assert "representative_candidates" not in off


def test_find_substitutes_mcs_skipped_when_target_has_no_smiles():
    # Polyamide hardener carries no SMILES: no MCS keys, clustering still runs.
    report = _report("hardener")
    assert report["original"] == "Polyamide hardener"
    assert report["candidates"]
    assert all("mcs" not in cand for cand in report["candidates"])
    assert all("cluster_id" in cand for cand in report["candidates"])
