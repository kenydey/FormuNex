"""Chemical lookup API — CAS / name cross-reference, ChemCrow profile,
and structure-image recognition (image → SMILES → MolJSON → similar hits)."""
from __future__ import annotations

import logging

from fastapi import APIRouter, File, Form, HTTPException, Query, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from ..domain.schemas import MaterialSpec
from ..services.chemical_lookup import lookup_chemical
from ..services.chemtools import availability, chemical_profile, enrich_material_specs
from ..services.structure_recognize import recognize_structure_image

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["chemistry"])


class EnrichMaterialsRequest(BaseModel):
    materials: list[MaterialSpec] = Field(default_factory=list)


class EnrichMaterialsResponse(BaseModel):
    materials: list[MaterialSpec]
    warnings: list[str] = Field(default_factory=list)


@router.get("/chemistry/structure-svg", response_class=Response)
def structure_svg_endpoint(
    smiles: str | None = Query(default=None, description="分子 SMILES，如 CC(=O)Oc1ccccc1C(=O)O"),
) -> Response:
    """2D 结构图 SVG 渲染（dshchem A3）：进程内直接调 RDKit MolDraw2DSVG(480×360)，不存文件、不建索引。

    非法 SMILES 与缺参均返回结构化 4xx 错误（detail），不返回 500。
    """
    if not smiles or not smiles.strip():
        raise HTTPException(status_code=400, detail="缺少 smiles 查询参数")
    cleaned = smiles.strip()
    if len(cleaned) > 2000:
        raise HTTPException(status_code=400, detail="smiles 过长（上限 2000 字符）")
    try:
        from rdkit import Chem  # type: ignore
        from rdkit.Chem.Draw import rdMolDraw2D  # type: ignore
    except ImportError as exc:
        raise HTTPException(status_code=503, detail="结构渲染不可用：后端未安装 RDKit") from exc
    mol = Chem.MolFromSmiles(cleaned)
    if mol is None:
        raise HTTPException(status_code=400, detail=f"无效 SMILES：{cleaned[:200]}")
    drawer = rdMolDraw2D.MolDraw2DSVG(480, 360)
    drawer.DrawMolecule(mol)
    drawer.FinishDrawing()
    return Response(
        content=drawer.GetDrawingText(),
        media_type="image/svg+xml",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/chemical/lookup")
def chemical_lookup(q: str = Query(..., min_length=1, description="中文名/英文名/CAS No.")) -> dict:
    """Look up chemical metadata by name or CAS (catalog → local 131k library → PubChem → SureChEMBL)."""
    return lookup_chemical(q)


@router.get("/chemical/profile")
def chemical_profile_endpoint(
    q: str = Query(..., min_length=1, description="中文名/英文名/CAS No."),
) -> dict:
    """Full chemical dossier: lookup + functional groups + molecular patent
    pre-screen + controlled/explosive safety flags (ChemCrow tool gateway).

    Superset of ``/chemical/lookup``; ChemCrow-backed fields degrade to
    neutral values when the intel extra is not installed.
    """
    return chemical_profile(q)


@router.get("/chemical/tools")
def chemical_tools_status() -> dict:
    """Availability report for the ChemCrow tool gateway (per capability)."""
    return availability()


@router.post("/chemical/enrich-materials", response_model=EnrichMaterialsResponse)
def enrich_materials_endpoint(req: EnrichMaterialsRequest) -> EnrichMaterialsResponse:
    """Fill missing SMILES on a material list (catalog → ChemCrow) and run a
    controlled-chemical screen. Warnings are advisory — never hard blocks."""
    warnings = enrich_material_specs(req.materials)
    return EnrichMaterialsResponse(materials=req.materials, warnings=warnings)


@router.post("/chemical/structure")
async def structure_image_endpoint(
    image: UploadFile = File(..., description="结构图（PNG/JPG/WebP，≤10MB）"),
    threshold: float = Form(0.6, ge=0.0, le=1.0, description="相似度阈值"),
    top_k: int = Form(5, ge=1, le=20, description="相似材料返回数"),
) -> dict:
    """识别上传的结构图 → SMILES → MolJSON → 相似材料命中。

    供「图片创建项目 / 图片提问」共用。识别失败不抛错——返回
    ``recognized=False`` 与 warning，由前端决定降级为纯文字流程。
    """
    # Stage 5 / SR-046: the old unbounded read() let one oversized image
    # exhaust the worker; the 10 MiB the docstring promises is now enforced
    # while reading (413 past the cap), like every other upload path.
    from ..api._uploads import read_upload_capped

    content = await read_upload_capped(image, image.filename or "structure.png", limit=10 * 1024 * 1024)
    try:
        # The recognizer waits on a Celery result (up to molscribe_timeout_s, 180 s
        # by default) — on the event loop that froze the whole worker for the
        # duration. Offload it.
        return await run_in_threadpool(
            recognize_structure_image,
            content,
            filename=image.filename or "structure.png",
            threshold=threshold,
            top_k=top_k,
        )
    except Exception as exc:  # defensive: pipeline never raises, but be safe
        logger.exception("structure endpoint failed")
        return {
            "recognized": False,
            "smiles": None,
            "moljson": None,
            "hits": [],
            "image_sha": "",
            "cached": False,
            "warnings": [f"识别服务异常：{exc}"],
            "error": str(exc),
        }


@router.get("/chemical/substructure")
def substructure_endpoint(
    smarts: str = Query(..., min_length=1, description="SMARTS 子结构模式，如 [NX3;H2] 伯胺"),
    top_k: int = Query(20, ge=1, le=100),
) -> dict:
    """按 SMARTS 子结构筛选材料库（含某官能团/环的材料）。"""
    from ..services.structure_search import substructure_hits

    return {
        "smarts": smarts,
        "hits": substructure_hits(smarts, top_k=top_k),
    }


@router.get("/chemical/scaffold-substitutes")
def scaffold_substitutes_endpoint(
    smiles: str = Query(..., min_length=1, description="查询分子 SMILES"),
    top_k: int = Query(10, ge=1, le=50),
) -> dict:
    """P-D: Murcko 骨架替代发现 — 相同骨架的材料 = drop-in 候选。"""
    from ..services.structure_search import scaffold_substitutes

    return {
        "smiles": smiles,
        "hits": scaffold_substitutes(smiles, top_k=top_k),
    }
