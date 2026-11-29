"""dshchem A4: 24-class functional-group SMARTS catalog (chemtools).

Covers ``FUNCTIONAL_GROUP_SMARTS`` + ``functional_group_counts`` in
``app.services.chemtools``:

- The catalog has exactly the 24 classes of dshchem
  ``chem_engine.py:427-452`` (``FG_SMARTS``), in the same order; every
  SMARTS compiles, except ``aromatic_ring`` which has no SMARTS by design
  (see below).
- Every class is verified against known molecules with exact-dict
  assertions (no spurious classes allowed), including multi-count
  molecules (adipic acid, 2,5-hexanedione, dimethoxyethane, piperazine).
- dshchem's own pitfall is corrected and pinned: ``aromatic_ring`` is a
  *ring* count (benzene 1, naphthalene 2), not dshchem's ``[a]`` aromatic-
  *atom* count (benzene would be 6). A test asserts the ring semantics
  directly; the ``[a]`` behaviour is documented, not asserted.
- Six dshchem patterns were corrected after per-class verification (see the
  table comment in ``chemtools.py``); each correction has a pinning case
  here: formaldehyde (aldehyde), N-methylaniline / N,N-dimethylaniline /
  triphenylamine (aryl amines), methyl + phenyl azide (azide, both
  resonance depictions), anisole / diphenyl ether / thioanisole (aryl
  ethers), methanesulfonamide (not a sulfone) vs dimethyl sulfone (one S,
  one count — the ``$()`` anchor matters).
- Amides are not amines (acetanilide, N,N-dimethylacetamide) and ester
  alkoxy O is not an ether (methyl acetate, aspirin, gamma-butyrolactone);
  thioester S is not a thioether.
- Invalid SMILES / empty input degrade to ``None`` (the ``mol_descriptors``
  contract, not the ``func_groups`` ``[]`` contract); a disabled gateway
  also degrades to ``None``.
"""
from __future__ import annotations

import pytest

from app.config import get_settings
from app.services import chemtools

# dshchem chem_engine.py:427-452 FG_SMARTS keys, in order.
EXPECTED_CLASSES = [
    "ketone",
    "aldehyde",
    "ester",
    "carboxylic_acid",
    "amide",
    "nitrile",
    "alcohol",
    "phenol",
    "primary_amine",
    "secondary_amine",
    "tertiary_amine",
    "aniline",
    "nitro",
    "azide",
    "aryl_halide",
    "alkyl_halide",
    "alkene",
    "alkyne",
    "ether",
    "thioether",
    "sulfonamide",
    "sulfone",
    "boronic_acid",
    "aromatic_ring",
]

# (name, SMILES, exact expected {class: count}); exact equality pins that no
# other class fires spuriously.
CASES = [
    ("acetone", "CC(=O)C", {"ketone": 1}),
    ("acetaldehyde", "CC=O", {"aldehyde": 1}),
    ("formaldehyde", "C=O", {"aldehyde": 1}),
    ("benzaldehyde", "O=Cc1ccccc1", {"aldehyde": 1, "aromatic_ring": 1}),
    ("methyl acetate", "CC(=O)OC", {"ester": 1}),
    ("aspirin", "CC(=O)Oc1ccccc1C(=O)O", {"ester": 1, "carboxylic_acid": 1, "aromatic_ring": 1}),
    ("acetic acid", "CC(=O)O", {"carboxylic_acid": 1}),
    ("acetamide", "CC(=O)N", {"amide": 1}),
    ("acetaminophen", "CC(=O)Nc1ccc(O)cc1", {"amide": 1, "phenol": 1, "aromatic_ring": 1}),
    ("acetonitrile", "CC#N", {"nitrile": 1}),
    ("ethanol", "CCO", {"alcohol": 1}),
    ("methanol", "CO", {"alcohol": 1}),
    ("phenol", "Oc1ccccc1", {"phenol": 1, "aromatic_ring": 1}),
    ("salicylic acid", "O=C(O)c1ccccc1O", {"carboxylic_acid": 1, "phenol": 1, "aromatic_ring": 1}),
    ("methylamine", "CN", {"primary_amine": 1}),
    ("dimethylamine", "CNC", {"secondary_amine": 1}),
    ("trimethylamine", "CN(C)C", {"tertiary_amine": 1}),
    ("N-methylaniline", "CNc1ccccc1", {"secondary_amine": 1, "aromatic_ring": 1}),
    ("N,N-dimethylaniline", "CN(C)c1ccccc1", {"tertiary_amine": 1, "aromatic_ring": 1}),
    ("triphenylamine", "N(c1ccccc1)(c1ccccc1)c1ccccc1", {"tertiary_amine": 1, "aromatic_ring": 3}),
    ("aniline", "Nc1ccccc1", {"aniline": 1, "aromatic_ring": 1}),
    ("nitrobenzene", "O=[N+]([O-])c1ccccc1", {"nitro": 1, "aromatic_ring": 1}),
    ("methyl azide", "CN=[N+]=[N-]", {"azide": 1}),
    ("phenyl azide", "[N-]=[N+]=Nc1ccccc1", {"azide": 1, "aromatic_ring": 1}),
    ("chlorobenzene", "Clc1ccccc1", {"aryl_halide": 1, "aromatic_ring": 1}),
    ("chloroethane", "CCl", {"alkyl_halide": 1}),
    ("ethene", "C=C", {"alkene": 1}),
    ("styrene", "C=Cc1ccccc1", {"alkene": 1, "aromatic_ring": 1}),
    ("propyne", "CC#C", {"alkyne": 1}),
    ("diethyl ether", "CCOCC", {"ether": 1}),
    ("anisole", "COc1ccccc1", {"ether": 1, "aromatic_ring": 1}),
    ("diphenyl ether", "O(c1ccccc1)c1ccccc1", {"ether": 1, "aromatic_ring": 2}),
    ("dimethyl sulfide", "CSC", {"thioether": 1}),
    ("thioanisole", "CSc1ccccc1", {"thioether": 1, "aromatic_ring": 1}),
    ("methanesulfonamide", "CS(=O)(=O)N", {"sulfonamide": 1}),
    ("dimethyl sulfone", "CS(=O)(=O)C", {"sulfone": 1}),
    ("phenylboronic acid", "OB(O)c1ccccc1", {"boronic_acid": 1, "aromatic_ring": 1}),
    ("benzene", "c1ccccc1", {"aromatic_ring": 1}),
    ("naphthalene", "c1ccc2ccccc2c1", {"aromatic_ring": 2}),
    ("toluene", "Cc1ccccc1", {"aromatic_ring": 1}),
    ("cyclohexane", "C1CCCCC1", {}),
    ("adipic acid", "O=C(O)CCCC(=O)O", {"carboxylic_acid": 2}),
    ("2,5-hexanedione", "CC(=O)CCC(=O)C", {"ketone": 2}),
    ("dimethoxyethane", "COCCOC", {"ether": 2}),
    ("tetramethylethylenediamine", "CN(C)CCN(C)C", {"tertiary_amine": 2}),
    ("piperazine", "C1CNCCN1", {"secondary_amine": 2}),
    ("diethyl succinate", "CCOC(=O)CCC(=O)OCC", {"ester": 2}),
    ("ethylene glycol", "OCCO", {"alcohol": 2}),
    ("N,N-dimethylacetamide", "CC(=O)N(C)C", {"amide": 1}),
    ("acetanilide", "CC(=O)Nc1ccccc1", {"amide": 1, "aromatic_ring": 1}),
    ("S-methyl thioacetate", "CC(=O)SC", {}),
    ("gamma-butyrolactone", "O=C1CCCO1", {"ester": 1}),
]


@pytest.fixture(autouse=True)
def _fresh_gateway(monkeypatch):
    monkeypatch.setenv("FORMUNEX_API_AUTH_ENABLED", "false")
    get_settings.cache_clear()
    chemtools.clear_cache()
    yield
    get_settings.cache_clear()
    chemtools.clear_cache()


def test_catalog_has_24_dshchem_classes_in_order():
    assert list(chemtools.FUNCTIONAL_GROUP_SMARTS) == EXPECTED_CLASSES
    assert len(chemtools.FUNCTIONAL_GROUP_SMARTS) == 24


def test_catalog_smarts_all_compile():
    pytest.importorskip("rdkit")
    from rdkit import Chem

    for name, smarts in chemtools.FUNCTIONAL_GROUP_SMARTS.items():
        if name == "aromatic_ring":
            # No SMARTS by design: ring count via CalcNumAromaticRings.
            assert smarts is None
        else:
            assert smarts, name
            assert Chem.MolFromSmarts(smarts) is not None, name


@pytest.mark.parametrize("name,smiles,expected", CASES, ids=[c[0] for c in CASES])
def test_functional_group_counts_per_class(name, smiles, expected):
    assert chemtools.functional_group_counts(smiles) == expected, name


def test_aromatic_ring_is_ring_count_not_atom_count():
    # dshchem's "[a]" counts aromatic atoms: benzene would be 6, naphthalene
    # 10. A4 counts rings instead; this pins the corrected semantics.
    assert chemtools.functional_group_counts("c1ccccc1") == {"aromatic_ring": 1}
    assert chemtools.functional_group_counts("c1ccc2ccccc2c1") == {"aromatic_ring": 2}
    assert chemtools.functional_group_counts("C1CCCCC1") == {}


def test_invalid_smiles_and_empty_input_are_none():
    assert chemtools.functional_group_counts("not-a-smiles!!") is None
    assert chemtools.functional_group_counts("") is None
    assert chemtools.functional_group_counts("   ") is None


def test_gateway_disabled_degrades_to_none(monkeypatch):
    monkeypatch.setenv("FORMUNEX_CHEMTOOLS_ENABLED", "false")
    get_settings.cache_clear()
    assert chemtools.gateway_enabled() is False
    assert chemtools.functional_group_counts("CC(=O)Oc1ccccc1C(=O)O") is None


def test_repeated_call_is_cached_and_stable():
    first = chemtools.functional_group_counts("CC(=O)Oc1ccccc1C(=O)O")
    second = chemtools.functional_group_counts("CC(=O)Oc1ccccc1C(=O)O")
    assert first == second == {"ester": 1, "carboxylic_acid": 1, "aromatic_ring": 1}
