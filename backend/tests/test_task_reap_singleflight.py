"""Single-flight guard for reap_stalled_snapshots (2026-12-01 openapi hang).

Lifespan starts one reap thread per TestClient(app) plus a periodic one,
so dozens of passes used to glob + JSON-parse the same task directory
concurrently and starve request threads (GET /api/tasks: no answer
within 30s). At most one pass may run per process; a concurrent caller
returns immediately with skipped=1 instead of queueing.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from app.domain.schemas import TaskStatus
from app.worker.tasks import _common as tasks_common
from app.worker.tasks._common import _persist_task, reap_stalled_snapshots


@pytest.fixture()
def taskdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FORMUNEX_TASK_DIR", str(tmp_path / "tasks"))
    return tmp_path / "tasks"


def _write_stale(task_id: str, taskdir: Path) -> Path:
    _persist_task(
        task_id,
        TaskStatus(task_id=task_id, kind="file_ingest", state="running", message=""),
    )
    path = taskdir / f"{task_id}.json"
    old = time.time() - 25 * 3600
    os.utime(path, (old, old))
    return path


def test_reap_single_flight_skips_concurrent_pass(taskdir: Path, monkeypatch: pytest.MonkeyPatch):
    _write_stale("stale-run", taskdir)
    entered = threading.Event()
    release = threading.Event()
    original_load = tasks_common.load_persisted_task
    calls = {"n": 0}

    def blocking_load(task_id: str):
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            # Bounded wait: if the test logic is wrong, the first pass
            # must still finish instead of hanging the whole suite.
            release.wait(timeout=10)
        return original_load(task_id)

    monkeypatch.setattr(tasks_common, "load_persisted_task", blocking_load)

    results: dict[str, dict[str, int]] = {}

    def run_first() -> None:
        results["first"] = reap_stalled_snapshots(max_age_hours=24.0, retention_days=30.0)

    first = threading.Thread(target=run_first, name="reap-first")
    first.start()
    assert entered.wait(timeout=10), "first reap pass never reached the scan"
    # Second concurrent pass must skip immediately instead of queueing
    # behind the first pass.
    started = time.monotonic()
    second = reap_stalled_snapshots(max_age_hours=24.0, retention_days=30.0)
    elapsed = time.monotonic() - started
    assert second.get("skipped") == 1
    assert second["reaped"] == 0 and second["pruned"] == 0
    assert elapsed < 5, f"skipped pass took {elapsed:.2f}s, expected an immediate return"
    release.set()
    first.join(timeout=10)
    assert not first.is_alive(), "first reap pass did not finish after release"
    assert results["first"]["reaped"] == 1
    assert results["first"].get("skipped", 0) == 0
    assert tasks_common.load_persisted_task("stale-run").state == "failed"
