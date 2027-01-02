"""Audit 2027-01-01 batch 0 cluster C, N-02: dispatch must not move another
project's DOE plan into the caller's project.

Root cause: the API only checked ``doe.write`` on the request's
``project_id`` and ``tasks.dispatch_plan`` never compared it with the
plan's stored project — naming your own project while passing a foreign
``doe_plan_id`` dispatched its runs as your lab tasks (factors in the
response, foreign plan advanced to ``active``). Omitting ``project_id``
fell back to the plan's project with only a global permission check.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings

PW = "Fx-Dispatch-2026-ok"
PROJ_A = "proj-A"
PROJ_B = "proj-B"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FORMUNEX_DB_URL", f"sqlite:///{tmp_path / 'dispatch.db'}")
    monkeypatch.setenv("FORMUNEX_API_AUTH_ENABLED", "false")
    monkeypatch.setenv("FORMUNEX_AUTH_JWT_SECRET", "dispatch-secret-" + "z" * 40)
    monkeypatch.setenv("FORMUNEX_PLM_STORAGE_DIR", str(tmp_path / "files"))
    get_settings.cache_clear()
    from app.db.database import default_session_factory
    from app.db.models import ProjectRow
    from app.db.models_identity import ProjectMemberRow
    from app.services.identity import accounts
    from app.services.identity.rbac import sync_builtin_roles

    with default_session_factory()() as s:
        sync_builtin_roles(s)
        s.flush()
        s.add_all([ProjectRow(id=PROJ_A, title=PROJ_A), ProjectRow(id=PROJ_B, title=PROJ_B)])
        accounts.create_user(s, username="lead", password=PW, roles=["project_lead"])
        # Holds doe.write only inside proj-B.
        lead_b = accounts.create_user(s, username="lead_b", password=PW, roles=None)
        s.flush()
        s.add(ProjectMemberRow(project_id=PROJ_B, user_id=lead_b.id, role_code="project_lead"))
        s.commit()
    from app.main import app

    c = TestClient(app)
    h = {n: {"Authorization": "Bearer " + c.post(
        "/api/identity/login", json={"username": n, "password": PW}).json()["access_token"]}
        for n in ("lead", "lead_b")}
    yield {"c": c, "h": h}
    get_settings.cache_clear()


def _plan(env, project_id: str) -> str:
    r = env["c"].post("/api/doe/designs/orthogonal", json={
        "factors": [{"name": "F1", "levels": [10, 20]}],
        "persist": True, "project_id": project_id})
    assert r.status_code == 200, r.text
    return r.json()["plan"]["plan_id"]


def _dispatch(env, who: str, plan_id: str, **extra):
    return env["c"].post("/api/lab/tasks/dispatch", headers=env["h"][who], json={
        "doe_plan_id": plan_id, "metrics": ["density_g_cm3"],
        "domain": "anticorrosion_coating", **extra})


def test_foreign_plan_cannot_be_dispatched_into_own_project(env):
    plan_a = _plan(env, PROJ_A)
    r = _dispatch(env, "lead_b", plan_a, project_id=PROJ_B)
    assert r.status_code == 403, r.text
    # Nothing created in proj-B and the foreign plan was not advanced.
    tasks = env["c"].get("/api/lab/tasks", params={"project_id": PROJ_B}).json()
    assert tasks == []
    plan = env["c"].get(f"/api/doe/plans/{plan_a}").json()
    assert plan["status"] == "draft"


def test_omitting_project_id_is_authorised_against_plan_project(env):
    plan_a = _plan(env, PROJ_A)
    # lead_b has no doe.write in proj-A; omission must not fall back past it.
    r = _dispatch(env, "lead_b", plan_a)
    assert r.status_code == 403, r.text
    assert env["c"].get("/api/lab/tasks", params={"doe_plan_id": plan_a}).json() == []


def test_own_plan_dispatch_still_works_with_and_without_project(env):
    plan_b = _plan(env, PROJ_B)
    r = _dispatch(env, "lead_b", plan_b)  # falls back to the plan's project
    assert r.status_code == 201, r.text
    created = r.json()["created"]
    assert created and all(t["project_id"] == PROJ_B for t in created)
    # Idempotent re-dispatch naming the same project stays a no-op success.
    r2 = _dispatch(env, "lead_b", plan_b, project_id=PROJ_B)
    assert r2.status_code == 201, r2.text
    assert r2.json()["created"] == []


def test_service_rejects_mismatch_even_for_global_caller(tmp_path):
    """Defence in depth: the service itself refuses, permission aside."""
    from app.db import doe_plan_store
    from app.db.database import Base, make_engine, make_session_factory
    from app.db.models import ProjectRow
    from app.domain.schemas import DOEFactor, DOEPlan, DOERun, ProductDomain
    from app.services.lab import tasks
    from app.services.lab.methods import LabForbidden

    engine = make_engine(f"sqlite:///{tmp_path}/svc.db")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    plan = DOEPlan(
        design="lhs",
        factors=[DOEFactor(name="x", low=0.0, high=1.0)],
        runs=[DOERun(run_id=1, coded={"x": 0.0}, natural={"x": 0.0})],
        plan_id="dp-a",
        domain=ProductDomain.surface_treatment,
    )
    with factory() as s:
        s.add_all([ProjectRow(id=PROJ_A), ProjectRow(id=PROJ_B)])
        s.commit()
        doe_plan_store.save(s, plan, project_id=PROJ_A)
        s.commit()
        with pytest.raises(LabForbidden):
            tasks.dispatch_plan(s, "dp-a", metrics=[{"metric": "m"}],
                                user_id="u1", project_id=PROJ_B)
        s.rollback()
        out = tasks.dispatch_plan(s, "dp-a", metrics=[{"metric": "m"}],
                                  user_id="u1", project_id=PROJ_A)
        assert out["created"] and out["created"][0].project_id == PROJ_A
