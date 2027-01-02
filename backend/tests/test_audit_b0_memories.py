"""Audit batch 0 cluster A, P1-3 (+ 05-chat memories item).

``GET /api/memories?scope=user&scope_id=<other>`` returned another
user's personal memories and ``DELETE`` removed them, with only the
``knowledge.write`` RBAC gate. A signed-in caller now only lists /
deletes their own user-scope rows; the service-key caller keeps the
legacy unrestricted view. Service layer: a known actor cannot
remember/recall/forget another user's scope, key/value are capped,
and bearer/PEM/connection-string secrets are write-gated.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import memories as memories_api
from app.db.database import default_session_factory
from app.db.models_identity import UserRow, UserSessionRow
from app.services import agent_memory
from app.services.agent_memory import MemoryRejected
from app.services.identity import tokens
from tests.alembic_helpers import run_upgrade


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_url = f"sqlite:///{tmp_path}/audit_b0_mem.db"
    run_upgrade(db_url, monkeypatch)
    monkeypatch.setenv("FORMUNEX_DB_URL", db_url)
    sf = default_session_factory()
    with sf() as s:
        for uid in ("u1", "u2"):
            s.add(UserRow(id=uid, username=uid, display_name=uid, is_active=True))
            s.add(UserSessionRow(
                id=f"s-{uid}", user_id=uid, token_hash=(uid[-1] * 64),
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            ))
        s.commit()
    agent_memory.remember("user", "u1", "uk1", "u1 的个人偏好", session_factory=sf)
    agent_memory.remember("user", "u2", "uk2", "u2 的个人偏好", session_factory=sf)
    agent_memory.remember("global", None, "gk", "全局记忆", session_factory=sf)
    agent_memory.remember("project", "p1", "pk", "项目记忆", session_factory=sf)
    app = FastAPI()
    app.include_router(memories_api.router)
    yield TestClient(app), sf


def _auth(uid: str) -> dict:
    tok, _ttl = tokens.issue_access_token(uid, f"s-{uid}")
    return {"Authorization": f"Bearer {tok}"}


def test_user_scope_list_is_own_only(env):
    client, _sf = env
    r = client.get("/api/memories", params={"scope": "user", "scope_id": "u1"}, headers=_auth("u2"))
    assert r.status_code == 403
    body = client.get("/api/memories", params={"scope": "user"}, headers=_auth("u2")).json()
    assert {i["key"] for i in body["items"]} == {"uk2"}
    # Unfiltered list: global/project visible, other user's personal row not.
    body = client.get("/api/memories", headers=_auth("u2")).json()
    assert {i["key"] for i in body["items"]} == {"uk2", "gk", "pk"}
    assert body["total"] == 3
    # Own explicit scope_id works; service-key caller keeps legacy view.
    body = client.get("/api/memories", params={"scope": "user", "scope_id": "u1"}, headers=_auth("u1")).json()
    assert {i["key"] for i in body["items"]} == {"uk1"}
    assert client.get("/api/memories").json()["total"] == 4


def test_delete_other_users_memory_forbidden(env):
    client, sf = env
    mid = client.get("/api/memories", params={"scope": "user", "scope_id": "u1"},
                     headers=_auth("u1")).json()["items"][0]["id"]
    assert client.delete(f"/api/memories/{mid}", headers=_auth("u2")).status_code == 403
    hits = agent_memory.recall("个人偏好", scope="user", scope_id="u1", session_factory=sf)
    assert {h["key"] for h in hits} == {"uk1"}  # still there
    assert client.delete(f"/api/memories/{mid}", headers=_auth("u1")).status_code == 200
    assert client.delete("/api/memories/99999", headers=_auth("u1")).status_code == 404


def test_service_actor_cannot_touch_other_users_scope(env):
    _client, sf = env
    with pytest.raises(MemoryRejected):
        agent_memory.remember("user", "u1", "k", "v", actor="u2", session_factory=sf)
    with pytest.raises(MemoryRejected):
        agent_memory.recall("偏好", scope="user", scope_id="u1", actor="u2", session_factory=sf)
    with pytest.raises(MemoryRejected):
        agent_memory.forget("user", "u1", "uk1", actor="u2", session_factory=sf)
    # Own scope with actor, and internal caller without actor, still work.
    assert agent_memory.remember("user", "u1", "k2", "v2", actor="u1", session_factory=sf)
    assert agent_memory.forget("user", "u1", "k2", session_factory=sf) is True


def test_size_caps_and_secret_patterns(env):
    _client, sf = env
    with pytest.raises(MemoryRejected):
        agent_memory.remember("global", None, "k" * 300, "v", session_factory=sf)
    with pytest.raises(MemoryRejected):
        agent_memory.remember("global", None, "k", "x" * 9000, session_factory=sf)
    for value in (
        "Authorization: Bearer abcdefgh12345678",
        "-----BEGIN RSA PRIVATE KEY-----",
        "postgres://user:s3cret@db.internal:5432/app",
    ):
        with pytest.raises(MemoryRejected):
            agent_memory.remember("global", None, "note", value, session_factory=sf)
