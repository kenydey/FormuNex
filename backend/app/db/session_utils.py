"""SQLAlchemy write-session helpers with explicit rollback on failure."""
from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import event, inspect
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.orm.attributes import NO_VALUE

logger = logging.getLogger(__name__)


class _UnitOfWorkTracker:
    """Record ORM writes flushed inside a ``commit_session`` block.

    Objects flushed before the final commit are no longer in
    ``session.new``/``dirty``/``deleted``, so a snapshot taken only at commit
    time cannot replay them after a rollback. ``before_flush`` still sees
    them (with attribute history), which is what makes replay possible.
    """

    def __init__(self) -> None:
        self.inserted: dict[int, Any] = {}
        self.updated: dict[int, tuple[Any, dict[str, Any]]] = {}
        self.deleted: dict[int, Any] = {}

    def before_flush(self, session: Session, _flush_context: Any, _instances: Any) -> None:
        for obj in session.new:
            self.inserted[id(obj)] = obj
            self.deleted.pop(id(obj), None)
        for obj in session.deleted:
            if id(obj) in self.inserted:
                # Added and deleted within one transaction: net no-op, the
                # row never existed outside this transaction.
                del self.inserted[id(obj)]
            else:
                self.deleted[id(obj)] = obj
            self.updated.pop(id(obj), None)
        for obj in session.dirty:
            if id(obj) in self.inserted or id(obj) in self.deleted:
                continue
            changed = _changed_attrs(obj)
            if changed:
                _prev_obj, prev = self.updated.get(id(obj), (obj, {}))
                prev.update(changed)
                self.updated[id(obj)] = (obj, prev)


def _changed_attrs(obj: Any) -> dict[str, Any]:
    changed: dict[str, Any] = {}
    for attr in inspect(obj).attrs:
        if attr.history.has_changes():
            value = attr.loaded_value
            if value is NO_VALUE:
                continue
            changed[attr.key] = list(value) if isinstance(value, list) else value
    return changed


def _loaded_attrs(obj: Any) -> dict[str, Any]:
    """All currently-loaded attribute values (no lazy load triggered)."""
    state = inspect(obj)
    values: dict[str, Any] = {}
    for attr in state.attrs:
        if attr.key in state.unloaded:
            continue
        value = attr.loaded_value
        if value is NO_VALUE:
            continue
        values[attr.key] = list(value) if isinstance(value, list) else value
    return values


def _snapshot(
    session: Session, tracker: _UnitOfWorkTracker | None
) -> tuple[list[tuple[Any, dict[str, Any]]], list[tuple[Any, dict[str, Any]]], list[Any]]:
    """Capture the unit of work so it can be replayed after a rollback.

    ``session.rollback()`` discards pending/dirty/deleted state; retrying
    ``commit()`` afterwards succeeds vacuously and silently loses the whole
    write (audit DB-01). The snapshot is taken before each commit attempt
    and re-applied after a lock-error rollback.
    """
    inserts: dict[int, Any] = {}
    updates: dict[int, tuple[Any, dict[str, Any]]] = {}
    deletes: dict[int, Any] = {}
    if tracker is not None:
        inserts.update(tracker.inserted)
        deletes.update(tracker.deleted)
        for key, (obj, changed) in tracker.updated.items():
            updates[key] = (obj, dict(changed))
    for obj in session.new:
        inserts[id(obj)] = obj
        deletes.pop(id(obj), None)
    for obj in session.deleted:
        if id(obj) in inserts:
            del inserts[id(obj)]
        else:
            deletes[id(obj)] = obj
        updates.pop(id(obj), None)
    for obj in session.dirty:
        if id(obj) in inserts or id(obj) in deletes:
            continue
        changed = _changed_attrs(obj)
        if changed:
            _prev_obj, prev = updates.get(id(obj), (obj, {}))
            prev.update(changed)
            updates[id(obj)] = (obj, prev)
    return (
        [(obj, _loaded_attrs(obj)) for obj in inserts.values()],
        list(updates.values()),
        list(deletes.values()),
    )


def _restore(
    session: Session,
    snapshot: tuple[list[tuple[Any, dict[str, Any]]], list[tuple[Any, dict[str, Any]]], list[Any]],
) -> None:
    inserts, updates, deletes = snapshot
    for obj, values in inserts:
        # Rollback expunges pending/flushed-new objects and expires their
        # attributes; restore the captured values, then re-add. A PK
        # assigned by the rolled-back flush is kept — the row does not
        # exist, so re-inserting with that PK is consistent.
        for key, value in values.items():
            setattr(obj, key, list(value) if isinstance(value, list) else value)
        session.add(obj)
    for obj, changed in updates:
        # Normally rollback keeps updated/deleted objects in the session;
        # merge() is the safe re-attach if one was expunged (add() would
        # re-insert it as a new row and collide on the PK).
        target = obj if obj in session else session.merge(obj)
        for key, value in changed.items():
            setattr(target, key, list(value) if isinstance(value, list) else value)
    for obj in deletes:
        target = obj if obj in session else session.merge(obj)
        session.delete(target)


def _commit_with_retry(
    session: Session,
    *,
    max_attempts: int = 6,
    tracker: _UnitOfWorkTracker | None = None,
) -> None:
    """Commit, retrying on SQLite "database is locked" with backoff.

    WAL + ``busy_timeout`` already let one writer proceed while another waits,
    but the wait is bounded and two Celery prefork workers ingesting in
    parallel can still exhaust it. A commit that loses the race is retried a
    few times with exponential backoff instead of failing the whole document —
    this is the "database is locked" that used to fail dozens of fetched
    documents per batch.

    The retry must replay the write, not just re-commit: a lock error during
    the implicit flush leaves the session in pending-rollback, and the
    ``rollback()`` needed to clear that state also discards every pending,
    dirty and deleted object — a bare second ``commit()`` would return
    success having written nothing (audit DB-01). So the unit of work is
    snapshotted before each attempt and restored after the rollback.

    Scope: ORM unit-of-work writes (add/modify/delete, flushed or not).
    Bulk DML executed via ``session.execute(update(...))`` is not replayable
    this way; it already holds the SQLite write lock once executed, so a
    lock error surfacing only at commit is not expected for that path.
    """
    delay = 0.5
    for attempt in range(max_attempts):
        snapshot = _snapshot(session, tracker) if isinstance(session, Session) else None
        try:
            session.commit()
            return
        except OperationalError as exc:
            if "database is locked" not in str(exc).lower():
                raise
            if attempt == max_attempts - 1:
                raise
            try:
                session.rollback()
            except Exception:
                logger.exception("rollback during lock-retry also failed")
                raise
            if snapshot is not None:
                _restore(session, snapshot)
            time.sleep(delay)
            delay *= 2


@contextmanager
def commit_session(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """Yield a session, commit (with lock retry) on success, rollback on failure.

    The whole write runs under a cross-process Redis lock so uvicorn and celery
    take turns writing SQLite instead of racing to "database is locked".
    """
    from .sqlite_lock import sqlite_write_lock
    from ..config import get_settings

    with sqlite_write_lock(get_settings().redis_url):
        with session_factory() as session:
            tracker: _UnitOfWorkTracker | None = None
            if isinstance(session, Session):
                tracker = _UnitOfWorkTracker()
                event.listen(session, "before_flush", tracker.before_flush)
            try:
                yield session
                _commit_with_retry(session, tracker=tracker)
            except Exception:
                try:
                    session.rollback()
                except Exception:
                    logger.exception("rollback also failed")
                raise
            finally:
                if tracker is not None:
                    event.remove(session, "before_flush", tracker.before_flush)
