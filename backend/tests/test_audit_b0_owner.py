"""Audit batch 0 cluster A, P1-1: owner isolation must work for JWT users.

Root cause: experiments/chat resolved the caller with
``get_current_owner``, which is always ``"default"`` for a JWT login
unless ``FORMUNEX_MULTI_USER`` is on — so ``assert_owner`` never fired
and JWT-created campaigns were owner-less. Multi-account semantics:
owner logic stays and takes effect via ``request_owner`` (SR-014);
legacy owner-less / ``"default"`` rows keep the grandfather rule.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.api import experiments as experiments_api
from app.api.chat import ChatRequestValidated, _bind_owner
from app.db.campaign_store import LocalCampaignStore, reset_campaign_store
from app.db.database import default_session_factory
from app.db.models import Campaign
from app.db.models_identity import UserRow, UserSessionRow
from app.domain.schemas import DOEPlan, DOERun, ProductDomain
from app.services.identity import tokens
from tests.alembic_helpers import run_upgrade


def _plan() -> DOEPlan:
    return DOEPlan(
        design="lhs",
        factors=[],
        runs=[DOERun(run_id=1, coded={}, natural={"Zinc phosphate": 8.0})],
        notes="test",
        plan_id="audit-b0",
        domain=ProductDomain.anticorrosion_coating,
    )


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_url = f"sqlite:///{tmp_path}/audit_b0_owner.db"
    run_upgrade(db_url, monkeypatch)
    monkeypatch.setenv("FORMUNEX_DB_URL", db_url)
    monkeypatch.delenv("FORMUNEX_MULTI_USER", raising=False)
    reset_campaign_store(LocalCampaignStore(default_session_factory()))
    with default_session_factory()() as s:
        for uid in ("u1", "u2"):
            s.add(UserRow(id=uid, username=uid, display_name=uid, is_active=True))
            s.add(UserSessionRow(
                id=f"s-{uid}", user_id=uid, token_hash=(uid[-1] * 64),
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            ))
        # u1's campaign (with a searchable row) + a legacy owner-less one.
        s.add(Campaign(
            name="u1 campaign", owner_id="u1",
            sample_refs=[{
                "id": 1, "item_id": "fm_1_1", "status": "Pending",
                "tags": ["auditb0tag"], "note": "", "planned_params": {},
                "measurements": {},
            }],
        ))
        s.add(Campaign(name="legacy campaign", owner_id=None, sample_refs=[]))
        s.commit()
        ids = {c.name: c.id for c in s.query(Campaign).all()}
    app = FastAPI()
    app.include_router(experiments_api.router)
    yield TestClient(app), ids
    reset_campaign_store(None)


def _auth(uid: str) -> dict:
    tok, _ttl = tokens.issue_access_token(uid, f"s-{uid}")
    return {"Authorization": f"Bearer {tok}"}


def test_jwt_created_campaign_carries_the_login_id_as_owner(env):
    client, _ids = env
    r = client.post(
        "/api/experiments/workbench/campaigns",
        json={"plan": _plan().model_dump()},
        headers=_auth("u1"),
    )
    assert r.status_code == 200, r.text
    cid = r.json()["campaign_id"]
    with default_session_factory()() as s:
        assert s.get(Campaign, cid).owner_id == "u1"
    # ...and the other signed-in user cannot read or sync it.
    assert client.get(f"/api/experiments/workbench/{cid}", headers=_auth("u2")).status_code == 403
    assert client.get(f"/api/experiments/workbench/{cid}", headers=_auth("u1")).status_code == 200


def test_other_users_campaign_is_hidden_from_list_and_search(env):
    client, ids = env
    mine = ids["u1 campaign"]
    listed_u2 = client.get("/api/experiments/workbench/campaigns", headers=_auth("u2")).json()
    assert mine not in {c["id"] for c in listed_u2}
    # Legacy owner-less rows stay visible (grandfather).
    assert ids["legacy campaign"] in {c["id"] for c in listed_u2}
    listed_u1 = client.get("/api/experiments/workbench/campaigns", headers=_auth("u1")).json()
    assert mine in {c["id"] for c in listed_u1}
    # No identity (service key / single-user): everything, as before.
    listed_anon = client.get("/api/experiments/workbench/campaigns").json()
    assert mine in {c["id"] for c in listed_anon}

    hits_u2 = client.get("/api/experiments/search", params={"q": "auditb0tag"}, headers=_auth("u2")).json()
    assert hits_u2 == []
    hits_u1 = client.get("/api/experiments/search", params={"q": "auditb0tag"}, headers=_auth("u1")).json()
    assert [h["campaign_id"] for h in hits_u1] == [mine]


def test_campaign_scoped_reads_without_a_guard_now_check_owner(env):
    client, ids = env
    cid = ids["u1 campaign"]
    for path in (
        f"/api/experiments/workbench/{cid}/quality",
        f"/api/experiments/workbench/{cid}/rows/1/versions",
        f"/api/experiments/workbench/{cid}/rows/1/lineage",
        f"/api/experiments/workbench/{cid}/rounds",
        f"/api/experiments/workbench/{cid}/bias-trend",
        f"/api/experiments/workbench/{cid}/attachment-counts",
    ):
        assert client.get(path, headers=_auth("u2")).status_code == 403, path
        assert client.get(path, headers=_auth("u1")).status_code == 200, path
    # Legacy campaign: any signed-in user, as before.
    legacy = ids["legacy campaign"]
    assert client.get(f"/api/experiments/workbench/{legacy}/quality", headers=_auth("u2")).status_code == 200
    # Missing campaign keeps each endpoint's not-found contract.
    assert client.get("/api/experiments/workbench/424242/quality", headers=_auth("u2")).status_code == 404
    assert client.get("/api/experiments/workbench/424242/rounds", headers=_auth("u2")).status_code == 200


def test_chat_binds_the_jwt_login_id_as_owner(env):
    _client, _ids = env
    tok, _ttl = tokens.issue_access_token("u1", "s-u1")
    request = Request({
        "type": "http", "method": "POST", "path": "/api/chat",
        "headers": [(b"authorization", f"Bearer {tok}".encode())],
        "query_string": b"",
    })
    req = ChatRequestValidated(question="盐雾平均值？", sources=[])
    _bind_owner(req, request)
    assert req._owner_id == "u1"
