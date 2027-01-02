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
