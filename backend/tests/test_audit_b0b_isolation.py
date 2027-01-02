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


# ── KB26-04: wiki upsert exact-scope + compile fallback path ────────────


def _wiki_md(title, summary, **kw):
    from app.services.wiki.schema import dump_page

    return dump_page(
        kind=kw.pop("kind", "material"),
        title=title,
        entity_id=f"material:{title}",
        norm_key=title.lower(),
        source_ids=["s1"],
        summary=summary,
        **kw,
    )


def test_wiki_upsert_unscoped_cannot_overwrite_project_page(db_factory):
    from app.db.wiki_store import WikiProjectCollisionError, get_wiki_store

    wiki = get_wiki_store()
    wiki.upsert_page(
        path="materials/epoxy-a.md",
        kind="material",
        title="Epoxy A",
        norm_key="epoxy a",
        entity_id="material:epoxy-a",
        markdown=_wiki_md("Epoxy A", "项目甲秘密配方。"),
        source_ids=["s1"],
        project_id="p-a",
    )
    # No project_id (review/lint style callers before the fix) must refuse.
    with pytest.raises(WikiProjectCollisionError):
        wiki.upsert_page(
            path="materials/epoxy-a.md",
            kind="material",
            title="Epoxy A",
            norm_key="epoxy a",
            entity_id="material:epoxy-a",
            markdown=_wiki_md("Epoxy A", "被覆盖。"),
            source_ids=["s1"],
        )
    assert "项目甲秘密配方" in (wiki.read_markdown("materials/epoxy-a.md") or "")
    # Exact-scope maintenance write still works.
    wiki.upsert_page(
        path="materials/epoxy-a.md",
        kind="material",
        title="Epoxy A",
        norm_key="epoxy a",
        entity_id="material:epoxy-a",
        markdown=_wiki_md("Epoxy A", "项目甲更新。"),
        source_ids=["s1"],
        project_id="p-a",
    )
    assert "项目甲更新" in (wiki.read_markdown("materials/epoxy-a.md") or "")


def test_wiki_compile_second_project_gets_own_page(db_factory, monkeypatch):
    """Same material compiled by two projects: second project gets a
    scoped fallback page, first project's page/evidence untouched, and
    the global page is never claimed."""
    from app.db.wiki_store import get_wiki_store
    from app.services.wiki.compile import _resolve_scoped_path

    wiki = get_wiki_store()
    wiki.upsert_page(
        path="materials/epoxy.md",
        kind="material",
        title="Epoxy",
        norm_key="epoxy",
        entity_id="material:epoxy",
        markdown=_wiki_md("Epoxy", "全局环氧页。"),
        source_ids=["s-g"],
    )
    path_a, md_a = _resolve_scoped_path(wiki, "materials/epoxy.md", "p-a")
    assert path_a != "materials/epoxy.md" and md_a is None
    wiki.upsert_page(
        path=path_a,
        kind="material",
        title="Epoxy",
        norm_key="epoxy",
        entity_id="material:epoxy",
        markdown=_wiki_md("Epoxy", "项目甲环氧页。"),
        source_ids=["s-a"],
        project_id="p-a",
    )
    # Same project resolves to its own page with its markdown.
    again, md_again = _resolve_scoped_path(wiki, "materials/epoxy.md", "p-a")
    assert again == path_a and "项目甲" in (md_again or "")
    # Other project gets a different fallback, no evidence bleed.
    path_b, md_b = _resolve_scoped_path(wiki, "materials/epoxy.md", "p-b")
    assert path_b not in ("materials/epoxy.md", path_a) and md_b is None
    # Global scope keeps the canonical page.
    path_g, md_g = _resolve_scoped_path(wiki, "materials/epoxy.md", None)
    assert path_g == "materials/epoxy.md" and "全局" in (md_g or "")


# ── KB26-03: wiki DOE constraints project scope ─────────────────────────


def test_wiki_doe_constraints_project_scope(db_factory, monkeypatch):
    monkeypatch.setenv("FORMUNEX_WIKI_ENABLED", "true")
    monkeypatch.setenv("FORMUNEX_WIKI_DOE_CONSTRAINTS", "true")
    get_settings.cache_clear()
    from app.db.wiki_store import get_wiki_store
    from app.services.wiki.constraints import wiki_forbidden, wiki_parameter_bounds

    wiki = get_wiki_store()
    wiki.upsert_page(
        path="systems/cure-temp-a.md",
        kind="system",
        title="cure_temp",
        norm_key="cure-temp",
        entity_id="system:cure-temp",
        markdown=_wiki_md(
            "cure_temp",
            "项目甲固化温度。",
            kind="system",
            bounds=[{"name": "cure_temp", "min": 80, "max": 120, "unit": "C"}],
            forbidden=["cure_temp > 120 C 项目甲禁区"],
        ),
        source_ids=["s-a"],
        project_id="p-a",
    )
    wiki.upsert_page(
        path="systems/cure-temp-g.md",
        kind="system",
        title="cure_temp",
        norm_key="cure-temp",
        entity_id="system:cure-temp",
        markdown=_wiki_md(
            "cure_temp",
            "全局固化温度。",
            kind="system",
            bounds=[{"name": "cure_temp", "min": 60, "max": 150, "unit": "C"}],
        ),
        source_ids=["s-g"],
    )

    def bound_maxes(**kw):
        return {b["max"] for b in wiki_parameter_bounds(**kw)}

    assert bound_maxes(project_id="p-a") == {120, 150}
    assert bound_maxes(project_id="p-b") == {150}
    assert bound_maxes() == {150}
    assert {f["text"] for f in wiki_forbidden(project_id="p-b")} == set()
    assert wiki_forbidden(project_id="p-a")


# ── KB26-05: KG graph query project dimension ───────────────────────────


def _seed_kg(db_factory):
    from app.db.entity_store import get_entity_store

    _seed_source(db_factory, "src-a", "p-a")
    _seed_source(db_factory, "src-b", "p-b")
    _seed_source(db_factory, "src-g", None)
    _seed_source(db_factory, "src-arch", "p-a", archived=True)
    store = get_entity_store()
    with store._session_factory() as session:
        for eid, name in (
            ("chem:a", "Chromate"),
            ("chem:b", "Zinc phosphate"),
            ("chem:c", "Silane"),
            ("chem:d", "Epoxy"),
        ):
            store.upsert_entity(
                session,
                id=eid,
                kind="chemical",
                canonical_name=name,
                composition_status="resolved",
            )
        # b substitutes a: evidenced by p-a doc + global doc (merged refs)
        store.merge_semantic_link(
            session,
            src_entity_id="chem:b",
            dst_entity_id="chem:a",
            link_type="substitutes",
            confidence=0.9,
            evidence_ref={
                "source_id": "src-a",
                "chunk_id": "c1",
                "sentence": "p-a secret sentence",
                "confidence": 0.9,
            },
        )
        store.merge_semantic_link(
            session,
            src_entity_id="chem:b",
            dst_entity_id="chem:a",
            link_type="substitutes",
            confidence=0.8,
            evidence_ref={
                "source_id": "src-g",
                "chunk_id": "c2",
                "sentence": "global sentence",
                "confidence": 0.8,
            },
        )
        # c substitutes a: only p-b evidence
        store.merge_semantic_link(
            session,
            src_entity_id="chem:c",
            dst_entity_id="chem:a",
            link_type="substitutes",
            confidence=0.85,
            evidence_ref={
                "source_id": "src-b",
                "chunk_id": "c3",
                "sentence": "p-b secret sentence",
                "confidence": 0.85,
            },
        )
        # d synergizes a: only archived p-a evidence
        store.merge_semantic_link(
            session,
            src_entity_id="chem:d",
            dst_entity_id="chem:a",
            link_type="synergizes",
            confidence=0.7,
            evidence_ref={
                "source_id": "src-arch",
                "chunk_id": "c4",
                "sentence": "archived sentence",
                "confidence": 0.7,
            },
        )
        session.commit()
    return store


def test_kg_relations_project_scope_and_sentence_pruning(db_factory):
    from app.services.kg.graph_query import get_entity_relations

    _seed_kg(db_factory)

    def view(**kw):
        rels = get_entity_relations("chem:a", limit=50, **kw)
        return {
            (r.source_entity_id, r.target_entity_id): {
                e.sentence for e in r.evidence
            }
            for r in rels
        }

    # p-b: b->a visible via global ref only, p-a sentence pruned;
    # c->a visible (own), archived d->a invisible.
    assert view(project_id="p-b") == {
        ("chem:b", "chem:a"): {"global sentence"},
        ("chem:c", "chem:a"): {"p-b secret sentence"},
    }
    # p-a: own + global sentences, c->a (p-b only) invisible.
    assert view(project_id="p-a") == {
        ("chem:b", "chem:a"): {"p-a secret sentence", "global sentence"},
    }
    # Unscoped: global only.
    assert view() == {("chem:b", "chem:a"): {"global sentence"}}


def test_kg_discover_and_path_and_resolver_scope(db_factory):
    from app.db.entity_store import get_entity_store
    from app.services.kg.graph_query import discover_substitutes, find_path

    store = _seed_kg(db_factory)

    subs_b = discover_substitutes("chem:a", limit=10, project_id="p-b")
    assert {c.entity_id for c in subs_b.substitutes} == {"chem:b", "chem:c"}
    subs_a = discover_substitutes("chem:a", limit=10, project_id="p-a")
    assert {c.entity_id for c in subs_a.substitutes} == {"chem:b"}
    # Path c->a exists only in p-b scope.
    assert find_path("chem:c", "chem:a", project_id="p-b").found
    assert not find_path("chem:c", "chem:a", project_id="p-a").found
    assert not find_path("chem:c", "chem:a").found
    # Resolver one-hop expansion follows the same scope.
    assert store.linked_dst_ids("chem:c", project_id="p-b") == ["chem:a"]
    assert store.linked_dst_ids("chem:c", project_id="p-a") == []
    assert store.linked_dst_ids("chem:b") == ["chem:a"]


def test_kg_material_graph_project_scan_not_truncated_by_global_rank(
    db_factory, monkeypatch
):
    """Project links ranked below the global confidence cut must still
    be found (paged scan), and scanned_links reports the real scan."""
    monkeypatch.setenv("FORMUNEX_KG_ENABLED", "true")
    get_settings.cache_clear()
    from app.db.entity_store import get_entity_store
    from app.services.kg.material_graph import build_material_graph

    _seed_source(db_factory, "src-a", "p-a")
    _seed_source(db_factory, "src-g", None)
    store = get_entity_store()
    with store._session_factory() as session:
        for i in range(6):
            store.upsert_entity(
                session,
                id=f"chem:g{i}",
                kind="chemical",
                canonical_name=f"G{i}",
                composition_status="resolved",
            )
        store.upsert_entity(
            session,
            id="chem:pa",
            kind="chemical",
            canonical_name="PA",
            composition_status="resolved",
        )
        # Five high-confidence global links fill the first scan page.
        for i in range(5):
            store.merge_semantic_link(
                session,
                src_entity_id=f"chem:g{i}",
                dst_entity_id=f"chem:g{i + 1}",
                link_type="substitutes",
                confidence=0.99 - i * 0.01,
                evidence_ref={"source_id": "src-g", "sentence": "g"},
            )
        # The project's only link ranks last.
        store.merge_semantic_link(
            session,
            src_entity_id="chem:pa",
            dst_entity_id="chem:g0",
            link_type="substitutes",
            confidence=0.1,
            evidence_ref={"source_id": "src-a", "sentence": "a"},
        )
        session.commit()

    graph = build_material_graph(
        relation_types=["substitutes"], limit=50, scan_links=5, project_id="p-a"
    )
    assert {(e["source"], e["target"]) for e in graph["edges"]} == {
        ("chem:pa", "chem:g0")
    }
    assert graph["meta"]["scanned_links"] == 6
    assert graph["meta"]["visible_links"] == 1
