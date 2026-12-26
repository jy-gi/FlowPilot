"""Share the main checkout's ignored test environments with linked worktrees."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat
import subprocess
import threading

import process_tree

SHARED_DIRS = (".venv", "node_modules")
PYTHON_CACHE_DIRS = ("__pycache__", ".pytest_cache")
PYTHON_CACHE_SUFFIXES = (".pyc", ".pyo")
REMOVAL_LIST_LIMIT = 8
SAFE_GIT_PREFIX = (
    "git",
    "--no-optional-locks",
    "-c", "core.fsmonitor=false",
    "-c", "core.quotepath=false",
)


class WorktreeRemovalError(RuntimeError):
    """Raised when the worktree state cannot be inspected safely."""

    def __init__(self, message: str, *, timed_out: bool = False, tree_terminated: bool = False):
        super().__init__(message)
        self.timed_out = timed_out
        self.tree_terminated = tree_terminated


class PythonCacheCleanupError(RuntimeError):
    """Raised when a known-safe Python cache cannot be removed."""

    def __init__(self, path: str, reason: str):
        self.path = path
        self.reason = reason
        super().__init__(
            f"清理 Python 缓存失败，已停止移除工作树：{path}（{reason}）"
        )


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        return bool(is_junction()) if callable(is_junction) else False
    except OSError:
        return False


_WINDOWS = os.name == "nt"


def _collect_denied_paths(target: Path, limit: int = 32) -> list[Path]:
    """Return paths the current user cannot enumerate (typically sandbox-owned)."""
    denied: list[Path] = []
    pending = [target]
    while pending and len(denied) < limit:
        current = pending.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
                    except OSError:
                        continue
        except PermissionError:
            denied.append(current)
        except OSError:
            continue
    return denied


def _windows_principal() -> str:
    user = os.environ.get("USERNAME", "").strip()
    domain = os.environ.get("USERDOMAIN", "").strip()
    if not user:
        return ""
    return f"{domain}\\{user}" if domain else user


def _grant_windows_access_with_sandbox(paths: list[Path], cwd: Path) -> bool:
    if not _WINDOWS or not paths:
        return False
    principal = _windows_principal()
    if not principal:
        return False
    try:
        import codex_adapter
        binary = codex_adapter.executable()
    except Exception:
        binary = None
    if not binary:
        return False
    script = " & ".join(
        f'icacls "{path}" /grant "{principal}:(OI)(CI)F" /T /C /Q'
        for path in paths
    )
    try:
        result = subprocess.run(
            [binary, "sandbox", "cmd", "/c", script],
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def repair_windows_access(target, worktree=None) -> bool:
    """Best-effort ACL repair for files locked to the Codex Windows sandbox account.

    Codex sandbox directories (for example ``.pytest_cache``) are owned by the
    sandbox account and can deny the desktop user access, making cleanup fail
    with PermissionError on every retry. The sandbox account can grant the
    current user access again through the Codex CLI sandbox runner.
    """
    if not _WINDOWS:
        return False
    target_path = Path(target)
    cwd = Path(worktree) if worktree else target_path
    if not cwd.is_dir():
        cwd = cwd.parent
    denied = _collect_denied_paths(target_path)
    if not denied:
        denied = [target_path]
    return _grant_windows_access_with_sandbox(denied, cwd)


def _create_link(source: Path, target: Path) -> None:
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(source), str(target))
    else:
        os.symlink(source, target, target_is_directory=True)


def _points_into_repo(link_path: Path, main_repo: Path) -> bool:
    if not _is_link(link_path):
        return False
    try:
        resolved = os.path.normcase(str(link_path.resolve()))
        norm_main = os.path.normcase(str(main_repo.resolve()))
        return resolved == norm_main or resolved.startswith(norm_main + os.sep)
    except OSError:
        return False


def repo_linked_entries(worktree, main_repo) -> list[tuple[str, Path]]:
    tree = Path(worktree)
    main = Path(main_repo)
    if not tree.is_dir():
        return []
    entries = []
    for child in tree.iterdir():
        if _is_link(child) and _points_into_repo(child, main):
            try:
                entries.append((child.name, child.resolve()))
            except OSError:
                continue
    return entries


def link_shared_env(main_repo, worktree) -> list[str]:
    """Link missing shared environments from the main checkout into a worktree."""
    main = Path(main_repo).resolve()
    tree = Path(worktree).resolve()
    if tree == main or not tree.is_dir():
        return []
    linked = []
    for name in SHARED_DIRS:
        source, target = main / name, tree / name
        if not source.is_dir() or target.exists() or _is_link(target):
            continue
        try:
            _create_link(source, target)
        except OSError:
            continue
        linked.append(name)
    return linked


def unlink_shared_env(worktree, *, strict: bool = False) -> list[str]:
    """Remove shared environment links without touching the linked directories."""
    tree = Path(worktree)
    removed = []
    if not tree.is_dir():
        return removed
    for name in SHARED_DIRS:
        target = tree / name
        if not _is_link(target):
            continue
        try:
            if os.name == "nt":
                os.rmdir(target)
            else:
                os.unlink(target)
        except OSError as error:
            if strict:
                raise WorktreeRemovalError(
                    f"无法解除共享环境链接 {target}（{error}）"
                ) from error
            continue
        removed.append(name)
    return removed


def unlink_shared_env_for_removal(worktree, main_repo) -> list[str]:
    """Unlink shared and repository-targeting entries, rolling back on failure."""
    tree = Path(worktree)
    candidates: dict[str, tuple[Path, Path | None]] = {}
    for name in SHARED_DIRS:
        link_path = tree / name
        if _is_link(link_path):
            try:
                resolved = link_path.resolve()
            except OSError:
                resolved = Path(main_repo) / name
            candidates[os.path.normcase(str(link_path))] = (link_path, resolved)
    for name, resolved in repo_linked_entries(tree, main_repo):
        link_path = tree / name
        candidates[os.path.normcase(str(link_path))] = (link_path, resolved)
    removed: list[tuple[Path, Path | None]] = []
    try:
        for link_path, resolved in candidates.values():
            if os.name == "nt" and (link_path.is_dir() or getattr(link_path, "is_junction", lambda: False)()):
                os.rmdir(link_path)
            else:
                os.unlink(link_path)
            removed.append((link_path, resolved))
    except OSError as error:
        for link_path, resolved in removed:
            if resolved is None:
                continue
            try:
                _create_link(resolved, link_path)
            except OSError:
                pass
        raise WorktreeRemovalError(f"无法解除链接 {link_path}（{error}）") from error
    return [link_path.name for link_path, _ in removed]


def unexpected_ignored(worktree, raw: bytes) -> list[str]:
    """Filter shared environment links out of ignored-file listings."""
    tree = Path(worktree)
    entries = raw.decode("utf-8", "replace").splitlines()
    return [
        entry for entry in entries
        if entry.strip()
        and not is_python_cache_path(entry.strip())
        and not is_shared_env_path(tree, entry.strip())
    ]


def is_python_cache_path(value: str) -> bool:
    """Return whether a worktree-relative path is regenerable Python cache."""
    parts = [
        part for part in str(value or "").replace("\\", "/").split("/") if part
    ]
    if any(part in PYTHON_CACHE_DIRS for part in parts):
        return True
    if not parts:
        return False
    return Path(parts[-1]).suffix.lower() in PYTHON_CACHE_SUFFIXES


def is_shared_env_path(worktree, value: str) -> bool:
    """Return whether a path belongs to a linked shared test environment."""
    parts = [
        part for part in str(value or "").replace("\\", "/").split("/") if part
    ]
    if not parts or (parts[0] not in SHARED_DIRS and parts[0] != "data"):
        return False
    return _is_link(Path(worktree) / parts[0])


def _run_safe_git(
    worktree,
    *args: str,
    timeout: float = 30,
    cancel_event: threading.Event | None = None,
) -> process_tree.ManagedRunResult:
    cmd = [*SAFE_GIT_PREFIX, "-C", str(worktree), *args]
    try:
        return process_tree.run_managed(
            cmd,
            timeout=timeout,
            cancel_event=cancel_event,
        )
    except subprocess.TimeoutExpired as exc:
        raise WorktreeRemovalError(
            f"检查工作树状态超时（超过 {int(timeout)} 秒），已终止 Git 进程树，未执行删除。",
            timed_out=True,
            tree_terminated=bool(getattr(exc, "tree_terminated", True)),
        ) from exc
    except FileNotFoundError as exc:
        raise WorktreeRemovalError("未找到 Git，无法检查工作树状态。") from exc


def _git_paths(
    worktree,
    *args: str,
    timeout: float = 30,
    cancel_event: threading.Event | None = None,
) -> list[str]:
    result = _run_safe_git(worktree, *args, timeout=timeout, cancel_event=cancel_event)
    if result.returncode:
        detail = (
            result.stderr or result.stdout
        ).decode("utf-8", "replace").strip()
        raise WorktreeRemovalError(
            f"无法检查工作树状态：{detail or 'Git 命令执行失败。'}"
        )
    return [
        item.decode("utf-8", "replace")
        for item in result.stdout.split(b"\0")
        if item
    ]


def _status_paths(
    worktree,
    *,
    timeout: float = 30,
    cancel_event: threading.Event | None = None,
) -> tuple[list[str], list[str]]:
    records = _run_safe_git(
        worktree,
        "status", "--porcelain=v1", "-z", "-unormal",
        timeout=timeout,
        cancel_event=cancel_event,
    )
    if records.returncode:
        detail = (
            records.stderr or records.stdout
        ).decode("utf-8", "replace").strip()
        raise WorktreeRemovalError(
            f"无法检查工作树状态：{detail or 'Git 命令执行失败。'}"
        )
    chunks = records.stdout.split(b"\0")
    uncommitted: list[str] = []
    untracked: list[str] = []
    cursor = 0
    while cursor < len(chunks):
        record = chunks[cursor]
        cursor += 1
        if not record:
            continue
        if len(record) < 4 or record[2:3] != b" ":
            raise WorktreeRemovalError(
                "Git 返回了无法解析的工作树状态。"
            )
        code = record[:2].decode("ascii", "replace")
        if "R" in code or "C" in code:
            cursor += 1
        path = record[3:].decode("utf-8", "replace")
        if code == "??":
            untracked.append(path)
        else:
            uncommitted.append(path)
    return sorted(set(uncommitted)), sorted(set(untracked))


def inspect_removal(
    worktree,
    *,
    timeout: float = 30,
    cancel_event: threading.Event | None = None,
) -> dict[str, list[str]]:
    """Classify content that prevents removing a worktree safely."""
    tree = Path(worktree)
    uncommitted, untracked = _status_paths(
        tree, timeout=timeout, cancel_event=cancel_event,
    )
    blocked_untracked = [
        path for path in untracked
        if not (
            is_python_cache_path(path)
            or is_shared_env_path(tree, path)
        )
    ]
    ignored = _git_paths(
        tree,
        "ls-files", "--others", "--ignored", "--exclude-standard",
        "--directory", "-z",
        timeout=timeout,
        cancel_event=cancel_event,
    )
    blocked_ignored = [
        path for path in ignored
        if not (
            is_python_cache_path(path)
            or is_shared_env_path(tree, path)
        )
    ]
    return {
        "uncommitted": uncommitted,
        "untracked": sorted(set(blocked_untracked)),
        "ignored": sorted(set(blocked_ignored)),
    }


def _hash_removal_path(
    hasher,
    root: Path,
    relative: str,
    *,
    cancel_event: threading.Event | None = None,
) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise process_tree.ProcessCancelledError(["worktree-delete"], tree_terminated=True)
    clean = str(relative or "").rstrip("/")
    hasher.update(b"\0path\0")
    hasher.update(clean.encode("utf-8", "surrogatepass"))
    if not clean or Path(clean).is_absolute() or ".." in Path(clean).parts:
        raise WorktreeRemovalError("待清理内容路径不合法，无法生成确认快照。")
    path = root / clean
    try:
        info = path.lstat()
    except FileNotFoundError:
        hasher.update(b"\0missing\0")
        return
    except OSError as exc:
        raise WorktreeRemovalError(
            f"无法检查待清理内容 {clean}：{exc}"
        ) from exc
    if _is_link(path):
        try:
            target = os.readlink(path)
        except OSError:
            target = str(path)
        hasher.update(b"\0link\0")
        hasher.update(str(target).encode("utf-8", "surrogatepass"))
        return
    if stat.S_ISDIR(info.st_mode):
        hasher.update(b"\0dir\0")
        try:
            children = sorted(path.iterdir(), key=lambda child: child.name)
        except OSError as exc:
            raise WorktreeRemovalError(
                f"无法读取待清理目录 {clean}：{exc}"
            ) from exc
        for child in children:
            _hash_removal_path(
                hasher,
                root,
                f"{clean}/{child.name}",
                cancel_event=cancel_event,
            )
        return
    if stat.S_ISREG(info.st_mode):
        hasher.update(f"\0file\0{info.st_size}\0".encode("ascii"))
        try:
            with path.open("rb") as stream:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise process_tree.ProcessCancelledError(
                            ["worktree-delete"], tree_terminated=True,
                        )
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    hasher.update(chunk)
        except process_tree.ProcessCancelledError:
            raise
        except OSError as exc:
            raise WorktreeRemovalError(
                f"无法读取待清理内容 {clean}：{exc}"
            ) from exc
        return
    hasher.update(f"\0other\0{info.st_mode}\0".encode("ascii"))


def removal_confirmation(
    worktree,
    issues: dict[str, list[str]],
    *,
    cancel_event: threading.Event | None = None,
) -> dict:
    """Build a content-bound confirmation token for ignored and untracked paths."""
    tree = Path(worktree)
    scope = {
        "untracked": sorted(set(issues.get("untracked") or [])),
        "ignored": sorted(set(issues.get("ignored") or [])),
    }
    digest = hashlib.sha256()
    try:
        root_key = os.path.normcase(str(tree.resolve()))
    except OSError:
        root_key = os.path.normcase(str(tree))
    digest.update(b"flowpilot-worktree-removal-v1\0")
    digest.update(root_key.encode("utf-8", "surrogatepass"))
    for category in ("untracked", "ignored"):
        digest.update(b"\0category\0")
        digest.update(category.encode("ascii"))
        for relative in scope[category]:
            _hash_removal_path(
                digest,
                tree,
                relative,
                cancel_event=cancel_event,
            )
    return {
        "token": digest.hexdigest(),
        "scope": scope,
        "count": len(scope["untracked"]) + len(scope["ignored"]),
        "message": format_removal_confirmation(scope),
    }


def has_removal_blockers(issues: dict[str, list[str]]) -> bool:
    return any(issues.get(name) for name in ("uncommitted", "untracked", "ignored"))


def format_removal_issues(
    issues: dict[str, list[str]],
    limit: int = REMOVAL_LIST_LIMIT,
) -> str:
    """Format protected paths by category without producing an unbounded message."""
    labels = (
        ("uncommitted", "未提交改动"),
        ("untracked", "未跟踪文件"),
        ("ignored", "其他忽略文件"),
    )
    lines = ["存在受保护内容，无法安全移除工作树："]
    for key, label in labels:
        paths = issues.get(key) or []
        if not paths:
            continue
        lines.append(f"{label}（{len(paths)} 项）：")
        for path in paths[:limit]:
            lines.append(f"- {path}")
        remaining = len(paths) - limit
        if remaining > 0:
            lines.append(f"- 其余 {remaining} 项未列出")
    return "\n".join(lines)


def format_removal_confirmation(
    issues: dict[str, list[str]],
    limit: int = REMOVAL_LIST_LIMIT,
) -> str:
    """Format the removable scope for a one-time cleanup confirmation prompt."""
    labels = (
        ("untracked", "未跟踪文件"),
        ("ignored", "其他忽略文件"),
    )
    lines = ["检测到工作树中有未跟踪或忽略内容。继续后将一并清理："]
    for key, label in labels:
        paths = issues.get(key) or []
        if not paths:
            continue
        lines.append(f"{label}（{len(paths)} 项）：")
        for path in paths[:limit]:
            lines.append(f"- {path}")
        remaining = len(paths) - limit
        if remaining > 0:
            lines.append(f"- 其余 {remaining} 项未列出")
    lines.append(
        "风险：这些内容可能包含 .trash/、backend/data/ 等本地数据，"
        "不在 Git 分支历史中，删除工作树后将无法通过 Git 恢复。"
    )
    lines.append("已跟踪但未提交的代码改动不会放行，仍需先提交或还原。")
    return "\n".join(lines)


def _remove_path_safely(path: Path) -> None:
    if _is_link(path):
        if os.name == "nt":
            os.rmdir(path)
        else:
            os.unlink(path)
        return
    if path.is_dir():
        with os.scandir(path) as entries:
            children = [Path(entry.path) for entry in entries]
        for child in children:
            _remove_path_safely(child)
        os.rmdir(path)
        return
    os.unlink(path)


def remove_python_caches(worktree) -> list[str]:
    """Remove only regenerable Python cache paths from a worktree."""
    tree = Path(worktree)
    if not tree.is_dir():
        return []
    cache_dirs: list[Path] = []
    bytecode_files: list[Path] = []
    for root, directories, files in os.walk(tree, topdown=True, followlinks=False):
        root_path = Path(root)
        retained: list[str] = []
        for name in sorted(directories):
            child = root_path / name
            if name in PYTHON_CACHE_DIRS:
                cache_dirs.append(child)
                continue
            if name == ".git" or _is_link(child):
                continue
            retained.append(name)
        directories[:] = retained
        for name in sorted(files):
            if Path(name).suffix.lower() in PYTHON_CACHE_SUFFIXES:
                bytecode_files.append(root_path / name)
    removed: list[str] = []
    for path in sorted(cache_dirs) + sorted(bytecode_files):
        if not path.exists() and not _is_link(path):
            continue
        try:
            relative = path.relative_to(tree).as_posix()
        except ValueError:
            relative = str(path)
        try:
            try:
                _remove_path_safely(path)
            except PermissionError:
                if not repair_windows_access(path, tree):
                    raise
                if _is_link(path) or path.exists():
                    _remove_path_safely(path)
        except OSError as error:
            failed = Path(getattr(error, "filename", "") or path)
            try:
                failed_relative = failed.relative_to(tree).as_posix()
            except ValueError:
                failed_relative = relative
            raise PythonCacheCleanupError(failed_relative, str(error)) from error
        removed.append(relative)
    return removed


def link_worktrees(main_repo) -> dict[str, list[str]]:
    """Link shared environments into every existing worktree of a repository."""
    main = Path(main_repo).resolve()
    result = _run_safe_git(main, "worktree", "list", "--porcelain", timeout=30)
    if result.returncode:
        raise RuntimeError(
            result.stderr.decode("utf-8", "replace").strip() or "无法读取工作树列表。"
        )
    linked = {}
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        if not line.startswith("worktree "):
            continue
        path = Path(line[len("worktree "):])
        if not path.is_dir() or path.resolve() == main:
            continue
        names = link_shared_env(main, path)
        if names:
            linked[str(path)] = names
    return linked
