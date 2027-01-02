"""Audit batch 0 cluster A, P1-2: idempotency keys are owner-scoped.

Same payload from two users used to share one outbox row / task_id;
the second caller reused the first's task and re-registration
overwrote its owner. Now a real owner is part of the key, worker
marks close rows by task_id (never by payload recompute, which would
match another owner's identical job), and re-registration cannot
transfer a task away from its owner.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.api._idempotency import enqueue_outbox
from app.db import outbox_store
from app.db.database import default_session_factory
from app.db.models import TaskOutbox
from app.db.outbox_store import idempotency_key
from tests.alembic_helpers import run_upgrade

PAYLOAD = {"query": "盐雾 1000h", "sources": ["a"]}


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_url = f"sqlite:///{tmp_path}/audit_b0_idem.db"
    run_upgrade(db_url, monkeypatch)
    monkeypatch.setenv("FORMUNEX_DB_URL", db_url)
    yield db_url


def _rows():
    with default_session_factory()() as s:
        return [
            (r.id, r.owner_id, r.task_id, r.status)
            for r in s.query(TaskOutbox).order_by(TaskOutbox.created_at, TaskOutbox.id).all()
        ]


def test_key_includes_real_owner_but_keeps_legacy_default_scope():
    assert idempotency_key("search", PAYLOAD, owner_id="u1") != idempotency_key("search", PAYLOAD, owner_id="u2")
    assert idempotency_key("search", PAYLOAD, owner_id="u1") != idempotency_key("search", PAYLOAD)
    # Service-key / single-user / system scope: legacy hash, unchanged.
    assert idempotency_key("search", PAYLOAD, owner_id="default") == idempotency_key("search", PAYLOAD)
    assert idempotency_key("search", PAYLOAD, owner_id=None) == idempotency_key("search", PAYLOAD)
    assert idempotency_key("search", PAYLOAD, owner_id="u1") == idempotency_key("search", PAYLOAD, owner_id="u1")


def test_same_payload_two_users_get_two_rows_same_user_reuses(db):
    a = enqueue_outbox("search", PAYLOAD, owner_id="u1")
    b = enqueue_outbox("search", PAYLOAD, owner_id="u2")
    assert a and b and a != b
    # Same owner resubmitting is still idempotent on their own row.
    assert enqueue_outbox("search", PAYLOAD, owner_id="u1") == a
    # The owner-less scope is its own row too, not u1's.
    c = enqueue_outbox("search", PAYLOAD)
    assert c not in (a, b)
    assert {owner for _id, owner, _tid, _st in _rows()} == {"u1", "u2", None}


def test_worker_mark_by_task_id_closes_only_that_owners_row(db):
    a = enqueue_outbox("search", PAYLOAD, owner_id="u1")
    b = enqueue_outbox("search", PAYLOAD, owner_id="u2")
    assert outbox_store.record_task_id(a, "task-a")
    assert outbox_store.record_task_id(b, "task-b")
    assert outbox_store.record_done("search", PAYLOAD, task_id="task-a") is True
    status = {row_id: st for row_id, _o, _t, st in _rows()}
    assert status[a] == outbox_store.STATUS_DONE
    assert status[b] == outbox_store.STATUS_PENDING  # identical payload, untouched
    assert outbox_store.record_failed("search", PAYLOAD, "boom", task_id="task-b") is True
    status = {row_id: st for row_id, _o, _t, st in _rows()}
    assert status[b] == outbox_store.STATUS_FAILED


def test_unknown_task_id_fallback_only_onto_unclaimed_ownerless_row(db):
    # Claimed owner-less row (a recorded execution owns it): a finishing
    # execution with an unrecorded id must not close it via payload key.
    c = enqueue_outbox("search", PAYLOAD)
    assert outbox_store.record_task_id(c, "task-claimed")
    assert outbox_store.record_done("search", PAYLOAD, task_id="task-never-recorded") is False
    assert {row_id: st for row_id, _o, _t, st in _rows()}[c] == outbox_store.STATUS_PENDING
    # Its own recorded id closes it.
    assert outbox_store.record_done("search", PAYLOAD, task_id="task-claimed") is True
    # Unclaimed owner-less row + direct-apply execution (id never
    # recorded): the payload-key fallback still closes it, as before.
    d = enqueue_outbox("search", {"query": "other"})
    assert outbox_store.record_done("search", {"query": "other"}, task_id="task-direct") is True
    assert {row_id: st for row_id, _o, _t, st in _rows()}[d] == outbox_store.STATUS_DONE


def test_reregistration_cannot_transfer_task_owner(tmp_path, monkeypatch):
    from app.worker.tasks import task_manager as mgr

    monkeypatch.setenv("FORMUNEX_TASK_DIR", str(tmp_path / "tasks"))
    monkeypatch.setenv("FORMUNEX_TASK_PROGRESS_DIR", str(tmp_path / "tasks" / "progress"))
    mgr.register_celery_task("audit-b0-task-x", "search", owner_id="u1")
    mgr.register_celery_task("audit-b0-task-x", "search", owner_id="u2")
    assert mgr._owners["audit-b0-task-x"] == "u1"
    status = mgr.get("audit-b0-task-x")
    assert status is not None and status.owner_id == "u1"
    # Owner-less re-registration does not clear the owner either.
    mgr.register_celery_task("audit-b0-task-x", "search")
    assert mgr._owners["audit-b0-task-x"] == "u1"
