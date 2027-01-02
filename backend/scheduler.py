import json
import logging
import re
import sqlite3
import threading
import uuid
import time
import os
import signal
import subprocess
import contextvars
import queue
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Any, Literal
from pydantic import BaseModel, Field
from fastapi import FastAPI, HTTPException, Request

import sqlite_runtime
import process_tree

# Context variables for sub-process / execution tracking
current_queue_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("current_queue_id", default=None)
current_scheduler: contextvars.ContextVar[Any | None] = contextvars.ContextVar("current_scheduler", default=None)

DEFAULT_CONCURRENCY = 5
MIN_CONCURRENCY = 1
MAX_CONCURRENCY = 15

TERMINAL_QUEUE_STATUSES = (
    "completed",
    "failed",
    "timeout",
    "cancelled",
    "stopped_dispatch",
    "interrupted",
    "uncertain",
    "cancel_uncertain",
)


class QueueInterrupted(RuntimeError):
    """The runner lost its executor and requires explicit recovery."""


def new_queue_id() -> str:
    return f"q_{uuid.uuid4().hex[:12]}"


def init_scheduler_tables(db_path: Path):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(
        sqlite_runtime.connect(db_path, operation="初始化调度器数据表")
    ) as conn, conn:
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='wb_task';")
        has_wb_task = cursor.fetchone() is not None
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='wb_queue';")
        has_wb_queue = cursor.fetchone() is not None

        if has_wb_task and not has_wb_queue:
            timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            backup_path = db_path.parent / f"{db_path.stem}.pre-s4-{timestamp}.sqlite3"
            with closing(
                sqlite_runtime.connect(backup_path, operation="备份调度器升级前数据库")
            ) as backup_conn, backup_conn:
                conn.backup(backup_conn)
            with closing(
                sqlite_runtime.connect(backup_path, operation="校验调度器升级备份")
            ) as backup_conn, backup_conn:
                c2 = backup_conn.cursor()
                c2.execute("SELECT name FROM sqlite_master WHERE type='table';")
                if not c2.fetchall():
                    raise RuntimeError("Scheduler backup verification failed: empty backup.")

        conn.execute("""
        CREATE TABLE IF NOT EXISTS wb_repo (
            id TEXT PRIMARY KEY,
            root TEXT UNIQUE
        );
        """)
        conn.execute(f"""
        CREATE TABLE IF NOT EXISTS wb_scheduler_config (
            id INTEGER PRIMARY KEY CHECK(id=1),
            max_concurrency INTEGER NOT NULL DEFAULT {DEFAULT_CONCURRENCY},
            updated TEXT NOT NULL
        );
        """)
        now_str = datetime.now(timezone.utc).isoformat()
        conn.execute(f"""
        INSERT OR IGNORE INTO wb_scheduler_config (id, max_concurrency, updated)
        VALUES (1, {DEFAULT_CONCURRENCY}, ?);
        """, (now_str,))

        conn.execute("""
        CREATE TABLE IF NOT EXISTS wb_queue (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            item_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL DEFAULT '',
            repository_id TEXT NOT NULL,
            exclusive_write INTEGER NOT NULL DEFAULT 0,
            lock_key TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            wait_reason TEXT NOT NULL DEFAULT '',
            lease TEXT NOT NULL DEFAULT '',
            pid INTEGER,
            pid_created INTEGER NOT NULL DEFAULT 0,
            cancel_reliable INTEGER NOT NULL DEFAULT 1,
            cancel_requested TEXT NOT NULL DEFAULT '',
            heartbeat TEXT NOT NULL DEFAULT '',
            created TEXT NOT NULL,
            started TEXT NOT NULL DEFAULT '',
            ended TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            request_id TEXT NOT NULL DEFAULT ''
        );
        """)
        queue_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(wb_queue)")
        }
        if "pid_created" not in queue_columns:
            conn.execute(
                "ALTER TABLE wb_queue ADD COLUMN pid_created INTEGER NOT NULL DEFAULT 0"
            )
        if "lock_key" not in queue_columns:
            conn.execute(
                "ALTER TABLE wb_queue ADD COLUMN lock_key TEXT NOT NULL DEFAULT ''"
            )
        conn.execute("CREATE INDEX IF NOT EXISTS wb_queue_status_idx ON wb_queue(status, created);")
        conn.execute("CREATE INDEX IF NOT EXISTS wb_queue_repo_idx ON wb_queue(repository_id, status);")
        conn.execute("CREATE INDEX IF NOT EXISTS wb_queue_lock_idx ON wb_queue(lock_key, status);")
        conn.commit()


class WorkbenchScheduler:
    def __init__(self, db_path: Path, workers: ThreadPoolExecutor, lease: str):
        self.db_path = db_path
        self.workers = workers
        self.lease = lease
        self._lock = threading.RLock()
        self._runners: dict[str, Callable[[], None]] = {}
        self._runner_resolvers: dict[
            str, Callable[[dict], Callable[[], None] | None]
        ] = {}
        self._procs: dict[str, dict] = {}  # queue_id -> {pid, proc, stop_fn, reliable}
        self._active_workers: set[str] = set()
        self._shutting_down = False
        self._closing = False
        self._shutdown_done = False
        self._uncertain_reconciler: threading.Thread | None = None
        self._terminal_listeners: list[Callable[[dict], None]] = []
        self._terminal_callback: Callable[..., None] | None = None
        self._terminal_events: queue.Queue = queue.Queue()
        self._terminal_thread = threading.Thread(
            target=self._run_terminal_listeners,
            name="flowpilot-queue-terminal",
            daemon=True,
        )
        self._terminal_thread.start()
        init_scheduler_tables(db_path)
        self.reconcile_on_startup()

    def wait_idle(self, timeout: float = 5.0) -> bool:
        deadline = time.time() + max(0.0, timeout)
        while time.time() < deadline:
            with self._lock:
                if not self._active_workers:
                    return True
            time.sleep(0.05)
        with self._lock:
            return not self._active_workers

    def add_terminal_listener(self, listener: Callable[[dict], None]):
        with self._lock:
            if listener not in self._terminal_listeners:
                self._terminal_listeners.append(listener)

    def register_runner_resolver(
        self,
        kind: str,
        resolver: Callable[[dict], Callable[[], None] | None],
    ):
        """Recreate a persisted queued runner after a service restart."""
        if not kind or not callable(resolver):
            return
        with self._lock:
            self._runner_resolvers[str(kind)] = resolver

    def set_terminal_callback(self, callback: Callable[..., None] | None):
        with self._lock:
            self._terminal_callback = callback

    def is_queue_active(self, queue_id: str) -> bool:
        with self._lock:
            return queue_id in self._active_workers

    def register_runner_resolver(
        self,
        kind: str,
        resolver: Callable[[dict], Callable[[], None] | None],
    ):
        """Register a safe recovery hook for queued work whose in-memory runner is gone."""
        with self._lock:
            self._runner_resolvers[str(kind or "")] = resolver
        self.dispatch()

    def _run_terminal_listeners(self):
        while True:
            payload = self._terminal_events.get()
            with self._lock:
                callback = self._terminal_callback
                listeners = list(self._terminal_listeners)
            if callback:
                try:
                    callback(
                        str(payload.get("kind") or ""),
                        str(payload.get("item_id") or ""),
                        str(payload.get("id") or ""),
                        str(payload.get("status") or ""),
                        str(payload.get("error") or ""),
                    )
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Failed to run queue terminal callback for %s",
                        payload.get("id"),
                    )
            for listener in listeners:
                try:
                    listener(dict(payload))
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Failed to run queue terminal listener for %s",
                        payload.get("id"),
                    )

    def _notify_terminal(
        self,
        queue_row: dict | None = None,
        kind: str = "",
        item_id: str = "",
        queue_id: str = "",
        status: str = "",
        error: str = "",
    ):
        if self._closing:
            return
        if isinstance(queue_row, dict):
            payload = dict(queue_row)
        else:
            payload = {
                "kind": kind or "",
                "item_id": item_id or "",
                "id": queue_id or "",
                "status": status or "",
                "error": error or "",
            }
        if str(payload.get("status") or "") not in TERMINAL_QUEUE_STATUSES:
            return
        self._terminal_events.put(payload)

    def _terminal_result(self, row) -> dict:
        result = dict(row) if row else {}
        self._notify_terminal(result)
        return result

    def _retry_database(self, operation: Callable[[], Any], attempts: int = 4):
        last_error = None
        for attempt in range(attempts):
            try:
                return operation()
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                code = getattr(exc, "sqlite_errorcode", None)
                busy_codes = {
                    getattr(sqlite3, "SQLITE_BUSY", 5),
                    getattr(sqlite3, "SQLITE_LOCKED", 6),
                }
                if "locked" not in message and "busy" not in message and code not in busy_codes:
                    raise
                last_error = exc
                if attempt + 1 < attempts:
                    time.sleep(0.03 * (2 ** attempt))
        if last_error is not None:
            raise last_error

    def _cleanup_process(self, queue_id: str, *, terminate: bool = False) -> bool:
        with self._lock:
            info = self._procs.get(queue_id)
        if not info:
            return True
        if not terminate:
            with self._lock:
                self._procs.pop(queue_id, None)
            return True
        stop_fn = info.get("stop_fn")
        proc = info.get("proc")
        pid = info.get("pid")
        pid_created = info.get("pid_created") or 0
        stopped = True
        try:
            if stop_fn:
                stop_fn()
        except Exception:
            pass
        try:
            if proc and hasattr(proc, "terminate") and getattr(proc, "poll", lambda: None)() is None:
                proc.terminate()
                if hasattr(proc, "wait"):
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        pass
        except Exception:
            stopped = False
        if proc and hasattr(proc, "poll") and proc.poll() is None:
            stopped = False
        if pid:
            try:
                stopped = self.terminate_process_tree(
                    pid, expected_marker=pid_created,
                ) and stopped
            except Exception:
                stopped = False
        if stopped:
            with self._lock:
                self._procs.pop(queue_id, None)
        return stopped

    def reconcile_uncertain_processes(self) -> int:
        now_str = datetime.now(timezone.utc).isoformat()
        released: list[dict] = []
        with self._lock, closing(
            sqlite_runtime.connect(self.db_path, operation="核对不确定队列进程")
        ) as conn, conn:
            rows = conn.execute(
                """
                SELECT * FROM wb_queue
                WHERE status IN ('cancel_uncertain', 'uncertain')
                  AND pid IS NOT NULL AND pid > 0
                """
            ).fetchall()
            for row in rows:
                pid = int(row["pid"] or 0)
                marker = int(row["pid_created"] or 0) if "pid_created" in row.keys() else 0
                if pid > 0 and _is_pid_alive(pid, marker) is not False:
                    continue
                previous_status = row["status"]
                if previous_status == "cancel_uncertain":
                    next_status = "cancelled" if row["cancel_requested"] else "interrupted"
                else:
                    next_status = "interrupted"
                note = "已确认原进程退出，自动解除同仓库阻塞。"
                previous_error = str(row["error"] or "").strip()
                error = f"{previous_error}；{note}" if previous_error else note
                updated = conn.execute(
                    """
                    UPDATE wb_queue
                    SET status=?, wait_reason='', lease='', pid=NULL, pid_created=0,
                        error=?,
                        ended=CASE WHEN ended='' THEN ? ELSE ended END
                    WHERE id=? AND status=?
                    """,
                    (next_status, error, now_str, row["id"], previous_status),
                )
                if updated.rowcount != 1:
                    continue
                self._procs.pop(row["id"], None)
                released.append({
                    "id": row["id"],
                    "kind": row["kind"],
                    "item_id": row["item_id"],
                    "status": next_status,
                    "error": error,
                })
            conn.commit()
        for item in released:
            self._notify_terminal(item)
        return len(released)

    def _run_uncertain_reconciler(self):
        current = threading.current_thread()
        try:
            while True:
                try:
                    with self._lock:
                        if self._shutting_down:
                            return
                    released = self.reconcile_uncertain_processes()
                    if released:
                        self.dispatch()
                    with self._lock:
                        with closing(
                            sqlite_runtime.connect(self.db_path, operation="检查不确定队列进程")
                        ) as conn, conn:
                            pending = conn.execute(
                                """
                                SELECT 1 FROM wb_queue
                                WHERE status IN ('cancel_uncertain', 'uncertain')
                                  AND pid IS NOT NULL AND pid > 0
                                LIMIT 1
                                """
                            ).fetchone()
                        if pending is None:
                            if self._uncertain_reconciler is current:
                                self._uncertain_reconciler = None
                            return
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Failed to reconcile uncertain queue processes"
                    )
                    return
                time.sleep(0.5)
        finally:
            with self._lock:
                if self._uncertain_reconciler is current:
                    self._uncertain_reconciler = None

    def _ensure_uncertain_reconciler(self):
        with self._lock:
            if self._uncertain_reconciler and self._uncertain_reconciler.is_alive():
                return
            thread = threading.Thread(
                target=self._run_uncertain_reconciler,
                name="flowpilot-uncertain-reconciler",
                daemon=True,
            )
            self._uncertain_reconciler = thread
            thread.start()

    def get_config(self) -> dict:
        with self._lock, closing(
            sqlite_runtime.connect(self.db_path, operation="读取调度器配置")
        ) as conn, conn:
            row = conn.execute("SELECT max_concurrency, updated FROM wb_scheduler_config WHERE id=1").fetchone()
            if not row:
                return {"max_concurrency": DEFAULT_CONCURRENCY, "updated": ""}
            return {"max_concurrency": row["max_concurrency"], "updated": row["updated"]}

    def reconcile_on_startup(self):
        with self._lock, closing(
            sqlite_runtime.connect(self.db_path, operation="启动时恢复调度队列状态")
        ) as conn, conn:
            rows = conn.execute(
                "SELECT * FROM wb_queue WHERE lease != ? AND status IN ('queued', 'running', 'cancelling')",
                (self.lease,)
            ).fetchall()
            now_str = datetime.now(timezone.utc).isoformat()
            for r in rows:
                qid = r["id"]
                status = r["status"]
                pid = int(r["pid"] or 0)
                pid_created = int(r["pid_created"] or 0) if "pid_created" in r.keys() else 0
                exclusive = r["exclusive_write"] == 1

                if status == "queued":
                    if str(r["kind"] or "") == "conflict_agent":
                        conn.execute(
                            """
                            UPDATE wb_queue
                            SET status='interrupted', lease='', ended=?, wait_reason='',
                                pid=NULL, pid_created=0,
                                error='服务重启前仍在排队，已交由冲突 Agent 检查点恢复流程核对。'
                            WHERE id=?
                            """,
                            (now_str, qid),
                        )
                        updated = conn.execute(
                            "SELECT * FROM wb_queue WHERE id=?", (qid,)
                        ).fetchone()
                        self._notify_terminal(dict(updated) if updated else None)
                    else:
                        conn.execute(
                            """
                            UPDATE wb_queue
                            SET lease='', wait_reason=?, error=''
                            WHERE id=?
                            """,
                            (
                                "服务重启后仍在等待执行，正在尝试重新绑定 Runner；绑定前不会自动标记失败。",
                                qid,
                            ),
                        )
                elif status in ("running", "cancelling"):
                    alive = _is_pid_alive(pid, pid_created) if pid > 0 else False
                    if alive is True or (alive is None and exclusive):
                        new_status = "cancel_uncertain" if status == "cancelling" else "uncertain"
                        if alive is True:
                            err_msg = "服务重启时检测到原进程仍可能存活；为防止冲突写入，暂不释放同仓库写锁，不清理工作区。"
                        else:
                            err_msg = "服务重启时无法确认原进程是否退出，状态未知；为保护写锁和安全隔离，暂按状态不确定保留，不清理工作区。"
                        conn.execute(
                            """
                            UPDATE wb_queue 
                            SET status=?, error=?
                            WHERE id=?
                            """,
                            (new_status, err_msg, qid)
                        )
                    else:
                        err_msg = "服务重启导致任务中断，原进程已退出；系统不会自动重跑写任务，请选择保留、重新启动或放弃。"
                        conn.execute(
                            """
                            UPDATE wb_queue 
                            SET status='interrupted', ended=?, error=?, wait_reason='',
                                lease='', pid=NULL, pid_created=0
                            WHERE id=?
                            """,
                            (now_str, err_msg, qid)
                        )
                    updated = conn.execute("SELECT * FROM wb_queue WHERE id=?", (qid,)).fetchone()
                    self._notify_terminal(dict(updated) if updated else None)
            conn.commit()

    def set_config(self, max_concurrency: int) -> dict:
        if not (MIN_CONCURRENCY <= max_concurrency <= MAX_CONCURRENCY):
            raise ValueError(
                f"max_concurrency must be between {MIN_CONCURRENCY} and {MAX_CONCURRENCY}"
            )
        now_str = datetime.now(timezone.utc).isoformat()
        with self._lock, closing(
            sqlite_runtime.connect(self.db_path, operation="更新调度器并发配置")
        ) as conn, conn:
            conn.execute(
                "UPDATE wb_scheduler_config SET max_concurrency=?, updated=? WHERE id=1",
                (max_concurrency, now_str)
            )
            conn.commit()
        self.dispatch()
        return self.get_config()

    def register_process(
        self,
        queue_id: str,
        *,
        pid: int | None = None,
        proc: Any | None = None,
        stop_fn: Callable[[], None] | None = None,
        reliable: bool = True
    ):
        pid_created = process_tree.process_start_marker(pid) if pid else 0
        with self._lock:
            self._procs[queue_id] = {
                "pid": pid,
                "pid_created": pid_created,
                "proc": proc,
                "stop_fn": stop_fn,
                "reliable": reliable
            }
            with closing(
                sqlite_runtime.connect(self.db_path, operation="登记队列子进程")
            ) as conn, conn:
                conn.execute(
                    "UPDATE wb_queue SET pid=?, pid_created=?, cancel_reliable=? WHERE id=?",
                    (pid, pid_created, 1 if reliable else 0, queue_id)
                )
                conn.commit()
            shutting_down = self._shutting_down
        if shutting_down and pid:
            process_tree.terminate_process_tree(
                pid, expected_marker=pid_created, timeout=1.5,
            )

    def is_cancelled(self, queue_id: str) -> bool:
        with closing(
            sqlite_runtime.connect(self.db_path, operation="检查队列取消状态")
        ) as conn, conn:
            row = conn.execute("SELECT status FROM wb_queue WHERE id=?", (queue_id,)).fetchone()
            if not row:
                return False
            return row[0] in ("cancelling", "cancelled", "cancel_uncertain")

    def terminate_process_tree(self, pid: int, expected_marker: int = 0) -> bool:
        return process_tree.terminate_process_tree(
            pid, expected_marker=expected_marker, timeout=2.0,
        )

    def _check_process_exited(self, pid: int, timeout: float = 2.0) -> bool:
        deadline = time.monotonic() + max(0.1, timeout)
        while time.monotonic() < deadline:
            if process_tree.is_process_alive(pid) is False:
                return True
            time.sleep(0.05)
        return process_tree.is_process_alive(pid) is False

    def request_cancel(self, kind: str, item_id: str) -> dict:
        with self._lock:
            with closing(
                sqlite_runtime.connect(self.db_path, operation="取消队列任务")
            ) as conn, conn:
                # Find latest active queue record for (kind, item_id)
                row = conn.execute(
                    """
                    SELECT * FROM wb_queue 
                    WHERE kind=? AND item_id=? AND status IN ('queued', 'paused', 'running', 'cancelling')
                    ORDER BY created DESC LIMIT 1
                    """,
                    (kind, item_id)
                ).fetchone()
                if not row:
                    # Also try matching by queue id directly if item_id happens to be queue_id
                    row = conn.execute(
                        """
                        SELECT * FROM wb_queue 
                        WHERE id=? AND status IN ('queued', 'paused', 'running', 'cancelling')
                        """,
                        (item_id,)
                    ).fetchone()
                if not row:
                    raise ValueError(f"未找到对应类型的活跃排队任务 (kind={kind}, item_id={item_id})")

                queue_id = row["id"]
                status = row["status"]
                now_str = datetime.now(timezone.utc).isoformat()

                if status in ("queued", "paused"):
                    conn.execute(
                        """
                        UPDATE wb_queue 
                        SET status='stopped_dispatch', cancel_requested=?, ended=?, wait_reason='已停止派发'
                        WHERE id=?
                        """,
                        (now_str, now_str, queue_id)
                    )
                    conn.commit()
                    self._runners.pop(queue_id, None)
                    self.dispatch()
                    updated = conn.execute("SELECT * FROM wb_queue WHERE id=?", (queue_id,)).fetchone()
                    return self._terminal_result(updated)

                elif status in ("running", "cancelling"):
                    cancel_reliable = row["cancel_reliable"] == 1
                    exclusive_write = row["exclusive_write"] == 1

                    if not cancel_reliable:
                        err_msg = "当前工具不支持可靠取消，子进程可能仍在后台运行；为保护代码安全，暂不释放同仓库写锁或清理工作区。"
                        conn.execute(
                            """
                            UPDATE wb_queue 
                            SET status='cancel_uncertain', cancel_requested=?, error=?
                            WHERE id=?
                            """,
                            (now_str, err_msg, queue_id)
                        )
                        conn.commit()
                        self.dispatch()
                        updated = conn.execute("SELECT * FROM wb_queue WHERE id=?", (queue_id,)).fetchone()
                        return self._terminal_result(updated)

                    # Reliable cancel
                    conn.execute(
                        "UPDATE wb_queue SET status='cancelling', cancel_requested=? WHERE id=?",
                        (now_str, queue_id)
                    )
                    conn.commit()

                    proc_info = self._procs.get(queue_id, {})
                    stop_fn = proc_info.get("stop_fn")
                    proc = proc_info.get("proc")
                    pid = proc_info.get("pid") or row["pid"]

                    stopped = False
                    try:
                        if stop_fn:
                            stop_fn()
                        if proc and hasattr(proc, "terminate"):
                            try:
                                proc.terminate()
                                proc.wait(timeout=2)
                            except Exception:
                                pass
                        if proc and hasattr(proc, "poll") and proc.poll() is not None:
                            stopped = True
                        elif pid:
                            stopped = self.terminate_process_tree(pid)
                        else:
                            stopped = True # No subprocess tracked, thread-only or graceful
                    except Exception:
                        pass

                    if stopped:
                        conn.execute(
                            "UPDATE wb_queue SET status='cancelled', ended=? WHERE id=?",
                            (now_str, queue_id)
                        )
                        conn.commit()
                        self._procs.pop(queue_id, None)
                        self.dispatch()
                        updated = conn.execute("SELECT * FROM wb_queue WHERE id=?", (queue_id,)).fetchone()
                        return self._terminal_result(updated)
                    else:
                        err_msg = "取消超时，无法确认子进程已终止，已降级为 cancel_uncertain，保留写锁。"
                        conn.execute(
                            """
                            UPDATE wb_queue 
                            SET status='cancel_uncertain', error=?
                            WHERE id=?
                            """,
                            (err_msg, queue_id)
                        )
                        conn.commit()
                        self.dispatch()
                        updated = conn.execute("SELECT * FROM wb_queue WHERE id=?", (queue_id,)).fetchone()
                        return self._terminal_result(updated)

                updated = conn.execute("SELECT * FROM wb_queue WHERE id=?", (queue_id,)).fetchone()
                return self._terminal_result(updated)

    def request_cancel_by_queue_id(self, queue_id: str) -> dict:
        with closing(
            sqlite_runtime.connect(self.db_path, operation="按队列编号查询取消目标")
        ) as conn, conn:
            row = conn.execute("SELECT kind, item_id FROM wb_queue WHERE id=?", (queue_id,)).fetchone()
            if not row:
                raise ValueError(f"队列记录不存在: {queue_id}")
            return self.request_cancel(row["kind"], row["item_id"])

    def enqueue(
        self,
        kind: str,
        item_id: str,
        repository_id: str,
        runner: Callable[[], None],
        *,
        queue_id: str = "",
        attempt_id: str = "",
        exclusive_write: bool = False,
        lock_key: str = "",
        request_id: str = "",
        cancel_reliable: bool = True,
        summary: str = "",
    ) -> dict:
        if self._shutting_down:
            raise RuntimeError("FlowPilot 正在关闭，无法启动新的后台任务。")
        with self._lock:
            with closing(
                sqlite_runtime.connect(self.db_path, operation="写入队列任务")
            ) as conn, conn:
                rebound_queued = False
                if request_id:
                    existing = conn.execute(
                        "SELECT * FROM wb_queue WHERE kind=? AND item_id=? AND request_id=? AND status != 'failed'",
                        (kind, item_id, request_id)
                    ).fetchone()
                    if existing:
                        if str(existing["status"] or "") != "queued":
                            return dict(existing)
                        queue_id = str(existing["id"])
                        self._runners[queue_id] = runner
                        rebound_queued = True

                if not rebound_queued:
                    queue_id = str(queue_id or "").strip() or new_queue_id()
                    created_str = datetime.now(timezone.utc).isoformat()
                    exclusive_int = 1 if exclusive_write else 0
                    cancel_rel_int = 1 if cancel_reliable else 0

                    conn.execute(
                        """
                        INSERT INTO wb_queue (
                            id, kind, item_id, attempt_id, repository_id, exclusive_write, lock_key,
                            status, wait_reason, lease, cancel_reliable, created, summary, request_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', '', '', ?, ?, ?, ?)
                        """,
                        (
                            queue_id, kind, item_id, attempt_id, repository_id, exclusive_int,
                            str(lock_key or "").strip(),
                            cancel_rel_int, created_str, summary, request_id
                        )
                    )
                    conn.commit()

                    self._runners[queue_id] = runner

            rejected = self.dispatch()
            if rejected and queue_id in rejected:
                raise rejected[queue_id]

            with closing(
                sqlite_runtime.connect(self.db_path, operation="读取已入队任务")
            ) as conn, conn:
                row = conn.execute("SELECT * FROM wb_queue WHERE id=?", (queue_id,)).fetchone()
                return dict(row) if row else {}

    def shutdown(self, timeout: float = 3.0) -> bool:
        """Stop dispatching, terminate tracked children and release queue locks."""
        with self._lock:
            if self._shutdown_done:
                return True
            self._shutting_down = True
            self._closing = True
            tracked_ids = set(self._active_workers) | set(self._runners)
            try:
                with closing(
                    sqlite_runtime.connect(self.db_path, operation="停止调度器队列")
                ) as conn, conn:
                    rows = conn.execute(
                        """
                        SELECT id FROM wb_queue
                        WHERE lease=? AND status IN ('running', 'cancelling')
                        """,
                        (self.lease,),
                    ).fetchall()
                    tracked_ids.update(row["id"] for row in rows)
                    now_str = datetime.now(timezone.utc).isoformat()
                    for queue_id in list(tracked_ids):
                        conn.execute(
                            """
                            UPDATE wb_queue
                            SET status='cancelling',
                                cancel_requested=CASE
                                    WHEN cancel_requested='' THEN ? ELSE cancel_requested END
                            WHERE id=? AND status IN ('running', 'cancelling')
                            """,
                            (now_str, queue_id),
                        )
                    conn.commit()
            except sqlite3.Error:
                pass
            procs = list(self._procs.values())
            self._procs.clear()

        proc_deadline = time.monotonic() + max(0.5, min(1.8, float(timeout)))
        for info in procs:
            stop_fn = info.get("stop_fn")
            proc = info.get("proc")
            pid = info.get("pid")
            pid_created = info.get("pid_created") or 0
            try:
                if stop_fn:
                    stop_fn()
            except Exception:
                pass
            try:
                if (
                    proc is not None
                    and hasattr(proc, "terminate")
                    and getattr(proc, "poll", lambda: None)() is None
                ):
                    proc.terminate()
            except Exception:
                pass
            if pid:
                try:
                    remaining = proc_deadline - time.monotonic()
                    if remaining <= 0.05:
                        process_tree.terminate_process_tree(
                            pid, expected_marker=pid_created, timeout=0.1,
                        )
                        continue
                    process_tree.terminate_process_tree(
                        pid, expected_marker=pid_created, timeout=remaining,
                    )
                except Exception:
                    pass

        deadline = time.monotonic() + max(0.2, min(1.5, float(timeout)))
        while time.monotonic() < deadline:
            with self._lock:
                if not self._active_workers:
                    break
            time.sleep(0.05)

        now_str = datetime.now(timezone.utc).isoformat()
        interrupted_error = "FlowPilot 已退出，任务被中断，未自动重跑。"
        final_rows: dict[str, dict] = {}
        try:
            with self._lock, closing(
                sqlite_runtime.connect(self.db_path, operation="收尾调度器队列")
            ) as conn, conn:
                if tracked_ids:
                    placeholders = ",".join("?" for _ in tracked_ids)
                    rows = conn.execute(
                        f"SELECT * FROM wb_queue WHERE id IN ({placeholders})",
                        tuple(tracked_ids),
                    ).fetchall()
                else:
                    rows = []
                for row in rows:
                    if str(row["status"] or "") not in TERMINAL_QUEUE_STATUSES:
                        conn.execute(
                            """
                            UPDATE wb_queue
                            SET status='interrupted', error=?, wait_reason='', lease='',
                                pid=NULL, pid_created=0,
                                ended=CASE WHEN ended='' THEN ? ELSE ended END
                            WHERE id=? AND status NOT IN (
                                'completed','failed','timeout','cancelled',
                                'stopped_dispatch','interrupted','uncertain',
                                'cancel_uncertain','queued'
                            )
                            """,
                            (interrupted_error, now_str, row["id"]),
                        )
                    fresh = conn.execute(
                        "SELECT * FROM wb_queue WHERE id=?", (row["id"],),
                    ).fetchone()
                    if fresh:
                        final_rows[str(fresh["id"])] = dict(fresh)
                conn.commit()
                self._active_workers.clear()
                self._runners.clear()
                self._uncertain_reconciler = None
                self._shutdown_done = True
        except sqlite3.Error:
            logging.getLogger(__name__).exception("Failed to finalize queue on shutdown")

        callback = self._terminal_callback
        if callback:
            for row in final_rows.values():
                if str(row.get("status") or "") not in TERMINAL_QUEUE_STATUSES:
                    continue
                try:
                    callback(
                        str(row.get("kind") or ""),
                        str(row.get("item_id") or ""),
                        str(row.get("id") or ""),
                        str(row.get("status") or ""),
                        str(row.get("error") or ""),
                    )
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Failed to finalize queue item %s during shutdown",
                        row.get("id"),
                    )
        return True

    def dispatch(self):
        import os
        if self._shutting_down:
            return {}
        self.reconcile_uncertain_processes()
        rejected = {}
        queue_enabled = os.environ.get("FLOWPILOT_QUEUE", "1") != "0"

        with self._lock:
            if self._shutting_down:
                return {}
            config = self.get_config()
            max_concurrency = config["max_concurrency"]

            with closing(
                sqlite_runtime.connect(self.db_path, operation="调度待执行队列任务")
            ) as conn, conn:

                uncertain_repos = set(
                    row["repository_id"] for row in conn.execute(
                        "SELECT DISTINCT repository_id FROM wb_queue "
                        "WHERE lock_key='' AND status IN ('cancel_uncertain', 'uncertain')"
                    ).fetchall()
                )

                running_rows = conn.execute(
                    "SELECT * FROM wb_queue WHERE lease=? AND status IN ('running', 'cancelling')",
                    (self.lease,)
                ).fetchall()
                running_count = len(running_rows)

                active_write_repos = set(
                    row["repository_id"] for row in conn.execute(
                        "SELECT DISTINCT repository_id FROM wb_queue "
                        "WHERE lock_key='' AND exclusive_write=1 "
                        "AND status IN ('running', 'cancelling', 'cancel_uncertain', 'uncertain')"
                    ).fetchall()
                )
                active_workspaces: dict[str, dict[str, int]] = {}
                for row in conn.execute(
                    "SELECT lock_key, exclusive_write, status FROM wb_queue "
                    "WHERE lock_key!='' "
                    "AND status IN ('running', 'cancelling', 'cancel_uncertain', 'uncertain')"
                ):
                    state = active_workspaces.setdefault(
                        row["lock_key"], {"readers": 0, "writer": 0, "uncertain": 0},
                    )
                    if row["status"] in ("cancel_uncertain", "uncertain"):
                        state["uncertain"] += 1
                    elif row["exclusive_write"] == 1:
                        state["writer"] += 1
                    else:
                        state["readers"] += 1
                queued_writer_keys = {
                    row["lock_key"] for row in conn.execute(
                        "SELECT DISTINCT lock_key FROM wb_queue "
                        "WHERE status='queued' AND exclusive_write=1 AND lock_key!=''"
                    ).fetchall()
                }

                queued_items = conn.execute(
                    "SELECT * FROM wb_queue WHERE status='queued' ORDER BY created ASC"
                ).fetchall()
                has_uncertain_process = conn.execute(
                    """
                    SELECT 1 FROM wb_queue
                    WHERE status IN ('cancel_uncertain', 'uncertain')
                      AND pid IS NOT NULL AND pid > 0
                    LIMIT 1
                    """
                ).fetchone() is not None

                for item in queued_items:
                    q_id = item["id"]
                    repo_id = item["repository_id"]
                    is_exclusive = item["exclusive_write"] == 1
                    lock_key = str(item["lock_key"] or "")

                    wait_reason = ""
                    if lock_key:
                        state = active_workspaces.get(
                            lock_key, {"readers": 0, "writer": 0, "uncertain": 0},
                        )
                        if state["uncertain"]:
                            wait_reason = "同一工作区存在无法确认停止的写任务，暂不释放写锁"
                        elif is_exclusive and (state["writer"] or state["readers"]):
                            wait_reason = "同一工作区存在活跃读写任务，写任务等待独占执行"
                        elif not is_exclusive and state["writer"]:
                            wait_reason = "同一工作区存在活跃写任务，等待其完成"
                        elif not is_exclusive and lock_key in queued_writer_keys:
                            wait_reason = "同一工作区有先入队写任务，暂不插入新的只读任务"
                    elif repo_id in uncertain_repos or (is_exclusive and repo_id in active_write_repos):
                        if repo_id in uncertain_repos:
                            wait_reason = "同仓库存在无法确认停止的写任务（cancel_uncertain），暂不释放写锁"
                        else:
                            wait_reason = "同仓库存在活跃写任务，等待串行执行"
                    elif queue_enabled and running_count >= max_concurrency:
                        wait_reason = f"全局并发上限已满（{running_count}/{max_concurrency}），排队等待中"

                    if wait_reason:
                        conn.execute("UPDATE wb_queue SET wait_reason=? WHERE id=?", (wait_reason, q_id))
                        conn.commit()
                        continue

                    runner = self._runners.pop(q_id, None)
                    if runner is None:
                        resolver = self._runner_resolvers.get(str(item["kind"] or ""))
                        if resolver is not None:
                            try:
                                resolved = resolver(dict(item))
                            except Exception:
                                logging.getLogger(__name__).exception(
                                    "Failed to resolve runner for queue %s", q_id,
                                )
                                resolved = None
                            if callable(resolved):
                                runner = resolved
                    if runner is None:
                        conn.execute(
                            "UPDATE wb_queue SET wait_reason=?, error='' "
                            "WHERE id=? AND status='queued'",
                            (
                                "执行 Runner 尚未恢复，任务已保留在队列中等待重新绑定；不会自动标记失败。",
                                q_id,
                            ),
                        )
                        conn.commit()
                        continue

                    now_str = datetime.now(timezone.utc).isoformat()
                    self._active_workers.add(q_id)
                    try:
                        conn.execute(
                            "UPDATE wb_queue SET status='running', lease=?, started=?, wait_reason='' WHERE id=?",
                            (self.lease, now_str, q_id)
                        )
                        conn.commit()
                    except Exception:
                        self._active_workers.discard(q_id)
                        raise

                    running_count += 1
                    if lock_key:
                        state = active_workspaces.setdefault(
                            lock_key, {"readers": 0, "writer": 0, "uncertain": 0},
                        )
                        if is_exclusive:
                            state["writer"] += 1
                        else:
                            state["readers"] += 1
                    elif is_exclusive:
                        active_write_repos.add(repo_id)

                    def make_wrapper(qid, run_fn, sched, kind, item_id):
                        def wrapper():
                            # submit() can queue the callable and then fail to start
                            # a worker. Wait for its outcome before running user code.
                            with sched._lock:
                                if qid not in sched._active_workers:
                                    return
                            token_qid = current_queue_id.set(qid)
                            token_sched = current_scheduler.set(sched)
                            final_status = "completed"
                            err_msg = ""
                            try:
                                run_fn()
                            except QueueInterrupted as e:
                                final_status = "interrupted"
                                err_msg = str(e)
                            except TimeoutError as e:
                                final_status = "timeout"
                                err_msg = str(e)
                            except Exception as e:
                                final_status = "failed"
                                err_msg = str(e)
                            finally:
                                current_queue_id.reset(token_qid)
                                current_scheduler.reset(token_sched)

                            should_terminate = final_status in (
                                "failed", "timeout", "interrupted",
                            )
                            try:
                                should_terminate = should_terminate or sched.is_cancelled(qid)
                            except Exception:
                                pass
                            cleanup_ok = self._cleanup_process(
                                qid, terminate=should_terminate,
                            )
                            if should_terminate and not cleanup_ok:
                                final_status = "cancel_uncertain"
                                err_msg = (
                                    f"{err_msg}；清理失败，无法确认子进程已退出。"
                                    if err_msg else "清理失败，无法确认子进程已退出。"
                                )
                            ended_str = datetime.now(timezone.utc).isoformat()
                            effective_status = final_status
                            effective_error = err_msg

                            def finish_queue_row():
                                nonlocal effective_status, effective_error
                                with self._lock, closing(
                                    sqlite_runtime.connect(
                                        self.db_path,
                                        operation="保存队列任务最终状态",
                                    )
                                ) as c_inner, c_inner:
                                    cur = c_inner.cursor()
                                    cur.execute("SELECT status, error FROM wb_queue WHERE id=?", (qid,))
                                    row = cur.fetchone()
                                    if not row:
                                        return
                                    current_status = row[0]
                                    current_error = row[1] or ""
                                    if current_status == "cancelling":
                                        if final_status == "cancel_uncertain":
                                            status_to_store = "cancel_uncertain"
                                            error_to_store = err_msg
                                        else:
                                            status_to_store = "cancelled"
                                            error_to_store = ""
                                    elif current_status in (
                                        "completed", "failed", "timeout", "cancelled",
                                        "cancel_uncertain", "stopped_dispatch",
                                        "interrupted", "uncertain",
                                    ):
                                        effective_status = current_status
                                        effective_error = current_error
                                        return
                                    else:
                                        status_to_store = final_status
                                        error_to_store = err_msg
                                    c_inner.execute(
                                        "UPDATE wb_queue SET status=?, error=?, ended=? WHERE id=?",
                                        (status_to_store, error_to_store, ended_str, qid)
                                    )
                                    c_inner.commit()
                                    effective_status = status_to_store
                                    effective_error = error_to_store

                            try:
                                self._retry_database(finish_queue_row)
                            finally:
                                try:
                                    with self._lock:
                                        self._active_workers.discard(qid)
                                    self._notify_terminal({
                                        "id": qid,
                                        "kind": kind,
                                        "item_id": item_id,
                                        "status": effective_status,
                                        "error": effective_error,
                                    })
                                finally:
                                    try:
                                        self.dispatch()
                                    except Exception:
                                        pass
                        return wrapper

                    try:
                        self.workers.submit(
                            make_wrapper(q_id, runner, self, item["kind"], item["item_id"])
                        )
                    except Exception as exc:
                        self._active_workers.discard(q_id)
                        rejected[q_id] = exc
                        error = f"无法启动执行线程（{type(exc).__name__}），请检查系统资源后重试。"
                        updated = conn.execute(
                            "UPDATE wb_queue SET status='failed', error=?, ended=? "
                            "WHERE id=? AND lease=? AND status='running'",
                            (error, datetime.now(timezone.utc).isoformat(), q_id, self.lease),
                        )
                        conn.commit()
                        if updated.rowcount:
                            running_count -= 1
                            if lock_key:
                                state = active_workspaces.get(lock_key)
                                if state:
                                    if is_exclusive:
                                        state["writer"] = max(0, state["writer"] - 1)
                                    else:
                                        state["readers"] = max(0, state["readers"] - 1)
                            elif is_exclusive:
                                active_write_repos.discard(repo_id)
                            self._notify_terminal(kind=item["kind"], item_id=item["item_id"],
                                                  queue_id=q_id, status="failed", error=error)
                if has_uncertain_process:
                    self._ensure_uncertain_reconciler()
        return rejected


def build_overview(db_path: Path) -> dict:
    if not db_path.exists():
        return {
            "scheduler": {
                "enabled": True,
                "max_concurrency": DEFAULT_CONCURRENCY,
                "running_count": 0,
                "queued_count": 0,
                "uncertain_count": 0,
            },
            "max_concurrency": DEFAULT_CONCURRENCY,
            "running_count": 0,
            "queued_count": 0,
            "uncertain_count": 0,
            "projects": [],
            "queue": [],
            "inbox": [],
            "recent": [],
            "recent_results": [],
        }

    with closing(
        sqlite_runtime.connect(db_path, operation="汇总调度器概览")
    ) as conn, conn:
        
        cfg = conn.execute("SELECT max_concurrency FROM wb_scheduler_config WHERE id=1").fetchone()
        max_c = cfg["max_concurrency"] if cfg else DEFAULT_CONCURRENCY
        
        running_count = conn.execute("SELECT COUNT(*) FROM wb_queue WHERE status='running'").fetchone()[0]
        queued_count = conn.execute("SELECT COUNT(*) FROM wb_queue WHERE status='queued'").fetchone()[0]
        uncertain_count = conn.execute("SELECT COUNT(*) FROM wb_queue WHERE status='cancel_uncertain'").fetchone()[0]

        scheduler_info = {
            "enabled": True,
            "max_concurrency": max_c,
            "running_count": running_count,
            "queued_count": queued_count,
            "uncertain_count": uncertain_count,
        }

        def _repo_label(root_val: str) -> str:
            return Path(root_val).name if root_val else ""

        projects_raw = conn.execute("SELECT * FROM wb_repo").fetchall() if _table_exists(conn, "wb_repo") else []
        repo_names: dict[str, str] = {}
        projects = []
        for p in projects_raw:
            p_dict = dict(p)
            r_id = p_dict["id"]
            r_root = p_dict.get("root", "")
            r_name = p_dict.get("name") or _repo_label(r_root)
            repo_names[r_id] = r_name
            running = conn.execute("SELECT COUNT(*) FROM wb_queue WHERE repository_id=? AND status='running'", (r_id,)).fetchone()[0] if _table_exists(conn, "wb_queue") else 0
            queued = conn.execute("SELECT COUNT(*) FROM wb_queue WHERE repository_id=? AND status='queued'", (r_id,)).fetchone()[0] if _table_exists(conn, "wb_queue") else 0
            
            pending_review = conn.execute("SELECT COUNT(*) FROM wb_change WHERE repository_id=? AND status='produced'", (r_id,)).fetchone()[0] if _table_exists(conn, "wb_change") else 0
            draft_changes = conn.execute("SELECT COUNT(*) FROM wb_change WHERE repository_id=? AND status='draft'", (r_id,)).fetchone()[0] if _table_exists(conn, "wb_change") else 0
            interrupted_changes = conn.execute("SELECT COUNT(*) FROM wb_change WHERE repository_id=? AND status IN ('interrupted', 'uncertain')", (r_id,)).fetchone()[0] if _table_exists(conn, "wb_change") else 0
            interrupted_tasks = conn.execute("SELECT COUNT(*) FROM wb_task WHERE repository_id=? AND status='interrupted'", (r_id,)).fetchone()[0] if _table_exists(conn, "wb_task") else 0
            write_blocked = conn.execute("SELECT COUNT(*) FROM wb_queue WHERE repository_id=? AND status IN ('cancel_uncertain', 'uncertain')", (r_id,)).fetchone()[0] if _table_exists(conn, "wb_queue") else 0

            projects.append({
                "id": r_id,
                "name": r_name,
                "root": r_root,
                "branch": p_dict.get("branch", ""),
                "running": running,
                "running_count": running,
                "queued": queued,
                "queued_count": queued,
                "pending_review": pending_review + draft_changes,
                "inbox_count": pending_review + draft_changes,
                "interrupted": interrupted_changes + interrupted_tasks,
                "write_blocked": write_blocked > 0,
                "write_lock_blocked": write_blocked > 0,
            })

        queue_items = []
        if _table_exists(conn, "wb_queue"):
            q_rows = conn.execute(
                "SELECT * FROM wb_queue WHERE status IN ('queued', 'running', 'cancelling', 'cancel_uncertain', 'uncertain') ORDER BY created ASC"
            ).fetchall()
            
            queued_pos = 0
            for r in q_rows:
                repo_name = repo_names.get(r["repository_id"], "")
                goal = r["summary"]
                position = 0
                if r["status"] == "queued":
                    queued_pos += 1
                    position = queued_pos

                queue_items.append({
                    "id": r["id"],
                    "kind": r["kind"],
                    "item_id": r["item_id"],
                    "attempt_id": r["attempt_id"],
                    "repository_id": r["repository_id"],
                    "repository_name": repo_name,
                    "exclusive_write": bool(r["exclusive_write"]),
                    "status": r["status"],
                    "wait_reason": r["wait_reason"],
                    "position": position,
                    "cancel_reliable": bool(r["cancel_reliable"]),
                    "pid": r["pid"],
                    "started": r["started"],
                    "created": r["created"],
                    "summary": goal,
                    "goal": goal,
                    "title": goal,
                })

        inbox = []
        if _table_exists(conn, "wb_change"):
            changes_inbox = conn.execute(
                "SELECT * FROM wb_change WHERE status IN ('produced', 'draft', 'interrupted', 'uncertain')"
            ).fetchall()
            for ci in changes_inbox:
                cd = dict(ci)
                goal_txt = cd.get("goal", "")
                if not goal_txt and cd.get("data"):
                    try:
                        goal_txt = json.loads(cd["data"]).get("goal", "")
                    except Exception:
                        pass
                inbox.append({
                    "type": "change",
                    "kind": "change",
                    "id": cd["id"],
                    "item_id": cd["id"],
                    "repository_id": cd["repository_id"],
                    "repository_name": repo_names.get(cd["repository_id"], ""),
                    "title": goal_txt or cd["id"],
                    "goal": goal_txt or cd["id"],
                    "status": cd["status"],
                    "updated": cd.get("updated") or cd.get("created") or ""
                })

        if _table_exists(conn, "wb_task"):
            tasks_inbox = conn.execute(
                "SELECT * FROM wb_task WHERE status = 'interrupted'"
            ).fetchall()
            for ti in tasks_inbox:
                td = dict(ti)
                inbox.append({
                    "type": "task",
                    "kind": "analyze",
                    "id": td["id"],
                    "item_id": td["id"],
                    "repository_id": td["repository_id"],
                    "repository_name": repo_names.get(td["repository_id"], ""),
                    "title": td.get("goal") or td["id"],
                    "goal": td.get("goal") or td["id"],
                    "status": td["status"],
                    "updated": td.get("updated") or td.get("created") or ""
                })

        if _table_exists(conn, "wb_queue"):
            q_inbox = conn.execute(
                "SELECT * FROM wb_queue WHERE status IN ('interrupted', 'uncertain', 'cancel_uncertain')"
            ).fetchall()
            seen_inbox = {(i.get("kind"), i.get("item_id")) for i in inbox}
            for qi in q_inbox:
                if (qi["kind"], qi["item_id"]) in seen_inbox:
                    continue
                inbox.append({
                    "type": qi["kind"],
                    "kind": qi["kind"],
                    "id": qi["item_id"],
                    "item_id": qi["item_id"],
                    "queue_id": qi["id"],
                    "repository_id": qi["repository_id"],
                    "repository_name": repo_names.get(qi["repository_id"], ""),
                    "title": qi["summary"] or qi["item_id"],
                    "goal": qi["summary"] or qi["item_id"],
                    "status": qi["status"],
                    "reason": qi["error"] or qi["wait_reason"] or "",
                    "updated": qi["ended"] or qi["created"] or ""
                })

        recent = []
        if _table_exists(conn, "wb_queue"):
            r_rows = conn.execute(
                "SELECT * FROM wb_queue WHERE status NOT IN ('queued', 'running', 'cancelling', 'cancel_uncertain', 'uncertain') ORDER BY ended DESC LIMIT 20"
            ).fetchall()
            for r in r_rows:
                recent.append({
                    "id": r["id"],
                    "kind": r["kind"],
                    "item_id": r["item_id"],
                    "repository_id": r["repository_id"],
                    "repository_name": repo_names.get(r["repository_id"], ""),
                    "status": r["status"],
                    "started": r["started"],
                    "ended": r["ended"],
                    "summary": r["summary"],
                    "goal": r["summary"],
                    "title": r["summary"],
                    "error": r["error"],
                })

        return {
            "scheduler": scheduler_info,
            "max_concurrency": max_c,
            "running_count": running_count,
            "queued_count": queued_count,
            "uncertain_count": uncertain_count,
            "projects": projects,
            "queue": queue_items,
            "inbox": inbox,
            "recent": recent,
            "recent_results": recent,
        }

def _is_pid_alive(pid: int | None, expected_marker: int = 0) -> bool | None:
    return process_tree.is_process_alive(pid, expected_marker)


def _redact_text(text: str) -> str:
    if not text:
        return ""
    # Redact Bearer tokens
    text = re.sub(r"Bearer\s+[A-Za-z0-9_\-\.\~+\/=]+", "Bearer [REDACTED]", text, flags=re.IGNORECASE)
    # Redact api_key / token / password / secret in key=value or JSON/headers
    text = re.sub(r"(api_key|token|password|secret|key)\s*[:=]\s*[^\s,\'\"]+", r"\1=[REDACTED]", text, flags=re.IGNORECASE)
    # Redact Windows / Unix user home paths
    text = re.sub(r"[A-Za-z]:\\[Uu]sers\\[^\s\\]+", lambda _: r"C:\Users\[REDACTED]", text)
    text = re.sub(r"/(?:home|Users)/[^\s/]+", r"/home/[REDACTED]", text)
    return text


class ResolveRequest(BaseModel):
    action: Literal["keep", "restart", "discard"]
    note: str = ""


class SetConfigRequest(BaseModel):
    max_concurrency: int = Field(
        ..., ge=MIN_CONCURRENCY, le=MAX_CONCURRENCY
    )


def register_scheduler_endpoints(
    app: FastAPI,
    connect_fn: Callable,
    db_path: Path,
    check_auth: Callable,
    scheduler: WorkbenchScheduler,
    *,
    cancel_main_agent_turns: Callable | None = None,
):
    @app.get("/api/workbench/overview")
    def get_overview(request: Request = None):
        if check_auth and request:
            check_auth(request)
        return build_overview(db_path)

    @app.get("/api/workbench/scheduler/config")
    def get_config_endpoint(request: Request = None):
        if check_auth and request:
            check_auth(request)
        return scheduler.get_config()

    @app.put("/api/workbench/scheduler/config")
    def set_config_endpoint(body: SetConfigRequest, request: Request = None):
        if check_auth and request:
            check_auth(request)
        return scheduler.set_config(body.max_concurrency)

    @app.post("/api/workbench/tasks/{task_id}/cancel")
    def cancel_task_endpoint(task_id: str, request: Request = None):
        if check_auth and request:
            check_auth(request)
        return scheduler.request_cancel("analyze", task_id)

    @app.post("/api/workbench/changes/{change_id}/checks/runs/{run_id}/cancel")
    def cancel_check_run_endpoint(change_id: str, run_id: str, request: Request = None):
        if check_auth and request:
            check_auth(request)
        return scheduler.request_cancel("check", run_id)

    @app.post("/api/workbench/queue/{queue_id}/cancel")
    def cancel_queue_endpoint(queue_id: str, request: Request = None):
        if check_auth and request:
            check_auth(request)
        with connect_fn() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT kind, item_id FROM wb_queue WHERE id=?", (queue_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Queue item not found")
        if row["kind"] == "main_agent" and cancel_main_agent_turns:
            result = cancel_main_agent_turns(row["item_id"], queue_id)
            return result.get("queue") or {"id": queue_id, "status": result["run_status"]}
        return scheduler.request_cancel(row["kind"], row["item_id"])

    register_recovery_endpoints(app, connect_fn, lambda: scheduler, check_auth=check_auth)


def register_recovery_endpoints(app: FastAPI, connect_fn: Callable, scheduler_getter: Callable[[], Any], check_auth: Callable = None):
    @app.post("/api/workbench/items/{kind}/{item_id}/resolve")
    def resolve_item(kind: str, item_id: str, body: ResolveRequest, request: Request = None):
        if check_auth and request:
            check_auth(request)
        if kind not in ("analyze", "change", "check"):
            raise HTTPException(400, "非法的产品项类别 (kind)")
        
        with connect_fn() as conn:
            conn.row_factory = sqlite3.Row
            queue_row = conn.execute(
                "SELECT * FROM wb_queue WHERE kind=? AND (item_id=? OR id=?) ORDER BY created DESC LIMIT 1",
                (kind, item_id, item_id)
            ).fetchone()
            
            now_str = datetime.now(timezone.utc).isoformat()
            sched = scheduler_getter()

            if queue_row:
                qid = queue_row["id"]
                st = queue_row["status"]
                if st in ("interrupted", "uncertain", "cancel_uncertain"):
                    if body.action == "keep":
                        conn.execute(
                            "UPDATE wb_queue SET status='completed', summary=?, ended=? WHERE id=?",
                            (f"用户确认保留当前产物并解除阻塞: {body.note}" if body.note else "用户确认保留当前产物并解除阻塞", now_str, qid)
                        )
                        conn.commit()
                        sched.dispatch()
                        return {"ok": True, "action": "keep", "queue_id": qid}
                    elif body.action == "restart":
                        conn.execute(
                            "UPDATE wb_queue SET status='cancelled', summary=?, ended=? WHERE id=?",
                            (f"用户选择重新启动，需重新确认后发起新尝试: {body.note}" if body.note else "用户选择重新启动，需重新确认后发起新尝试", now_str, qid)
                        )
                        conn.commit()
                        sched.dispatch()
                        return {
                            "ok": True,
                            "action": "restart",
                            "requires_confirmation": True,
                            "next_step": "请回到任务页重新核对范围并确认后启动"
                        }
                    elif body.action == "discard":
                        conn.execute(
                            "UPDATE wb_queue SET status='cancelled', summary=?, ended=? WHERE id=?",
                            (f"用户确认放弃中断任务并释放写锁: {body.note}" if body.note else "用户确认放弃中断任务并释放写锁", now_str, qid)
                        )
                        if kind == "change":
                            conn.execute(
                                "UPDATE wb_change SET status='discarded' WHERE id=? AND status IN ('interrupted', 'uncertain')",
                                (item_id,)
                            )
                        conn.commit()
                        sched.dispatch()
                        return {"ok": True, "action": "discard", "queue_id": qid}

            if kind == "change":
                conn.execute(
                    "UPDATE wb_change SET status='discarded' WHERE id=? AND status IN ('interrupted', 'uncertain')",
                    (item_id,)
                )
                conn.commit()
                sched.dispatch()
            return {"ok": True, "action": body.action}

    @app.get("/api/workbench/items/{kind}/{item_id}/handoff")
    def get_handoff(kind: str, item_id: str, request: Request = None):
        if check_auth and request:
            check_auth(request)
        if kind not in ("analyze", "change", "check", "peer_review"):
            raise HTTPException(400, "非法的产品项类别 (kind)")
        
        with connect_fn() as conn:
            conn.row_factory = sqlite3.Row
            
            repo_info = {"name": "", "branch": "", "head": "", "root": ""}
            goal = ""
            acceptance = ""
            status = "unknown"
            queue_status = ""
            wait_reason = ""
            completed_work = []
            remaining_items = []
            evidence_list = []
            
            # Fetch queue info
            q_row = conn.execute(
                "SELECT * FROM wb_queue WHERE kind=? AND (item_id=? OR id=?) ORDER BY created DESC LIMIT 1",
                (kind, item_id, item_id)
            ).fetchone()
            
            repo_id = None
            if q_row:
                repo_id = q_row["repository_id"]
                queue_status = q_row["status"]
                wait_reason = q_row["wait_reason"]
                if q_row["summary"]:
                    goal = q_row["summary"]
                if q_row["error"]:
                    remaining_items.append(f"队列错误/中断原因: {q_row['error']}")
            
            if kind == "analyze":
                t_row = conn.execute("SELECT * FROM wb_task WHERE id=?", (item_id,)).fetchone()
                if t_row:
                    repo_id = t_row["repository_id"] or repo_id
                    goal = t_row["goal"] or goal
                    acceptance = t_row["acceptance"] or acceptance
                    status = t_row["status"]
                    attempts = conn.execute("SELECT * FROM wb_attempt WHERE task=? ORDER BY number", (item_id,)).fetchall()
                    for att in attempts:
                        if att["status"] == "completed":
                            completed_work.append(f"成功完成分析尝试 #{att['number']} (工具: {att['tool']})")
                            if att["report"]:
                                evidence_list.append(att["report"])
                        elif att["status"] in ("failed", "interrupted"):
                            remaining_items.append(f"分析尝试 #{att['number']} 状态为 {att['status']}: {att['error']}")
            elif kind == "change":
                c_row = conn.execute("SELECT * FROM wb_change WHERE id=?", (item_id,)).fetchone()
                if c_row:
                    repo_id = c_row["repository_id"] or repo_id
                    goal = c_row["goal"] or goal
                    status = c_row["status"]
                    completed_work.append(f"修改任务状态: {status}")
                    ch_attempts = conn.execute("SELECT * FROM wb_attempt WHERE task=? ORDER BY number", (item_id,)).fetchall()
                    for att in ch_attempts:
                        if att["report"]:
                            evidence_list.append(att["report"])
            elif kind == "check":
                chk_row = conn.execute("SELECT * FROM wb_check_run WHERE id=?", (item_id,)).fetchone()
                if chk_row:
                    repo_id = chk_row["repository_id"] or repo_id
                    goal = f"检查运行: {chk_row.get('check_type', 'check')}"
                    status = chk_row["status"]
                    completed_work.append(f"检查运行状态: {status}")
            elif kind == "workstream":
                try:
                    ws_row = conn.execute("SELECT * FROM wb_workstream WHERE id=?", (item_id,)).fetchone()
                except sqlite3.Error:
                    ws_row = None
                if ws_row:
                    repo_id = ws_row["repository_id"] or repo_id
                    goal = f"[{ws_row['ws_key']}] {ws_row['goal']}"
                    status = ws_row["status"]
                    if ws_row["candidate_commit"]:
                        completed_work.append(f"已产出隔离候选提交: {ws_row['candidate_commit'][:12]}")
                    if ws_row["error"]:
                        remaining_items.append(f"工作流异常: {ws_row['error']}")
            
            if repo_id:
                r_row = conn.execute("SELECT * FROM wb_repo WHERE id=?", (repo_id,)).fetchone()
                if r_row:
                    repo_info["name"] = Path(r_row["root"]).name if r_row["root"] else ""
                    repo_info["root"] = _redact_text(r_row["root"])
                    # Try inspecting branch/head if possible
                    try:
                        repo_meta = repositories.inspect_repo(r_row["root"])
                        repo_info["branch"] = repo_meta.get("branch", "")
                        repo_info["head"] = repo_meta.get("head", "")
                    except Exception:
                        pass
            
            if not goal:
                goal = f"{kind} 任务 {item_id}"
            
            handoff_boundary = (
                "接手边界声明：本摘要完全从独立持久化结构拼装，不依赖原聊天历史；"
                "新会话接手前须核对基准提交（HEAD）与权限，不得自动扩大修改范围或无视中断存活风险。"
            )
            
            markdown_lines = [
                f"# FlowPilot 脱敏交接摘要 ({kind} / {item_id})",
                f"- **目标**: {goal}",
                f"- **验收要求**: {acceptance or '无'} ",
                f"- **当前状态**: status={status}, queue_status={queue_status}",
                f"- **仓库信息**: 项目名={repo_info['name']}, 分支={repo_info['branch']}, HEAD={repo_info['head'][:12] if repo_info['head'] else ''}",
                f"- **已完成工作**:",
            ]
            for cw in completed_work:
                markdown_lines.append(f"  - {cw}")
            markdown_lines.append(f"- **剩余事项与风险**:")
            for ri in remaining_items:
                markdown_lines.append(f"  - {ri}")
            if wait_reason:
                markdown_lines.append(f"  - **排队/等待原因**: {wait_reason}")
            markdown_lines.append(f"- **接手边界**: {handoff_boundary}")
            
            markdown_text = _redact_text("\n".join(markdown_lines))
            
            return {
                "kind": kind,
                "item_id": item_id,
                "repository": repo_info,
                "goal": _redact_text(goal),
                "acceptance": _redact_text(acceptance),
                "status": status,
                "queue_status": queue_status,
                "wait_reason": _redact_text(wait_reason),
                "completed_work": [_redact_text(x) for x in completed_work],
                "remaining_items": [_redact_text(x) for x in remaining_items],
                "evidence": [_redact_text(str(x)) for x in evidence_list],
                "handoff_boundary": handoff_boundary,
                "markdown": markdown_text
            }


def _table_exists(conn, name: str) -> bool:
    row = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None
