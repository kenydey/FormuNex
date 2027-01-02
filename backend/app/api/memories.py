"""Agent memory management API (W3-8 / P1-1 UI).

Read/delete endpoints backing the settings memory panel. RBAC
(``knowledge.write``) is enforced by the guard middleware; on top of
that, audit P1-3 (2027-01-01): ``user``-scope memories are personal
data — a signed-in caller only ever lists/deletes their own
(``scope_id`` = their login id). The service key / single-user caller
(owner ``"default"``) keeps the legacy unrestricted view, matching
``assert_owner``'s grandfather rule. ``global``/``project`` scopes keep
their existing visibility (project isolation is a separate audit item).
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from ..services import agent_memory
from ..db.db_common import escape_like as _escape_like

router = APIRouter(prefix="/api/memories", tags=["memories"])

_SCOPES = ("global", "project", "user")
_MEM_TABLE = "agent_memories"
_FTS_TABLE = "agent_memories_fts"


def _caller_owner(request: Request) -> str:
    """JWT login id / multi-user owner, or ``"default"`` (service key)."""
    from ..middleware.api_auth import request_owner

    return request_owner(request)


def _session_factory() -> sessionmaker[Session]:
    from ..db.database import default_session_factory

    return default_session_factory()


@router.get("", response_model=dict)
def list_memories(
    request: Request,
    scope: str | None = Query(default=None, description="global|project|user"),
    scope_id: str | None = Query(default=None),
    q: str | None = Query(default=None, description="substring filter on key/value"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> dict:
    if scope is not None and scope not in _SCOPES:
        raise HTTPException(status_code=400, detail=f"scope must be one of {_SCOPES}")
    caller = _caller_owner(request)
    if scope == "user" and scope_id is not None and caller != "default" and scope_id != caller:
        raise HTTPException(status_code=403, detail="Forbidden: user-scope memories belong to their owner")
    sf = _session_factory()
    agent_memory.ensure_agent_memory(sf)
    where = []
    params: dict = {}
    if scope is not None:
        where.append("scope = :scope")
        params["scope"] = scope
    if scope_id is not None:
        where.append("scope_id = :scope_id")
        params["scope_id"] = scope_id
    if caller != "default":
        # Personal rows of other users never list, whatever the filters.
        where.append("(scope != 'user' OR scope_id = :caller)")
        params["caller"] = caller
    if q:
        where.append("(key LIKE :q ESCAPE '\\' OR value LIKE :q ESCAPE '\\')")
        params["q"] = f"%{_escape_like(q)}%"
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    with sf() as session:
        total = session.execute(
            text(f"SELECT COUNT(*) FROM {_MEM_TABLE} {clause}"), params
        ).scalar() or 0
        rows = session.execute(
            text(
                f"SELECT id, scope, scope_id, key, value, created_at, updated_at "
                f"FROM {_MEM_TABLE} {clause} "
                f"ORDER BY updated_at DESC, id DESC "
                f"LIMIT :lim OFFSET :off"
            ),
            {**params, "lim": page_size, "off": (page - 1) * page_size},
        ).mappings().all()
    return {
        "items": [dict(r) for r in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.delete("/{memory_id}", response_model=dict)
def delete_memory(memory_id: int, request: Request) -> dict:
    sf = _session_factory()
    agent_memory.ensure_agent_memory(sf)
    with sf() as session:
        row = session.execute(
            text(f"SELECT scope, scope_id FROM {_MEM_TABLE} WHERE id = :mid"),
            {"mid": memory_id},
        ).mappings().first()
        if row is None:
            raise HTTPException(status_code=404, detail="Memory not found")
        caller = _caller_owner(request)
        if row["scope"] == "user" and caller != "default" and row["scope_id"] != caller:
            raise HTTPException(status_code=403, detail="Forbidden: user-scope memories belong to their owner")
        session.execute(
            text(f"DELETE FROM {_FTS_TABLE} WHERE memory_id = :mid"),
            {"mid": memory_id},
        )
        session.execute(
            text(f"DELETE FROM {_MEM_TABLE} WHERE id = :mid"),
            {"mid": memory_id},
        )
        session.commit()
    return {"ok": True, "id": memory_id}
