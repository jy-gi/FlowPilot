"""Keep CLI writes in a per-run clone with no push remote until the lease is checked."""
from contextlib import contextmanager
import filecmp
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

import conflict_lease
from conflict_test_triage import _git, _paths


def _changed(path):
    return _paths(path, "diff", "--no-renames", "--name-only", "-z", "HEAD")


def _snapshot(path):
    return (_git(path, "rev-parse", "HEAD"), _git(path, "ls-files", "-s", "-z"),
            _git(path, "diff", "--binary", "--no-ext-diff"))


@contextmanager
def isolated(db, lease, session, report):
    path = Path(session["worktree_path"])
    before = _snapshot(path)
    with TemporaryDirectory(prefix="fp-conflict-") as directory:
        clone = Path(directory).resolve()
        _git(path, "clone", "--shared", "--no-tags", "--single-branch", "-b", session["branch"],
             "--", str(path), str(clone))
        _git(clone, "remote", "remove", "origin")
        # Copy the unmerged index (including stages 1/2/3) and any prior retry edits.
        index = path / _git(path, "rev-parse", "--git-path", "index").strip()
        shutil.copyfile(index, clone / ".git" / "index")
        for name in _changed(path) | _paths(path, "diff", "--name-only", "--diff-filter=U", "-z"):
            src, target = path / name, clone / name
            if target.is_file() or target.is_symlink():
                target.unlink()
            if src.is_file() or src.is_symlink():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, target, follow_symlinks=False)
        with conflict_lease.mutex(lease.sid):
            lease.check(db)
            db.execute("UPDATE wb_conflict_session SET repo_lock_cli_path=? WHERE id=?",
                       (str(clone), lease.sid))
            db.commit()
        yield clone, lambda: _apply(db, lease, path, clone, report, before)


@contextmanager
def isolated_readonly(session):
    path = Path(session["worktree_path"])
    with TemporaryDirectory(prefix="fp-selection-") as directory:
        clone = Path(directory).resolve()
        _git(path, "clone", "--shared", "--no-tags", "--single-branch", "-b", session["branch"],
             "--", str(path), str(clone))
        _git(clone, "remote", "remove", "origin")
        index = path / _git(path, "rev-parse", "--git-path", "index").strip()
        shutil.copyfile(index, clone / ".git" / "index")
        for name in _changed(path) | _paths(path, "diff", "--name-only", "--diff-filter=U", "-z"):
            src, target = path / name, clone / name
            if target.is_file() or target.is_symlink():
                target.unlink()
            if src.is_file() or src.is_symlink():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, target, follow_symlinks=False)
        yield clone


def _apply(db, lease, path, clone, report, before):
    if _git(clone, "rev-parse", "HEAD").strip() != report["head"]:
        raise RuntimeError("Agent 改变了 HEAD，拒绝写回。")
    # Only stage tracked edits in the isolated copy. Never sweep up local drafts.
    unresolved = _paths(clone, "diff", "--name-only", "--diff-filter=U", "-z")
    for name in unresolved:
        src, dst = path / name, clone / name
        if (src.is_symlink() or dst.is_symlink() or not src.is_file()
                or (dst.exists() and (not dst.is_file() or filecmp.cmp(src, dst, shallow=False)))):
            raise RuntimeError(f"{name} 未标记为已解决，无法确认冲突处理结果。")
    edits = unresolved | _paths(clone, "diff", "--no-renames", "--name-only", "-z")
    if edits:
        lease.check(db)
        _git(clone, "--literal-pathspecs", "add", "--", *sorted(edits))
    _git(clone, "diff", "--cached", "--check")
    tree = _git(clone, "write-tree").strip()
    names = _changed(clone) | _changed(path) | _paths(path, "diff", "--name-only", "--diff-filter=U", "-z")
    if not names:
        return
    if names & _paths(path, "ls-files", "--others", "-z"):
        raise RuntimeError("写回会覆盖未跟踪文件。")
    with conflict_lease.mutex(lease.sid):
        lease.check(db)
        if before != _snapshot(path):
            raise RuntimeError("CLI 执行期间工作树发生变化，拒绝写回。")
        _git(path, "fetch", "--no-tags", "--no-write-fetch-head", "--", str(clone), tree)
        lease.check(db)
        _git(path, "--literal-pathspecs", "restore", "--source", tree, "--staged",
             "--worktree", "--", *sorted(names))
