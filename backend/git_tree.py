"""Git history and guarded branch operations for the local collaboration workspace."""

from __future__ import annotations

import os
import re
import json
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

import git_proxy
import process_tree
import worktree_env
import sqlite_runtime

ROOT = Path(__file__).resolve().parent.parent
REF_PATTERN = re.compile(r"^[\w][\w./@^~+:-]*$")
RELOG_PATTERN = re.compile(r"^[\w][\w./@^~+:{}-]*$")
SHA_PATTERN = re.compile(r"^[0-9a-fA-F]{4,64}$")
PR_MERGE_NUMBER = re.compile(r"PR\s*#(\d+)", re.IGNORECASE)
PR_MERGE_METHOD = re.compile(
    r"PR\s*#\d+\s*已合并\s*(?:[（(·:：-]\s*)?(Squash|Merge|Rebase)\b",
    re.IGNORECASE,
)
MAX_PATCH = 200_000
MAX_LIMIT = 300
MAX_BLOB = 400_000
MAX_FOCUS = 64
MAX_LOG = 80
MAX_INTEGRATIONS = 12
MAX_COMMIT_FILES = 2000
MAX_GITIGNORE = 400_000
REPO_LOCKS: dict[str, threading.Lock] = {}
REPO_LOCKS_GUARD = threading.Lock()
BRANCH_COLORS = ["#4176e6", "#4f8f6b", "#b07b45", "#8a6fb0", "#4e8fa8", "#a35d6b", "#66833f", "#6d6aa8"]
UNMERGED_CODES = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}
CHANGE_LABELS = {"M": "修改", "A": "新增", "D": "删除", "R": "重命名",
                 "C": "复制", "T": "类型变更", "U": "冲突"}


class BranchNote(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    branch: str = Field(min_length=1, max_length=200)
    agent: str = Field(default="", max_length=80)
    status: str = Field(default="", pattern=r"^(|developing|testing|ready|blocked|integrated)$")
    note: str = Field(default="", max_length=1000)
    color: str = Field(default="", pattern=r"^(|#[0-9a-fA-F]{6})$")


class BranchCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    name: str = Field(min_length=1, max_length=200)
    start: str = Field(default="HEAD", min_length=1, max_length=200)


class BranchDelete(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    branch: str = Field(min_length=1, max_length=200)
    force: bool = False


class BranchOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    action: Literal["merge", "rebase"]
    source: str = Field(min_length=1, max_length=200)
    target: str = Field(min_length=1, max_length=200)


class WorktreeCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    mode: Literal["branch", "detached", "existing"] | None = None
    path: str = Field(default="", max_length=4096)
    branch: str = Field(default="", max_length=200)
    create: bool = True
    start: str = Field(default="HEAD", min_length=1, max_length=200)
    base: str = Field(default="", max_length=200)


class WorktreeDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    path: str = Field(min_length=1, max_length=4096)
    force: bool = False
    confirmation_token: str = Field(default="", max_length=128)


class WorktreeBatchDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    paths: list[str] = Field(default_factory=list, max_length=200)
    force: bool = False
    confirmations: dict[str, str] = Field(default_factory=dict)


class WorktreeSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    path: str = Field(min_length=1, max_length=4096)
    remote: str = Field(default="origin", min_length=1, max_length=80)


class WorktreeSyncTargetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    path: str = Field(min_length=1, max_length=4096)
    source: str = Field(min_length=1, max_length=200)
    strategy: Literal["auto", "rebase", "merge"] = "auto"


class WorktreeIntegrationItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=4096)
    target: str = Field(min_length=1, max_length=200)


class WorktreeIntegrationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    items: list[WorktreeIntegrationItem] = Field(default_factory=list, max_length=MAX_INTEGRATIONS)
    dry_run: bool = False
    stop_on_error: bool = True
    confirm_shared: bool = False


class WorktreeIntegrationFinishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    path: str = Field(min_length=1, max_length=4096)
    target: str = Field(min_length=1, max_length=200)


class CommitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    path: str = Field(default="", max_length=4096)
    message: str = Field(min_length=1, max_length=2000)
    all: bool = False
    files: list[str] | None = Field(default=None, max_length=MAX_COMMIT_FILES)


class GitignoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    path: str = Field(default="", max_length=4096)
    content: str = Field(default="", max_length=MAX_GITIGNORE)


class GitignoreFilesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    path: str = Field(default="", max_length=4096)
    files: list[str] = Field(min_length=1, max_length=1000)


class CheckoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    branch: str = Field(min_length=1, max_length=200)
    path: str = Field(default="", max_length=4096)
    carry_changes: bool = False


class FetchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    remote: str = Field(default="origin", min_length=1, max_length=80)
    prune: bool = True
    expected_main_sha: str = Field(default="", pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})?$")


class PushRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    branch: str = Field(default="", max_length=200)
    remote: str = Field(default="origin", min_length=1, max_length=80)
    set_upstream: bool = True
    force: bool = False


class BranchSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    branch: str = Field(min_length=1, max_length=200)
    remote: str = Field(default="origin", min_length=1, max_length=80)
    direction: Literal["remote-to-local", "local-to-remote", "both"] = "both"


class ForkSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    branch: str = Field(min_length=1, max_length=200)
    fork_remote: str = Field(default="origin", min_length=1, max_length=80)
    upstream_remote: str = Field(default="upstream", min_length=1, max_length=80)


class ForkMainSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    fork_remote: str = Field(default="origin", min_length=1, max_length=80)
    upstream_remote: str = Field(default="upstream", min_length=1, max_length=80)


class CommitOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    action: Literal["cherry-pick", "revert"]
    commit: str = Field(min_length=1, max_length=200)
    target: str = Field(min_length=1, max_length=200)


class ConflictAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    path: str = Field(default="", max_length=4096)
    action: Literal["continue", "abort", "skip", "take-ours", "take-theirs",
                    "mark-resolved"]
    file: str = Field(default="", max_length=4096)


class ConflictAgentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    path: str = Field(default="", max_length=4096)
    agent: str = Field(default="", max_length=80)
    session: str = Field(default="", max_length=200)
    harness: str = Field(default="external", max_length=80)
    note: str = Field(default="", max_length=2000)


class GitAgentTaskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    path: str = Field(default="", max_length=4096)
    target: str = Field(default="", max_length=200)
    phase: Literal["analyze", "conflict", "verify"] = "conflict"
    agent: str = Field(default="", max_length=80)
    session: str = Field(default="", max_length=200)
    harness: str = Field(default="external", max_length=80)
    note: str = Field(default="", max_length=2000)


class AgentDispatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    session: str = Field(min_length=8, max_length=200)
    executor: str = Field(default="external", max_length=120)
    note: str = Field(default="", max_length=2000)


class AgentTestResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=300)
    status: Literal["passed", "failed", "skipped"] = "skipped"
    detail: str = Field(default="", max_length=4000)


class AgentFeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    session: str = Field(min_length=8, max_length=200)
    status: Literal["working", "resolved", "blocked", "failed", "paused", "manual"] = "working"
    summary: str = Field(default="", max_length=8000)
    changed_files: list[str] = Field(default_factory=list, max_length=200)
    tests: list[AgentTestResult] = Field(default_factory=list, max_length=80)
    error: str = Field(default="", max_length=4000)
    auto_continue: bool = False


class AgentSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    session: str = Field(min_length=8, max_length=200)
    note: str = Field(default="", max_length=2000)


class AgentApplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    session: str = Field(min_length=8, max_length=200)
    target: str = Field(default="", max_length=200)
    note: str = Field(default="", max_length=2000)


class WorktreeLockRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    path: str = Field(min_length=1, max_length=4096)
    locked: bool = True
    reason: str = Field(default="", max_length=200)


class BatchStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["rebase", "merge", "sync-worktree", "push"]
    source: str = Field(default="", max_length=200)
    target: str = Field(default="", max_length=200)
    path: str = Field(default="", max_length=4096)
    remote: str = Field(default="origin", max_length=80)
    ff_only: bool = False
    force: bool = False


class BatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    steps: list[BatchStep] = Field(default_factory=list, max_length=20)
    dry_run: bool = False
    stop_on_error: bool = True


class ReflogRestore(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(default="", max_length=4096)
    ref: str = Field(default="HEAD", max_length=200)
    sha: str = Field(min_length=1, max_length=200)
    mode: Literal["branch", "reset"] = "branch"
    name: str = Field(default="", max_length=200)
    confirm: bool = False


class GitError(RuntimeError):
    """A local Git command could not complete."""

    def __init__(
        self,
        message: str,
        *,
        timed_out: bool = False,
        tree_terminated: bool = False,
        status_code: int = 400,
        detail: dict | None = None,
    ):
        super().__init__(message)
        self.timed_out = timed_out
        self.tree_terminated = tree_terminated
        self.status_code = status_code
        self.detail = detail


def init(conn):
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(git_branch_note)")}
    if columns and "repo" not in columns:
        conn.execute("ALTER TABLE git_branch_note RENAME TO git_branch_note_legacy")
        conn.execute(
            """CREATE TABLE git_branch_note (
                repo TEXT NOT NULL,
                branch TEXT NOT NULL,
                agent TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                color TEXT NOT NULL DEFAULT '',
                updated TEXT NOT NULL,
                PRIMARY KEY(repo, branch)
            )"""
        )
        conn.execute(
            """INSERT INTO git_branch_note(repo,branch,agent,status,note,color,updated)
               SELECT '',branch,agent,status,note,color,updated FROM git_branch_note_legacy"""
        )
        conn.execute("DROP TABLE git_branch_note_legacy")
    else:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS git_branch_note (
                repo TEXT NOT NULL,
                branch TEXT NOT NULL,
                agent TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                color TEXT NOT NULL DEFAULT '',
                updated TEXT NOT NULL,
                PRIMARY KEY(repo, branch)
            )"""
        )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS git_operation_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            repo TEXT NOT NULL,
            action TEXT NOT NULL,
            status TEXT NOT NULL,
            branch TEXT NOT NULL DEFAULT '',
            target TEXT NOT NULL DEFAULT '',
            before_sha TEXT NOT NULL DEFAULT '',
            after_sha TEXT NOT NULL DEFAULT '',
            snapshot TEXT NOT NULL DEFAULT '',
            message TEXT NOT NULL DEFAULT '',
            created TEXT NOT NULL
        )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS git_operation_log_repo ON git_operation_log(repo, id DESC)"
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS git_worktree_base (
            repo TEXT NOT NULL,
            path TEXT NOT NULL,
            base_branch TEXT NOT NULL DEFAULT '',
            updated TEXT NOT NULL,
            PRIMARY KEY(repo, path)
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS git_agent_session (
            session TEXT PRIMARY KEY,
            repo TEXT NOT NULL,
            path TEXT NOT NULL DEFAULT '',
            target TEXT NOT NULL DEFAULT '',
            phase TEXT NOT NULL DEFAULT 'conflict',
            status TEXT NOT NULL DEFAULT 'task_ready',
            agent TEXT NOT NULL DEFAULT '',
            harness TEXT NOT NULL DEFAULT 'external',
            executor TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            changed_files TEXT NOT NULL DEFAULT '[]',
            tests TEXT NOT NULL DEFAULT '[]',
            error TEXT NOT NULL DEFAULT '',
            validation TEXT NOT NULL DEFAULT '{}',
            created TEXT NOT NULL,
            updated TEXT NOT NULL
        )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS git_agent_session_repo "
        "ON git_agent_session(repo, updated DESC)"
    )
    agent_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(git_agent_session)")
    }
    for name, ddl in {
        "executor": "TEXT NOT NULL DEFAULT ''",
        "note": "TEXT NOT NULL DEFAULT ''",
        "summary": "TEXT NOT NULL DEFAULT ''",
        "changed_files": "TEXT NOT NULL DEFAULT '[]'",
        "tests": "TEXT NOT NULL DEFAULT '[]'",
        "error": "TEXT NOT NULL DEFAULT ''",
        "validation": "TEXT NOT NULL DEFAULT '{}'",
    }.items():
        if name not in agent_columns:
            conn.execute(f"ALTER TABLE git_agent_session ADD COLUMN {name} {ddl}")


def _repo(repo=None):
    value = str(repo or os.environ.get("FLOWPILOT_GIT_REPO") or ROOT).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        value = value[1:-1].strip()
    if not value or "\x00" in value:
        raise GitError("仓库路径不合法。")
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = ROOT / path
    try:
        path = path.resolve()
    except OSError as error:
        raise GitError("无法解析这个文件夹路径。") from error
    if not path.is_dir():
        raise GitError("文件夹不存在，或不是一个目录。")
    return path


def inspect_project_folder(repo: str) -> dict:
    value = str(repo or "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        value = value[1:-1].strip()
    if not value or "\x00" in value:
        raise GitError("仓库路径不合法。")
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = ROOT / path
    try:
        path = path.resolve()
    except OSError as error:
        raise GitError("无法解析这个文件夹路径。") from error
    if not path.is_dir():
        return {"path": str(path), "selected_path": str(path), "exists": False,
                "is_git_repo": False, "is_empty": False}
    result = _run(path, ["rev-parse", "--show-toplevel"], check=False)
    top = _text(result).strip()
    if result.returncode == 0 and top:
        return {"path": str(Path(top)), "selected_path": str(path), "exists": True,
                "is_git_repo": True, "is_empty": False}
    try:
        is_empty = not any(path.iterdir())
    except OSError:
        is_empty = False
    return {"path": str(path), "selected_path": str(path), "exists": True,
            "is_git_repo": False, "is_empty": is_empty}


def init_repository(repo: str, initial_branch: str = "main") -> dict:
    value = str(repo or "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        value = value[1:-1].strip()
    if not value or "\x00" in value:
        raise GitError("仓库路径不合法。")
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = ROOT / path
    try:
        path = path.resolve()
    except OSError as error:
        raise GitError("无法解析这个文件夹路径。") from error
    if path.exists() and not path.is_dir():
        raise GitError("目标路径已存在且不是文件夹。")
    if not path.exists():
        if not path.parent.is_dir():
            raise GitError("文件夹不存在，且上级目录不可用。")
        path.mkdir(parents=False, exist_ok=True)
    result = _run(path, ["rev-parse", "--show-toplevel"], check=False)
    if result.returncode == 0 and _text(result).strip():
        return {**overview(str(path)), "initialized": False}
    init_result = _run(path, ["init", "-b", initial_branch], check=False)
    if init_result.returncode:
        _run(path, ["init"], check=True)
    return {**overview(str(path)), "initialized": True}


def pick_folder_dialog(title: str = "选择或新建项目文件夹", initial_dir: str = "") -> str:
    if os.name != "nt":
        raise GitError("当前系统暂不支持直接打开文件资源管理器，请手动输入路径。")
    script = r'''[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$title = $env:FLOWPILOT_PICK_TITLE
$initial = $env:FLOWPILOT_PICK_DIR
$selected = ''
try {
  Add-Type -TypeDefinition @"
using System;
using System.IO;
using System.Runtime.InteropServices;

public static class FlowPilotFolderPicker {
    [ComImport, Guid("DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7")]
    private class FileOpenDialog {}

    [ComImport, Guid("D57C7288-D4AD-4768-BE02-9D969532D960"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IFileOpenDialog {
        [PreserveSig] int Show(IntPtr hwnd);
        void SetFileTypes(uint c, IntPtr p);
        void SetFileTypeIndex(uint i);
        void GetFileTypeIndex(out uint i);
        void Advise(IntPtr p, out uint c);
        void Unadvise(uint c);
        void SetOptions(uint o);
        void GetOptions(out uint o);
        void SetDefaultFolder(IShellItem p);
        void SetFolder(IShellItem p);
        void GetFolder(out IShellItem p);
        void GetCurrentSelection(out IShellItem p);
        void SetFileName([MarshalAs(UnmanagedType.LPWStr)] string n);
        void GetFileName(out IntPtr n);
        void SetTitle([MarshalAs(UnmanagedType.LPWStr)] string t);
        void SetOkButtonLabel([MarshalAs(UnmanagedType.LPWStr)] string t);
        void SetFileNameLabel([MarshalAs(UnmanagedType.LPWStr)] string t);
        void GetResult(out IShellItem p);
    }

    [ComImport, Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IShellItem {
        void BindToHandler(IntPtr b, ref Guid g, ref Guid i, out IntPtr p);
        void GetParent(out IShellItem p);
        void GetDisplayName(uint f, out IntPtr p);
        void GetAttributes(uint m, out uint a);
        void Compare(IShellItem i, uint h, out int o);
    }

    [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = true)]
    private static extern int SHCreateItemFromParsingName(string pszPath, IntPtr pbc, ref Guid riid, out IShellItem ppv);

    [DllImport("user32.dll")]
    private static extern IntPtr GetForegroundWindow();

    public static string Show(string title, string initialDir) {
        var dialog = (IFileOpenDialog)new FileOpenDialog();
        try {
            dialog.SetOptions(0x20u | 0x40u); // FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM
            if (!string.IsNullOrEmpty(title)) dialog.SetTitle(title);
            if (!string.IsNullOrEmpty(initialDir) && Directory.Exists(initialDir)) {
                Guid shellItemGuid = new Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE");
                IShellItem initialItem;
                if (SHCreateItemFromParsingName(initialDir, IntPtr.Zero, ref shellItemGuid, out initialItem) == 0 && initialItem != null) {
                    dialog.SetFolder(initialItem);
                    Marshal.ReleaseComObject(initialItem);
                }
            }
            IntPtr owner = GetForegroundWindow();
            if (dialog.Show(owner) != 0) return string.Empty;
            IShellItem resultItem;
            dialog.GetResult(out resultItem);
            if (resultItem == null) return string.Empty;
            try {
                IntPtr ptr;
                resultItem.GetDisplayName(0x80058000u, out ptr);
                try {
                    return Marshal.PtrToStringUni(ptr) ?? string.Empty;
                } finally {
                    Marshal.FreeCoTaskMem(ptr);
                }
            } finally {
                Marshal.ReleaseComObject(resultItem);
            }
        } finally {
            Marshal.ReleaseComObject(dialog);
        }
    }
}
"@
  $selected = [FlowPilotFolderPicker]::Show($title, $initial)
} catch {
  Add-Type -AssemblyName System.Windows.Forms
  $f = New-Object System.Windows.Forms.FolderBrowserDialog
  $f.Description = $title; $f.ShowNewFolderButton = $true
  if ($initial -and (Test-Path -LiteralPath $initial -PathType Container)) { $f.SelectedPath = $initial }
  $owner = New-Object System.Windows.Forms.Form; $owner.TopMost = $true
  if ($f.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { $selected = $f.SelectedPath }
  $owner.Dispose(); $f.Dispose()
}
[Console]::Write($selected)
'''
    env = dict(os.environ)
    env["FLOWPILOT_PICK_TITLE"] = title
    env["FLOWPILOT_PICK_DIR"] = initial_dir
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", script],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=env, timeout=180,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GitError("无法打开文件夹选择器。") from error
    if result.returncode:
        raise GitError(result.stderr.strip() or "无法打开文件夹选择器。")
    return result.stdout.strip()


def _repo_key(base):
    common = _text(_run(base, ["rev-parse", "--git-common-dir"], check=False)).strip()
    if not common:
        return str(base)
    path = Path(common)
    if not path.is_absolute():
        path = base / path
    try:
        path = path.resolve()
    except OSError:
        return str(base)
    return str(path.parent if path.name == ".git" else path)


def _remote_url(base, remote="origin"):
    name = str(remote or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", name):
        return ""
    return _text(_run(base, ["remote", "get-url", name], check=False)).strip()


def _remote_names(base):
    return [line.strip() for line in _text(_run(base, ["remote"], check=False)).splitlines()
            if line.strip()]


def _run(base, args, check=True, timeout=20, env=None, cancel_event=None):
    proxy, direct = git_proxy.proxy_settings()
    proc_env = git_proxy.subprocess_environment(proxy, direct=direct)
    if proc_env is None:
        proc_env = dict(os.environ)
    else:
        proc_env = dict(proc_env)
    if env:
        proc_env.update(env)
    argv = [
        "git", "--no-optional-locks", "-C", str(base), "-c", "core.fsmonitor=false",
        "-c", "core.quotepath=false", *git_proxy.config_args(proxy, direct), *args,
    ]
    try:
        result = process_tree.run_managed(
            argv,
            timeout=timeout,
            env=proc_env,
            cancel_event=cancel_event,
        )
    except FileNotFoundError as error:
        raise GitError("未找到 Git，请先安装 Git 并加入 PATH。") from error
    except subprocess.TimeoutExpired as error:
        raise GitError(
            "Git 操作超时，已终止完整进程树，请稍后重试。",
            timed_out=True,
            tree_terminated=bool(getattr(error, "tree_terminated", True)),
        ) from error
    if check and result.returncode:
        lines = result.stderr.decode("utf-8", "replace").strip().splitlines()
        raise GitError(lines[-1] if lines else "Git 操作失败。")
    return result


def _text(result):
    return result.stdout.decode("utf-8", "replace")


def _github_web(url):
    value = url.strip()
    if value.endswith(".git"):
        value = value[:-4]
    if value.startswith("git@github.com:"):
        value = "https://github.com/" + value[len("git@github.com:"):]
    if value.startswith("https://github.com/") or value.startswith("http://github.com/"):
        return value.replace("http://github.com/", "https://github.com/", 1)
    return ""


def _refs_with_upstream(base):
    fmt = "%(refname)\t%(objectname)\t%(objecttype)\t%(*objectname)\t%(upstream:short)"
    output = _text(_run(base, ["for-each-ref", f"--format={fmt}",
                               "refs/heads", "refs/remotes", "refs/tags"]))
    refs = []
    upstreams = {}
    for line in output.splitlines():
        if not line.strip():
            continue
        refname, sha, kind, peeled, upstream = (line.split("\t") + ["", "", "", "", ""])[:5]
        if refname.endswith("/HEAD"):
            continue
        if refname.startswith("refs/heads/"):
            name, group = refname[len("refs/heads/"):], "branch"
            if upstream:
                upstreams[name] = upstream
        elif refname.startswith("refs/remotes/"):
            name, group = refname[len("refs/remotes/"):], "remote"
        elif refname.startswith("refs/tags/"):
            name, group = refname[len("refs/tags/"):], "tag"
        else:
            continue
        commit = peeled if kind == "tag" and peeled else sha
        refs.append({"name": name, "group": group, "sha": commit, "short": commit[:7]})
    order = {"branch": 0, "remote": 1, "tag": 2}
    return sorted(refs, key=lambda item: (order[item["group"]], item["name"].casefold())), upstreams


def _refs(base):
    refs, _ = _refs_with_upstream(base)
    return refs


def _head(base):
    sha = _text(_run(base, ["rev-parse", "--verify", "HEAD"], check=False)).strip()
    branch = _text(_run(base, ["symbolic-ref", "--short", "-q", "HEAD"], check=False)).strip()
    return {"sha": sha, "short": sha[:7], "branch": branch, "detached": not branch}


def _overview_with_upstreams(repo=None):
    base = _repo(repo)
    top = Path(_text(_run(base, ["rev-parse", "--show-toplevel"])).strip())
    refs, upstreams = _refs_with_upstream(top)
    head = _head(top)
    worktrees = _worktrees(top)
    top_resolved = str(top.resolve()).casefold()
    dirty = None
    for wt in worktrees:
        wt_path = wt.get("path", "")
        if wt_path and not wt.get("bare"):
            try:
                if str(Path(wt_path).resolve()).casefold() == top_resolved:
                    dirty = wt.get("dirty")
                    break
            except OSError:
                pass
    if dirty is None:
        dirty = _status(top, str(top)) or 0
    ahead = behind = 0
    upstream = upstreams.get(head["branch"], "") if head.get("branch") else ""
    if upstream:
        counts = _text(_run(top, ["rev-list", "--left-right", "--count",
                                  f"HEAD...{upstream}"], check=False)).split()
        if len(counts) == 2 and all(value.isdigit() for value in counts):
            ahead, behind = map(int, counts)
    remote = _remote_url(top)
    remotes = _remote_names(top)
    return {
        "name": top.name,
        "path": str(top),
        "key": _repo_key(top),
        "head": head,
        "refs": refs,
        "worktrees": worktrees,
        "dirty": dirty,
        "ahead": ahead,
        "behind": behind,
        "remote": _github_web(remote),
        "remotes": remotes,
        "upstream": upstream,
    }, upstreams


def overview(repo=None):
    info, _ = _overview_with_upstreams(repo)
    return info


def _decorations(value):
    refs = []
    for token in (value or "").split(", "):
        token = token.strip()
        if not token or (token.startswith("refs/remotes/") and token.endswith("/HEAD")):
            continue
        if token.startswith("HEAD -> "):
            refs.append({"name": "HEAD", "group": "head"})
            token = token[len("HEAD -> "):]
        if token == "HEAD":
            refs.append({"name": "HEAD", "group": "head"})
        elif token.startswith("refs/heads/"):
            refs.append({"name": token[11:], "group": "branch"})
        elif token.startswith("refs/remotes/"):
            refs.append({"name": token[13:], "group": "remote"})
        elif token.startswith("tag: refs/tags/"):
            refs.append({"name": token[15:], "group": "tag"})
        elif token.startswith("tag: "):
            refs.append({"name": token[len("tag: "):], "group": "tag"})
        elif "/" in token:
            refs.append({"name": token, "group": "remote"})
        else:
            refs.append({"name": token, "group": "branch"})
    return refs


def _parse_commits(output):
    commits = []
    for record in output.split("\x1e"):
        record = record.strip("\r\n")
        if not record:
            continue
        fields = record.split("\x1f")
        if len(fields) < 8:
            continue
        sha, short, parents, author, email, created, subject, decorations = fields[:8]
        commits.append({
            "sha": sha,
            "short": short,
            "parents": [parent for parent in parents.split() if parent],
            "author": author,
            "email": email,
            "created": created,
            "subject": subject,
            "refs": _decorations(decorations),
        })
    return commits


def commits(repo=None, ref="", query="", limit=80, skip=0):
    base = _repo(repo)
    limit = max(1, min(int(limit), MAX_LIMIT))
    skip = max(0, int(skip))
    if not _head(base)["sha"]:
        return {"commits": [], "has_more": False, "ref": ref or "all", "query": query.strip()}
    args = ["log", "--topo-order", "--decorate=full"]
    target = (ref or "").strip()
    if target:
        if not REF_PATTERN.fullmatch(target):
            raise GitError("分支或提交引用不合法。")
        if _run(base, ["rev-parse", "--verify", f"{target}^{{commit}}"], check=False).returncode:
            raise GitError("找不到这个分支、标签或提交。")
        args.append(target)
    else:
        args.extend(["--exclude=refs/stash", "--all"])
    search = (query or "").strip()
    if not search:
        args.append(f"--skip={skip}")
    fetch = 1000 if search else limit + 1
    args.append(f"--max-count={fetch}")
    args.append("--pretty=format:%H%x1f%h%x1f%P%x1f%an%x1f%ae%x1f%aI%x1f%s%x1f%D%x1e")
    items = _parse_commits(_text(_run(base, args)))
    if search:
        needle = search.casefold()
        items = [
            item for item in items
            if needle in item["subject"].casefold()
            or needle in item["author"].casefold()
            or needle in item["sha"].casefold()
            or needle in " ".join(ref["name"] for ref in item["refs"]).casefold()
        ]
        items = items[skip:]
    has_more = len(items) > limit
    return {
        "commits": items[:limit],
        "has_more": has_more,
        "ref": target or "all",
        "query": search,
    }


def _parse_numstat(output):
    files = []
    additions = deletions = 0
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        added, removed, path = parts[0], parts[1], "\t".join(parts[2:])
        binary = added == "-" or removed == "-"
        adds = 0 if binary else int(added)
        dels = 0 if binary else int(removed)
        additions += adds
        deletions += dels
        files.append({"path": path, "additions": adds, "deletions": dels, "binary": binary})
    return files, additions, deletions


def commit_detail(repo=None, sha=""):
    base = _repo(repo)
    if not SHA_PATTERN.fullmatch(sha or ""):
        raise GitError("提交编号不合法。")
    verified = _text(_run(base, ["rev-parse", "--verify", f"{sha}^{{commit}}"], check=False)).strip()
    if not verified:
        raise GitError("找不到这个提交。")
    output = _text(_run(base, [
        "show", "-s",
        "--format=%H%x1f%h%x1f%P%x1f%an%x1f%ae%x1f%aI%x1f%cn%x1f%ce%x1f%cI%x1f%s%x1f%b",
        verified,
    ]))
    fields = output.split("\x1f")
    if len(fields) < 11:
        raise GitError("无法读取提交信息。")
    (full, short, parents, author, email, created, committer, committer_email,
     committed, subject, body) = fields[:11]
    parent_list = [parent for parent in parents.split() if parent]
    decorated = _text(_run(base, ["log", "-1", "--decorate=full", "--format=%D", verified], check=False))
    if parent_list:
        numstat = _text(_run(base, ["diff", "--no-ext-diff", "--no-textconv", "--numstat", "-M", parent_list[0], verified], check=False))
        patch = _text(_run(base, ["diff", "--no-ext-diff", "--no-textconv", "--no-color", "--unified=3", parent_list[0], verified], check=False))
    else:
        numstat = _text(_run(base, ["diff-tree", "--no-commit-id", "--numstat", "-r", "-M", "--root", verified],
                             check=False))
        patch = _text(_run(base, ["show", "--no-ext-diff", "--no-textconv", "--no-color", "--format=", "--patch", verified], check=False))
    files, additions, deletions = _parse_numstat(numstat)
    truncated = len(patch) > MAX_PATCH
    if truncated:
        patch = patch[:MAX_PATCH] + "\n\n… 差异过长，已截断。"
    remote = _github_web(_remote_url(base))
    return {
        "sha": full,
        "short": short,
        "parents": parent_list,
        "author": author,
        "email": email,
        "created": created,
        "committer": committer,
        "committer_email": committer_email,
        "committed": committed,
        "subject": subject,
        "body": body.strip(),
        "refs": _decorations(decorated),
        "files": files,
        "additions": additions,
        "deletions": deletions,
        "patch": patch,
        "truncated": truncated,
        "github_url": f"{remote}/commit/{full}" if remote else "",
    }


def _notes(conn, key):
    rows = conn.execute("SELECT branch,agent,status,note,color FROM git_branch_note WHERE repo=?",
                        (key,)).fetchall()
    return {row["branch"]: dict(row) for row in rows}


def _worktrees(base, *, include_status: bool = True):
    output = _text(_run(base, ["worktree", "list", "--porcelain"], check=False))
    items, current = [], {}
    for line in output.splitlines() + [""]:
        if not line.strip():
            if current:
                items.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value
    for index, item in enumerate(items):
        branch = item.get("branch", "")
        item["branch"] = branch[len("refs/heads/"):] if branch.startswith("refs/heads/") else ""
        item["label"] = f"WT{index}" if index else "主工作树"
        raw_path = item.pop("worktree", "")
        item["path"] = str(Path(raw_path)) if raw_path else ""
        item["bare"] = "bare" in item
        item["detached"] = "detached" in item
        item["lock_reason"] = item.get("locked", "")
        item["locked"] = "locked" in item
        item["head"] = item.pop("HEAD", "")
        item["short"] = item["head"][:7]
    paths = [item["path"] for item in items if item["path"] and not item["bare"]]
    if include_status and paths:
        with ThreadPoolExecutor(max_workers=min(8, len(paths))) as pool:
            counts = list(pool.map(lambda path: _status(base, path), paths))
        dirty = iter(counts)
        for item in items:
            item["dirty"] = next(dirty) if item["path"] and not item["bare"] else 0
    else:
        for item in items:
            item["dirty"] = 0
    return items


def _status(base, path):
    if not path or not Path(path).is_dir():
        return None
    result = _run(Path(path), ["status", "--porcelain=v1", "-unormal"], check=False)
    return len([line for line in _text(result).splitlines() if line]) if result.returncode == 0 else None


def _change_meta(index_status, work_status):
    code = f"{index_status}{work_status}"
    if code in UNMERGED_CODES:
        kind = "U"
    elif code == "??":
        kind = "A"
    elif "R" in code:
        kind = "R"
    elif "C" in code:
        kind = "C"
    elif "D" in code:
        kind = "D"
    elif "A" in code:
        kind = "A"
    elif "T" in code:
        kind = "T"
    else:
        kind = "M"
    return {
        "status": code,
        "code": kind,
        "label": CHANGE_LABELS[kind],
        "index": index_status,
        "worktree": work_status,
        "staged": code not in UNMERGED_CODES and index_status not in {" ", "?"},
        "untracked": code == "??",
        "conflict": code in UNMERGED_CODES,
    }


def _status_entries(path):
    result = _run(path, ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
                  check=False)
    if result.returncode:
        raise GitError(f"读取工作区改动失败：{_failure_text(result)}")
    records = result.stdout.split(b"\0")
    entries = []
    cursor = 0
    while cursor < len(records):
        record = records[cursor]
        cursor += 1
        if not record:
            continue
        if len(record) < 4 or record[2:3] != b" ":
            raise GitError("Git 返回了无法解析的工作区状态。")
        index_status = chr(record[0])
        work_status = chr(record[1])
        old_path = ""
        if "R" in (index_status, work_status) or "C" in (index_status, work_status):
            if cursor >= len(records):
                raise GitError("Git 返回了不完整的重命名记录。")
            old_path = records[cursor].decode("utf-8", "replace")
            cursor += 1
        file_path = record[3:].decode("utf-8", "replace")
        entries.append({
            "path": file_path,
            "old_path": old_path,
            **_change_meta(index_status, work_status),
        })
    return entries


def changes(repo=None, path=""):
    base = _repo(repo)
    target, worktree = _worktree_at(base, path)
    entries = _status_entries(target)
    head = _head(target)
    return {
        "path": str(target),
        "label": worktree.get("label", ""),
        "branch": head["branch"],
        "detached": head["detached"],
        "head": head,
        "locked": bool(worktree.get("locked")),
        "files": entries,
        "total": len(entries),
    }


def _branch_name(base, name):
    value = (name or "").strip()
    if (not value or len(value) > 200 or value.startswith("-")
            or not REF_PATTERN.fullmatch(value)):
        raise GitError("分支名不合法。")
    checked = _run(base, ["check-ref-format", "--branch", value], check=False)
    if checked.returncode:
        raise GitError("分支名不符合 Git 规范。")
    return value


def _branch_tip(base, name):
    value = _branch_name(base, name)
    tip = _local_branch_tip(base, value)
    if not tip:
        raise GitError("找不到这个本地分支。")
    return value, tip


def _local_branch_tip(base, name):
    return _text(_run(
        base, ["rev-parse", "--verify", f"refs/heads/{name}^{{commit}}"], check=False,
    )).strip()


def _commit_ref(base, ref):
    value = (ref or "").strip()
    if (not value or len(value) > 200 or value.startswith("-")
            or not REF_PATTERN.fullmatch(value)):
        raise GitError("起始提交引用不合法。")
    commit = _text(_run(base, ["rev-parse", "--verify", f"{value}^{{commit}}"],
                        check=False)).strip()
    if not commit:
        raise GitError("找不到这个起始提交。")
    return commit


def _worktree_for(base, branch):
    for worktree in _worktrees(base):
        if worktree.get("branch") == branch and not worktree.get("bare"):
            return worktree
    return None


def _target_path(base, value):
    raw = str(value or "").strip()
    if not raw or len(raw) > 4096 or "\x00" in raw:
        raise GitError("工作树路径不合法。")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = base.parent / path
    try:
        return path.resolve()
    except OSError as error:
        raise GitError("无法解析这个工作树路径。") from error


def _worktree_at(base, value="", *, include_status: bool = True):
    if value:
        path = _target_path(base, value)
        wanted = os.path.normcase(str(path))
        for item in _worktrees(base, include_status=include_status):
            if not item.get("path"):
                continue
            if os.path.normcase(str(Path(item["path"]).resolve())) == wanted:
                if item.get("bare"):
                    raise GitError("裸仓库不能作为工作树操作。")
                return path, item
        raise GitError("这个文件夹不是当前仓库的工作树。")
    top = _text(_run(base, ["rev-parse", "--show-toplevel"], check=False)).strip()
    if not top:
        raise GitError("当前目录不是 Git 工作树。")
    path = Path(top).resolve()
    return path, next((item for item in _worktrees(base, include_status=include_status)
                       if item.get("path")
                       and os.path.normcase(str(Path(item["path"]).resolve()))
                       == os.path.normcase(str(path))), {})


def _repo_lock(key):
    with REPO_LOCKS_GUARD:
        lock = REPO_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            REPO_LOCKS[key] = lock
        return lock


def _safe_slug(value, fallback="worktree"):
    text = re.sub(r"[^0-9A-Za-z._-]+", "-", str(value or "")).strip("-._")
    return (text or fallback)[:72]


def _default_worktree_path(base, label):
    stem = f"{base.name}-{_safe_slug(label)}"
    candidate = base.parent / stem
    index = 2
    while candidate.exists():
        candidate = base.parent / f"{stem}-{index}"
        index += 1
    return candidate.resolve()


def _worktree_bases(conn, key):
    rows = conn.execute(
        "SELECT path,base_branch FROM git_worktree_base WHERE repo=?", (key,)
    ).fetchall()
    return {row["path"]: row["base_branch"] for row in rows}


def _save_worktree_base(conn, key, path, branch):
    if not conn or not path:
        return
    conn.execute(
        """INSERT INTO git_worktree_base(repo,path,base_branch,updated)
           VALUES(?,?,?,?)
           ON CONFLICT(repo,path) DO UPDATE SET base_branch=excluded.base_branch,
               updated=excluded.updated""",
        (key, str(path), branch or "",
         datetime.now(timezone.utc).isoformat(timespec="seconds")),
    )


def _require_clean_worktree(base, value, role):
    target, worktree = _worktree_at(base, value)
    if worktree.get("bare"):
        raise GitError(f"{role}是裸仓库，不能执行这个操作。")
    if worktree.get("locked"):
        raise GitError(f"{role}工作树被锁定，不能执行操作。")
    count = _status(base, str(target))
    if count is None:
        raise GitError(f"{role}工作树不可用：{target}")
    if count:
        raise GitError(f"{role}工作树有 {count} 个未提交改动，请先提交或暂存。")
    blocker = _operation_blocker(target)
    if blocker:
        raise GitError(f"{role}工作树正处在未完成的 {blocker} 状态，请先继续或回退该操作。")
    return target, worktree


def _remote_pointers(base, branch):
    if not branch:
        return []
    output = _text(_run(base, ["for-each-ref", "--format=%(refname)",
                                "refs/remotes"], check=False))
    suffix = f"/{branch}"
    return [line.strip() for line in output.splitlines()
            if line.strip().endswith(suffix)]


def _remote_name(base, value="origin"):
    name = str(value or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", name):
        raise GitError("远端名称不合法。")
    if _run(base, ["remote", "get-url", name], check=False).returncode:
        raise GitError(f"没有配置远端 {name}。")
    return name


def _failure_text(result):
    output = "\n".join([
        result.stdout.decode("utf-8", "replace"),
        result.stderr.decode("utf-8", "replace"),
    ]).strip()
    return next((line.strip() for line in reversed(output.splitlines()) if line.strip()),
                "Git 操作失败。")


def _operation_blocker(path):
    labels = {
        "MERGE_HEAD": "合并",
        "rebase-merge": "Rebase",
        "rebase-apply": "Rebase/Apply",
        "CHERRY_PICK_HEAD": "Cherry-pick",
        "REVERT_HEAD": "Revert",
    }
    for marker, label in labels.items():
        raw = _text(_run(path, ["rev-parse", "--git-path", marker], check=False)).strip()
        if not raw:
            continue
        marker_path = Path(raw)
        if not marker_path.is_absolute():
            marker_path = Path(path) / marker_path
        if marker_path.exists():
            return label
    return ""


_OPERATION_MARKERS = (
    ("MERGE_HEAD", "merge", "合并"),
    ("rebase-merge", "rebase", "Rebase"),
    ("rebase-apply", "rebase", "Rebase"),
    ("CHERRY_PICK_HEAD", "cherry-pick", "Cherry-pick"),
    ("REVERT_HEAD", "revert", "Revert"),
)


def _resolve_git_dir(path):
    try:
        git_path = Path(path) / ".git"
        if not git_path.exists():
            return None
        if git_path.is_dir():
            return git_path
        if git_path.is_file():
            content = git_path.read_text("utf-8", errors="ignore")
            for line in content.splitlines():
                line = line.strip()
                if line.startswith("gitdir:"):
                    target = line[7:].strip()
                    git_dir = Path(target)
                    if not git_dir.is_absolute():
                        git_dir = (Path(path) / git_dir).resolve()
                    if git_dir.is_dir():
                        return git_dir
    except Exception:
        pass
    return None


def _operation_kind(path):
    git_dir = _resolve_git_dir(path)
    if git_dir is not None and git_dir.is_dir():
        for marker, kind, label in _OPERATION_MARKERS:
            if (git_dir / marker).exists():
                return kind, label
        return "", ""

    args = ["rev-parse"]
    for marker, _, _ in _OPERATION_MARKERS:
        args.extend(["--git-path", marker])
    paths = _text(_run(path, args, check=False)).splitlines()
    for raw, (_, kind, label) in zip(paths, _OPERATION_MARKERS):
        if not raw:
            continue
        marker_path = Path(raw)
        if not marker_path.is_absolute():
            marker_path = Path(path) / marker_path
        if marker_path.exists():
            return kind, label
    return "", ""


def _conflicted_paths(path):
    output = _run(path, ["diff", "--name-only", "--diff-filter=U", "-z"],
                  check=False).stdout
    return [item.decode("utf-8", "replace") for item in output.split(b"\0") if item]


def _unmerged_stages(path):
    output = _run(path, ["ls-files", "-u", "-z"], check=False).stdout
    stages = {}
    for record in output.split(b"\0"):
        if not record:
            continue
        meta, _, name = record.partition(b"\t")
        fields = meta.decode("ascii", "replace").split()
        if len(fields) != 3 or not name:
            continue
        stages.setdefault(name.decode("utf-8", "replace"), set()).add(int(fields[2]))
    return stages


def _safe_relative_file(value):
    raw = str(value or "").strip().replace("\\", "/")
    if not raw or len(raw) > 4096 or "\x00" in raw:
        raise GitError("冲突文件路径不合法。")
    parts = raw.split("/")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw) or ".." in parts:
        raise GitError("冲突文件路径必须位于工作树内部。")
    if parts[0].casefold() == ".git":
        raise GitError("不能读取 .git 内部文件。")
    return raw


def _blob_text(path, stage, file):
    result = _run(path, ["show", f":{stage}:{file}"], check=False, timeout=30)
    if result.returncode:
        return "", False, False
    data = result.stdout
    binary = b"\0" in data
    text = data[:MAX_BLOB].decode("utf-8", "replace")
    return text, binary, len(data) > MAX_BLOB


def _git_state_file(path, name):
    raw = _text(_run(path, ["rev-parse", "--git-path", name], check=False)).strip()
    if not raw:
        return ""
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = Path(path) / candidate
    try:
        return candidate.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _commit_subject(base, sha):
    if not sha:
        return ""
    return _text(_run(base, ["show", "-s", "--format=%s", sha], check=False)).strip()


def _ref_for_sha(base, sha):
    if not sha:
        return ""
    refs = [item for item in _refs(base) if item["sha"] == sha]
    local = next((item["name"] for item in refs if item["group"] == "branch"), "")
    if local:
        return local
    return next((item["name"] for item in refs if item["group"] == "remote"), "")


def _operation_context(base, path, kind, head):
    branch = head["branch"]
    ours_ref = branch
    theirs_ref = ""
    ours_short = head["short"]
    theirs_short = ""
    ours_subject = ""
    theirs_subject = ""
    step = ""
    ours_label = "当前工作区"
    theirs_label = "对方版本"
    if kind == "merge":
        sha = _git_state_file(path, "MERGE_HEAD")
        theirs_short = sha[:7]
        theirs_subject = _commit_subject(base, sha)
        theirs_ref = _ref_for_sha(base, sha)
        if not theirs_ref:
            message = _git_state_file(path, "MERGE_MSG").splitlines()
            match = re.search(r"(?:branch|分支)\s+'([^']+)'", message[0] if message else "")
            theirs_ref = match.group(1) if match else ""
        ours_label = f"当前分支 {branch or ours_short}"
        theirs_label = (f"被合并分支 {theirs_ref}" if theirs_ref else "被合并提交")
    elif kind == "rebase":
        original = _git_state_file(path, "rebase-merge/head-name")
        if original.startswith("refs/heads/"):
            branch = original[len("refs/heads/"):]
            ours_ref = branch
        onto = _git_state_file(path, "rebase-merge/onto")
        onto_name = _git_state_file(path, "rebase-merge/onto_name")
        stopped = _git_state_file(path, "rebase-merge/stopped-sha")
        number = _git_state_file(path, "rebase-merge/msgnum")
        total = _git_state_file(path, "rebase-merge/end")
        if not onto:
            onto = _git_state_file(path, "rebase-apply/onto")
            stopped = _git_state_file(path, "rebase-apply/original-commit")
            number = _git_state_file(path, "rebase-apply/next")
            total = _git_state_file(path, "rebase-apply/last")
        onto_ref = _ref_for_sha(base, onto)
        ours_ref = onto_ref or onto_name or onto[:7]
        ours_short = onto[:7] or head["short"]
        if stopped:
            theirs_short = stopped[:7]
            theirs_subject = _commit_subject(base, stopped)
            theirs_label = "待应用的原始提交"
            theirs_ref = theirs_short
        else:
            theirs_label = "待应用的原始提交"
        ours_label = "当前 HEAD 版本"
        if number and total:
            step = f"第 {number}/{total} 个提交"
    elif kind == "cherry-pick":
        sha = _git_state_file(path, "CHERRY_PICK_HEAD")
        theirs_short = sha[:7]
        theirs_subject = _commit_subject(base, sha)
        theirs_ref = theirs_short
        ours_label = f"当前分支 {branch or ours_short}"
        theirs_label = f"选中提交 {theirs_short}"
    elif kind == "revert":
        sha = _git_state_file(path, "REVERT_HEAD")
        theirs_short = sha[:7]
        theirs_subject = _commit_subject(base, sha)
        theirs_ref = theirs_short
        ours_label = f"当前分支 {branch or ours_short}"
        theirs_label = f"被回滚提交 {theirs_short}"
    else:
        return {}
    return {
        "branch": branch,
        "operation": kind,
        "ours_label": ours_label,
        "ours_ref": ours_ref,
        "ours_short": ours_short,
        "ours_subject": ours_subject,
        "theirs_label": theirs_label,
        "theirs_ref": theirs_ref,
        "theirs_short": theirs_short,
        "theirs_subject": theirs_subject,
        "step": step,
    }


def operation_state(repo=None, path=""):
    base = _repo(repo)
    target, worktree = _worktree_at(base, path)
    kind, label = _operation_kind(target)
    conflicted = _conflicted_paths(target)
    stages = _unmerged_stages(target) if conflicted else {}
    head = _head(target)
    context = _operation_context(base, target, kind, head) if kind else {}
    return {
        "path": str(target),
        "branch": head["branch"],
        "short": head["short"],
        "operation": kind,
        "label": label,
        "context": context,
        "in_progress": bool(kind),
        "conflicted": [{
            "path": file,
            "stages": sorted(stages.get(file, [])),
            "ours": 2 in stages.get(file, set()),
            "theirs": 3 in stages.get(file, set()),
        } for file in conflicted],
        "conflict_count": len(conflicted),
        "can_continue": kind in {"merge", "rebase", "cherry-pick", "revert"},
        "can_abort": bool(kind),
        "can_skip": kind in {"rebase", "cherry-pick", "revert"},
        "worktree": worktree,
    }


def conflict_detail(repo=None, path="", file=""):
    base = _repo(repo)
    target, _ = _worktree_at(base, path)
    head = _head(target)
    kind, _ = _operation_kind(target)
    context = _operation_context(base, target, kind, head) if kind else {}
    name = _safe_relative_file(file)
    stages = _unmerged_stages(target).get(name, set())
    base_text, base_binary, base_cut = _blob_text(target, 1, name) if 1 in stages else ("", False, False)
    ours, ours_binary, ours_cut = _blob_text(target, 2, name) if 2 in stages else ("", False, False)
    theirs, theirs_binary, theirs_cut = _blob_text(target, 3, name) if 3 in stages else ("", False, False)
    working = ""
    working_binary = False
    working_cut = False
    candidate = target / name
    if candidate.is_file():
        data = candidate.read_bytes()
        working_binary = b"\0" in data
        working = data[:MAX_BLOB].decode("utf-8", "replace")
        working_cut = len(data) > MAX_BLOB
    return {
        "path": str(target),
        "file": name,
        "context": context,
        "stages": sorted(stages),
        "base": base_text,
        "ours": ours,
        "theirs": theirs,
        "working": working,
        "binary": base_binary or ours_binary or theirs_binary or working_binary,
        "truncated": base_cut or ours_cut or theirs_cut or working_cut,
    }


def conflict_agent_task(repo=None, path="", agent="", note="", auto=False,
                         session="", harness="external"):
    base = _repo(repo)
    target, worktree = _worktree_at(base, path)
    kind, label = _operation_kind(target)
    if not kind:
        raise GitError("当前工作树没有正在进行的 Git 操作，不需要 Agent 协助。")
    head = _head(target)
    context = _operation_context(base, target, kind, head)
    files = []
    for name in _conflicted_paths(target):
        stages = sorted(_unmerged_stages(target).get(name, set()))
        base_text, base_binary, base_cut = (
            _blob_text(target, 1, name) if 1 in stages else ("", False, False))
        ours, ours_binary, ours_cut = (
            _blob_text(target, 2, name) if 2 in stages else ("", False, False))
        theirs, theirs_binary, theirs_cut = (
            _blob_text(target, 3, name) if 3 in stages else ("", False, False))
        working = ""
        working_binary = False
        working_cut = False
        candidate = target / name
        if candidate.is_file():
            data = candidate.read_bytes()
            working_binary = b"\0" in data
            working = data[:MAX_BLOB].decode("utf-8", "replace")
            working_cut = len(data) > MAX_BLOB
        files.append({
            "file": name,
            "stages": stages,
            "base": base_text,
            "ours": ours,
            "theirs": theirs,
            "working": working,
            "binary": base_binary or ours_binary or theirs_binary or working_binary,
            "truncated": base_cut or ours_cut or theirs_cut or working_cut,
        })
    return {
        "kind": "flowpilot.git-conflict-task",
        "version": 1,
        "phase": "conflict",
        "agent": agent,
        "session": session or uuid4().hex,
        "harness": harness or "external",
        "auto": auto,
        "status": "ready",
        "note": note,
        "repo": str(base),
        "path": str(target),
        "worktree": worktree,
        "operation": kind,
        "operation_label": label,
        "context": context,
        "files": files,
        "allowed_actions": [
            "take-ours", "take-theirs", "mark-resolved", "continue", "skip", "abort",
        ],
        "apply_endpoint": "/api/git/conflicts/action",
        "interface": {
            "adapter": "flowpilot-git-agent/v1",
            "transport": "external",
            "reuse_session": True,
            "git_executor": "FlowPilot",
        },
        "validation": {
            "status": "not_run",
            "passed": False,
            "reason": "冲突处理完成后仍需执行集成验证。",
        },
        "instructions": (
            "只返回结构化决定；FlowPilot 只执行 allowed_actions。"
            "不得修改 .git 内部文件或直接覆盖未提交内容。"
        ),
        "suggested_prompt": (
            f"你在 {target} 处理 {label} 冲突。先阅读 files 中的 base/ours/theirs，"
            "按文件选择 take-ours 或 take-theirs，或给出人工合并建议；"
            "完成后继续、跳过或中止操作。"
        ),
    }


def git_agent_task(repo=None, path="", target="", phase="conflict", agent="", note="",
                   auto=False, session="", harness="external"):
    base = _repo(repo)
    target_path, worktree = _worktree_at(base, path)
    kind, label = _operation_kind(target_path)
    head = _head(target_path)
    if phase == "conflict" or kind:
        task = conflict_agent_task(repo=str(base), path=str(target_path),
                                    agent=agent, note=note, auto=auto,
                                    session=session, harness=harness)
        task["requested_phase"] = phase
        return task
    info = overview(base)
    target_name, target_sha = _integration_ref(info, target)
    merge_base = _text(_run(base, ["merge-base", target_sha, head["sha"]],
                              check=False)).strip()
    commits = []
    log = _text(_run(base, [
        "log", "--reverse", "--max-count=20", "--pretty=format:%h%x1f%an%x1f%s",
        f"{target_sha}..{head['sha']}",
    ], check=False))
    for line in log.splitlines():
        short, _, rest = line.partition("\x1f")
        author, _, subject = rest.partition("\x1f")
        if short:
            commits.append({"short": short, "author": author, "subject": subject})
    ours_files = []
    theirs_files = []
    diffstat = ""
    if merge_base:
        ours_files = [line for line in _text(_run(
            base, ["diff", "--name-only", f"{merge_base}..{target_sha}"],
            check=False)).splitlines() if line]
        theirs_files = [line for line in _text(_run(
            base, ["diff", "--name-only", f"{merge_base}..{head['sha']}"],
            check=False)).splitlines() if line]
        diffstat = _text(_run(
            base, ["diff", "--stat", f"{target_sha}...{head['sha']}"],
            check=False)).strip()
    overlap = sorted(set(ours_files) & set(theirs_files))
    risk = "high" if overlap else ("medium" if theirs_files else "low")
    return {
        "kind": "flowpilot.git-task",
        "version": 1,
        "phase": phase,
        "status": "ready",
        "agent": agent,
        "session": session or uuid4().hex,
        "harness": harness or "external",
        "auto": auto,
        "note": note,
        "repo": str(base),
        "path": str(target_path),
        "worktree": worktree,
        "operation": "",
        "operation_label": "",
        "head": head,
        "target": target_name,
        "target_short": target_sha[:7],
        "merge_base": merge_base[:7],
        "commits": commits,
        "ours_files": ours_files,
        "theirs_files": theirs_files,
        "overlap_files": overlap,
        "risk": risk,
        "diffstat": diffstat,
        "checks": ["运行受影响模块的单元测试", "检查接口兼容性", "手工验收关键 UI 交互"],
        "interface": {
            "adapter": "flowpilot-git-agent/v1",
            "transport": "external",
            "reuse_session": True,
            "git_executor": "FlowPilot",
        },
        "validation": {
            "status": "not_run",
            "passed": False,
            "reason": "Git 操作完成不等于集成验证通过。",
        },
        "instructions": (
            "只分析并给出建议或修改代码；Git 命令由 FlowPilot 执行。"
            "不得丢弃已有功能、修改无关代码或推送远端。"
        ),
        "suggested_prompt": (
            f"对比 {target_name} 与 {head['branch'] or head['short']} 的改动。"
            f"重点关注 {'、'.join(overlap)} 等重叠文件，评估冲突风险与回归范围。"
            if overlap else
            f"评估 {head['branch'] or head['short']} 合并到 {target_name} 的风险与验证范围。"
        ),
    }


def _agent_task_context(task):
    return {
        "repo": task.get("repo", ""),
        "path": task.get("path", ""),
        "target": task.get("target", ""),
        "phase": task.get("phase", "conflict"),
        "agent": task.get("agent", ""),
        "harness": task.get("harness", "external"),
        "note": task.get("note", ""),
        "validation": task.get("validation") or {},
    }


def record_agent_task(conn, task, status="task_ready", reset=False):
    context = _agent_task_context(task)
    session = str(task.get("session") or "")
    if not conn or not session:
        return task
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    reset_columns = (
        ",summary='',changed_files='[]',tests='[]',error=''" if reset else "")
    conn.execute(
        f"""INSERT INTO git_agent_session(
               session,repo,path,target,phase,status,agent,harness,executor,note,summary,
               changed_files,tests,error,validation,created,updated)
           VALUES(?,?,?,?,?,?,?,?,'',?,'', '[]','[]','',?,?,?)
           ON CONFLICT(session) DO UPDATE SET
               repo=excluded.repo,path=excluded.path,target=excluded.target,
               phase=excluded.phase,status=excluded.status,agent=excluded.agent,
               harness=excluded.harness,note=excluded.note,
               validation=excluded.validation,updated=excluded.updated{reset_columns}""",
        (
            session, context["repo"], context["path"], context["target"],
            context["phase"], status, context["agent"], context["harness"],
            context["note"],
            json.dumps(context["validation"], ensure_ascii=False), now, now,
        ),
    )
    return task


def _agent_update(conn, session, **fields):
    allowed = {
        "repo", "path", "target", "phase", "status", "agent", "harness",
        "executor", "note", "summary", "changed_files", "tests", "error",
        "validation",
    }
    values = {key: value for key, value in fields.items() if key in allowed}
    if not values:
        return
    values["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for key in ("changed_files", "tests", "validation"):
        if key in values and not isinstance(values[key], str):
            values[key] = json.dumps(values[key], ensure_ascii=False)
    columns = ", ".join(f"{key}=?" for key in values)
    conn.execute(
        f"UPDATE git_agent_session SET {columns} WHERE session=?",
        (*values.values(), session),
    )


def get_agent_session(conn, repo="", session=""):
    row = conn.execute(
        "SELECT * FROM git_agent_session WHERE session=?", (session,),
    ).fetchone()
    if not row:
        raise GitError("找不到这个 Agent 会话。")
    item = dict(row)
    base = _repo(repo or item.get("repo"))
    if _repo_key(base) != item["repo"]:
        raise GitError("Agent 会话不属于这个仓库。")
    for key, fallback in (("changed_files", []), ("tests", []), ("validation", {})):
        try:
            item[key] = json.loads(item.get(key) or "")
        except (TypeError, ValueError):
            item[key] = fallback
    return item


def dispatch_agent_task(conn, repo="", session="", executor="", note=""):
    item = get_agent_session(conn, repo=repo, session=session)
    if item["status"] in {"verification_passed", "verification_failed"}:
        raise GitError("这个 Agent 会话已经完成验证，不能重新派发。")
    _agent_update(
        conn, session, status="dispatched", executor=executor or "external",
        note=(item.get("note") or "") if not note else note,
    )
    return get_agent_session(conn, repo=repo, session=session)


def pause_agent_session(conn, repo="", session="", note=""):
    item = get_agent_session(conn, repo=repo, session=session)
    _agent_update(conn, session, status="paused",
                  note=note or item.get("note", ""))
    return get_agent_session(conn, repo=repo, session=session)


def update_agent_session(conn, repo="", session="", note="", executor=""):
    item = get_agent_session(conn, repo=repo, session=session)
    fields = {}
    if note is not None:
        fields["note"] = note
    if executor:
        fields["executor"] = executor
    if fields:
        _agent_update(conn, session, **fields)
    return get_agent_session(conn, repo=repo, session=session)


def report_agent_feedback(conn, repo="", session="", status="working", summary="",
                          changed_files=None, tests=None, error="",
                          auto_continue=False):
    item = get_agent_session(conn, repo=repo, session=session)
    changed = []
    for name in changed_files or []:
        changed.append(_safe_relative_file(name))
    test_items = [dict(test) for test in (tests or [])]
    validation = item.get("validation") or {}
    if item.get("phase") == "verify" and test_items:
        failed = [test for test in test_items if test.get("status") == "failed"]
        passed = [test for test in test_items
                  if test.get("status") == "passed"]
        if failed:
            validation = {
                "status": "failed",
                "passed": False,
                "reason": f"{len(failed)} 项测试失败。",
            }
        elif passed:
            validation = {
                "status": "passed",
                "passed": True,
                "reason": f"{len(passed)} 项测试通过。",
            }
    _agent_update(
        conn, session, status=status, summary=summary, changed_files=changed,
        tests=test_items, error=error, validation=validation,
    )
    result = get_agent_session(conn, repo=repo, session=session)
    if status == "resolved" and auto_continue and item.get("phase") == "conflict":
        return apply_agent_resolution(conn, repo=repo, session=session,
                                       target=item.get("target", ""))
    return result


def _has_conflict_markers(path):
    try:
        data = path.read_bytes()
    except OSError:
        return True
    if b"\0" in data:
        return False
    return b"<<<<<<< " in data and b">>>>>>> " in data


def apply_agent_resolution(conn, repo="", session="", target="", note=""):
    item = get_agent_session(conn, repo=repo, session=session)
    base = _repo(repo or item["repo"])
    target_path, _ = _worktree_at(base, item.get("path", ""))
    kind, label = _operation_kind(target_path)
    if not kind:
        state = operation_state(repo=str(base), path=str(target_path))
        _agent_update(conn, session, status="git_completed",
                      summary="Git 操作已经完成；集成验证状态未变。",
                      validation=item.get("validation") or {
                          "status": "not_run", "passed": False,
                          "reason": "尚未运行集成验证。",
                      })
        return {
            "ok": True,
            "session": get_agent_session(conn, repo=str(base), session=session),
            "git_state": state,
            "verification_task": None,
        }
    conflicted = _conflicted_paths(target_path)
    unresolved = [name for name in conflicted
                  if _has_conflict_markers(target_path / name)]
    if unresolved:
        message = "仍有冲突标记未处理：" + "、".join(unresolved[:8])
        _agent_update(conn, session, status="blocked", error=message)
        raise GitError(message)
    if conflicted:
        staged = _run(target_path, ["add", "--", *conflicted], check=False)
        if staged.returncode:
            message = f"暂存 Agent 处理结果失败：{_failure_text(staged)}"
            _agent_update(conn, session, status="failed", error=message)
            raise GitError(message)
    before = _head(target_path)["sha"]
    try:
        state = resolve_conflict(repo=str(base), path=str(target_path),
                                 action="continue")
    except GitError as error:
        state = operation_state(repo=str(base), path=str(target_path))
        if state.get("in_progress"):
            message = str(error)
            _agent_update(conn, session, status="conflict_pending",
                          summary=message, error="")
            return {
                "ok": False,
                "session": get_agent_session(conn, repo=str(base), session=session),
                "git_state": state,
                "verification_task": None,
            }
        _agent_update(conn, session, status="failed", error=str(error))
        raise
    after = _head(target_path)["sha"]
    _record(conn, _repo_key(base), f"agent-{kind}-continue", "success",
            item.get("target", ""), target, before, after, "",
            note or item.get("summary", ""))
    _agent_update(
        conn, session, status="git_completed", phase="verify",
        summary=item.get("summary") or f"{label} 已完成，等待集成验证。",
        validation={
            "status": "not_run",
            "passed": False,
            "reason": "Git 操作完成不等于集成验证通过。",
        },
    )
    current = get_agent_session(conn, repo=str(base), session=session)
    verify = git_agent_task(
        repo=str(base), path=str(target_path), target=target or current["target"],
        phase="verify", agent=current.get("agent", ""),
        session=session, harness=current.get("harness", "external"),
        note=current.get("note", ""),
    )
    record_agent_task(conn, verify, status="verification_pending")
    return {
        "ok": True,
        "session": get_agent_session(conn, repo=str(base), session=session),
        "git_state": state,
        "verification_task": verify,
    }


def apply_agent_files(conn, repo="", session="", files=None, summary="", note=""):
    """Write model-produced full file contents, stage them, and continue Git.

    This stays deliberately narrow: only the currently conflicted files may be
    changed, conflict markers are rejected, and every write is backed up inside
    the repository's Git directory before it replaces the working copy.
    """
    item = get_agent_session(conn, repo=repo, session=session)
    base = _repo(repo or item["repo"])
    target_path, _ = _worktree_at(base, item.get("path", ""))
    kind, label = _operation_kind(target_path)
    if not kind:
        raise GitError("当前工作树没有未完成的 Git 操作。")
    conflicted = _conflicted_paths(target_path)
    if not conflicted:
        raise GitError("当前工作树没有待解决的冲突文件。")
    allowed = set(conflicted)
    specs = {}
    for entry in files or []:
        if not isinstance(entry, dict):
            raise GitError("Agent 返回的文件条目格式不正确。")
        name = _safe_relative_file(entry.get("file", ""))
        content = entry.get("content")
        if not isinstance(content, str):
            raise GitError(f"{name} 没有返回完整文件内容。")
        data = content.encode("utf-8")
        if len(data) > MAX_BLOB * 4:
            raise GitError(f"{name} 超过 Agent 可安全写回的大小限制。")
        if name in specs:
            raise GitError(f"Agent 重复返回了文件：{name}")
        specs[name] = content
    unexpected = sorted(set(specs) - allowed)
    if unexpected:
        raise GitError("Agent 试图修改非冲突文件：" + "、".join(unexpected[:6]))
    missing = sorted(allowed - set(specs))
    if missing:
        raise GitError("Agent 没有覆盖全部冲突文件：" + "、".join(missing[:6]))

    root = target_path.resolve()
    git_dir = Path(_text(_run(target_path, ["rev-parse", "--git-path", "flowpilot-agent"],
                               check=False)).strip() or ".git/flowpilot-agent")
    if not git_dir.is_absolute():
        git_dir = target_path / git_dir
    backup_dir = git_dir / session
    for name in conflicted:
        content = specs[name]
        if b"<<<<<<< " in content.encode("utf-8") and b">>>>>>> " in content.encode("utf-8"):
            raise GitError(f"{name} 仍包含 Git 冲突标记，已拒绝写回。")
        candidate = (root / name).resolve()
        if not candidate.is_relative_to(root):
            raise GitError(f"{name} 不在当前工作树内。")
        if candidate.exists() and candidate.is_symlink():
            raise GitError(f"{name} 是符号链接，Agent 不能覆盖。")
        if candidate.exists():
            backup = backup_dir / name
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup.write_bytes(candidate.read_bytes())
        candidate.parent.mkdir(parents=True, exist_ok=True)
        temporary = candidate.with_name(f".{candidate.name}.flowpilot-agent.tmp")
        temporary.write_bytes(content.encode("utf-8"))
        os.replace(temporary, candidate)

    names = sorted(specs)
    report_agent_feedback(
        conn, repo=str(base), session=session, status="working",
        summary=(summary or item.get("summary") or f"Agent 修改了 {len(names)} 个冲突文件。")[:8000],
        changed_files=names, tests=[], error="",
    )
    result = apply_agent_resolution(
        conn, repo=str(base), session=session,
        target=item.get("target", ""), note=note or summary,
    )
    result["files"] = names
    result["backup_dir"] = str(backup_dir)
    result["operation"] = label
    return result


def resolve_conflict(repo=None, path="", action="continue", file=""):
    base = _repo(repo)
    target, _ = _worktree_at(base, path)
    kind, label = _operation_kind(target)
    name = _safe_relative_file(file) if file else ""
    if action in {"take-ours", "take-theirs", "mark-resolved"}:
        if not name:
            raise GitError("请选择要处理的冲突文件。")
        stages = _unmerged_stages(target).get(name, set())
        if action == "take-ours" and 2 not in stages:
            raise GitError("这个文件没有“我方”版本，无法采用。")
        if action == "take-theirs" and 3 not in stages:
            raise GitError("这个文件没有“对方”版本，无法采用。")
        if action == "take-ours":
            result = _run(target, ["checkout", "--ours", "--", name], check=False)
        elif action == "take-theirs":
            result = _run(target, ["checkout", "--theirs", "--", name], check=False)
        else:
            result = _run(target, ["add", "-A", "--", name], check=False)
        if result.returncode:
            raise GitError(f"处理冲突文件失败：{_failure_text(result)}")
        if action != "mark-resolved":
            added = _run(target, ["add", "--", name], check=False)
            if added.returncode:
                raise GitError(f"暂存冲突文件失败：{_failure_text(added)}")
        return operation_state(repo=repo, path=path)
    if not kind:
        raise GitError("当前工作树没有未完成的 Git 操作。")
    command = {
        "continue": {
            "merge": ["merge", "--continue"],
            "rebase": ["rebase", "--continue"],
            "cherry-pick": ["cherry-pick", "--continue"],
            "revert": ["revert", "--continue"],
        },
        "abort": {
            "merge": ["merge", "--abort"],
            "rebase": ["rebase", "--abort"],
            "cherry-pick": ["cherry-pick", "--abort"],
            "revert": ["revert", "--abort"],
        },
        "skip": {
            "rebase": ["rebase", "--skip"],
            "cherry-pick": ["cherry-pick", "--skip"],
            "revert": ["revert", "--skip"],
        },
    }
    args = command.get(action, {}).get(kind)
    if not args:
        raise GitError(f"{label} 不支持这个操作。")
    if action == "continue":
        remaining = _conflicted_paths(target)
        if remaining:
            raise GitError(f"还有 {len(remaining)} 个文件没有解决："
                           + "、".join(remaining[:6]))
    result = _run(target, ["-c", "core.editor=true", *args], check=False, timeout=120, env={"GIT_EDITOR": ":"})
    if result.returncode:
        raise GitError(f"{label} {action} 失败：{_failure_text(result)}")
    state = operation_state(repo=repo, path=path)
    state["message"] = _failure_text(result)
    return state


def _prepare_worktree(base, branch, role):
    tip_branch, _ = _branch_tip(base, branch)
    worktree = _worktree_for(base, tip_branch)
    if not worktree:
        raise GitError(f"{role}分支 {tip_branch} 没有已检出的工作树，请先在工作树中打开它。")
    if worktree.get("locked"):
        raise GitError(f"{role}工作树被锁定，不能执行操作。")
    count = _status(base, worktree["path"])
    if count is None:
        raise GitError(f"{role}工作树不可用：{worktree['path']}")
    if count:
        raise GitError(f"{role}工作树有 {count} 个未提交改动，请先提交或暂存。")
    blocker = _operation_blocker(worktree["path"])
    if blocker:
        raise GitError(f"{role}工作树正处在未完成的 {blocker} 状态，请先继续或回退该操作。")
    return worktree


def _operation_result(action, source, target, worktree, output):
    head = _head(Path(worktree))
    subject = _text(_run(Path(worktree), [
        "log", "-1", "--format=%s", head["sha"],
    ], check=False)).strip()
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return {
        "action": action,
        "source": source,
        "target": target,
        "worktree": worktree,
        "sha": head["sha"],
        "short": head["short"],
        "subject": subject,
        "message": "；".join(lines[-3:]),
    }


def _ref_snapshot(base):
    output = _text(_run(base, [
        "for-each-ref", "--format=%(refname)\t%(objectname)",
        "refs/heads", "refs/remotes",
    ], check=False))
    refs = {}
    for line in output.splitlines():
        name, _, sha = line.partition("\t")
        if name and sha:
            refs[name] = sha
            if len(refs) >= 500:
                break
    head = _head(base)
    return json.dumps({"head": head, "refs": refs}, ensure_ascii=False, separators=(",", ":"))


def _record(conn, repo, action, status, branch, target, before, after,
            snapshot="", message=""):
    conn.execute(
        """INSERT INTO git_operation_log(
               repo,action,status,branch,target,before_sha,after_sha,snapshot,message,created)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (repo, action, status, branch or "", target or "", before or "", after or "",
         snapshot or "", (message or "")[:2000],
         datetime.now(timezone.utc).isoformat(timespec="seconds")),
    )


def _audit(conn, repo, action, target, call, branch=""):
    base = _repo(repo)
    key = _repo_key(base)
    head = _head(base)
    before = head["sha"]
    branch = branch or head["branch"]
    snapshot = _ref_snapshot(base)
    sqlite_runtime.release_write_transaction(conn, f"Git 操作 {action}")
    try:
        result = call()
    except Exception as error:
        _record(conn, key, action, "failed", branch, target, before, "",
                snapshot, str(error))
        raise
    after = _head(base)["sha"]
    message = ""
    if isinstance(result, dict):
        message = str(result.get("message") or result.get("subject") or "")
    _record(conn, key, action, "success", branch, target, before, after, snapshot, message)
    return result


def operation_log(conn, repo=None, limit=MAX_LOG):
    base = _repo(repo)
    key = _repo_key(base)
    limit = max(1, min(int(limit), MAX_LOG))
    rows = conn.execute(
        """SELECT id,action,status,branch,target,before_sha,after_sha,snapshot,message,created
           FROM git_operation_log WHERE repo=? ORDER BY id DESC LIMIT ?""",
        (key, limit),
    ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        snapshot = item.pop("snapshot", "")
        try:
            refs = json.loads(snapshot).get("refs", {}) if snapshot else {}
        except (ValueError, AttributeError):
            refs = {}
        item["ref_count"] = len(refs)
        item["before_short"] = item["before_sha"][:7]
        item["after_short"] = item["after_sha"][:7]
        items.append(item)
    return {"repo": key, "entries": items}


def _pr_merge_records(conn, repo_key, limit=MAX_LOG):
    rows = conn.execute(
        """SELECT branch,target,before_sha,after_sha,message,created
           FROM git_operation_log
           WHERE repo=? AND action='github-pr-merge' AND status='success'
             AND before_sha<>'' AND after_sha<>''
           ORDER BY id DESC LIMIT ?""",
        (repo_key, limit),
    ).fetchall()
    items = []
    for row in rows:
        message = str(row["message"] or "")
        number = PR_MERGE_NUMBER.search(message)
        if not number:
            continue
        method = PR_MERGE_METHOD.search(message)
        items.append({
            "number": int(number.group(1)),
            "method": method.group(1).lower() if method else "",
            "source_sha": str(row["before_sha"] or ""),
            "target_sha": str(row["after_sha"] or ""),
            "branch": str(row["branch"] or ""),
            "base": str(row["target"] or ""),
            "created": str(row["created"] or ""),
        })
    return items


def reflog(repo=None, ref="HEAD", limit=MAX_LOG):
    base = _repo(repo)
    value = str(ref or "HEAD").strip()
    if not value or len(value) > 200 or not RELOG_PATTERN.fullmatch(value):
        raise GitError("Reflog 引用不合法。")
    limit = max(1, min(int(limit), MAX_LOG))
    output = _text(_run(base, [
        "reflog", "show", "--date=iso-strict", f"--max-count={limit}",
        "--format=%H%x1f%h%x1f%gd%x1f%gs%x1f%an%x1f%ad", value,
    ], check=False))
    entries = []
    for line in output.splitlines():
        fields = line.split("\x1f")
        if len(fields) < 6:
            continue
        entries.append({
            "sha": fields[0], "short": fields[1], "selector": fields[2],
            "subject": fields[3], "author": fields[4], "created": fields[5],
        })
    return {"ref": value, "branch": _head(base)["branch"], "entries": entries}


def restore_reflog(repo=None, ref="HEAD", sha="", mode="branch", name="", confirm=False):
    base = _repo(repo)
    target_ref = str(ref or "HEAD").strip()
    value = str(sha or "").strip()
    if (not target_ref or len(target_ref) > 200 or not RELOG_PATTERN.fullmatch(target_ref)
            or not value or len(value) > 200 or not RELOG_PATTERN.fullmatch(value)):
        raise GitError("Reflog 引用或提交编号不合法。")
    commit = _text(_run(base, ["rev-parse", "--verify", f"{value}^{{commit}}"],
                        check=False)).strip()
    if not commit:
        raise GitError("找不到要恢复的提交。")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    if mode == "branch":
        head = _head(base)
        current = head["branch"] or "detached"
        default = f"restore/{current.replace('/', '-')}-{stamp}"
        branch = _branch_name(base, name or default)
        if _run(base, ["show-ref", "--verify", f"refs/heads/{branch}"],
                check=False).returncode == 0:
            raise GitError("恢复分支已经存在，请换一个名称。")
        created = _run(base, ["branch", branch, commit], check=False)
        if created.returncode:
            raise GitError(f"创建恢复分支失败：{_failure_text(created)}")
        return {"mode": mode, "ref": target_ref, "sha": commit, "short": commit[:7],
                "branch": branch, "message": f"已创建恢复分支 {branch}"}
    if not confirm:
        raise GitError("重置当前分支会移动分支指针，需要明确确认。")
    worktree = _worktree_at(base, "")
    path, meta = worktree
    if meta.get("locked"):
        raise GitError("主工作树已锁定，不能重置。")
    count = _status(base, str(path))
    if count:
        raise GitError(f"工作树有 {count} 个未提交改动，请先提交或暂存。")
    blocker = _operation_blocker(path)
    if blocker:
        raise GitError(f"工作树正处在未完成的 {blocker} 状态，请先继续或回退该操作。")
    head = _head(path)
    if not head["branch"]:
        raise GitError("分离 HEAD 不能直接重置，请先切换到一个本地分支。")
    backup = f"refs/flowpilot/backup/{head['branch']}/{stamp}"
    _run(path, ["update-ref", backup, head["sha"]], check=False)
    result = _run(path, ["reset", "--hard", commit], check=False, timeout=120)
    if result.returncode:
        raise GitError(f"重置失败：{_failure_text(result)}")
    return {"mode": mode, "ref": target_ref, "sha": commit, "short": commit[:7],
            "branch": head["branch"], "backup": backup,
            "message": f"已把 {head['branch']} 重置到 {commit[:7]}，备份 {backup}"}


def create_branch(repo=None, name="", start="HEAD"):
    base = _repo(repo)
    branch = _branch_name(base, name)
    commit = _commit_ref(base, start)
    if _run(base, ["show-ref", "--verify", f"refs/heads/{branch}"], check=False).returncode == 0:
        raise GitError("这个本地分支已经存在。")
    _run(base, ["branch", branch, commit])
    return {"branch": branch, "sha": commit, "short": commit[:7]}


def delete_branch(conn, repo=None, branch="", force=False):
    base = _repo(repo)
    name, _ = _branch_tip(base, branch)
    if name in {"main", "master"}:
        raise GitError("不能删除集成主线分支。")
    worktree = _worktree_for(base, name)
    if worktree:
        raise GitError(f"分支正在 {worktree['label']} 中检出，请先切换或移除该工作树。")
    if not force and _run(base, ["merge-base", "--is-ancestor", name, "HEAD"],
                          check=False).returncode:
        raise GitError("分支尚未合并到当前 HEAD。确认不再需要后可勾选强制删除。")
    result = _run(base, ["branch", "-D" if force else "-d", name], check=False)
    if result.returncode:
        message = _text(result).strip()
        detail = result.stderr.decode("utf-8", "replace").strip()
        reason = detail.splitlines()[-1] if detail else message.splitlines()[-1] if message else ""
        if not force and "not fully merged" in detail:
            raise GitError("分支尚未完全合并。确认不再需要后可勾选强制删除。")
        raise GitError(reason or "删除分支失败。")
    key = _repo_key(base)
    conn.execute("DELETE FROM git_branch_note WHERE repo=? AND branch=?", (key, name))
    return {"branch": name}


def merge_branch(repo=None, source="", target="", ff_only=False):
    base = _repo(repo)
    source_name, _ = _branch_tip(base, source)
    target_name, _ = _branch_tip(base, target)
    if source_name == target_name:
        raise GitError("不能把分支合并到它自己。")
    worktree = _prepare_worktree(base, target_name, "目标")
    args = ["merge", "--no-edit", *(["--ff-only"] if ff_only else []), source_name]
    result = _run(Path(worktree["path"]), args,
                  check=False, timeout=120)
    if result.returncode:
        output = "\n".join([
            result.stdout.decode("utf-8", "replace"),
            result.stderr.decode("utf-8", "replace"),
        ]).strip()
        detail = next((line.strip() for line in reversed(output.splitlines()) if line.strip()), "")
        raise GitError(
            f"合并未完成，可能产生了冲突。请到 {worktree['path']} 解决后继续；"
            + (f" Git：{detail}" if detail else "")
        )
    output = "\n".join([
        result.stdout.decode("utf-8", "replace"),
        result.stderr.decode("utf-8", "replace"),
    ])
    return _operation_result("merge", source_name, target_name, worktree["path"], output)


def rebase_branch(repo=None, source="", target=""):
    base = _repo(repo)
    source_name, _ = _branch_tip(base, source)
    target_name, _ = _branch_tip(base, target)
    if source_name == target_name:
        raise GitError("不能把分支变基到它自己。")
    worktree = _prepare_worktree(base, source_name, "源")
    result = _run(Path(worktree["path"]), ["rebase", target_name],
                  check=False, timeout=180)
    if result.returncode:
        output = "\n".join([
            result.stdout.decode("utf-8", "replace"),
            result.stderr.decode("utf-8", "replace"),
        ]).strip()
        detail = next((line.strip() for line in reversed(output.splitlines()) if line.strip()), "")
        raise GitError(
            f"Rebase 未完成，可能产生了冲突。请到 {worktree['path']} 解决后继续；"
            + (f" Git：{detail}" if detail else "")
        )
    output = "\n".join([
        result.stdout.decode("utf-8", "replace"),
        result.stderr.decode("utf-8", "replace"),
    ])
    return _operation_result("rebase", source_name, target_name, worktree["path"], output)


def create_worktree(repo=None, path="", branch="", create=True, start="HEAD",
                     mode=None, base="", conn=None):
    repo_path = _repo(repo)
    info = overview(repo_path)
    selected = mode or ("branch" if create else "existing")
    if selected not in {"branch", "detached", "existing"}:
        raise GitError("工作树创建方式不合法。")
    base_name, base_sha = _integration_ref(info, base)
    name = ""
    commit = ""
    if selected == "branch":
        name = _branch_name(repo_path, branch)
        if _run(repo_path, ["show-ref", "--verify", f"refs/heads/{name}"],
                check=False).returncode == 0:
            raise GitError("这个本地分支已经存在，请改用“使用已有分支”或换一个名称。")
        commit = _commit_ref(repo_path, start)
        label = name
    elif selected == "detached":
        commit = _commit_ref(repo_path, start)
        label = f"detached-{commit[:7]}"
    else:
        name, commit = _branch_tip(repo_path, branch)
        if _worktree_for(repo_path, name):
            raise GitError("这个分支已经在另一个工作树中检出。")
        label = name
    explicit_path = str(path or "").strip()
    target = (_target_path(repo_path, explicit_path) if explicit_path
              else _default_worktree_path(repo_path, label))
    if target.exists():
        if not target.is_dir():
            raise GitError("工作树目标路径已存在且不是文件夹。")
        try:
            if any(target.iterdir()):
                raise GitError(
                    f"工作树目标文件夹 {target} 已存在且不为空。"
                    "请改成一个不存在或为空的新路径（例如在目录名后加 -2），或先移除旧 worktree。"
                )
        except OSError as error:
            raise GitError("无法检查工作树目标文件夹。") from error
    if selected == "branch":
        args = ["worktree", "add", "-b", name, str(target), commit]
    elif selected == "detached":
        args = ["worktree", "add", "--detach", str(target), commit]
    else:
        args = ["worktree", "add", str(target), name]
    result = _run(repo_path, args, check=False, timeout=120)
    if result.returncode:
        raise GitError(_failure_text(result))
    worktree = next((item for item in _worktrees(repo_path)
                     if item.get("path")
                     and os.path.normcase(str(Path(item["path"]).resolve()))
                     == os.path.normcase(str(target))), {})
    shared_env = worktree_env.link_shared_env(repo_path, target)
    _save_worktree_base(conn, _repo_key(repo_path), target, base_name)
    return {"path": str(target), "branch": name, "mode": selected,
            "start": start, "start_sha": commit, "base": base_name,
            "base_sha": base_sha, "worktree": worktree, "shared_env": shared_env}


def claim_worktree(repo=None, branch="", path="", *, sync_main=False, progress=None):
    """Create the claimed worktree, or resume the same branch/worktree on retry."""
    def report(message):
        if callable(progress):
            try:
                progress(message)
            except Exception:
                pass

    base = _repo(repo)
    with _repo_lock(_repo_key(base)):
        name = _branch_name(base, branch)
        main_sha = _local_branch_tip(base, "main")
        if not main_sha:
            raise GitError("本地没有 main 分支，无法领取需求。")
        remotes = set(_remote_names(base))
        is_fork = {"origin", "upstream"} <= remotes
        if is_fork and sync_main:
            report("正在同步上游与 Fork 的 main…")
            try:
                _sync_fork_main_locked(base)
            except GitError as exc:
                raise GitError(f"本地 main 与 upstream/main 同步失败：{exc}") from exc
            main_sha = _local_branch_tip(base, "main")
            remote_name = "upstream"
            upstream = "upstream/main"
        else:
            upstream = _text(_run(
                base, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "main@{upstream}"],
                check=False,
            )).strip()
            if not upstream:
                raise GitError("本地 main 没有设置上游分支，无法确认是否一致。")
            remote_name, separator, remote_branch = upstream.partition("/")
            if not separator or remote_branch != "main":
                raise GitError(f"本地 main 的上游是 {upstream}，不是 main 分支。")
            remote_name = _remote_name(base, remote_name)
            if sync_main:
                report("正在同步远端 main…")
                try:
                    _sync_branch_locked(base, "main", remote_name, direction="remote-to-local")
                except GitError as exc:
                    raise GitError(f"本地 main 与 {upstream} 同步失败：{exc}") from exc
                main_sha = _local_branch_tip(base, "main")
            else:
                report("正在检查远端 main…")
                fetch_remote(repo=str(base), remote=remote_name, prune=True)
        upstream_ref = f"refs/remotes/{remote_name}/main"
        upstream_sha = _text(_run(
            base, ["rev-parse", "--verify", f"{upstream_ref}^{{commit}}"], check=False,
        )).strip()
        if not upstream_sha:
            raise GitError(f"远端 {remote_name} 没有 main 分支，无法领取需求。")
        if main_sha != upstream_sha:
            ahead, behind = _branch_relation(base, main_sha, upstream_sha)
            raise GitError(
                f"本地 main 与 {remote_name}/main 不一致（领先 {ahead}，落后 {behind}）。"
                "请先同步，再领取需求；未创建分支和工作树。"
            )
        report("正在创建或恢复分支与 Worktree…")
        target_path = path
        if str(path or "").strip():
            root = Path(str(path).strip()).expanduser()
            if not root.is_absolute():
                root = (base / root).resolve()
            if root.exists() and not root.is_dir():
                raise GitError("Worktree 根目录路径已存在且不是文件夹。")
            try:
                root.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                raise GitError(f"无法创建 Worktree 根目录 {root}。") from error
            target_path = str(root / _safe_slug(name))
        target = Path(target_path).resolve() if str(target_path or "").strip() else None
        worktrees = _worktrees(base)
        existing_branch = _local_branch_tip(base, name)
        existing_for_branch = next(
            (
                item for item in worktrees
                if item.get("branch") == name and not item.get("bare")
            ),
            None,
        )
        if existing_for_branch:
            existing_path = Path(existing_for_branch["path"]).resolve()
            if target is not None and os.path.normcase(str(existing_path)) != os.path.normcase(str(target)):
                raise GitError(
                    f"这个分支已经在另一个工作树中检出：{existing_path}。"
                )
            base_name, base_sha = _integration_ref(overview(base), "main")
            return {
                "repo": str(base),
                "path": str(existing_path),
                "branch": name,
                "mode": "existing",
                "start": "main",
                "start_sha": existing_branch or main_sha,
                "base": base_name,
                "base_sha": base_sha,
                "worktree": existing_for_branch,
                "shared_env": None,
                "reused": True,
            }
        if existing_branch:
            created = create_worktree(
                repo=str(base), path=str(target) if target is not None else "",
                branch=name, create=True, start=main_sha, mode="existing", base="main",
            )
            created["reused"] = True
        else:
            if target is not None:
                occupied = next(
                    (
                        item for item in worktrees
                        if item.get("path")
                        and not item.get("bare")
                        and os.path.normcase(str(Path(item["path"]).resolve()))
                        == os.path.normcase(str(target))
                    ),
                    None,
                )
                if occupied:
                    owner = occupied.get("branch") or "未知分支"
                    raise GitError(
                        f"Worktree 目标目录已经由分支 {owner} 使用，请更换分支名或根目录。"
                    )
            created = create_worktree(
                repo=str(base), path=str(target) if target is not None else "",
                branch=name, create=True, start=main_sha, mode="branch", base="main",
            )
            created["reused"] = False
        created.update({
            "repo": str(base),
            "main_sha": main_sha,
            "upstream": upstream,
            "upstream_sha": upstream_sha,
        })
        return created


def _is_recoverable_orphan_worktree(base: Path, target: Path) -> bool:
    if not target.is_dir() or os.path.normcase(str(target)) == os.path.normcase(str(base)):
        return False
    if worktree_env.repo_linked_entries(target, base):
        return True
    for name in worktree_env.SHARED_DIRS:
        link_path = target / name
        if worktree_env._is_link(link_path):
            try:
                if os.path.normcase(str(link_path.resolve())) == os.path.normcase(str((base / name).resolve())):
                    return True
            except OSError:
                continue
    return False


def _resolve_worktree_for_delete(base: Path, path: str) -> tuple[Path, dict | None]:
    try:
        return _worktree_at(base, path, include_status=False)
    except GitError as exc:
        if "不是当前仓库的工作树" not in str(exc) or not path:
            raise
        target = _target_path(base, path)
        if _is_recoverable_orphan_worktree(base, target):
            return target, None
        raise


def _worktree_confirmation_detail(exc):
    serialize = getattr(exc, "to_detail", None)
    return serialize() if callable(serialize) else None


def delete_worktree(repo=None, path="", force=False, confirmation_token=""):
    import worktree_ops

    base = _repo(repo)
    target, worktree = _resolve_worktree_for_delete(base, path)
    if not worktree and not (target.exists() or worktree_env._is_link(target)):
        raise GitError("找不到这个工作树。")
    try:
        return worktree_ops.run_worktree_delete_sync(
            entry="git_tree",
            repo=str(base),
            worktree_path=str(target),
            branch=(worktree or {}).get("branch", ""),
            force=bool(force),
            confirmation_token=str(confirmation_token or ""),
        )
    except worktree_ops.WorktreeBusyError as exc:
        raise GitError(str(exc), status_code=409, detail=exc.active_job) from exc
    except worktree_ops.WorktreeOpError as exc:
        raise GitError(
            str(exc),
            timed_out=exc.timed_out,
            tree_terminated=exc.tree_terminated,
            status_code=503 if exc.timed_out else (exc.status_code or 422),
            detail=_worktree_confirmation_detail(exc),
        ) from exc


def sync_worktree(repo=None, path="", remote="origin"):
    base = _repo(repo)
    target, worktree = _worktree_at(base, path)
    if worktree.get("locked"):
        raise GitError("工作树已锁定，不能同步。")
    count = _status(base, str(target))
    if count is None:
        raise GitError("工作树不可用。")
    if count:
        raise GitError(f"工作树有 {count} 个未提交改动，请先提交或暂存。")
    blocker = _operation_blocker(target)
    if blocker:
        raise GitError(f"工作树正处在未完成的 {blocker} 状态，请先继续或回退该操作。")
    branch = worktree.get("branch") or _head(target)["branch"]
    if not branch:
        raise GitError("工作树处于分离 HEAD 状态，无法同步。")
    remote_name = _remote_name(base, remote)
    fetched = _run(target, ["fetch", "--prune", remote_name], check=False, timeout=180)
    if fetched.returncode:
        raise GitError(f"Fetch 失败：{_failure_text(fetched)}")
    upstream = _text(_run(target, [
        "rev-parse", "--abbrev-ref", "--symbolic-full-name", f"{branch}@{{upstream}}",
    ], check=False)).strip()
    if not upstream:
        raise GitError(f"分支 {branch} 没有设置上游，无法同步。")
    counts = _text(_run(target, [
        "rev-list", "--left-right", "--count", f"{branch}...{upstream}",
    ], check=False)).split()
    ahead, behind = (map(int, counts) if len(counts) == 2
                     and all(value.isdigit() for value in counts) else (0, 0))
    if behind == 0:
        return {"path": str(target), "branch": branch, "upstream": upstream,
                "ahead": ahead, "behind": behind, "message": "已经是最新状态。"}
    if ahead and behind:
        raise GitError("本地分支与上游已经分叉，不能用快进方式同步，请先手动处理。")
    merged = _run(target, ["merge", "--ff-only", upstream], check=False, timeout=120)
    if merged.returncode:
        raise GitError(f"同步失败：{_failure_text(merged)}")
    return {"path": str(target), "branch": branch, "upstream": upstream,
            "ahead": 0, "behind": 0, "message": "已快进到上游最新提交。"}


def sync_worktree_to(repo=None, path="", source="", strategy="auto"):
    base = _repo(repo)
    target, worktree = _require_clean_worktree(base, path, "当前")
    source_name, source_sha = _branch_tip(base, source)
    source_worktree = _worktree_for(base, source_name)
    if source_worktree and os.path.normcase(source_worktree["path"]) == os.path.normcase(str(target)):
        raise GitError("不能把工作树同步到它当前检出的分支。")
    head = _head(target)
    if head["sha"] == source_sha:
        return {"path": str(target), "branch": head["branch"], "source": source_name,
                "before": head["sha"], "after": head["sha"], "action": "none",
                "message": "工作树已经位于目标分支最新提交。"}
    head_ancestor = _run(target, ["merge-base", "--is-ancestor", head["sha"], source_sha],
                          check=False).returncode == 0
    source_ancestor = _run(target, ["merge-base", "--is-ancestor", source_sha, head["sha"]],
                            check=False).returncode == 0
    if source_ancestor:
        return {"path": str(target), "branch": head["branch"], "source": source_name,
                "before": head["sha"], "after": head["sha"], "action": "none",
                "message": "目标分支已经包含在当前工作树中。"}
    if head_ancestor:
        action = "ff-merge"
        args = ["merge", "--ff-only", source_name]
    elif strategy == "auto":
        raise GitError("工作树与目标分支已经分叉。请明确选择 Rebase 或 Merge 同步，"
                       "FlowPilot 不会用 Reset 覆盖当前提交。")
    elif strategy == "rebase":
        action = "rebase"
        args = ["rebase", source_name]
    else:
        action = "merge"
        args = ["merge", "--no-edit", source_name]
    result = _run(target, args, check=False, timeout=180)
    if result.returncode:
        detail = _failure_text(result)
        kind, label = _operation_kind(target)
        if kind:
            raise GitError(f"{label} 未完成，请先解决冲突。位置：{target}。Git：{detail}")
        raise GitError(f"同步失败：{detail}")
    after = _head(target)
    return {"path": str(target), "branch": after["branch"], "source": source_name,
            "before": head["sha"], "after": after["sha"], "action": action,
            "message": {"ff-merge": "已快进到目标分支最新提交。",
                        "rebase": "已把当前工作树 Rebase 到目标分支。",
                        "merge": "已把目标分支合并到当前工作树。"}.get(action, "同步完成。")}


def _integration_plan(base, item):
    source_path, source_wt = _worktree_at(base, item.path)
    target_name, target_sha = _branch_tip(base, item.target)
    source_head = _head(source_path)
    source_branch = source_head["branch"] or ""
    source_sha = source_head["sha"]
    if source_branch == target_name:
        raise GitError("开发工作树当前就在目标分支中，不能集成到自身。")
    target_wt = _worktree_for(base, target_name)
    reasons = []
    if _run(base, ["merge-base", "--is-ancestor", source_sha, target_sha],
            check=False).returncode == 0:
        reasons.append("没有需要集成的独立提交")
    if not target_wt:
        reasons.append(f"目标分支 {target_name} 没有已检出的工作树")
    if source_wt.get("locked"):
        reasons.append("开发工作树已锁定")
    source_dirty = _status(base, str(source_path))
    if source_dirty is None:
        reasons.append("开发工作树不可用")
    elif source_dirty:
        reasons.append(f"开发工作树有 {source_dirty} 个未提交改动")
    source_operation = _operation_blocker(source_path)
    if source_operation:
        reasons.append(f"开发工作树正在进行 {source_operation}")
    if target_wt:
        if target_wt.get("locked"):
            reasons.append("目标工作树已锁定")
        target_dirty = _status(base, target_wt["path"])
        if target_dirty is None:
            reasons.append("目标工作树不可用")
        elif target_dirty:
            reasons.append(f"目标工作树有 {target_dirty} 个未提交改动")
        target_operation = _operation_blocker(Path(target_wt["path"]))
        if target_operation:
            reasons.append(f"目标工作树正在进行 {target_operation}")
    shared = _remote_pointers(base, source_branch)
    ahead = behind = 0
    counts = _text(_run(base, ["rev-list", "--left-right", "--count",
                                f"{target_sha}...{source_sha}"], check=False)).split()
    if len(counts) == 2 and all(value.isdigit() for value in counts):
        behind, ahead = map(int, counts)
    preview_commits = []
    log = _text(_run(base, [
        "log", "--reverse", "--max-count=20",
        "--pretty=format:%h%x1f%s", f"{target_sha}..{source_sha}",
    ], check=False))
    for line in log.splitlines():
        short, _, subject = line.partition("\x1f")
        if short:
            preview_commits.append({"short": short, "subject": subject.strip()})
    command = (f"git -C \"{source_path}\" rebase {target_name} && "
               f"git -C \"{target_wt['path'] if target_wt else ''}\" merge --ff-only "
               f"{source_branch or source_sha[:7]}")
    return {
        "path": str(source_path),
        "label": source_wt.get("label", ""),
        "source": source_branch or source_sha[:7],
        "source_branch": source_branch,
        "source_sha": source_sha,
        "detached": bool(source_head["detached"]),
        "target": target_name,
        "target_sha": target_sha,
        "target_short": target_sha[:7],
        "target_path": target_wt["path"] if target_wt else "",
        "ahead": ahead,
        "behind": behind,
        "preview_commits": preview_commits,
        "dirty": source_dirty or 0,
        "shared": shared,
        "command": command,
        "ready": not reasons,
        "reason": "；".join(reasons),
    }


def integrate_worktree(conn, repo=None, path="", target="", allow_shared=False):
    base = _repo(repo)
    item = WorktreeIntegrationItem(path=path, target=target)
    plan = _integration_plan(base, item)
    if not plan["ready"]:
        raise GitError("集成尚未就绪：" + plan["reason"])
    if plan["shared"] and not allow_shared:
        raise GitError("源分支已有远端引用，Rebase 会重写共享历史。"
                       "确认只影响自己的分支后再执行。")
    source = Path(plan["path"])
    target_name = plan["target"]
    before_source = plan["source_sha"]
    anchor = ""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    if plan["detached"]:
        anchor = (f"refs/flowpilot/worktrees/{_safe_slug(plan['label'])}/"
                  f"{before_source[:7]}-{stamp}")
        _run(source, ["update-ref", anchor, before_source], check=False)
    rebased = _run(source, ["rebase", target_name], check=False, timeout=180)
    if rebased.returncode:
        kind, label = _operation_kind(source)
        detail = _failure_text(rebased)
        if kind:
            raise GitError(f"{label} 未完成，冲突已暂停。位置：{source}。Git：{detail}")
        raise GitError(f"Rebase 失败：{detail}")
    source_after = _head(source)
    source_ref = plan["source_branch"] or source_after["sha"]
    if anchor:
        _run(source, ["update-ref", anchor, source_after["sha"]], check=False)
    target_path, target_wt = _worktree_at(base, plan["target_path"])
    count = _status(base, str(target_path))
    if count:
        raise GitError(f"Rebase 已完成，但目标工作树出现 {count} 个未提交改动，"
                       "快进合并尚未执行。")
    target_before = _head(target_path)
    merged = _run(target_path, ["merge", "--ff-only", source_ref],
                  check=False, timeout=120)
    if merged.returncode:
        raise GitError("Rebase 已完成，但目标分支无法快进合并；FlowPilot 不会自动退化为普通 "
                       f"Merge。请检查目标分支是否已前进。Git：{_failure_text(merged)}")
    target_after = _head(target_path)
    result = {
        "action": "worktree-integrate",
        "source": source_ref,
        "source_branch": plan["source_branch"],
        "detached": plan["detached"],
        "path": str(source),
        "target": target_name,
        "target_path": str(target_path),
        "source_before": before_source,
        "source_after": source_after["sha"],
        "target_before": target_before["sha"],
        "target_after": target_after["sha"],
        "anchor": anchor,
        "message": f"{plan['source']} 已 Rebase 并快进合并到 {target_name}",
    }
    _record(conn, _repo_key(base), "worktree-integrate", "success",
            plan["source"], target_name, target_before["sha"], target_after["sha"],
            "", result["message"])
    return result


def integrate_worktrees(conn, repo=None, items=None, dry_run=False, stop_on_error=True,
                        confirm_shared=False):
    base = _repo(repo)
    items = list(items or [])
    if not items:
        raise GitError("请至少选择一个工作树。")
    if len(items) > MAX_INTEGRATIONS:
        raise GitError(f"一次最多集成 {MAX_INTEGRATIONS} 个工作树。")
    lock = _repo_lock(_repo_key(base))
    with lock:
        plans, ready = [], True
        for index, item in enumerate(items, 1):
            try:
                plan = _integration_plan(base, item)
                plan["index"] = index
            except GitError as error:
                plan = {"index": index, "path": item.path, "label": "", "source": "",
                        "source_branch": "", "source_sha": "", "detached": False,
                        "target": item.target, "target_sha": "", "target_path": "",
                        "dirty": 0, "shared": [], "command": "", "ready": False,
                        "reason": str(error)}
            ready = ready and plan["ready"]
            plans.append(plan)
        if dry_run:
            return {"dry_run": True, "ok": ready, "steps": plans,
                    "shared_warning": any(plan.get("shared") for plan in plans),
                    "reason": next((plan["reason"] for plan in plans if not plan["ready"]), "")}
        if not ready:
            raise GitError("集成队列尚未就绪：" + "；".join(
                f"第 {plan['index']} 项：{plan['reason']}"
                for plan in plans if not plan["ready"]
            )[:800])
        executed, stopped_at = [], 0
        for plan, item in zip(plans, items):
            item_result = dict(plan)
            item_result["status"] = "running"
            try:
                result = integrate_worktree(conn, repo=str(base), path=item.path,
                                            target=item.target, allow_shared=confirm_shared)
                item_result.update({
                    "status": "success",
                    "source_before": result["source_before"],
                    "source_after": result["source_after"],
                    "target_before": result["target_before"],
                    "target_after": result["target_after"],
                    "anchor": result["anchor"],
                    "message": result["message"],
                })
            except Exception as error:
                try:
                    state = operation_state(repo=str(base), path=item.path)
                except GitError:
                    state = {}
                item_result.update({
                    "status": "conflict" if state.get("in_progress") else "failed",
                    "message": str(error),
                    "operation": state.get("operation", ""),
                })
                _record(conn, _repo_key(base), "worktree-integrate", item_result["status"],
                        plan.get("source_branch") or plan.get("source"), item.target,
                        plan.get("source_sha", ""), "", "", str(error))
                stopped_at = plan["index"]
                if stop_on_error:
                    executed.append(item_result)
                    break
            executed.append(item_result)
        return {
            "dry_run": False,
            "ok": all(item["status"] == "success" for item in executed),
            "steps": executed,
            "stopped_at": stopped_at,
            "remaining": max(0, len(plans) - len(executed)),
            "target": items[-1].target if items else "",
        }


def finish_worktree_integration(conn, repo=None, path="", target=""):
    """Finish a paused integration after its rebase conflict was resolved.

    At this point the source worktree has already been rebased onto the latest
    target. Re-running the whole integration would reject the source as having
    no independent commits, so this endpoint performs only the fast-forward.
    """
    base = _repo(repo)
    source_path, source_wt = _worktree_at(base, path)
    target_name, _ = _branch_tip(base, target)
    lock = _repo_lock(_repo_key(base))
    with lock:
        kind, label = _operation_kind(source_path)
        if kind:
            raise GitError(f"开发工作树仍有未完成的 {label}，不能快进目标分支。")
        source_head = _head(source_path)
        source_ref = source_head["branch"] or source_head["sha"]
        if source_head["branch"] == target_name:
            raise GitError("开发工作树当前就在目标分支中，不能集成到自身。")
        source_dirty = _status(base, str(source_path))
        if source_dirty is None:
            raise GitError("开发工作树不可用。")
        if source_dirty:
            raise GitError(f"开发工作树有 {source_dirty} 个未提交改动，"
                           "请先提交或处理后再完成集成。")
        target_wt = _worktree_for(base, target_name)
        if not target_wt:
            raise GitError(f"目标分支 {target_name} 没有已检出的工作树。")
        target_path, _ = _worktree_at(base, target_wt["path"])
        target_dirty = _status(base, str(target_path))
        if target_dirty is None:
            raise GitError("目标工作树不可用。")
        if target_dirty:
            raise GitError(f"目标工作树有 {target_dirty} 个未提交改动，"
                           "快进合并尚未执行。")
        target_before = _head(target_path)
        merged = _run(target_path, ["merge", "--ff-only", source_ref],
                      check=False, timeout=120)
        if merged.returncode:
            raise GitError("目标分支无法快进合并；FlowPilot 不会自动退化为普通 Merge。"
                           f"请检查目标分支是否已前进。Git：{_failure_text(merged)}")
        target_after = _head(target_path)
        result = {
            "action": "worktree-integrate-finish",
            "source": source_head["branch"] or source_head["sha"][:7],
            "source_branch": source_head["branch"],
            "detached": source_head["detached"],
            "path": str(source_path),
            "target": target_name,
            "target_path": str(target_path),
            "source_before": source_wt.get("head", ""),
            "source_after": source_head["sha"],
            "target_before": target_before["sha"],
            "target_after": target_after["sha"],
            "message": f"{source_head['branch'] or source_head['short']} 已快进合并到 "
                       f"{target_name}",
        }
        _record(conn, _repo_key(base), "worktree-integrate-finish", "success",
                result["source"], target_name, target_before["sha"], target_after["sha"],
                "", result["message"])
        return result


def _commit_selection(entries, files):
    if not isinstance(files, (list, tuple)):
        raise GitError("提交文件列表不合法。")
    if not files:
        raise GitError("请至少选择一个要提交的文件。")
    if len(files) > MAX_COMMIT_FILES:
        raise GitError(f"一次最多提交 {MAX_COMMIT_FILES} 个文件。")
    by_path = {item["path"]: item for item in entries}
    selected, pathspecs, seen = [], [], set()
    for raw in files:
        value = raw if isinstance(raw, str) else ""
        if (not value or len(value) > 4096 or "\x00" in value
                or value.startswith(("/", "\\"))
                or any(part in {".", ".."} for part in re.split(r"[/\\]", value))):
            raise GitError("提交文件路径不合法。")
        entry = by_path.get(value)
        if entry is None:
            raise GitError(f"文件不在当前改动列表中：{value[:120]}")
        if entry.get("conflict"):
            raise GitError(f"文件仍有未解决冲突：{entry['path']}")
        if entry["path"] not in seen:
            selected.append(entry)
            pathspecs.append(entry["path"])
            seen.add(entry["path"])
        if entry.get("code") == "R" and entry.get("old_path"):
            if entry["old_path"] not in seen:
                pathspecs.append(entry["old_path"])
                seen.add(entry["old_path"])
    return selected, pathspecs


def commit_changes(repo=None, path="", message="", all=False, files=None):
    base = _repo(repo)
    target, worktree = _worktree_at(base, path)
    if worktree.get("locked"):
        raise GitError("工作树已锁定，不能提交。")
    blocker = _operation_blocker(target)
    if blocker:
        raise GitError(f"工作树正处在未完成的 {blocker} 状态，请先继续或回退该操作。")
    text = str(message or "").strip()
    if not text:
        raise GitError("请输入提交说明。")
    committed_files = []
    if files is not None:
        if all:
            raise GitError("不能同时按文件选择和全部提交。")
        entries = _status_entries(target)
        selected, pathspecs = _commit_selection(entries, files)
        untracked = [item["path"] for item in selected if item.get("untracked")]
        if untracked:
            added = _run(target, ["add", "--", *untracked], check=False)
            if added.returncode:
                raise GitError(f"暂存所选新文件失败：{_failure_text(added)}")
        result = _run(target, ["commit", "--only", "-m", text, "--", *pathspecs],
                      check=False, timeout=120)
        committed_files = [item["path"] for item in selected]
    else:
        if all:
            added = _run(target, ["add", "-A"], check=False)
            if added.returncode:
                raise GitError(f"暂存改动失败：{_failure_text(added)}")
        staged = _run(target, ["diff", "--cached", "--quiet"], check=False)
        if staged.returncode == 0:
            raise GitError("没有已暂存的改动。可勾选“暂存全部改动”后重试。")
        result = _run(target, ["commit", "-m", text], check=False, timeout=120)
    if result.returncode:
        raise GitError(f"提交失败：{_failure_text(result)}")
    head = _head(target)
    subject = _text(_run(target, ["log", "-1", "--format=%s", head["sha"]],
                        check=False)).strip()
    return {"path": str(target), "branch": head["branch"], "sha": head["sha"],
            "short": head["short"], "subject": subject,
            "message": _failure_text(result), "count": len(committed_files),
            "files": committed_files, "remaining": len(_status_entries(target))}


def _gitignore_file(target):
    ignore = target / ".gitignore"
    if ignore.is_symlink():
        raise GitError("根目录 .gitignore 是符号链接，无法在 FlowPilot 中安全编辑。")
    if ignore.exists() and not ignore.is_file():
        raise GitError("根目录 .gitignore 不是普通文件。")
    return ignore


def read_gitignore(repo=None, path=""):
    base = _repo(repo)
    target, _ = _worktree_at(base, path)
    ignore = _gitignore_file(target)
    exists = ignore.exists()
    data = b""
    if exists:
        try:
            with ignore.open("rb") as handle:
                data = handle.read(MAX_GITIGNORE + 1)
        except OSError as error:
            raise GitError(f"读取 .gitignore 失败：{error}") from error
        if len(data) > MAX_GITIGNORE:
            raise GitError(
                f".gitignore 超过 {MAX_GITIGNORE // 1000} KB，不能在 FlowPilot 中编辑。"
            )
        if b"\x00" in data:
            raise GitError(".gitignore 包含二进制内容，不能作为文本编辑。")
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError as error:
            raise GitError(".gitignore 不是 UTF-8 文本，无法安全编辑。") from error
    else:
        content = ""
    head = _head(target)
    return {"path": str(target), "file": ".gitignore", "exists": exists,
            "content": content, "branch": head["branch"], "size": len(data)}


def save_gitignore(repo=None, path="", content=""):
    base = _repo(repo)
    target, worktree = _worktree_at(base, path)
    if worktree.get("locked"):
        raise GitError("工作树已锁定，不能编辑 .gitignore。")
    blocker = _operation_blocker(target)
    if blocker:
        raise GitError(
            f"工作树正处在未完成的 {blocker} 状态，请先继续或回退该操作。"
        )
    text = str(content or "")
    if "\x00" in text:
        raise GitError(".gitignore 不能包含空字符。")
    ignore = _gitignore_file(target)
    existed = ignore.exists()
    try:
        if existed and ignore.stat().st_size > MAX_GITIGNORE:
            raise GitError(
                f".gitignore 超过 {MAX_GITIGNORE // 1000} KB，不能在 FlowPilot 中编辑。"
            )
        before = ignore.read_bytes() if existed else b""
    except OSError as error:
        raise GitError(f"读取 .gitignore 失败：{error}") from error
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    newline = "\r\n" if b"\r\n" in before else "\n"
    stored = text.replace("\n", newline) if newline != "\n" else text
    encoded = stored.encode("utf-8")
    if len(encoded) > MAX_GITIGNORE:
        raise GitError(f".gitignore 超过 {MAX_GITIGNORE // 1000} KB，请精简后再保存。")
    temporary = target / f".gitignore.flowpilot-{uuid4().hex}.tmp"
    try:
        with temporary.open("w", encoding="utf-8", newline="") as handle:
            handle.write(stored)
        os.replace(temporary, ignore)
    except OSError as error:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise GitError(f"保存 .gitignore 失败：{error}") from error
    head = _head(target)
    return {"path": str(target), "file": ".gitignore", "exists": True,
            "content": text, "branch": head["branch"], "size": len(encoded),
            "changed": not existed or before != encoded}


def _literal_ignore_pattern(name):
    if "\r" in name or "\n" in name:
        raise GitError("文件名包含换行，无法通过选择器加入 .gitignore。")
    escaped = "".join(("\\" + char) if char in "\\*?[] " else char for char in name)
    return "/" + escaped


def ignore_files(repo=None, path="", files=None):
    base = _repo(repo)
    target, worktree = _worktree_at(base, path)
    if worktree.get("locked"):
        raise GitError("工作树已锁定，不能编辑 .gitignore。")
    blocker = _operation_blocker(target)
    if blocker:
        raise GitError(
            f"工作树正处在未完成的 {blocker} 状态，请先继续或回退该操作。"
        )
    untracked = {
        entry["path"] for entry in _status_entries(target)
        if entry.get("untracked") and not entry.get("conflict")
    }
    selected = []
    seen = set()
    for value in files or []:
        name = str(value or "")
        if name not in untracked:
            raise GitError(f"文件不在当前可忽略列表中：{name[:120]}")
        if name not in seen:
            selected.append(name)
            seen.add(name)
    if not selected:
        raise GitError("请至少选择一个要忽略的文件。")
    patterns = [_literal_ignore_pattern(name) for name in selected]
    current = read_gitignore(repo=str(base), path=str(target))
    existing = set(current["content"].splitlines())
    added = [pattern for pattern in patterns if pattern not in existing]
    if not added:
        return {**current, "files": selected, "patterns": patterns, "added": []}
    content = current["content"]
    separator = "\n" if content and not content.endswith(("\n", "\r")) else ""
    combined = content + separator + "\n".join(added) + "\n"
    saved = save_gitignore(
        repo=str(base), path=str(target), content=combined,
    )
    return {**saved, "files": selected, "patterns": patterns, "added": added}


def checkout_branch(repo=None, branch="", path="", carry_changes=False):
    base = _repo(repo)
    name, _ = _branch_tip(base, branch)
    target, worktree = _worktree_at(base, path)
    if worktree.get("locked"):
        raise GitError("工作树已锁定，不能切换分支。")
    blocker = _operation_blocker(target)
    if blocker:
        raise GitError(f"工作树正处在未完成的 {blocker} 状态，请先继续或回退该操作。")
    current_head = _head(target)
    if current_head["branch"] == name:
        return {"path": str(target), "branch": name, "message": "已经在这个分支上。"}
    other = _worktree_for(base, name)
    if other and os.path.normcase(str(Path(other["path"]).resolve())) != os.path.normcase(str(target)):
        raise GitError(f"分支 {name} 已经在 {other['label']} 中检出。")
    count = _status(base, str(target))
    stash_sha = ""
    if count:
        if not carry_changes:
            raise GitError(
                f"工作树有 {count} 个未提交改动，请先提交，或使用“携带改动切换”。"
            )
        message = (
            f"FlowPilot 切换携带改动：{current_head['branch'] or '分离 HEAD'} → {name}"
        )
        stashed = _run(
            target,
            ["stash", "push", "--include-untracked", "-m", message],
            check=False,
            timeout=120,
        )
        if stashed.returncode:
            raise GitError(f"收起未提交改动失败：{_failure_text(stashed)}")
        stash_sha = _text(
            _run(target, ["rev-parse", "--verify", "refs/stash"], check=False)
        ).strip()
        if not stash_sha:
            raise GitError("没有成功收起未提交改动，已停止切换。")
    result = _run(target, ["switch", name], check=False, timeout=120)
    if result.returncode:
        hint = ""
        if stash_sha:
            restored = _run(target, ["stash", "pop", "stash@{0}"], check=False, timeout=120)
            hint = (
                " 未提交改动已恢复到原工作树。"
                if restored.returncode == 0
                else " 未提交改动仍保存在 stash@{0}。"
            )
        raise GitError(f"Checkout 失败：{_failure_text(result)}{hint}")
    head = _head(target)
    carried = False
    restore_conflict = False
    if stash_sha:
        restored = _run(target, ["stash", "pop", "stash@{0}"], check=False, timeout=120)
        carried = restored.returncode == 0
        restore_conflict = not carried
    message = _failure_text(result)
    if restore_conflict:
        message = "分支已切换，但未提交改动恢复时发生冲突；改动仍保存在 stash@{0}。"
    return {
        "path": str(target),
        "branch": name,
        "sha": head["sha"],
        "short": head["short"],
        "message": message,
        "carried_changes": carried,
        "restore_conflict": restore_conflict,
        "stash_ref": "stash@{0}" if restore_conflict else "",
    }


def fetch_remote(repo=None, remote="origin", prune=True, expected_main_sha=""):
    base = _repo(repo)
    with _repo_lock(_repo_key(base)):
        remote_name = _remote_name(base, remote)
        if expected_main_sha:
            tracking_ref = f"refs/remotes/{remote_name}/main"
            current = _run(base, ["rev-parse", "--verify", tracking_ref], check=False)
            if _text(current).strip() == expected_main_sha:
                return {"remote": remote_name, "prune": False, "message": "远端跟踪引用已更新。"}
            args = ["fetch", "--no-prune", "--no-tags", "--no-write-fetch-head",
                    "--refmap=", remote_name, f"+refs/heads/main:{tracking_ref}"]
            prune = False
        else:
            args = ["fetch"] + (["--prune"] if prune else []) + [remote_name]
        result = _run(base, args, check=False, timeout=180)
        if result.returncode:
            raise GitError(f"Fetch 失败：{_failure_text(result)}")
        return {"remote": remote_name, "prune": prune, "message": _failure_text(result)}


def push_branch(repo=None, branch="", remote="origin", set_upstream=True, force=False):
    base = _repo(repo)
    remote_name = _remote_name(base, remote)
    top = Path(_text(_run(base, ["rev-parse", "--show-toplevel"])).strip())
    name = (branch or _head(top)["branch"] or "").strip()
    if not name:
        raise GitError("当前处于分离 HEAD，请指定要推送的分支。")
    _branch_tip(base, name)
    args = ["push"]
    if set_upstream:
        args.append("--set-upstream")
    if force:
        args.append("--force-with-lease")
    args.extend([remote_name, name])
    result = _run(top, args, check=False, timeout=180)
    if result.returncode:
        raise GitError(f"Push 失败：{_failure_text(result)}")
    return {"remote": remote_name, "branch": name, "force": force,
            "message": _failure_text(result)}


def _branch_relation(base, local_sha, remote_sha):
    if not remote_sha:
        count = _text(_run(base, ["rev-list", "--count", local_sha], check=False)).strip()
        return int(count) if count.isdigit() else 0, 0
    counts = _text(_run(
        base, ["rev-list", "--left-right", "--count", f"{local_sha}...{remote_sha}"],
        check=False,
    )).split()
    if len(counts) == 2 and all(value.isdigit() for value in counts):
        return int(counts[0]), int(counts[1])
    return 0, 0


def _is_ancestor(base, earlier, later):
    return _run(
        base, ["merge-base", "--is-ancestor", earlier, later], check=False,
    ).returncode == 0


def sync_branch(repo=None, branch="", remote="origin", direction="both"):
    base = _repo(repo)
    with _repo_lock(_repo_key(base)):
        return _sync_branch_locked(
            base=base, branch=branch, remote=remote, direction=direction,
        )


def _sync_branch_locked(base, branch="", remote="origin", direction="both"):
    remote_name = _remote_name(base, remote)
    name = _branch_name(base, branch)
    if direction not in {"remote-to-local", "local-to-remote", "both"}:
        raise GitError("同步方式不合法。")
    local_before = _local_branch_tip(base, name)
    if not local_before and direction == "local-to-remote":
        raise GitError(f"本地没有分支 {name}，无法推送到远端。")
    upstream = _text(_run(
        base, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", f"{name}@{{upstream}}"],
        check=False,
    )).strip()
    remote_branch = name
    has_upstream = upstream.startswith(remote_name + "/")
    if has_upstream:
        remote_branch = upstream[len(remote_name) + 1:]
    if not remote_branch or _run(
        base, ["check-ref-format", "--branch", remote_branch], check=False,
    ).returncode:
        raise GitError("远端分支名不合法。")

    fetched = _run(base, ["fetch", "--prune", remote_name], check=False, timeout=180)
    if fetched.returncode:
        raise GitError(f"Fetch 失败：{_failure_text(fetched)}")

    remote_ref = f"refs/remotes/{remote_name}/{remote_branch}"
    remote_result = _run(
        base, ["rev-parse", "--verify", f"{remote_ref}^{{commit}}"], check=False,
    )
    remote_before = (_text(remote_result).strip()
                     if remote_result.returncode == 0 else "")
    local_current = _local_branch_tip(base, name)
    steps = [{"action": "fetch", "status": "success",
              "message": f"已更新 {remote_name} 的远端引用。"}]
    local_after = local_current
    remote_after = remote_before

    if direction in {"remote-to-local", "both"}:
        if not remote_before:
            if direction == "remote-to-local":
                raise GitError(
                    f"远端 {remote_name} 没有分支 {remote_branch}，无法同步到本地。",
                )
            if not local_current:
                raise GitError(
                    f"本地与远端 {remote_name} 都没有分支 {remote_branch}，无法同步。",
                )
            steps.append({"action": "fast-forward", "status": "skipped",
                          "message": "远端尚无同名分支，将直接推送本地分支。"})
        elif not local_current:
            created = _run(
                base, ["branch", "--track", name, remote_ref],
                check=False,
            )
            if created.returncode:
                raise GitError(f"创建本地分支失败：{_failure_text(created)}")
            local_after = remote_before
            steps.append({
                "action": "create", "status": "success",
                "message": f"已从 {remote_name}/{remote_branch} 创建本地分支 "
                           f"{name}（{remote_before[:7]}）。",
            })
        elif remote_before == local_current:
            steps.append({"action": "fast-forward", "status": "none",
                          "message": "本地与远端已经一致。"})
        elif _is_ancestor(base, remote_before, local_current):
            steps.append({"action": "fast-forward", "status": "none",
                          "message": "本地领先远端，无需从远端快进。"})
        elif not _is_ancestor(base, local_current, remote_before):
            raise GitError(
                "本地与远端分支已经分叉，未执行合并、变基或强推。"
                "可先使用 Merge、Rebase 或 Agent 冲突处理统一历史后再同步。",
            )
        else:
            target = _worktree_for(base, name)
            if target:
                if target.get("locked"):
                    raise GitError("工作树已锁定，不能从远端同步这个分支。")
                target_path = Path(target["path"])
                dirty = _status(base, str(target_path))
                if dirty is None:
                    raise GitError("工作树不可用，不能从远端同步这个分支。")
                if dirty:
                    raise GitError(
                        f"工作树有 {dirty} 个未提交改动，请先提交或暂存后再同步。",
                    )
                blocker = _operation_blocker(target_path)
                if blocker:
                    raise GitError(
                        f"工作树正处在未完成的 {blocker} 状态，请先继续或回退。",
                    )
                merged = _run(
                    target_path, ["merge", "--ff-only", "--no-overwrite-ignore", remote_ref],
                    check=False, timeout=120,
                )
                if merged.returncode:
                    raise GitError(f"快进失败：{_failure_text(merged)}")
                local_after = _head(target_path)["sha"]
                location = str(target_path)
            else:
                updated = _run(
                    base, ["update-ref", f"refs/heads/{name}", remote_before, local_current],
                    check=False,
                )
                if updated.returncode:
                    raise GitError(f"更新本地分支失败：{_failure_text(updated)}")
                local_after = remote_before
                location = "本地引用"
            steps.append({
                "action": "fast-forward", "status": "success",
                "message": f"{location} 已快进到 {local_after[:7]}。",
            })

    if direction in {"local-to-remote", "both"}:
        _, current_local = _branch_tip(base, name)
        if not remote_after:
            remote_state = "missing"
        elif current_local == remote_after:
            remote_state = "equal"
        elif _is_ancestor(base, remote_after, current_local):
            remote_state = "ahead"
        elif _is_ancestor(base, current_local, remote_after):
            remote_state = "behind"
        else:
            remote_state = "diverged"
        if remote_state == "equal":
            steps.append({"action": "push", "status": "none",
                          "message": "远端已经是最新状态。"})
        elif remote_state == "behind":
            raise GitError(
                f"远端 {remote_name}/{remote_branch} 有本地尚未包含的新提交，"
                "未执行推送。请选择自动同步或先拉取远端更新。",
            )
        elif remote_state == "diverged":
            raise GitError(
                "本地与远端分支已经分叉，未执行强制推送。"
                "可先使用 Merge、Rebase 或 Agent 冲突处理统一历史后再同步。",
            )
        else:
            args = ["push"]
            if remote_state == "missing" or not has_upstream:
                args.append("--set-upstream")
            args.extend([
                remote_name, f"refs/heads/{name}:refs/heads/{remote_branch}",
            ])
            pushed = _run(base, args, check=False, timeout=180)
            if pushed.returncode:
                raise GitError(f"Push 失败：{_failure_text(pushed)}")
            remote_after = current_local
            local_after = current_local
            steps.append({
                "action": "push", "status": "success",
                "message": f"已推送 {name} → {remote_name}/{remote_branch}。",
            })

    ahead, behind = _branch_relation(base, local_after, remote_after)
    messages = [step["message"] for step in steps if step["action"] != "fetch"]
    message = next((item for item in reversed(messages)
                    if "创建本地分支" in item or "已快进" in item or "已推送" in item),
                   messages[-1] if messages else "同步完成。")
    return {
        "branch": name,
        "remote": remote_name,
        "remote_branch": remote_branch,
        "direction": direction,
        "before": local_before,
        "after": local_after,
        "remote_before": remote_before,
        "remote_after": remote_after,
        "ahead": ahead,
        "behind": behind,
        "steps": steps,
        "message": message,
    }


def sync_fork(repo=None, branch="", fork_remote="origin", upstream_remote="upstream"):
    base = _repo(repo)
    with _repo_lock(_repo_key(base)):
        return _sync_fork_locked(
            base=base, branch=branch,
            fork_remote=fork_remote, upstream_remote=upstream_remote,
        )


def sync_fork_main(repo=None, fork_remote="origin", upstream_remote="upstream"):
    base = _repo(repo)
    with _repo_lock(_repo_key(base)):
        return _sync_fork_main_locked(
            base=base, fork_remote=fork_remote, upstream_remote=upstream_remote,
        )


def _sync_fork_main_locked(base, fork_remote="origin", upstream_remote="upstream"):
    fork_name = _remote_name(base, fork_remote)
    upstream_name = _remote_name(base, upstream_remote)
    if fork_name == upstream_name:
        raise GitError("Fork 远端与上游远端不能相同。")
    name = "main"

    fetched_upstream = _run(
        base, ["fetch", "--prune", upstream_name], check=False, timeout=180,
    )
    if fetched_upstream.returncode:
        raise GitError(f"Fetch 上游失败：{_failure_text(fetched_upstream)}")
    fetched_fork = _run(
        base, ["fetch", "--prune", fork_name], check=False, timeout=180,
    )
    if fetched_fork.returncode:
        raise GitError(f"Fetch Fork 失败：{_failure_text(fetched_fork)}")

    upstream_ref = f"refs/remotes/{upstream_name}/{name}"
    fork_ref = f"refs/remotes/{fork_name}/{name}"
    upstream_sha = _text(_run(
        base, ["rev-parse", "--verify", f"{upstream_ref}^{{commit}}"], check=False,
    )).strip()
    if not upstream_sha:
        raise GitError(f"上游远端 {upstream_name} 没有分支 {name}。")
    fork_before = _text(_run(
        base, ["rev-parse", "--verify", f"{fork_ref}^{{commit}}"], check=False,
    )).strip()
    local_ref = f"refs/heads/{name}"
    local_before = _local_branch_tip(base, name)

    if fork_before and fork_before != upstream_sha:
        if not _is_ancestor(base, fork_before, upstream_sha):
            ahead, behind = _branch_relation(base, fork_before, upstream_sha)
            if ahead and behind:
                raise GitError(
                    f"个人 Fork {fork_name}/{name} 与 {upstream_name}/{name} 已分叉，"
                    f"不能一键同步；未改动本地 {name}。"
                )
            if ahead:
                raise GitError(
                    f"个人 Fork {fork_name}/{name} 领先 {upstream_name}/{name} "
                    f"{ahead} 个提交；请通过 Pull Request 提交，未改动本地 {name}。"
                )

    if local_before and local_before != upstream_sha:
        if not _is_ancestor(base, local_before, upstream_sha):
            ahead, behind = _branch_relation(base, local_before, upstream_sha)
            if ahead and behind:
                raise GitError(
                    f"本地 {name} 与 {upstream_name}/{name} 已分叉，"
                    f"不能快进同步；未改动 {fork_name}/{name} 或本地 {name}。"
                )
            raise GitError(
                f"本地 {name} 领先 {upstream_name}/{name} {ahead} 个提交；"
                f"未改动 {fork_name}/{name} 或本地 {name}。"
            )
        checked_out = _worktree_for(base, name)
        if checked_out:
            _require_clean_worktree(
                base, checked_out["path"], f"本地 {name} ",
            )

    steps = [{
        "action": "fetch", "status": "success",
        "message": f"已更新 {upstream_name} 与 {fork_name} 的远端引用。",
    }]
    fork_after = fork_before
    local_after = local_before

    if fork_before != upstream_sha:
        action_label = "创建并快进" if not fork_before else "快进"
        pushed = _run(
            base,
            ["push", fork_name, f"{upstream_ref}:refs/heads/{name}"],
            check=False, timeout=180,
        )
        if pushed.returncode:
            raise GitError(f"推送个人 Fork 失败：{_failure_text(pushed)}")
        fork_after = upstream_sha
        steps.append({
            "action": "push", "status": "success",
            "message": (
                f"已{action_label} {fork_name}/{name} 到 {upstream_sha[:7]}"
                f"（来源：{upstream_name}/{name}）。"
            ),
        })

    if local_before != upstream_sha:
        if not local_before:
            updated = _run(
                base, ["update-ref", local_ref, upstream_sha],
                check=False, timeout=60,
            )
            local_message = f"已创建本地 {name} 到 {upstream_sha[:7]}。"
        else:
            checked_out = _worktree_for(base, name)
            if checked_out:
                target, _ = _require_clean_worktree(
                    base, checked_out["path"], f"本地 {name} ",
                )
                updated = _run(
                    target, ["merge", "--ff-only", upstream_sha],
                    check=False, timeout=120,
                )
            else:
                updated = _run(
                    base, ["update-ref", local_ref, upstream_sha, local_before],
                    check=False, timeout=60,
                )
            local_message = f"已快进本地 {name} 到 {upstream_sha[:7]}。"
        if updated.returncode:
            pushed_note = f"{fork_name}/{name} 已更新，但" if fork_after != fork_before else ""
            raise GitError(
                f"{pushed_note}更新本地 {name} 失败：{_failure_text(updated)}"
            )
        local_after = upstream_sha
        steps.append({
            "action": "local", "status": "success", "message": local_message,
        })

    if fork_after == fork_before and local_after == local_before:
        steps.append({
            "action": "sync", "status": "none",
            "message": f"{upstream_name}/{name}、{fork_name}/{name} 与本地 {name} 已经一致。",
        })
        state = "up_to_date"
        message = f"{upstream_name}/{name}、{fork_name}/{name} 与本地 {name} 已经一致。"
    else:
        state = "synced"
        message = (
            f"已将 {upstream_name}/{name} 同步到 {fork_name}/{name} 与本地 {name}"
            f" · {upstream_sha[:7]}。"
        )

    return {
        "branch": name,
        "fork_remote": fork_name,
        "upstream_remote": upstream_name,
        "upstream": upstream_sha,
        "fork_before": fork_before,
        "fork_after": fork_after,
        "local_before": local_before,
        "local_after": local_after,
        "state": state,
        "steps": steps,
        "message": message,
    }


def _remote_heads(base, remote, timeout=60):
    result = _run(base, ["ls-remote", "--heads", remote], check=False, timeout=timeout)
    if result.returncode:
        raise GitError(f"读取远端 {remote} 分支失败：{_failure_text(result)}")
    branches = set()
    for line in _text(result).splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        ref = parts[1].strip()
        if ref.startswith("refs/heads/"):
            branches.add(ref[len("refs/heads/"):])
    return sorted(branches, key=str.casefold)


def remote_branches(repo=None, remote="origin"):
    base = _repo(repo)
    remote_name = _remote_name(base, remote)
    return {
        "remote": remote_name,
        "branches": _remote_heads(base, remote_name),
    }


def fork_branches(repo=None, fork_remote="origin", upstream_remote="upstream"):
    base = _repo(repo)
    fork_name = _remote_name(base, fork_remote)
    upstream_name = _remote_name(base, upstream_remote)
    if fork_name == upstream_name:
        raise GitError("Fork 远端与上游远端不能相同。")
    errors = {}
    upstream_branches = []
    fork_heads = []
    try:
        upstream_branches = _remote_heads(base, upstream_name)
    except GitError as error:
        errors["upstream"] = str(error)
    try:
        fork_heads = _remote_heads(base, fork_name)
    except GitError as error:
        errors["fork"] = str(error)
    if len(errors) == 2:
        raise GitError("无法读取上游和个人 Fork 的分支列表，请检查网络或远端配置。")
    branches = sorted(
        set(upstream_branches) | set(fork_heads), key=str.casefold,
    )
    return {
        "fork_remote": fork_name,
        "upstream_remote": upstream_name,
        "upstream_branches": upstream_branches,
        "fork_branches": fork_heads,
        "branches": branches,
        "errors": errors,
    }


def _sync_fork_locked(base, branch="", fork_remote="origin", upstream_remote="upstream"):
    fork_name = _remote_name(base, fork_remote)
    upstream_name = _remote_name(base, upstream_remote)
    if fork_name == upstream_name:
        raise GitError("Fork 远端与上游远端不能相同。")
    name = _branch_name(base, branch)

    fetched_upstream = _run(
        base, ["fetch", "--prune", upstream_name], check=False, timeout=180,
    )
    if fetched_upstream.returncode:
        raise GitError(f"Fetch 上游失败：{_failure_text(fetched_upstream)}")
    fetched_fork = _run(
        base, ["fetch", "--prune", fork_name], check=False, timeout=180,
    )
    if fetched_fork.returncode:
        raise GitError(f"Fetch Fork 失败：{_failure_text(fetched_fork)}")

    upstream_ref = f"refs/remotes/{upstream_name}/{name}"
    fork_ref = f"refs/remotes/{fork_name}/{name}"
    upstream_sha = _text(_run(
        base, ["rev-parse", "--verify", f"{upstream_ref}^{{commit}}"], check=False,
    )).strip()
    if not upstream_sha:
        raise GitError(f"上游远端 {upstream_name} 没有分支 {name}。")
    fork_before = _text(_run(
        base, ["rev-parse", "--verify", f"{fork_ref}^{{commit}}"], check=False,
    )).strip()
    steps = [{
        "action": "fetch", "status": "success",
        "message": f"已更新 {upstream_name} 与 {fork_name} 的远端引用（本地分支未改动）。",
    }]
    fork_after = fork_before

    if fork_before and fork_before == upstream_sha:
        state = "up_to_date"
        steps.append({
            "action": "sync", "status": "none",
            "message": f"个人 Fork 与上游分支 {name} 已经一致。",
        })
    elif fork_before and _is_ancestor(base, upstream_sha, fork_before):
        state = "ahead"
        ahead, _ = _branch_relation(base, fork_before, upstream_sha)
        steps.append({
            "action": "sync", "status": "skipped",
            "message": f"个人 Fork 领先上游 {ahead} 个提交；请通过 Pull Request 提交到上游。",
        })
    else:
        if fork_before and not _is_ancestor(base, fork_before, upstream_sha):
            raise GitError(
                "个人 Fork 与上游分支已经分叉，未执行合并或强推。"
                "可先使用 Merge、Rebase 或 Agent 冲突处理统一历史后再同步。",
            )
        action_label = "创建并快进" if not fork_before else "快进"
        pushed = _run(
            base,
            ["push", fork_name, f"{upstream_ref}:refs/heads/{name}"],
            check=False, timeout=180,
        )
        if pushed.returncode:
            raise GitError(f"推送个人 Fork 失败：{_failure_text(pushed)}")
        fork_after = upstream_sha
        state = "synced"
        steps.append({
            "action": "push", "status": "success",
            "message": (
                f"已{action_label} {fork_name}/{name} 到 {upstream_sha[:7]}"
                f"（来源：{upstream_name}/{name}）。"
            ),
        })

    ahead, behind = _branch_relation(base, fork_after, upstream_sha)
    if state == "synced":
        message = f"已将上游 {upstream_name}/{name} 同步到个人 Fork {fork_name}/{name} · {upstream_sha[:7]}。"
    elif state == "ahead":
        message = f"个人 Fork 领先上游 {ahead} 个提交，请创建 Pull Request 提交到上游。"
    else:
        message = f"{fork_name}/{name} 与 {upstream_name}/{name} 已经一致。"
    return {
        "branch": name,
        "fork_remote": fork_name,
        "upstream_remote": upstream_name,
        "before": fork_before,
        "after": fork_after,
        "upstream": upstream_sha,
        "state": state,
        "ahead": ahead,
        "behind": behind,
        "steps": steps,
        "message": message,
    }


def commit_operation(repo=None, action="cherry-pick", commit="", target=""):
    base = _repo(repo)
    sha = _commit_ref(base, commit)
    target_name, _ = _branch_tip(base, target)
    worktree = _prepare_worktree(base, target_name, "目标")
    parents = _text(_run(base, ["rev-list", "--parents", "-n", "1", sha])).split()
    if len(parents) > 2:
        label = "Cherry-pick" if action == "cherry-pick" else "Revert"
        raise GitError(f"暂不支持对合并提交执行 {label}，请先选择具体提交。")
    command = ["cherry-pick", sha] if action == "cherry-pick" else ["revert", "--no-edit", sha]
    result = _run(Path(worktree["path"]), command, check=False, timeout=120)
    if result.returncode:
        label = "Cherry-pick" if action == "cherry-pick" else "Revert"
        raise GitError(
            f"{label} 未完成，可能产生了冲突。请到 {worktree['path']} 解决后继续；"
            f" Git：{_failure_text(result)}"
        )
    output = "\n".join([
        result.stdout.decode("utf-8", "replace"),
        result.stderr.decode("utf-8", "replace"),
    ])
    return _operation_result(action, sha[:7], target_name, worktree["path"], output)


def set_worktree_lock(repo=None, path="", locked=True, reason=""):
    base = _repo(repo)
    target, worktree = _worktree_at(base, path)
    if not worktree:
        raise GitError("找不到这个工作树。")
    if worktree.get("label") == "主工作树":
        raise GitError("主工作树由当前流程使用，不能锁定。")
    args = ["worktree", "unlock" if not locked else "lock"]
    if locked and reason.strip():
        args.extend(["--reason", reason.strip()])
    args.append(str(target))
    result = _run(base, args, check=False, timeout=60)
    if result.returncode:
        raise GitError(_failure_text(result))
    return {"path": str(target), "branch": worktree.get("branch", ""),
            "locked": bool(locked), "reason": reason.strip()}


def _display_command(cwd, args):
    def quote(value):
        text = str(value)
        return f'"{text}"' if re.search(r"[\s&|<>]", text) else text
    return "git -C " + quote(cwd) + " " + " ".join(quote(arg) for arg in args)


def _batch_step_plan(base, step):
    kind = step.type
    if kind == "rebase":
        source, _ = _branch_tip(base, step.source)
        target, _ = _branch_tip(base, step.target)
        if source == target:
            raise GitError("不能把分支变基到它自己。")
        worktree = _prepare_worktree(base, source, "源")
        return {
            "type": kind, "source": source, "target": target,
            "branch": source, "path": worktree["path"],
            "command": _display_command(worktree["path"], ["rebase", target]),
            "before": _branch_tip(base, source)[1],
        }
    if kind == "merge":
        source, _ = _branch_tip(base, step.source)
        target, _ = _branch_tip(base, step.target)
        if source == target:
            raise GitError("不能把分支合并到它自己。")
        worktree = _prepare_worktree(base, target, "目标")
        args = ["merge", "--no-edit"] + (["--ff-only"] if step.ff_only else []) + [source]
        return {
            "type": kind, "source": source, "target": target,
            "branch": target, "path": worktree["path"],
            "command": _display_command(worktree["path"], args),
            "before": _branch_tip(base, target)[1],
        }
    if kind == "sync-worktree":
        target, worktree = _worktree_at(base, step.path)
        if not worktree:
            raise GitError("找不到这个工作树。")
        if worktree.get("locked"):
            raise GitError("工作树已锁定，不能同步。")
        if _status(base, str(target)):
            raise GitError("工作树有未提交改动，请先提交或暂存。")
        blocker = _operation_blocker(target)
        if blocker:
            raise GitError(f"工作树正处在未完成的 {blocker} 状态。")
        branch = worktree.get("branch") or _head(target)["branch"]
        if not branch:
            raise GitError("工作树处于分离 HEAD 状态，无法同步。")
        remote = _remote_name(base, step.remote)
        upstream = _text(_run(target, [
            "rev-parse", "--abbrev-ref", "--symbolic-full-name", f"{branch}@{{upstream}}",
        ], check=False)).strip()
        if not upstream:
            raise GitError(f"分支 {branch} 没有设置上游，无法同步。")
        return {
            "type": kind, "source": upstream, "target": branch,
            "branch": branch, "path": str(target),
            "command": _display_command(target, ["fetch", "--prune", remote])
            + " && " + _display_command(target, ["merge", "--ff-only", upstream]),
            "before": _head(target)["sha"],
        }
    if kind == "push":
        branch, tip = _branch_tip(base, step.branch or _head(base)["branch"])
        remote = _remote_name(base, step.remote)
        args = ["push"] + (["--force-with-lease"] if step.force else []) + [remote, branch]
        return {
            "type": kind, "source": branch, "target": remote,
            "branch": branch, "path": str(base),
            "command": _display_command(base, args), "before": tip,
        }
    raise GitError("不支持的批量操作类型。")


def batch_operations(conn, repo=None, steps=None, dry_run=False, stop_on_error=True):
    base = _repo(repo)
    steps = list(steps or [])
    if not steps:
        raise GitError("请先添加至少一个批量操作。")
    if len(steps) > 20:
        raise GitError("一次最多执行 20 个批量操作。")
    key = _repo_key(base)
    plans, blocked = [], []
    for index, step in enumerate(steps, 1):
        try:
            plan = _batch_step_plan(base, step)
            plan.update({"index": index, "ready": True, "reason": ""})
        except GitError as error:
            plan = {
                "index": index, "type": step.type, "source": step.source,
                "target": step.target, "branch": step.source,
                "path": step.path, "command": "", "before": "",
                "ready": False, "reason": str(error),
            }
            blocked.append(f"第 {index} 步：{error}")
        plans.append(plan)
    if dry_run:
        return {"dry_run": True, "ok": not blocked, "steps": plans,
                "reason": blocked[0] if blocked else ""}
    if blocked:
        raise GitError("批量操作尚未就绪：" + "；".join(blocked[:3]))
    executed = []
    stopped_at = 0
    for plan, step in zip(plans, steps):
        item = dict(plan)
        item["status"] = "running"
        try:
            if step.type == "rebase":
                result = rebase_branch(str(base), source=plan["source"], target=plan["target"])
            elif step.type == "merge":
                result = merge_branch(str(base), source=plan["source"], target=plan["target"],
                                      ff_only=step.ff_only)
            elif step.type == "sync-worktree":
                result = sync_worktree(str(base), path=plan["path"], remote=step.remote)
            else:
                result = push_branch(str(base), branch=plan["branch"], remote=step.remote,
                                     set_upstream=True, force=step.force)
            after = ""
            try:
                after = _head(Path(result.get("worktree") or plan["path"]))["sha"]
            except (OSError, KeyError):
                after = _head(base)["sha"]
            item.update({"status": "success", "after": after,
                         "message": result.get("message", "")})
            _record(conn, key, f"batch-{step.type}", "success", plan["branch"],
                    plan["target"], plan["before"], after, "", item["message"])
        except Exception as error:
            conflict = False
            try:
                conflict = bool(_operation_kind(Path(plan["path"]))[0])
            except OSError:
                conflict = False
            item.update({"status": "conflict" if conflict else "failed",
                         "message": str(error)})
            _record(conn, key, f"batch-{step.type}", item["status"], plan["branch"],
                    plan["target"], plan["before"], "", "", str(error))
            stopped_at = plan["index"]
            if stop_on_error:
                executed.append(item)
                break
        executed.append(item)
    return {
        "dry_run": False,
        "ok": all(item["status"] == "success" for item in executed),
        "steps": executed,
        "stopped_at": stopped_at,
        "remaining": max(0, len(plans) - len(executed)),
    }


def _branch_commits(base, main, branch):
    output = _text(_run(base, [
        "log", "--max-count=6",
        "--pretty=format:%H%x1f%h%x1f%P%x1f%an%x1f%aI%x1f%s%x1e",
        f"{main}..{branch}", "--",
    ], check=False))
    rows = []
    for record in output.split("\x1e"):
        fields = record.strip("\r\n").split("\x1f")
        if len(fields) >= 6:
            rows.append({
                "sha": fields[0], "short": fields[1],
                "parents": [parent for parent in fields[2].split() if parent],
                "author": fields[3], "created": fields[4], "subject": fields[5],
            })
    return list(reversed(rows))


def graph(repo=None, skip=0, limit=300):
    """Include detached worktree heads and remote tips in the same topological walk."""
    base = _repo(repo)
    limit = max(1, min(int(limit), MAX_LIMIT))
    args = [
        "log", "--topo-order", "--exclude=refs/stash", "--all",
        f"--max-count={limit + 1}", f"--skip={max(0, skip)}",
        "--pretty=format:%H%x1f%h%x1f%P%x1f%an%x1f%ae%x1f%aI%x1f%s%x1f%x1e",
        "--",
    ]
    items = _parse_commits(_text(_run(base, args)))
    return {"commits": items[:limit], "truncated": len(items) > limit}


def _normalize_ref(value, label="分支"):
    name = str(value or "").strip()
    if name.startswith("refs/heads/"):
        name = name[len("refs/heads/"):]
    elif name.startswith("refs/remotes/"):
        name = name[len("refs/remotes/"):]
    if (not name or len(name) > 200 or name.startswith("-")
            or not REF_PATTERN.fullmatch(name)):
        raise GitError(f"{label}名称不合法。")
    return name


def _integration_ref(info, requested=""):
    branches = info["refs"]
    local = [item for item in branches if item["group"] == "branch"]
    remote = [item for item in branches if item["group"] == "remote"]
    if requested:
        value = _normalize_ref(requested, "集成分支")
        item = next((ref for ref in local + remote if ref["name"] == value), None)
        if not item:
            raise GitError("找不到这个集成分支。")
        return value, item["sha"]
    names = [item["name"] for item in local]
    remote_names = [item["name"] for item in remote]
    if "main" in names:
        main = "main"
    elif "master" in names:
        main = "master"
    elif "origin/main" in remote_names:
        main = "origin/main"
    elif "origin/master" in remote_names:
        main = "origin/master"
    elif info["head"]["branch"] in names:
        main = info["head"]["branch"]
    elif names:
        main = names[0]
    else:
        main = info["head"]["branch"] or "HEAD"
    main_sha = next((ref["sha"] for ref in local + remote if ref["name"] == main),
                    info["head"]["sha"])
    return main, main_sha


def _named_ref(info, requested):
    value = _normalize_ref(requested, "筛选分支")
    item = next((ref for ref in info["refs"] if ref["name"] == value), None)
    if not item:
        raise GitError("找不到这个筛选分支。")
    return value, item["sha"]


def _ancestor_set(base, sha, limit=8000):
    output = _text(_run(base, ["rev-list", f"--max-count={limit}", sha], check=False))
    return {line.strip() for line in output.splitlines() if line.strip()}


def _ancestor_set_many(base, shas, limit=8000):
    values = [str(sha) for sha in shas if sha]
    if not values:
        return set()
    output = _text(_run(base, ["rev-list", f"--max-count={limit}", *values], check=False))
    return {line.strip() for line in output.splitlines() if line.strip()}


# Only cache immutable commit comparisons. Branch names, workspace state,
# notes and upstream bindings are resolved again on every refresh.
@lru_cache(maxsize=1024)
def _topology_counts(base, left, right):
    if left == right:
        return 0, 0
    counts = _text(_run(base, [
        "rev-list", "--left-right", "--count", f"{left}...{right}", "--",
    ])).split()
    return int(counts[0]), int(counts[1])


def topology(conn, repo=None, integration="", branch="", scope="all", branches=None):
    base = _repo(repo)
    info, upstreams = _overview_with_upstreams(base)
    scope = str(scope or "all").strip()
    if scope not in {"all", "unmerged"}:
        raise GitError("拓扑筛选范围不合法。")
    refs = info["refs"]
    legacy_branch = ""
    if branch:
        legacy_branch, _ = _named_ref(info, branch)
    focus, missing = [], []
    requested = [legacy_branch] if legacy_branch else []
    requested += [_normalize_ref(value, "关注分支") for value in list(branches or [])]
    for name in dict.fromkeys(requested):
        if any(ref["name"] == name for ref in refs):
            if name not in focus:
                focus.append(name)
        elif name not in missing:
            missing.append(name)
    if len(focus) + len(missing) > MAX_FOCUS:
        raise GitError(f"一次最多关注 {MAX_FOCUS} 个分支。")
    branches = refs
    local = [item for item in branches if item["group"] == "branch"]
    remote = [item for item in branches if item["group"] == "remote"]
    main, main_sha = _integration_ref(info, integration)
    mainline = []
    # One reachability walk covers all remotes. Use object IDs so a ref
    # moving during the request cannot change the identity of a snapshot.
    merged_tips = set(_text(_run(base, [
        "for-each-ref", "--merged", main_sha, "--format=%(objectname)", "refs/remotes",
    ])).splitlines())
    merged_remote_refs = [
        ref["name"] for ref in remote
        if ref["name"] != main and ref["name"].split("/", 1)[-1] != main
        and ref["sha"] in merged_tips
    ]
    tips = {ref["name"]: ref["sha"] for ref in local + remote}
    output = _text(_run(base, [
        "log", "--first-parent", "--max-count=10",
        "--pretty=format:%H%x1f%h%x1f%P%x1f%an%x1f%aI%x1f%s%x1e", main,
    ], check=False))
    for record in output.split("\x1e"):
        fields = record.strip("\r\n").split("\x1f")
        if len(fields) >= 6:
            mainline.append({
                "sha": fields[0], "short": fields[1],
                "parents": [parent for parent in fields[2].split() if parent],
                "author": fields[3], "created": fields[4], "subject": fields[5],
            })
    mainline.reverse()
    worktrees = info["worktrees"]
    checked_out_shas = {
        item["head"] for item in worktrees
        if item.get("head") and not item.get("bare")
    }
    if info["head"].get("sha"):
        checked_out_shas.add(info["head"]["sha"])
    repo_key = info["key"]
    notes = _notes(conn, repo_key)
    bases = _worktree_bases(conn, repo_key)

    def build_lane(entry):
        index, item = entry
        name = item["name"]
        tip = item["sha"]
        behind, ahead = _topology_counts(base, main_sha, tip)
        merged = ahead == 0
        fork = tip if merged else _text(_run(base, ["merge-base", main_sha, tip], check=False)).strip()
        worktree = next((wt for wt in worktrees if wt.get("branch") == name), None)
        upstream = upstreams.get(name, "") if item["group"] == "branch" else ""
        up_ahead = up_behind = 0
        if upstream in tips:
            up_ahead, up_behind = _topology_counts(base, tip, tips[upstream])
        else:
            upstream = ""
        pointers = [
            ref for ref in branches
            if ref["sha"] == tip
            and not (ref["group"] == "branch" and ref["name"] == name)
        ]
        note = notes.get(name, {})
        status = note.get("status") or ("integrated" if merged else "developing")
        return {
            "branch": name,
            "sha": tip,
            "short": tip[:7],
            "fork": fork,
            "fork_short": fork[:7],
            "ahead": ahead,
            "behind": behind,
            "merged": merged,
            "status": status,
            "agent": note.get("agent", ""),
            "note": note.get("note", ""),
            "color": note.get("color") or BRANCH_COLORS[index % len(BRANCH_COLORS)],
            "worktree": worktree["path"] if worktree else "",
            "worktree_label": worktree["label"] if worktree else "",
            "dirty": worktree["dirty"] if worktree else 0,
            "upstream": upstream,
            "up_ahead": up_ahead,
            "up_behind": up_behind,
            "pointers": pointers,
            "commits": [] if merged else _branch_commits(base, main_sha, tip),
        }

    entries = [(index, item) for index, item in enumerate(local) if item["name"] != main]
    if entries:
        with ThreadPoolExecutor(max_workers=min(8, len(entries))) as pool:
            lanes = list(pool.map(build_lane, entries))
    else:
        lanes = []
    lane_by_branch = {lane["branch"]: lane for lane in lanes}
    for worktree in worktrees:
        path = worktree.get("path", "")
        worktree["base"] = bases.get(path, "") or main
        branch_note = notes.get(worktree.get("branch", ""), {})
        worktree["agent"] = branch_note.get("agent", "")
        worktree["status"] = branch_note.get("status", "")
        worktree["note"] = branch_note.get("note", "")
        worktree["operation"] = ""
        worktree["ahead"] = worktree["behind"] = 0
        if not path or worktree.get("bare") or not worktree.get("head"):
            continue
        kind, _ = _operation_kind(Path(path))
        worktree["operation"] = kind
        if worktree["head"] == main_sha:
            continue
        matched_lane = lane_by_branch.get(worktree.get("branch", ""))
        if matched_lane and matched_lane["sha"] == worktree["head"]:
            worktree["behind"] = matched_lane["behind"]
            worktree["ahead"] = matched_lane["ahead"]
        else:
            worktree["behind"], worktree["ahead"] = _topology_counts(base, main_sha, worktree["head"])
    lanes.sort(key=lambda lane: (lane["merged"], -lane["ahead"], lane["branch"].casefold()))
    all_lanes = lanes
    merged_local_refs = [lane["branch"] for lane in lanes if lane["merged"]]
    graph_data = graph(base)
    if focus:
        focus_shas = {
            name: next(ref["sha"] for ref in branches if ref["name"] == name)
            for name in focus
        }
        matched, seen = [], set()
        for name in focus:
            lane = next((row for row in lanes if row["branch"] == name), None)
            if not lane:
                lane = next((row for row in lanes if row["sha"] == focus_shas[name]), None)
            if lane and lane["branch"] not in seen:
                matched.append(lane)
                seen.add(lane["branch"])
        lanes = matched
        fork_points = {lane["fork"] for lane in lanes if lane["fork"]}
        keep = {main_sha} | fork_points | checked_out_shas
        keep |= _ancestor_set_many(base, focus_shas.values())
        graph_data = {
            "commits": [item for item in graph_data["commits"] if item["sha"] in keep],
            "truncated": graph_data["truncated"],
        }
    if scope == "unmerged":
        lanes = [lane for lane in lanes if not lane["merged"]]
        fork_points = {lane["fork"] for lane in lanes if lane["fork"]}
        main_ancestors = _ancestor_set(base, main_sha)
        keep = ({item["sha"] for item in graph_data["commits"]
                 if item["sha"] not in main_ancestors}
                | {main_sha} | fork_points | checked_out_shas)
        graph_data = {
            "commits": [item for item in graph_data["commits"] if item["sha"] in keep],
            "truncated": graph_data["truncated"],
        }
    filter_name = legacy_branch or (focus[0] if len(focus) == 1 else "")
    return {
        "name": info["name"],
        "path": info["path"],
        "key": repo_key,
        "main": main,
        "integration": main,
        "main_sha": main_sha,
        "primary": next((build_lane((0, item)) for item in local + remote
                         if item["name"] == main), None),
        "graph": graph_data,
        "merge_records": _pr_merge_records(conn, repo_key),
        "merged_local_refs": merged_local_refs,
        "merged_remote_refs": merged_remote_refs,
        "mainline": mainline,
        "lanes": lanes,
        "all_lanes": all_lanes,
        "worktrees": worktrees,
        "refs": branches,
        "head": info["head"],
        "upstream": info["upstream"],
        "ahead": info["ahead"],
        "behind": info["behind"],
        "dirty": info["dirty"],
        "remote": info["remote"],
        "remotes": info["remotes"],
        "filter": {"branch": filter_name, "branches": focus, "missing": missing,
                   "scope": scope},
    }


def save_note(conn, body):
    base = _repo(body.repo)
    top = Path(_text(_run(base, ["rev-parse", "--show-toplevel"])).strip())
    key = _repo_key(top)
    exists = _run(base, ["show-ref", "--verify", f"refs/heads/{body.branch}"], check=False)
    if exists.returncode:
        raise GitError("找不到这个本地分支。")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.execute(
        """INSERT INTO git_branch_note(repo,branch,agent,status,note,color,updated)
           VALUES(?,?,?,?,?,?,?)
           ON CONFLICT(repo,branch) DO UPDATE SET agent=excluded.agent,status=excluded.status,
             note=excluded.note,color=excluded.color,updated=excluded.updated""",
        (key, body.branch, body.agent.strip(), body.status, body.note.strip(), body.color, now),
    )
    return {"branch": body.branch}


def _guard(call):
    try:
        return call()
    except GitError as error:
        message = str(error)
        status = 503 if (getattr(error, "timed_out", False) or "未找到 Git" in message or "超时" in message) else 422
        if getattr(error, "status_code", 400) == 409:
            status = 409
        detail = getattr(error, "detail", None)
        if isinstance(detail, dict):
            payload = {"message": message, **detail}
            raise HTTPException(status, payload) from error
        raise HTTPException(status, message) from error


def register(app, connect):
    router = APIRouter(prefix="/api/git")

    def mutation(repo, action, target, call, branch=""):
        def run():
            with connect() as conn:
                return _audit(conn, repo, action, target, call, branch=branch)
        return _guard(run)

    @router.get("/overview")
    def api_overview(repo: str = Query("", max_length=4096)):
        return _guard(lambda: overview(repo=repo))

    @router.get("/changes")
    def api_changes(repo: str = Query("", max_length=4096),
                    path: str = Query("", max_length=4096)):
        return _guard(lambda: changes(repo=repo, path=path))

    @router.get("/commits")
    def api_commits(ref: str = "", query: str = "", repo: str = Query("", max_length=4096),
                    limit: int = Query(80, ge=1, le=MAX_LIMIT),
                    skip: int = Query(0, ge=0, le=10_000)):
        return _guard(lambda: commits(repo=repo, ref=ref, query=query, limit=limit, skip=skip))

    @router.get("/commits/{sha}")
    def api_commit(sha: str, repo: str = Query("", max_length=4096)):
        return _guard(lambda: commit_detail(repo=repo, sha=sha))

    @router.get("/topology")
    def api_topology(repo: str = Query("", max_length=4096),
                     integration: str = Query("", max_length=200),
                     branch: str = Query("", max_length=200),
                     branches: list[str] = Query(default=[]),
                     scope: Literal["all", "unmerged"] = Query("all")):
        def load():
            with connect() as conn:
                return topology(conn, repo=repo, integration=integration,
                                branch=branch, scope=scope, branches=branches)
        return _guard(load)

    @router.get("/graph")
    def api_graph(repo: str = Query("", max_length=4096),
                  skip: int = Query(0, ge=0),
                  limit: int = Query(300, ge=1, le=MAX_LIMIT)):
        return _guard(lambda: graph(repo=repo, skip=skip, limit=limit))

    @router.put("/topology/notes", status_code=204)
    def api_note(body: BranchNote):
        def save():
            with connect() as conn:
                save_note(conn, body)
        _guard(save)

    @router.post("/branches", status_code=201)
    def api_create_branch(body: BranchCreate):
        return mutation(body.repo, "create-branch", body.name,
                        lambda: create_branch(repo=body.repo, name=body.name,
                                              start=body.start), body.name)

    @router.post("/branches/delete")
    def api_delete_branch(body: BranchDelete):
        def run():
            with connect() as conn:
                return _audit(
                    conn, body.repo, "delete-branch", body.branch,
                    lambda: delete_branch(conn, repo=body.repo, branch=body.branch,
                                          force=body.force), branch=body.branch)
        return _guard(run)

    @router.post("/operations")
    def api_operation(body: BranchOperation):
        if body.action == "merge":
            return mutation(body.repo, "merge", f"{body.source} → {body.target}",
                            lambda: merge_branch(repo=body.repo, source=body.source,
                                                 target=body.target), body.target)
        return mutation(body.repo, "rebase", f"{body.source} → {body.target}",
                        lambda: rebase_branch(repo=body.repo, source=body.source,
                                              target=body.target), body.source)

    @router.post("/worktrees/create", status_code=201)
    def api_create_worktree(body: WorktreeCreateRequest):
        def run():
            with connect() as conn:
                mode = body.mode or ("branch" if body.create else "existing")
                label = body.branch or f"detached · {body.start}"
                return _audit(
                    conn, body.repo, "worktree-create", f"{label} · {body.path or '自动路径'}",
                    lambda: create_worktree(
                        repo=body.repo, path=body.path, branch=body.branch,
                        create=body.create, start=body.start, mode=mode,
                        base=body.base, conn=conn),
                    body.branch or body.start,
                )
        return _guard(run)

    @router.post("/worktrees/delete")
    def api_delete_worktree(body: WorktreeDeleteRequest):
        def run():
            base = _repo(body.repo)
            key = _repo_key(base)
            head = _head(base)
            before = head["sha"]
            branch = head["branch"]
            snapshot = _ref_snapshot(base)
            try:
                result = delete_worktree(
                    repo=body.repo,
                    path=body.path,
                    force=body.force,
                    confirmation_token=body.confirmation_token,
                )
            except Exception as error:
                with connect() as conn:
                    _record(conn, key, "worktree-delete", "failed", branch, body.path, before, "",
                            snapshot, str(error))
                raise
            after = _head(base)["sha"]
            message = str(result.get("message") or "") if isinstance(result, dict) else ""
            with connect() as conn:
                _record(conn, key, "worktree-delete", "success", branch, body.path, before, after,
                        snapshot, message)
            return result
        return _guard(run)

    def _preflight_worktree_delete(base, target, worktree, confirmation_token):
        import worktree_ops

        try:
            return worktree_ops.preflight_worktree_delete(
                repo=str(base),
                worktree_path=str(target),
                confirmation_token=str(confirmation_token or ""),
            )
        except worktree_ops.WorktreeBusyError as exc:
            raise HTTPException(409, str(exc)) from exc
        except worktree_ops.WorktreeOpError as exc:
            raise GitError(
                str(exc),
                status_code=exc.status_code,
                detail=_worktree_confirmation_detail(exc),
            ) from exc

    def _start_worktree_delete_prepared(base, target, worktree, force, confirmation_token):
        import worktree_ops

        key = _repo_key(base)
        head = _head(base)
        before = head["sha"]
        head_branch = head["branch"]
        snapshot = _ref_snapshot(base)

        def _record_completion(job):
            snap = job.to_dict()
            outcome = "success" if snap["status"] == "succeeded" else snap["status"]
            after = _head(base)["sha"] if outcome == "success" else ""
            msg = snap.get("error") or ""
            with connect() as conn:
                _record(
                    conn, key, "worktree-delete", outcome, head_branch, str(target),
                    before, after, snapshot, msg,
                )

        try:
            return worktree_ops.start_worktree_delete_job(
                entry="git_tree",
                repo=str(base),
                worktree_path=str(target),
                branch=(worktree or {}).get("branch", ""),
                force=bool(force),
                confirmation_token=str(confirmation_token or ""),
                on_complete=_record_completion,
            )
        except worktree_ops.WorktreeBusyError as exc:
            raise HTTPException(409, str(exc)) from exc
        except worktree_ops.WorktreeOpError as exc:
            raise GitError(
                str(exc),
                status_code=exc.status_code,
                detail=_worktree_confirmation_detail(exc),
            ) from exc

    def _start_worktree_delete(repo, path, force, confirmation_token=""):
        base = _repo(repo)
        target, worktree = _resolve_worktree_for_delete(base, path)
        if not worktree and not (target.exists() or worktree_env._is_link(target)):
            raise GitError("找不到这个工作树。")
        _preflight_worktree_delete(base, target, worktree, confirmation_token)
        return _start_worktree_delete_prepared(
            base, target, worktree, force, confirmation_token,
        )

    @router.post("/worktrees/delete/start", status_code=202)
    def api_start_delete_worktree(body: WorktreeDeleteRequest):
        return _guard(lambda: _start_worktree_delete(
            body.repo, body.path, body.force, body.confirmation_token,
        ))

    @router.post("/worktrees/delete/batch", status_code=202)
    def api_start_batch_delete_worktrees(body: WorktreeBatchDeleteRequest):
        def run():
            import worktree_ops

            if not body.paths:
                raise GitError("请选择要删除的工作树。")
            paths = []
            seen = set()
            for raw in body.paths:
                value = str(raw or "").strip()
                if not value:
                    continue
                norm = os.path.normcase(str(Path(value).expanduser().resolve()))
                if norm in seen:
                    continue
                seen.add(norm)
                paths.append(value)
            token_map = {}
            for raw, token in body.confirmations.items():
                value = str(raw or "").strip()
                if not value:
                    continue
                norm = os.path.normcase(str(Path(value).expanduser().resolve()))
                token_map[norm] = str(token or "").strip()

            base = _repo(body.repo)
            prepared = []
            pending = []
            failures = []
            for path in paths:
                norm = os.path.normcase(str(Path(path).expanduser().resolve()))
                token = token_map.get(norm, "")
                try:
                    target, worktree = _resolve_worktree_for_delete(base, path)
                    if not worktree and not (target.exists() or worktree_env._is_link(target)):
                        raise GitError("找不到这个工作树。")
                    _preflight_worktree_delete(base, target, worktree, token)
                    prepared.append((path, target, worktree, token))
                except HTTPException as exc:
                    failures.append({
                        "path": path,
                        "ok": False,
                        "error": exc.detail if isinstance(exc.detail, str) else "工作树删除失败",
                    })
                except GitError as exc:
                    detail = getattr(exc, "detail", None)
                    if isinstance(detail, dict) and detail.get("code"):
                        pending.append({
                            "path": path,
                            "ok": False,
                            "code": detail["code"],
                            "error": str(exc),
                            "confirmation": detail.get("confirmation"),
                        })
                    else:
                        failures.append({"path": path, "ok": False, "error": str(exc)})
                except (worktree_ops.WorktreeBusyError, worktree_ops.WorktreeOpError) as exc:
                    failures.append({"path": path, "ok": False, "error": str(exc)})

            if pending:
                raise HTTPException(409, {
                    "code": worktree_ops.WorktreeConfirmationRequired.code,
                    "message": "部分工作树包含未跟踪或忽略内容，请确认删除范围与风险后重试。",
                    "requires_confirmation": True,
                    "items": pending,
                    "failures": failures,
                })

            results = list(failures)
            for path, target, worktree, token in prepared:
                try:
                    job = _start_worktree_delete_prepared(
                        base, target, worktree, body.force, token,
                    )
                    results.append({"path": path, "ok": True, "job": job})
                except HTTPException as exc:
                    results.append({
                        "path": path,
                        "ok": False,
                        "error": exc.detail if isinstance(exc.detail, str) else "工作树删除失败",
                    })
                except GitError as exc:
                    results.append({"path": path, "ok": False, "error": str(exc)})
                except (worktree_ops.WorktreeBusyError, worktree_ops.WorktreeOpError) as exc:
                    results.append({"path": path, "ok": False, "error": str(exc)})
            started = sum(1 for item in results if item["ok"])
            return {
                "items": results,
                "started": started,
                "failed": len(results) - started,
            }

        return _guard(run)

    @router.get("/worktrees/delete/jobs")
    def api_list_delete_worktree_jobs(
        repo: str = Query("", max_length=4096),
        path: str = Query("", max_length=4096),
        active_only: bool = False,
    ):
        import worktree_ops

        return {
            "items": worktree_ops.list_worktree_jobs(
                repo=repo, worktree_path=path, active_only=active_only,
            )
        }

    @router.get("/worktrees/delete/jobs/{job_id}")
    def api_get_delete_worktree_job(job_id: str):
        import worktree_ops

        job = worktree_ops.get_worktree_job(job_id)
        if not job:
            raise HTTPException(404, "未找到对应的工作树删除任务。")
        return job

    @router.post("/worktrees/delete/jobs/{job_id}/cancel")
    def api_cancel_delete_worktree_job(job_id: str):
        import worktree_ops

        try:
            return worktree_ops.cancel_worktree_job(job_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except worktree_ops.WorktreeCancelRejectedError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/worktrees/sync")
    def api_sync_worktree(body: WorktreeSyncRequest):
        return mutation(body.repo, "worktree-sync", body.path,
                        lambda: sync_worktree(repo=body.repo, path=body.path,
                                              remote=body.remote))

    @router.post("/worktrees/sync-target")
    def api_sync_worktree_target(body: WorktreeSyncTargetRequest):
        return mutation(body.repo, "worktree-sync-target",
                        f"{body.path} ← {body.source} · {body.strategy}",
                        lambda: sync_worktree_to(
                            repo=body.repo, path=body.path, source=body.source,
                            strategy=body.strategy))

    @router.post("/worktrees/integrate")
    def api_integrate_worktrees(body: WorktreeIntegrationRequest):
        def run():
            with connect() as conn:
                return integrate_worktrees(
                    conn, repo=body.repo, items=body.items, dry_run=body.dry_run,
                    stop_on_error=body.stop_on_error,
                    confirm_shared=body.confirm_shared,
                )
        return _guard(run)

    @router.post("/worktrees/integrate/finish")
    def api_finish_worktree_integration(body: WorktreeIntegrationFinishRequest):
        def run():
            with connect() as conn:
                return finish_worktree_integration(
                    conn, repo=body.repo, path=body.path, target=body.target,
                )
        return _guard(run)

    @router.post("/worktrees/lock")
    def api_lock_worktree(body: WorktreeLockRequest):
        return mutation(body.repo, "worktree-lock" if body.locked else "worktree-unlock",
                        body.path,
                        lambda: set_worktree_lock(repo=body.repo, path=body.path,
                                                  locked=body.locked, reason=body.reason))

    @router.post("/commit", status_code=201)
    def api_commit(body: CommitRequest):
        return mutation(body.repo, "commit", body.path,
                        lambda: commit_changes(repo=body.repo, path=body.path,
                                               message=body.message, all=body.all,
                                               files=body.files))

    @router.get("/gitignore")
    def api_gitignore(repo: str = Query("", max_length=4096),
                      path: str = Query("", max_length=4096)):
        return _guard(lambda: read_gitignore(repo=repo, path=path))

    @router.put("/gitignore")
    def api_save_gitignore(body: GitignoreRequest):
        return mutation(
            body.repo, "edit-gitignore", body.path or ".gitignore",
            lambda: save_gitignore(
                repo=body.repo, path=body.path, content=body.content,
            ),
        )

    @router.post("/gitignore/files")
    def api_ignore_files(body: GitignoreFilesRequest):
        return mutation(
            body.repo, "ignore-files", body.path or ".gitignore",
            lambda: ignore_files(
                repo=body.repo, path=body.path, files=body.files,
            ),
        )

    @router.post("/checkout")
    def api_checkout(body: CheckoutRequest):
        return mutation(body.repo, "checkout", body.branch,
                        lambda: checkout_branch(repo=body.repo, branch=body.branch,
                                                path=body.path,
                                                carry_changes=body.carry_changes),
                        body.branch)

    @router.post("/fetch")
    def api_fetch(body: FetchRequest):
        return mutation(body.repo, "fetch", body.remote,
                        lambda: fetch_remote(repo=body.repo, remote=body.remote,
                                             prune=body.prune,
                                             expected_main_sha=body.expected_main_sha))

    @router.get("/remotes/branches")
    def api_remote_branches(
        repo: str = Query("", max_length=4096),
        remote: str = Query("origin", min_length=1, max_length=80),
    ):
        return _guard(lambda: remote_branches(repo=repo, remote=remote))

    @router.post("/push")
    def api_push(body: PushRequest):
        return mutation(body.repo, "push", f"{body.branch} → {body.remote}",
                        lambda: push_branch(repo=body.repo, branch=body.branch,
                                            remote=body.remote,
                                            set_upstream=body.set_upstream,
                                            force=body.force), body.branch)

    @router.post("/branches/sync")
    def api_sync_branch(body: BranchSyncRequest):
        return mutation(
            body.repo, "branch-sync",
            f"{body.branch} ↔ {body.remote} · {body.direction}",
            lambda: sync_branch(
                repo=body.repo, branch=body.branch, remote=body.remote,
                direction=body.direction,
            ),
            body.branch,
        )

    @router.get("/fork/branches")
    def api_fork_branches(
        repo: str = Query("", max_length=4096),
        fork_remote: str = Query("origin", min_length=1, max_length=80),
        upstream_remote: str = Query("upstream", min_length=1, max_length=80),
    ):
        return _guard(lambda: fork_branches(
            repo=repo, fork_remote=fork_remote, upstream_remote=upstream_remote,
        ))

    @router.post("/fork/sync")
    def api_sync_fork(body: ForkSyncRequest):
        return mutation(
            body.repo, "fork-sync",
            f"{body.upstream_remote} → {body.fork_remote} · {body.branch}",
            lambda: sync_fork(
                repo=body.repo, branch=body.branch,
                fork_remote=body.fork_remote,
                upstream_remote=body.upstream_remote,
            ),
            body.branch,
        )

    @router.post("/fork/sync-main")
    def api_sync_fork_main(body: ForkMainSyncRequest):
        return mutation(
            body.repo, "sync-main",
            f"{body.upstream_remote} → {body.fork_remote} + local · main",
            lambda: sync_fork_main(
                repo=body.repo,
                fork_remote=body.fork_remote,
                upstream_remote=body.upstream_remote,
            ),
            "main",
        )

    @router.post("/commits/action")
    def api_commit_operation(body: CommitOperation):
        return mutation(body.repo, body.action, f"{body.commit} → {body.target}",
                        lambda: commit_operation(
                            repo=body.repo, action=body.action, commit=body.commit,
                            target=body.target), body.target)

    @router.get("/state")
    def api_state(repo: str = Query("", max_length=4096),
                  path: str = Query("", max_length=4096)):
        return _guard(lambda: operation_state(repo=repo, path=path))

    @router.get("/conflicts")
    def api_conflicts(repo: str = Query("", max_length=4096),
                      path: str = Query("", max_length=4096),
                      file: str = Query("", max_length=4096)):
        if file:
            return _guard(lambda: conflict_detail(repo=repo, path=path, file=file))
        return _guard(lambda: operation_state(repo=repo, path=path))

    @router.post("/conflicts/action")
    def api_conflict_action(body: ConflictAction):
        return mutation(body.repo, f"conflict-{body.action}", body.file or body.path,
                        lambda: resolve_conflict(repo=body.repo, path=body.path,
                                                 action=body.action, file=body.file),
                        body.file)

    @router.post("/conflicts/agent")
    def api_conflict_agent(body: ConflictAgentRequest):
        return _guard(lambda: conflict_agent_task(
            repo=body.repo, path=body.path, agent=body.agent,
            session=body.session, harness=body.harness, note=body.note))

    @router.post("/agent/task")
    def api_agent_task(body: GitAgentTaskRequest):
        def run():
            with connect() as conn:
                return record_agent_task(conn, git_agent_task(
                    repo=body.repo, path=body.path, target=body.target,
                    phase=body.phase, agent=body.agent, note=body.note,
                    session=body.session, harness=body.harness,
                ), reset=body.phase != "verify")
        return _guard(run)

    @router.get("/agent/executors")
    def api_agent_executors():
        return {
            "adapter": "flowpilot-git-agent/v1",
            "executors": [
                {
                    "kind": "model",
                    "label": "本地模型密钥",
                    "status": "ready",
                    "protocols": ["openai", "anthropic"],
                    "note": "复用“模型与密钥”中的当前供应商，密钥只在本机解密。",
                },
                {
                    "kind": "cli",
                    "label": "CLI Agent",
                    "status": "reserved",
                    "protocols": [],
                    "note": "主 Agent / 子 Agent 的 CLI 执行器接口已预留，尚未接入具体命令。",
                },
            ],
        }

    @router.get("/agent/session/{session}")
    def api_agent_session(session: str, repo: str = Query("", max_length=4096)):
        def load():
            with connect() as conn:
                return get_agent_session(conn, repo=repo, session=session)
        return _guard(load)

    @router.post("/agent/session")
    def api_update_agent_session(body: AgentSessionRequest):
        def update():
            with connect() as conn:
                return update_agent_session(
                    conn, repo=body.repo, session=body.session, note=body.note)
        return _guard(update)

    @router.post("/agent/dispatch")
    def api_dispatch_agent(body: AgentDispatchRequest):
        def dispatch():
            with connect() as conn:
                return dispatch_agent_task(
                    conn, repo=body.repo, session=body.session,
                    executor=body.executor, note=body.note,
                )
        return _guard(dispatch)

    @router.post("/agent/pause")
    def api_pause_agent(body: AgentSessionRequest):
        def pause():
            with connect() as conn:
                return pause_agent_session(
                    conn, repo=body.repo, session=body.session, note=body.note,
                )
        return _guard(pause)

    @router.post("/agent/feedback")
    def api_agent_feedback(body: AgentFeedbackRequest):
        def feedback():
            with connect() as conn:
                return report_agent_feedback(
                    conn, repo=body.repo, session=body.session, status=body.status,
                    summary=body.summary, changed_files=body.changed_files,
                    tests=[item.model_dump() for item in body.tests],
                    error=body.error, auto_continue=body.auto_continue,
                )
        return _guard(feedback)

    @router.post("/agent/apply")
    def api_apply_agent(body: AgentApplyRequest):
        def apply():
            with connect() as conn:
                return apply_agent_resolution(
                    conn, repo=body.repo, session=body.session,
                    target=body.target, note=body.note,
                )
        return _guard(apply)

    @router.get("/operations/log")
    def api_operation_log(repo: str = Query("", max_length=4096),
                          limit: int = Query(MAX_LOG, ge=1, le=MAX_LOG)):
        def load():
            with connect() as conn:
                return operation_log(conn, repo=repo, limit=limit)
        return _guard(load)

    @router.get("/reflog")
    def api_reflog(repo: str = Query("", max_length=4096),
                   ref: str = Query("HEAD", max_length=200),
                   limit: int = Query(MAX_LOG, ge=1, le=MAX_LOG)):
        return _guard(lambda: reflog(repo=repo, ref=ref, limit=limit))

    @router.post("/reflog/restore")
    def api_restore_reflog(body: ReflogRestore):
        return mutation(body.repo, f"reflog-{body.mode}", body.sha,
                        lambda: restore_reflog(repo=body.repo, ref=body.ref, sha=body.sha,
                                               mode=body.mode, name=body.name,
                                               confirm=body.confirm))

    @router.post("/batch")
    def api_batch(body: BatchRequest):
        if body.dry_run:
            def preview():
                with connect() as conn:
                    return batch_operations(conn, repo=body.repo, steps=body.steps,
                                            dry_run=True,
                                            stop_on_error=body.stop_on_error)
            return _guard(preview)
        def run():
            with connect() as conn:
                return batch_operations(conn, repo=body.repo, steps=body.steps,
                                        dry_run=False, stop_on_error=body.stop_on_error)
        return _guard(run)

    app.include_router(router)
