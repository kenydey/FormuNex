"""Celery application (legacy / optional).

The API executes async jobs via ``TaskManager`` in ``tasks.py``; Celery is only
needed when running the optional ``worker`` service (``--profile celery``).

Configured to use Redis as broker/result backend when reachable.
``FORMUNEX_CELERY_EAGER`` default **False** → ``task_always_eager=False``
(tasks go to a real worker + Redis). Offline tests/CI opt in with
``FORMUNEX_CELERY_EAGER=true`` so jobs run in-process (see ``tests/conftest.py``).
Eager is for local/CI only — production must keep it false.
"""
from __future__ import annotations

from celery import Celery

from .. import redis_compat
from ..config import get_settings

try:
    # Restore UI-saved settings (secrets / LLM runtime / feature flags) before
    # the worker caches Settings, mirroring the API's lifespan bootstrap.
    from ..services.secrets_store import apply_persisted_ui_settings

    apply_persisted_ui_settings()
except Exception:  # pragma: no cover - never block worker boot on this
    pass

settings = get_settings()

# Audit W-P1-2: with acks_late, the Redis broker redelivers a message whose
# visibility timeout expires while the task is still running — kombu's
# default is 3600s, far below the 18000s hard time limit, so every task
# running over an hour was executed a second time concurrently. The
# visibility timeout must exceed the longest a task may legitimately run:
# the configured soft/hard limits and every registered task's own
# time-limit override, plus a margin for the hard-limit kill and ack.
# Derived, never a literal, so raising a limit in config (or a task
# override) raises this with it. Trade-off: a worker that dies mid-task
# now waits this long for broker redelivery; outbox recovery
# (recover_stalled) remains the primary path for outbox tasks.
_VISIBILITY_MARGIN_S = 3600


def visibility_timeout_s(hard_limit_s, soft_limit_s, task_time_limits=()) -> int:
    """Broker visibility timeout derived from the task time limits."""
    longest = max(
        [int(hard_limit_s or 0), int(soft_limit_s or 0)]
        + [int(limit or 0) for limit in task_time_limits]
    )
    return longest + _VISIBILITY_MARGIN_S

# The protocol is named explicitly on every Redis connection (app/redis_compat.py): redis-py 8 opens with RESP3 (`HELLO 3`),
# which Redis < 6 - the Windows ports, Ubuntu 20.04 - answers with "unknown command". The result backend reads it from its URL;
# kombu has no such option, so the broker goes through a transport that adds it.
celery_app = Celery(
    "formunex",
    broker=settings.redis_url,
    backend=redis_compat.with_protocol(settings.redis_url),
)
if redis_compat.uses_url_protocol(settings.redis_url):
    celery_app.conf.broker_transport = "app.worker.kombu_resp2:Transport"
celery_app.conf.update(
    task_always_eager=settings.celery_eager,
    task_eager_propagates=True,
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    task_track_started=True,
    # Broker hiccup at boot must retry, never kill the worker before ready
    # (explicit: the unset default is deprecated and version-dependent).
    broker_connection_retry_on_startup=True,
    # P1 #28: ack after success so a killed worker redelivers in-flight work;
    # prefetch=1 avoids hoarding long DOE/KB jobs onto one busy child.
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    # Was 600 / 900 (10 / 15 min), which killed every large knowledge-base
    # build. The rest of the stack had already been told these runs may take as
    # long as they take — no client wall-clock limit, a 6 h SSE deadline,
    # kb_ingest_max_docs=0 — so the executor was the one layer still enforcing
    # a limit nobody else believed in, and the UI sat watching a task Celery had
    # already killed. See config.celery_soft_time_limit_s for the ordering rule.
    task_soft_time_limit=settings.celery_soft_time_limit_s,
    task_time_limit=settings.celery_hard_time_limit_s,
    result_expires=86400,
)

# ── 任务队列拆分（开发方案 §4.6） ──────────────────────────────────────────
# 入库 / 寻优 / 渲染 / 法规 / 默认 5 个队列 + molscribe（已有专用 worker）。
# 分发全部走 .delay()（无显式 queue），路由由这里的 task_routes 决定。
# render / regulatory 目前没有 Celery 任务（PLM 文档同步生成、PubChem 同步
# 补充），队列先声明预留，后续任务接入时只需在这里加一行路由。
from kombu import Exchange, Queue

celery_app.conf.task_queues = (
    Queue("default", Exchange("default"), routing_key="default"),
    Queue("ingest", Exchange("ingest"), routing_key="ingest"),
    Queue("optimize", Exchange("optimize"), routing_key="optimize"),
    Queue("render", Exchange("render"), routing_key="render"),
    Queue("regulatory", Exchange("regulatory"), routing_key="regulatory"),
    Queue("molscribe", Exchange("molscribe"), routing_key="molscribe"),
)
celery_app.conf.task_default_queue = "default"
celery_app.conf.task_routes = {
    # ingest（入库）
    "formunex.kb_ingest": {"queue": "ingest"},
    "formunex.file_ingest": {"queue": "ingest"},
    "formunex.kb_reparse": {"queue": "ingest"},
    "formunex.fulltext_retry": {"queue": "ingest"},
    "formunex.chunk_quality_sample": {"queue": "ingest"},
    # optimize（寻优 / 推荐 / 闭环）
    "formunex.optimize": {"queue": "optimize"},
    "formunex.recommend": {"queue": "optimize"},
    "formunex.loop": {"queue": "optimize"},
    "formunex.doe_cycle": {"queue": "optimize"},
    "formunex.inverse_design": {"queue": "optimize"},
    "formunex.screening": {"queue": "optimize"},
    # molscribe（已有专用 worker，显式路由，防落入 default）
    "formunex.molscribe_recognize": {"queue": "molscribe"},
    # render / regulatory：预留，暂无任务。其它任务（search / deep_research /
    # topic_sweep / wiki / kg / deps_install / noop）走 default。
}

# ── Celery Beat 主题雷达(P2, 2026-09-05; 2026-10-03 改为设置驱动) ───────────────
# FORMUNEX_TOPIC_RADAR_ENABLED + FORMUNEX_TOPIC_RADAR_TOPICS（JSON 数组）生成计划，
# 见 worker/topic_radar.py。只有 beat 进程运行时才会触发（compose: --profile radar）；
# 手动触发一次用 POST /api/search/topic-sweep。
from datetime import timedelta

from .topic_radar import build_beat_schedule

_beat_schedule = build_beat_schedule(settings)
# P2-8: chunk 质量抽检每天 1 次（需 beat 进程运行）
_beat_schedule["chunk-quality-daily"] = {
    "task": "formunex.chunk_quality_sample",
    "schedule": timedelta(hours=24),
    "args": (20,),
}
celery_app.conf.beat_schedule = _beat_schedule

# Register Celery tasks on import.
import app.worker.tasks  # noqa: F401

# W-P1-2: set after task registration so per-task time-limit overrides
# (kg_relations_rebuild 7200s is the longest) feed the derivation; no
# broker connection is made during import, so producers and workers only
# ever see the derived value.
celery_app.conf.broker_transport_options = {
    "visibility_timeout": visibility_timeout_s(
        settings.celery_hard_time_limit_s,
        settings.celery_soft_time_limit_s,
        [
            limit
            for task in celery_app.tasks.values()
            for limit in (task.time_limit, task.soft_time_limit)
        ],
    )
}

# ── OCSR prewarm ───────────────────────────────────────────────────────────
# MolScribe 跑在独立 venv 的 worker 里；`import` 即加载模型（~35s），否则会落在首个
# recognize 任务上超时。仅 molscribe worker（可 import MolScribe）预热；主 worker 不加载。
from celery.signals import worker_process_init


@worker_process_init.connect
def _prewarm_ocsr(**kwargs):  # pragma: no cover - runs in the molscribe worker
    # Prewarm must never block boot: solo pool fires worker_process_init
    # synchronously before "ready.", so even the import is guarded.
    try:
        from ..services import ocsr

        if ocsr.molscribe_available():
            ocsr.prewarm_molscribe()
    except Exception:  # noqa: BLE001 - prewarm is best-effort by design
        pass


@worker_process_init.connect
def _prewarm_predictor(**kwargs):  # pragma: no cover - runs in worker processes
    # R4 (2026-09-04): DOE/loop 任务跑在 worker, 首个 predict 冷启动实测
    # 9-29s(thermo 数据库初始化 + rdkit)——worker_process_init 在 prefork
    # 子进程启动时触发, 预热前置使任务内的首个 predict 不付数据库初始化。
    # 幂等 + 失败静默(warm_predict 内部 guard/try)。
    try:
        from ..services.predictor import warm_predict

        warm_predict()
    except Exception:  # noqa: BLE001 - prewarm is best-effort by design
        pass
