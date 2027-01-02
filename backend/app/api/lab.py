"""Lab execution (方案 v1.1 §5.3.1, M7): method library, instruments, tasks from DOE plans, samples,
measurement entry / instrument file import, second-person review, amendments, value picks, ELN sync."""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, Field, field_validator

from ._principal import CurrentUser, current_user

router = APIRouter(prefix="/lab", tags=["lab"])

MAX_IMPORT_BYTES = 10 * 1024 * 1024


def _session():
    from ..db.database import default_session_factory

    return default_session_factory()()


def _call(session, fn, *args, **kwargs):
    from ..services.eln.connectors.base import ConnectorError
    from ..services.lab.methods import LabError, LabForbidden

    try:
        return fn(session, *args, **kwargs)
    except LabForbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except (LabError, KeyError) as exc:
        raise HTTPException(status_code=422, detail=str(exc).strip("'")) from None
    except ConnectorError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None


def _task_project_id(session, task_id: str) -> str | None:
    """Project owning a lab task (None when the task is missing or project-less).

    P1-12: task / attachment / measurement / ELN endpoints resolve the
    project from the stored row instead of checking only the global
    permission, so a project-scoped role passes for its own project and still
    fails for any other project (project-less rows stay global-gated).
    """
    from ..db.models_lab import LabTaskRow

    task = session.get(LabTaskRow, task_id)
    return task.project_id if task is not None else None


def _plan_project_id(session, plan_id: str) -> str | None:
    """Project owning a stored DOE plan (None when missing / legacy unscoped)."""
    from ..db.models import DOEPlanRow

    row = session.get(DOEPlanRow, plan_id)
    return row.project_id if row is not None else None


def _require_task_scoped(user: CurrentUser, session, permission: str, task_id: str) -> None:
    """Permission check scoped to the task's project. A missing task maps to
    the global check — the service then raises its usual 422, as before."""
    user.require(permission, _task_project_id(session, task_id))


def _require_for_task_ids(user: CurrentUser, session, permission: str, task_ids) -> None:
    """One scoped check per distinct owning project; a missing task maps to
    the global check, keeping the old fail-closed behaviour for unknown ids."""
    for project_id in {_task_project_id(session, task_id) for task_id in task_ids}:
        user.require(permission, project_id)


def _measurement_project_id(session, measurement_id: str) -> str | None:
    """Project owning a measurement, via its lab task (None when the chain
    breaks — legacy measurements without a task stay global-gated)."""
    from ..db.models import MeasurementRow

    m = session.get(MeasurementRow, measurement_id)
    if m is None or not m.lab_task_id:
        return None
    return _task_project_id(session, m.lab_task_id)


def _conflict_project_id(session, conflict_id: str) -> str | None:
    """Project owning an ELN sync conflict, via link → lab task."""
    from ..db.models_lab import ElnLinkRow, ElnSyncConflictRow

    conflict = session.get(ElnSyncConflictRow, conflict_id)
    if conflict is None:
        return None
    link = session.get(ElnLinkRow, conflict.link_id)
    if link is None:
        return None
    return _task_project_id(session, link.local_id)


# --------------------------------------------------------------------------- methods & instruments
# The method / instrument library is global (rows carry no project_id), so
# project scoping does not apply here — P1-12 covers the project-owned
# experiment chain below, not this library. These endpoints stay global-gated.


class MethodIn(BaseModel):
    code: str = Field(min_length=1, max_length=80)
    name_zh: str = ""
    name_en: str = ""
    metric: str = Field(default="", max_length=80)
    unit: str = Field(default="", max_length=32)
    rounding: dict[str, Any] = Field(default_factory=dict)  # {"decimals": n}
    valid_min: float | None = None
    valid_max: float | None = None
    active: bool = True


def _to_naive_utc(value: datetime | None) -> datetime | None:
    """W1-12: every API datetime input normalizes to naive UTC before storage
    (SQLite drops offsets, so an aware input must convert first, not just
    lose its offset — see ``app.clock.to_naive_utc``)."""
    from ..clock import to_naive_utc
    return to_naive_utc(value)


class InstrumentIn(BaseModel):
    asset_no: str = Field(min_length=1, max_length=64)
    name: str = ""
    model: str = ""
    location: str = ""
    # P3-A15: naive datetimes are interpreted as UTC (see _to_naive_utc
    # above and app.clock.to_naive_utc) — the API boundary does NOT guess
    # a caller TZ. Sending wall-clock local time without an offset stores
    # it as if it were UTC, so calibration-due comparisons against
    # clock.utcnow() can fire up to the local UTC offset early; send an
    # aware ISO value to avoid that.
    calibrated_at: datetime | None = None
    calibration_due: datetime | None = None
    parser: str = ""
    active: bool = True
    _naive_utc = field_validator("calibrated_at", "calibration_due", mode="after")(_to_naive_utc)


@router.get("/methods")
def list_methods(metric: str | None = None) -> list[dict[str, Any]]:
    from sqlalchemy import select

    from ..db.models_lab import TestMethodRow
    from ..services.lab.methods import method_dict

    with _session() as session:
        q = select(TestMethodRow).order_by(TestMethodRow.code)
        if metric:
            q = q.where(TestMethodRow.metric == metric)
        return [method_dict(m) for m in session.execute(q).scalars()]


@router.post("/methods/seed")
def seed_methods(user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from ..services.lab.methods import seed_methods as seed

    user.require("lab.review")
    with _session() as session:
        n = seed(session)
        session.commit()
    return {"added": n}


@router.post("/methods", status_code=201)
def create_method(body: MethodIn, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from ..services.lab.methods import method_dict, save_method

    user.require("lab.review")
    with _session() as session:
        m = _call(session, save_method, body.model_dump())
        session.commit()
        return method_dict(m)


@router.put("/methods/{method_id}")
def update_method(method_id: str, body: MethodIn, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from ..services.lab.methods import method_dict, save_method

    user.require("lab.review")
    with _session() as session:
        m = _call(session, save_method, body.model_dump(), method_id)
        session.commit()
        return method_dict(m)


@router.get("/instruments")
def list_instruments() -> list[dict[str, Any]]:
    from sqlalchemy import select

    from ..db.models_lab import InstrumentRow
    from ..services.lab.methods import instrument_dict

    with _session() as session:
        return [instrument_dict(i) for i in session.execute(select(InstrumentRow).order_by(InstrumentRow.asset_no)).scalars()]


@router.post("/instruments", status_code=201)
def create_instrument(body: InstrumentIn, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from ..services.lab.methods import instrument_dict, save_instrument

    user.require("lab.review")
    with _session() as session:
        i = _call(session, save_instrument, body.model_dump())
        session.commit()
        return instrument_dict(i)


@router.put("/instruments/{instrument_id}")
def update_instrument(instrument_id: str, body: InstrumentIn, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from ..services.lab.methods import instrument_dict, save_instrument

    user.require("lab.review")
    with _session() as session:
        i = _call(session, save_instrument, body.model_dump(), instrument_id)
        session.commit()
        return instrument_dict(i)


# --------------------------------------------------------------------------- tasks & samples


class DispatchIn(BaseModel):
    doe_plan_id: str
    metrics: list[str | dict[str, Any]] = Field(min_length=1, max_length=30)
    domain: str | None = None
    project_id: str | None = None
    # run id → {metric: predicted value | {"predicted", "sigma"}} (calibrates conformal intervals later)
    predictions: dict[int, dict[str, Any]] = Field(default_factory=dict)
    assignee_id: str | None = None
    include_infeasible: bool = False
    due_at: datetime | None = None
    _naive_utc = field_validator("due_at", mode="after")(_to_naive_utc)


class TaskIn(BaseModel):
    factors: dict[str, Any] = Field(default_factory=dict)
    metrics: list[str | dict[str, Any]] = Field(min_length=1, max_length=30)
    domain: str
    project_id: str | None = None
    formulation_version_id: str | None = None
    assignee_id: str | None = None
    due_at: datetime | None = None
    notes: str = ""
    substrate: str = ""
    _naive_utc = field_validator("due_at", mode="after")(_to_naive_utc)


class ReasonIn(BaseModel):
    reason: str = Field(default="", max_length=2000)


@router.post("/tasks/dispatch", status_code=201)
def dispatch_plan(body: DispatchIn, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    """One lab task (+ sample + experiment record) per run of a stored DOE plan; idempotent per run."""
    from ..services.lab import tasks

    with _session() as session:
        # Audit N-02: authorise against the effective project. Checking only
        # ``body.project_id`` let a caller omit it and fall back to the
        # plan's (foreign) project in the service, or name their own
        # project while dispatching another project's plan (the service
        # now rejects that mismatch; this check scopes the omission path).
        user.require("doe.write", body.project_id or _plan_project_id(session, body.doe_plan_id))
        out = _call(session, tasks.dispatch_plan, body.doe_plan_id, metrics=body.metrics, user_id=user.id,
                    domain=body.domain, project_id=body.project_id, predictions=body.predictions,
                    assignee_id=body.assignee_id, include_infeasible=body.include_infeasible, due_at=body.due_at)
        session.commit()
        return {"created": [tasks.task_dict(session, t) for t in out["created"]], "skipped": out["skipped"],
                # 补齐计划 2-10: 下发任务因子 vs 契约工艺窗口的偏离警告（只警告，不拦截）。
                "process_window_warnings": out.get("process_window_warnings", []),
                # W1-13 (D14): KG 门 fail-open 的 note 透传给调度方。
                "plan_notes": out.get("plan_notes")}


@router.post("/tasks", status_code=201)
def create_task(body: TaskIn, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from ..services.lab import tasks

    user.require("doe.write", body.project_id)
    with _session() as session:
        t = _call(session, tasks.create_task, factors=body.factors, metrics=body.metrics, domain=body.domain,
                  user_id=user.id, project_id=body.project_id, formulation_version_id=body.formulation_version_id,
                  assignee_id=body.assignee_id, due_at=body.due_at, notes=body.notes, substrate=body.substrate)
        # 补齐计划 2-10: 单任务创建同样做工艺窗口偏离警告（只警告，不拦截）。
        warnings = tasks.task_process_window_warnings(session, body.project_id, body.factors)
        session.commit()
        out = tasks.task_dict(session, t)
        if warnings:
            out["process_window_warnings"] = warnings
        return out


@router.get("/tasks")
def list_tasks(status: str | None = None, project_id: str | None = None, doe_plan_id: str | None = None,
               assignee_id: str | None = None, limit: int = Query(200, ge=1, le=1000)) -> list[dict[str, Any]]:
    from sqlalchemy import select

    from ..db.models_lab import LabTaskRow
    from ..services.lab.tasks import task_dict

    with _session() as session:
        q = select(LabTaskRow)
        for col, val in ((LabTaskRow.status, status), (LabTaskRow.project_id, project_id),
                         (LabTaskRow.doe_plan_id, doe_plan_id), (LabTaskRow.assignee_id, assignee_id)):
            if val:
                q = q.where(col == val)
        rows = session.execute(q.order_by(LabTaskRow.task_no).limit(limit)).scalars().all()
        return [task_dict(session, t) for t in rows]


@router.get("/tasks/{task_id}")
def get_task(task_id: str) -> dict[str, Any]:
    from ..services.lab import tasks

    with _session() as session:
        t = _call(session, tasks.get_task, task_id)
        return tasks.task_dict(session, t, with_measurements=True)


@router.post("/tasks/{task_id}/claim")
def claim_task(task_id: str, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from ..services.lab import tasks

    with _session() as session:
        _require_task_scoped(user, session, "lab.execute", task_id)
        t = _call(session, tasks.claim, task_id, user.id)
        session.commit()
        return tasks.task_dict(session, t)


@router.post("/tasks/{task_id}/submit")
def submit_task(task_id: str, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from ..services.lab import tasks

    with _session() as session:
        _require_task_scoped(user, session, "lab.execute", task_id)
        t = _call(session, tasks.submit, task_id, user.id)
        session.commit()
        return tasks.task_dict(session, t)


@router.post("/tasks/{task_id}/cancel")
def cancel_task(task_id: str, body: ReasonIn, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from ..services.lab import tasks

    with _session() as session:
        _require_task_scoped(user, session, "doe.write", task_id)
        t = _call(session, tasks.cancel, task_id, user.id, body.reason)
        session.commit()
        return tasks.task_dict(session, t)


# --------------------------------------------------------------------------- task attachments (补齐计划 2-14)


def _task_attachments_base() -> Any:
    """Attachments root: <db-dir>/attachments/lab_tasks (与实验附件同根)."""
    from pathlib import Path

    from ..config import get_settings

    base = Path(get_settings().db_url.replace("sqlite:///", "")).parent / "attachments" / "lab_tasks"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _attachment_dict(row) -> dict[str, Any]:
    return {"id": row.id, "task_id": row.task_id, "filename": row.filename,
            "content_type": row.content_type, "size_bytes": row.size_bytes, "sha256": row.sha256,
            "uploaded_by": row.uploaded_by,
            "created_at": row.created_at.isoformat() if row.created_at else None}


@router.get("/tasks/{task_id}/attachments")
def list_task_attachments(task_id: str, request: Request) -> list[dict[str, Any]]:
    from sqlalchemy import select

    from ..db.models_lab import LabTaskAttachmentRow, LabTaskRow
    from ..services.identity import tokens
    from ._principal import _bearer, current_user

    with _session() as session:
        # P3-A2: the list leaks attachment filenames / sizes / uploaders,
        # so it needs the same project-scoped lab.execute OR lab.review
        # check as the download below (personal JWTs only; the operator
        # service key stays exempt, mirroring download_task_attachment).
        token = _bearer(request)
        if token and tokens.looks_like_access_token(token):
            project_id = _task_project_id(session, task_id)
            user = current_user(request)
            if not (user.principal.can("lab.execute", project_id)
                    or user.principal.can("lab.review", project_id)):
                raise HTTPException(status_code=403, detail="缺少权限 lab.execute/lab.review")
        if session.get(LabTaskRow, task_id) is None:
            raise HTTPException(status_code=404, detail="任务单不存在")
        rows = session.execute(select(LabTaskAttachmentRow).where(
            LabTaskAttachmentRow.task_id == task_id).order_by(LabTaskAttachmentRow.created_at)).scalars().all()
        return [_attachment_dict(r) for r in rows]


@router.post("/tasks/{task_id}/attachments", status_code=201)
async def upload_task_attachment(task_id: str, file: UploadFile = File(...),
                                 user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    """上传任务附件（原始记录 / 图谱 / 现场照片）。大小上限走 ingest_max_upload_bytes。"""
    import hashlib
    import uuid

    from ..db.models_lab import LabTaskAttachmentRow, LabTaskRow
    from ._uploads import read_upload_capped

    filename = (file.filename or "attachment").rsplit("/", 1)[-1].rsplit("\\", 1)[-1][:255] or "attachment"
    content = await read_upload_capped(file, filename)
    digest = hashlib.sha256(content).hexdigest()
    with _session() as session:
        _require_task_scoped(user, session, "lab.execute", task_id)
        if session.get(LabTaskRow, task_id) is None:
            raise HTTPException(status_code=404, detail="任务单不存在")
        base = _task_attachments_base()
        dest = base / task_id / f"{uuid.uuid4().hex[:12]}-{filename}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
        row = LabTaskAttachmentRow(
            id=str(uuid.uuid4()), task_id=task_id, filename=filename,
            content_type=file.content_type or "", size_bytes=len(content), sha256=digest,
            storage_path=str(dest.relative_to(base)), uploaded_by=user.id)
        session.add(row)
        session.commit()
        return _attachment_dict(row)


@router.get("/tasks/{task_id}/attachments/{attachment_id}/download")
def download_task_attachment(task_id: str, attachment_id: str, request: Request):
    from fastapi.responses import FileResponse

    from ..db.models_lab import LabTaskAttachmentRow
    from ..services.identity import tokens
    from ._principal import _bearer

    with _session() as session:
        # Stage 0 / SR-005: guard-style check, mirroring rbac_guard. A
        # personal JWT must hold task-scoped lab.execute or lab.review; the
        # operator service key stays exempt and auth-disabled dev keeps
        # working. (Personal actions use current_user; a download is a read.)
        token = _bearer(request)
        if token and tokens.looks_like_access_token(token):
            project_id = _task_project_id(session, task_id)
            user = current_user(request)
            if not (user.principal.can("lab.execute", project_id)
                    or user.principal.can("lab.review", project_id)):
                raise HTTPException(status_code=403, detail="缺少权限 lab.execute/lab.review")
        row = session.get(LabTaskAttachmentRow, attachment_id)
        if row is None or row.task_id != task_id:
            raise HTTPException(status_code=404, detail="附件不存在")
        path = _task_attachments_base() / row.storage_path
        if not path.is_file():
            raise HTTPException(status_code=410, detail="附件文件已丢失")
        return FileResponse(path, filename=row.filename,
                            media_type=row.content_type or "application/octet-stream")


@router.delete("/tasks/{task_id}/attachments/{attachment_id}")
def delete_task_attachment(task_id: str, attachment_id: str,
                           user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    import logging

    from ..db.models_lab import LabTaskAttachmentRow

    with _session() as session:
        _require_task_scoped(user, session, "doe.write", task_id)
        row = session.get(LabTaskAttachmentRow, attachment_id)
        if row is None or row.task_id != task_id:
            raise HTTPException(status_code=404, detail="附件不存在")
        path = _task_attachments_base() / row.storage_path
        session.delete(row)
        session.commit()
        try:
            if path.is_file():
                path.unlink()
        except OSError as exc:
            logging.getLogger(__name__).warning("task attachment file delete failed (%s)", exc)
        return {"ok": True, "id": attachment_id}


@router.get("/samples/{sample_no}")
def scan_sample(sample_no: str) -> dict[str, Any]:
    """Barcode scan: the sample and its task."""
    from sqlalchemy import select

    from ..db.models_lab import LabTaskRow, SampleRow
    from ..services.lab.tasks import task_dict

    with _session() as session:
        s = session.execute(select(SampleRow).where(SampleRow.sample_no == sample_no)).scalar_one_or_none()
        if s is None:
            raise HTTPException(status_code=404, detail="样品不存在")
        task = session.get(LabTaskRow, s.lab_task_id) if s.lab_task_id else None
        return {"sample_no": s.sample_no, "experiment_id": s.experiment_id, "substrate": s.substrate,
                "task": task_dict(session, task, with_measurements=True) if task else None}


# --------------------------------------------------------------------------- measurements


class MeasurementIn(BaseModel):
    metric: str = Field(min_length=1, max_length=80)
    value: float
    unit: str | None = None
    method_id: str | None = None
    method_code: str | None = None
    instrument_id: str | None = None
    measured_at: datetime | None = None
    note: str = Field(default="", max_length=1000)
    _naive_utc = field_validator("measured_at", mode="after")(_to_naive_utc)


class MeasurementsIn(BaseModel):
    measurements: list[MeasurementIn] = Field(min_length=1, max_length=200)


class ReviewIn(BaseModel):
    decision: Literal["accept", "reject"]
    reason: str = Field(default="", max_length=2000)


class AmendIn(BaseModel):
    value: float | None = None
    note: str | None = Field(default=None, max_length=1000)
    reason: str = Field(min_length=1, max_length=2000)


def _measurement_response(session, rows, warnings) -> dict[str, Any]:
    from ..services.lab.measurements import measurement_dict

    return {"measurements": [measurement_dict(r) for r in rows], "warnings": warnings}


@router.post("/tasks/{task_id}/measurements", status_code=201)
def record_measurements(task_id: str, body: MeasurementsIn, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from ..services.lab import measurements as meas

    with _session() as session:
        _require_task_scoped(user, session, "lab.execute", task_id)
        rows, warnings = _call(session, meas.record, task_id, [m.model_dump() for m in body.measurements],
                               user_id=user.id, username=user.username)
        session.commit()
        return _measurement_response(session, rows, warnings)


@router.get("/parsers")
def list_parsers() -> dict[str, Any]:
    from ..services.lab.parsers import BUILTIN_TEMPLATES

    return BUILTIN_TEMPLATES


@router.post("/measurements/import", status_code=201)
async def import_instrument_file(
    file: UploadFile = File(...),
    template: str = Form(..., description="内置模板名，或模板 JSON"),
    methods: str = Form("{}", description='指标 → 方法编号的 JSON，如 {"color_l": "GB/T 11186.3"}'),
    instrument_id: str | None = Form(None),
    user: CurrentUser = Depends(current_user),
) -> dict[str, Any]:
    """Parse an instrument export and record each sample's values on its task (unreviewed)."""
    from sqlalchemy import select

    from ..db.models_lab import LabTaskRow, SampleRow
    from ..services.lab import measurements as meas
    from ..services.lab.methods import LabError
    from ..services.lab.parsers import BUILTIN_TEMPLATES, parse
    from ..services.plm import storage

    data = await file.read(MAX_IMPORT_BYTES + 1)
    if len(data) > MAX_IMPORT_BYTES:
        raise HTTPException(status_code=413, detail="文件过大（上限 10 MB）")
    try:
        tpl = BUILTIN_TEMPLATES[template] if template in BUILTIN_TEMPLATES else json.loads(template)
        method_map = json.loads(methods or "{}")
    except ValueError:
        raise HTTPException(status_code=422, detail="template / methods 不是有效 JSON 或内置模板名") from None
    if not isinstance(tpl, dict) or not isinstance(method_map, dict):
        raise HTTPException(status_code=422, detail="template / methods 必须是 JSON 对象")
    try:
        readings, warnings = parse(data, tpl, filename=file.filename or "")
    except LabError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    import uuid

    name = (file.filename or "upload").replace("/", "_").replace("\\", "_")[-120:]
    by_sample: dict[str, list[dict[str, Any]]] = {}
    for r in readings:
        by_sample.setdefault(r.sample_no, []).append(
            {"metric": r.metric, "value": r.value, "unit": r.unit, "method_code": method_map.get(r.metric),
             "instrument_id": instrument_id,
             "note": f"仪器文件 {name}" + (f"，{r.readings} 次读数" if r.readings > 1 else "")})
    recorded, errors = [], []
    with _session() as session:
        # P1-12: scope to the owning projects of the samples' tasks (checked
        # up front, before any recording). Unknown samples record nothing —
        # they only yield error entries — so when no sample resolves to a
        # task, keep the old global gate instead of opening the endpoint.
        projects: set[str | None] = set()
        for sample_no in by_sample:
            s = session.execute(select(SampleRow).where(SampleRow.sample_no == sample_no)).scalar_one_or_none()
            if s is not None and s.lab_task_id:
                task = session.get(LabTaskRow, s.lab_task_id)
                if task is not None:
                    projects.add(task.project_id)
        if not projects:
            user.require("lab.execute")
        else:
            for project_id in projects:
                user.require("lab.execute", project_id)
        raw_key = storage.put(f"lab/raw/{uuid.uuid4().hex}/{name}", data)
        for sample_no, entries in by_sample.items():
            s = session.execute(select(SampleRow).where(SampleRow.sample_no == sample_no)).scalar_one_or_none()
            if s is None or not s.lab_task_id:
                errors.append({"sample_no": sample_no, "error": "样品不存在或未关联任务单"})
                continue
            skipped = sorted({e["metric"] for e in entries if not e["method_code"]})
            entries = [e for e in entries if e["method_code"]]
            if skipped:
                warnings.append(f"{sample_no}：未指定检测方法，已跳过 {', '.join(skipped)}")
            if not entries:
                errors.append({"sample_no": sample_no, "error": "没有指定了检测方法的指标"})
                continue
            try:
                with session.begin_nested():
                    rows, w = meas.record(session, s.lab_task_id, entries, user_id=user.id, username=user.username,
                                          raw_file_key=raw_key)
                recorded += rows
                warnings += [f"{sample_no}：{x}" for x in w]
            except LabError as exc:
                errors.append({"sample_no": sample_no, "error": str(exc)})
        session.commit()
        out = _measurement_response(session, recorded, warnings)
    out.update({"errors": errors, "raw_file_key": raw_key, "readings": len(readings)})
    return out


@router.get("/review-queue/count")
def review_queue_count(project_id: str | None = None) -> dict[str, int]:
    """Stage 5 / SR-099: badge count with the list's filter, no row payload."""
    from ..services.lab import measurements as meas

    with _session() as session:
        return {"count": meas.review_queue_count(session, project_id=project_id)}


@router.get("/review-queue")
def review_queue(project_id: str | None = None, limit: int = Query(200, ge=1, le=1000)) -> list[dict[str, Any]]:
    from ..services.lab import measurements as meas

    with _session() as session:
        return meas.review_queue(session, project_id=project_id, limit=limit)


@router.post("/measurements/{measurement_id}/review")
def review_measurement(measurement_id: str, body: ReviewIn, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from ..services.lab import measurements as meas

    with _session() as session:
        user.require("lab.review", _measurement_project_id(session, measurement_id))
        m = _call(session, meas.review, measurement_id, decision=body.decision, user_id=user.id, reason=body.reason)
        session.commit()
        return meas.measurement_dict(m)


@router.post("/measurements/{measurement_id}/amend")
def amend_measurement(measurement_id: str, body: AmendIn, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from ..services.lab import measurements as meas

    with _session() as session:
        project_id = _measurement_project_id(session, measurement_id)
        if not (user.principal.can("lab.execute", project_id) or user.principal.can("lab.review", project_id)):
            raise HTTPException(status_code=403, detail="缺少权限 lab.execute")
        # The service's can_review must use the same scoped permission: a
        # project reviewer amending another operator's value in their own
        # project passes the gate above and must pass the service check too.
        m = _call(session, meas.amend, measurement_id, value=body.value, note=body.note, reason=body.reason,
                  user_id=user.id, can_review=user.principal.can("lab.review", project_id))
        session.commit()
        return meas.measurement_dict(m)


@router.post("/measurements/{measurement_id}/pick")
def pick_measurement(measurement_id: str, body: ReasonIn, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from ..services.lab import measurements as meas

    with _session() as session:
        user.require("lab.review", _measurement_project_id(session, measurement_id))
        row = _call(session, meas.pick, measurement_id, user_id=user.id, reason=body.reason)
        session.commit()
        return {"experiment_id": row.experiment_id, "metric": row.metric, "measurement_id": row.measurement_id,
                "values": meas.representative_values(session, row.experiment_id)}


@router.get("/measurements/{measurement_id}/history")
def measurement_history(measurement_id: str) -> list[dict[str, Any]]:
    from ..services.lab import measurements as meas

    with _session() as session:
        return _call(session, meas.history, measurement_id)


# --------------------------------------------------------------------------- ELN connectors


class PushIn(BaseModel):
    task_ids: list[str] = Field(min_length=1, max_length=500)


class PullIn(BaseModel):
    task_ids: list[str] | None = None
    # 补齐计划 2-15: 只拉取该 ISO 时间之后变更的值（服务端无法过滤的连接器忽略，content_hash 兜底）。
    since: str | None = None


class ResolveIn(BaseModel):
    resolution: Literal["keep_local", "take_remote"]


@router.get("/eln/connectors")
def eln_connectors() -> list[dict[str, Any]]:
    from ..config import get_settings
    from ..services.eln.sync import CONNECTORS

    s = get_settings()
    configured = {"elabftw": bool(s.lab_elabftw_url and s.lab_elabftw_api_key)}
    # P3-C21: can_push is hardcoded True because elabftw is currently the
    # only connector (CONNECTORS == ("elabftw",)) and the ElnConnector base
    # default is can_push=True (connectors/base.py:46). When a second
    # connector lands, this must read that connector's capability instead
    # of assuming True — a read-only connector advertised as pushable
    # would fail only at push time.
    return [{"name": n, "configured": configured[n], "can_push": True} for n in CONNECTORS]


@router.post("/eln/{connector}/push")
def eln_push(connector: str, body: PushIn, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from ..services.eln import sync

    with _session() as session:
        _require_for_task_ids(user, session, "doe.write", body.task_ids)
        conn = _call(session, lambda _s: sync.get_connector(connector))
        out = _call(session, sync.push_tasks, conn, body.task_ids, user_id=user.id)
        session.commit()
        return out


@router.post("/eln/{connector}/pull")
def eln_pull(connector: str, body: PullIn, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from ..services.eln import sync

    with _session() as session:
        # An unbounded pull (no task_ids) has no project to scope to and keeps
        # the old global gate; a scoped pull is checked per owning project.
        if body.task_ids:
            _require_for_task_ids(user, session, "lab.review", body.task_ids)
        else:
            user.require("lab.review")
        conn = _call(session, lambda _s: sync.get_connector(connector))
        out = _call(session, sync.pull, conn, task_ids=body.task_ids, since=body.since)
        session.commit()
        return out


@router.get("/eln/conflicts")
def eln_conflicts(status: str = "open") -> list[dict[str, Any]]:
    from sqlalchemy import select

    from ..db.models_lab import ElnLinkRow, ElnSyncConflictRow, LabTaskRow

    with _session() as session:
        rows = session.execute(select(ElnSyncConflictRow, ElnLinkRow).join(
            ElnLinkRow, ElnLinkRow.id == ElnSyncConflictRow.link_id).where(ElnSyncConflictRow.status == status)
            .order_by(ElnSyncConflictRow.created_at)).all()
        out = []
        for c, link in rows:
            task = session.get(LabTaskRow, link.local_id)
            out.append({"id": c.id, "connector": link.connector, "external_id": link.external_id,
                        "external_url": link.external_url, "task_no": task.task_no if task else None,
                        "local": c.local_snapshot, "remote": c.remote_snapshot, "status": c.status,
                        "resolution": c.resolution, "created_at": c.created_at.isoformat()})
        return out


@router.get("/eln/links")
def eln_links(sync_state: str | None = None) -> list[dict[str, Any]]:
    """Stage 1 / SR-017: ELN link sync states for operators (same shape as /eln/conflicts).

    Filter ``sync_state=error`` to find links whose last pull partially
    failed; the per-metric error text itself lives in that pull's
    report (there is no error column on the link row — adding one is
    a migration, deliberately not done here). Error rows are retried
    by the next pull, not stuck behind the unchanged fast path.
    """
    from sqlalchemy import select

    from ..db.models_lab import ElnLinkRow, LabTaskRow

    with _session() as session:
        q = select(ElnLinkRow)
        if sync_state:
            q = q.where(ElnLinkRow.sync_state == sync_state)
        out = []
        for link in session.execute(q.order_by(ElnLinkRow.last_synced_at)).scalars().all():
            task = session.get(LabTaskRow, link.local_id) if link.local_type == "lab_task" else None
            out.append({"id": link.id, "connector": link.connector, "external_id": link.external_id,
                        "external_url": link.external_url, "task_no": task.task_no if task else None,
                        "sync_state": link.sync_state,
                        "last_synced_at": link.last_synced_at.isoformat() if link.last_synced_at else None})
        return out


@router.post("/eln/conflicts/{conflict_id}/resolve")
def eln_resolve(conflict_id: str, body: ResolveIn, user: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    from ..services.eln import sync

    with _session() as session:
        user.require("lab.review", _conflict_project_id(session, conflict_id))
        c = _call(session, sync.resolve_conflict, conflict_id, resolution=body.resolution, user_id=user.id)
        session.commit()
        return {"id": c.id, "status": c.status, "resolution": c.resolution}
