"""Unified worktree deletion/cleanup task coordinator with cross-entry mutex,
cancellation before physical removal, process-tree cleanup, and real-state recovery.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import errno
import logging
import os
from pathlib import Path
import secrets
import shutil
import threading
import time
from typing import Any, Callable
from uuid import uuid4

import git_tree
import process_tree
import worktree_env

logger = logging.getLogger("flowpilot.worktree")

ENTRY_LABELS = {
    "git_tree": "工作树管理",
    "main_agent": "主 Agent 清理",
}

PHASE_LABELS = {
    "queued": "排队中",
    "checking": "检查工作树状态",
    "cleaning_cache": "清理 Python 缓存",
    "unlinking_env": "解除共享环境链接",
    "removing_worktree": "正在删除工作树目录",
    "pruning": "清理 Git 工作树登记",
    "updating_db": "更新会话与需求状态",
    "succeeded": "已完成",
    "failed": "已失败",
    "cancelled": "已取消",
}

MAX_RETAINED_JOBS = 120
REMOVAL_RETRY_ATTEMPTS = 4
REMOVAL_RETRY_DELAY_SECONDS = 0.15


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def path_key(value: str | Path) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        return os.path.normcase(str(Path(raw).resolve()))
    except (OSError, ValueError):
        return os.path.normcase(raw)


class WorktreeBusyError(RuntimeError):
    """Raised when another deletion/cleanup job is already operating on the worktree."""

    def __init__(self, message: str, *, active_job: dict[str, Any]):
        super().__init__(message)
        self.active_job = active_job


class WorktreeCancelRejectedError(RuntimeError):
    """Raised when cancellation is requested after physical deletion has started."""


class WorktreeOpError(RuntimeError):
    """Raised when worktree removal fails, carrying real disk/Git state."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 409,
        timed_out: bool = False,
        tree_terminated: bool = False,
        state: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.timed_out = timed_out
        self.tree_terminated = tree_terminated
        self.state = state or {}


class WorktreeConfirmationRequired(WorktreeOpError):
    """Raised when ignored or untracked content needs one explicit confirmation."""

    code = "worktree_delete_confirmation_required"

    def __init__(
        self,
        message: str,
        *,
        confirmation: dict[str, Any],
        state: dict[str, Any] | None = None,
    ):
        super().__init__(message, status_code=409, state=state)
        self.confirmation = dict(confirmation)

    def to_detail(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": str(self),
            "requires_confirmation": True,
            "confirmation": dict(self.confirmation),
            "worktree_state": dict(self.state),
        }


@dataclass
class WorktreeJob:
    job_id: str
    entry: str
    repo: str
    worktree_path: str
    worktree_key: str
    branch: str = ""
    force: bool = False
    confirmation_token: str = ""
    agent_id: str = ""
    status: str = "running"  # running | succeeded | failed | cancelled
    phase: str = "queued"
    cancelable: bool = True
    error: str = ""
    timed_out: bool = False
    tree_terminated: bool = False
    result: dict[str, Any] = field(default_factory=dict)
    worktree_state: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)
    finished_at: str = ""
    started_monotonic: float = field(default_factory=time.monotonic)
    elapsed_ms: int = 0
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    done_event: threading.Event = field(default_factory=threading.Event, repr=False)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def to_dict(self) -> dict[str, Any]:
        with self.lock:
            elapsed_ms = (
                self.elapsed_ms
                if self.finished_at
                else int((time.monotonic() - self.started_monotonic) * 1000)
            )
            return {
                "job_id": self.job_id,
                "entry": self.entry,
                "entry_label": ENTRY_LABELS.get(self.entry, self.entry),
                "repo": self.repo,
                "path": self.worktree_path,
                "branch": self.branch,
                "force": self.force,
                "agent_id": self.agent_id,
                "status": self.status,
                "phase": self.phase,
                "phase_label": PHASE_LABELS.get(self.phase, self.phase),
                "cancelable": self.cancelable and self.status == "running",
                "error": self.error,
                "timed_out": self.timed_out,
                "tree_terminated": self.tree_terminated,
                "result": dict(self.result),
                "worktree_state": dict(self.worktree_state),
                "created_at": self.created_at,
                "updated_at": self.updated_at,
                "finished_at": self.finished_at,
                "elapsed_ms": elapsed_ms,
            }


_REGISTRY_LOCK = threading.Lock()
_ACTIVE_BY_KEY: dict[str, WorktreeJob] = {}
_JOBS_BY_ID: dict[str, WorktreeJob] = {}


def _prune_old_jobs_locked() -> None:
    if len(_JOBS_BY_ID) <= MAX_RETAINED_JOBS:
        return
    finished = [
        (job.updated_at, jid)
        for jid, job in _JOBS_BY_ID.items()
        if job.status != "running"
    ]
    finished.sort()
    overflow = len(_JOBS_BY_ID) - MAX_RETAINED_JOBS
    for _, jid in finished[:overflow]:
        _JOBS_BY_ID.pop(jid, None)


def _log_job(job: WorktreeJob, event: str, **extra: Any) -> None:
    elapsed_ms = int((time.monotonic() - job.started_monotonic) * 1000)
    payload = {
        "event": event,
        "entry": job.entry,
        "job_id": job.job_id,
        "worktree": job.worktree_path,
        "phase": job.phase,
        "status": job.status,
        "elapsed_ms": elapsed_ms,
        "timed_out": job.timed_out,
        "tree_terminated": job.tree_terminated,
    }
    if job.worktree_state:
        payload["dir_exists"] = job.worktree_state.get("dir_exists")
        payload["git_registered"] = job.worktree_state.get("git_registered")
        payload["partial_state"] = job.worktree_state.get("partial_state")
    payload.update(extra)
    logger.info("worktree_op %s", payload)


def inspect_worktree_state(repo_root: str | Path, target_path: str | Path) -> dict[str, Any]:
    """Return actual disk existence and Git worktree registration state."""
    base = git_tree._repo(str(repo_root) if repo_root else None)
    target = Path(str(target_path)).expanduser().resolve()
    dir_exists = target.exists() or worktree_env._is_link(target)
    wt_entry = None
    try:
        _, wt_entry = git_tree._worktree_at(
            base, str(target), include_status=False,
        )
    except Exception:
        wt_entry = None
    git_registered = bool(wt_entry)
    if dir_exists and git_registered:
        partial_state = "active"
    elif dir_exists and not git_registered:
        partial_state = "dir_only"
    elif not dir_exists and git_registered:
        partial_state = "git_only"
    else:
        partial_state = "removed"
    return {
        "path": str(target),
        "dir_exists": dir_exists,
        "git_registered": git_registered,
        "locked": bool(wt_entry and wt_entry.get("locked")),
        "is_main": bool(wt_entry and wt_entry.get("label") == "主工作树") or (path_key(target) == path_key(base)),
        "branch": str((wt_entry or {}).get("branch") or ""),
        "detached": bool(wt_entry and not wt_entry.get("branch")),
        "partial_state": partial_state,
    }


def _describe_partial_state(state: dict[str, Any]) -> str:
    partial = state.get("partial_state")
    if partial == "dir_only":
        return "（真实状态：Git 工作树登记已移除，但工作目录仍残留，可重试删除以清理残留目录）"
    if partial == "git_only":
        return "（真实状态：工作目录已不存在，但本机 Git worktree 登记仍残留，可重试删除以执行清理登记）"
    if partial == "active":
        return "（真实状态：工作目录与本机 Git worktree 登记均仍存在）"
    return "（真实状态：工作目录与 Git worktree 登记均已移除）"


def _inspect_orphaned_dir_blockers(target: Path, base: Path | None = None) -> list[str]:
    """Check whether an orphaned directory contains anything besides shared links and Python caches."""
    blockers: list[str] = []
    if not target.is_dir():
        return blockers
    repo_links = {name for name, _ in worktree_env.repo_linked_entries(target, base)} if base is not None else set()
    for root, dirs, files in os.walk(target, topdown=True, followlinks=False):
        root_path = Path(root)
        keep_dirs: list[str] = []
        for name in sorted(dirs):
            child = root_path / name
            rel = child.relative_to(target).as_posix()
            if rel in repo_links:
                continue
            if worktree_env.is_shared_env_path(target, rel) or worktree_env.is_python_cache_path(rel):
                continue
            if worktree_env._is_link(child):
                blockers.append(rel + "/")
                continue
            keep_dirs.append(name)
        dirs[:] = keep_dirs
        for name in sorted(files):
            child = root_path / name
            rel = child.relative_to(target).as_posix()
            if rel in repo_links:
                continue
            if worktree_env.is_python_cache_path(rel) or worktree_env.is_shared_env_path(target, rel):
                continue
            blockers.append(rel)
    return blockers


def _directory_removal_error(exc: OSError, state: dict[str, Any]) -> str:
    if isinstance(exc, PermissionError):
        return (
            f"清理残留目录失败：{exc}"
            "（存在由 Codex 沙箱等账户锁定或当前用户无权访问的文件，自动修复权限未成功；"
            "请以管理员身份运行 FlowPilot 后重试）"
            + _describe_partial_state(state)
        )
    return f"清理残留目录失败：{exc}{_describe_partial_state(state)}"


def _is_retryable_removal_error(error: OSError) -> bool:
    if isinstance(error, (PermissionError, FileNotFoundError)):
        return True
    if getattr(error, "winerror", None) in (5, 32, 33, 145):
        return True
    return getattr(error, "errno", None) in (
        errno.EACCES,
        errno.EPERM,
        errno.EBUSY,
        errno.ENOTEMPTY,
        errno.EEXIST,
    )


def _remove_dir_once(target: Path) -> None:
    """Remove one directory tree after unlinking links without following them."""
    if worktree_env._is_link(target):
        if os.name == "nt":
            os.rmdir(target)
        else:
            os.unlink(target)
        return
    if not target.exists():
        return

    for root, dirs, files in os.walk(target, topdown=True, followlinks=False):
        root_path = Path(root)
        for name in list(dirs):
            child = root_path / name
            if worktree_env._is_link(child):
                dirs.remove(name)
                if os.name == "nt":
                    os.rmdir(child)
                else:
                    os.unlink(child)
        for name in files:
            child = root_path / name
            if worktree_env._is_link(child):
                os.unlink(child)

    def _on_error(func, path, exc_info):
        try:
            os.chmod(path, 0o700)
            func(path)
        except OSError:
            raise exc_info[1]

    shutil.rmtree(target, onerror=_on_error)


def _remove_dir_safely(target: Path, *, _allow_acl_repair: bool = True) -> None:
    """Remove a directory tree after shared environment links have been unlinked."""
    acl_repaired = False
    attempt = 0
    while True:
        attempt += 1
        if not target.exists() and not worktree_env._is_link(target):
            return
        try:
            _remove_dir_once(target)
        except OSError as exc:
            if not target.exists() and not worktree_env._is_link(target):
                return
            if (
                isinstance(exc, PermissionError)
                and _allow_acl_repair
                and not acl_repaired
            ):
                acl_repaired = True
                if worktree_env.repair_windows_access(target, target):
                    continue
            if attempt >= REMOVAL_RETRY_ATTEMPTS or not _is_retryable_removal_error(exc):
                raise
            time.sleep(REMOVAL_RETRY_DELAY_SECONDS * attempt)
        else:
            if not target.exists() and not worktree_env._is_link(target):
                return
            if attempt >= REMOVAL_RETRY_ATTEMPTS:
                raise OSError(f"删除目录后仍存在残留：{target}")
            time.sleep(REMOVAL_RETRY_DELAY_SECONDS * attempt)


def _set_phase(job: WorktreeJob, phase: str) -> None:
    with job.lock:
        job.phase = phase
        job.updated_at = _now_iso()
    _log_job(job, "phase")


def _enter_physical_phase(job: WorktreeJob, phase: str) -> None:
    """Atomically check cancellation and lock out further cancel requests."""
    with job.lock:
        if job.cancel_event.is_set():
            raise process_tree.ProcessCancelledError(
                ["worktree-delete"],
                elapsed=time.monotonic() - job.started_monotonic,
                tree_terminated=True,
            )
        job.cancelable = False
        job.phase = phase
        job.updated_at = _now_iso()
    _log_job(job, "enter_physical")


def _validate_removal_state(
    state: dict[str, Any],
    *,
    expected_branch: str = "",
    validate_state: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    if state["is_main"]:
        raise WorktreeOpError("不能删除主工作树。", status_code=409, state=state)
    if state["locked"]:
        raise WorktreeOpError("工作树已锁定，请先在 Git 中解锁后再删除。", status_code=409, state=state)
    if state["branch"] in ("main", "master"):
        raise WorktreeOpError("main/master 工作树受保护，不能删除。", status_code=409, state=state)
    if expected_branch and state["git_registered"] and state["branch"] != expected_branch:
        raise WorktreeOpError(
            f"工作树当前分支为 {state['branch'] or '分离 HEAD'}，与预期分支 {expected_branch} 不一致，已停止清理。",
            status_code=409,
            state=state,
        )
    if validate_state is not None:
        validate_state(state)


def _require_removal_confirmation(
    target: Path,
    issues: dict[str, list[str]],
    state: dict[str, Any],
    confirmation_token: str,
    *,
    cancel_event: threading.Event | None = None,
) -> bool:
    if issues.get("uncommitted"):
        raise WorktreeOpError(
            worktree_env.format_removal_issues(issues),
            status_code=409,
            state=state,
        )
    if not (issues.get("untracked") or issues.get("ignored")):
        return False
    confirmation = worktree_env.removal_confirmation(
        target,
        issues,
        cancel_event=cancel_event,
    )
    token = str(confirmation_token or "").strip()
    if token and secrets.compare_digest(
        token.encode("utf-8", "surrogatepass"),
        str(confirmation["token"]).encode("ascii"),
    ):
        return True
    raise WorktreeConfirmationRequired(
        str(confirmation["message"]),
        confirmation=confirmation,
        state=state,
    )


def _inspect_delete_requirements(
    base: Path,
    target: Path,
    state: dict[str, Any],
    *,
    confirmation_token: str = "",
    require_clean_operation: bool = False,
    cancel_event: threading.Event | None = None,
) -> bool:
    partial = state["partial_state"]
    if partial in ("removed", "git_only"):
        return False
    if partial == "dir_only":
        blockers = _inspect_orphaned_dir_blockers(target, base)
        if not blockers:
            return False
        issues = {"uncommitted": [], "untracked": blockers, "ignored": []}
        return _require_removal_confirmation(
            target,
            issues,
            state,
            confirmation_token,
            cancel_event=cancel_event,
        )
    if require_clean_operation and git_tree._operation_blocker(target):
        raise WorktreeOpError(
            "无法确认工作树状态或有未完成的 Git 操作（如 merge/rebase/cherry-pick）。",
            status_code=409,
            state=state,
        )
    issues = worktree_env.inspect_removal(
        target,
        timeout=30,
        cancel_event=cancel_event,
    )
    return _require_removal_confirmation(
        target,
        issues,
        state,
        confirmation_token,
        cancel_event=cancel_event,
    )


def _tracked_worktree_paths(
    target: Path,
    *,
    cancel_event: threading.Event | None = None,
) -> set[str]:
    try:
        return set(worktree_env._git_paths(
            target,
            "ls-files",
            "-z",
            cancel_event=cancel_event,
        ))
    except worktree_env.WorktreeRemovalError:
        return set()


def preflight_worktree_delete(
    *,
    repo: str,
    worktree_path: str,
    confirmation_token: str = "",
    expected_branch: str = "",
    require_clean_operation: bool = False,
    validate_state: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Validate a deletion before starting a job or prompting for confirmation."""
    base = git_tree._repo(repo or None)
    target = Path(str(worktree_path)).expanduser().resolve()
    state = inspect_worktree_state(base, target)
    _validate_removal_state(
        state,
        expected_branch=expected_branch,
        validate_state=validate_state,
    )
    try:
        confirmed = _inspect_delete_requirements(
            base,
            target,
            state,
            confirmation_token=confirmation_token,
            require_clean_operation=require_clean_operation,
        )
    except worktree_env.WorktreeRemovalError as exc:
        raise WorktreeOpError(str(exc), status_code=409, state=state) from exc
    return {
        "state": state,
        "requires_confirmation": confirmed,
    }


def _run_removal_pipeline(
    job: WorktreeJob,
    *,
    expected_branch: str = "",
    require_clean_operation: bool = False,
    validate_state: Callable[[dict[str, Any]], None] | None = None,
    on_success: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    base = git_tree._repo(job.repo or None)
    target = Path(job.worktree_path).expanduser().resolve()
    key = job.worktree_key

    try:
        _set_phase(job, "checking")
        if job.cancel_event.is_set():
            raise process_tree.ProcessCancelledError(["worktree-delete"], tree_terminated=True)

        state = inspect_worktree_state(base, target)
        with job.lock:
            job.worktree_state = state
            if not job.branch and state.get("branch"):
                job.branch = str(state["branch"])

        _validate_removal_state(
            state,
            expected_branch=expected_branch,
            validate_state=validate_state,
        )

        partial = state["partial_state"]
        if partial == "removed":
            # Already gone on disk and in Git; allow caller's on_success to sync DB if needed.
            if on_success:
                _set_phase(job, "updating_db")
                extra = on_success({"path": str(target), "branch": job.branch, "state": state})
                if isinstance(extra, dict):
                    return {"path": str(target), "branch": job.branch, "worktree_state": state, **extra}
            return {"path": str(target), "branch": job.branch, "worktree_state": state, "recovered": True}

        if partial == "git_only":
            # Directory is already absent; only prune Git registration.
            _enter_physical_phase(job, "pruning")
            git_tree._run(base, ["worktree", "prune"], check=False, timeout=30)
            after_state = inspect_worktree_state(base, target)
            with job.lock:
                job.worktree_state = after_state
            if after_state["git_registered"] or after_state["dir_exists"]:
                raise WorktreeOpError(
                    "清理残留 Git 工作树登记失败" + _describe_partial_state(after_state),
                    status_code=409,
                    state=after_state,
                )
            payload = {"path": str(target), "branch": job.branch, "recovered": True, "worktree_state": after_state}
            if on_success:
                _set_phase(job, "updating_db")
                extra = on_success(payload)
                if isinstance(extra, dict):
                    payload.update(extra)
            return payload

        if partial == "dir_only":
            # Git registration already gone, orphaned directory remains.
            _inspect_delete_requirements(
                base,
                target,
                state,
                confirmation_token=job.confirmation_token,
                cancel_event=job.cancel_event,
            )
            _enter_physical_phase(job, "unlinking_env")
            worktree_env.unlink_shared_env_for_removal(target, base)
            _set_phase(job, "removing_worktree")
            try:
                _remove_dir_safely(target)
            except OSError as exc:
                after_state = inspect_worktree_state(base, target)
                with job.lock:
                    job.worktree_state = after_state
                raise WorktreeOpError(
                    _directory_removal_error(exc, after_state),
                    status_code=409,
                    state=after_state,
                ) from exc
            after_state = inspect_worktree_state(base, target)
            with job.lock:
                job.worktree_state = after_state
            if after_state["dir_exists"] or after_state["git_registered"]:
                raise WorktreeOpError(
                    "残留工作树目录未完全移除" + _describe_partial_state(after_state),
                    status_code=409,
                    state=after_state,
                )
            payload = {"path": str(target), "branch": job.branch, "recovered": True, "worktree_state": after_state}
            if on_success:
                _set_phase(job, "updating_db")
                extra = on_success(payload)
                if isinstance(extra, dict):
                    payload.update(extra)
            return payload

        # Normal active worktree path
        allow_discard = _inspect_delete_requirements(
            base,
            target,
            state,
            confirmation_token=job.confirmation_token,
            require_clean_operation=require_clean_operation,
            cancel_event=job.cancel_event,
        )
        tracked_paths = _tracked_worktree_paths(
            target,
            cancel_event=job.cancel_event,
        )

        # Point of no return: physical removal starts here; cancel is now disallowed.
        _enter_physical_phase(job, "cleaning_cache")
        worktree_env.remove_python_caches(target)
        _set_phase(job, "unlinking_env")

        worktree_env.unlink_shared_env_for_removal(target, base)

        _set_phase(job, "removing_worktree")
        args = ["worktree", "remove"] + (["--force"] if allow_discard else []) + [str(target)]
        with git_tree._repo_lock(git_tree._repo_key(base)):
            result = git_tree._run(base, args, check=False, timeout=120)

        after_state = inspect_worktree_state(base, target)
        if after_state["dir_exists"] and not after_state["git_registered"]:
            # Git 在 Windows 上可能已经移除工作树登记，却因权限或占用删除目录失败。
            _set_phase(job, "removing_worktree")
            try:
                if not allow_discard:
                    blockers = [
                        item for item in _inspect_orphaned_dir_blockers(target, base)
                        if item.rstrip("/") not in tracked_paths
                    ]
                    if blockers:
                        issues = {
                            "uncommitted": [],
                            "untracked": blockers,
                            "ignored": [],
                        }
                        allow_discard = _require_removal_confirmation(
                            target,
                            issues,
                            after_state,
                            job.confirmation_token,
                            cancel_event=job.cancel_event,
                        )
                worktree_env.unlink_shared_env_for_removal(target, base)
                _remove_dir_safely(target)
            except OSError as exc:
                after_state = inspect_worktree_state(base, target)
                with job.lock:
                    job.worktree_state = after_state
                raise WorktreeOpError(
                    _directory_removal_error(exc, after_state),
                    status_code=409,
                    state=after_state,
                ) from exc
            after_state = inspect_worktree_state(base, target)
        elif after_state["git_registered"] and not after_state["dir_exists"]:
            _set_phase(job, "pruning")
            with git_tree._repo_lock(git_tree._repo_key(base)):
                git_tree._run(base, ["worktree", "prune"], check=False, timeout=30)
            after_state = inspect_worktree_state(base, target)
        elif after_state["dir_exists"] and after_state["git_registered"]:
            if target.is_dir() and (target / ".git").exists():
                worktree_env.link_shared_env(base, target)
            if result.returncode:
                raise WorktreeOpError(
                    f"{git_tree._failure_text(result)}{_describe_partial_state(after_state)}",
                    status_code=409,
                    state=after_state,
                )
        with job.lock:
            job.worktree_state = after_state
        if after_state["dir_exists"] or after_state["git_registered"]:
            raise WorktreeOpError(
                "工作树未能完全移除，请核对真实状态后重试" + _describe_partial_state(after_state),
                status_code=409,
                state=after_state,
            )

        payload = {
            "path": str(target),
            "branch": job.branch,
            "worktree_state": after_state,
        }
        if on_success:
            _set_phase(job, "updating_db")
            extra = on_success(payload)
            if isinstance(extra, dict):
                payload.update(extra)
        return payload

    except process_tree.ProcessCancelledError as exc:
        after_state = inspect_worktree_state(base, target)
        with job.lock:
            job.status = "cancelled"
            job.phase = "cancelled"
            job.cancelable = False
            job.tree_terminated = bool(exc.tree_terminated)
            job.error = "已取消工作树删除，未删除目录。"
            job.worktree_state = after_state
            job.finished_at = _now_iso()
            job.updated_at = job.finished_at
            job.elapsed_ms = int((time.monotonic() - job.started_monotonic) * 1000)
        _log_job(job, "cancelled")
        raise
    except (worktree_env.WorktreeRemovalError, worktree_env.PythonCacheCleanupError, git_tree.GitError, WorktreeOpError) as exc:
        after_state = getattr(exc, "state", None) or inspect_worktree_state(base, target)
        timed_out = bool(getattr(exc, "timed_out", False))
        tree_terminated = bool(getattr(exc, "tree_terminated", False))
        with job.lock:
            job.status = "failed"
            job.phase = "failed"
            job.cancelable = False
            job.timed_out = timed_out
            job.tree_terminated = tree_terminated
            job.error = str(exc)
            job.worktree_state = after_state
            job.finished_at = _now_iso()
            job.updated_at = job.finished_at
            job.elapsed_ms = int((time.monotonic() - job.started_monotonic) * 1000)
        _log_job(job, "failed", error=str(exc))
        if isinstance(exc, WorktreeOpError):
            raise
        raise WorktreeOpError(
            str(exc),
            status_code=409,
            timed_out=timed_out,
            tree_terminated=tree_terminated,
            state=after_state,
        ) from exc
    except Exception as exc:
        after_state = inspect_worktree_state(base, target)
        with job.lock:
            job.status = "failed"
            job.phase = "failed"
            job.cancelable = False
            job.error = str(exc)
            job.worktree_state = after_state
            job.finished_at = _now_iso()
            job.updated_at = job.finished_at
            job.elapsed_ms = int((time.monotonic() - job.started_monotonic) * 1000)
        _log_job(job, "failed", error=str(exc))
        raise WorktreeOpError(str(exc), status_code=500, state=after_state) from exc
    finally:
        with _REGISTRY_LOCK:
            if _ACTIVE_BY_KEY.get(key) is job:
                _ACTIVE_BY_KEY.pop(key, None)
            _prune_old_jobs_locked()
        job.done_event.set()


def _create_job(
    *,
    entry: str,
    repo: str,
    worktree_path: str,
    branch: str = "",
    force: bool = False,
    confirmation_token: str = "",
    agent_id: str = "",
) -> WorktreeJob:
    target = Path(str(worktree_path)).expanduser().resolve()
    key = path_key(target)
    if not key:
        raise WorktreeOpError("缺少工作树路径。", status_code=400)
    with _REGISTRY_LOCK:
        active = _ACTIVE_BY_KEY.get(key)
        if active is not None and active.status == "running":
            snap = active.to_dict()
            raise WorktreeBusyError(
                f"该工作树正在被「{snap['entry_label']}」操作（{snap['phase_label']}），请勿重复提交。",
                active_job=snap,
            )
        job = WorktreeJob(
            job_id=str(uuid4()),
            entry=entry,
            repo=str(repo or ""),
            worktree_path=str(target),
            worktree_key=key,
            branch=str(branch or ""),
            force=bool(force),
            confirmation_token=str(confirmation_token or ""),
            agent_id=str(agent_id or ""),
        )
        _ACTIVE_BY_KEY[key] = job
        _JOBS_BY_ID[job.job_id] = job
    _log_job(job, "started")
    return job


def run_worktree_delete_sync(
    *,
    entry: str,
    repo: str,
    worktree_path: str,
    branch: str = "",
    force: bool = False,
    confirmation_token: str = "",
    agent_id: str = "",
    expected_branch: str = "",
    require_clean_operation: bool = False,
    validate_state: Callable[[dict[str, Any]], None] | None = None,
    on_success: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Execute worktree deletion synchronously while holding the unified per-worktree mutex."""
    job = _create_job(
        entry=entry,
        repo=repo,
        worktree_path=worktree_path,
        branch=branch,
        force=force,
        confirmation_token=confirmation_token,
        agent_id=agent_id,
    )
    result = _run_removal_pipeline(
        job,
        expected_branch=expected_branch,
        require_clean_operation=require_clean_operation,
        validate_state=validate_state,
        on_success=on_success,
    )
    with job.lock:
        job.status = "succeeded"
        job.phase = "succeeded"
        job.cancelable = False
        job.result = dict(result)
        job.finished_at = _now_iso()
        job.updated_at = job.finished_at
        job.elapsed_ms = int((time.monotonic() - job.started_monotonic) * 1000)
    _log_job(job, "succeeded")
    return result


def start_worktree_delete_job(
    *,
    entry: str,
    repo: str,
    worktree_path: str,
    branch: str = "",
    force: bool = False,
    confirmation_token: str = "",
    agent_id: str = "",
    expected_branch: str = "",
    require_clean_operation: bool = False,
    validate_state: Callable[[dict[str, Any]], None] | None = None,
    on_success: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    on_complete: Callable[[WorktreeJob], None] | None = None,
) -> dict[str, Any]:
    """Start a background worktree deletion job and return its initial snapshot immediately."""
    job = _create_job(
        entry=entry,
        repo=repo,
        worktree_path=worktree_path,
        branch=branch,
        force=force,
        confirmation_token=confirmation_token,
        agent_id=agent_id,
    )

    def _worker() -> None:
        try:
            result = _run_removal_pipeline(
                job,
                expected_branch=expected_branch,
                require_clean_operation=require_clean_operation,
                validate_state=validate_state,
                on_success=on_success,
            )
            with job.lock:
                job.status = "succeeded"
                job.phase = "succeeded"
                job.cancelable = False
                job.result = dict(result)
                job.finished_at = _now_iso()
                job.updated_at = job.finished_at
                job.elapsed_ms = int((time.monotonic() - job.started_monotonic) * 1000)
            _log_job(job, "succeeded")
        except (process_tree.ProcessCancelledError, WorktreeOpError):
            pass
        finally:
            if on_complete is not None:
                try:
                    on_complete(job)
                except Exception:
                    logger.exception("worktree_op on_complete failed for job=%s", job.job_id)

    thread = threading.Thread(target=_worker, name=f"worktree-op-{job.job_id[:8]}", daemon=True)
    thread.start()
    return job.to_dict()


def cancel_worktree_job(job_id: str) -> dict[str, Any]:
    with _REGISTRY_LOCK:
        job = _JOBS_BY_ID.get(job_id)
    if job is None:
        raise KeyError("未找到对应的工作树删除任务。")
    with job.lock:
        if job.status != "running":
            return job.to_dict()
        if not job.cancelable:
            raise WorktreeCancelRejectedError(
                "已进入物理删除阶段，暂不能中断；您可以先关闭弹窗查看其他内容。"
            )
        job.cancel_event.set()
        job.updated_at = _now_iso()
    _log_job(job, "cancel_requested")
    # Wait briefly for the worker to terminate the Git process tree cleanly.
    job.done_event.wait(timeout=3.0)
    return job.to_dict()


def get_worktree_job(job_id: str) -> dict[str, Any] | None:
    with _REGISTRY_LOCK:
        job = _JOBS_BY_ID.get(job_id)
    return job.to_dict() if job is not None else None


def list_worktree_jobs(
    *,
    repo: str = "",
    worktree_path: str = "",
    agent_id: str = "",
    active_only: bool = False,
) -> list[dict[str, Any]]:
    repo_key = path_key(repo) if repo else ""
    wt_key = path_key(worktree_path) if worktree_path else ""
    with _REGISTRY_LOCK:
        jobs = list(_JOBS_BY_ID.values())
    items: list[dict[str, Any]] = []
    for job in jobs:
        if active_only and job.status != "running":
            continue
        if repo_key and path_key(job.repo) != repo_key:
            continue
        if wt_key and job.worktree_key != wt_key:
            continue
        if agent_id and job.agent_id != agent_id:
            continue
        items.append(job.to_dict())
    items.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    return items
