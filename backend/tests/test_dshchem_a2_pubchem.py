"""dshchem A2: PubChem extended property set + algorithm labelling.

Covers ``chemical_lookup._lookup_pubchem`` with a mocked PUG-REST client
(no network): extended fields, XLogP3-vs-Crippen labelling, string→number
normalisation, and the molar_mass downstream check.

Golden fixture: aspirin, CID 2244 (PubChem values per the dshchem report
§3 A2 / §1.8): XLogP3 1.2, TPSA 63.6, HBD 1, HBA 4 (PubChem counting),
rotatable bonds 3, MW "180.16" (string on the wire), Crippen logP 1.31.
"""
from __future__ import annotations

import pytest

from app.services import chemical_lookup as cl
from app.services.chemical_lookup import _lookup_pubchem

ASPIRIN_PROPS = {
    "CID": 2244,
    "MolecularFormula": "C9H8O4",
    "MolecularWeight": "180.16",  # PUG returns this as a STRING
    "IUPACName": "2-acetyloxybenzoic acid",
    # Live PUG-REST wire keys (verified 2026-11-29 against CID 2244):
    # the request property is "XLogP" (value IS the XLogP3 estimate),
    # counts are "HBond*", and canonical SMILES arrives as "ConnectivitySMILES".
    "XLogP": 1.2,
    "TPSA": 63.6,
    "HBondDonorCount": 1,
    "HBondAcceptorCount": 4,
    "RotatableBondCount": 3,
    "ConnectivitySMILES": "CC(=O)OC1=CC=CC=C1C(=O)O",
    "InChIKey": "BSYNRYMUTXBXSQ-UHFFFAOYSA-N",
}
ASPIRIN_XREFS = {
    # Simplified single-RN shape: the live RN list for CID 2244 has
    # 7 entries (6 checksum-valid), which takes the ambiguous branch —
    # see test_pubchem_live_shape_multi_rn_is_ambiguous.
    "InformationList": {
        "Information": [{"CID": 2244, "RN": ["50-78-2"]}]
    }
}


class _Resp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    """Minimal httpx stand-in; counts property calls to prove no extra request."""

    def __init__(self, props: dict, xrefs: dict):
        self._props = props
        self._xrefs = xrefs
        self.property_calls = 0
        self.property_urls: list[str] = []
        self.xrefs_urls: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url: str, **kwargs):
        if "/property/" in url:
            self.property_calls += 1
            self.property_urls.append(url)
            return _Resp(200, {"PropertyTable": {"Properties": [self._props]}})
        if "/xrefs/" in url:
            self.xrefs_urls.append(url)
            return _Resp(200, self._xrefs)
        if "/cids/JSON" in url:
            return _Resp(200, {"IdentifierList": {"CID": [self._props.get("CID", 2244)]}})
        if "/pug_view/" in url:
            return _Resp(200, {"SourceCategories": {"Categories": []}})
        return _Resp(404, {})


def _stub(monkeypatch, props=None, xrefs=None):
    client = _FakeClient(props if props is not None else dict(ASPIRIN_PROPS),
                         xrefs if xrefs is not None else dict(ASPIRIN_XREFS))
    monkeypatch.setattr(cl, "make_client", lambda **kw: client)
    return client


def test_pubchem_extended_properties_aspirin(monkeypatch):
    client = _stub(monkeypatch)
    hit = _lookup_pubchem("aspirin")
    assert hit is not None and hit["found"] is True
    assert hit["source"] == "pubchem"
    assert hit["cas"] == "50-78-2"
    assert hit["formula"] == "C9H8O4"
    # Extended set, with wire types normalised to numbers.
    assert hit["molar_mass"] == 180.16 and isinstance(hit["molar_mass"], float)
    assert hit["xlogp3"] == 1.2 and isinstance(hit["xlogp3"], float)
    assert hit["tpsa"] == 63.6 and isinstance(hit["tpsa"], float)
    assert hit["hbd"] == 1 and isinstance(hit["hbd"], int)
    assert hit["hba"] == 4 and isinstance(hit["hba"], int)
    assert hit["rotatable_bonds"] == 3 and isinstance(hit["rotatable_bonds"], int)
    assert hit["smiles"] == "CC(=O)OC1=CC=CC=C1C(=O)O"
    assert hit["canonical_smiles"] == "CC(=O)OC1=CC=CC=C1C(=O)O"
    assert hit["inchikey"] == "BSYNRYMUTXBXSQ-UHFFFAOYSA-N"
    # Same single HTTP call fetches all fields — no extra request.
    assert client.property_calls == 1
    url = client.property_urls[0]
    for name in ("XLogP", "TPSA", "HBondDonorCount",
                 "HBondAcceptorCount", "RotatableBondCount",
                 "CanonicalSMILES", "InChIKey"):
        assert name in url


def test_pubchem_xlogp3_labelled_distinct_from_crippen_logp(monkeypatch):
    _stub(monkeypatch)
    hit = _lookup_pubchem("aspirin")
    assert hit is not None
    # Algorithm label travels with the value; no bare "logp" key to confuse.
    assert hit["xlogp3_algorithm"] == "PubChem XLogP3"
    assert "logp" not in hit
    from app.services.chemtools import mol_descriptors

    desc = mol_descriptors("CC(=O)Oc1ccccc1C(=O)O")
    if desc is None:
        pytest.skip("RDKit gateway unavailable in this environment")
    crippen = desc["logp"]
    assert crippen == pytest.approx(1.31, abs=0.05)
    assert hit["xlogp3"] == pytest.approx(1.2)
    assert crippen != hit["xlogp3"]  # different algorithms, different numbers


def test_pubchem_string_values_normalised(monkeypatch):
    props = dict(ASPIRIN_PROPS)
    props["MolecularWeight"] = " 180.16 "  # whitespace-padded string
    props["XLogP"] = "1.2"  # string form of a float
    props["TPSA"] = "63.6"
    props["HBondDonorCount"] = "1"  # string form of a count
    props["RotatableBondCount"] = "3"
    _stub(monkeypatch, props=props)
    hit = _lookup_pubchem("aspirin")
    assert hit is not None
    assert hit["molar_mass"] == 180.16 and isinstance(hit["molar_mass"], float)
    assert hit["xlogp3"] == 1.2 and isinstance(hit["xlogp3"], float)
    assert hit["tpsa"] == 63.6 and isinstance(hit["tpsa"], float)
    assert hit["hbd"] == 1 and isinstance(hit["hbd"], int)
    assert hit["rotatable_bonds"] == 3 and isinstance(hit["rotatable_bonds"], int)


def test_pubchem_unparseable_values_degrade_to_none(monkeypatch):
    props = dict(ASPIRIN_PROPS)
    props["MolecularWeight"] = "n/a"
    props["XLogP"] = None
    props["TPSA"] = ""
    props["HBondAcceptorCount"] = "unknown"
    _stub(monkeypatch, props=props)
    hit = _lookup_pubchem("aspirin")
    assert hit is not None and hit["found"] is True
    assert hit["molar_mass"] is None
    assert hit["xlogp3"] is None
    assert hit["tpsa"] is None
    assert hit["hba"] is None


def test_pubchem_missing_new_fields_degrade_to_none(monkeypatch):
    # Old-shape row: only the pre-A2 triple present.
    props = {"CID": 123, "IUPACName": "X", "MolecularFormula": "H2O"}
    xrefs = {"InformationList": {"Information": [{"CID": 123, "RN": ["7732-18-5"]}]}}
    _stub(monkeypatch, props=props, xrefs=xrefs)
    hit = _lookup_pubchem("X")
    assert hit is not None and hit["found"] is True
    assert hit["molar_mass"] is None
    assert hit["xlogp3"] is None
    assert hit["tpsa"] is None and hit["hbd"] is None and hit["hba"] is None
    assert hit["rotatable_bonds"] is None
    assert hit["smiles"] is None and hit["inchikey"] is None


def test_pubchem_ambiguous_hit_also_normalised(monkeypatch):
    xrefs = {"InformationList": {"Information": [
        {"CID": 2244, "RN": ["50-78-2", "7440-43-9"]},
    ]}}
    _stub(monkeypatch, xrefs=xrefs)
    hit = _lookup_pubchem("aspirin")
    assert hit is not None
    assert hit["found"] is False and hit.get("ambiguous") is True
    assert hit["molar_mass"] == 180.16 and isinstance(hit["molar_mass"], float)
    assert hit["xlogp3"] == 1.2
    assert hit["hba"] == 4


def test_lookup_chemical_pubchem_hit_molar_mass_is_float(monkeypatch):
    _stub(monkeypatch)
    monkeypatch.setattr(cl, "_lookup_catalog", lambda q: None)
    monkeypatch.setattr(cl, "_lookup_local_library", lambda q: None)
    cl._CACHE.clear()
    hit = cl.lookup_chemical("aspirin")
    assert hit["source"] == "pubchem"
    assert hit["molar_mass"] == 180.16 and isinstance(hit["molar_mass"], float)
    assert hit["xlogp3"] == 1.2
    assert hit["xlogp3_algorithm"] == "PubChem XLogP3"


def test_molar_mass_downstream_gate_normalises_string(monkeypatch):
    # 附带核查结论: formulation_gate._apply_lookup_hit 早已把字符串
    # molar_mass 归一为 float (2026-09-05 recommend 503 的修法), 该路径
    # 本来就是安全的; A2 在源头 (_lookup_pubchem) 修掉字符串泄漏, 使
    # 直接返回 hit 的 /api/chemical/lookup 与 chemical_profile 也不再泄漏.
    from app.domain.formulation_gate import _apply_lookup_hit

    updates: dict = {}
    _apply_lookup_hit(
        updates,
        {"molar_mass": "180.16"},
        need_cas=False, need_zh=False, need_smiles=False,
        need_formula=False, need_mm=True,
    )
    assert updates["molar_mass"] == 180.16
    assert isinstance(updates["molar_mass"], float)


def test_pubchem_cas_uses_rn_xref_type(monkeypatch):
    # Follow-up fix: the old /xrefs/RegistryNumber/JSON type is deprecated
    # and returns 400 live ("Invalid xrefs type"); the CAS must come from
    # the RN list, or the PubChem tier's CAS stays empty.
    client = _stub(monkeypatch)
    hit = _lookup_pubchem("aspirin")
    assert hit is not None and hit["found"] is True
    assert hit["cas"] == "50-78-2"
    assert len(client.xrefs_urls) == 1
    assert client.xrefs_urls[0].endswith("/xrefs/RN/JSON")
    assert "RegistryNumber" not in client.xrefs_urls[0]


def test_pubchem_live_shape_multi_rn_is_ambiguous(monkeypatch):
    # Live shape for CID 2244 (verified 2026-11-29): the RN list carries
    # every registry number, not a single primary CAS. Six of the seven
    # entries pass the checksum, so the pre-existing ambiguous branch
    # applies — no CAS is guessed (a wrong CAS is worse than a missing
    # one). Picking the primary RN among several valid ones is a separate
    # decision, not part of this URL fix.
    xrefs = {"InformationList": {"Information": [
        {"CID": 2244, "RN": [
            "11126-35-5", "156865-15-5", "200-064-1", "50-78-2",
            "921943-73-9", "98201-60-6", "99512-66-0",
        ]},
    ]}}
    _stub(monkeypatch, xrefs=xrefs)
    hit = _lookup_pubchem("aspirin")
    assert hit is not None
    assert hit["found"] is False and hit.get("ambiguous") is True
    assert hit["candidates"] == [
        "11126-35-5", "156865-15-5", "50-78-2",
        "921943-73-9", "98201-60-6", "99512-66-0",
    ]
    # Extended fields still travel with the ambiguous hit.
    assert hit["molar_mass"] == 180.16 and isinstance(hit["molar_mass"], float)
