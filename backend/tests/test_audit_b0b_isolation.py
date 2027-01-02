"""Audit batch-0 cluster B isolation regressions (KB26-01/02/03/04/05).

Each test pins the cross-project leak the 2027-01-01 audit proved and the
fail-closed semantics chosen for the fix.
"""
from __future__ import annotations

import pytest

from app.config import get_settings
from app.db.database import Base, make_engine, make_session_factory


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setenv("FORMUNEX_API_AUTH_ENABLED", "false")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture()
def db_factory(tmp_path, monkeypatch):
    import app.db.chunk_store as chunk_store_mod
    import app.db.database as db_mod
    import app.db.entity_store as entity_store_mod
    import app.db.source_store as source_store_mod
    import app.db.wiki_store as wiki_store_mod
    from app.db.chunk_store import ChunkStore
    from app.db.entity_store import EntityStore
    from app.db.source_store import SourceStore
    from app.db.wiki_store import WikiStore

    engine = make_engine(f"sqlite:///{tmp_path}/b0b.db")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    monkeypatch.setattr(db_mod, "default_session_factory", lambda: factory)
    monkeypatch.setattr(chunk_store_mod, "_store", ChunkStore(factory))
    monkeypatch.setattr(source_store_mod, "_store", SourceStore(factory))
    monkeypatch.setattr(entity_store_mod, "_store", EntityStore(factory))
    wiki_root = tmp_path / "wiki"
    wiki_root.mkdir()
    monkeypatch.setattr(wiki_store_mod, "_store", WikiStore(factory, root=wiki_root))
    return factory


def _seed_source(factory, sid, project_id, *, archived=False):
    from app.db.models import SourceDocument

    with factory() as session:
        session.add(
            SourceDocument(
                id=sid,
                project_id=project_id,
                content_hash=f"h-{sid}",
                archived=archived,
            )
        )
        session.commit()


# ── KB26-01: hybrid structure-search augmentation project filter ─────────


def test_structure_augment_respects_project_scope(db_factory, monkeypatch):
    import app.services.chem_extract as chem_extract
    import app.services.structure_index as structure_index
    from app.db.chunk_store import get_chunk_store
    from app.db.models import DocumentChunk
    from app.services.hybrid_search import _augment_with_structure_search

    _seed_source(db_factory, "s-a", "p-a")
    _seed_source(db_factory, "s-b", "p-b")
    _seed_source(db_factory, "s-g", None)
    store = get_chunk_store()
    store.replace_for_source("s-a", [{"text": "chunk-a"}])
    store.replace_for_source("s-b", [{"text": "chunk-b-secret"}])
    store.replace_for_source("s-g", [{"text": "chunk-global"}])
    with db_factory() as session:
        ids = [r.id for r in session.query(DocumentChunk.id).all()]

    monkeypatch.setattr(structure_index, "rdkit_available", lambda: True)
    monkeypatch.setattr(
        structure_index,
        "search_similar_structures",
        lambda smi, threshold=0.7, limit=5: [{"chunk_id": i} for i in ids],
    )
    monkeypatch.setattr(
        chem_extract,
        "extract_smiles",
        lambda q: [{"canonical": "CCO", "raw": "CCO"}],
    )

    def texts(**kw):
        out = _augment_with_structure_search("CCO", [], 10, **kw)
        return {getattr(r, "text", "") for r in out}

    # Project scope: own + global, never the other project's chunk.
    assert texts(project_id="p-a", include_global=True) == {
        "chunk-a",
        "chunk-global",
    }
    assert texts(project_id="p-a", include_global=False) == {"chunk-a"}
    assert texts(project_id="p-b", include_global=False) == {"chunk-b-secret"}


# ── KB26-02: ColBERT registry project dimension + source cleanup ────────


@pytest.fixture()
def colbert_settings(tmp_path):
    from app.config import Settings

    return Settings(colbert_index_dir=str(tmp_path / "idx"))


def _ev(identifier, title, snippet, source="local"):
    from app.domain.schemas import Evidence

    return Evidence(
        source=source,
        identifier=identifier,
        title=title,
        snippet=snippet,
        relevance=0.5,
    )


def test_colbert_search_project_scope(colbert_settings):
    from app.services import colbert_store

    colbert_store.index_evidence(
        [_ev("a.pdf", "A doc", "zinc phosphate primer alpha secret")],
        settings=colbert_settings,
        project_id="p-a",
        source_id="s-a",
    )
    colbert_store.index_evidence(
        [_ev("seed:1", "Seed", "zinc phosphate primer global knowledge", "seed")],
        settings=colbert_settings,
    )

    def titles(**kw):
        hits = colbert_store.search(
            "zinc phosphate primer", k=10, settings=colbert_settings, **kw
        )
        return {h.evidence.title for h in hits}

    assert titles(project_id="p-a") == {"A doc", "Seed"}
    assert titles(project_id="p-a", include_global=False) == {"A doc"}
    assert titles(project_id="p-b") == {"Seed"}
    # Unscoped search sees global corpus only, never project snippets.
    assert titles() == {"Seed"}


def test_colbert_remove_for_source_and_restamp(colbert_settings):
    from app.services import colbert_store

    colbert_store.index_evidence(
        [_ev("a.pdf", "A doc", "epoxy crosslinker alpha")],
        settings=colbert_settings,
        project_id="p-a",
        source_id="s-a",
    )
    # Same identifier/content under another project is a separate entry,
    # not an overwrite of p-a's scope.
    colbert_store.index_evidence(
        [_ev("a.pdf", "A doc", "epoxy crosslinker alpha")],
        settings=colbert_settings,
        project_id="p-b",
        source_id="s-b",
    )
    assert colbert_store.remove_for_source(
        "s-a", settings=colbert_settings
    ) == 1
    hits_b = colbert_store.search(
        "epoxy crosslinker", k=10, settings=colbert_settings, project_id="p-b"
    )
    assert {h.evidence.title for h in hits_b} == {"A doc"}
    hits_a = colbert_store.search(
        "epoxy crosslinker", k=10, settings=colbert_settings, project_id="p-a"
    )
    assert hits_a == []

    assert colbert_store.restamp_source_project(
        "s-b", "p-c", settings=colbert_settings
    ) == 1
    assert colbert_store.search(
        "epoxy crosslinker", k=10, settings=colbert_settings, project_id="p-b"
    ) == []
    assert colbert_store.search(
        "epoxy crosslinker", k=10, settings=colbert_settings, project_id="p-c"
    )


def test_colbert_legacy_registry_local_entries_quarantined(colbert_settings):
    import json

    from app.services import colbert_store

    path = colbert_store._evidence_registry_path(
        colbert_settings, colbert_settings.colbert_collection
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    legacy = {
        "old-upload": _ev(
            "old.pdf", "Old upload", "chromate conversion coating legacy"
        ).model_dump(),
        "old-paper": _ev(
            "10.1/x",
            "Old paper",
            "chromate conversion coating published",
            "literature",
        ).model_dump(),
    }
    path.write_text(json.dumps(legacy), encoding="utf-8")

    hits = colbert_store.search(
        "chromate conversion coating", k=10, settings=colbert_settings
    )
    assert {h.evidence.title for h in hits} == {"Old paper"}
    hits_a = colbert_store.search(
        "chromate conversion coating",
        k=10,
        settings=colbert_settings,
        project_id="p-a",
    )
    assert {h.evidence.title for h in hits_a} == {"Old paper"}


def test_colbert_true_branch_drops_unknown_and_cross_project(
    colbert_settings, monkeypatch
):
    """ragatouille branch: hits not in the scoped registry are dropped
    (deleted docs must not resurrect from index content), and
    source_types filtering applies there too."""
    from app.services import colbert_store

    colbert_store.index_evidence(
        [_ev("a.pdf", "A doc", "silane coupling agent alpha")],
        settings=colbert_settings,
        project_id="p-a",
        source_id="s-a",
    )
    colbert_store.index_evidence(
        [_ev("paper1", "Paper", "silane coupling agent published", "literature")],
        settings=colbert_settings,
    )

    class _FakeModel:
        def search(self, query, k, index_name):
            return [
                {"document_id": "a.pdf", "content": "silane alpha", "score": 0.9},
                {"document_id": "paper1", "content": "silane paper", "score": 0.8},
                {"document_id": "deleted-doc", "content": "silane ghost", "score": 0.99},
            ]

    monkeypatch.setattr(
        colbert_store, "active_backend", lambda settings=None: "colbert"
    )
    monkeypatch.setattr(
        colbert_store, "_get_ragatouille_model", lambda settings: _FakeModel()
    )

    hits_b = colbert_store.search(
        "silane", k=10, settings=colbert_settings, project_id="p-b"
    )
    assert {h.doc_id for h in hits_b} == {"paper1"}
    hits_a = colbert_store.search(
        "silane",
        k=10,
        settings=colbert_settings,
        project_id="p-a",
        source_types=["local"],
    )
    assert {h.doc_id for h in hits_a} == {"a.pdf"}
