"""B1: generic output-schema gate for chat chem tools (dshchem borrow).

Provenance: dshchem ``test/integration.mjs`` runs, for *every* registered
tool, ``validateJsonSchemaValue(tool.output.schema, out, "value")`` and fails
on any violation. Its first run caught H4 (``chem_papers`` success path
returning ``error: null``) — the class of bug hand-written assertions miss.

Root-cause survey (this repo, 2026-11-29): FormuNex declares **no** output
schema for these tools anywhere. ``openai_tool_schemas()`` in
``app/services/chat_chem_tools.py`` declares only the *input* ``parameters``
schema; ``execute_tool`` returns ad-hoc ``_ok(**payload)`` / ``_fail(hint)``
dicts whose payload keys differ per tool. There is also no ``jsonschema``
library in the dependencies (and B1 allows zero new deps), so the gate ships
a small stdlib-only JSON Schema validator (``_validate``) covering the
subset these contracts use: ``type`` (incl. type lists), ``enum``,
``required``, ``properties``, ``additionalProperties``, ``items``, ``anyOf``.

The output contracts themselves are therefore declared **here, in the test**,
derived from the product code (``_dispatch`` in ``chat_chem_tools.py`` plus
each callee's documented return shape) and verified against real offline
runs (see ``test_real_degraded_paths_validate``). A violation therefore means
either the product drifted from its contract (fix the product, never widen
the schema — B1 rule) or this file's transcription is wrong (stop and
re-derive it from the code; do not silently loosen the schema).

Nullable fields are declared explicitly, never smuggled: a field is
``["<type>", "null"]`` only where the code can actually produce ``None``
(``patent_check``/``explosive_check`` return ``bool | None``;
``safety_flags`` inherits both; ``surechembl_similar`` reads ``meta`` via
``.get()``; ``surechembl_search`` slim rows keep ``None`` title/identifier/
url; ``validate_smiles`` returns ``moljson=None`` when invalid). Anything
else returning ``None`` is a violation — that is the H4 lesson.

Scope: every tool in the ``openai_tool_schemas`` registry (16 tools, plus
``recognize_structure`` when image refs are allowlisted = 17), executed
through the real ``execute_tool``. Local RDKit tools run unpatched; network
backends (PubChem / SureChEMBL / OCSR) are stubbed with realistic fixed
payloads of exactly the types the real functions return, so the gate is
deterministic offline. MCP tools (``mcp_chat_tools``) are out of scope:
they dispatch to external servers whose outputs are server-defined.

Only test code is changed by this file; no product code, no new dependency.
"""
from __future__ import annotations

from typing import Any

from app.config import Settings
from app.services import chat_chem_tools as cct

ASPIRIN = "CC(=O)Oc1ccccc1C(=O)O"

# ── minimal stdlib JSON Schema validator ──────────────────────────────────
# Subset: type (str or list), enum, required, properties, additionalProperties
# (bool), items, anyOf. Returns a list of violation strings (empty = valid).


def _type_ok(schema_type: str, value: Any) -> bool:
    if schema_type == "string":
        return isinstance(value, str)
    if schema_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if schema_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if schema_type == "boolean":
        return isinstance(value, bool)
    if schema_type == "object":
        return isinstance(value, dict)
    if schema_type == "array":
        return isinstance(value, list)
    if schema_type == "null":
        return value is None
    raise AssertionError(f"unsupported schema type: {schema_type!r}")


def _enum_ok(members: list[Any], value: Any) -> bool:
    for member in members:
        if isinstance(member, bool) or isinstance(value, bool):
            if value is member:
                return True
        elif value == member:
            return True
    return False


def _validate(schema: dict[str, Any], value: Any, path: str = "$") -> list[str]:
    violations: list[str] = []
    if "anyOf" in schema:
        branch_errors: list[str] = []
        for branch in schema["anyOf"]:
            errors = _validate(branch, value, path)
            if not errors:
                return []
            branch_errors.extend(errors)
        return [f"{path}: matches no anyOf branch ({'; '.join(branch_errors)})"]
    if "type" in schema:
        types = schema["type"]
        types = [types] if isinstance(types, str) else types
        if not any(_type_ok(t, value) for t in types):
            return [f"{path}: expected type {types}, got {type(value).__name__} ({value!r})"]
    if "enum" in schema and not _enum_ok(schema["enum"], value):
        violations.append(f"{path}: {value!r} not in enum {schema['enum']}")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                violations.append(f"{path}: missing required key {key!r}")
        props = schema.get("properties", {})
        for key, subschema in props.items():
            if key in value:
                violations.extend(_validate(subschema, value[key], f"{path}.{key}"))
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in props:
                    violations.append(f"{path}: unexpected key {key!r}")
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            violations.extend(_validate(schema["items"], item, f"{path}[{index}]"))
    return violations


# ── declared output contracts ─────────────────────────────────────────────
# Every tool returns either the success envelope {"ok": True, <payload>} or
# the failure envelope {"ok": False, "hint": <str>} — exactly what _ok/_fail
# build. additionalProperties=False wherever _dispatch fully determines the
# key set; open (absent) only where a provider-shaped payload varies, noted
# inline.

_FAILURE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"ok": {"enum": [False]}, "hint": {"type": "string"}},
    "required": ["ok", "hint"],
    "additionalProperties": False,
}


def _ok_schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"ok": {"enum": [True]}, **properties},
        "required": ["ok", *required],
        "additionalProperties": False,
    }


def _tool_schema(success: dict[str, Any]) -> dict[str, Any]:
    return {"anyOf": [success, _FAILURE_SCHEMA]}


_SAFETY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "controlled": {"type": ["boolean", "null"]},
        "explosive": {"type": ["boolean", "null"]},
    },
    "required": ["controlled", "explosive"],
    "additionalProperties": False,
}

_SA_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "sa_score": {"type": ["number", "null"]},
        "tier": {"type": "string"},
        "note": {"type": "string"},
    },
    "required": ["sa_score", "tier", "note"],
    "additionalProperties": False,
}

_SURECHEMBL_META_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "enabled": {"type": "boolean"},
        "queried": {"type": "boolean"},
        "count": {"type": "integer"},
        "skipped_reason": {"type": ["string", "null"]},
        "provider": {"type": "string"},
        "search_hash": {"type": ["string", "null"]},
    },
    "required": ["enabled", "queried", "count", "skipped_reason", "provider", "search_hash"],
    "additionalProperties": False,
}

# _normalize_structure_hit keys (minus internal "_noise", popped by the
# fetcher) + optional "func_group_warning". additionalProperties stays open
# for that conditional key.
_SIMILAR_ROW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "chemical_id": {"type": ["string", "null"]},
        "smiles": {"type": ["string", "null"]},
        "inchi_key": {"type": ["string", "null"]},
        "formula": {"type": ["string", "null"]},
        "molar_mass": {"type": ["number", "null"]},
        "similarity": {"type": "number"},
        "global_frequency": {"type": ["integer", "null"]},
        "source": {"type": "string"},
        "in_catalog": {"type": "boolean"},
        "catalog_name": {"type": ["string", "null"]},
        "patents": {"type": "array"},
        "note": {"type": "string"},
    },
    "required": [
        "name",
        "chemical_id",
        "smiles",
        "inchi_key",
        "formula",
        "molar_mass",
        "similarity",
        "global_frequency",
        "source",
        "in_catalog",
        "catalog_name",
        "patents",
        "note",
    ],
}

TOOL_OUTPUT_SCHEMAS: dict[str, dict[str, Any]] = {
    # chemtools.name_to_smiles -> str | None (None becomes _fail).
    "name_to_smiles": _tool_schema(_ok_schema({"smiles": {"type": "string"}}, ["smiles"])),
    "name_to_cas": _tool_schema(_ok_schema({"cas": {"type": "string"}}, ["cas"])),
    # chemtools.func_groups -> list[str] (always; [] when unparseable).
    "func_groups": _tool_schema(
        _ok_schema({"func_groups": {"type": "array", "items": {"type": "string"}}}, ["func_groups"])
    ),
    # chemtools.mol_descriptors -> {mol_wt, logp, tpsa, hbd, hba, arom_rings},
    # all floats (hbd/hba/arom_rings are float(...) in the implementation).
    "mol_descriptors": _tool_schema(
        _ok_schema(
            {
                "properties": {
                    "type": "object",
                    "properties": {
                        "mol_wt": {"type": "number"},
                        "logp": {"type": "number"},
                        "tpsa": {"type": "number"},
                        "hbd": {"type": "number"},
                        "hba": {"type": "number"},
                        "arom_rings": {"type": "number"},
                    },
                    "required": ["mol_wt", "logp", "tpsa", "hbd", "hba", "arom_rings"],
                    "additionalProperties": False,
                }
            },
            ["properties"],
        )
    ),
    # chemtools.mol_similarity -> float | None.
    "mol_similarity": _tool_schema(_ok_schema({"similarity": {"type": "number"}}, ["similarity"])),
    # chemtools.synthetic_accessibility is spread into the envelope:
    # {"sa_score": float|None, "tier": str, "note": str}.
    "synthetic_accessibility": _tool_schema(
        _ok_schema(
            {
                "sa_score": {"type": ["number", "null"]},
                "tier": {"type": "string"},
                "note": {"type": "string"},
            },
            ["sa_score", "tier", "note"],
        )
    ),
    # chemtools.patent_check / explosive_check -> bool | None: None (unknown
    # backend) is a *declared* null on the success path, not a failure.
    "patent_check": _tool_schema(
        _ok_schema({"patented": {"type": ["boolean", "null"]}}, ["patented"])
    ),
    "explosive_check": _tool_schema(
        _ok_schema({"explosive": {"type": ["boolean", "null"]}}, ["explosive"])
    ),
    "safety_flags": _tool_schema(_ok_schema({"safety": _SAFETY_SCHEMA}, ["safety"])),
    # chemical_profile: only the five keys the function itself sets are
    # pinned; the lookup base varies by resolver (catalog / local library /
    # PubChem / SureChEMBL each contribute different keys), so the profile
    # object stays open — pinning provider keys here would over-fit.
    "chemical_profile": _tool_schema(
        _ok_schema(
            {
                "profile": {
                    "type": "object",
                    "properties": {
                        "func_groups": {"type": "array", "items": {"type": "string"}},
                        "patented": {"type": ["boolean", "null"]},
                        "safety": _SAFETY_SCHEMA,
                        "synthetic_accessibility": _SA_SCHEMA,
                        "chemtools": {
                            "type": "object",
                            "properties": {"enabled": {"type": "boolean"}},
                            "required": ["enabled"],
                            "additionalProperties": False,
                        },
                    },
                    "required": [
                        "func_groups",
                        "patented",
                        "safety",
                        "synthetic_accessibility",
                        "chemtools",
                    ],
                }
            },
            ["profile"],
        )
    ),
    # moljson.validate_smiles -> {valid, smiles, moljson|None, roundtrip_ok,
    # atom_count, ring_count}, spread into the envelope.
    "validate_smiles": _tool_schema(
        _ok_schema(
            {
                "valid": {"type": "boolean"},
                "smiles": {"type": "string"},
                "moljson": {"type": ["object", "null"]},
                "roundtrip_ok": {"type": "boolean"},
                "atom_count": {"type": "integer"},
                "ring_count": {"type": "integer"},
            },
            ["valid", "smiles", "moljson", "roundtrip_ok", "atom_count", "ring_count"],
        )
    ),
    # structure_search.substructure_hits -> [{"name", "role", "smiles"}].
    "substructure_search": _tool_schema(
        _ok_schema(
            {
                "hits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "role": {"type": "string"},
                            "smiles": {"type": "string"},
                        },
                        "required": ["name", "role", "smiles"],
                        "additionalProperties": False,
                    },
                }
            },
            ["hits"],
        )
    ),
    # structure_search.scaffold_substitutes -> [{"name", "role", "smiles",
    # "scaffold"}].
    "scaffold_substitutes": _tool_schema(
        _ok_schema(
            {
                "hits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "role": {"type": "string"},
                            "smiles": {"type": "string"},
                            "scaffold": {"type": "string"},
                        },
                        "required": ["name", "role", "smiles", "scaffold"],
                        "additionalProperties": False,
                    },
                }
            },
            ["hits"],
        )
    ),
    # surechembl_lookup.lookup_surechembl -> chemical_lookup-shaped dict.
    "surechembl_lookup": _tool_schema(
        _ok_schema(
            {
                "result": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "cas": {"type": "string"},
                        "iupac_name": {"type": "string"},
                        "zh_name": {"type": "string"},
                        "formula": {"type": "string"},
                        "smiles": {"type": ["string", "null"]},
                        "molar_mass": {"type": ["number", "null"]},
                        "found": {"type": "boolean"},
                        "source": {"type": "string"},
                        "providers_tried": {"type": "array", "items": {"type": "string"}},
                        "surechembl": {
                            "type": "object",
                            "properties": {
                                "chemical_id": {"type": ["string", "null"]},
                                "global_frequency": {"type": ["integer", "null"]},
                                "inchi_key": {"type": ["string", "null"]},
                                "source_url": {"type": ["string", "null"]},
                                "alternates": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "chemical_id": {"type": ["string", "null"]},
                                            "name": {"type": "string"},
                                            "smiles": {"type": ["string", "null"]},
                                            "global_frequency": {"type": ["integer", "null"]},
                                        },
                                        "required": [
                                            "chemical_id",
                                            "name",
                                            "smiles",
                                            "global_frequency",
                                        ],
                                        "additionalProperties": False,
                                    },
                                },
                            },
                            "required": [
                                "chemical_id",
                                "global_frequency",
                                "inchi_key",
                                "source_url",
                                "alternates",
                            ],
                            "additionalProperties": False,
                        },
                    },
                    "required": [
                        "query",
                        "cas",
                        "iupac_name",
                        "zh_name",
                        "formula",
                        "smiles",
                        "molar_mass",
                        "found",
                        "source",
                        "providers_tried",
                        "surechembl",
                    ],
                    "additionalProperties": False,
                }
            },
            ["result"],
        )
    ),
    # surechembl_similar: alternatives rows + meta (meta is read via .get(),
    # so a missing key surfaces as a declared null).
    "surechembl_similar": _tool_schema(
        _ok_schema(
            {
                "alternatives": {"type": "array", "items": _SIMILAR_ROW_SCHEMA},
                "meta": {"anyOf": [{"type": "null"}, _SURECHEMBL_META_SCHEMA]},
            },
            ["alternatives", "meta"],
        )
    ),
    # surechembl_search: slim rows built by _dispatch; every field may be
    # None when the evidence carries no value for it.
    "surechembl_search": _tool_schema(
        _ok_schema(
            {
                "results": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": ["string", "null"]},
                            "identifier": {"type": ["string", "null"]},
                            "url": {"type": ["string", "null"]},
                        },
                        "required": ["title", "identifier", "url"],
                        "additionalProperties": False,
                    },
                }
            },
            ["results"],
        )
    ),
    # recognize_structure: _ok(smiles, image_sha, hits, warnings). hits are
    # the recognize_structure_image rows [{"name", "role", "smiles",
    # "similarity"}].
    "recognize_structure": _tool_schema(
        _ok_schema(
            {
                "smiles": {"type": "string"},
                "image_sha": {"type": "string"},
                "hits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "role": {"type": "string"},
                            "smiles": {"type": "string"},
                            "similarity": {"type": "number"},
                        },
                        "required": ["name", "role", "smiles", "similarity"],
                        "additionalProperties": False,
                    },
                },
                "warnings": {"type": "array", "items": {"type": "string"}},
            },
            ["smiles", "image_sha", "hits", "warnings"],
        )
    ),
}

# One representative success-case input per tool (aspirin theme). The gate
# executes every registered tool with its case — adding a tool to the
# registry without adding a schema + case here fails the completeness test.
TOOL_CASES: dict[str, dict[str, Any]] = {
    "name_to_smiles": {"name": "aspirin"},
    "name_to_cas": {"name": "aspirin"},
    "func_groups": {"smiles": ASPIRIN},
    "mol_descriptors": {"smiles": "CCO"},
    "mol_similarity": {"smiles_a": "CCO", "smiles_b": "CC(=O)O"},
    "synthetic_accessibility": {"smiles": "CCO"},
    "patent_check": {"smiles": "CCO"},
    "explosive_check": {"cas": "50-78-2"},
    "safety_flags": {"smiles": "CCO", "cas": "50-78-2"},
    "chemical_profile": {"q": "aspirin"},
    "validate_smiles": {"smiles": "CCO"},
    "substructure_search": {"smarts": "c1ccccc1", "top_k": 5},
    "scaffold_substitutes": {"smiles": "CCO", "top_k": 5},
    "surechembl_lookup": {"q": "aspirin"},
    "surechembl_similar": {"smiles": ASPIRIN, "top_k": 5},
    "surechembl_search": {"query": "aspirin", "limit": 3},
    "recognize_structure": {"image_ref": "deadbeef"},
}


def _ctx(*, with_refs: bool) -> cct.ChatToolContext:
    settings = Settings(ocsr_enabled=True)
    return cct.build_tool_context(
        structure={"image_sha": "deadbeef"} if with_refs else None,
        attachment_source_ids=[],
        settings=settings,
    )


def _registered_names(*, with_refs: bool) -> list[str]:
    return [t["function"]["name"] for t in cct.openai_tool_schemas(_ctx(with_refs=with_refs))]


def _install_network_stubs(monkeypatch) -> None:
    """Stub network-backed backends with realistic fixed payloads.

    Every stub returns exactly the types the real function returns, so the
    gate still validates the real envelope + payload contract — only the
    network is removed. Local RDKit tools run unpatched.
    """
    monkeypatch.setattr(
        "app.services.chemtools.name_to_smiles", lambda name: ASPIRIN
    )
    monkeypatch.setattr("app.services.chemtools.name_to_cas", lambda name: "50-78-2")
    monkeypatch.setattr(
        "app.services.chemtools.chemical_profile",
        lambda q: {
            "query": q,
            "cas": "50-78-2",
            "iupac_name": "2-acetyloxybenzoic acid",
            "zh_name": "阿司匹林",
            "formula": "C9H8O4",
            "smiles": ASPIRIN,
            "molar_mass": 180.16,
            "found": True,
            "source": "pubchem",
            "providers_tried": ["catalog", "pubchem"],
            "suppliers": [],
            "func_groups": ["ester", "carboxylic acid", "aromatic ring"],
            "patented": False,
            "safety": {"controlled": None, "explosive": False},
            "synthetic_accessibility": {
                "sa_score": 1.98,
                "tier": "easy",
                "note": "1–10，越低越易合成（RDKit SA score）",
            },
            "chemtools": {"enabled": True},
        },
    )
    monkeypatch.setattr(
        "app.services.surechembl_lookup.lookup_surechembl",
        lambda q: {
            "query": q,
            "cas": "",
            "iupac_name": "Aspirin",
            "zh_name": "",
            "formula": "C9H8O4",
            "smiles": ASPIRIN,
            "molar_mass": 180.16,
            "found": True,
            "source": "surechembl",
            "providers_tried": ["surechembl"],
            "surechembl": {
                "chemical_id": "SCHEMBL123",
                "global_frequency": 123,
                "inchi_key": "BSYNRYMUTXBXSQ-UHFFFAOYSA-N",
                "source_url": "https://www.surechembl.org/chemical/SCHEMBL123",
                "alternates": [
                    {
                        "chemical_id": "SCHEMBL456",
                        "name": "Salicylic acid",
                        "smiles": "O=C(O)c1ccccc1O",
                        "global_frequency": 98,
                    }
                ],
            },
        },
    )
    monkeypatch.setattr(
        "app.services.surechembl_alternatives.fetch_surechembl_alternatives",
        lambda **kwargs: {
            "surechembl": [
                {
                    "name": "Salicylic acid",
                    "chemical_id": "SCHEMBL456",
                    "smiles": "O=C(O)c1ccccc1O",
                    "inchi_key": "YGSDEFSMJLZEOE-UHFFFAOYSA-N",
                    "formula": "C7H6O3",
                    "molar_mass": 138.12,
                    "similarity": 0.87,
                    "global_frequency": 98,
                    "source": "surechembl",
                    "in_catalog": False,
                    "catalog_name": None,
                    "patents": [],
                    "note": "专利化学相似物；未做配方 Δ",
                }
            ],
            "surechembl_meta": {
                "enabled": True,
                "queried": True,
                "count": 1,
                "skipped_reason": None,
                "provider": "surechembl_api",
                "search_hash": "abc123",
            },
        },
    )
    monkeypatch.setattr(
        "app.services.literature.search_surechembl_content",
        lambda query, limit=5: [
            {
                "title": "Aspirin polymorph",
                "identifier": "WO2024000001",
                "url": "https://patents.example/WO2024000001",
            },
            {"title": "Untitled", "identifier": None, "url": None},
        ][:limit],
    )
    # Exercise the hit-item shapes (the real library is empty in this env,
    # so unpatched calls only ever return [] — see
    # test_real_degraded_paths_validate).
    monkeypatch.setattr(
        "app.services.structure_search.substructure_hits",
        lambda smarts, top_k=10: [{"name": "Phenol", "role": "resin", "smiles": "Oc1ccccc1"}],
    )
    monkeypatch.setattr(
        "app.services.structure_search.scaffold_substitutes",
        lambda smiles, top_k=10: [
            {"name": "Phenol", "role": "resin", "smiles": "Oc1ccccc1", "scaffold": "c1ccccc1"}
        ],
    )
    monkeypatch.setattr(cct, "_load_image_bytes_for_ref", lambda ref, ctx: b"fake-png")
    monkeypatch.setattr(
        "app.services.structure_recognize.recognize_structure_image",
        lambda content, **kwargs: {
            "recognized": True,
            "smiles": "CCO",
            "image_sha": "deadbeef",
            "hits": [{"name": "Ethanol", "role": "solvent", "smiles": "CCO", "similarity": 0.95}],
            "warnings": [],
        },
    )


# ── the gate ────────────────────────────────────────────────────────────────


def test_tool_output_schema_registry_is_complete():
    """Every registered tool has a declared output schema and a case.

    A tool added to openai_tool_schemas() without a gate entry fails here
    instead of silently escaping the gate — the mechanical part of B1.
    """
    registered = set(_registered_names(with_refs=True))
    assert registered == set(TOOL_OUTPUT_SCHEMAS), (
        "registry/schema mismatch: "
        f"registered-without-schema={sorted(registered - set(TOOL_OUTPUT_SCHEMAS))}, "
        f"schema-without-registration={sorted(set(TOOL_OUTPUT_SCHEMAS) - registered)}"
    )
    assert set(TOOL_CASES) == registered, (
        f"cases missing for {sorted(registered - set(TOOL_CASES))}"
    )
    assert set(_registered_names(with_refs=False)) == registered - {"recognize_structure"}


def test_every_tool_output_validates_against_its_schema(monkeypatch):
    """B1 gate: execute every tool, validate its return against its schema.

    Mirrors dshchem integration.mjs: ``validateJsonSchemaValue(
    tool.output.schema, out, "value")`` per tool; any violation fails.
    """
    _install_network_stubs(monkeypatch)
    ctx = _ctx(with_refs=True)
    failures: list[str] = []
    for name in _registered_names(with_refs=True):
        out = cct.execute_tool(name, dict(TOOL_CASES[name]), ctx)
        assert isinstance(out, dict), f"{name}: execute_tool must return a dict, got {out!r}"
        assert isinstance(out.get("ok"), bool), f"{name}: 'ok' must be a bool, got {out!r}"
        violations = _validate(TOOL_OUTPUT_SCHEMAS[name], out)
        if violations:
            failures.append(f"{name}: {out!r} violates its schema: {'; '.join(violations)}")
        # The success path must actually have been exercised: a stub that
        # silently degrades everything to _fail would pass the schema but
        # prove nothing about the success contract.
        assert out["ok"] is True, f"{name}: expected success path, got {out!r}"
    assert not failures, "\n".join(failures)


def test_failure_envelope_validates(monkeypatch):
    """The _fail envelope itself conforms — and the validator fires on bad ones."""
    ctx = _ctx(with_refs=True)
    # Unknown tool → _fail.
    out = cct.execute_tool("no_such_tool", {}, ctx)
    assert _validate(_FAILURE_SCHEMA, out) == []
    # Backend returns None → _fail (name resolution).
    monkeypatch.setattr("app.services.chemtools.name_to_smiles", lambda name: None)
    out = cct.execute_tool("name_to_smiles", {"name": "zzz-no-such-name"}, ctx)
    assert _validate(_FAILURE_SCHEMA, out) == []
    assert _validate(TOOL_OUTPUT_SCHEMAS["name_to_smiles"], out) == []
    # Real failure: invalid SMILES through the real RDKit path.
    out = cct.execute_tool("mol_descriptors", {"smiles": "not-a-molecule"}, ctx)
    assert out["ok"] is False
    assert _validate(_FAILURE_SCHEMA, out) == []
    # The gate must fire: a failure missing its hint is a violation.
    assert _validate(_FAILURE_SCHEMA, {"ok": False}) != []
    assert _validate(_FAILURE_SCHEMA, {"ok": False, "hint": 42}) != []


def test_validator_catches_known_violation_classes():
    """Self-test: the gate is not vacuous — known-bad values must fail.

    Classes mirror dshchem's H3/H4 lessons and this repo's own history
    (string molar mass, stray null on the success path).
    """
    schema = TOOL_OUTPUT_SCHEMAS["surechembl_lookup"]
    good = {
        "ok": True,
        "result": {
            "query": "aspirin",
            "cas": "",
            "iupac_name": "Aspirin",
            "zh_name": "",
            "formula": "C9H8O4",
            "smiles": ASPIRIN,
            "molar_mass": 180.16,
            "found": True,
            "source": "surechembl",
            "providers_tried": ["surechembl"],
            "surechembl": {
                "chemical_id": "SCHEMBL123",
                "global_frequency": 123,
                "inchi_key": "K",
                "source_url": None,
                "alternates": [],
            },
        },
    }
    assert _validate(schema, good) == []
    # String where a number is required (PubChem molar-mass-as-string class).
    bad = {"ok": True, "result": {**good["result"], "molar_mass": "180.16"}}
    assert _validate(schema, bad) != []
    # Bool is not an integer (global_frequency).
    bad = {
        "ok": True,
        "result": {
            **good["result"],
            "surechembl": {**good["result"]["surechembl"], "global_frequency": True},
        },
    }
    assert _validate(schema, bad) != []
    # Missing required key.
    bad = {"ok": True, "result": {k: v for k, v in good["result"].items() if k != "smiles"}}
    assert _validate(schema, bad) != []
    # dshchem H4 analogue: stray `error: null` smuggled onto a success path.
    bad = {"ok": True, "smiles": ASPIRIN, "error": None}
    assert _validate(TOOL_OUTPUT_SCHEMAS["name_to_smiles"], bad) != []
    # Null where a string is required (undeclared null).
    bad = {"ok": True, "smiles": None}
    assert _validate(TOOL_OUTPUT_SCHEMAS["name_to_smiles"], bad) != []
    # Declared nulls pass: patented/explosive genuinely return None.
    assert _validate(TOOL_OUTPUT_SCHEMAS["patent_check"], {"ok": True, "patented": None}) == []
    assert _validate(TOOL_OUTPUT_SCHEMAS["safety_flags"], {"ok": True, "safety": {"controlled": None, "explosive": None}}) == []
    # 'ok' must be a real bool, not 1.
    assert _validate(TOOL_OUTPUT_SCHEMAS["name_to_smiles"], {"ok": 1, "smiles": "CCO"}) != []


def test_surechembl_similar_allows_declared_null_meta(monkeypatch):
    """meta=None is the declared contract when the payload carries no meta."""
    monkeypatch.setattr(
        "app.services.surechembl_alternatives.fetch_surechembl_alternatives",
        lambda **kwargs: {"surechembl": []},
    )
    out = cct.execute_tool("surechembl_similar", {"smiles": ASPIRIN, "top_k": 5}, _ctx(with_refs=True))
    assert out == {"ok": True, "alternatives": [], "meta": None}
    assert _validate(TOOL_OUTPUT_SCHEMAS["surechembl_similar"], out) == []


def test_real_degraded_paths_validate():
    """Unpatched real calls — including offline-degraded ones — validate.

    Guards against a gate that only passes on stubs: the local RDKit paths
    run for real, and the network-degraded paths (PubChem unreachable in
    this sandbox) must still conform to the failure envelope.
    """
    ctx = _ctx(with_refs=True)
    cases = {
        "func_groups": {"smiles": ASPIRIN},
        "mol_descriptors": {"smiles": "CCO"},
        "mol_similarity": {"smiles_a": "CCO", "smiles_b": "CCO"},
        "synthetic_accessibility": {"smiles": "CCO"},
        "patent_check": {"smiles": "CCO"},
        "explosive_check": {"cas": "50-78-2"},
        "safety_flags": {"smiles": "CCO", "cas": "50-78-2"},
        "validate_smiles": {"smiles": "CCO"},
        "substructure_search": {"smarts": "c1ccccc1", "top_k": 5},
        "scaffold_substitutes": {"smiles": "CCO", "top_k": 5},
        "chemical_profile": {"q": "aspirin"},
        "name_to_smiles": {"name": "aspirin"},
    }
    failures: list[str] = []
    for name, args in cases.items():
        out = cct.execute_tool(name, args, ctx)
        violations = _validate(TOOL_OUTPUT_SCHEMAS[name], out)
        if violations:
            failures.append(f"{name}: {out!r}: {'; '.join(violations)}")
    # Invalid SMILES through the real MolJSON path: moljson=None is declared.
    out = cct.execute_tool("validate_smiles", {"smiles": "not-a-molecule"}, ctx)
    assert out["ok"] is True
    assert out["valid"] is False and out["moljson"] is None
    violations = _validate(TOOL_OUTPUT_SCHEMAS["validate_smiles"], out)
    assert violations == [], f"validate_smiles invalid: {violations}"
    assert not failures, "\n".join(failures)
