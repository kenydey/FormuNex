"""dshchem A3: 2D structure SVG rendering endpoint.

Covers ``GET /api/chemistry/structure-svg`` (in-process RDKit
``MolDraw2DSVG(480, 360)``, no subprocess bridge, no file, no index):
valid SVG shape, structured 4xx errors for invalid SMILES and for a
missing/blank ``smiles`` parameter — never a 500.

Golden fixture: aspirin ``CC(=O)Oc1ccccc1C(=O)O`` (dshchem report §3 A3:
SVG valid, viewBox 480x360, atom/bond paths, ~8778 chars).
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)

ASPIRIN_SMILES = "CC(=O)Oc1ccccc1C(=O)O"


def test_structure_svg_aspirin_valid():
    res = client.get("/api/chemistry/structure-svg", params={"smiles": ASPIRIN_SMILES})
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("image/svg+xml")
    assert res.headers.get("cache-control") == "no-store"
    svg = res.text
    # RDKit fixed canvas: 480x360 with a viewBox the frontend scales.
    assert "viewBox='0 0 480 360'" in svg
    assert "width='480px'" in svg and "height='360px'" in svg
    # Atom/bond paths actually drawn (not an empty canvas).
    assert "<path" in svg
    assert svg.count("<path") >= 10
    # dshchem self-check measured ~8778 chars for aspirin; same order here.
    assert 1000 < len(svg) < 50000


def test_structure_svg_invalid_smiles_structured_400():
    res = client.get("/api/chemistry/structure-svg", params={"smiles": "not-a-molecule"})
    assert res.status_code == 400
    body = res.json()
    assert isinstance(body.get("detail"), str) and body["detail"]


def test_structure_svg_missing_smiles_structured_400():
    res = client.get("/api/chemistry/structure-svg")
    assert res.status_code == 400
    body = res.json()
    assert isinstance(body.get("detail"), str) and body["detail"]


def test_structure_svg_blank_smiles_structured_400():
    res = client.get("/api/chemistry/structure-svg", params={"smiles": "   "})
    assert res.status_code == 400
    assert res.json().get("detail")


def test_structure_svg_never_500_on_garbage_input():
    for bad in ("[", "C(((", "not-a-molecule", "Xx", "C1CC"):
        res = client.get("/api/chemistry/structure-svg", params={"smiles": bad})
        assert res.status_code in (400, 422), (bad, res.status_code)
        assert res.status_code != 500
