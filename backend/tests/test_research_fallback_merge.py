"""Regression tests for the fallback-merge fix (test_research_endpoint root cause).

Root cause: after R-1 (``_minmax_norm`` maps all-zero BM25 scores to 0.0), a
fallback evidence item indexed into the registry was re-scored to 0.0 by the
second retrieve, and the merge kept the stale 0.0 copy over the live 0.9
fallback copy, so ``evidence`` came back empty. The merge now keeps the
higher relevance on identifier clash, and the registry is isolated per run
by conftest (``FORMUNEX_COLBERT_INDEX_DIR``), so these tests run against an
empty registry and do not depend on registry history.
"""
from fastapi.testclient import TestClient

from app.domain.schemas import Evidence
from app.main import app
from app.pipeline.research_graph import _merge_fallback_evidence

client = TestClient(app)


def _fake_iter_search(query, source_types, req=None, **kwargs):
    # Same mock shape as tests/test_api.py::test_research_endpoint.
    return ([Evidence(source="literature", identifier="doi:mock", title="Mock study",
                      snippet="Zinc phosphate and polyamide hardener formulation.", relevance=0.9)], {})


def test_research_endpoint_fallback_evidence_survives_merge(monkeypatch):
    """Empty registry + mocked fallback: evidence must be non-empty.

    Pins the fixed behaviour end to end: the fallback mock (relevance 0.9)
    must survive the second-round merge even though the registry copy of the
    same document re-scores to 0.0.
    """
    monkeypatch.setattr("app.services.literature.iter_search", _fake_iter_search)
    payload = {"domain": "degreaser", "substrate": "carbon_steel", "cleaning_efficiency": 95, "ph_target": 12.5}
    r = client.post("/api/research", json=payload)
    assert r.status_code == 200
    body = r.json()
    assert body["recommended"]
    assert body["evidence"]


def test_merge_fallback_evidence_keeps_higher_relevance():
    """Unit pin: on identifier clash the merge keeps the higher relevance."""
    retrieved = [Evidence(source="literature", identifier="doi:mock", title="Mock study",
                          snippet="Zinc phosphate and polyamide hardener formulation.", relevance=0.0)]
    fallback = [Evidence(source="literature", identifier="doi:mock", title="Mock study",
                         snippet="Zinc phosphate and polyamide hardener formulation.", relevance=0.9)]
    merged = _merge_fallback_evidence(retrieved, fallback)
    assert len(merged) == 1
    assert merged[0].relevance == 0.9
    # Reverse direction: a higher retrieved score is kept over a lower fallback one.
    merged = _merge_fallback_evidence(
        [Evidence(source="literature", identifier="doi:x", title="X", snippet="s", relevance=0.8)],
        [Evidence(source="literature", identifier="doi:x", title="X", snippet="s", relevance=0.3)],
    )
    assert len(merged) == 1
    assert merged[0].relevance == 0.8
    # Disjoint keys are concatenated, order preserved.
    merged = _merge_fallback_evidence(
        [Evidence(source="literature", identifier="doi:a", title="A", snippet="s", relevance=0.5)],
        [Evidence(source="literature", identifier="doi:b", title="B", snippet="s", relevance=0.6)],
    )
    assert [e.identifier for e in merged] == ["doi:a", "doi:b"]
