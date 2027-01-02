"""Minimal MCP stdio client (Phase 4b) — list/call tools, read-only bias.

Protocol subset: initialize → tools/list → tools/call over newline JSON-RPC.
Disabled unless ``mcp_client_enabled``. Fail-open on errors.

W5-5: 单 server 单连接缓存（_acquire_session）+ 配置 generation 屏障 +
并发创建去重；失败分类上报（error_kind）；日志/错误上报前 stderr 脱敏。
"""
from __future__ import annotations

import collections
import hashlib
import json
import logging
import os
import queue
import re
import subprocess
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

# W0 (2026-10-27): write classification is NO LONGER a name wordlist. The old
# ``_WRITEISH`` substring match both missed destructive tools (purge, truncate,
# drop, rename, publish, ...) and misfired on read-only names containing "run".
# Classification now follows the tool's own metadata (MCP ``annotations``):
# ``readOnlyHint=true`` is read; ``destructiveHint=true`` (or an explicit
# ``readOnlyHint=false``) is write; anything undeclared — no descriptor, no
# annotations, no hints — is write-class by default (default-deny: it needs an
# explicit session grant and never executes freely).
_TOOL_ANNOTATIONS_KEY = "annotations"


# ---------------------------------------------------------------------------
# W5-5: secret redaction（日志/错误上报前过滤疑似密钥）
# 模式复刻 agent_memory._SECRET_PATTERNS（该文件注明 kept local on purpose）
# ---------------------------------------------------------------------------

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"sk-[A-Za-z0-9]{8,}",  # OpenAI-style keys
        r"AKIA[0-9A-Z]{16}",  # AWS access key id
        r"github_pat_[A-Za-z0-9_]+",
        r"gh[pousr]_[A-Za-z0-9]+",
        r"xox[bap]-",
        r"password\s*[:=]\s*\S+",
        r"passwd\s*[:=]\s*\S+",
        r"api[_-]?key\s*[:=]\s*\S+",
        r"secret\s*[:=]\s*\S+",
        r"token\s*[:=]\s*\S+",
    )
)

_REDACTED = "[REDACTED]"


def _redact_secrets(text: str | None) -> str:
    """替换疑似密钥模式；先脱敏后截断，避免密钥横跨截断边界。"""
    redacted = str(text or "")
    for pat in _SECRET_PATTERNS:
        redacted = pat.sub(_REDACTED, redacted)
    return redacted


# ---------------------------------------------------------------------------
# W5-5: 失败分类
# ---------------------------------------------------------------------------


class _MCPError(Exception):
    """带分类的 MCP 错误。kind ∈ {timeout, protocol, process_crash, unknown}。"""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


class _MCPProcessCrash(_MCPError):
    """子进程崩溃：可重试（_call_once 会先逐出旧连接，重试时重建）。"""

    def __init__(self, message: str) -> None:
        super().__init__("process_crash", message)


# 可重试异常：超时/连接 + 进程崩溃
_RETRYABLE: tuple[type[BaseException], ...] = (
    TimeoutError,
    ConnectionError,
    _MCPProcessCrash,
)


def _classify_error(exc: BaseException) -> str:
    """失败分类：timeout / protocol / process_crash / unknown。"""
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, _MCPError):
        return exc.kind
    if isinstance(exc, (ConnectionError, OSError)):
        # broken pipe / 读写失败多为进程已死
        return "process_crash"
    return "unknown"


def _prefs_servers() -> list[dict[str, Any]]:
    from .skills_store import load_prefs

    return list(load_prefs().get("mcp_servers") or [])


def list_mcp_servers() -> list[dict[str, Any]]:
    return _prefs_servers()


def save_mcp_servers(
    servers: list[dict[str, Any]], *, bless_ids: set[str] | None = None
) -> list[dict[str, Any]]:
    """Save the MCP server list, stamping stdio provenance.

    Stage 2 / SR-009: a stdio server spawns a local process as the API
    user, so only servers an admin explicitly configured may use stdio
    (SEC-06: connector-admin power must not silently equal host RCE).
    ``bless_ids`` names the servers this write explicitly approves —
    the PUT /mcp full replace blesses every entry it carries, an import
    confirm blesses only the imported ids; any other re-save (toggle,
    delete) preserves each entry's existing flag. Entries without the
    flag — legacy rows, hand-edited prefs, anything else that lands in
    the file — are refused at spawn time until an admin re-saves them
    through PUT /mcp. Client-supplied ``admin_preset`` values are never
    trusted: the flag is decided here, from the caller's bless set and
    the stored rows.
    """
    from .skills_store import save_prefs

    existing = {
        str(s.get("id")): s
        for s in _prefs_servers()
        if isinstance(s, dict) and s.get("id")
    }
    cleaned: list[dict[str, Any]] = []
    for s in servers:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("id") or "").strip()
        cmd = s.get("command")
        if not sid or not cmd:
            continue
        if bless_ids is not None and sid in bless_ids:
            preset = True
        else:
            preset = bool(existing.get(sid, {}).get("admin_preset"))
        # Stage 5 / SR-084: the readonly-tool allowlist is admin
        # configuration, like admin_preset. An incoming entry that carries
        # the key replaces it (an empty list clears it); an entry without
        # the key (toggle / delete re-saves, imports) keeps the stored one.
        if "readonly_tool_allowlist" in s:
            allowlist = [str(t) for t in (s.get("readonly_tool_allowlist") or [])]
        else:
            allowlist = [str(t) for t in (existing.get(sid, {}).get("readonly_tool_allowlist") or [])]
        cleaned.append(
            {
                "id": sid,
                "command": str(cmd),
                "args": list(s.get("args") or []),
                "enabled": bool(s.get("enabled", True)),
                "env": dict(s.get("env") or {}),
                "transport": str(s.get("transport") or "stdio"),
                "admin_preset": preset,
                "readonly_tool_allowlist": allowlist,
            }
        )
    save_prefs({"mcp_servers": cleaned})
    return cleaned


def classify_tool(tool_name: str, annotations: dict | None = None) -> str:
    """Classify a tool from its metadata: "read", "write", or "unknown".

    ``readOnlyHint=true`` → read. ``destructiveHint=true`` or an explicit
    ``readOnlyHint=false`` → write. Anything else (no annotations, no hints)
    → unknown, which callers treat as write-class (default-deny).
    """
    ann = annotations if isinstance(annotations, dict) else {}
    if ann.get("readOnlyHint") is True:
        return "read"
    if ann.get("destructiveHint") is True or ann.get("readOnlyHint") is False:
        return "write"
    return "unknown"


def is_writeish_tool(tool_name: str, annotations: dict | None = None) -> bool:
    """True when the tool needs a session grant: write, or undeclared.

    Kept under its old name for the chat path; the semantics changed in W0 from
    "name looks write-like" to "not provably read-only from metadata".
    """
    return classify_tool(tool_name, annotations) != "read"


# Stage 5 / SR-084: name fragments that mark a tool as file / database /
# execution surface, independent of what the server *claims* in its
# annotations. A compromised server can lie about readOnlyHint; it cannot
# lie about its tool names without renaming the tools its clients use.
_SENSITIVE_TOOL_FRAGMENTS = (
    # "path" is deliberately absent: it false-positives on biology
    # "pathway" tools, which are not file surface.
    "file", "directory", "filesystem", "disk",
    "sql", "database", "db", "sqlite", "postgres", "mysql", "mongo", "redis",
    "write", "delete", "create", "update", "insert", "drop", "remove",
    "exec", "shell",
)


def is_high_sensitivity_server(descriptors: list[dict] | None) -> bool:
    """True when a server's tool set marks it high-sensitivity (SR-084).

    Default口径: any tool that is not provably read-only from its
    annotations (write or undeclared), or any tool whose name exposes
    file / database / execution surface. ``None`` (unlistable server)
    is not high-sensitivity here — that path is already denied by the
    writeish check, which treats undeclared as write-class.
    """
    if not descriptors:
        return False
    for t in descriptors:
        if not isinstance(t, dict):
            continue
        name = str(t.get("name") or "")
        ann = t.get("annotations") if isinstance(t.get("annotations"), dict) else {}
        if classify_tool(name, ann) != "read":
            return True
        lowered = name.lower()
        if any(frag in lowered for frag in _SENSITIVE_TOOL_FRAGMENTS):
            return True
    return False


def _sleep(seconds: float) -> None:
    """sleep 的薄封装，便于测试替换。"""
    time.sleep(seconds)


def _retry_params(settings: Any = None) -> tuple[int, float]:
    """读取重试配置；settings 缺失或读取失败时用保守默认值。"""
    candidates: list[Any] = []
    if settings is not None:
        candidates.append(settings)
    else:
        try:
            from ..config import get_settings

            candidates.append(get_settings())
        except Exception:  # noqa: BLE001
            pass
    for s in candidates:
        try:
            retries = s.mcp_tool_retries
            backoff_s = s.mcp_retry_backoff_s
            return (
                max(0, int(retries) if retries is not None else 2),
                max(0.0, float(backoff_s) if backoff_s is not None else 0.5),
            )
        except (AttributeError, TypeError, ValueError):  # noqa: BLE001 — a partial/duck-typed settings object
            continue
    return 2, 0.5


def _with_retry(
    fn,
    *,
    retries: int = 2,
    backoff_s: float = 0.5,
    retry_on: tuple[type[BaseException], ...] = (TimeoutError, ConnectionError),
):
    """带指数退避的重试：仅 retry_on 类错误（超时/连接）重试。

    退避序列为 backoff_s * 3**attempt（默认 0.5s → 1.5s）。
    业务错误（如 JSON-RPC error → RuntimeError）直接抛出，不重试。
    重试耗尽后抛出最后一次异常，由调用方转为 fail-open 的 error 返回。
    """
    attempt = 0
    while True:
        try:
            return fn()
        except retry_on as exc:
            if attempt >= retries:
                raise
            delay = backoff_s * (3**attempt)
            logger.warning(
                "MCP 调用失败，%.1fs 后第 %d/%d 次重试：%s",
                delay,
                attempt + 1,
                retries,
                _redact_secrets(str(exc))[:300],
            )
            _sleep(delay)
            attempt += 1


# reader 线程 → 等待队列的"连接死亡"哨兵（stdout EOF/读异常时投递）。
_EOF: Any = object()


# Audit 08 P1-1: a stdio MCP server is third-party code; inheriting the
# whole process environment handed it every FORMUNEX_* API key and the JWT
# secret. The child gets only what a runtime needs to start (PATH/HOME/
# locale/temp + Windows essentials) plus the server's explicitly configured
# ``env`` — anything else (proxy, CA bundle, vendor keys) must be named in
# that server's config, where the admin can see it.
_CHILD_ENV_ALLOWLIST = (
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR",
    "USER", "LOGNAME",
    # Windows: process creation / DLL lookup break without these.
    "SystemRoot", "windir", "PATHEXT", "COMSPEC", "TEMP", "TMP",
    "APPDATA", "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMDATA",
    "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
)


def _child_env(configured: dict[str, Any] | None) -> dict[str, str]:
    env = {k: os.environ[k] for k in _CHILD_ENV_ALLOWLIST if k in os.environ}
    env.update({k: str(v) for k, v in (configured or {}).items()})
    return env


class _StdioSession:
    # B-5 修复（2026-09-28）：_request 的 timeout 原先形同虚设——阻塞式
    # stdout.readline() 在子进程不输出换行时永久阻塞，且全程持有 _lock，
    # 同一 session 的其他请求一并饿死。现改为：
    #   - 独立 daemon reader 线程阻塞读 stdout，按响应 id 路由到各请求的队列；
    #   - _request 只在队列上按剩余时间 queue.get(timeout=...)，锁只保护
    #     写操作 + id 分配 + pending 注册，不覆盖等待；
    #   - 超时后从 pending 摘除该请求（迟到响应被 reader 丢弃），调用方
    #     不再永久阻塞；stdout EOF 时 reader 唤醒所有等待者报连接死亡。

    def __init__(self, command: str, args: list[str], env: dict[str, str] | None = None):
        self.command = command
        self.args = args
        self.env = env or {}
        self._proc: subprocess.Popen | None = None
        self._id = 0
        self._lock = threading.Lock()
        self._started = False
        self._pending: dict[int, queue.SimpleQueue] = {}
        self._reader: threading.Thread | None = None
        # stderr is drained continuously: a server that logs more than the pipe buffer (~64 KB)
        # would otherwise block on its next stderr write and stop answering. Only the tail is kept
        # for error messages.
        self._stderr_buf: collections.deque[str] = collections.deque()
        self._stderr_len = 0
        self._stderr_drain: threading.Thread | None = None

    def start(self, timeout_s: float = 8.0) -> None:
        env = _child_env(self.env)
        self._proc = subprocess.Popen(
            [self.command, *self.args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            bufsize=1,
        )
        self._start_stderr_drain()
        self._start_reader()
        self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "formunex", "version": "1.0"},
            },
            timeout_s=timeout_s,
        )
        # notifications/initialized (no id)
        self._notify("notifications/initialized", {})
        self._started = True

    def _start_reader(self) -> None:
        """启动 stdout reader 线程（幂等：已有存活 reader 则不重复启动）。"""
        if self._reader is not None and self._reader.is_alive():
            return
        t = threading.Thread(
            target=self._reader_loop,
            name=f"mcp-reader-{self.command}",
            daemon=True,
        )
        self._reader = t
        t.start()

    _STDERR_KEEP = 8192

    def _start_stderr_drain(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        stderr = proc.stderr

        def drain() -> None:
            try:
                for chunk in iter(lambda: stderr.read(1024), ""):
                    with self._lock:
                        self._stderr_buf.append(chunk)
                        self._stderr_len += len(chunk)
                        while self._stderr_len - len(self._stderr_buf[0]) >= self._STDERR_KEEP:
                            self._stderr_len -= len(self._stderr_buf.popleft())
            except (OSError, ValueError):
                pass  # pipe closed by close()

        t = threading.Thread(target=drain, name=f"mcp-stderr-{self.command}", daemon=True)
        self._stderr_drain = t
        t.start()

    def _reader_loop(self) -> None:
        """阻塞读 stdout 行，按 id 路由到各请求的等待队列。

        EOF/异常时用 _EOF 哨兵唤醒所有等待者（按连接死亡处理），
        迟到（已超时摘除）的响应直接丢弃。
        """
        proc = self._proc
        stdout = proc.stdout if proc is not None else None
        try:
            while True:
                line = stdout.readline() if stdout is not None else ""
                if not line:
                    break  # EOF：server 退出/管道断开
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue  # 非 JSON 行（如 server 日志混入 stdout）跳过
                msg_id = msg.get("id")
                with self._lock:
                    target = self._pending.get(msg_id)
                if target is not None:
                    target.put(msg)
                # 无匹配（无 id / 请求已超时摘除）→ 丢弃，不阻塞他人
        except Exception:  # noqa: BLE001
            logger.debug("MCP reader loop 异常退出", exc_info=True)
        finally:
            with self._lock:
                pending = list(self._pending.values())
                self._pending.clear()
            for q in pending:
                q.put(_EOF)

    def alive(self) -> bool:
        """连接是否可用：已成功启动、未关闭、进程未退出。"""
        if not self._started:
            return False
        proc = self._proc
        return proc is None or proc.poll() is None

    def close(self) -> None:
        proc, reader, drain = self._proc, self._reader, self._stderr_drain
        self._proc = None
        self._reader = None
        self._stderr_drain = None
        self._started = False
        # 先唤醒所有等待中的请求（按连接死亡处理），再回收进程/线程
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for q in pending:
            q.put(_EOF)
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except Exception:  # noqa: BLE001
                        proc.kill()
            except Exception:  # noqa: BLE001
                pass
        for t in (reader, drain):
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(timeout=2)
        if proc is not None:
            # A pipe whose reader thread is still blocked (a grandchild, e.g. under npx, can hold
            # it open) is left to that daemon thread: closing it would wait on the reader's lock.
            for pipe, t in ((proc.stdin, None), (proc.stdout, reader), (proc.stderr, drain)):
                if pipe is None or (t is not None and t.is_alive()):
                    continue
                try:
                    pipe.close()
                except Exception:  # noqa: BLE001
                    pass

    def _stderr_tail(self, limit: int = 500) -> str:
        """进程已死时返回 stderr 末尾（脱敏后）。

        stderr 由 drain 线程持续读取；限时等它读完残留（避免卡在"stdout 已 EOF
        但 stderr 写端尚未关闭"的极窄窗口上）。
        """
        drain = self._stderr_drain
        if drain is not None and drain is not threading.current_thread():
            drain.join(timeout=0.5)
        with self._lock:
            data = "".join(self._stderr_buf)
        tail = _redact_secrets(data[-limit:]).strip()
        return f"; stderr: {tail}" if tail else ""

    def _notify(self, method: str, params: dict) -> None:
        if not self._proc or not self._proc.stdin:
            return
        line = json.dumps({"jsonrpc": "2.0", "method": method, "params": params})
        self._proc.stdin.write(line + "\n")
        self._proc.stdin.flush()

    def _request(self, method: str, params: dict, *, timeout_s: float = 8.0) -> Any:
        if not self._proc or not self._proc.stdin or not self._proc.stdout:
            raise _MCPError("protocol", "MCP process not started")
        reader = self._reader
        if reader is None or not reader.is_alive():
            raise _MCPProcessCrash(f"MCP reader dead on {method}")
        # 锁只保护：id 分配 + pending 注册 + stdin 写（防交错），不覆盖等待
        with self._lock:
            self._id += 1
            req_id = self._id
            waiter: queue.SimpleQueue = queue.SimpleQueue()
            self._pending[req_id] = waiter
            payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
            try:
                self._proc.stdin.write(json.dumps(payload) + "\n")
                self._proc.stdin.flush()
            except (OSError, ValueError) as exc:
                self._pending.pop(req_id, None)
                raise _MCPProcessCrash(
                    f"MCP write failed on {method}: {exc}"
                ) from exc
        deadline = time.time() + timeout_s
        try:
            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise TimeoutError(f"MCP timeout on {method}")
                try:
                    msg = waiter.get(timeout=remaining)
                except queue.Empty:
                    raise TimeoutError(f"MCP timeout on {method}")
                if msg is _EOF:
                    # stdout 已 EOF：server 正在退出/已退出。注意 poll() 在此
                    # 时可能因内核调度延迟仍返回 None（实测可达数十 ms），不能
                    # 以它为准 —— EOF 本身就是连接死亡的权威证据。
                    proc = self._proc
                    code = proc.poll() if proc is not None else None
                    raise _MCPProcessCrash(
                        f"MCP connection lost (stdout EOF) on {method}"
                        + (f" (exit code={code})" if code is not None else "")
                        + self._stderr_tail()
                    )
                if "error" in msg:
                    raise _MCPError(
                        "protocol",
                        f"json-rpc error on {method}: {msg['error']}"[:300],
                    )
                return msg.get("result")
        finally:
            # 超时/异常/正常返回后摘除：迟到响应会被 reader 丢弃，不再阻塞调用方
            with self._lock:
                self._pending.pop(req_id, None)


# ---------------------------------------------------------------------------
# W5-5: 连接缓存（单 server 单 session）+ generation 屏障 + 并发去重
# ---------------------------------------------------------------------------

_CLIENT_CACHE: dict[str, dict[str, Any]] = {}
_CLIENT_LOCK = threading.Lock()
_CONFIG_GENERATIONS: dict[str, int] = {}
_CREATING: Any = object()  # 占位：已有线程正在创建该 server 的连接
# B-12：shutdown 标记。shutdown_all_sessions() 置位后 _acquire_session 拒绝
# 重建连接（防止关闭后迟到的创建者复活 session）；_reset_client_cache 清零
# （测试隔离用）。
_MCP_SHUTDOWN = False


def shutdown_all_sessions() -> None:
    """B-12：关闭全部缓存的 MCP session（lifespan shutdown 调用）。

    关闭 client 缓存、terminate 子进程、join reader 线程。
    幂等；单个 session 关闭失败不阻断其余（异常安全）。
    """
    global _MCP_SHUTDOWN
    with _CLIENT_LOCK:
        entries = [e for e in _CLIENT_CACHE.values() if e is not _CREATING]
        _CLIENT_CACHE.clear()
        _CONFIG_GENERATIONS.clear()
        _MCP_SHUTDOWN = True
    for entry in entries:
        try:
            sess = entry.get("session")
            if sess is not None:
                sess.close()
        except Exception:  # noqa: BLE001
            logger.exception("MCP shutdown: 关闭 session 失败（已忽略，继续其余）")


def _server_config_digest(server: dict[str, Any]) -> str:
    """server 配置摘要：command/args/env/transport 任一变化即视为新配置。"""
    canonical = json.dumps(
        {
            "command": server.get("command"),
            "args": list(server.get("args") or []),
            "env": dict(server.get("env") or {}),
            "transport": server.get("transport") or "stdio",
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _close_quietly(sess: _StdioSession | None) -> None:
    if sess is None:
        return
    try:
        sess.close()
    except Exception:  # noqa: BLE001
        pass


def _reset_client_cache() -> None:
    """清空连接缓存并重置 generation（测试隔离用；生产不调用）。

    同时清除 shutdown 标记，保证测试间隔离。
    """
    global _MCP_SHUTDOWN
    with _CLIENT_LOCK:
        for entry in _CLIENT_CACHE.values():
            if entry is not _CREATING:
                _close_quietly(entry.get("session"))
        _CLIENT_CACHE.clear()
        _CONFIG_GENERATIONS.clear()
        _MCP_SHUTDOWN = False


def _cache_info() -> dict[str, dict[str, Any]]:
    """缓存自检：{server_id: {generation, digest, alive}}。"""
    with _CLIENT_LOCK:
        return {
            sid: {
                "generation": entry["generation"],
                "digest": entry["digest"],
                "alive": entry["session"].alive(),
            }
            for sid, entry in _CLIENT_CACHE.items()
            if entry is not _CREATING
        }


def _invalidate_session(server_id: str) -> None:
    """逐出缓存（崩溃/失效时调用；下次调用重建）。generation 不变。"""
    to_close: _StdioSession | None = None
    with _CLIENT_LOCK:
        entry = _CLIENT_CACHE.pop(server_id, None)
        if entry is not None and entry is not _CREATING:
            to_close = entry.get("session")
    _close_quietly(to_close)


def _acquire_session(server: dict[str, Any], *, timeout_s: float = 8.0) -> _StdioSession:
    """获取 server 的缓存 session：命中且 alive 直接复用，否则单例创建。

    - 配置 digest 变化 → 旧 session 失效：generation 递增（屏障），关闭旧连接后重建。
    - 已死连接同样失效重建。
    - 并发创建去重：首个线程创建，其余等待后复用同一在途连接。
    """
    server_id = str(server.get("id") or "")
    if not server_id:
        raise _MCPError("protocol", "server id missing")
    if _MCP_SHUTDOWN:
        # B-12：shutdown 后拒绝重建，防止迟到创建者复活 session
        raise _MCPError("protocol", "MCP client shut down")
    # Stage 2 / SR-009: stdio spawns a local process — the single choke
    # point for every spawn. Only admin-preset servers may run; anything
    # else (legacy, hand-edited, or otherwise unblessed prefs rows) is
    # refused here, before any subprocess exists. probe_server converts
    # this into {ok: False} via its catch-all; callers see _MCPError.
    if not server.get("admin_preset"):
        raise _MCPError(
            "protocol",
            f"MCP server '{server_id}' is not admin-preset; stdio refused "
            "(re-save it through PUT /api/connectors/mcp)",
        )
    digest = _server_config_digest(server)
    to_close: _StdioSession | None = None
    wait = False
    with _CLIENT_LOCK:
        entry = _CLIENT_CACHE.get(server_id)
        if entry is not None and entry is not _CREATING:
            sess = entry["session"]
            if entry.get("digest") == digest and sess.alive():
                return sess
            # 配置变更或连接已死 → generation 屏障：旧代失效
            _CONFIG_GENERATIONS[server_id] = _CONFIG_GENERATIONS.get(server_id, 0) + 1
            to_close = sess
            del _CLIENT_CACHE[server_id]
            entry = None
        if entry is _CREATING:
            wait = True  # 别的线程正在创建 → 等待复用
        else:
            _CLIENT_CACHE[server_id] = _CREATING
    _close_quietly(to_close)

    if wait:
        # 并发去重：等待创建者完成（时限 timeout_s + 5s，超时则自己接手）
        deadline = time.time() + timeout_s + 5.0
        while time.time() < deadline:
            _sleep(0.05)
            with _CLIENT_LOCK:
                entry = _CLIENT_CACHE.get(server_id)
            if entry is None:
                break  # 创建者失败已清理 → 自己接手
            if entry is _CREATING:
                continue
            sess = entry["session"]
            if entry.get("digest") == digest and sess.alive():
                return sess
            break  # 期间失效 → 自己接手
        return _acquire_session(server, timeout_s=timeout_s)

    # 创建者路径：start 可能阻塞（≤ timeout_s），全程不持全局锁
    generation = _CONFIG_GENERATIONS.get(server_id, 0)
    sess = _StdioSession(
        server["command"], list(server.get("args") or []), server.get("env")
    )
    try:
        sess.start(timeout_s=timeout_s)
    except Exception:
        _close_quietly(sess)  # a failed handshake must not leave the server process running
        with _CLIENT_LOCK:
            if _CLIENT_CACHE.get(server_id) is _CREATING:
                del _CLIENT_CACHE[server_id]
        raise
    with _CLIENT_LOCK:
        if (
            _CLIENT_CACHE.get(server_id) is _CREATING
            and _server_config_digest(server) == digest
        ):
            _CLIENT_CACHE[server_id] = {
                "digest": digest,
                "generation": generation,
                "session": sess,
            }
            return sess
    # 创建期间配置又变了 → 丢弃本次，按新配置重来（generation 屏障）
    _close_quietly(sess)
    return _acquire_session(server, timeout_s=timeout_s)


def probe_server(
    server: dict[str, Any],
    *,
    timeout_s: float = 8.0,
    settings: Any = None,
) -> dict[str, Any]:
    """探测 MCP server，返回完整工具描述符。

    返回 {"ok", "tools", "names", "error"}；tools 为
    [{"name", "description", "inputSchema"}]，names 为纯名称列表（兼容旧调用方）。
    仅超时/连接类错误走指数退避重试（_with_retry），业务错误直接返回 error。
    """
    if (server.get("transport") or "stdio") != "stdio":
        return {
            "ok": False,
            "error": "only stdio transport supported in MVP",
            "tools": [],
            "names": [],
        }
    retries, backoff_s = _retry_params(settings)

    def _probe_once() -> dict[str, Any]:
        sess = _acquire_session(server, timeout_s=timeout_s)
        try:
            result = sess._request("tools/list", {}, timeout_s=timeout_s) or {}
        except Exception as exc:  # noqa: BLE001
            # 进程崩溃 → 逐出缓存，重试时重建新连接
            if _classify_error(exc) == "process_crash":
                _invalidate_session(str(server.get("id") or ""))
            raise
        raw = result.get("tools") if isinstance(result, dict) else []
        descriptors: list[dict[str, Any]] = []
        names: list[str] = []
        for t in raw or []:
            if not isinstance(t, dict) or not t.get("name"):
                continue
            name = str(t["name"])
            names.append(name)
            schema = t.get("inputSchema")
            ann = t.get("annotations")
            descriptors.append(
                {
                    "name": name,
                    "description": str(t.get("description") or ""),
                    "inputSchema": schema if isinstance(schema, dict) else {},
                    # W0: annotations carry the read/write declaration used by
                    # classify_tool; dropping them would force default-deny.
                    "annotations": ann if isinstance(ann, dict) else {},
                }
            )
        return {"ok": True, "tools": descriptors, "names": names, "error": None}

    try:
        return _with_retry(
            _probe_once, retries=retries, backoff_s=backoff_s, retry_on=_RETRYABLE
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "tools": [],
            "names": [],
            "error": _redact_secrets(str(exc))[:300],
            "error_kind": _classify_error(exc),
        }


def get_tool_annotations(
    server_id: str, tool_name: str, *, descriptors: list[dict] | None = None
) -> dict | None:
    """The ``annotations`` of one tool, or None when undeclared / unlistable.

    ``descriptors`` (a tools/list result) avoids a second round trip; otherwise
    the server is probed. None is NOT "read" — callers treat it as write-class.
    """
    tools = descriptors
    if tools is None:
        server = next((s for s in _prefs_servers() if s.get("id") == server_id and s.get("enabled")), None)
        if server is None:
            return None
        probed = probe_server(server)
        if not isinstance(probed, dict) or not probed.get("ok"):
            return None
        tools = probed.get("tools")
    if not tools:
        return None
    for t in tools:
        if isinstance(t, dict) and str(t.get("name")) == tool_name:
            ann = t.get("annotations")
            return ann if isinstance(ann, dict) else {}
    return None


def _approval_gate(
    server_id: str,
    tool_name: str,
    *,
    settings: Any = None,
    arguments: dict[str, Any] | None = None,
    session_id: str | None = None,
    project_id: str | None = None,
) -> dict[str, Any] | None:
    """W2-7 MCP 逐工具审批门禁。返回 None 表示放行，否则返回 error dict。

    flag ``mcp_approval_enabled`` 默认关；审批模块异常时按 ask(deny) 处理，
    绝不让工具在审批崩溃时静默放行。
    """
    enabled = False
    try:
        s = settings
        if s is None:
            from ..config import get_settings

            s = get_settings()
        enabled = s.mcp_approval_enabled
    except Exception:  # noqa: BLE001
        enabled = False
    if not enabled:
        return None
    try:
        from .mcp_approval import evaluate_call

        verdict = evaluate_call(server_id, tool_name, arguments=arguments,
                                session_id=session_id, project_id=project_id)
    except Exception:  # noqa: BLE001
        logger.exception("MCP 审批模块异常，按 ask(deny) 处理：%s/%s", server_id, tool_name)
        return {
            "ok": False,
            "error": "mcp_approval_unavailable",
            "mcp_approval_required": {
                "server_id": server_id,
                "tool_name": tool_name,
            },
        }
    if verdict.get("verdict") == "allow":
        return None
    payload: dict[str, Any] = {
        "ok": False,
        "error": str(verdict.get("reason") or "mcp_approval_denied"),
        "mcp_approval_required": {
            "server_id": server_id,
            "tool_name": tool_name,
        },
    }
    if verdict.get("request_id") is not None:
        payload["mcp_approval_required"]["request_id"] = verdict["request_id"]
    return payload


def call_tool_readonly(
    server_id: str,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    settings: Any = None,
    session_id: str | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Readonly entry point (``POST /api/connectors/mcp/call``).

    Only provably read-only tools (``readOnlyHint=true``) execute here. Write
    tools — and undeclared tools, which default to write-class — are denied
    and must go through the session-granted path.

    Stage 5 / SR-084: annotations are server self-declarations, so a
    compromised server can label a destructive tool read-only and walk
    through this path. On a high-sensitivity server (any write / file /
    database / execution tool in its set) the called tool must *also* be
    on the admin-configured ``readonly_tool_allowlist``; without a list
    the call is denied and the admin must allowlist it explicitly.
    Pure-read servers keep the annotation-only check, unchanged.
    """
    if settings is not None and not settings.mcp_client_enabled:
        return {"ok": False, "error": "mcp_client_enabled is off"}
    server = next((s for s in _prefs_servers() if s.get("id") == server_id and s.get("enabled")), None)
    # One probe, reused for both the annotation check and the
    # sensitivity check; [] (not None) keeps get_tool_annotations from
    # probing a second time when the server is unlistable.
    descriptors: list[dict] = []
    if server is not None:
        probed = probe_server(server)
        if isinstance(probed, dict) and probed.get("ok"):
            descriptors = probed.get("tools") or []
    annotations = get_tool_annotations(server_id, tool_name, descriptors=descriptors)
    if is_writeish_tool(tool_name, annotations):
        return {
            "ok": False,
            "error": f"write-like tool denied: {tool_name}",
            "mcp_permission_required": {
                "server_id": server_id,
                "tool_name": tool_name,
            },
        }
    if server is not None and is_high_sensitivity_server(descriptors):
        allowlist = [str(t) for t in (server.get("readonly_tool_allowlist") or [])]
        if tool_name not in allowlist:
            return {
                "ok": False,
                "error": f"tool not on the server's readonly allowlist: {tool_name}",
                "mcp_permission_required": {
                    "server_id": server_id,
                    "tool_name": tool_name,
                },
            }
    return _call_tool(server_id, tool_name, arguments, settings=settings,
                     is_write=False, session_id=session_id, project_id=project_id)


def call_tool_with_session(
    server_id: str,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    session_id: str | None = None,
    settings: Any = None,
    descriptors: list[dict] | None = None,
    owner_user_id: str | None = None,
) -> dict[str, Any]:
    """Call tool; write-class requires a prior session grant via approve-session.

    Write-class = declared write OR undeclared (default-deny). Read tools skip
    the grant check but still pass the approval gate inside ``_call_tool``.
    ``owner_user_id`` (Stage 0 / SR-006) enforces the grant's owner binding;
    None preserves the legacy unchecked behavior for identity-less callers.
    """
    if settings is not None and not settings.mcp_client_enabled:
        return {"ok": False, "error": "mcp_client_enabled is off"}
    annotations = None
    if descriptors is not None:
        for t in descriptors:
            if isinstance(t, dict) and str(t.get("name")) == tool_name:
                annotations = t.get("annotations") if isinstance(t.get("annotations"), dict) else {}
                break
    else:
        annotations = get_tool_annotations(server_id, tool_name)
    is_write = is_writeish_tool(tool_name, annotations)
    if is_write:
        from .mcp_session_grants import is_granted

        if not session_id or not is_granted(session_id, server_id, tool_name,
                                            owner_user_id=owner_user_id):
            return {
                "ok": False,
                "error": "mcp_permission_required",
                "mcp_permission_required": {
                    "server_id": server_id,
                    "tool_name": tool_name,
                    "session_id": session_id,
                },
            }
    return _call_tool(server_id, tool_name, arguments, settings=settings,
                     is_write=is_write, session_id=session_id)


def _call_tool(
    server_id: str,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    settings: Any = None,
    is_write: bool = False,
    session_id: str | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    gate = _approval_gate(server_id, tool_name, settings=settings, arguments=arguments,
                          session_id=session_id, project_id=project_id)
    if gate is not None:
        return gate
    server = next((s for s in _prefs_servers() if s.get("id") == server_id and s.get("enabled")), None)
    if not server:
        return {"ok": False, "error": "server not found or disabled"}
    # W0: write tools are NEVER retried. A generic MCP server offers no
    # idempotency key and no read-back, so a timeout after server-side
    # execution cannot be distinguished from a never-executed call — a retry
    # would silently re-execute a non-idempotent write. The timeout surfaces
    # as an error and the caller decides; reads keep the configured retries.
    retries, backoff_s = (0, 0.0) if is_write else _retry_params(settings)

    def _call_once() -> Any:
        sess = _acquire_session(server)
        try:
            return sess._request(
                "tools/call",
                {"name": tool_name, "arguments": arguments or {}},
                timeout_s=20.0,
            )
        except Exception as exc:  # noqa: BLE001
            # 进程崩溃 → 逐出缓存，重试时重建新连接
            if _classify_error(exc) == "process_crash":
                _invalidate_session(server_id)
            raise

    try:
        result = _with_retry(
            _call_once, retries=retries, backoff_s=backoff_s, retry_on=_RETRYABLE
        )
        return {"ok": True, "result": result}
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": _redact_secrets(str(exc))[:300],
            "error_kind": _classify_error(exc),
        }
