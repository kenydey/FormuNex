"""Audit 2027-01-01 batch 0 cluster C, N-01: active learning must not seed
EI/BayBE selection with another project's experiment records.

Root cause: ``active_learning_doe`` fell back to
``registry.records_for(req.domain)`` (no project) when ``existing`` was
empty — the API default — and ``records_for(project_id="")`` returns the
whole domain. ``doe_cycle_service.load_prior_measurements`` had the same
fallback for project-less requirements.
"""
from __future__ import annotations

from types import SimpleNamespace

from app.domain.schemas import DOEPlan, ExperimentRecord, ProductDomain, Requirement

DOMAIN = ProductDomain.anticorrosion_coating


def _rec(label: str, project_id: str) -> ExperimentRecord:
    return ExperimentRecord(
        domain=DOMAIN,
        project_id=project_id,
        factors={"resin_wt_pct": 60.0},
        measured={"salt_spray_hours": 500.0},
        label=label,
    )


def _run_active(monkeypatch, req, existing, registry_records):
    """Drive active_learning_doe's legacy path with a capturing stub."""
    import app.pipeline.workflow as workflow_mod
    import app.services.active_learning as al
    import app.services.doe_adaptive as adaptive_mod
    import app.services.training as training_mod

    calls: list[dict] = []

    def fake_records_for(domain, project_id="", *, measured_only=False):
        calls.append({"domain": domain, "project_id": project_id})
        # Deliberately ignore the filter: the service must scope defensively
        # even if a registry/stub hands back other projects' rows.
        return list(registry_records)

    captured: dict = {}

    def fake_legacy(req_, existing_, n_suggest, design, **kwargs):
        captured["existing"] = list(existing_ or [])
        return DOEPlan(design="lhs", factors=[], runs=[], domain=DOMAIN)

    monkeypatch.setattr(training_mod.registry, "records_for", fake_records_for)
    monkeypatch.setattr(al, "_legacy_active_learning_doe", fake_legacy)
    monkeypatch.setattr(workflow_mod, "_cache_plan", lambda plan: None)
    monkeypatch.setattr(
        adaptive_mod, "enrich_active_doe_result", lambda base, req_, existing_, **kw: base
    )
    result = al.active_learning_doe(req, existing=existing, engine="legacy")
    assert result.engine == "legacy"
    return captured["existing"], calls


def test_empty_existing_fallback_is_project_scoped(monkeypatch):
    req = Requirement(domain=DOMAIN, project_id="proj-A")
    registry_records = [_rec("a", "proj-A"), _rec("b", "proj-B"), _rec("g", "")]
    existing, calls = _run_active(monkeypatch, req, [], registry_records)
    assert calls == [{"domain": DOMAIN, "project_id": "proj-A"}]
    assert [r.label for r in existing] == ["a", "g"]


def test_no_project_is_cold_start_not_all_projects(monkeypatch):
    req = Requirement(domain=DOMAIN, project_id="")
    existing, calls = _run_active(monkeypatch, req, [], [_rec("b", "proj-B")])
    assert calls == []  # registry never read without a project
    assert existing == []


def test_caller_supplied_other_project_records_are_dropped(monkeypatch):
    req = Requirement(domain=DOMAIN, project_id="proj-A")
    existing, calls = _run_active(
        monkeypatch, req, [_rec("b", "proj-B")], [_rec("a", "proj-A"), _rec("b", "proj-B")]
    )
    # Supplied records were all foreign, so the scoped fallback runs.
    assert calls and calls[0]["project_id"] == "proj-A"
    assert [r.label for r in existing] == ["a"]


def test_caller_supplied_own_records_skip_registry(monkeypatch):
    req = Requirement(domain=DOMAIN, project_id="proj-A")
    existing, calls = _run_active(
        monkeypatch, req, [_rec("a", "proj-A"), _rec("b", "proj-B")], [_rec("x", "proj-A")]
    )
    assert calls == []
    assert [r.label for r in existing] == ["a"]


def test_load_prior_measurements_no_project_cold_start(monkeypatch):
    from app.services import doe_cycle_service as mod
    import app.services.training as training_mod

    def boom(*a, **k):  # pragma: no cover - must not be called
        raise AssertionError("registry read without a project")

    monkeypatch.setattr(training_mod.registry, "records_for", boom)
    req = SimpleNamespace(domain=DOMAIN, project_id="")
    assert mod.load_prior_measurements(req) == []


def test_load_prior_measurements_filters_foreign_rows(monkeypatch):
    from app.services import doe_cycle_service as mod
    import app.services.training as training_mod

    seen: dict = {}

    def fake_records_for(domain, project_id="", *, measured_only=False):
        seen.update(project_id=project_id, measured_only=measured_only)
        return [_rec("a", "proj-A"), _rec("b", "proj-B")]

    monkeypatch.setattr(training_mod.registry, "records_for", fake_records_for)
    req = SimpleNamespace(domain=DOMAIN, project_id="proj-A")
    out = mod.load_prior_measurements(req)
    assert seen == {"project_id": "proj-A", "measured_only": True}
    assert [r.label for r in out] == ["a"]


def test_known_failures_scoped_and_fail_closed(monkeypatch):
    import app.services.active_learning as al
    import app.services.failure_memory as fm

    seen: list = []
    monkeypatch.setattr(
        fm, "failed_records", lambda domain, project_id="": seen.append(project_id) or []
    )
    assert al._known_failures(DOMAIN, "") == []
    assert seen == []  # no project: never a domain-wide failure read
    assert al._known_failures(DOMAIN, "proj-A") == []
    assert seen == ["proj-A"]
