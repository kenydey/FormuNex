"""Dispatch closed-loop optimize + next-DOE after workbench sync (Phase 3B)."""
from __future__ import annotations

import logging
import uuid
from typing import Any, Dict, Optional

from ..config import get_settings
from ..domain.schemas import LeverSpec, Requirement

logger = logging.getLogger(__name__)


def _project_auto_loop_on(project_id: str | None) -> bool:
    """Read workspace.auto_loop_on_sync for a project (best-effort)."""
    pid = (project_id or "").strip()
    if not pid:
        return False
    try:
        from ..db.project_store import get_project_store

        detail = get_project_store().get(pid)
        ws = getattr(detail, "workspace", None) if detail is not None else None
        return bool(getattr(ws, "auto_loop_on_sync", False))
    except Exception as exc:
        logger.debug("project auto_loop_on_sync read failed: %s", exc)
        return False


def should_trigger_loop_after_sync(
    training_ingested: int,
    *,
    trigger_loop: bool | None = None,
    project_id: str | None = None,
) -> bool:
    """Decide whether sync should dispatch a closed-loop task.

    Explicit ``trigger_loop`` wins (Workbench checkbox / API clients).
    When ``None``, fire if **global** ``auto_loop_on_sync`` **or** the
    project's workspace ``auto_loop_on_sync`` is true (Batch B — mirrors
    dossier auto_patch OR semantics). Global default remains False.
    """
    if training_ingested <= 0:
        return False
    if trigger_loop is not None:
        return bool(trigger_loop)
    if get_settings().auto_loop_on_sync:
        return True
    return _project_auto_loop_on(project_id)


def requirement_from_campaign(campaign: Any) -> Requirement:
    """Rebuild a minimal Requirement from frozen campaign metadata.

    v29 H-5: domain read from campaign (was hardcoded to anticorrosion_coating).
    Falls back to anticorrosion_coating for old campaigns without domain.
    """
    from ..db.campaign_store import campaign_domain
    from ..domain.objective_contract import objectives_from_snapshot

    domain = campaign_domain(campaign)
    objectives = objectives_from_snapshot(campaign.objectives_snapshot, domain)
    levers: list[LeverSpec] = []
    for item in campaign.lever_snapshot or []:
        try:
            levers.append(LeverSpec(**item))
        except (TypeError, ValueError):
            continue
    return Requirement(
        domain=domain,
        project_id=(campaign.project_id or "").strip(),
        objectives=objectives,
        levers=levers,
    )


def _campaign_loop_context(
    campaign_id: int, requirement: Requirement | None = None
) -> tuple[list[dict[str, float]], bool, str]:
    """Return (prior_rmse_history, prior_generations, converged, message) from campaign loop_history.

    收敛重估：history[-1].converged 只是"上次判定"的快照。如果调用方传了
    requirement，会用当前数据（records + rmse）重新跑 evaluate_convergence。
    数据变了（新测量打破 target/plateau 条件）→ 返回未收敛，允许继续迭代。
    重估失败时 fail-open：信任历史 flag（保持旧行为）。

    G P2-1 语义说明：历史因 rmse_plateau 收敛，但当前无模型数据时，
    重估返回未收敛 → 闭环"复活"。这是设计使然（数据变了就该重估），
    不是 bug。如需严格保持历史收敛态，调用方应传入 requirement=None。
    """
    from ..db.campaign_store import get_campaign_store

    settings = get_settings()
    if not settings.loop_convergence_enabled:
        return [], [], False, ""

    campaign = get_campaign_store().get_campaign_sync(campaign_id)
    if campaign is None:
        return [], [], False, ""

    history = list(campaign.loop_history or [])
    prior_rmse = [
        dict(entry.get("rmse_by_metric") or {})
        for entry in history
        if entry.get("rmse_by_metric")
    ]
    # P2-3: 与 prior_rmse 逐项对齐的训练代际戳（由 _persist_loop_history 随
    # loop_history 持久化；旧条目无该键时为 None，沿用旧平台期语义）。
    prior_gens = [entry.get("rmse_generation") for entry in history if entry.get("rmse_by_metric")]
    if history and history[-1].get("converged"):
        if requirement is not None:
            try:
                from .auto_loop import _rmse_by_metric
                from .convergence import (
                    evaluate_convergence,
                    primary_objective_spec,
                    rmse_generation_stamp,
                )
                from .training import registry

                domain = getattr(requirement, "domain", None)
                records = registry.records_for(domain) if domain is not None else []
                infos, current_rmse = _rmse_by_metric(domain) if domain is not None else ([], {})
                converged, _reason = evaluate_convergence(
                    prior_rmse_history=prior_rmse,
                    prior_generations=prior_gens,
                    current_generation=rmse_generation_stamp(infos) if infos else None,
                    current_rmse=current_rmse or None,
                    records=records,
                    objective=primary_objective_spec(requirement),
                    enabled=True,
                    eps=settings.loop_convergence_eps,
                    patience=settings.loop_convergence_patience,
                )
                if not converged:
                    logger.info(
                        "loop re-evaluation for campaign %s: no longer converged, resuming",
                        campaign_id,
                    )
                    return prior_rmse, prior_gens, False, ""
            except Exception as exc:  # noqa: BLE001
                # fail-open：重估失败时信任历史收敛状态。
                logger.debug("loop re-evaluation failed for campaign %s: %s", campaign_id, exc)
        msg = str(history[-1].get("loop_message") or "闭环已收敛，建议停止迭代")
        return prior_rmse, prior_gens, True, msg
    return prior_rmse, prior_gens, False, ""


def campaign_loop_status(campaign_id: int) -> dict[str, Any]:
    """Surface loop state for Workbench / Hub: idle|running|converged|paused|failed.

    Derived from ``loop_history`` + the campaign's pause flag (``db.doe_pause_store``).
    ``running`` is inferred when the latest history entry lacks a terminal
    ``converged``/``error`` and the loop is not paused — callers that know
    an in-flight ``loop_task_id`` may override.
    """
    from ..db import doe_pause_store as pause_store
    from ..db.campaign_store import get_campaign_store

    camp = get_campaign_store().get_campaign_sync(int(campaign_id))
    if camp is None:
        return {"status": "idle", "rounds": 0, "converged": False, "message": "campaign_missing"}

    history = list(getattr(camp, "loop_history", None) or [])
    # G P2-2: rounds 排除 running entry —— 正在进行的条目不算完成轮次。
    rounds = sum(1 for h in history if (h or {}).get("status") != "running")
    pause = pause_store.read_state(int(campaign_id))
    paused = pause.paused
    last = history[-1] if history else None
    last_rmse = dict((last or {}).get("rmse_by_metric") or {}) if last else {}
    last_error = str((last or {}).get("error") or (last or {}).get("loop_error") or "")
    converged = bool((last or {}).get("converged")) if last else False
    message = str((last or {}).get("loop_message") or "")

    if paused:
        status = "paused"
        if not message:
            message = "DOE 周期已暂停（到期自动恢复）" if pause.paused_until else "DOE 周期已暂停（恢复前一直暂停）"
    elif last_error:
        status = "failed"
        if not message:
            message = last_error
    elif converged:
        status = "converged"
        if not message:
            message = "闭环已收敛，建议停止迭代"
    elif rounds > 0 and (last or {}).get("running"):
        status = "running"
        if not message:
            message = "闭环任务进行中"
    elif rounds > 0:
        status = "idle"
        if not message:
            message = f"已完成 {rounds} 轮，可继续保存后触发"
    else:
        status = "idle"
        message = message or "尚未启动闭环"

    return {
        "status": status,
        "rounds": rounds,
        "converged": converged,
        "paused": paused,
        "paused_until": pause_store.utc_iso(pause.paused_until) if paused else None,
        "last_rmse_by_metric": last_rmse,
        "last_error": last_error or None,
        "message": message,
        "doe_plan_id": (last or {}).get("doe_plan_id"),
    }


def dispatch_loop_after_sync(
    *,
    training_ingested: int,
    workbench_campaign_id: int,
    requirement: Requirement | None = None,
    trigger_loop: bool | None = None,
    optimize_engine: str = "auto",
    doe_engine: str = "auto",
    campaign_state: str | None = None,
    n_suggest: int = 4,
    project_id: str | None = None,
) -> tuple[str | None, str]:
    """Optionally fire closed-loop after sync; returns (task_id, user message)."""
    from ..db.campaign_store import get_campaign_store

    campaign = get_campaign_store().get_campaign_sync(workbench_campaign_id)
    pid = (project_id or "").strip() or (
        str(getattr(campaign, "project_id", "") or "").strip() if campaign is not None else ""
    )

    if not should_trigger_loop_after_sync(
        training_ingested, trigger_loop=trigger_loop, project_id=pid or None
    ):
        return None, ""

    # v13-5: 先做所有 bail-out 检查（暂停/收敛/无 campaign），再消耗轮数——
    # 避免暂停中或已收敛的 campaign 白烧一轮额度。
    if is_doecycle_paused(workbench_campaign_id):
        return None, "闭环未启动：DOE 周期已暂停"

    # 收敛重估需要 requirement，先构建（fail-open：构建失败则退化为历史 flag）。
    req = requirement
    if req is None:
        if campaign is None:
            return None, "闭环未启动：Campaign 不存在"
        try:
            req = requirement_from_campaign(campaign)
        except Exception as exc:  # noqa: BLE001
            logger.debug("requirement_from_campaign failed for %s: %s", workbench_campaign_id, exc)
            req = None

    prior_rmse, prior_gens, converged, conv_msg = _campaign_loop_context(workbench_campaign_id, req)
    if converged:
        return None, conv_msg

    # P1-6: 原子消耗一次轮数；达上限则不 dispatch 并明确提示。
    # 显式 trigger_loop=True（用户手动勾选）不受轮数上限约束。
    if trigger_loop is not True and pid:
        try:
            from ..db.project_store import get_project_store

            ok, reason = get_project_store().try_consume_auto_loop_round(pid)
            if not ok:
                return None, f"闭环未启动：{reason}"
        except Exception as exc:  # noqa: BLE001
            logger.debug("auto_loop round consume failed: %s", exc)

    task_id = _start_loop_task(
        req,
        # Audit P1-2: the loop job belongs to the campaign's owner, so
        # its idempotency key / task id are owner-scoped like the rest.
        owner_id=getattr(campaign, "owner_id", None) if campaign is not None else None,
        workbench_campaign_id=workbench_campaign_id,
        campaign_state=campaign_state,
        optimize_engine=optimize_engine,
        doe_engine=doe_engine,
        n_suggest=n_suggest,
        prior_rmse_history=prior_rmse,
        prior_rmse_generations=prior_gens,
    )
    if task_id is None:
        # W1-10 ②: dispatch failed (dead broker / publish error). The sync
        # itself already succeeded, so this is a "loop not started" message,
        # not a sync failure — and the next sync can trigger the loop again.
        return None, "闭环未启动：后台任务提交失败（任务队列不可达或入队异常），同步结果已保存，下次同步可重新触发"
    # P4.2: optional dossier S6/S7 patch when loop starts (default OFF).
    try:
        from .wiki.dossier import notify_dossier_event_for_campaign

        notify_dossier_event_for_campaign(workbench_campaign_id, "loop_updated")
    except Exception:
        pass
    return task_id, "已启动闭环：优化收敛分析 + 下一轮 DOE 建议"


def _start_loop_task(
    requirement: Requirement,
    *,
    owner_id: str | None = None,
    workbench_campaign_id: int,
    campaign_state: str | None = None,
    optimize_engine: str = "auto",
    doe_engine: str = "auto",
    n_suggest: int = 4,
    prior_rmse_history: list[dict[str, float]] | None = None,
    prior_rmse_generations: list[str | None] | None = None,
) -> str | None:
    """Fire-and-forget closed-loop task; returns task_id for SSE tracking.

    W1-10 ②: routed through the dispatch kernel
    (``services.dispatch.dispatch_task_kernel``) like every other
    submission instead of calling ``.delay()`` directly, so a dead broker
    yields an explicit dispatch failure (and the sync response can say the
    loop did not start) instead of a Celery exception failing the whole
    sync, and the job gets a durable outbox row that ``recover_stalled``
    can replay (handler: ``dispatcher._HANDLERS["loop"]``). Returns None
    on dispatch failure; the caller turns that into a "loop not started"
    message — the sync itself already succeeded and must not fail for it.
    """
    from .dispatch import dispatch_task_kernel as dispatch_task
    from ..api._idempotency import enqueue_outbox
    from ..worker.tasks import run_loop_task, task_manager

    settings = get_settings()
    payload = {
        "requirement": requirement.model_dump(),
        "iterations": settings.optimize_iterations,
        "n_suggest": n_suggest,
        "optimize_engine": optimize_engine,
        "doe_engine": doe_engine,
        "workbench_campaign_id": workbench_campaign_id,
        "campaign_state": campaign_state,
        "prior_rmse_history": prior_rmse_history or [],
        "prior_rmse_generations": prior_rmse_generations,
    }

    outbox_id = enqueue_outbox("loop", payload, owner_id=owner_id)

    if settings.celery_eager:
        # Register before the eager thread starts (the old order): a fast
        # RUNNING progress write must not land before registration.
        task_id = f"loop-{uuid.uuid4().hex[:16]}"
        task_manager.register_celery_task(task_id, "loop", owner_id=owner_id)
        try:
            dispatch_task(run_loop_task, payload, "loop", outbox_id=outbox_id, task_id=task_id)
        except Exception:
            logger.exception("workbench loop eager dispatch failed")
            return None
        return task_id

    try:
        task_id = dispatch_task(run_loop_task, payload, "loop", outbox_id=outbox_id)
    except Exception as exc:
        # dispatch_task_kernel already maps probe/publish failures to
        # DispatchUnavailable; the loop is fire-and-forget, so log and
        # report "not started", never raise into the sync endpoint that
        # already saved its results.
        logger.warning("workbench loop dispatch failed: %s", exc)
        return None
    task_manager.register_celery_task(task_id, "loop", owner_id=owner_id)
    return task_id


# ── Loop history reset ──────────────────────────────────────────────────
def reset_campaign_loop(campaign_id: int) -> bool:
    """清空 campaign 的 loop_history，允许收敛后重启闭环。

    收敛重估（_campaign_loop_context）是自动路径；reset 是手动兜底：
    用户改了目标/想从头迭代时直接清空历史。返回 False 表示 campaign 不存在。
    """
    from ..db.campaign_store import get_campaign_store

    try:
        ok = get_campaign_store().clear_loop_history_sync(int(campaign_id))
    except Exception as exc:  # noqa: BLE001
        logger.error("reset_campaign_loop failed for %s: %s", campaign_id, exc)
        return False
    if ok:
        logger.info("loop history reset for campaign %s", campaign_id)
    return ok


# ── DOE cycle pause/resume hooks ─────────────────────────────────────────
# The flag lives in the database (``db.doe_pause_store``), not in Redis: pausing has to work where there is no Redis
# (development, eager mode) and must not read as "not paused" when something is unreachable.
def pause_resume_doecyle(campaign_id: int, is_paused: bool, *, ttl_hours: float | None = None) -> bool:
    """Pause or resume a campaign's closed loop; the loop / doe_cycle tasks check the flag before they start.

    A pause lasts ``ttl_hours`` - by default ``FORMUNEX_DOE_CYCLE_PAUSE_TTL_HOURS`` (24 h; 0 = until resumed) - and
    then lapses on its own, which is logged and shown (``get_doecyle_status``). Returns False when the database
    could not be written (the API answers 503); an unknown campaign raises ``CampaignNotFoundError``.
    """
    from sqlalchemy.exc import SQLAlchemyError

    from ..db import doe_pause_store as store

    try:
        if is_paused:
            if ttl_hours is None:
                ttl_hours = get_settings().doe_cycle_pause_ttl_hours
            state = store.set_paused(campaign_id, ttl_hours=ttl_hours)
            logger.info(
                "DOE cycle for campaign %s paused (%s)",
                campaign_id,
                f"until {store.utc_iso(state.paused_until)}" if state.paused_until else "until resumed",
            )
        else:
            store.clear_pause(campaign_id)
            logger.info("DOE cycle for campaign %s resumed", campaign_id)
        return True
    except SQLAlchemyError as exc:
        logger.error("Failed to pause/resume DOE cycle for campaign %s: %s", campaign_id, exc)
        return False


def is_doecycle_paused(campaign_id: int) -> bool:
    """Whether ``campaign_id`` has an active pause. A pause that has run out is recorded and logged by this read.

    A database error propagates: the callers (loop dispatch, the worker tasks) are not allowed to take "could
    not find out" for "not paused" and start the loop the user stopped.
    """
    from ..db import doe_pause_store as store

    return store.read_state(campaign_id).paused


def get_doecyle_status(campaign_id: int) -> Optional[Dict[str, Any]]:
    """The pause state of a campaign's closed loop (``None`` when the database cannot be read).

    ``{"isPaused", "lastUpdated" (when the pause was set), "campaignId", "pausedUntil" (null = until resumed),
    "lapsedAt"}`` - times are ISO-8601 UTC (``...Z``). ``lapsedAt`` is set for a week after a pause ran out on its
    own, so the UI can say that the loop is running again and why.
    """
    from ..clock import utcnow
    from ..db import doe_pause_store as store

    try:
        state = store.read_state(campaign_id)
    except Exception as exc:  # the UI polls this: degrade (see the endpoint) rather than fail it
        logger.error("Failed to get DOE cycle status for campaign %s: %s", campaign_id, exc)
        return None
    lapsed_at = state.lapsed_at if state.lapsed_at and utcnow() - state.lapsed_at <= store.LAPSE_NOTICE else None
    return {
        "isPaused": state.paused,
        "lastUpdated": store.utc_iso(state.paused_at) if state.paused else None,
        "campaignId": campaign_id,
        "pausedUntil": store.utc_iso(state.paused_until) if state.paused else None,
        "lapsedAt": store.utc_iso(lapsed_at),
    }
