"""Audit 08 P1-2: bind MCP allow policies to their subject.

``mcp_tool_policies`` gains bound_session_id / bound_project_id /
bound_actor_id / arguments_digest; ``mcp_approval_requests`` gains
arguments_digest (sha256 of the raw call arguments, copied onto a once
policy at decide time). All nullable, no backfill: a legacy session/
project allow with NULL binding stops granting (fail-closed, re-ask),
which is the point — previously any session/project could ride another
subject's allow. Check-first, safe to repeat.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0098"
down_revision: str | None = "0097"
branch_labels: tuple[str, ...] | None = None
depends_on: str | None = None

_COLUMNS = {
    "mcp_tool_policies": (
        ("bound_session_id", sa.String(128)),
        ("bound_project_id", sa.String(64)),
        ("bound_actor_id", sa.String(128)),
        ("arguments_digest", sa.String(64)),
    ),
    "mcp_approval_requests": (("arguments_digest", sa.String(64)),),
}


def upgrade() -> None:
    bind = op.get_bind()
    tables = sa.inspect(bind).get_table_names()
    for table, columns in _COLUMNS.items():
        if table not in tables:
            continue
        existing = {c["name"] for c in sa.inspect(bind).get_columns(table)}
        for name, type_ in columns:
            if name not in existing:
                op.add_column(table, sa.Column(name, type_, nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    tables = sa.inspect(bind).get_table_names()
    for table, columns in _COLUMNS.items():
        if table not in tables:
            continue
        existing = {c["name"] for c in sa.inspect(bind).get_columns(table)}
        for name, _type in columns:
            if name in existing:
                op.drop_column(table, name)
