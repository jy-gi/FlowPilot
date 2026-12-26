"""A renewable Git lease. Each worker keeps its original version for its entire lifetime."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
import sqlite3
import threading
import time
from uuid import uuid4

import conflict_repo_lock as remote
import github_pr
import git_tree
import sqlite_runtime

INTERVAL = 30
TIMEOUT = 120
HEARTBEAT_BACKOFF = 1.0
HEARTBEAT_MAX_BACKOFF = 30.0
COLUMNS = {
    "repo_lock_version": "INTEGER NOT NULL DEFAULT 0",
    "repo_lock_remote_version": "INTEGER NOT NULL DEFAULT 0",
    "repo_lock_phase": "TEXT NOT NULL DEFAULT ''",
    "repo_lock_acquired": "TEXT NOT NULL DEFAULT ''",
    "repo_lock_renewed": "TEXT NOT NULL DEFAULT ''",
    "repo_lock_cli_path": "TEXT NOT NULL DEFAULT ''",
}
_LOGGER = logging.getLogger("flowpilot.conflict_lease")


def now():
    return datetime.now(timezone.utc).isoformat()


def expired(stamp):
    if not stamp:
        return True
    try:
        return time.time() - datetime.fromisoformat(stamp).timestamp() >= TIMEOUT
    except (ValueError, TypeError):
        raise remote.LockError("无法识别仓库锁续期时间。") from None


def _int(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def remote_version(s):
    """Return the version stored in the remote lock for this local record."""
    return _int(s.get("repo_lock_remote_version")) or _int(s.get("repo_lock_version"))


def _owner_text(info):
    if not info:
        return "远端无持锁记录"
    session = info.get("session_id") or "未知会话"
    pr = info.get("pr")
    pr_text = f"PR #{pr}" if pr not in (None, "") else "PR 未知"
    phase = info.get("phase") or "未知阶段"
    version = info.get("version")
    version_text = f"版本 v{version}" if version not in (None, "") else "版本未知"
    return f"会话 {session}，{pr_text}，阶段 {phase}，{version_text}"


def _local_text(s):
    pr = s.get("pr_number")
    pr_text = f"PR #{pr}" if pr not in (None, "") else "PR 未知"
    phase = s.get("repo_lock_phase") or "未知阶段"
    return (
        f"当前会话 {s.get('id') or '未知会话'}，{pr_text}，"
        f"阶段 {phase}，版本 v{s.get('repo_lock_version') or 0}"
    )


def _needs_sync(s, info):
    return (
        s.get("repo_lock_oid") != info.get("oid")
        or s.get("repo_lock_renewed") != info.get("renewed")
        or s.get("repo_lock_phase") != info.get("phase")
        or _int(s.get("repo_lock_remote_version")) != _int(info.get("version"))
    )


def audit(db, sid, title, version, reason, actor="FlowPilot", **extra):
    data = dict(version=version, actor=actor, reason=reason, **extra)
    db.execute(
        "INSERT INTO wb_conflict_event(id,session_id,kind,title,detail,data,created) VALUES(?,?,?,?,?,?,?)",
        (str(uuid4()), sid, "progress", title, f"{actor} · v{version} · {reason}",
         json.dumps(data, ensure_ascii=False), now()),
    )
    db.commit()


def mutex(sid):
    return git_tree._repo_lock("conflict-lease:" + sid)


def row(db, sid):
    return dict(db.execute("SELECT * FROM wb_conflict_session WHERE id=?", (sid,)).fetchone())


def metadata(s):
    return dict(session_id=s["id"], pr=s["pr_number"], phase=s["repo_lock_phase"],
                acquired=s["repo_lock_acquired"], renewed=s["repo_lock_renewed"],
                version=s["repo_lock_version"])


def inspect(workspace):
    info = remote.inspect(workspace)
    if not info:
        return None
    return dict(info, lost=expired(info.get("renewed")))


def check(db, workspace, sid, version):
    s = row(db, sid)
    sqlite_runtime.release_write_transaction(db, "校验远端仓库锁")
    local_version = _int(s.get("repo_lock_version"))
    expected_remote_version = (
        _int(s.get("repo_lock_remote_version")) or local_version
    )
    info = inspect(workspace)
    if (not s.get("repo_lock_held") or local_version != _int(version)
            or s.get("status") == "cancelled"):
        raise remote.LockError(
            f"仓库锁已失效（{_local_text(s)}；远端实际持锁：{_owner_text(info)}）。"
            "旧会话禁止写入、推送和合并，请重新处理。"
        )
    if not info:
        raise remote.LockError(
            f"仓库锁已失效：远端锁已被释放或不存在（{_local_text(s)}）。"
        )
    if info.get("session_id") != sid:
        raise remote.LockError(
            f"仓库锁已失效：远端锁由 {_owner_text(info)} 持有，"
            f"不是 {_local_text(s)}；旧会话禁止写入、推送和合并。"
        )
    remote_ver = _int(info.get("version"))
    if remote_ver != expected_remote_version:
        raise remote.LockError(
            f"仓库锁已失效：远端 {_owner_text(info)} 与当前执行版本 "
            f"v{expected_remote_version} 不一致；不同版本严格互斥。"
        )
    if info.get("lost"):
        raise remote.LockError(
            f"仓库锁已失效：{_owner_text(info)} 已超过有效期，"
            "旧会话禁止写入、推送和合并，请重新处理。"
        )
    if _needs_sync(s, info):
        with sqlite_runtime.short_transaction(db, "同步远端仓库锁续期结果"):
            changed = db.execute(
                """UPDATE wb_conflict_session
                   SET repo_lock_oid=?,repo_lock_renewed=?,repo_lock_phase=?,
                       repo_lock_remote_version=?
                   WHERE id=? AND repo_lock_version=? AND repo_lock_held=1""",
                (
                    info["oid"],
                    info.get("renewed") or s.get("repo_lock_renewed") or "",
                    info.get("phase") or s.get("repo_lock_phase") or "",
                    remote_ver,
                    sid,
                    version,
                ),
            )
            if not changed.rowcount:
                current = row(db, sid)
                raise remote.LockError(
                    "仓库锁已失效：本地记录在校验期间发生变化"
                    f"（{_local_text(current)}；远端实际持锁：{_owner_text(info)}）。"
                )
        s = row(db, sid)
    return s


def invalidate(db, s, reason, *, clear, actor="FlowPilot"):
    sid, version = s["id"], s["repo_lock_version"]
    next_oid = "" if clear else (s.get("repo_lock_oid") or "")
    next_remote_version = (
        0 if clear else (_int(s.get("repo_lock_remote_version")) or _int(version))
    )
    changed = db.execute(
        """UPDATE wb_conflict_session SET repo_lock_held=0,repo_lock_oid=?,
           repo_lock_remote_version=?,repo_lock_version=repo_lock_version+1,
           repo_lock_cli_path='',
           status=CASE WHEN pr_state='merged' THEN status ELSE 'failed' END,
           last_error=?,updated=? WHERE id=? AND repo_lock_version=?""",
        (
            next_oid,
            next_remote_version,
            reason,
            now(),
            sid,
            version,
        ),
    )
    if changed.rowcount:
        audit(db, sid, "仓库锁失效", version + 1, reason, actor, previous_version=version)
    else:
        sqlite_runtime.release_write_transaction(db, "处理仓库锁失效竞争")


def expire_if_needed(db, s):
    if s["repo_lock_held"] and expired(s["repo_lock_renewed"]):
        sqlite_runtime.release_write_transaction(db, "核对仓库锁有效期")
        try:
            workspace = github_pr._workspace(
                s["repo_root"], require_upstream=True,
            )
            info = inspect(workspace)
        except (
            github_pr.GitHubError, remote.LockError, git_tree.GitError,
            RuntimeError, OSError,
        ):
            info = None
        if (info and info.get("session_id") == s["id"]
                and _int(info.get("version")) == remote_version(s)
                and not info.get("lost")):
            with sqlite_runtime.short_transaction(db, "恢复仓库锁续期记录"):
                changed = db.execute(
                    """UPDATE wb_conflict_session
                       SET repo_lock_oid=?,repo_lock_renewed=?,repo_lock_phase=?,
                           repo_lock_remote_version=?
                       WHERE id=? AND repo_lock_version=? AND repo_lock_held=1""",
                    (
                        info["oid"],
                        info.get("renewed") or s.get("repo_lock_renewed") or "",
                        info.get("phase") or s.get("repo_lock_phase") or "",
                        _int(info.get("version")),
                        s["id"],
                        s["repo_lock_version"],
                    ),
                )
            if changed.rowcount:
                return False
        with mutex(s["id"]):
            current = row(db, s["id"])
            if current["repo_lock_held"] and expired(current["repo_lock_renewed"]):
                invalidate(db, current, "仓库锁超时未续期，已失联，请重新处理。", clear=False)


def release(db, workspace, sid, version, reason):
    with mutex(sid):
        s = row(db, sid)
        if not s or _int(version) != _int(s.get("repo_lock_version")):
            return False
        if (not s.get("repo_lock_oid") and not s.get("repo_lock_held")
                and not _int(s.get("repo_lock_remote_version"))):
            return False
        expected_remote_version = remote_version(s)
        sqlite_runtime.release_write_transaction(db, "释放远端仓库锁")
        try:
            outcome = remote.release_if_owned(
                workspace, sid, expected_remote_version,
            )
        except (remote.LockError, git_tree.GitError) as exc:
            audit(db, sid, "释放仓库锁失败", version, str(exc))
            if s["pr_state"] == "merged":
                raise remote.LockError(f"PR 已合并，仓库锁释放失败：{exc}", 502) from exc
            raise
        status = outcome.get("status")
        if status in ("released", "missing"):
            with sqlite_runtime.short_transaction(db, "记录仓库锁释放"):
                db.execute(
                    """UPDATE wb_conflict_session SET repo_lock_held=0,repo_lock_oid='',
                       repo_lock_remote_version=0,repo_lock_cli_path=''
                       WHERE id=? AND repo_lock_version=?""",
                    (sid, version),
                )
            if status == "released":
                audit(db, sid, "已释放仓库锁", version, reason)
            else:
                audit(db, sid, "远端仓库锁已不存在，已清理本地记录", version, reason)
            return True
        owner = outcome.get("owner")
        message = (
            f"仓库锁已失效：当前由 {_owner_text(owner)} 持有或版本已变化，"
            "释放请求未删除远端锁。"
        )
        if s.get("repo_lock_held"):
            invalidate(db, s, message, clear=True)
        else:
            with sqlite_runtime.short_transaction(db, "清理本地仓库锁记录"):
                db.execute(
                    """UPDATE wb_conflict_session SET repo_lock_oid='',
                       repo_lock_remote_version=0,repo_lock_cli_path=''
                       WHERE id=? AND repo_lock_version=?""",
                    (sid, version),
                )
            audit(db, sid, "清理本地仓库锁记录", version, message)
        return False


def manual(db, workspace, sid, action, *, takeover_oid="", version=None):
    if not action.confirm or not action.reason.strip() or not action.actor.strip():
        raise remote.LockError("请填写操作者和原因并二次确认。", 422)
    sqlite_runtime.release_write_transaction(db, "手动操作仓库锁")
    info = inspect(workspace)
    if not info or action.oid != info["oid"]:
        raise remote.LockError("锁已变化，请刷新后重新确认。")
    holder = info["session_id"]
    with mutex(holder):
        local = db.execute(
            "SELECT * FROM wb_conflict_session WHERE id=?", (holder,),
        ).fetchone()
        if not info["lost"] and (
                holder != sid or not local or takeover_oid
                or info["phase"] != "冲突处理"):
            raise remote.LockError("仅可操作失联锁或手动释放本机冲突处理阶段的锁。")
        title = "手动接管仓库锁" if takeover_oid else "手动释放仓库锁"
        sqlite_runtime.release_write_transaction(db, "手动操作仓库锁")
        remote.replace(workspace, action.oid, takeover_oid)
        if local and (holder != sid or not takeover_oid):
            invalidate(db, dict(local), title + "，请重新处理。", clear=True, actor=action.actor)
        audit(db, sid, title, version or int(info.get("version", 0)) + 1, action.reason, action.actor,
              previous_session=holder, previous_oid=action.oid)


def release_orphan(db, workspace, action):
    """Release an expired repo lock without requiring its owning session to exist."""
    if not action.confirm or not action.reason.strip() or not action.actor.strip():
        raise remote.LockError("请填写操作者和原因并二次确认。", 422)
    sqlite_runtime.release_write_transaction(db, "释放失联仓库锁")
    info = inspect(workspace)
    if not info or info.get("oid") != action.oid:
        raise remote.LockError("锁已变化，请刷新后重新确认。")
    if not info.get("lost"):
        raise remote.LockError("该仓库锁仍在有效期内，不能从仓库锁入口释放。")
    holder = info.get("session_id") or ""
    with mutex(holder or "repo-lock"):
        current = inspect(workspace)
        if not current or current.get("oid") != action.oid:
            raise remote.LockError("锁已变化，请刷新后重新确认。")
        if not current.get("lost"):
            raise remote.LockError("该仓库锁仍在有效期内，不能从仓库锁入口释放。")
        local = db.execute(
            "SELECT * FROM wb_conflict_session WHERE id=?", (holder,),
        ).fetchone() if holder else None
        sqlite_runtime.release_write_transaction(db, "释放失联仓库锁")
        remote.replace(workspace, action.oid, "")
        if local and (
                local["repo_lock_held"] or local["repo_lock_oid"]
                or local["repo_lock_remote_version"]):
            invalidate(
                db, dict(local), "远端失联仓库锁已由仓库锁入口手动释放。",
                clear=True, actor=action.actor,
            )
        audit(
            db, holder or "repo-lock", "手动释放失联仓库锁",
            int(current.get("version", 0)) + 1, action.reason, action.actor,
            previous_session=holder, previous_oid=action.oid,
        )


class Lease:
    def __init__(self, connect, workspace, session, *, version=None):
        self.connect = connect
        self.workspace = workspace
        self.sid = session["id"]
        self.version = version if version is not None else max(
            session["repo_lock_version"] + 1, time.time_ns() // 1_000_000,
        )
        self.acquired = None
        self.stop = threading.Event()

    def acquire(self, db, phase, takeover=None):
        sid = self.sid
        with mutex(sid):
            sqlite_runtime.release_write_transaction(db, "获取远端仓库锁")
            s = row(db, sid)
            if s["repo_lock_oid"] and not takeover:
                if s.get("repo_lock_held"):
                    raise remote.LockError("当前会话仍有关联的仓库锁，请先检查并释放。")
                try:
                    existing = inspect(self.workspace)
                except (remote.LockError, git_tree.GitError) as exc:
                    raise remote.LockError(
                        "当前会话仍有待核对的仓库锁记录，但无法确认远端锁状态。"
                        f"请先检查并释放现有记录：{exc}"
                    ) from exc
                if existing and existing.get("session_id") == sid:
                    if (_int(existing.get("version")) == remote_version(s)
                            and not existing.get("lost")
                            and self.version == _int(s.get("repo_lock_version"))):
                        acquired = (
                            s.get("repo_lock_acquired")
                            or existing.get("acquired") or now()
                        )
                        self.acquired = acquired
                        with sqlite_runtime.short_transaction(db, "恢复本会话仓库锁"):
                            db.execute(
                                """UPDATE wb_conflict_session
                                   SET repo_lock_oid=?,repo_lock_renewed=?,
                                       repo_lock_phase=?,repo_lock_remote_version=?,
                                       repo_lock_acquired=?,repo_lock_held=1
                                   WHERE id=? AND repo_lock_version=?""",
                                (
                                    existing["oid"],
                                    existing.get("renewed")
                                    or s.get("repo_lock_renewed") or "",
                                    existing.get("phase")
                                    or s.get("repo_lock_phase") or "",
                                    _int(existing.get("version")),
                                    acquired,
                                    sid,
                                    self.version,
                                ),
                            )
                        audit(
                            db, sid, "已恢复本会话仓库锁", self.version,
                            f"远端锁仍由当前会话持有（{_owner_text(existing)}）。",
                        )
                        return
                    raise remote.LockError(
                        f"当前会话仍关联仓库锁（{_owner_text(existing)}），"
                        "请先检查并释放，再重新获取。"
                    )
                with sqlite_runtime.short_transaction(db, "清理失效的仓库锁候选记录"):
                    db.execute(
                        """UPDATE wb_conflict_session SET repo_lock_oid='',
                           repo_lock_remote_version=0,repo_lock_cli_path=''
                           WHERE id=? AND repo_lock_version=? AND repo_lock_held=0""",
                        (sid, s["repo_lock_version"]),
                    )
                s = row(db, sid)
            if takeover:
                info = inspect(self.workspace)
                if not info or not info["lost"] or info["oid"] != takeover.oid:
                    raise remote.LockError("仓库锁已变化，请刷新后重新确认。")
                self.version = max(self.version, int(info.get("version", 0)) + 1)
            stamp = self.acquired = now()
            s.update(repo_lock_version=self.version, repo_lock_phase=phase,
                     repo_lock_remote_version=self.version,
                     repo_lock_acquired=stamp, repo_lock_renewed=stamp)
            sqlite_runtime.release_write_transaction(db, "获取远端仓库锁")
            owner = remote.new_owner(self.workspace["path"], sid, s["pr_number"], metadata(s))
            # Keep the candidate for recovery even if the push response is lost.
            with sqlite_runtime.short_transaction(db, "保存仓库锁候选记录"):
                db.execute(
                    """UPDATE wb_conflict_session SET repo_lock_repo=?,repo_lock_oid=?,
                       repo_lock_version=?,repo_lock_remote_version=?,repo_lock_phase=?,
                       repo_lock_acquired=?,repo_lock_renewed=?
                       WHERE id=?""",
                    (
                        self.workspace["base"]["full_name"].casefold(), owner,
                        self.version, self.version, phase, stamp, stamp, sid,
                    ),
                )
            if takeover:
                manual(db, self.workspace, sid, takeover, takeover_oid=owner, version=self.version)
            else:
                try:
                    remote.acquire(self.workspace, owner)
                except remote.LockNotAcquired as exc:
                    try:
                        latest = inspect(self.workspace)
                    except (remote.LockError, git_tree.GitError):
                        raise exc
                    if (latest and latest.get("session_id") == sid
                            and _int(latest.get("version")) == self.version
                            and not latest.get("lost")):
                        with sqlite_runtime.short_transaction(db, "恢复已取得的仓库锁"):
                            db.execute(
                                """UPDATE wb_conflict_session
                                   SET repo_lock_oid=?,repo_lock_renewed=?,
                                       repo_lock_phase=?,repo_lock_remote_version=?,
                                       repo_lock_held=1
                                   WHERE id=? AND repo_lock_version=?""",
                                (
                                    latest["oid"],
                                    latest.get("renewed") or stamp,
                                    latest.get("phase") or phase,
                                    self.version,
                                    sid,
                                    self.version,
                                ),
                            )
                        audit(
                            db, sid, "已取得远端仓库锁", self.version,
                            f"{phase}（核对到远端锁已由本次操作写入）",
                        )
                        return
                    if latest and latest.get("session_id") == sid:
                        raise remote.LockError(
                            f"当前会话仍关联仓库锁（{_owner_text(latest)}），"
                            "不能重复获取。"
                        ) from exc
                    with sqlite_runtime.short_transaction(db, "清理未取得的仓库锁候选记录"):
                        db.execute(
                            """UPDATE wb_conflict_session SET repo_lock_oid='',
                               repo_lock_remote_version=0,repo_lock_cli_path=''
                               WHERE id=? AND repo_lock_version=? AND repo_lock_held=0""",
                            (sid, self.version),
                        )
                    if latest:
                        if latest.get("lost"):
                            raise remote.LockNotAcquired(
                                "该仓库存在已失联的持锁会话："
                                f"{_owner_text(latest)}。"
                                "请在冲突合并页的「仓库锁」入口手动释放后重试。"
                            ) from exc
                        raise remote.LockNotAcquired(
                            "该仓库已有冲突处理会话持锁："
                            f"{_owner_text(latest)}。请等待处理或合并阶段结束后重试。"
                        ) from exc
                    raise
            with sqlite_runtime.short_transaction(db, "确认已取得仓库锁"):
                db.execute(
                    "UPDATE wb_conflict_session SET repo_lock_held=1 WHERE id=?",
                    (sid,),
                )
            audit(db, sid, "已取得远端仓库锁", self.version, phase)

    def renew(self, db, phase=None, *, expected_oid=None):
        with mutex(self.sid):
            s = self.check(db)
            if expected_oid and s["repo_lock_oid"] != expected_oid:
                raise remote.LockError("锁引用已变化，请刷新后重试。")
            s.update(repo_lock_renewed=now(), repo_lock_phase=phase or s["repo_lock_phase"])
            sqlite_runtime.release_write_transaction(db, "续期远端仓库锁")
            oid = remote.new_owner(self.workspace["path"], self.sid, s["pr_number"], metadata(s))
            remote.replace(self.workspace, s["repo_lock_oid"], oid)
            with sqlite_runtime.short_transaction(db, "保存仓库锁续期记录"):
                changed = db.execute(
                    """UPDATE wb_conflict_session SET repo_lock_oid=?,repo_lock_renewed=?,
                       repo_lock_phase=?,repo_lock_remote_version=?
                       WHERE id=? AND repo_lock_version=? AND repo_lock_held=1""",
                    (
                        oid, s["repo_lock_renewed"], s["repo_lock_phase"],
                        self.version, self.sid, self.version,
                    ),
                )
                if not changed.rowcount:
                    raise remote.LockError(
                        "仓库锁状态在续期期间发生变化，请重新校验。"
                    )

    def check(self, db):
        with mutex(self.sid):
            return check(db, self.workspace, self.sid, self.version)

    def heartbeat(self):
        delay = INTERVAL
        backoff = min(HEARTBEAT_BACKOFF, max(INTERVAL, 0.01))
        max_backoff = min(HEARTBEAT_MAX_BACKOFF, max(INTERVAL, 0.01))
        while not self.stop.wait(delay):
            try:
                with self.connect() as db:
                    self.renew(db)
            except sqlite3.Error as exc:
                delay = backoff
                backoff = min(max(backoff * 2, backoff), max_backoff)
                _LOGGER.warning(
                    "仓库锁心跳续期遇到 SQLite 异常，会话 %s v%s，%.2f 秒后重试：%s",
                    self.sid, self.version, delay, exc,
                )
                continue
            except (remote.LockError, git_tree.GitError) as exc:
                _LOGGER.warning(
                    "仓库锁心跳续期失败，会话 %s v%s：%s",
                    self.sid, self.version, exc,
                )
                try:
                    with self.connect() as db, mutex(self.sid):
                        s = row(db, self.sid)
                        if s["repo_lock_held"] and s["repo_lock_version"] == self.version:
                            invalidate(db, s, f"仓库锁续期失败，已失联：{exc}", clear=False)
                except sqlite3.Error as db_exc:
                    delay = backoff
                    backoff = min(max(backoff * 2, backoff), max_backoff)
                    _LOGGER.warning(
                        "记录仓库锁心跳失败时 SQLite 仍不可用，会话 %s v%s，"
                        "%.2f 秒后重试：%s",
                        self.sid, self.version, delay, db_exc,
                    )
                    continue
                return
            delay = INTERVAL
            backoff = min(HEARTBEAT_BACKOFF, max(INTERVAL, 0.01))

    @contextmanager
    def holding(self, db, phase, takeover=None):
        thread = threading.Thread(target=self.heartbeat, daemon=True)
        try:
            self.acquire(db, phase, takeover)
            thread.start()
            yield self
        finally:
            self.stop.set()
            if thread.ident is not None:
                thread.join()
            # A timed-out local lease is fenced but its old ref may still need cleanup.
            s = row(db, self.sid)
            fenced = not s["repo_lock_held"] and self.acquired == s["repo_lock_acquired"]
            if (s["repo_lock_oid"] or s.get("repo_lock_remote_version")) and (
                    self.version == s["repo_lock_version"] or fenced):
                release(db, self.workspace, self.sid, s["repo_lock_version"], phase + "结束")
