"""W1-13: gate rules — G2 per regulation, G7 UN grouping, Pareto NaN, KG note."""
from __future__ import annotations

from types import SimpleNamespace

import pytest


def test_pareto_nan_rows_never_occupy_frontier():
    from app.domain.schemas import ObjectiveSpec
    from app.services.tradeoff_analysis import compute_pareto_mask, compute_pareto_ranks
    objs = [ObjectiveSpec(metric="a", direction="maximize"), ObjectiveSpec(metric="b", direction="maximize")]
    # Old behavior: the NaN row compared as neither dominated nor dominating
    # and sat on front 0 forever.
    assert compute_pareto_ranks([[float("nan"), 10.0], [5.0, 5.0]], objs) == [None, 0]
    assert compute_pareto_mask([[float("nan"), 10.0], [5.0, 5.0]], objs) == [False, True]
    assert compute_pareto_ranks([[float("nan"), 1.0], [float("nan"), 2.0]], objs) == [None, None]
    assert compute_pareto_ranks([[1.0, 2.0], [2.0, 1.0], [1.0, 1.0]], objs) == [0, 0, 1]


def _doc(doc_id, lang, reg, un, density=None, regulated=None):
    facts = {"un_number": un}
    if regulated is not None:
        facts["transport_regulated"] = regulated
    if density is not None:
        facts["properties"] = {"density_g_cm3": density}
    return SimpleNamespace(id=doc_id, doc_type="sds", lang=lang, regulation=reg, version_no=1,
                           content={"meta": {"facts": facts}})


def test_g7_un_number_grouped_by_regulation():
    from app.services.plm.release.gate import Check, _check_consistency
    c = Check("consistency", "G7", "t")
    _check_consistency(c, [_doc("d1", "zh-CN", "CN", "1993"), _doc("d2", "zh-CN", "EU", "1263")])
    assert not [i for i in c.items if i["key"].startswith("un_number")]
    c = Check("consistency", "G7", "t")
    _check_consistency(c, [_doc("d1", "zh-CN", "EU", "1263"), _doc("d2", "en-US", "EU", "1993")])
    assert len([i for i in c.items if i["key"].startswith("un_number")]) == 1
    assert "[EU]" in c.items[0]["message"]
    c = Check("consistency", "G7", "t")
    _check_consistency(c, [_doc("d1", "zh-CN", "CN", "1993", density=1.35),
                           _doc("d2", "en-US", "CN", "1993", density=1.45)])
    assert any("density_g_cm3" in i["message"] for i in c.items)


def test_g7_regulated_sds_without_un_number_fails():
    # BUG-2 (2026-11-30 review): None == None across languages used to pass;
    # a regulated product with no UN number must now fail G7, never waivable.
    from app.services.plm.release.gate import Check, _check_consistency
    c = Check("consistency", "G7", "t")
    _check_consistency(c, [_doc("d1", "zh-CN", "CN", None, regulated=True),
                           _doc("d2", "en-US", "CN", None, regulated=True)])
    fails = [i for i in c.items if i["key"].startswith("un_number")]
    assert len(fails) == 2
    assert all(i["waivable"] is False for i in fails)
    assert all("未推导出 UN 编号" in i["message"] for i in fails)


def test_g7_unregulated_sds_without_un_number_passes():
    from app.services.plm.release.gate import Check, _check_consistency
    c = Check("consistency", "G7", "t")
    _check_consistency(c, [_doc("d1", "zh-CN", "CN", None, regulated=False)])
    assert not [i for i in c.items if i["key"].startswith("un_number")]


def test_g7_regulated_sds_with_un_number_passes():
    from app.services.plm.release.gate import Check, _check_consistency
    c = Check("consistency", "G7", "t")
    _check_consistency(c, [_doc("d1", "zh-CN", "CN", "1950", regulated=True),
                           _doc("d2", "en-US", "CN", "1950", regulated=True)])
    assert not [i for i in c.items if i["key"].startswith("un_number")]


def test_g7_sds_without_transport_regulated_flag_is_not_judged():
    # Facts written before transport_regulated existed carry no flag: the
    # gate cannot tell "not regulated" from "regulated but no UN number",
    # so it skips them instead of failing every old unregulated SDS.
    # Those documents must be regenerated to be judged by this check.
    from app.services.plm.release.gate import Check, _check_consistency
    c = Check("consistency", "G7", "t")
    _check_consistency(c, [_doc("d1", "zh-CN", "CN", None)])
    assert not [i for i in c.items if i["key"].startswith("un_number")]


def test_g2_evaluates_per_regulation(monkeypatch):
    """Wiring: G2 calls ruleset_for per document regulation; a failure under
    EU must not masquerade as a CN failure (or vice versa)."""
    from app.services.plm.release import gate

    def fake_build(session, items, rs, **kw):
        # rs is the ruleset dict returned by the mocked load_ruleset: the EU
        # assessment sees only a weak source, the CN one a trusted source.
        hazards = [SimpleNamespace(source="pubchem")] if rs["name"] == "rs-EU" else [SimpleNamespace(source="cn_catalog")]
        comp = SimpleNamespace(name="二甲苯", cas="1330-20-7", pct=30.0, assessed=True,
                               hazards=hazards, substance_id=None)
        return SimpleNamespace(components=[comp])

    monkeypatch.setattr(gate, "ruleset_for", lambda reg: f"rs-{reg}")
    # Stage 3 / SR-024: _check_substances now builds a CachedLookup from the
    # ruleset, so the mock must be a minimal RuleSet-shaped dict, not a
    # bare name string (the old code never unpacked it).
    monkeypatch.setattr(gate, "load_ruleset",
                        lambda name: {"name": name, "assessed_not_classified_cas": [], "source_priority": None})
    monkeypatch.setattr(gate, "build_components", fake_build)
    c = gate.Check("substance_data", "G2", "t")
    comps = gate._check_substances(None, c, [{"name": "二甲苯", "pct": 30.0}], ["CN", "EU"])
    assert len(comps) == 1
    assert c.evidence["regulations"] == ["CN", "EU"]
    fails = [(i["key"], i["message"]) for i in c.items]
    assert len(fails) == 1
    assert fails[0][0].endswith(":EU") and "[EU]" in fails[0][1] and "置信度不足" in fails[0][1]


@pytest.fixture()
def factory(tmp_path):
    from app.db.database import Base, make_engine, make_session_factory
    from app.db.models import ProjectRow

    engine = make_engine(f"sqlite:///{tmp_path}/w113.db")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    # Stage 2 / SR-032: plans and tasks must name a live project.
    with factory() as s:
        s.add(ProjectRow(id="proj-A"))
        s.commit()
    return factory


def test_kg_gate_note_reaches_dispatch_response(factory):
    """W1-13 (D14): fail-open stays, but the skip note reaches the scheduler."""
    from app.db import doe_plan_store
    from app.domain.schemas import DOEFactor, DOEPlan, DOERun, ProductDomain
    from app.services.lab import tasks
    plan = DOEPlan(design="lhs", factors=[DOEFactor(name="x", low=0.0, high=1.0)],
                   runs=[DOERun(run_id=1, coded={"x": 0.0}, natural={"x": 0.0})],
                   plan_id="dp-kg", domain=ProductDomain.surface_treatment,
                   notes="KG chemical gate skipped: boom")
    with factory() as s:
        doe_plan_store.save(s, plan, project_id="proj-A")
        s.commit()
        out = tasks.dispatch_plan(s, "dp-kg", metrics=[{"metric": "m"}], user_id="u1", project_id="proj-A")
    assert out["plan_notes"] is not None and "KG chemical gate skipped" in out["plan_notes"]
    assert out["created"]
