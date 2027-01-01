"""Chat-native OpenAI tool schemas + execution over chemtools / SureChemBL / OCSR.

Deterministic chemistry tools for the chat tool loop. No ChemCrow / JSON-in-prompt.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

TOOL_LABELS: dict[str, str] = {
    "recognize_structure": "结构识别中",
    "mol_descriptors": "计算分子描述符",
    "chemical_profile": "查询化学档案",
    "surechembl_lookup": "SureChemBL 鉴定",
    "surechembl_similar": "SureChemBL 相似结构",
    "surechembl_search": "SureChemBL 文献检索",
    "substructure_search": "子结构检索",
    "scaffold_substitutes": "骨架替代",
    "hsp_compatibility": "HSP 溶剂相容性",
    "name_to_structure": "OPSIN 名→结构",
    "sds_consistency_check": "SDS 一致性校验",
}


@dataclass
class ChatToolContext:
    allowed_image_refs: frozenset[str]
    structure: dict[str, Any] | None
    settings: Any
    attachment_source_ids: list[str] = field(default_factory=list)


def build_tool_context(
    *,
    structure: dict[str, Any] | None,
    attachment_source_ids: list[str],
    settings: Any,
) -> ChatToolContext:
    refs: set[str] = set()
    if structure:
        sha = structure.get("image_sha")
        if isinstance(sha, str) and sha.strip():
            refs.add(sha.strip())
    for aid in attachment_source_ids or []:
        s = (aid or "").strip()
        if s:
            refs.add(s)
    return ChatToolContext(
        allowed_image_refs=frozenset(refs),
        structure=structure,
        settings=settings,
        attachment_source_ids=list(attachment_source_ids or []),
    )


# ── 化学模式（形态 B 批 0）──────────────────────────────────────────────
# persona/数值纪律规则段：自行撰写，只补化学数值纪律，不重复引用纪律
# （引用纪律由主 prompt / reviewer 管线负责，避免双份规则互相冲突）。
CHEM_MODE_PERSONA = (
    "【化学模式】你是 FormuNex 的化学模式助手，面向金属表面处理配方研发。"
    "数值纪律：\n"
    "1. 分子量、logP、TPSA、相似度等一切定量数值必须来自本轮工具返回；"
    "工具未返回或调用失败时明说无数据，不得凭记忆补数或以估算冒充，"
    "展示时保留工具给出的精度、不改写数值。\n"
    "2. 拿到 SMILES 后先用 validate_smiles 校验、以规范式为准再做后续计算；"
    "校验不通过时指出问题，不猜测修正结构。\n"
    "3. logP 必须标注算法来源：mol_descriptors 的 logp 是 RDKit Crippen "
    "估算值，与 PubChem XLogP3 不是同一量，不得混用或互换标注。\n"
    "4. 工具给出的描述符、相似度、合成可及性等均为模型计算/预测值，"
    "引用时标注「计算值，非实验测定」；安全筛查（patent_check / "
    "explosive_check / safety_flags）只是预筛信号，不等于法规判定结论。\n"
    "5. 名称解析（name_to_smiles / name_to_cas / surechembl_lookup）"
    "无命中时如实说明未解析，不编造 CAS 号或结构。"
)


CHEM_SKILL_ID = "chem-toolkit"


def chem_mode_system_block() -> str:
    """化学模式 system 段：persona/数值纪律 + 自有化学技能包（批 4）。

    技能包经 chat_skills 通道带载（resources/chat_skills/chem-toolkit，
    K-Dense rdkit/datamol/medchem 选摘审计后自有改写，无脚本/外呼）；
    用户在 Skills 设置中禁用该包即单独下架，persona 不受影响。
    调用方须先经 effective_chat_mode 解析——总闸关时 chem 已回落
    chat、不会走到这里，故开关随模式总闸 fail-closed。
    """
    try:
        from .chat_skills import skill_prompt_block

        block = skill_prompt_block([CHEM_SKILL_ID])
    except Exception:  # noqa: BLE001 — 技能包缺失不阻断化学模式
        logger.debug("chem skill pack load skipped", exc_info=True)
        block = ""
    return f"{CHEM_MODE_PERSONA}\n\n{block}" if block else CHEM_MODE_PERSONA


def chem_mode_active(mode: str | None, settings: Any) -> bool:
    """chem 模式是否实际生效：请求 mode=chem 且总闸开（fail-closed）。

    总闸 chat_chem_mode_enabled 默认关；settings 缺该属性（如测试
    SimpleNamespace）同样按关处理，绝不默认放行。
    """
    return (mode or "").strip().lower() == "chem" and bool(
        getattr(settings, "chat_chem_mode_enabled", False)
    )


def effective_chat_mode(mode: str | None, settings: Any) -> str:
    """实际执行模式：总闸关时 chem 回落 chat，其余模式原样保留。

    响应 mode 字段一律用本函数结果，前端据此知道 chem 是否被忽略。
    """
    raw = (mode or "chat").strip().lower() or "chat"
    if raw == "chem" and not chem_mode_active(raw, settings):
        return "chat"
    return raw


def should_offer_chem_tools(mode: str | None, settings: Any) -> bool:
    """本轮是否向 LLM 提供化学工具 schema。

    总闸关：与现状完全一致（所有模式常驻，零行为变化）。
    总闸开：chem 模式给化学子集（即本模块全集）；普通 chat 不再常驻
    （省 token、减少误调用）；evidence 保持现状（工具照常提供，
    本批不改变文献综合模式行为）。
    KB/文献检索不在工具循环内（上游 _augment_with_kb 已把证据并入
    prompt），故子集无需另加检索工具，chem 模式同样保留 KB 证据。
    """
    if not getattr(settings, "chat_chem_mode_enabled", False):
        return True
    return effective_chat_mode(mode, settings) in ("chem", "evidence")


def should_enable_tools(provider: str, settings: Any) -> bool:
    from .llm import _OPENAI_COMPAT_PROVIDERS

    if not settings.chemtools_enabled:
        return False
    if not settings.chat_chem_tools_enabled:
        return False
    return (provider or "").strip().lower() in _OPENAI_COMPAT_PROVIDERS


def _fn(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": schema,
        },
    }


def openai_tool_schemas(ctx: ChatToolContext) -> list[dict]:
    tools = [
        _fn(
            "name_to_smiles",
            "Resolve a chemical name to SMILES via PubChem.",
            {"name": {"type": "string"}},
            ["name"],
        ),
        _fn(
            "name_to_cas",
            "Resolve a chemical name to a CAS number via PubChem.",
            {"name": {"type": "string"}},
            ["name"],
        ),
        _fn(
            "func_groups",
            "List functional groups present in a SMILES (local RDKit).",
            {"smiles": {"type": "string"}},
            ["smiles"],
        ),
        _fn(
            "mol_descriptors",
            "Compute RDKit descriptors (mol_wt, logp, tpsa, hbd, hba, arom_rings).",
            {"smiles": {"type": "string"}},
            ["smiles"],
        ),
        _fn(
            "mol_similarity",
            "Tanimoto similarity between two SMILES.",
            {
                "smiles_a": {"type": "string"},
                "smiles_b": {"type": "string"},
            },
            ["smiles_a", "smiles_b"],
        ),
        _fn(
            "synthetic_accessibility",
            "Synthetic accessibility score for a SMILES.",
            {"smiles": {"type": "string"}},
            ["smiles"],
        ),
        _fn(
            "patent_check",
            "Molecular patent pre-screen (molbloom) for a SMILES.",
            {"smiles": {"type": "string"}},
            ["smiles"],
        ),
        _fn(
            "explosive_check",
            "Explosive / GHS screen for a CAS number.",
            {"cas": {"type": "string"}},
            ["cas"],
        ),
        _fn(
            "safety_flags",
            "Combined controlled/explosive safety flags for smiles and/or CAS.",
            {
                "smiles": {"type": "string"},
                "cas": {"type": "string"},
            },
        ),
        _fn(
            "chemical_profile",
            "Full chemical dossier: lookup + groups + patent + SA + safety.",
            {"q": {"type": "string", "description": "Name, CAS, or SMILES"}},
            ["q"],
        ),
        _fn(
            "validate_smiles",
            "Validate SMILES with RDKit and return canonical form / MolJSON meta.",
            {"smiles": {"type": "string"}},
            ["smiles"],
        ),
        _fn(
            "substructure_search",
            "Search materials library by SMARTS substructure.",
            {
                "smarts": {"type": "string"},
                "top_k": {"type": "integer"},
            },
            ["smarts"],
        ),
        _fn(
            "scaffold_substitutes",
            "Find materials sharing the Murcko scaffold of a SMILES.",
            {
                "smiles": {"type": "string"},
                "top_k": {"type": "integer"},
            },
            ["smiles"],
        ),
        _fn(
            "surechembl_lookup",
            "Identify a chemical via SureChEMBL (name or SMILES).",
            {"q": {"type": "string"}},
            ["q"],
        ),
        _fn(
            "surechembl_similar",
            "SureChEMBL structure-similar alternatives for a SMILES.",
            {
                "smiles": {"type": "string"},
                "top_k": {"type": "integer"},
            },
            ["smiles"],
        ),
        _fn(
            "surechembl_search",
            "SureChEMBL patent/document keyword search (short result list).",
            {
                "query": {"type": "string"},
                "limit": {"type": "integer"},
            },
            ["query"],
        ),
    ]
    if getattr(ctx.settings, "chem_hsp_enabled", False):
        tools.append(_fn(
            "hsp_compatibility",
            "Hansen solubility parameter (HSP) solvent compatibility: "
            "RED=Ra/R0 ranking of caller-supplied solvents/blends against "
            "a resin target sphere. All delta values (MPa^0.5) must be "
            "provided by the caller/user — never invent delta values; "
            "if unknown, ask the user. Result is a model estimate.",
            {
                "target": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "d": {"type": "number"}, "p": {"type": "number"},
                        "h": {"type": "number"},
                        "radius": {"type": "number"},
                    },
                    "required": ["d", "p", "h", "radius"],
                    "additionalProperties": False,
                },
                "solvents": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "d": {"type": "number"}, "p": {"type": "number"},
                            "h": {"type": "number"},
                            "components": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "d": {"type": "number"},
                                        "p": {"type": "number"},
                                        "h": {"type": "number"},
                                        "volume_fraction": {"type": "number"},
                                    },
                                    "required": ["d", "p", "h", "volume_fraction"],
                                    "additionalProperties": False,
                                },
                            },
                        },
                        "additionalProperties": False,
                    },
                },
            },
            ["target", "solvents"],
        ))
    if getattr(ctx.settings, "chem_opsin_enabled", False):
        tools.append(_fn(
            "name_to_structure",
            "Parse an English IUPAC systematic name to a validated SMILES "
            "via the EBI OPSIN public API (the name is sent to EBI). "
            "English systematic names only — Chinese names and trade "
            "names will fail; on failure say so, never guess a structure.",
            {"name": {"type": "string"}},
            ["name"],
        ))
    if getattr(ctx.settings, "plm_sds_consistency_gate_enabled", False):
        tools.append(_fn(
            "sds_consistency_check",
            "Deterministic SDS/label consistency check (GB 30000): H/P code "
            "validity, H-code vs pictogram vs signal-word consistency, CAS "
            "check digits and component-row alignment. Pass exactly the "
            "codes/rows from the draft being checked — never invent codes "
            "to fill gaps; report findings verbatim.",
            {
                "h_codes": {"type": "array", "items": {"type": "string"}},
                "p_codes": {"type": "array", "items": {"type": "string"}},
                "pictograms": {"type": "array", "items": {"type": "string"},
                               "description": "GHS01-GHS09 codes"},
                "signal_word": {"type": "string",
                                "description": "危险/警告 or Danger/Warning"},
                "components": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "cas": {"type": "string"},
                            "pct": {"type": "number"},
                        },
                        "additionalProperties": False,
                    },
                },
            },
        ))
    if ctx.allowed_image_refs:
        tools.append(
            _fn(
                "recognize_structure",
                "Recognize a structure drawing already uploaded this turn. "
                "image_ref must be one of the allowlisted sha/ids provided in the system message.",
                {"image_ref": {"type": "string"}},
                ["image_ref"],
            )
        )
    return tools


def _ok(**payload: Any) -> dict[str, Any]:
    out = {"ok": True}
    out.update(payload)
    return out


def _fail(hint: str) -> dict[str, Any]:
    return {"ok": False, "hint": hint}


def _load_image_bytes_for_ref(ref: str, ctx: ChatToolContext) -> bytes | None:
    """Resolve allowlisted image_ref to bytes. Paths/URLs must never be accepted."""
    ref = (ref or "").strip()
    if not ref or ref not in ctx.allowed_image_refs:
        return None
    # Reject path-like or URL-like refs even if somehow allowlisted.
    if any(x in ref for x in ("/", "\\", "..", ":", "http")):
        # sha hex is ok (no slash); Windows drive paths have ':' — reject those
        if ":" in ref or "/" in ref or "\\" in ref or ".." in ref or ref.lower().startswith("http"):
            # Allow pure hex sha without path separators
            if not all(c in "0123456789abcdefABCDEF" for c in ref):
                return None

    try:
        from . import structure_recognize as sr

        shared = sr._shared_dir()
        # Uploaded files use struct_{sha[:12]}.png
        candidates = [
            os.path.join(shared, f"struct_{ref[:12]}.png"),
            os.path.join(shared, f"struct_{ref}.png"),
            os.path.join(shared, f"{ref}.png"),
        ]
        for path in candidates:
            if os.path.isfile(path):
                with open(path, "rb") as fh:
                    return fh.read()
        # Redis/file cache only stores recognition JSON, not bytes — miss → None
    except Exception as exc:
        logger.debug("load image_ref failed: %s", exc)
    return None


def execute_tool(name: str, args: dict[str, Any], ctx: ChatToolContext) -> dict[str, Any]:
    args = args or {}
    try:
        return _dispatch(name, args, ctx)
    except Exception as exc:
        logger.warning("chat chem tool %s failed: %s", name, exc)
        return _fail(str(exc)[:200])


def _dispatch(name: str, args: dict[str, Any], ctx: ChatToolContext) -> dict[str, Any]:
    from . import chemtools

    if name == "name_to_smiles":
        smiles = chemtools.name_to_smiles(str(args.get("name") or ""))
        return _ok(smiles=smiles) if smiles else _fail("无法解析名称→SMILES")

    if name == "name_to_cas":
        cas = chemtools.name_to_cas(str(args.get("name") or ""))
        return _ok(cas=cas) if cas else _fail("无法解析名称→CAS")

    if name == "func_groups":
        groups = chemtools.func_groups(str(args.get("smiles") or ""))
        return _ok(func_groups=groups)

    if name == "mol_descriptors":
        props = chemtools.mol_descriptors(str(args.get("smiles") or ""))
        return _ok(properties=props) if props else _fail("描述符计算失败（无效 SMILES 或未安装 RDKit）")

    if name == "mol_similarity":
        sim = chemtools.mol_similarity(
            str(args.get("smiles_a") or ""),
            str(args.get("smiles_b") or ""),
        )
        return _ok(similarity=sim) if sim is not None else _fail("相似度计算失败")

    if name == "synthetic_accessibility":
        sa = chemtools.synthetic_accessibility(str(args.get("smiles") or ""))
        return _ok(**sa) if sa else _fail("合成可及性计算失败")

    if name == "patent_check":
        hit = chemtools.patent_check(str(args.get("smiles") or ""))
        return _ok(patented=hit)

    if name == "explosive_check":
        hit = chemtools.explosive_check(str(args.get("cas") or ""))
        return _ok(explosive=hit)

    if name == "safety_flags":
        flags = chemtools.safety_flags(
            args.get("smiles") or None,
            args.get("cas") or None,
        )
        return _ok(safety=flags)

    if name == "chemical_profile":
        profile = chemtools.chemical_profile(str(args.get("q") or ""))
        return _ok(profile=profile)

    if name == "validate_smiles":
        from .moljson import validate_smiles

        result = validate_smiles(str(args.get("smiles") or ""))
        return _ok(**result) if isinstance(result, dict) else _fail("SMILES 校验失败")

    if name == "substructure_search":
        from .structure_search import substructure_hits

        top_k = int(args.get("top_k") or 10)
        top_k = max(1, min(top_k, 20))
        hits = substructure_hits(str(args.get("smarts") or ""), top_k=top_k)
        return _ok(hits=(hits or [])[:top_k])

    if name == "scaffold_substitutes":
        from .structure_search import scaffold_substitutes

        top_k = int(args.get("top_k") or 10)
        top_k = max(1, min(top_k, 20))
        hits = scaffold_substitutes(str(args.get("smiles") or ""), top_k=top_k)
        return _ok(hits=(hits or [])[:top_k])

    if name == "surechembl_lookup":
        from .surechembl_lookup import lookup_surechembl

        hit = lookup_surechembl(str(args.get("q") or ""))
        return _ok(result=hit) if hit else _fail("SureChemBL 未命中或未启用")

    if name == "surechembl_similar":
        from .surechembl_alternatives import fetch_surechembl_alternatives

        top_k = int(args.get("top_k") or 5)
        top_k = max(1, min(top_k, 10))
        smiles = str(args.get("smiles") or "")
        payload = fetch_surechembl_alternatives(
            material=smiles,
            smiles=smiles,
            limit=top_k,
        )
        rows = (payload or {}).get("surechembl") or []
        return _ok(alternatives=rows[:top_k], meta=(payload or {}).get("surechembl_meta"))

    if name == "surechembl_search":
        from .literature import search_surechembl_content

        limit = int(args.get("limit") or 5)
        limit = max(1, min(limit, 5))
        evidence = search_surechembl_content(str(args.get("query") or ""), limit=limit) or []
        slim = []
        for ev in evidence[:limit]:
            slim.append(
                {
                    "title": getattr(ev, "title", None) or (ev.get("title") if isinstance(ev, dict) else None),
                    "identifier": getattr(ev, "identifier", None)
                    or (ev.get("identifier") if isinstance(ev, dict) else None),
                    "url": getattr(ev, "url", None) or (ev.get("url") if isinstance(ev, dict) else None),
                }
            )
        return _ok(results=slim)

    if name == "recognize_structure":
        image_ref = str(args.get("image_ref") or "").strip()
        if not image_ref or image_ref not in ctx.allowed_image_refs:
            return _fail("image_ref 不在本轮白名单内")
        if any(tok in image_ref for tok in ("/", "\\", "..")) or image_ref.lower().startswith("http"):
            return _fail("非法 image_ref（禁止路径/URL）")
        if ":" in image_ref and not all(c in "0123456789abcdefABCDEF" for c in image_ref.replace(":", "")):
            # drive paths like C:/...
            return _fail("非法 image_ref（禁止路径/URL）")
        if ":" in image_ref:
            return _fail("非法 image_ref（禁止路径/URL）")

        data = _load_image_bytes_for_ref(image_ref, ctx)
        if not data:
            # Still allow mock/tests that patch _load_image_bytes_for_ref
            return _fail("无法读取结构图附件")

        from .structure_recognize import recognize_structure_image

        result = recognize_structure_image(data, filename=f"{image_ref[:12]}.png")
        if not result or not result.get("recognized"):
            return _fail(result.get("error") or result.get("warnings") or "结构识别失败")
        return _ok(
            smiles=result.get("smiles"),
            image_sha=result.get("image_sha"),
            hits=(result.get("hits") or [])[:5],
            warnings=result.get("warnings") or [],
        )

    if name == "name_to_structure":
        if not getattr(ctx.settings, "chem_opsin_enabled", False):
            return _fail("OPSIN 工具未启用（chem_opsin_enabled 默认关）")
        from .opsin import name_to_structure

        hit = name_to_structure(str(args.get("name") or ""), settings=ctx.settings)
        if not hit:
            return _fail(
                "OPSIN 未解析（仅英文系统名有效，中文名/商品名无效；"
                "或 API 不可达）——如实说明，不要猜测结构"
            )
        return _ok(
            smiles=hit["smiles"], inchikey=hit.get("inchikey"),
            source="opsin", validated=True,
        )

    if name == "hsp_compatibility":
        if not getattr(ctx.settings, "chem_hsp_enabled", False):
            return _fail("HSP 工具未启用（chem_hsp_enabled 默认关）")
        from .hsp import evaluate_compatibility

        try:
            out = evaluate_compatibility(args.get("target"), args.get("solvents"))
        except ValueError as exc:
            return _fail(str(exc))
        return _ok(hsp=out)

    if name == "sds_consistency_check":
        if not getattr(ctx.settings, "plm_sds_consistency_gate_enabled", False):
            return _fail("SDS 一致性校验未启用"
                         "（plm_sds_consistency_gate_enabled 默认关）")
        from .plm.sds_consistency import check_sds_consistency

        result = check_sds_consistency(
            h_codes=args.get("h_codes"), p_codes=args.get("p_codes"),
            pictograms=args.get("pictograms"),
            signal_word=args.get("signal_word"),
            components=args.get("components"))
        return _ok(sds_consistency=result)

    return _fail(f"未知工具: {name}")


def summarize_tool_result(name: str, result: dict[str, Any]) -> str:
    if not result.get("ok"):
        return f"{name} 失败: {result.get('hint') or 'unknown'}"
    if name == "mol_descriptors":
        props = result.get("properties") or {}
        return f"MW={props.get('mol_wt')}, LogP={props.get('logp')}, TPSA={props.get('tpsa')}"
    if name == "recognize_structure":
        return f"识别 SMILES={result.get('smiles')}"
    if name == "func_groups":
        groups = result.get("func_groups") or []
        return "官能团: " + (", ".join(groups[:8]) if groups else "无")
    if name == "chemical_profile":
        return "已返回化学档案"
    if name == "surechembl_search":
        n = len(result.get("results") or [])
        return f"SureChemBL 命中 {n} 条"
    if name == "surechembl_similar":
        n = len(result.get("alternatives") or [])
        return f"相似结构 {n} 条"
    if name == "name_to_smiles":
        return f"SMILES={result.get('smiles')}"
    if name == "name_to_structure":
        return f"OPSIN SMILES={result.get('smiles')}（RDKit 校验通过）"
    if name == "hsp_compatibility":
        rows = (result.get("hsp") or {}).get("results") or []
        if rows:
            best = rows[0]
            return (f"HSP 相容性（模型估算）: 最佳 {best.get('name')} "
                    f"RED={best.get('red')}（{best.get('verdict')}），"
                    f"共 {len(rows)} 项")
        return "HSP 相容性: 无结果"
    if name == "sds_consistency_check":
        result = result.get("sds_consistency") or {}
        return (f"SDS 一致性校验: 错误 {len(result.get('errors') or [])} 项、"
                f"警告 {len(result.get('warnings') or [])} 项")
    return f"{name} 完成"


# ── 工具卡片结构化透传（形态 B 批 0）────────────────────────────────────
# tool_result 事件此前只有 {name, ok, summary} 纯文本，前端卡片无数值可
# 渲染。新增 data 字段：工具原始返回的关键字段白名单透传（不经 LLM
# 转述，数值与工具返回逐项一致）。旧前端忽略未知字段，协议兼容。
# moljson 刻意不透传（体积大；结构图由前端凭 smiles 走已有 SVG 端点）。
_CARD_SCALAR_KEYS = (
    "smiles", "cas", "similarity", "patented", "explosive", "image_sha",
    "valid", "roundtrip_ok", "atom_count", "ring_count", "sa_score", "tier",
    "inchikey", "source", "validated",
)
_CARD_DICT_KEYS = ("properties", "safety", "profile", "result", "hsp",
                   "sds_consistency")
_CARD_LIST_CAPS = {"func_groups": 32, "hits": 10, "alternatives": 10,
                   "results": 10, "warnings": 8}
_CARD_DATA_MAX_CHARS = 16384


def structured_tool_data(name: str, result: dict[str, Any]) -> dict[str, Any] | None:
    """tool_result.data：成功时返回关键数值 dict，失败/无可透传字段返回 None。"""
    if not result.get("ok"):
        return None
    data: dict[str, Any] = {}
    for key in _CARD_SCALAR_KEYS:
        if key in result:
            data[key] = result[key]
    for key in _CARD_DICT_KEYS:
        if isinstance(result.get(key), dict):
            data[key] = result[key]
    for key, cap in _CARD_LIST_CAPS.items():
        if isinstance(result.get(key), list):
            data[key] = result[key][:cap]
    if not data:
        return None
    if len(json_dumps(data)) > _CARD_DATA_MAX_CHARS:
        # 超限时先丢大 dict（profile/result），保住标量与数值表。
        for key in ("profile", "result"):
            data.pop(key, None)
        if len(json_dumps(data)) > _CARD_DATA_MAX_CHARS:
            return None
    return data


# Re-export for monkeypatching in tests / loop
from .llm import complete_chat_with_tools  # noqa: E402


_SYSTEM_CHEM_TOOLS = (
    "你是 FormuNex 配方与化学助手。涉及精确分子描述符、CAS、安全筛查、结构鉴定时，"
    "必须先调用提供的 tools，禁止编造数值。"
    "工具结果优先于你的先验知识。"
)


def build_chat_messages(
    *,
    prompt: str,
    ctx: ChatToolContext,
    mode: str = "chat",
) -> list[dict[str, Any]]:
    system = _SYSTEM_CHEM_TOOLS
    if (mode or "").strip().lower() == "chem":
        # 调用方须先经 effective_chat_mode 解析（总闸关时 mode 已回落
        # chat、不会走到这里）；此处只按实际模式选 system 段。
        system += f"\n\n{chem_mode_system_block()}"
    if ctx.allowed_image_refs:
        refs = ", ".join(sorted(ctx.allowed_image_refs))
        system += (
            f"\n本轮可用结构图 image_ref（仅可传给 recognize_structure）：{refs}。"
            "若请求已含 SMILES 且用户未要求重识别，优先使用已有 SMILES。"
        )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": prompt},
    ]


def run_tool_loop_events(
    *,
    messages: list[dict[str, Any]],
    ctx: ChatToolContext,
    api_key: str,
    model: str,
    base_url: str | None,
    max_tokens: int,
    settings: Any,
) -> Any:
    """Yield SSE-ready dict events for a chem tool loop (sync generator)."""
    tools = openai_tool_schemas(ctx)
    max_rounds = int(settings.chat_chem_tools_max_rounds or 4)
    max_rounds = max(1, min(max_rounds, 8))
    tools_used: list[str] = []
    msgs = list(messages)

    yield {"type": "phase", "phase": "tools"}

    for _round in range(max_rounds):
        result = complete_chat_with_tools(
            messages=msgs,
            tools=tools,
            api_key=api_key,
            model=model,
            max_tokens=max_tokens,
            base_url=base_url,
            disable_thinking=True,
            tool_choice="auto",
        )
        if result.get("kind") == "tool_calls":
            calls = result.get("tool_calls") or []
            # OpenAI assistant message with tool_calls
            assistant_tool_calls = []
            for c in calls:
                assistant_tool_calls.append(
                    {
                        "id": c["id"],
                        "type": "function",
                        "function": {
                            "name": c["name"],
                            "arguments": c.get("arguments_raw")
                            or json_dumps(c.get("arguments") or {}),
                        },
                    }
                )
            msgs.append(
                {
                    "role": "assistant",
                    "content": result.get("content") or None,
                    "tool_calls": assistant_tool_calls,
                }
            )
            for c in calls:
                name = c["name"]
                args = c.get("arguments") or {}
                label = TOOL_LABELS.get(name)
                yield {
                    "type": "tool_start",
                    "name": name,
                    "args": args,
                    "label": label,
                }
                out = execute_tool(name, args, ctx)
                tools_used.append(name)
                yield {
                    "type": "tool_result",
                    "name": name,
                    "ok": bool(out.get("ok")),
                    "summary": summarize_tool_result(name, out),
                    # 卡片数据契约（批 0）：关键数值 dict 或 None，
                    # 见 structured_tool_data 白名单；旧前端忽略。
                    "data": structured_tool_data(name, out),
                }
                msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": c["id"],
                        "content": json_dumps(out),
                    }
                )
            continue

        # Final message
        answer = (result.get("content") or "").strip()
        yield {"type": "phase", "phase": "answering"}
        if answer:
            # Emit as a single token chunk for sync complete path; stream path
            # may replace with live deltas later.
            yield {"type": "token", "delta": answer}
        yield {
            "type": "loop_done",
            "answer": answer,
            "tools_used": tools_used,
        }
        return

    # Exhausted rounds — ask once more without tools
    result = complete_chat_with_tools(
        messages=msgs,
        tools=None,
        api_key=api_key,
        model=model,
        max_tokens=max_tokens,
        base_url=base_url,
        disable_thinking=True,
    )
    answer = (result.get("content") or "").strip()
    yield {"type": "phase", "phase": "answering"}
    if answer:
        yield {"type": "token", "delta": answer}
    yield {"type": "loop_done", "answer": answer, "tools_used": tools_used}


def json_dumps(obj: Any) -> str:
    import json

    return json.dumps(obj, ensure_ascii=False, default=str)

