"""commit_session rollback helper."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.db.session_utils import commit_session


def test_commit_session_commits_on_success():
    session = MagicMock()
    factory = MagicMock()
    factory.return_value.__enter__.return_value = session

    with commit_session(factory) as s:
        s.add("row")

    session.commit.assert_called_once()
    session.rollback.assert_not_called()


def test_commit_session_rolls_back_on_error():
    session = MagicMock()
    session.commit.side_effect = RuntimeError("db down")
    factory = MagicMock()
    factory.return_value.__enter__.return_value = session

    with pytest.raises(RuntimeError, match="db down"):
        with commit_session(factory) as s:
            s.add("row")

    session.rollback.assert_called_once()


def test_commit_session_retries_on_database_locked(monkeypatch):
    """commit_session retries commit on SQLite 'database is locked' (P0 fix)."""
    from sqlalchemy.exc import OperationalError

    from app.db.session_utils import commit_session

    monkeypatch.setattr("app.db.session_utils.time.sleep", lambda s: None)

    session = MagicMock()
    session.commit.side_effect = [
        OperationalError("stmt", {}, Exception("database is locked")),
        OperationalError("stmt", {}, Exception("database is locked")),
        None,
    ]
    factory = MagicMock()
    factory.return_value.__enter__.return_value = session

    with commit_session(factory) as s:
        s.add("row")

    assert session.commit.call_count == 3
    # 锁重试前需 rollback 清 PendingRollbackError 态（session_utils 注释），
    # 故前两次失败各触发一次 rollback，最终 commit 成功。
    assert session.rollback.call_count == 2


# ── DB-01: lock retry must replay the write, not silently drop it ──────────


def _locked_once_factory(tmp_path, monkeypatch):
    """Real SQLite factory whose first Session.commit raises 'database is locked'."""
    from sqlalchemy import Column, Integer, String, create_engine
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session, declarative_base, sessionmaker

    base = declarative_base()

    class Row(base):
        __tablename__ = "lock_retry_rows"
        id = Column(Integer, primary_key=True)
        name = Column(String)

    engine = create_engine(f"sqlite:///{tmp_path}/lock.db")
    base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    real_commit = Session.commit
    calls = {"n": 0}

    def flaky_commit(self):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OperationalError("stmt", {}, Exception("database is locked"))
        return real_commit(self)

    monkeypatch.setattr(Session, "commit", flaky_commit)
    monkeypatch.setattr("app.db.session_utils.time.sleep", lambda s: None)
    return factory, Row, calls


def _names(factory, Row):
    with factory() as s:
        return sorted(r.name for r in s.query(Row).all())


def test_lock_retry_replays_pending_insert(tmp_path, monkeypatch):
    factory, Row, calls = _locked_once_factory(tmp_path, monkeypatch)
    with commit_session(factory) as s:
        s.add(Row(name="pending"))
    assert calls["n"] == 2
    assert _names(factory, Row) == ["pending"]


def test_lock_retry_replays_flushed_insert_and_update_and_delete(tmp_path, monkeypatch):
    factory, Row, _calls = _locked_once_factory(tmp_path, monkeypatch)
    # Seed rows with the flaky commit already consumed by a warm-up commit.
    with commit_session(factory) as s:
        s.add_all([Row(name="keep"), Row(name="gone")])
    # The warm-up was the locked attempt; its replay must have landed both.
    assert _names(factory, Row) == ["gone", "keep"]

    # Re-arm: next commit locks once more.
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session

    real_commit = Session.commit  # currently the flaky wrapper
    state = {"locked": False}

    def flaky2(self):
        if not state["locked"]:
            state["locked"] = True
            raise OperationalError("stmt", {}, Exception("database is locked"))
        # Bypass the first wrapper (its counter is past the lock) — call the
        # underlying implementation via the wrapper chain is fine here.
        return real_commit(self)

    monkeypatch.setattr(Session, "commit", flaky2)
    with commit_session(factory) as s:
        keep = s.query(Row).filter_by(name="keep").one()
        keep.name = "kept-updated"
        gone = s.query(Row).filter_by(name="gone").one()
        s.delete(gone)
        s.add(Row(name="flushed-new"))
        s.flush()  # flushed before commit: no longer in session.new/dirty
    assert _names(factory, Row) == ["flushed-new", "kept-updated"]


def test_lock_retry_exhaustion_raises_instead_of_silent_success(tmp_path, monkeypatch):
    from sqlalchemy import Column, Integer, String, create_engine
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session, declarative_base, sessionmaker

    base = declarative_base()

    class Row(base):
        __tablename__ = "lock_retry_rows2"
        id = Column(Integer, primary_key=True)
        name = Column(String)

    engine = create_engine(f"sqlite:///{tmp_path}/lock2.db")
    base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(
        Session,
        "commit",
        lambda self: (_ for _ in ()).throw(
            OperationalError("stmt", {}, Exception("database is locked"))
        ),
    )
    monkeypatch.setattr("app.db.session_utils.time.sleep", lambda s: None)
    with pytest.raises(OperationalError):
        with commit_session(factory) as s:
            s.add(Row(name="never"))
