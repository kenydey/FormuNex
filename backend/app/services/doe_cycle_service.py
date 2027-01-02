"""
DOE cycle service for closed-loop automation.

Executes one iteration of the Bayesian optimization closed-loop:

    prior measurements (training registry)
        -> candidate formulations (Top-12, recommendation service)
        -> next experiment points (BayBE, seeded with prior measurements;
           LHS fallback)
        -> persist experiments as pending + provenance links

The closed-loop property: round N+1 reads round N's measured results from
the training registry (populated by workbench sync / CSV import), so the
optimizer actually learns across cycles instead of re-seeding from scratch.
"""
from __future__ import annotations

import logging
from typing import Any

from ..domain.schemas import ExperimentRecord, Requirement
from ..db.database import default_session_factory
from ..db.session_utils import commit_session
from ..db.models import DOECycleRunRow, ExperimentRow
from sqlalchemy import select

logger = logging.getLogger(__name__)


def record_cycle_run(
    *,
    project_id: str,
    domain: str,
    engine: str,
    prior_measurement_count: int,
    experiment_count: int,
    status: str,
    best_objective_value: float | None = None,
    target_value: float | None = None,
    objective_metric: str | None = None,
    objective_direction: str | None = None,
    convergence_reason: str | None = None,
) -> None:
    """Wave 3-2: persist one closed-loop cycle execution for observability.

    P2-4 adds objective tracking columns (all nullable; old callers unaffected).
    Fail-open: a recording failure must never break the cycle itself.
    """
    try:
        factory = default_session_factory()
        with commit_session(factory) as session:
            session.add(
                DOECycleRunRow(
                    # P3-D1: unassigned runs are NULL, not "" ("" equals
                    # no project and satisfies no IS NULL query).
                    project_id=project_id or None,
                    domain=domain or "",
                    engine=engine or "",
                    prior_measurement_count=prior_measurement_count,
                    experiment_count=experiment_count,
                    status=status,
                    best_objective_value=best_objective_value,
                    target_value=target_value,
                    objective_metric=objective_metric or "",
                    objective_direction=objective_direction or "",
                    convergence_reason=convergence_reason or "",
                )
            )
    except Exception as e:  # noqa: BLE001 - observability must not break cycles
        logger.warning("Failed to record DOE cycle run: %s", e)


def load_prior_measurements(requirement: Requirement) -> list[ExperimentRecord]:
    """Read measured experiments from the training registry.

    This is the closed-loop feedback channel: workbench sync and CSV import
    push measured rows into the registry; the next cycle consumes them here.
    Fail-open: registry errors degrade to an empty list (cold start).
    """
    # Audit N-01: ``records_for(project_id="")`` returns every project's
    # records, so a project-less requirement used to seed its cycle (and
    # persist NULL-project experiments) from other projects' measurements.
    # No project = cold start, never an all-projects read.
    project_id = (requirement.project_id or "").strip()
    if not project_id:
        logger.info("DOE cycle without project_id: cold start (no prior measurements)")
        return []
    try:
        from .active_learning import project_scoped_records
        from .training import registry

        records = project_scoped_records(
            list(registry.records_for(
                requirement.domain, project_id=project_id, measured_only=True
            )),
            requirement.domain,
            project_id,
        )
        logger.info("Loaded %d prior measurements for DOE cycle", len(records))
        return records
    except Exception as e:  # pragma: no cover - defense in depth
        logger.warning("Failed to load prior measurements, cold start: %s", e)
        return []


def lab_measurement_source(prior_measurements: list[ExperimentRecord]) -> str:
    """P0-2: 本轮 DOE/优化所依据数据的来源标记。

    任一 prior 记录为真实测量 (``source in REAL_SOURCES`` 且有实测值) 即返回
    ``"lab"``; 否则 ``"predictor_virtual"``。此前该标记在三处被写死, 永远
    到不了 ``"lab"`` —— 即使 BayBE 实际已被 lab 数据 seed。
    """
    from ..domain.schemas import REAL_SOURCES

    for rec in prior_measurements or []:
        try:
            # v13-3: workbench 真实测量也算 real。
            if getattr(rec, "source", "") in REAL_SOURCES and rec.measured:
                return "lab"
        except Exception:  # noqa: BLE001
            continue
    return "predictor_virtual"


def build_candidate_formulations(requirement: Requirement) -> list:
    """Step 1 (plan building): Top-12 candidate formulations.

    Fail-open: falls back to a single baseline formulation, with error-level
    logging so silent degradation is visible.
    """
    # 注意：RecommendFormulationsRequest 的 n 约束为 le=12；n=20 会恒抛
    # ValidationError 并被吞掉导致恒回退 baseline（P1 B-9）。
    try:
        from ..api.formulations import (
            RecommendFormulationsRequest,
            recommend_formulations as recommendation_recommend_formulations,
        )

        req_obj = RecommendFormulationsRequest(requirement=requirement, n=12)
        rec_result = recommendation_recommend_formulations(req_obj)
        # ``scored`` are the validated, ranked ``Formulation`` objects (they carry
        # ``ingredients``, which provenance needs); ``formulas`` are the raw
        # ``RecommendedFormula`` rows. The response has no ``formulations`` field —
        # reading one made this raise AttributeError on every cycle, so the Top-12
        # was always discarded in favour of the baseline (after a full LLM call).
        candidates = list(rec_result.scored or [])
        if not candidates:
            raise ValueError("recommendation returned no scored candidates")
        logger.info("Got %d candidate formulations", len(candidates))
        return candidates
    except Exception as e:
        # Fail-open：回退单条 baseline，但必须打 error 级日志，避免静默降级
        # （Top-12 候选从未生效的故障模式）。
        logger.error("Failed to get recommendations: %s", e)
        from ..domain import knowledge

        baseline = knowledge.baseline_formulation(requirement)
        candidates = [baseline] if baseline else []
        logger.warning("Using fallback: %d formulations", len(candidates))
        return candidates


def generate_experiment_dicts(
    requirement: Requirement,
    prior_measurements: list[ExperimentRecord],
    budget_remaining: int | None = None,
    seed: int | None = None,
    workbench_campaign_id: int | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Step 2 (execution dispatch): generate the next experiment points.

    BayBE is seeded with ``prior_measurements`` so round N+1 learns from
    round N. When BayBE is unavailable, falls back to LHS (which itself
    falls back to registry records inside ``active_learning_doe``).

    Returns ``(engine, dicts)`` where engine is ``"baybe"`` or ``"lhs"``
    (Wave 3-2: observability).
    """
    try:
        from ..services.engines.baybe_engine import BaybeCampaignEngine

        baybe_engine = BaybeCampaignEngine()
        if not baybe_engine.available():
            logger.warning("Baybe engine not available, falling back to LHS")
            return _generate_via_lhs(
                requirement, prior_measurements, budget_remaining=budget_remaining, seed=seed,
                workbench_campaign_id=workbench_campaign_id,
            )
        return _generate_via_baybe(
            requirement, prior_measurements, baybe_engine, budget_remaining=budget_remaining, seed=seed,
            workbench_campaign_id=workbench_campaign_id,
        )
    except Exception as e:
        logger.error("Failed to generate experiments: %s", e)
        raise


def _generate_via_lhs(
    requirement: Requirement,
    prior_measurements: list[ExperimentRecord],
    budget_remaining: int | None = None,
    seed: int | None = None,
    workbench_campaign_id: int | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    from ..services.active_learning import active_learning_doe

    # A-7: budget-aware fallback — never generate points when the budget is
    # exhausted, even if called outside run_doe_cycle's P2-4 hard stop.
    if budget_remaining is not None and budget_remaining <= 0:
        logger.info(
            "LHS fallback held: budget exhausted (remaining=%s)", budget_remaining
        )
        return "lhs", []
    active_result = active_learning_doe(
        req=requirement,
        existing=prior_measurements or None,  # None -> registry fallback inside
        n_suggest=5,
        design="lhs",
        engine="auto",
        workbench_campaign_id=workbench_campaign_id,
        budget_remaining=budget_remaining,
        seed=seed,
    )
    experiment_dicts = [_run_to_dict(run) for run in active_result.plan.runs]
    logger.info("Generated %d experiments via LHS fallback", len(experiment_dicts))
    return "lhs", experiment_dicts


def _generate_via_baybe(
    requirement: Requirement,
    prior_measurements: list[ExperimentRecord],
    baybe_engine: Any,
    budget_remaining: int | None = None,
    seed: int | None = None,
    workbench_campaign_id: int | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    active_result = baybe_engine.recommend(
        req=requirement,
        measurements=prior_measurements,  # closed-loop: seed with real data
        batch_size=5,
        design="baybe_active",
        workbench_campaign_id=workbench_campaign_id,
        budget_remaining=budget_remaining,
        seed=seed,
    )
    # v27 P0-3: 预算截断（direct baybe 路径；active_learning_doe 内的两条路径已各自截断）。
    from ..services.active_learning import apply_budget_cap

    apply_budget_cap(active_result.plan, budget_remaining)
    experiment_dicts = [_run_to_dict(run) for run in active_result.plan.runs]
    logger.info("Generated %d experiments via Baybe", len(experiment_dicts))
    return "baybe", experiment_dicts


def _run_to_dict(run: Any) -> dict[str, Any]:
    return {
        "run_id": run.run_id,
        "coded_factors": run.coded,
        "natural_factors": run.natural,
        "ai_suggested": run.ai_suggested,
        "infeasible": run.infeasible,
        "infeasible_reason": run.infeasible_reason,
    }


def persist_experiments(
    requirement: Requirement,
    experiment_dicts: list[dict[str, Any]],
    candidate_formulations: list,
    *,
    task_id: str | None = None,
    workbench_campaign_id: int | None = None,
) -> dict[str, Any]:
    """Step 3 (result convergence): persist pending experiments + provenance."""
    factory = default_session_factory()
    with commit_session(factory) as session:
        if task_id:
            # P1-A7 (2026-11-04 deep review): replay/autoretry cleanup.
            # A cycle whose persist already committed but whose task
            # crashed before record_done is replayed under the same
            # task_id; without this, the regenerated batch stacks a
            # duplicate set of pending experiments. Drop this task's
            # previous batch first — but only still-unmeasured rows:
            # losing a lab measurement to the rare measure-then-replay
            # race is worse than a duplicate pending point.
            prior = session.execute(
                select(ExperimentRow).where(ExperimentRow.doe_task_id == task_id)
            ).scalars().all()
            for row in prior:
                if not row.measured:
                    session.delete(row)
        experiment_ids = []
        skipped_infeasible: list[str] = []
        for exp_dict in experiment_dicts:
            # P1-C17: an infeasible point must never become pending lab
            # work. Skip it and report the interception instead of
            # persisting it as-is; the reason stays in the task result.
            if exp_dict.get("infeasible"):
                skipped_infeasible.append(str(exp_dict.get("infeasible_reason") or exp_dict["run_id"]))
                continue
            # P2-C24: only numeric factors. The old code copied
            # natural_factors wholesale despite the comment above it —
            # a nested dict (e.g. "_doe_metadata") breaks downstream
            # consumers that read factors as dict[str, float].
            base_factors = {k: v for k, v in exp_dict["natural_factors"].items()
                            if isinstance(v, (int, float)) and not isinstance(v, bool)}
            doe_metadata = {
                "ai_suggested": exp_dict["ai_suggested"],
                "infeasible": exp_dict["infeasible"],
                "infeasible_reason": exp_dict["infeasible_reason"] or "",
            }

            experiment = ExperimentRow(
                item_id=None,
                domain=requirement.domain.value,
                doe_task_id=task_id,
                workbench_campaign_id=workbench_campaign_id,
                # D6-9 (P3-D1 同款，换表）: 无项目 cycle 的实验行 project_id
                # 写 NULL 而非 ""，否则在项目视图与"未归属"清单中双向查不到。
                project_id=(requirement.project_id or None),
                factors=base_factors,
                cure_temperature_c=None,
                measured={},
                # P2-C24: pending AI-suggested points are not lab
                # measurements; "lab" would let readers mistake them
                # for measured rows.
                source="doe_cycle",
                label=str(exp_dict["run_id"]),
            )
            session.add(experiment)
            session.flush()  # Get the ID
            logger.debug(
                "Saved experiment %s doe_metadata=%s",
                experiment.id,
                doe_metadata,
            )
            experiment_ids.append(str(experiment.id))

        logger.info("Saved %d experiments to database", len(experiment_ids))

    # W2-6 (P1-2): link each saved experiment (run) to the formulation candidates it was generated
    # from. Fail-open: never break the cycle.
    #
    # This runs *after* the transaction above has committed. ``provenance`` writes through its own
    # connection, and SQLite has a single writer: called from inside the ``with`` block it queued
    # behind the very transaction waiting for it, hit the 30 s busy timeout twice per link
    # (``ensure_provenance`` + the insert), and "failed open" — a cycle of N runs × 5 candidates
    # stalled for N·5 minutes holding the write lock against every other request, and recorded no link.
    _link_runs_to_candidates(experiment_ids, candidate_formulations)

    return {
        "experiment_ids": experiment_ids,
        "status": "success",
        "count": len(experiment_ids),
        "skipped_infeasible": len(skipped_infeasible),
        "skipped_infeasible_reasons": skipped_infeasible,
        "message": f"Generated {len(experiment_ids)} new experiments"
                   + (f" ({len(skipped_infeasible)} infeasible points skipped)" if skipped_infeasible else ""),
    }


def _link_runs_to_candidates(experiment_ids: list[str], candidate_formulations) -> None:
    """Record ``run -> formulation`` edges for every saved experiment and each of the (first five) candidates it was
    generated from - all of them in one transaction (``provenance.link_many``). Fail-open: provenance never breaks the cycle."""
    try:
        from . import provenance as _prov

        fids = [_prov.formulation_id_for(f) for f in (candidate_formulations or [])[:5]]
        _prov.link_many([("run", eid, "formulation", fid, "tests") for eid in experiment_ids for fid in fids])
    except Exception:
        pass


def _hold_stub(
    *,
    reason: str,
    message: str,
    best_objective_value: float | None,
    target_value: float | None,
    objective_metric: str,
    objective_direction: str,
) -> dict[str, Any]:
    """P2-4: converged-hold stub — no new experiments are generated."""
    return {
        "experiment_ids": [],
        "status": "success",
        "count": 0,
        "message": message,
        "engine": "converged-hold",
        "held": True,
        "convergence_reason": reason,
        "best_objective_value": best_objective_value,
        "target_value": target_value,
        "objective_metric": objective_metric,
        "objective_direction": objective_direction,
    }


def run_doe_cycle(
    requirement: Requirement,
    budget_remaining: int | None = None,
    seed: int | None = None,
    # P1-1: 透传 workbench_campaign_id，生成的实验关联到 campaign
    workbench_campaign_id: int | None = None,
    # P1-A7: 透传任务 id，persist 层按它做重放清理
    task_id: str | None = None,
) -> dict[str, Any]:
    """Execute one DOE cycle for closed-loop automation.

    Orchestrates: load prior measurements -> build candidates ->
    generate points -> persist.

    P2-4: hard stops before any generation —
    ``budget_remaining <= 0`` or the primary objective target already met
    returns a converged-hold stub (no experiments generated).
    """
    logger.info("Starting DOE cycle for requirement: %s", requirement.domain)

    # 0. Closed-loop feedback: round N's measured results seed round N+1.
    prior_measurements = load_prior_measurements(requirement)
    n_prior = len(prior_measurements)
    # P0-2: 数据来源标记 —— lab 实测 seed 时优化器结果应标记 "lab"。
    measurement_source = lab_measurement_source(prior_measurements)
    project_id = requirement.project_id or ""
    domain = requirement.domain.value if requirement.domain else ""

    # P2-4: objective tracking for the observability row.
    # B-7: 收敛判定统一入口（原从 auto_loop 导入，现下沉到 convergence）。
    from .convergence import (
        best_objective_value,
        primary_objective_spec,
        target_achieved,
    )

    obj_spec = primary_objective_spec(requirement)
    best = best_objective_value(
        prior_measurements, obj_spec.metric, obj_spec.direction
    )
    obj_kwargs = dict(
        best_objective_value=best,
        target_value=obj_spec.target_value,
        objective_metric=obj_spec.metric,
        objective_direction=obj_spec.direction,
    )

    def _record(engine: str, n_experiments: int, status: str, **extra: Any) -> None:
        # Wave 3-2: every terminal path leaves an observability row.
        record_cycle_run(
            project_id=project_id,
            domain=domain,
            engine=engine,
            prior_measurement_count=n_prior,
            experiment_count=n_experiments,
            status=status,
            **{**obj_kwargs, **extra},
        )

    # P2-4 hard stop 1: budget exhausted — before any candidate/generation work.
    if budget_remaining is not None and budget_remaining <= 0:
        logger.info("DOE cycle held: budget exhausted (remaining=%s)", budget_remaining)
        _record("converged-hold", 0, "success", convergence_reason="budget_exhausted")
        return _hold_stub(
            reason="budget_exhausted",
            message=f"预算已耗尽（remaining={budget_remaining}），保留上一轮 DOE，无需新实验建议",
            **obj_kwargs,
        )

    # P2-4 hard stop 2: target already achieved by prior measurements.
    if target_achieved(best, obj_spec):
        logger.info(
            "DOE cycle held: target achieved (%s best=%s target=%s)",
            obj_spec.metric,
            best,
            obj_spec.target_value,
        )
        _record("converged-hold", 0, "success", convergence_reason="target_achieved")
        return _hold_stub(
            reason="target_achieved",
            message=(
                f"目标已达成（{obj_spec.metric} 最优测量值 {best:g}"
                f"已达到目标 {obj_spec.target_value:g}），无需新实验建议"
            ),
            **obj_kwargs,
        )

    # 1. Candidate formulations (Top-12).
    candidate_formulations = build_candidate_formulations(requirement)
    if not candidate_formulations:
        logger.error("No candidate formulations available")
        _record("", 0, "error")
        return {"experiment_ids": [], "status": "error", "message": "No candidates"}

    # 2. Next experiment points (BayBE seeded with priors, else LHS).
    try:
        engine, experiment_dicts = generate_experiment_dicts(
            requirement, prior_measurements, budget_remaining=budget_remaining, seed=seed,
            workbench_campaign_id=workbench_campaign_id,
        )
    except Exception as e:
        _record("", 0, "error")
        return {"experiment_ids": [], "status": "error", "message": f"Generation failed: {e}"}

    # 3. Persist as pending + provenance links.
    try:
        result = persist_experiments(
            requirement, experiment_dicts, candidate_formulations,
            task_id=task_id, workbench_campaign_id=workbench_campaign_id,
        )
        # P1-1: 结果中携带 campaign_id，便于上游关联
        if workbench_campaign_id is not None:
            result["workbench_campaign_id"] = workbench_campaign_id
    except Exception as e:
        logger.error("Failed to save experiments: %s", e)
        _record(engine, 0, "error")
        return {"experiment_ids": [], "status": "error", "message": f"Save failed: {e}"}
    _record(engine, result.get("count", 0), "success")
    # Wave 3-2: enrich the task result with observability fields.
    result["engine"] = engine
    result["prior_measurement_count"] = n_prior
    # P0-2: 本轮所依据数据的来源 (lab 实测 / predictor_virtual)。
    result["measurement_source"] = measurement_source
    return result
