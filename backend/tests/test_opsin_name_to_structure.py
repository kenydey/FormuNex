"""形态 B 批 3: OPSIN name→structure (API tier, gate default off).

EBI OPSIN is mocked at the make_client seam; live shape verified
2026-12-30 (SUCCESS+smiles/stdinchikey, FAILURE as HTTP 404 JSON).
"""
from types import SimpleNamespace

import pytest

from app.services import chemical_lookup, opsin
from app.services.chat_chem_tools import (
    build_tool_context,
    execute_tool,
    openai_tool_schemas,
    structured_tool_data,
    summarize_tool_result,
)

ON = SimpleNamespace(chem_opsin_enabled=True, chem_opsin_backend="api")
OFF = SimpleNamespace(chem_opsin_enabled=False, chem_opsin_backend="api")


class _Resp:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class _Client:
    def __init__(self, resp=None, exc=None):
        self.resp, self.exc, self.urls = resp, exc, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url):
        self.urls.append(url)
        if self.exc:
            raise self.exc
        return self.resp


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    opsin._CACHE.clear()
    for k in opsin._STATS:
        opsin._STATS[k] = 0
    chemical_lookup._CACHE.clear()
    yield
    opsin._CACHE.clear()
    chemical_lookup._CACHE.clear()


def _mock_api(monkeypatch, resp=None, exc=None):
    client = _Client(resp, exc)
    monkeypatch.setattr(opsin, "make_client", lambda **kw: client)
    return client


SUCCESS = _Resp(200, {
    "status": "SUCCESS", "message": "", "smiles": "C(CCC)OCCO",
    "stdinchi": "InChI=1S/C6H14O2/c1-2-3-4-8-6-5-7/h7H,2-6H2,1H3",
    "stdinchikey": "POAOYUHQDCAZBD-UHFFFAOYSA-N",
})


def test_gate_off_no_network(monkeypatch):
    client = _mock_api(monkeypatch, SUCCESS)
    assert opsin.name_to_structure("2-butoxyethanol", settings=OFF) is None
    assert client.urls == []
    assert opsin.opsin_stats()["attempts"] == 0


def test_success_validated_canonical_and_stats(monkeypatch):
    client = _mock_api(monkeypatch, SUCCESS)
    hit = opsin.name_to_structure("2-butoxyethanol", settings=ON)
    assert hit["source"] == "opsin" and hit["validated"] is True
    assert hit["inchikey"] == "POAOYUHQDCAZBD-UHFFFAOYSA-N"
    # RDKit canonical form, not the raw OPSIN string.
    assert hit["smiles"] != hit["raw_smiles"] or hit["smiles"] == "CCCCOCCO"
    assert "2-butoxyethanol" in client.urls[0]
    stats = opsin.opsin_stats()
    assert stats["attempts"] == 1 and stats["hits"] == 1
    assert stats["hit_rate"] == 1.0
    # Cached: second call makes no new request.
    assert opsin.name_to_structure("2-butoxyethanol", settings=ON)["smiles"] == hit["smiles"]
    assert len(client.urls) == 1


def test_failure_404_is_miss_not_guess(monkeypatch):
    _mock_api(monkeypatch, _Resp(404, {"status": "FAILURE", "message": "uninterpretable"}))
    assert opsin.name_to_structure("not-a-chemical-xyz", settings=ON) is None
    stats = opsin.opsin_stats()
    assert stats["misses"] == 1 and stats["hit_rate"] == 0.0


def test_timeout_degrades_to_none(monkeypatch):
    _mock_api(monkeypatch, exc=TimeoutError("slow"))
    assert opsin.name_to_structure("ethanol", settings=ON) is None
    assert opsin.opsin_stats()["errors"] == 1


def test_chinese_name_rejected_without_network(monkeypatch):
    client = _mock_api(monkeypatch, SUCCESS)
    assert opsin.name_to_structure("乙醇", settings=ON) is None
    assert client.urls == []
    assert opsin.opsin_stats()["rejected"] == 1


def test_invalid_smiles_from_api_is_failure(monkeypatch):
    _mock_api(monkeypatch, _Resp(200, {"status": "SUCCESS", "smiles": "not((smiles"}))
    assert opsin.name_to_structure("ethanol", settings=ON) is None
    assert opsin.opsin_stats()["errors"] == 1


def test_jar_backend_fails_honest(monkeypatch):
    client = _mock_api(monkeypatch, SUCCESS)
    jar = SimpleNamespace(chem_opsin_enabled=True, chem_opsin_backend="jar")
    assert opsin.name_to_structure("ethanol", settings=jar) is None
    assert client.urls == []


def _ctx(settings):
    return build_tool_context(structure=None, attachment_source_ids=[], settings=settings)


def test_tool_schema_and_execution_gate(monkeypatch):
    names_off = [t["function"]["name"] for t in openai_tool_schemas(_ctx(OFF))]
    assert "name_to_structure" not in names_off
    out = execute_tool("name_to_structure", {"name": "ethanol"}, _ctx(OFF))
    assert out["ok"] is False

    names_on = [t["function"]["name"] for t in openai_tool_schemas(_ctx(ON))]
    assert "name_to_structure" in names_on
    _mock_api(monkeypatch, SUCCESS)
    out = execute_tool("name_to_structure", {"name": "2-butoxyethanol"}, _ctx(ON))
    assert out["ok"] is True and out["source"] == "opsin"
    data = structured_tool_data("name_to_structure", out)
    assert data["smiles"] == out["smiles"]
    assert data["inchikey"] == "POAOYUHQDCAZBD-UHFFFAOYSA-N"
    assert data["source"] == "opsin" and data["validated"] is True
    assert "OPSIN" in summarize_tool_result("name_to_structure", out)


def test_lookup_fallback_last_tier(monkeypatch):
    monkeypatch.setattr(chemical_lookup, "_lookup_catalog", lambda q: None)
    monkeypatch.setattr(chemical_lookup, "_lookup_local_library", lambda q: None)
    monkeypatch.setattr(chemical_lookup, "_lookup_pubchem", lambda q: None)
    monkeypatch.setattr(chemical_lookup, "_lookup_compound_synonyms", lambda q: None)
    monkeypatch.setattr(chemical_lookup, "_lookup_offline_compounds", lambda q: None)
    monkeypatch.setattr(chemical_lookup, "_lookup_chemtools", lambda q: None)
    monkeypatch.setattr(chemical_lookup, "_lookup_surechembl", lambda q: None)
    monkeypatch.setattr(opsin, "opsin_enabled", lambda settings=None: True)
    monkeypatch.setattr(
        opsin, "name_to_structure",
        lambda q, settings=None: {"smiles": "CCCCOCCO", "inchikey": "POAOYUHQDCAZBD-UHFFFAOYSA-N"},
    )
    hit = chemical_lookup.lookup_chemical("2-butoxyethanol")
    assert hit["found"] is True and hit["source"] == "opsin"
    assert hit["smiles"] == "CCCCOCCO" and hit["cas"] == ""
    assert hit["providers_tried"][-1] == "opsin"


def test_lookup_hollow_hit_enriched_gate_on_only(monkeypatch):
    hollow = {
        "query": "2-butoxyethanol", "cas": "111-76-2",
        "iupac_name": "2-butoxyethanol", "zh_name": "", "formula": "C6H14O2",
        "smiles": None, "molar_mass": None, "found": True,
        "source": "local_library",
    }
    monkeypatch.setattr(chemical_lookup, "_lookup_catalog", lambda q: dict(hollow))
    monkeypatch.setattr(opsin, "opsin_enabled", lambda settings=None: True)
    monkeypatch.setattr(
        opsin, "name_to_structure",
        lambda q, settings=None: {"smiles": "CCCCOCCO", "inchikey": "K"},
    )
    hit = chemical_lookup.lookup_chemical("2-butoxyethanol")
    assert hit["source"] == "local_library"  # provenance not blurred
    assert hit["smiles"] == "CCCCOCCO" and hit["smiles_source"] == "opsin"
    assert "opsin" in hit["providers_tried"]

    chemical_lookup._CACHE.clear()
    monkeypatch.setattr(opsin, "opsin_enabled", lambda settings=None: False)
    hit = chemical_lookup.lookup_chemical("2-butoxyethanol")
    assert hit["smiles"] is None and "smiles_source" not in hit
    assert "opsin" not in hit["providers_tried"]


def test_ambiguous_hit_never_enriched(monkeypatch):
    ambiguous = {
        "query": "x", "cas": "", "iupac_name": "", "zh_name": "",
        "formula": "", "smiles": None, "molar_mass": None, "found": False,
        "ambiguous": True, "candidates": [], "source": "local_library",
    }
    monkeypatch.setattr(opsin, "opsin_enabled", lambda settings=None: True)
    monkeypatch.setattr(
        opsin, "name_to_structure",
        lambda q, settings=None: {"smiles": "CCO", "inchikey": "K"},
    )
    out = chemical_lookup._enrich_hollow_hit("ethanol", dict(ambiguous))
    assert out["smiles"] is None and "smiles_source" not in out
