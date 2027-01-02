"""Formulation revision history and diffing.

Formulation work is version-controlled by nature: a recipe is revised dozens of
times, and the question that matters is almost never "what is it now" but "what
changed between v3 and v4, and why". Storing snapshots alone does not answer
that — a reviewer should not have to read two ingredient tables side by side to
find the one component that moved.

So the diff is the point. ``diff_versions`` reports ingredients added, removed
and adjusted, plus the predicted-metric deltas, which is the shape a formulator
actually reasons about.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from ..domain.schemas import Formulation

# Below this a weight change is rounding noise from renormalisation, not an
# edit anyone made.
_WEIGHT_EPSILON = 1e-4


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class IngredientChange:
    name: str
    change: str  # added | removed | adjusted
    before_pct: float | None = None
    after_pct: float | None = None
    role: str = ""

    @property
    def delta_pct(self) -> float | None:
        if self.before_pct is None or self.after_pct is None:
            return None
        return round(self.after_pct - self.before_pct, 4)


@dataclass
class VersionDiff:
    from_version: int
    to_version: int
    ingredient_changes: list[IngredientChange] = field(default_factory=list)
    metric_deltas: dict[str, dict] = field(default_factory=dict)
    change_summary: str = ""
    renamed: tuple[str, str] | None = None
    # P1-C14: rows whose share field is neither pct nor weight_pct.
    warnings: list[str] = field(default_factory=list)

    @property
    def topology_changed(self) -> bool:
        """True when the ingredient *set* moved, not merely the ratios.

        Worth calling out separately: re-balancing a recipe and swapping a
        component out are different kinds of change to review.
        """
        return any(c.change in ("added", "removed") for c in self.ingredient_changes)


def _ingredients_by_name(snapshot: dict) -> dict[str, dict]:
    return {
        str(i.get("name")): i
        for i in (snapshot.get("ingredients") or [])
        if i.get("name")
    }


def _pct_of(ing: dict) -> float | None:
    # P1-C13: snapshots come in two shapes — legacy "pct" and current
    # "weight_pct". weight_pct wins when both are present; neither means
    # the row's share is unrecognisable (warned, not silently zeroed).
    if ing.get("weight_pct") is not None:
        return float(ing["weight_pct"])
    if ing.get("pct") is not None:
        return float(ing["pct"])
    return None


def diff_snapshots(before: dict, after: dict, *, from_version: int = 0, to_version: int = 0) -> VersionDiff:
    """Compare two formulation snapshots."""
    old = _ingredients_by_name(before)
    new = _ingredients_by_name(after)

    changes: list[IngredientChange] = []
    warnings: list[str] = []
    for name in sorted(set(old) | set(new)):
        old_ing, new_ing = old.get(name), new.get(name)
        if old_ing is None:
            after_pct = _pct_of(new_ing)
            if after_pct is None:
                warnings.append(f"成分 {name} 的含量字段无法识别（需 pct 或 weight_pct）")
                after_pct = 0.0
            changes.append(
                IngredientChange(
                    name=name, change="added",
                    after_pct=after_pct,
                    role=str(new_ing.get("role") or ""),
                )
            )
        elif new_ing is None:
            before_pct = _pct_of(old_ing)
            if before_pct is None:
                warnings.append(f"成分 {name} 的含量字段无法识别（需 pct 或 weight_pct）")
                before_pct = 0.0
            changes.append(
                IngredientChange(
                    name=name, change="removed",
                    before_pct=before_pct,
                    role=str(old_ing.get("role") or ""),
                )
            )
        else:
            before_pct = _pct_of(old_ing)
            after_pct = _pct_of(new_ing)
            if before_pct is None or after_pct is None:
                warnings.append(f"成分 {name} 的含量字段无法识别（需 pct 或 weight_pct）")
            elif abs(after_pct - before_pct) > _WEIGHT_EPSILON:
                changes.append(
                    IngredientChange(
                        name=name, change="adjusted",
                        before_pct=before_pct, after_pct=after_pct,
                        role=str(new_ing.get("role") or ""),
                    )
                )

    metric_deltas: dict[str, dict] = {}
    old_metrics = before.get("predicted") or {}
    new_metrics = after.get("predicted") or {}
    for metric in sorted(set(old_metrics) | set(new_metrics)):
        old_value, new_value = old_metrics.get(metric), new_metrics.get(metric)
        if old_value is None or new_value is None:
            metric_deltas[metric] = {
                "before": old_value, "after": new_value, "delta": None, "pct": None
            }
            continue
        delta = float(new_value) - float(old_value)
        metric_deltas[metric] = {
            "before": round(float(old_value), 4),
            "after": round(float(new_value), 4),
            "delta": round(delta, 4),
            "pct": round(delta / float(old_value) * 100.0, 2) if old_value else None,
        }

    old_name, new_name = str(before.get("name") or ""), str(after.get("name") or "")
    return VersionDiff(
        from_version=from_version,
        to_version=to_version,
        ingredient_changes=changes,
        metric_deltas=metric_deltas,
        renamed=(old_name, new_name) if old_name != new_name else None,
        warnings=warnings,
    )


def describe_diff(diff: VersionDiff) -> str:
    """One-line summary, for when no author-written note was supplied."""
    if not diff.ingredient_changes and not diff.renamed and not diff.warnings:
        return "无成分变化"
    parts: list[str] = []
    for kind, label in (("added", "新增"), ("removed", "移除"), ("adjusted", "调整")):
        names = [c.name for c in diff.ingredient_changes if c.change == kind]
        if names:
            shown = "、".join(names[:3]) + ("…" if len(names) > 3 else "")
            parts.append(f"{label} {len(names)} 项（{shown}）")
    if diff.renamed:
        parts.append(f"重命名：{diff.renamed[0]} → {diff.renamed[1]}")
    if diff.warnings:
        parts.append("；".join(diff.warnings))
    return "；".join(parts)


class FormulationHistoryStore:
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def save_version(
        self,
        formulation: Formulation,
        *,
        lineage_id: str | None = None,
        parent_version_id: str | None = None,
        change_summary: str = "",
        created_by: str = "",
        project_id: str | None = None,
    ):
        """Append a revision. Never mutates an existing row.

        When ``parent_version_id`` is given the lineage and version number are
        derived from it, so a caller only has to say what it branched from.
        """
        from ..db.models import FormulationVersion
        from ..db.session_utils import commit_session

        snapshot = formulation.model_dump(mode="json")
        with commit_session(self._session_factory) as session:
            parent = (
                session.get(FormulationVersion, parent_version_id)
                if parent_version_id
                else None
            )
            # P3-C18: 传入了 parent_version_id 但查不到时报错 —— 旧代码
            # 静默建新谱系，调用方以为是分支、实际成了新根。
            if parent_version_id and parent is None:
                raise ValueError(f"父版本 {parent_version_id} 不存在")
            # Audit F1 (parallel path): a lineage/parent belonging to
            # another project must not accept this project's revision —
            # the frontend name+domain lookup is project-scoped now, and
            # the store enforces the same boundary for direct API callers.
            # Unscoped (NULL-project) lineages stay claimable, matching
            # find_lineages(include_unscoped=True); a missing project_id
            # inherits the lineage's project instead of writing NULL.
            project_id = (project_id or "").strip() or None
            if parent is not None and lineage_id and lineage_id != parent.lineage_id:
                raise ValueError("lineage_id 与父版本所属谱系不一致")
            lineage_projects: set[str] = set()
            if parent is not None:
                if parent.project_id:
                    lineage_projects.add(parent.project_id)
            elif lineage_id:
                lineage_projects = {
                    pid for (pid,) in session.query(FormulationVersion.project_id)
                    .filter(FormulationVersion.lineage_id == lineage_id)
                    .all() if pid
                }
            if lineage_projects:
                if project_id and lineage_projects - {project_id}:
                    raise ValueError("配方谱系属于其他项目，不能在此项目下保存新版本")
                if not project_id and len(lineage_projects) == 1:
                    project_id = next(iter(lineage_projects))
            if parent is not None:
                lineage = parent.lineage_id
                parent_id = parent.id
            else:
                lineage = lineage_id or str(uuid.uuid4())
                parent_id = None

            summary = change_summary
            if not summary and parent is not None:
                summary = describe_diff(diff_snapshots(parent.snapshot or {}, snapshot))

            # P3-C17: max(version)+1 并发重试一次。commit_session 每次调用
            # 都是全新单用途会话（本函数内除本行外无其他待写对象），故
            # IntegrityError 后 rollback + 重算再插是安全的 —— 这与
            # AGENTS.md 的教训不冲突（该教训针对同会话内已有先前写入
            # 的情形）。不按约束名过滤：SQLite 的 IntegrityError 文本
            # 不带约束名（只列列名），按名过滤在 SQLite 下永不重试；
            # 本 flush 点唯一可行的完整性失败就是版本唯一约束，第二次
            # 失败照常重抛。
            row = None
            for _attempt in range(2):
                next_version = (
                    session.query(func.coalesce(func.max(FormulationVersion.version), 0))
                    .filter(FormulationVersion.lineage_id == lineage)
                    .scalar()
                    or 0
                ) + 1
                row = FormulationVersion(
                    id=str(uuid.uuid4()),
                    lineage_id=lineage,
                    version=next_version,
                    parent_version_id=parent_id,
                    project_id=project_id,
                    name=formulation.name[:255],
                    domain=formulation.domain.value,
                    snapshot=snapshot,
                    change_summary=summary,
                    created_by=created_by[:80],
                    created_at=_utcnow(),
                )
                session.add(row)
                try:
                    session.flush()
                    break
                except IntegrityError:
                    session.rollback()
                    if _attempt == 1:
                        raise
                    row = None
                    continue
            assert row is not None
            # Phase 2D (2-22): formulation lineage edges (same transaction, fail-open).
            from .provenance import link_many_in_session

            edges: list[tuple[str, str, str, str, str]] = [
                ("formulation", lineage, "formulation_version", row.id, "has_version"),
            ]
            if parent_id is not None:
                edges.append(("formulation_version", parent_id, "formulation_version", row.id, "versioned_to"))
            if project_id:
                edges.append(("project", project_id, "formulation_version", row.id, "has_formulation"))
            link_many_in_session(session, edges, created_by=created_by or None)
            session.expunge(row)
            return row

    def get(self, version_id: str):
        from ..db.models import FormulationVersion

        with self._session_factory() as session:
            return session.get(FormulationVersion, version_id)

    def lineage(self, lineage_id: str) -> list:
        from ..db.models import FormulationVersion

        with self._session_factory() as session:
            return (
                session.query(FormulationVersion)
                .filter(FormulationVersion.lineage_id == lineage_id)
                .order_by(FormulationVersion.version)
                .all()
            )

    def latest(self, lineage_id: str):
        versions = self.lineage(lineage_id)
        return versions[-1] if versions else None

    def find_lineages(
        self,
        *,
        name: str = "",
        domain: str = "",
        project_id: str | None = None,
        include_unscoped: bool = False,
        limit: int = 20,
    ) -> list[str]:
        """Lineage ids whose *root* revision matches, most recent first.

        Lets a caller reconnect a formulation on screen to its stored history
        without having to carry a lineage id around in client state — the id
        would then have to be persisted through save/load like every other
        workspace field, and would be lost for anything created before.
        Matching on the root keeps a lineage findable after later revisions
        rename it.
        """
        from ..db.models import FormulationVersion

        with self._session_factory() as session:
            # P2-C26: the lineage root is the parentless row, not the
            # version-1 row — imported lineages may start at version 3+.
            query = session.query(FormulationVersion).filter(
                FormulationVersion.parent_version_id.is_(None)
            )
            if name:
                query = query.filter(FormulationVersion.name == name)
            if domain:
                query = query.filter(FormulationVersion.domain == domain)
            if project_id:
                if include_unscoped:
                    # Versions saved before any project was selected carry a
                    # NULL project_id; they are global, not another project's,
                    # so a project-scoped list must still include them.
                    query = query.filter(or_(FormulationVersion.project_id == project_id,
                                             FormulationVersion.project_id.is_(None)))
                else:
                    query = query.filter(FormulationVersion.project_id == project_id)
            rows = (
                query.order_by(FormulationVersion.created_at.desc()).limit(limit).all()
            )
            return [r.lineage_id for r in rows]

    def ancestry(self, version_id: str) -> list:
        """Walk parent links back to the root — the path this revision took.

        With branching, the lineage list is not a single line, so "how did we
        get here" needs the actual chain rather than everything sharing the id.
        """
        from ..db.models import FormulationVersion

        chain: list = []
        seen: set[str] = set()
        with self._session_factory() as session:
            current = session.get(FormulationVersion, version_id)
            while current is not None and current.id not in seen:
                seen.add(current.id)
                chain.append(current)
                if not current.parent_version_id:
                    break
                current = session.get(FormulationVersion, current.parent_version_id)
        return list(reversed(chain))

    def diff_versions(self, from_id: str, to_id: str) -> VersionDiff | None:
        before, after = self.get(from_id), self.get(to_id)
        if before is None or after is None:
            return None
        diff = diff_snapshots(
            before.snapshot or {},
            after.snapshot or {},
            from_version=before.version,
            to_version=after.version,
        )
        diff.change_summary = after.change_summary or describe_diff(diff)
        return diff

    def count(self) -> int:
        from ..db.models import FormulationVersion

        with self._session_factory() as session:
            return int(session.query(func.count(FormulationVersion.id)).scalar() or 0)


_store: FormulationHistoryStore | None = None


def get_history_store() -> FormulationHistoryStore:
    # The session factory is rebuilt when FORMUNEX_DB_URL changes (see
    # ``_default_pair``). A store bound to the first factory would keep
    # writing to the old database — in the full suite that made saves
    # land in an earlier test's tmp DB (0 rows in the test's own DB).
    # Rebuild when the factory identity changes; in production the factory
    # never changes, so this stays a single store.
    global _store
    from ..db.database import default_session_factory

    factory = default_session_factory()
    if _store is None or _store._session_factory is not factory:
        _store = FormulationHistoryStore(factory)
    return _store
