"""Lease regressions use a bare local repository and an in-process CLI stub."""
import json
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import conflict_agent
import conflict_lease
import conflict_repo_lock
import github_pr
import sqlite_runtime
from test_conflict_resolution import (
    _advance_base, _awaiting, _client, _git, _repo, _requirement, _verified, requirement_lock_remote,
)


@pytest.fixture
def flow(tmp_path, monkeypatch, requirement_lock_remote):
    client = _client(tmp_path)
    root, wt = _repo(tmp_path)
    req = _requirement(client, root, wt)
    prefix = "/api/workbench/conflict-agents"
    sid = client.post(f"{prefix}/from-requirement/{req}").json()["session"]["id"]
    client.app.state.workbench_scheduler.enqueue = lambda **kwargs: kwargs["runner"]()
    monkeypatch.setattr(conflict_agent, "_build_env_overrides", lambda *args: {})
    return SimpleNamespace(client=client, root=root, wt=wt, sid=sid, remote=requirement_lock_remote,
                           url=f"{prefix}/sessions/{sid}", workspace=github_pr._workspace(root))


def test_acceptance_rejects_missing_and_changed_main(flow, monkeypatch):
    f = flow
    _awaiting(f.client, f.sid)
    monkeypatch.setattr(github_pr, "merge_pull", lambda *a, **kw: pytest.fail("stale acceptance"))
    for missing in ("report", "base"):
        if missing == "base":
            with f.client.app.state.connect() as db:
                conflict_agent.triage.save(db, f.sid, {"status": "passed", "tests": []})
        rejected = f.client.post(f.url + "/accept", json={})
        assert rejected.status_code == 409 and "重新处理" in rejected.text
    _verified(f.client, f.sid, f.root, f.remote)
    _git(f.root, "commit", "--allow-empty", "-m", "main advanced")
    _git(f.root, "push", str(f.remote), "main")
    rejected = f.client.post(f.url + "/accept", json={})
    assert rejected.status_code == 409 and "main 已变化" in rejected.text
    assert not conflict_repo_lock.current(f.workspace)
    assert f.client.get(f.url).json()["session"]["status"] == "failed"


@pytest.mark.parametrize("operation", ["release", "cancel"])
def test_interrupted_cli_cannot_write_back_or_publish(flow, monkeypatch, operation):
    f = flow
    _advance_base(f.root)
    called = []
    monkeypatch.setattr(conflict_agent.triage, "commit", lambda *a, **kw: pytest.fail("old writer"))

    def cli(**kwargs):
        path = Path(kwargs["worktree_path"])
        assert path != f.wt and not conflict_agent.triage._git(path, "remote").strip()
        (path / "README.md").write_text("stale edit", encoding="utf-8")
        _git(path, "add", "README.md")
        if operation == "cancel":
            assert f.client.post(f.url + "/cancel").is_success
        else:
            info = f.client.get(f.url + "/lock").json()["lock"]
            token = {"oid": info["oid"], "version": info["version"]}
            renewed = f.client.post(f.url + "/lock/renew", json=token).json()["lock"]
            assert renewed["version"] == info["version"] and renewed["oid"] != info["oid"]
            assert f.client.post(f.url + "/lock/renew", json=token).status_code == 409
            action = dict(actor="管理员", reason="旧进程失联", oid=renewed["oid"])
            assert f.client.post(f.url + "/lock/release", json=action).status_code == 422
            result = f.client.post(f.url + "/lock/release", json=dict(action, confirm=True))
            assert result.json()["session"]["repo_lock_version"] > info["version"]
            assert f.client.post(f.url + "/lock/renew", json=token).status_code == 409
        called.append(True)
        return SimpleNamespace(ok=True, status="completed", text="保留诊断", error="")

    monkeypatch.setattr(conflict_agent, "run_cli_harness", cli)
    f.client.post(f.url + "/lock/acquire", json={}).raise_for_status()
    data = f.client.get(f.url).json()
    assert called, data["session"]["last_error"]
    assert data["session"]["status"] == ("cancelled" if operation == "cancel" else "failed")
    if operation == "cancel":
        assert data["session"]["last_output"] == "保留诊断"
    else:
        event = next(e for e in data["events"] if e["title"] == "手动释放仓库锁")
        assert json.loads(event["data"])["actor"] == "管理员" and event["created"]
    assert (f.wt / "README.md").read_text(encoding="utf-8") == "updated base\n"
    assert not conflict_repo_lock.current(f.workspace)
    assert f.client.post(f.url + "/accept", json={}).status_code == 409


def test_takeover_replaces_only_observed_expired_owner(flow, monkeypatch):
    f = flow
    _advance_base(f.root)
    old = conflict_repo_lock.new_owner(f.root, "old", 9, {
        "session_id": "old", "pr": 9, "version": 5, "phase": "冲突处理",
        "renewed": "2020-01-01T00:00:00+00:00",
    })
    conflict_repo_lock.acquire(f.workspace, old)
    info = f.client.get(f.url + "/lock").json()["lock"]
    assert info["lost"] and info["pr"] == 9
    seen = []

    def cli(**kwargs):
        seen.append(conflict_lease.inspect(f.workspace))
        conflict_repo_lock.release_after_merge(f.workspace, old)
        assert conflict_repo_lock.current(f.workspace) == seen[0]["oid"]
        return SimpleNamespace(ok=False, status="failed", text="代理诊断", error="运行失败")

    monkeypatch.setattr(conflict_agent, "run_cli_harness", cli)
    action = dict(actor="A", reason="失联", confirm=True, oid=old)
    assert f.client.post(f.url + "/lock/takeover", json=action).status_code == 202
    data = f.client.get(f.url).json()
    assert seen and seen[0]["version"] > 5 and seen[0]["session_id"] == f.sid
    assert data["session"]["last_output"] == "代理诊断"
    assert any(e["title"] == "手动接管仓库锁" for e in data["events"])
    assert not conflict_repo_lock.current(f.workspace)


def test_restart_releases_abandoned_local_lock(flow, tmp_path):
    f = flow
    with f.client.app.state.connect() as db:
        lease = conflict_lease.Lease(f.client.app.state.connect, f.workspace, conflict_lease.row(db, f.sid))
        lease.acquire(db, "冲突处理")
    assert conflict_repo_lock.current(f.workspace)
    restarted = _client(tmp_path)
    assert not conflict_repo_lock.current(f.workspace)
    assert any("服务重启" in e["detail"] for e in restarted.get(f.url).json()["events"])


def test_heartbeat_and_timeout_fence_old_worker(flow, monkeypatch):
    f = flow
    renewed = threading.Event()
    original = conflict_lease.Lease.renew

    def observe(self, db, **kwargs):
        original(self, db, **kwargs)
        renewed.set()

    monkeypatch.setattr(conflict_lease, "INTERVAL", .1)
    monkeypatch.setattr(conflict_lease.Lease, "renew", observe)
    with f.client.app.state.connect() as db:
        lease = conflict_lease.Lease(f.client.app.state.connect, f.workspace, conflict_lease.row(db, f.sid))
        with lease.holding(db, "冲突处理"):
            assert renewed.wait(10)
            lease.stop.set()
            with conflict_lease.mutex(f.sid):
                current = lease.check(db)
                assert current["repo_lock_acquired"] < current["repo_lock_renewed"]
                # A stale local timestamp must not invalidate a still-valid
                # remote renewal owned by the same session and version.
                db.execute("UPDATE wb_conflict_session SET repo_lock_renewed=? WHERE id=?",
                           ("2020-01-01T00:00:00+00:00", f.sid))
                db.commit()
                recovered = conflict_agent._session(db, f.sid)
                assert not recovered["lock"]["lost"]
                assert recovered["repo_lock_oid"] == conflict_repo_lock.current(f.workspace)

                # Once the remote lock is also expired, the old worker is fenced.
                owner = conflict_repo_lock.current(f.workspace)
                info = conflict_repo_lock.describe(f.workspace, owner)
                expired_owner = conflict_repo_lock.new_owner(
                    f.root, f.sid, info["pr"], {
                        **info, "renewed": "2020-01-01T00:00:00+00:00",
                    },
                )
                conflict_repo_lock.replace(f.workspace, owner, expired_owner)
                db.execute(
                    "UPDATE wb_conflict_session SET repo_lock_renewed=? WHERE id=?",
                    ("2020-01-01T00:00:00+00:00", f.sid),
                )
                db.commit()
                assert conflict_agent._session(db, f.sid)["lock"]["lost"]
                with pytest.raises(conflict_repo_lock.LockError):
                    lease.renew(db)
    assert not conflict_repo_lock.current(f.workspace)
    assert any(e["title"] == "仓库锁失效" for e in f.client.get(f.url).json()["events"])


def test_deepseek_checks_lease_before_file_tools(flow, monkeypatch):
    import deepseek_cli

    f = flow
    _advance_base(f.root)
    checked = []

    def model_stub(model, key, messages, sandbox, **kwargs):
        assert sandbox.edit_file("README.md", "updated base", "isolated")["ok"]
        f.client.post(f.url + "/cancel").raise_for_status()
        with pytest.raises(ValueError, match="仓库锁"):
            sandbox.write_file("README.md", "stale")
        checked.append(True)
        return SimpleNamespace(ok=True, text="done")

    def cli(**kwargs):
        with monkeypatch.context() as env:
            env.chdir(kwargs["worktree_path"])
            env.setenv("FP_CONFLICT_VERSION", kwargs["env_overrides"]["FP_CONFLICT_VERSION"])
            env.setattr(deepseek_cli, "connect", f.client.app.state.connect)
            env.setattr(deepseek_cli.harness, "run_api_harness", model_stub)
            with pytest.raises(ValueError, match="仓库锁"):
                deepseek_cli.run_conflict("", "", "", f.sid, "turn", "code")
        return SimpleNamespace(ok=False, status="cancelled", text="停止", error="取消")

    monkeypatch.setattr(conflict_agent, "run_cli_harness", cli)
    f.client.post(f.url + "/run", json={"cli_id": "flowpilot-deepseek"}).raise_for_status()
    assert checked, f.client.get(f.url).json()["session"]["last_error"]
    assert (f.wt / "README.md").read_text(encoding="utf-8") == "updated base\n"


def test_revocation_during_acceptance_blocks_final_merge(flow, monkeypatch):
    f = flow
    _verified(f.client, f.sid, f.root, f.remote)
    successor = conflict_repo_lock.new_owner(f.root, "successor", 10)

    def before_put(conn, number, body, *, conflict_guard, conflict_repo):
        owner = conflict_repo_lock.current(f.workspace)
        conflict_repo_lock.replace(f.workspace, owner, successor)
        conflict_guard()
        pytest.fail("revoked merge reached PUT")

    monkeypatch.setattr(github_pr, "merge_pull", before_put)
    response = f.client.post(f.url + "/accept", json={})
    assert response.status_code == 409 and "仓库锁已失效" in response.text
    assert conflict_repo_lock.current(f.workspace) == successor
    assert f.client.get(f.url).json()["session"]["status"] == "failed"


def test_release_failure_after_merge_keeps_merged_state(flow, monkeypatch):
    f = flow
    _verified(f.client, f.sid, f.root, f.remote)
    monkeypatch.setattr(github_pr, "merge_pull", lambda *a, **k: {"merged": True})

    def reject(*args):
        raise conflict_repo_lock.LockError("模拟远端拒绝删除", 502)

    with monkeypatch.context() as patch:
        patch.setattr(conflict_repo_lock, "release_if_owned", reject)
        response = f.client.post(f.url + "/accept", json={})
        assert response.status_code == 502 and "PR 已合并" in response.text
    monkeypatch.setattr(conflict_lease, "TIMEOUT", 0)
    lock = f.client.get(f.url + "/lock").json()["lock"]
    action = dict(actor="A", reason="重试释放", confirm=True, oid=lock["oid"])
    state = f.client.post(f.url + "/lock/release", json=action).json()["session"]
    assert state["pr_state"] == "merged" and state["status"] == "completed"
    assert not conflict_repo_lock.current(f.workspace)


class _FlakyCommitConnection:
    """Proxy a real SQLite connection and fail the next commit once."""

    def __init__(self, connection):
        self._connection = connection
        self.fail_next_commit = True

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def commit(self):
        if self.fail_next_commit:
            self.fail_next_commit = False
            raise sqlite3.OperationalError("database is locked")
        return self._connection.commit()


def test_renewal_remote_success_local_commit_failure_recovers(flow):
    f = flow
    raw_cm = f.client.app.state.connect()
    raw = raw_cm.__enter__()
    try:
        lease = conflict_lease.Lease(
            f.client.app.state.connect, f.workspace,
            conflict_lease.row(raw, f.sid),
        )
        lease.acquire(raw, "冲突处理")
        old_oid = conflict_lease.row(raw, f.sid)["repo_lock_oid"]
        old_renewed = conflict_lease.row(raw, f.sid)["repo_lock_renewed"]

        flaky = _FlakyCommitConnection(raw)
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            lease.renew(flaky, "推送")

        renewed_oid = conflict_repo_lock.current(f.workspace)
        assert renewed_oid and renewed_oid != old_oid
        stale = conflict_lease.row(raw, f.sid)
        assert stale["repo_lock_oid"] == old_oid
        assert stale["repo_lock_renewed"] == old_renewed
        assert not raw.in_transaction

        healed = lease.check(raw)
        assert healed["repo_lock_oid"] == renewed_oid
        assert healed["repo_lock_phase"] == "推送"
        assert healed["repo_lock_remote_version"] == lease.version
        assert not raw.in_transaction

        assert conflict_lease.release(
            raw, f.workspace, f.sid, lease.version, "续期恢复后释放",
        )
        assert not conflict_repo_lock.current(f.workspace)
        assert not raw.in_transaction
    finally:
        raw_cm.__exit__(None, None, None)


def test_release_deletes_remote_lock_after_same_version_oid_change(flow):
    f = flow
    raw_cm = f.client.app.state.connect()
    raw = raw_cm.__enter__()
    try:
        lease = conflict_lease.Lease(
            f.client.app.state.connect, f.workspace,
            conflict_lease.row(raw, f.sid),
        )
        lease.acquire(raw, "冲突处理")
        old_oid = conflict_repo_lock.current(f.workspace)
        renewed_owner = conflict_repo_lock.new_owner(
            f.root, f.sid, 42, {
                "session_id": f.sid, "pr": 42, "phase": "验收合并",
                "acquired": lease.acquired, "renewed": conflict_lease.now(),
                "version": lease.version,
            },
        )
        conflict_repo_lock.replace(f.workspace, old_oid, renewed_owner)
        assert conflict_repo_lock.current(f.workspace) == renewed_owner

        assert conflict_lease.release(
            raw, f.workspace, f.sid, lease.version, "按身份释放",
        )
        assert not conflict_repo_lock.current(f.workspace)
        assert conflict_lease.row(raw, f.sid)["repo_lock_oid"] == ""
        assert not raw.in_transaction
    finally:
        raw_cm.__exit__(None, None, None)


def test_foreign_and_other_version_locks_are_not_released(flow):
    f = flow
    raw_cm = f.client.app.state.connect()
    raw = raw_cm.__enter__()
    try:
        lease = conflict_lease.Lease(
            f.client.app.state.connect, f.workspace,
            conflict_lease.row(raw, f.sid),
        )
        lease.acquire(raw, "冲突处理")
        current = conflict_repo_lock.current(f.workspace)
        foreign = conflict_repo_lock.new_owner(
            f.root, "other-session", 99, {
                "session_id": "other-session", "pr": 99, "phase": "推送",
                "acquired": conflict_lease.now(),
                "renewed": conflict_lease.now(), "version": 7,
            },
        )
        conflict_repo_lock.replace(f.workspace, current, foreign)
        with pytest.raises(conflict_repo_lock.LockError) as error:
            lease.check(raw)
        message = str(error.value)
        assert "other-session" in message and "PR #99" in message
        assert "推送" in message and "v7" in message
        assert conflict_lease.release(
            raw, f.workspace, f.sid, lease.version, "不应删除外部锁",
        ) is False
        assert conflict_repo_lock.current(f.workspace) == foreign
    finally:
        raw_cm.__exit__(None, None, None)


def test_same_session_other_version_lock_is_not_released(flow):
    f = flow
    raw_cm = f.client.app.state.connect()
    raw = raw_cm.__enter__()
    try:
        lease = conflict_lease.Lease(
            f.client.app.state.connect, f.workspace,
            conflict_lease.row(raw, f.sid),
        )
        lease.acquire(raw, "冲突处理")
        current = conflict_repo_lock.current(f.workspace)
        successor = conflict_repo_lock.new_owner(
            f.root, f.sid, 42, {
                "session_id": f.sid, "pr": 42, "phase": "验收合并",
                "acquired": conflict_lease.now(),
                "renewed": conflict_lease.now(), "version": lease.version + 1,
            },
        )
        conflict_repo_lock.replace(f.workspace, current, successor)
        assert conflict_lease.release(
            raw, f.workspace, f.sid, lease.version, "版本不同不得释放",
        ) is False
        assert conflict_repo_lock.current(f.workspace) == successor
    finally:
        raw_cm.__exit__(None, None, None)


def test_restart_cleans_orphan_lock_with_stale_local_oid(flow, tmp_path):
    f = flow
    raw_cm = f.client.app.state.connect()
    raw = raw_cm.__enter__()
    try:
        lease = conflict_lease.Lease(
            f.client.app.state.connect, f.workspace,
            conflict_lease.row(raw, f.sid),
        )
        lease.acquire(raw, "冲突处理")
        current = conflict_repo_lock.current(f.workspace)
        renewed_owner = conflict_repo_lock.new_owner(
            f.root, f.sid, 42, {
                "session_id": f.sid, "pr": 42, "phase": "推送",
                "acquired": lease.acquired, "renewed": conflict_lease.now(),
                "version": lease.version,
            },
        )
        conflict_repo_lock.replace(f.workspace, current, renewed_owner)
        assert conflict_lease.row(raw, f.sid)["repo_lock_oid"] != renewed_owner
    finally:
        raw_cm.__exit__(None, None, None)

    restarted = _client(tmp_path)
    assert not conflict_repo_lock.current(f.workspace)
    assert any(
        "服务重启" in event["detail"]
        for event in restarted.get(f.url).json()["events"]
    )


def test_session_query_cleans_orphan_lock_after_executor_exit(flow):
    f = flow
    with f.client.app.state.connect() as db:
        lease = conflict_lease.Lease(
            f.client.app.state.connect, f.workspace,
            conflict_lease.row(db, f.sid), version=88,
        )
        lease.acquire(db, "冲突处理")
        current = conflict_repo_lock.current(f.workspace)
        renewed_owner = conflict_repo_lock.new_owner(
            f.root, f.sid, 42, {
                "session_id": f.sid, "pr": 42, "phase": "推送",
                "acquired": lease.acquired, "renewed": conflict_lease.now(),
                "version": lease.version,
            },
        )
        conflict_repo_lock.replace(f.workspace, current, renewed_owner)
        assert conflict_lease.row(db, f.sid)["repo_lock_oid"] != renewed_owner
        db.execute(
            "UPDATE wb_conflict_session SET status='running' WHERE id=?",
            (f.sid,),
        )
        db.commit()

    data = f.client.get(f.url).json()
    assert not conflict_repo_lock.current(f.workspace)
    assert data["session"]["status"] == "failed"
    assert data["session"]["repo_lock_oid"] == ""
    assert any(
        "原执行进程已退出" in event["detail"]
        for event in data["events"]
    )


def test_run_retry_reconciles_orphan_lock_before_scheduling(flow):
    f = flow
    with f.client.app.state.connect() as db:
        lease = conflict_lease.Lease(
            f.client.app.state.connect, f.workspace,
            conflict_lease.row(db, f.sid), version=89,
        )
        lease.acquire(db, "冲突处理")
    assert conflict_repo_lock.current(f.workspace)
    queued = []
    f.client.app.state.workbench_scheduler.enqueue = (
        lambda **kwargs: queued.append(kwargs) or {"id": "queued"}
    )
    try:
        response = f.client.post(f.url + "/lock/acquire", json={})
        assert response.status_code == 202, response.text
        assert not conflict_repo_lock.current(f.workspace)
        assert queued
        session = f.client.get(f.url).json()["session"]
        assert session["status"] == "queued"
        assert not session["repo_lock_oid"]
    finally:
        with conflict_agent._ACTIVE_LOCK:
            conflict_agent._ACTIVE_RUNS.pop(f.sid, None)


def test_manual_release_uses_remote_oid_and_keeps_audit(flow):
    f = flow
    raw_cm = f.client.app.state.connect()
    raw = raw_cm.__enter__()
    try:
        lease = conflict_lease.Lease(
            f.client.app.state.connect, f.workspace,
            conflict_lease.row(raw, f.sid),
        )
        lease.acquire(raw, "冲突处理")
        current = conflict_repo_lock.current(f.workspace)
        expired_owner = conflict_repo_lock.new_owner(
            f.root, f.sid, 42, {
                "session_id": f.sid, "pr": 42, "phase": "推送",
                "acquired": lease.acquired,
                "renewed": "2020-01-01T00:00:00+00:00",
                "version": lease.version,
            },
        )
        conflict_repo_lock.replace(f.workspace, current, expired_owner)
        assert conflict_lease.row(raw, f.sid)["repo_lock_oid"] != expired_owner
    finally:
        raw_cm.__exit__(None, None, None)

    action = {
        "actor": "管理员", "reason": "清理失联锁",
        "oid": expired_owner, "confirm": True,
    }
    unconfirmed = f.client.post(
        f.url + "/lock/release", json={**action, "confirm": False},
    )
    assert unconfirmed.status_code == 422
    released = f.client.post(f.url + "/lock/release", json=action)
    assert released.status_code == 200, released.text
    assert not conflict_repo_lock.current(f.workspace)
    events = f.client.get(f.url).json()["events"]
    event = next(item for item in events if item["title"] == "手动释放仓库锁")
    assert json.loads(event["data"])["actor"] == "管理员"


def test_repo_lock_releases_expired_orphan_after_session_deleted(flow):
    f = flow
    owner = conflict_repo_lock.new_owner(f.root, "deleted-session", 208, {
        "session_id": "deleted-session", "pr": 208, "phase": "验收合并",
        "acquired": "2020-01-01T00:00:00+00:00",
        "renewed": "2020-01-01T00:00:00+00:00", "version": 9,
    })
    conflict_repo_lock.acquire(f.workspace, owner)
    prefix = f.url.split("/sessions/", 1)[0]
    try:
        status = f.client.get(f"{prefix}/repo-lock", params={"repo": str(f.root)})
        assert status.status_code == 200, status.text
        lock = status.json()["lock"]
        assert lock["session_id"] == "deleted-session"
        assert lock["session_exists"] is False
        assert lock["lost"] is True
        action = {
            "repo": str(f.root), "oid": owner, "actor": "管理员",
            "reason": "清理已删除会话的失联锁", "confirm": True,
        }
        assert f.client.post(
            f"{prefix}/repo-lock/release", json={**action, "confirm": False},
        ).status_code == 422
        assert f.client.post(
            f"{prefix}/repo-lock/release", json={**action, "oid": "0" * 40},
        ).status_code == 409
        assert conflict_repo_lock.current(f.workspace) == owner
        released = f.client.post(f"{prefix}/repo-lock/release", json=action)
        assert released.status_code == 200, released.text
        assert released.json()["released"] is True
        assert released.json()["lock"] is None
        assert not conflict_repo_lock.current(f.workspace)
        with f.client.app.state.connect() as db:
            event = db.execute(
                "SELECT title,data FROM wb_conflict_event WHERE session_id=? "
                "ORDER BY created DESC LIMIT 1", ("deleted-session",),
            ).fetchone()
        assert event["title"] == "手动释放失联仓库锁"
        assert json.loads(event["data"])["actor"] == "管理员"
    finally:
        conflict_repo_lock.release_after_merge(f.workspace, owner)


def test_repo_lock_refuses_to_release_live_owner(flow):
    f = flow
    stamp = conflict_lease.now()
    owner = conflict_repo_lock.new_owner(f.root, "active-session", 208, {
        "session_id": "active-session", "pr": 208, "phase": "验收合并",
        "acquired": stamp, "renewed": stamp, "version": 10,
    })
    conflict_repo_lock.acquire(f.workspace, owner)
    prefix = f.url.split("/sessions/", 1)[0]
    try:
        status = f.client.get(f"{prefix}/repo-lock", params={"repo": str(f.root)})
        assert status.status_code == 200
        assert status.json()["lock"]["lost"] is False
        action = {
            "repo": str(f.root), "oid": owner, "actor": "管理员",
            "reason": "误释放检查", "confirm": True,
        }
        rejected = f.client.post(f"{prefix}/repo-lock/release", json=action)
        assert rejected.status_code == 409
        assert "有效期内" in rejected.text
        assert conflict_repo_lock.current(f.workspace) == owner
    finally:
        conflict_repo_lock.release_after_merge(f.workspace, owner)


def test_acquire_points_lost_owner_to_repo_lock_release(flow):
    f = flow
    owner = conflict_repo_lock.new_owner(f.root, "deleted-session", 208, {
        "session_id": "deleted-session", "pr": 208, "phase": "验收合并",
        "acquired": "2020-01-01T00:00:00+00:00",
        "renewed": "2020-01-01T00:00:00+00:00", "version": 11,
    })
    conflict_repo_lock.acquire(f.workspace, owner)
    try:
        with f.client.app.state.connect() as db:
            lease = conflict_lease.Lease(
                f.client.app.state.connect, f.workspace,
                conflict_lease.row(db, f.sid), version=12,
            )
            with pytest.raises(conflict_repo_lock.LockNotAcquired) as exc:
                lease.acquire(db, "冲突处理")
        assert "请等待处理" not in str(exc.value)
        assert "仓库锁" in str(exc.value) and "手动释放" in str(exc.value)
    finally:
        conflict_repo_lock.release_after_merge(f.workspace, owner)


def test_heartbeat_retries_sqlite_busy_with_backoff(monkeypatch, caplog):
    renewed = threading.Event()
    calls = []

    class FakeConnection:
        def __enter__(self):
            return object()

        def __exit__(self, *_args):
            return False

    lease = conflict_lease.Lease(
        lambda: FakeConnection(),
        {"path": Path("."), "base": {"full_name": "owner/repo"}},
        {"id": "session-busy", "repo_lock_version": 0},
    )
    monkeypatch.setattr(conflict_lease, "INTERVAL", 0.01)
    monkeypatch.setattr(conflict_lease, "HEARTBEAT_BACKOFF", 0.01)
    monkeypatch.setattr(conflict_lease, "HEARTBEAT_MAX_BACKOFF", 0.02)

    def flaky_renew(_db):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite_runtime.SQLiteBusyTimeout(
                "续期远端仓库锁", 5000,
                sqlite3.OperationalError("database is locked"),
            )
        renewed.set()
        lease.stop.set()

    monkeypatch.setattr(lease, "renew", flaky_renew)
    with caplog.at_level("WARNING", logger="flowpilot.conflict_lease"):
        thread = threading.Thread(target=lease.heartbeat)
        thread.start()
        assert renewed.wait(5)
        thread.join(5)
    assert not thread.is_alive()
    assert len(calls) >= 2
    assert "SQLite 异常" in caplog.text


def test_failed_acquire_clears_candidate_so_retry_is_not_self_blocked(flow):
    f = flow
    foreign = conflict_repo_lock.new_owner(
        f.root, "other-session", 99, {
            "session_id": "other-session", "pr": 99, "phase": "冲突处理",
            "acquired": conflict_lease.now(),
            "renewed": conflict_lease.now(), "version": 7,
        },
    )
    conflict_repo_lock.acquire(f.workspace, foreign)
    try:
        with f.client.app.state.connect() as db:
            lease = conflict_lease.Lease(
                f.client.app.state.connect, f.workspace,
                conflict_lease.row(db, f.sid), version=11,
            )
            with pytest.raises(conflict_repo_lock.LockNotAcquired, match="持锁"):
                lease.acquire(db, "冲突处理")
            stale = conflict_lease.row(db, f.sid)
            assert stale["repo_lock_oid"] == ""
            assert stale["repo_lock_remote_version"] == 0
            assert stale["repo_lock_held"] == 0
            assert not db.in_transaction
            assert conflict_repo_lock.current(f.workspace) == foreign

            conflict_repo_lock.release_after_merge(f.workspace, foreign)
            lease.acquire(db, "冲突处理")
            held = conflict_lease.row(db, f.sid)
            assert held["repo_lock_held"] == 1
            assert held["repo_lock_version"] == 11
            assert conflict_repo_lock.current(f.workspace) == held["repo_lock_oid"]
            assert not db.in_transaction
            assert conflict_lease.release(
                db, f.workspace, f.sid, lease.version, "重试后释放",
            )
    finally:
        conflict_repo_lock.release_after_merge(f.workspace, foreign)


def test_acquire_recovers_when_remote_success_response_is_lost(flow, monkeypatch):
    f = flow
    actual_acquire = conflict_repo_lock.acquire
    lost = []

    def lost_response(workspace, owner, **kwargs):
        actual_acquire(workspace, owner, **kwargs)
        if not lost:
            lost.append(owner)
            raise conflict_repo_lock.LockNotAcquired("模拟 push 成功但响应丢失")

    monkeypatch.setattr(conflict_repo_lock, "acquire", lost_response)
    with f.client.app.state.connect() as db:
        lease = conflict_lease.Lease(
            f.client.app.state.connect, f.workspace,
            conflict_lease.row(db, f.sid), version=77,
        )
        lease.acquire(db, "冲突处理")
        recovered = conflict_lease.row(db, f.sid)
        assert recovered["repo_lock_held"] == 1
        assert recovered["repo_lock_remote_version"] == 77
        assert recovered["repo_lock_oid"] == conflict_repo_lock.current(f.workspace)
        assert not db.in_transaction
        assert conflict_lease.release(
            db, f.workspace, f.sid, lease.version, "恢复后释放",
        )


def test_heartbeat_retries_when_invalidating_after_sqlite_busy(
    monkeypatch, caplog,
):
    class FakeConnection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    lease = conflict_lease.Lease(
        lambda: FakeConnection(),
        {"path": Path("."), "base": {"full_name": "owner/repo"}},
        {"id": "session-busy-invalidate", "repo_lock_version": 0},
        version=3,
    )
    monkeypatch.setattr(conflict_lease, "INTERVAL", 0.01)
    monkeypatch.setattr(conflict_lease, "HEARTBEAT_BACKOFF", 0.01)
    monkeypatch.setattr(conflict_lease, "HEARTBEAT_MAX_BACKOFF", 0.02)
    renew_calls = []
    row_calls = []

    def failing_renew(_db):
        renew_calls.append(1)
        raise conflict_repo_lock.LockError("模拟远端续期失败")

    def flaky_row(_db, _sid):
        row_calls.append(1)
        if len(row_calls) == 1:
            raise sqlite_runtime.SQLiteBusyTimeout(
                "记录仓库锁失效", 5000,
                sqlite3.OperationalError("database is locked"),
            )
        lease.stop.set()
        return {"repo_lock_held": 0, "repo_lock_version": lease.version}

    monkeypatch.setattr(lease, "renew", failing_renew)
    monkeypatch.setattr(conflict_lease, "row", flaky_row)
    with caplog.at_level("WARNING", logger="flowpilot.conflict_lease"):
        thread = threading.Thread(target=lease.heartbeat)
        thread.start()
        thread.join(5)
    assert not thread.is_alive()
    assert len(renew_calls) >= 2
    assert len(row_calls) >= 2
    assert "SQLite 仍不可用" in caplog.text and "秒后重试" in caplog.text
