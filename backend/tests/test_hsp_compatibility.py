"""形态 B 批 2: HSP solvent compatibility engine + tool gating.

Golden values are exact arithmetic from the Hansen definition
Ra² = 4·ΔδD² + ΔδP² + ΔδH² (synthetic points, no bundled dataset —
solvent data licensing was unclear, so δ values are caller-supplied).
"""
from types import SimpleNamespace

import pytest

from app.services import chat_chem_tools as cct
from app.services.chem_validate import check_hsp_compatibility
from app.services.hsp import (
    blend_hsp,
    check_formulation_solvents,
    evaluate_compatibility,
    fit_solubility_sphere,
    hansen_distance,
)

TARGET = {"name": "resin", "d": 18.0, "p": 8.0, "h": 5.0, "radius": 5.0}


def test_distance_exact():
    # Δ=(1,0,0) → Ra=2 (dispersion axis doubled); Δ=(0,3,4) → Ra=5.
    assert hansen_distance(TARGET, {"d": 17.0, "p": 8.0, "h": 5.0}) == 2.0
    assert hansen_distance(TARGET, {"d": 18.0, "p": 11.0, "h": 9.0}) == 5.0
    assert hansen_distance(TARGET, TARGET) == 0.0


def test_red_ranking_and_verdicts():
    out = evaluate_compatibility(TARGET, [
        {"name": "far", "d": 18.0, "p": 16.0, "h": 5.0},      # Ra=8 RED=1.6
        {"name": "same", "d": 18.0, "p": 8.0, "h": 5.0},      # RED=0
        {"name": "edge", "d": 18.0, "p": 13.0, "h": 5.0},     # Ra=5 RED=1.0
    ])
    assert [r["name"] for r in out["results"]] == ["same", "edge", "far"]
    assert [r["red"] for r in out["results"]] == [0.0, 1.0, 1.6]
    assert [r["verdict"] for r in out["results"]] == [
        "compatible", "borderline", "incompatible"]
    assert out["estimate"] is True
    assert out["data_source"] == "caller_supplied"


def test_blend_volume_weighted_and_normalised():
    blend = blend_hsp([
        {"d": 16.0, "p": 4.0, "h": 2.0, "volume_fraction": 70},
        {"d": 20.0, "p": 12.0, "h": 10.0, "volume_fraction": 30},
    ])
    assert blend == {"d": 17.2, "p": 6.4, "h": 4.4}
    out = evaluate_compatibility(TARGET, [
        {"name": "mix", "components": [
            {"d": 18.0, "p": 8.0, "h": 5.0, "volume_fraction": 0.5},
            {"d": 18.0, "p": 8.0, "h": 5.0, "volume_fraction": 0.5},
        ]},
    ])
    assert out["results"][0]["kind"] == "blend"
    assert out["results"][0]["red"] == 0.0


def test_invalid_inputs_rejected():
    with pytest.raises(ValueError):
        evaluate_compatibility({"d": 18, "p": 8, "h": 5}, [{"d": 1, "p": 1, "h": 1}])
    with pytest.raises(ValueError):
        evaluate_compatibility(TARGET, [{"name": "x", "d": -1, "p": 1, "h": 1}])
    with pytest.raises(ValueError):
        evaluate_compatibility(TARGET, [])
    with pytest.raises(ValueError):
        blend_hsp([{"d": 1, "p": 1, "h": 1, "volume_fraction": 0}])


def test_formulation_check_warnings_fail_open():
    warnings = check_formulation_solvents(TARGET, [
        {"name": "good", "d": 18.0, "p": 8.0, "h": 5.0},
        {"name": "bad", "d": 18.0, "p": 16.0, "h": 5.0},
    ])
    assert len(warnings) == 1 and "bad" in warnings[0]
    assert check_hsp_compatibility(TARGET, [{"d": 18, "p": 8, "h": 5}]) == []
    bad_input = check_formulation_solvents({"d": 1}, [])
    assert len(bad_input) == 1 and "输入无效" in bad_input[0]


def test_fit_sphere_recovers_cluster():
    samples = [
        {"d": 18.0, "p": 8.0, "h": 5.0, "good": True},
        {"d": 17.5, "p": 8.5, "h": 5.5, "good": True},
        {"d": 18.5, "p": 7.5, "h": 4.5, "good": True},
        {"d": 18.0, "p": 8.0, "h": 6.0, "good": True},
        {"d": 10.0, "p": 20.0, "h": 20.0, "good": False},
        {"d": 25.0, "p": 0.0, "h": 0.0, "good": False},
    ]
    out = fit_solubility_sphere(samples)
    assert out["accuracy"] == 1.0
    assert abs(out["center"]["d"] - 18.0) < 1.0
    assert out["radius"] > 0


def _ctx(enabled):
    return cct.ChatToolContext(
        allowed_image_refs=frozenset(), structure=None,
        settings=SimpleNamespace(chem_hsp_enabled=enabled),
    )


def test_tool_gated_default_off():
    names_off = [t["function"]["name"] for t in cct.openai_tool_schemas(_ctx(False))]
    assert "hsp_compatibility" not in names_off
    out = cct.execute_tool(
        "hsp_compatibility",
        {"target": TARGET, "solvents": [{"d": 18, "p": 8, "h": 5}]},
        _ctx(False),
    )
    assert out["ok"] is False


def test_tool_on_card_data_and_summary():
    names_on = [t["function"]["name"] for t in cct.openai_tool_schemas(_ctx(True))]
    assert "hsp_compatibility" in names_on
    out = cct.execute_tool(
        "hsp_compatibility",
        {"target": TARGET,
         "solvents": [{"name": "s1", "d": 18.0, "p": 11.0, "h": 9.0}]},
        _ctx(True),
    )
    assert out["ok"] is True
    assert out["hsp"]["results"][0]["red"] == 1.0
    data = cct.structured_tool_data("hsp_compatibility", out)
    assert data["hsp"]["results"][0]["name"] == "s1"
    assert "RED=1.0" in cct.summarize_tool_result("hsp_compatibility", out)
