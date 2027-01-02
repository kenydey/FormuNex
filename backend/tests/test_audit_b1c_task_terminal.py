"""Audit batch1 cluster C (W-P1-1/W-P1-2): terminal-state + visibility_timeout.

W-P1-1: wiki_compile / toc_summaries / pubchem_enrich / kg_relations_rebuild
never wrote a terminal snapshot, so ``GET /api/tasks/{id}`` stayed ``pending``
until the 24h reaper re-judged even successful runs as failed. The fix is a
framework fallback in ``_OutboxTask.__call__`` (never overwriting an existing
terminal/cancelled state, never writing ``failed`` for a retry that is still
pending) plus explicit terminal writes in the four tasks.

W-P1-2: ``acks_late`` with the kombu Redis default ``visibility_timeout``
(3600s) below the 18000s hard time limit redelivered any task running over
an hour to a second worker concurrently. The broker visibility timeout is
now derived from the configured soft/hard limits and every registered
task's own time-limit overrides, so raising a limit raises it too.
"""
from __future__ import annotations

import pytest
from celery.exceptions import Retry

from app.domain.schemas import TaskState
from app.worker import tasks as tasks_mod
from app.worker.celery_app import celery_app
from app.worker.task_progress import get_task_meta
from app.worker.tasks import kb as kb_mod
from app.worker.tasks import wiki as wiki_mod


@pytest.fixture()
def task_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("FORMUNEX_TASK_DIR", str(tmp_path / "tasks"))
    monkeypatch.setenv("FORMUNEX_TASK_PROGRESS_DIR", str(tmp_path / "tasks" / "progress"))
    return tmp_path


def _register(task_id: str, kind: str) -> None:
    tasks_mod.task_manager.register_celery_task(task_id, kind)
    snap = tasks_mod.load_persisted_task(task_id)
    assert snap is not None and snap.state == TaskState.pending


def _assert_terminal(task_id: str, kind: str, state: TaskState) -> None:
    snap = tasks_mod.load_persisted_task(task_id)
    assert snap is not None, f"{kind} left no snapshot"
    assert snap.state == state, f"{kind} snapshot state {snap.state} != {state}"
    assert snap.kind == kind
    meta = get_task_meta(task_id) or {}
    assert meta.get("status") == state.value.upper(), f"{kind} meta {meta.get('status')}"


# ── wiki_compile ────────────────────────────────────────────────────────────


def test_wiki_compile_success_writes_completed(task_dir, monkeypatch):
    monkeypatch.setattr(
        "app.services.wiki.compile.compile_source",
        lambda sid: {"ok": True, "pages": ["materials/e51.md"]},
    )
    _register("b1c-wiki-ok", "wiki_compile")
    result = wiki_mod.run_wiki_compile_task.apply(
        args=({"source_id": "src-1"},), throw=False, task_id="b1c-wiki-ok"
    )
    assert result.state == "SUCCESS"
    _assert_terminal("b1c-wiki-ok", "wiki_compile", TaskState.completed)
    assert tasks_mod.load_persisted_task("b1c-wiki-ok").result["pages"] == ["materials/e51.md"]


def test_wiki_compile_not_ok_writes_failed(task_dir, monkeypatch):
    # compile_source never raises; failure arrives as ok=False + error.
    monkeypatch.setattr(
        "app.services.wiki.compile.compile_source",
        lambda sid: {"ok": False, "reason": "error", "error": "boom", "pages": []},
    )
    _register("b1c-wiki-err", "wiki_compile")
    wiki_mod.run_wiki_compile_task.apply(args=({"source_id": "src-1"},), throw=False, task_id="b1c-wiki-err")
    _assert_terminal("b1c-wiki-err", "wiki_compile", TaskState.failed)
    assert "boom" in tasks_mod.load_persisted_task("b1c-wiki-err").message


def test_wiki_compile_eager_impl_failure_writes_failed(task_dir, monkeypatch):
    # The eager path calls _wiki_compile_impl directly (no Celery __call__),
    # so the impl itself must land the terminal state.
    def _raise(sid):
        raise RuntimeError("compile exploded")

    monkeypatch.setattr("app.services.wiki.compile.compile_source", _raise)
    _register("b1c-wiki-eager", "wiki_compile")
    with pytest.raises(RuntimeError):
        wiki_mod._wiki_compile_impl("b1c-wiki-eager", {"source_id": "src-1"})
    _assert_terminal("b1c-wiki-eager", "wiki_compile", TaskState.failed)


# ── toc_summaries ───────────────────────────────────────────────────────────


def test_toc_summaries_success_writes_completed(task_dir, monkeypatch):
    monkeypatch.setattr(
        "app.services.pageindex.summaries.generate_summaries",
        lambda sid: {"source_id": sid, "summaries_status": "done", "summarised": 3, "total": 3},
    )
    _register("b1c-toc-ok", "toc_summaries")
    result = kb_mod.run_toc_summaries_task.apply(
        args=({"source_id": "src-1"},), throw=False, task_id="b1c-toc-ok"
    )
    assert result.state == "SUCCESS"
    _assert_terminal("b1c-toc-ok", "toc_summaries", TaskState.completed)


def test_toc_summaries_failure_writes_failed(task_dir, monkeypatch):
    def _raise(sid):
        raise KeyError(f"no ToC tree for source {sid}")

    monkeypatch.setattr("app.services.pageindex.summaries.generate_summaries", _raise)
    _register("b1c-toc-err", "toc_summaries")
    result = kb_mod.run_toc_summaries_task.apply(
        args=({"source_id": "src-x"},), throw=False, task_id="b1c-toc-err"
    )
    assert result.state == "FAILURE"
    _assert_terminal("b1c-toc-err", "toc_summaries", TaskState.failed)


def test_toc_summaries_retry_pending_is_not_failed_then_completes(task_dir, monkeypatch):
    seen_states: list[TaskState] = []
    calls = {"n": 0}

    def _flaky(sid):
        calls["n"] += 1
        snap = tasks_mod.load_persisted_task("b1c-toc-retry")
        seen_states.append(snap.state if snap else None)
        if calls["n"] == 1:
            raise ConnectionError("provider down")
        return {"source_id": sid, "summaries_status": "done", "summarised": 1, "total": 1}

    monkeypatch.setattr("app.services.pageindex.summaries.generate_summaries", _flaky)
    _register("b1c-toc-retry", "toc_summaries")
    result = kb_mod.run_toc_summaries_task.apply(
        args=({"source_id": "src-1"},), throw=False, task_id="b1c-toc-retry"
    )
    assert result.state == "SUCCESS"
    assert calls["n"] == 2
    # While the retry was still pending the snapshot must not read failed.
    assert seen_states[1] != TaskState.failed
    _assert_terminal("b1c-toc-retry", "toc_summaries", TaskState.completed)


def test_toc_summaries_retries_exhausted_writes_failed(task_dir, monkeypatch):
    monkeypatch.setitem(celery_app.conf, "task_eager_propagates", False)
    calls = {"n": 0}

    def _down(sid):
        calls["n"] += 1
        raise ConnectionError("provider down")

    monkeypatch.setattr("app.services.pageindex.summaries.generate_summaries", _down)
    _register("b1c-toc-down", "toc_summaries")
    result = kb_mod.run_toc_summaries_task.apply(
        args=({"source_id": "src-1"},), throw=False, task_id="b1c-toc-down"
    )
    assert result.state == "FAILURE"
    assert calls["n"] == 4  # initial attempt + max_retries=3
    _assert_terminal("b1c-toc-down", "toc_summaries", TaskState.failed)


# ── pubchem_enrich ──────────────────────────────────────────────────────────


def test_pubchem_enrich_success_writes_completed(task_dir, monkeypatch):
    monkeypatch.setattr(
        "app.services.plm.regulatory.pubchem_enrich.enrich_substance_by_id",
        lambda sid: {"substance_id": sid, "status": "enriched"},
    )
    _register("b1c-pub-ok", "pubchem_enrich")
    result = kb_mod.run_pubchem_enrich_task.apply(
        args=({"substance_id": "sub-1"},), throw=False, task_id="b1c-pub-ok"
    )
    assert result.state == "SUCCESS"
    _assert_terminal("b1c-pub-ok", "pubchem_enrich", TaskState.completed)


def test_pubchem_enrich_not_found_writes_failed(task_dir, monkeypatch):
    from app.services.plm.regulatory.pubchem_enrich import PubChemNotFound

    def _raise(sid):
        raise PubChemNotFound("no CID")

    monkeypatch.setattr(
        "app.services.plm.regulatory.pubchem_enrich.enrich_substance_by_id", _raise
    )
    _register("b1c-pub-nf", "pubchem_enrich")
    result = kb_mod.run_pubchem_enrich_task.apply(
        args=({"substance_id": "sub-x"},), throw=False, task_id="b1c-pub-nf"
    )
    assert result.state == "FAILURE"
    _assert_terminal("b1c-pub-nf", "pubchem_enrich", TaskState.failed)


def test_pubchem_enrich_unavailable_retries_exhausted_writes_failed(task_dir, monkeypatch):
    from app.services.plm.regulatory.pubchem_enrich import PubChemUnavailable

    monkeypatch.setitem(celery_app.conf, "task_eager_propagates", False)

    calls = {"n": 0}

    def _down(sid):
        calls["n"] += 1
        raise PubChemUnavailable("pubchem 503")

    monkeypatch.setattr(
        "app.services.plm.regulatory.pubchem_enrich.enrich_substance_by_id", _down
    )
    _register("b1c-pub-down", "pubchem_enrich")
    result = kb_mod.run_pubchem_enrich_task.apply(
        args=({"substance_id": "sub-1"},), throw=False, task_id="b1c-pub-down"
    )
    assert result.state == "FAILURE"
    assert calls["n"] == 4
    _assert_terminal("b1c-pub-down", "pubchem_enrich", TaskState.failed)


# ── kg_relations_rebuild ────────────────────────────────────────────────────


def test_kg_relations_rebuild_success_writes_completed(task_dir, monkeypatch):
    monkeypatch.setattr(
        "app.services.kg.entity_linker.rebuild_relations",
        lambda sids, limit=None, force=True: {"relations": 7},
    )
    _register("b1c-kg-ok", "kg_relations_rebuild")
    result = kb_mod.run_kg_relations_rebuild.apply(
        args=({"source_id": "src-1"},), throw=False, task_id="b1c-kg-ok"
    )
    assert result.state == "SUCCESS"
    _assert_terminal("b1c-kg-ok", "kg_relations_rebuild", TaskState.completed)
    assert tasks_mod.load_persisted_task("b1c-kg-ok").result["relations"] == 7


def test_kg_relations_rebuild_failure_writes_failed_and_raises(task_dir, monkeypatch):
    def _raise(sids, limit=None, force=True):
        raise RuntimeError("llm down")

    monkeypatch.setattr("app.services.kg.entity_linker.rebuild_relations", _raise)
    _register("b1c-kg-err", "kg_relations_rebuild")
    result = kb_mod.run_kg_relations_rebuild.apply(
        args=({"source_id": "src-1"},), throw=False, task_id="b1c-kg-err"
    )
    # Failure must surface as a task failure (outbox FAILED), not a
    # successful return carrying {"error": ...}.
    assert result.state == "FAILURE"
    _assert_terminal("b1c-kg-err", "kg_relations_rebuild", TaskState.failed)
    assert "llm down" in tasks_mod.load_persisted_task("b1c-kg-err").message


def test_eager_dispatch_retries_run_to_exhaustion_and_fail_terminal(task_dir, monkeypatch):
    # Eager single-process deployment goes through the dispatch kernel, not
    # a bare apply(): with task_eager_propagates=True the Retry used to
    # escape apply() after one re-execution and the task stayed pending.
    import time

    from app.services.dispatch import _submit_eager_background

    calls = {"n": 0}

    def _down(sid):
        calls["n"] += 1
        raise ConnectionError("provider down")

    monkeypatch.setattr("app.services.pageindex.summaries.generate_summaries", _down)
    _register("b1c-toc-eager", "toc_summaries")
    _submit_eager_background(
        kb_mod.run_toc_summaries_task, {"source_id": "src-1"},
        "toc_summaries", task_id="b1c-toc-eager",
    )
    deadline = time.time() + 10
    snap = tasks_mod.load_persisted_task("b1c-toc-eager")
    while time.time() < deadline and (snap is None or snap.state == TaskState.pending):
        time.sleep(0.05)
        snap = tasks_mod.load_persisted_task("b1c-toc-eager")
    assert calls["n"] == 4
    _assert_terminal("b1c-toc-eager", "toc_summaries", TaskState.failed)


# ── framework fallback (_OutboxTask.__call__) ───────────────────────────────
# kb_reparse normally writes its own terminal state; stubbing its impl with
# one that writes nothing simulates the next task that forgets.


def test_framework_fallback_completes_task_that_forgot_terminal(task_dir, monkeypatch):
    monkeypatch.setattr(kb_mod, "_kb_reparse_impl", lambda tid, payload: {"chunks": 5})
    _register("b1c-fw-ok", "kb_reparse")
    result = kb_mod.run_kb_reparse_task.apply(
        args=({"source_id": "src-1"},), throw=False, task_id="b1c-fw-ok"
    )
    assert result.state == "SUCCESS"
    _assert_terminal("b1c-fw-ok", "kb_reparse", TaskState.completed)
    assert tasks_mod.load_persisted_task("b1c-fw-ok").result == {"chunks": 5}


def test_framework_fallback_fails_task_that_raised_before_terminal(task_dir, monkeypatch):
    def _raise(tid, payload):
        raise ValueError("bad payload")

    monkeypatch.setattr(kb_mod, "_kb_reparse_impl", _raise)
    _register("b1c-fw-err", "kb_reparse")
    result = kb_mod.run_kb_reparse_task.apply(args=({},), throw=False, task_id="b1c-fw-err")
    assert result.state == "FAILURE"
    _assert_terminal("b1c-fw-err", "kb_reparse", TaskState.failed)
    assert "bad payload" in tasks_mod.load_persisted_task("b1c-fw-err").message


def test_framework_fallback_never_overwrites_existing_terminal(task_dir, monkeypatch):
    monkeypatch.setattr(kb_mod, "_kb_reparse_impl", lambda tid, payload: {"chunks": 99})
    _register("b1c-fw-keep", "kb_reparse")
    tasks_mod._persist_terminal("b1c-fw-keep", "kb_reparse", {"chunks": 1})
    kb_mod.run_kb_reparse_task.apply(args=({"source_id": "s"},), throw=False, task_id="b1c-fw-keep")
    snap = tasks_mod.load_persisted_task("b1c-fw-keep")
    assert snap.state == TaskState.completed
    assert snap.result == {"chunks": 1}


def test_framework_fallback_never_overwrites_cancelled(task_dir, monkeypatch):
    monkeypatch.setattr(kb_mod, "_kb_reparse_impl", lambda tid, payload: {"chunks": 5})
    _register("b1c-fw-cancel", "kb_reparse")
    assert tasks_mod.task_manager.cancel("b1c-fw-cancel") is True
    kb_mod.run_kb_reparse_task.apply(args=({"source_id": "s"},), throw=False, task_id="b1c-fw-cancel")
    snap = tasks_mod.load_persisted_task("b1c-fw-cancel")
    assert snap.state == TaskState.cancelled


def test_framework_fallback_skips_retry(task_dir, monkeypatch):
    def _retry(tid, payload):
        raise Retry("later")

    monkeypatch.setattr(kb_mod, "_kb_reparse_impl", _retry)
    _register("b1c-fw-retry", "kb_reparse")
    kb_mod.run_kb_reparse_task.apply(args=({"source_id": "s"},), throw=False, task_id="b1c-fw-retry")
    snap = tasks_mod.load_persisted_task("b1c-fw-retry")
    assert snap.state == TaskState.pending


# ── visibility_timeout (W-P1-2) ─────────────────────────────────────────────


def test_visibility_timeout_exceeds_every_task_time_limit():
    options = celery_app.conf.broker_transport_options or {}
    visibility = options.get("visibility_timeout")
    assert visibility is not None, "broker_transport_options.visibility_timeout unset"
    assert celery_app.conf.task_acks_late is True
    # Default hard limit from config (18000s) and every per-task override
    # (kg_relations_rebuild 7200s is the longest) must fit inside it, or a
    # still-running task is redelivered to a second worker.
    assert visibility > celery_app.conf.task_time_limit
    assert visibility > celery_app.conf.task_soft_time_limit
    for task in celery_app.tasks.values():
        for limit in (getattr(task, "time_limit", None), getattr(task, "soft_time_limit", None)):
            if limit:
                assert visibility > limit, f"{task.name} limit {limit} >= visibility {visibility}"


def test_visibility_timeout_derives_from_limits():
    from app.worker.celery_app import visibility_timeout_s

    base = visibility_timeout_s(18000, 14400, [7200])
    assert base > 18000
    # Raising the configured hard limit raises the visibility timeout with it.
    assert visibility_timeout_s(36000, 14400, [7200]) > base
    assert visibility_timeout_s(36000, 14400, [7200]) > 36000
    # A per-task override longer than the configured limits dominates.
    assert visibility_timeout_s(3600, 1800, [7200]) > 7200
    # Soft above hard (misconfiguration) still fits.
    assert visibility_timeout_s(3600, 9900, []) > 9900
