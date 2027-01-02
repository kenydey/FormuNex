"""Audit 2027-01-01 batch 0 cluster C, F1 (backend parallel path): saving a
formulation version must not append to another project's lineage.

The frontend matched lineages by name+domain globally; it is project-scoped
now, and the store enforces the same boundary for direct API callers.
Unscoped (NULL-project) lineages remain claimable, matching
``find_lineages(include_unscoped=True)``.
"""
from __future__ import annotations

import pytest

from app.db.database import Base, make_engine, make_session_factory
from app.domain.schemas import Formulation, Ingredient, ProductDomain
from app.services.formulation_history import FormulationHistoryStore


def _form(name: str = "Primer") -> Formulation:
    return Formulation(
        name=name,
        domain=ProductDomain.anticorrosion_coating,
        ingredients=[Ingredient(name="Epoxy", role="resin", weight_pct=100.0)],
    )


@pytest.fixture()
def store(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path}/lineage.db")
    Base.metadata.create_all(engine)
    return FormulationHistoryStore(make_session_factory(engine))


def test_append_to_foreign_lineage_by_parent_rejected(store):
    root = store.save_version(_form(), project_id="proj-A", created_by="alice")
    with pytest.raises(ValueError, match="其他项目"):
        store.save_version(_form(), parent_version_id=root.id,
                           project_id="proj-B", created_by="bob")
    assert len(store.lineage(root.lineage_id)) == 1


def test_append_to_foreign_lineage_by_lineage_id_rejected(store):
    root = store.save_version(_form(), project_id="proj-A")
    with pytest.raises(ValueError, match="其他项目"):
        store.save_version(_form(), lineage_id=root.lineage_id, project_id="proj-B")
    assert len(store.lineage(root.lineage_id)) == 1


def test_same_project_append_and_project_inheritance(store):
    root = store.save_version(_form(), project_id="proj-A")
    child = store.save_version(_form(), parent_version_id=root.id, project_id="proj-A")
    assert child.project_id == "proj-A" and child.version == 2
    # Omitting project_id inherits the lineage's project, not NULL.
    grandchild = store.save_version(_form(), parent_version_id=child.id)
    assert grandchild.project_id == "proj-A" and grandchild.version == 3


def test_unscoped_lineage_still_claimable(store):
    root = store.save_version(_form())  # legacy NULL-project lineage
    child = store.save_version(_form(), parent_version_id=root.id, project_id="proj-B")
    assert child.lineage_id == root.lineage_id and child.project_id == "proj-B"


def test_lineage_parent_mismatch_rejected(store):
    a = store.save_version(_form("A"), project_id="proj-A")
    b = store.save_version(_form("B"), project_id="proj-A")
    with pytest.raises(ValueError, match="不一致"):
        store.save_version(_form(), lineage_id=a.lineage_id,
                           parent_version_id=b.id, project_id="proj-A")
