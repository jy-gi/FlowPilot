import copy
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from test_conflict_resolution import _client, _git, _remote_batch_fixture

import conflict_agent


API = "/api/workbench/conflict-agents"


def _sha(path, revision):
    return subprocess.check_output(
        ["git", "-C", str(path), "rev-parse", revision],
        text=True,
    ).strip()


@pytest.mark.parametrize("mode", ["auto", "manual"])
def test_repair_only_regression_then_merge_with_known_failure(tmp_path, monkeypatch, mode):
    client = _client(tmp_path)
    root, topic, pulls, _ = _remote_batch_fixture(client, tmp_path, monkeypatch)
    (topic / "test_core.py").write_text(
        "from core import value\n"
        "def test_existing(): assert False, 'existing failure'\n"
        "def test_value(): assert value > 0\n", encoding="utf-8",
    )
    (topic / "core.py").write_text("value = 1\n", encoding="utf-8")
    _git(topic, "add", ".")
    _git(topic, "commit", "-m", "baseline with one known failure")
    _git(root, "merge", "--ff-only", _sha(topic, "HEAD"))
    _git(root, "push", "upstream", "main")
    base = _sha(root, "main")
    (topic / "core.py").write_text("value = -2\n", encoding="utf-8")
    _git(topic, "commit", "-am", "introduce a regression")
    _git(topic, "push", "upstream", "HEAD:refs/pull/7/head")
    pull = pulls[0]
    pull["head"]["sha"] = _sha(topic, "HEAD")
    pull.update(mergeable=True, mergeable_state="clean")
    jobs, merged, repairs = [], [], []
    client.app.state.workbench_scheduler.enqueue = lambda **job: jobs.append(job["runner"])
    monkeypatch.setattr(conflict_agent, "_build_env_overrides", lambda *args: {})

    def repair(**kwargs):
        repairs.append(kwargs["prompt"])
        assert "test_value" in kwargs["prompt"] and "test_existing" not in kwargs["prompt"]
        (Path(kwargs["worktree_path"]) / "core.py").write_text("value = 2\n", encoding="utf-8")
        return SimpleNamespace(ok=True, status="completed", text="已修复新增失败", error="")

    def publish(conn, session, guard):
        guard()
        tip = _sha(session["worktree_path"], "HEAD")
        pull["head"]["sha"] = tip
        _git(root, "push", "upstream", f"{tip}:refs/pull/7/head")
        conn.execute("UPDATE wb_conflict_session SET pr_head_sha=? WHERE id=?", (tip, session["id"]))
        conn.commit()
        return tip

    def merge(conn, number, body, *, conflict_guard, conflict_repo):
        conflict_guard()
        assert body.expected_sha == pull["head"]["sha"]
        merged.append(number)
        return {"merged": True}

    monkeypatch.setattr(conflict_agent, "run_cli_harness", repair)
    monkeypatch.setattr(conflict_agent, "_publish_remote_resolution", publish)
    monkeypatch.setattr(conflict_agent.github_pr, "get_pull", lambda *a, **kw: {"pull": pull})
    monkeypatch.setattr(conflict_agent.github_pr, "merge_pull", merge)
    response = client.post(API + "/batches", json={
        "repo": str(root), "pr_numbers": [7], "merge_mode": mode,
    })
    assert response.status_code == 202, response.text
    url = f"{API}/sessions/{response.json()['session_id']}"
    jobs.pop()()
    detail = client.get(url).json()
    assert not detail["session"]["last_error"], detail["session"]["last_error"]
    assert len(repairs) == 1
    messages = [msg["content"] for msg in detail["messages"]]
    assert sum("开始验证合并结果" in text for text in messages) == 2
    assert any("第 1/2 次修复" in text and "test_value" in text for text in messages)
    assert any("不阻止合并" in text and "test_existing" in text and base[:12] in text for text in messages)
    test, = detail["triage"]["tests"]
    assert test["status"] == "deferred" and test["baseline"] == "failed"
    assert len(test["failures"]) == 1 and "test_existing" in test["failures"][0]["case"]
    if mode == "manual":
        assert not merged and detail["session"]["status"] == "awaiting_acceptance"
        client.post(url + "/accept", json={}).raise_for_status()
    assert merged == [7]


@pytest.mark.parametrize("mode", ["auto", "manual"])
def test_sequential_merge_resolves_second_pr_against_first(tmp_path_factory, monkeypatch, mode):
    folder = tmp_path_factory.mktemp("sequential")
    client = _client(folder)
    root, worktree, pulls, common = _remote_batch_fixture(client, folder, monkeypatch, numbers=(7, 8))
    filename = "test_labels.py"
    for number, pull in enumerate(pulls, 7):
        _git(worktree, "switch", "-c", f"topic-{number}", common)
        (worktree / filename).write_text(f"def test_label_{number}(): assert {number} > 0\n", encoding="utf-8")
        _git(worktree, "add", filename)
        _git(worktree, "commit", "-m", f"label {number}")
        _git(worktree, "push", "upstream", f"HEAD:refs/pull/{number}/head")
        pull["head"]["sha"] = _sha(worktree, "HEAD")
        pull.update(mergeable=True, mergeable_state="clean")
    jobs, merged, calls = [], [], []
    client.app.state.workbench_scheduler.enqueue = lambda **job: jobs.append(job["runner"])
    monkeypatch.setattr(conflict_agent, "_build_env_overrides", lambda *args: {})

    def resolve(**kwargs):
        calls.append(kwargs["task_id"])
        assert merged == [7] and kwargs["timeout"] is None
        assert "保留双方测试" in kwargs["prompt"]
        source = Path(kwargs["worktree_path"]) / filename
        assert "<<<<<<<" in source.read_text(encoding="utf-8")
        source.write_text("def test_label_7(): assert 7 > 0\ndef test_label_8(): assert 8 > 0\n", encoding="utf-8")
        return SimpleNamespace(ok=True, status="completed", text="已整合两条测试", error="")

    def publish(conn, session, guard):
        guard()
        tip = _sha(session["worktree_path"], "HEAD")
        pulls[1]["head"]["sha"] = tip
        _git(root, "push", "upstream", f"{tip}:refs/pull/8/head")
        conn.execute("UPDATE wb_conflict_session SET pr_head_sha=? WHERE id=?", (tip, session["id"]))
        conn.commit()
        return tip

    def merge(conn, number, body, *, conflict_guard, conflict_repo):
        conflict_guard()
        assert body.expected_sha == pulls[number - 7]["head"]["sha"]
        _git(root, "merge", "--no-ff", body.expected_sha, "-m", f"merge {number}")
        _git(root, "push", "upstream", "main")
        merged.append(number)
        return {"merged": True, "sha": _sha(root, "main")}

    monkeypatch.setattr(conflict_agent, "run_cli_harness", resolve)
    monkeypatch.setattr(conflict_agent, "_publish_remote_resolution", publish)
    monkeypatch.setattr(conflict_agent.github_pr, "get_pull", lambda db, number, **kw: {"pull": pulls[number - 7]})
    monkeypatch.setattr(conflict_agent.github_pr, "merge_pull", merge)
    request = {
        "repo": str(root), "pr_numbers": [7, 8], "merge_mode": mode,
        "instruction": "依次合并 PR 到 main，注意处理冲突，保留双方测试",
        "auto_cleanup_worktree": True, "expected_heads": {str(item["number"]): item["head"]["sha"] for item in pulls},
    }
    stale = client.post(API + "/batches", json={**request, "expected_heads": {"7": common, "8": common}})
    assert stale.status_code == 409 and not jobs
    response = client.post(API + "/batches", json=request)
    assert response.status_code == 202, response.text
    sessions = response.json()["sessions"]
    for index, session in enumerate(sessions):
        url = f"{API}/sessions/{session['id']}"
        base = _sha(root, "main")
        assert len(jobs) == 1
        jobs.pop()()
        detail = client.get(url).json()
        assert not detail["session"]["last_error"], detail["session"]["last_error"]
        assert detail["triage"]["base"] == base
        assert detail["triage"]["tests"][0]["completed_cases"] == index + 1
        if mode == "manual":
            assert detail["session"]["status"] == "awaiting_acceptance" and not jobs
            assert len(merged) == index and Path(detail["session"]["worktree_path"]).is_dir()
            accepted = client.post(url + "/accept", json={})
            assert accepted.status_code == 200, accepted.text
        result = client.get(url).json()["session"]
        assert result["status"] == "merged_cleaned", result.get("cleanup_reason")
        assert not Path(result["worktree_path"]).exists()
        assert _sha(root, result["recovery_ref"]) == _sha(root, result["branch"])
    assert calls == [sessions[1]["id"]] and merged == [7, 8] and not jobs
    assert result["batch"]["status"] == "completed"
    assert Path(result["integration"]["worktree_path"]).is_dir()


def test_dispatch_discovers_new_prs_without_precreating_worktrees(
    tmp_path_factory, monkeypatch,
):
    tmp_path = tmp_path_factory.mktemp("dispatch")
    client = _client(tmp_path)
    root, _worktree, pulls, _sha = _remote_batch_fixture(
        client, tmp_path, monkeypatch, numbers=(7,),
    )
    queued = []
    client.app.state.workbench_scheduler.enqueue = lambda **kwargs: (
        queued.append(kwargs) or {"id": "q"}
    )

    created = client.post(f"{API}/dispatch", json={
        "repo": str(root),
        "pr_numbers": [],
        "watch_new_prs": True,
        "parallel_prepare": True,
    })
    assert created.status_code == 202, created.text
    first = created.json()["sessions"][0]
    assert first["pr_number"] == 7
    assert first["worktree_path"] == ""

    later = copy.deepcopy(pulls[0])
    later["number"] = 8
    later["html_url"] = "https://github.test/pull/8"
    later["head"]["ref"] = "feature/remote-8"
    pulls.append(later)

    listing = client.get(f"{API}/sessions")
    assert listing.status_code == 200, listing.text
    assert {item["pr_number"] for item in listing.json()["sessions"]} == {7, 8}
    snapshot = client.get(f"{API}/dispatch", params={"repo": str(root)})
    assert snapshot.status_code == 200, snapshot.text
    data = snapshot.json()
    assert [item["pr_number"] for item in data["queue"]] == [7, 8]
    assert all(item["worktree_path"] == "" for item in data["queue"])
    assert data["summary"]["waiting"] == 2
    assert data["batches"][0]["watch_new_prs"] == 1
    assert len(queued) == 2
    assert all(item["exclusive_write"] is False for item in queued)


def test_accept_merges_through_unique_integration_worktree(
    tmp_path_factory, monkeypatch,
):
    tmp_path = tmp_path_factory.mktemp("integration-merge")
    client = _client(tmp_path)
    root, _worktree, _pulls, sha = _remote_batch_fixture(
        client, tmp_path, monkeypatch, numbers=(7,),
    )
    client.app.state.workbench_scheduler.enqueue = lambda **kwargs: {"id": "q"}
    created = client.post(f"{API}/dispatch", json={
        "repo": str(root), "pr_numbers": [7],
        "watch_new_prs": True, "parallel_prepare": True,
    })
    assert created.status_code == 202, created.text
    session = created.json()["sessions"][0]
    with conflict_agent._ACTIVE_LOCK:
        conflict_agent._ACTIVE_RUNS.pop(session["id"], None)
    with client.app.state.connect() as conn:
        prepared = conflict_agent._ensure_remote_worktree(conn, session)
        base = _sha(root, "main")
        tree = _sha(root, f"{sha}^{{tree}}")
        conflict_agent.triage.save(conn, prepared["id"], {
            "status": "passed", "base": base, "head": sha, "tree": tree,
            "tests": [], "conflicts": [], "summary": "通过",
        })
        conn.execute(
            "UPDATE wb_conflict_session SET status='awaiting_acceptance' WHERE id=?",
            (prepared["id"],),
        )
        conn.execute(
            "UPDATE wb_conflict_batch SET status='waiting_acceptance' WHERE id=?",
            (prepared["batch_id"],),
        )
        conn.commit()

    merged = []

    def fake_merge(conn, number, body, *, conflict_guard, conflict_repo):
        conflict_guard()
        _git(root, "merge", "--no-ff", sha, "-m", f"merge PR #{number}")
        merged_sha = _sha(root, "main")
        _git(root, "push", "upstream", "main")
        merged.append((number, merged_sha))
        return {
            "merged": True,
            "sha": merged_sha,
            "worktree_cleanup": {"deleted": False},
            "pull": {"html_url": f"https://github.test/pull/{number}"},
        }

    monkeypatch.setattr(conflict_agent.github_pr, "merge_pull", fake_merge)
    accepted = client.post(
        f"{API}/sessions/{prepared['id']}/accept", json={"method": "merge"},
    )
    assert accepted.status_code == 200, accepted.text
    result = accepted.json()["merge"]
    integration = result["integration"]
    assert integration["recorded"] is True and integration["sync_ok"] is True
    assert integration["last_pr_number"] == 7
    integration_path = Path(integration["binding"]["worktree_path"])
    assert integration_path.is_dir()
    assert integration_path != Path(prepared["worktree_path"])
    assert not Path(prepared["worktree_path"]).exists()
    assert _sha(integration_path, "HEAD") == merged[0][1]
    assert _sha(root, f"refs/heads/{prepared['branch']}")

    with client.app.state.connect() as conn:
        again = conflict_agent.pr_integration.ensure_worktree(
            conn, root, "main", remote="upstream",
        )
    assert again["worktree_path"] == str(integration_path)
    assert again["head_sha"] == merged[0][1]


def test_abandoned_managed_pr_cleanup_is_recoverable(
    tmp_path_factory, monkeypatch,
):
    tmp_path = tmp_path_factory.mktemp("managed-cleanup")
    client = _client(tmp_path)
    root, _worktree, _pulls, _pr_sha = _remote_batch_fixture(
        client, tmp_path, monkeypatch, numbers=(7,),
    )
    client.app.state.workbench_scheduler.enqueue = lambda **kwargs: {"id": "q"}
    created = client.post(f"{API}/dispatch", json={
        "repo": str(root), "pr_numbers": [7],
        "watch_new_prs": True, "parallel_prepare": True,
    })
    assert created.status_code == 202, created.text
    session = created.json()["sessions"][0]
    with conflict_agent._ACTIVE_LOCK:
        conflict_agent._ACTIVE_RUNS.pop(session["id"], None)
    with client.app.state.connect() as conn:
        prepared = conflict_agent._ensure_remote_worktree(
            conn, conflict_agent._session(conn, session["id"]),
        )
        conn.execute(
            "UPDATE wb_conflict_session SET status='awaiting_acceptance' WHERE id=?",
            (prepared["id"],),
        )
        conn.execute(
            "UPDATE wb_conflict_batch SET status='waiting_acceptance' WHERE id=?",
            (prepared["batch_id"],),
        )
        conn.commit()

    skipped = client.post(
        f"{API}/batches/{prepared['batch_id']}/skip",
    )
    assert skipped.status_code == 200, skipped.text
    with client.app.state.connect() as conn:
        current = conflict_agent._session(conn, prepared["id"])
        assert current["status"] == "skipped"
        assert current["worktree_deleted"] == 1
        assert current["cleanup_state"] == "deleted"
        assert current["recovery_ref"].startswith("refs/flowpilot/recover/conflict/")
        assert conn.execute(
            "SELECT COUNT(*) FROM wb_conflict_message WHERE session_id=?",
            (prepared["id"],),
        ).fetchone()[0] > 0
    assert not Path(prepared["worktree_path"]).exists()
    assert _sha(root, f"refs/heads/{prepared['branch']}")


def test_parallel_auto_batch_merges_in_order_after_revalidating(
    tmp_path_factory, monkeypatch,
):
    tmp_path = tmp_path_factory.mktemp("parallel-auto")
    client = _client(tmp_path)
    root, worktree, pulls, _sha7 = _remote_batch_fixture(
        client, tmp_path, monkeypatch, numbers=(7, 8),
    )
    (worktree / "remote-feature-8.txt").write_text("remote feature 8\n", encoding="utf-8")
    _git(worktree, "add", "remote-feature-8.txt")
    _git(worktree, "commit", "-m", "remote feature 8")
    sha8 = _sha(worktree, "HEAD")
    _git(root, "push", "upstream", f"{sha8}:refs/pull/8/head")
    pulls[1]["head"]["sha"] = sha8
    for pull in pulls:
        pull.update(mergeable=True, mergeable_state="clean")

    jobs, merged, verified = [], [], []
    client.app.state.workbench_scheduler.enqueue = (
        lambda **kwargs: jobs.append(kwargs) or {"id": "q"}
    )
    monkeypatch.setattr(
        conflict_agent.github_pr, "get_pull",
        lambda db, number, **kwargs: {"pull": pulls[number - 7]},
    )
    monkeypatch.setattr(
        conflict_agent, "run_cli_harness",
        lambda **kwargs: pytest.fail("无冲突不应调用 Agent"),
    )

    def passed(session, report, **kwargs):
        verified.append(session["pr_number"])
        tree = conflict_agent.triage._git(session["worktree_path"], "write-tree").strip()
        report.update(
            status="passed", tree=tree, summary="通过",
            tests=[{"file": "test.py", "status": "passed", "failures": []}],
        )
        kwargs["event"]("验证完成", report["summary"])
        return tree

    def publish_remote_resolution(conn, session, guard):
        guard()
        tip = conflict_agent._check_workspace(session, allow_untracked=True)
        pulls[session["pr_number"] - 7]["head"]["sha"] = tip
        conn.execute(
            "UPDATE wb_conflict_session SET pr_head_sha=?,updated=? WHERE id=?",
            (tip, conflict_agent._now(), session["id"]),
        )
        conn.commit()
        return tip

    def fake_merge(conn, number, body, *, conflict_guard, conflict_repo):
        conflict_guard()
        assert body.expected_sha == pulls[number - 7]["head"]["sha"]
        _git(root, "merge", "--no-ff", body.expected_sha, "-m", f"merge PR #{number}")
        merged_sha = _sha(root, "main")
        _git(root, "push", "upstream", "main")
        merged.append(number)
        return {
            "merged": True,
            "sha": merged_sha,
            "worktree_cleanup": {"deleted": False},
            "pull": {"html_url": f"https://github.test/pull/{number}"},
        }

    monkeypatch.setattr(conflict_agent.triage, "verify", passed)
    monkeypatch.setattr(
        conflict_agent, "_publish_remote_resolution", publish_remote_resolution,
    )
    monkeypatch.setattr(conflict_agent.github_pr, "merge_pull", fake_merge)

    created = client.post(f"{API}/batches", json={
        "repo": str(root), "pr_numbers": [7, 8],
        "merge_mode": "auto", "parallel_prepare": True,
    })
    assert created.status_code == 202, created.text
    data = created.json()
    by_pr = {item["pr_number"]: item["id"] for item in data["sessions"]}
    assert len(jobs) == 2

    def run_pr(number):
        session_id = by_pr[number]
        for index, job in enumerate(jobs):
            if job["item_id"] == session_id:
                jobs.pop(index)["runner"]()
                return
        raise AssertionError(f"PR #{number} 没有待执行任务")

    run_pr(8)
    with client.app.state.connect() as conn:
        later = conflict_agent._session(conn, by_pr[8])
        batch = conflict_agent._session(conn, by_pr[7])["batch"]
    assert later["status"] == "awaiting_acceptance"
    assert batch["current_session_id"] == by_pr[7]
    assert merged == [] and verified == [8]
    snapshot = client.get(f"{API}/dispatch", params={"repo": str(root)}).json()
    assert snapshot["summary"]["waiting"] == 1
    assert snapshot["summary"]["awaiting_acceptance"] == 1

    run_pr(7)
    assert merged == [7]
    assert verified == [8, 7]
    assert len(jobs) == 1 and jobs[0]["item_id"] == by_pr[8]
    with client.app.state.connect() as conn:
        later = conflict_agent._session(conn, by_pr[8])
        batch = conflict_agent._session(conn, by_pr[7])["batch"]
    assert later["status"] == "queued"
    assert batch["current_session_id"] == by_pr[8]
    snapshot = client.get(f"{API}/dispatch", params={"repo": str(root)}).json()
    assert snapshot["summary"]["merged"] == 1
    assert snapshot["summary"]["waiting"] == 1
    assert snapshot["integrations"][0]["head_sha"] == _sha(root, "main")
    assert all(item["integration"]["branch"] == "flowpilot/integration-main"
               for item in snapshot["sessions"])

    run_pr(8)
    assert merged == [7, 8]
    assert verified == [8, 7, 8]
    with client.app.state.connect() as conn:
        batch = conflict_agent._session(conn, by_pr[7])["batch"]
    assert batch["status"] == "completed"


def test_refreshing_existing_pr_archives_and_cleans_old_worktree(
    tmp_path_factory, monkeypatch,
):
    tmp_path = tmp_path_factory.mktemp("refresh-existing")
    client = _client(tmp_path)
    root, worktree, pulls, old_sha = _remote_batch_fixture(
        client, tmp_path, monkeypatch, numbers=(7,),
    )
    client.app.state.workbench_scheduler.enqueue = lambda **kwargs: {"id": "q"}

    created = client.post(f"{API}/batches", json={
        "repo": str(root), "pr_numbers": [7],
    })
    assert created.status_code == 202, created.text
    session = created.json()["sessions"][0]
    with conflict_agent._ACTIVE_LOCK:
        conflict_agent._ACTIVE_RUNS.pop(session["id"], None)
    with client.app.state.connect() as conn:
        prepared = conflict_agent._ensure_remote_worktree(
            conn, conflict_agent._session(conn, session["id"]),
        )
        conn.execute(
            "UPDATE wb_conflict_session SET status='awaiting_acceptance' WHERE id=?",
            (prepared["id"],),
        )
        conn.commit()
    old_path = Path(prepared["worktree_path"])
    old_branch = prepared["branch"]

    terminated = client.post(f"{API}/batches/{prepared['batch_id']}/terminate")
    assert terminated.status_code == 200, terminated.text
    snapshot = client.get(f"{API}/dispatch", params={"repo": str(root)}).json()
    assert snapshot["summary"]["abandoned"] == 1
    (worktree / "remote-feature-v2.txt").write_text("remote feature v2\n", encoding="utf-8")
    _git(worktree, "add", "remote-feature-v2.txt")
    _git(worktree, "commit", "-m", "remote feature v2")
    new_sha = _sha(worktree, "HEAD")
    _git(root, "push", "upstream", f"{new_sha}:refs/pull/7/head")
    pulls[0]["head"]["sha"] = new_sha

    refreshed = client.post(f"{API}/batches", json={
        "repo": str(root), "pr_numbers": [7],
    })
    assert refreshed.status_code == 202, refreshed.text
    item = refreshed.json()["sessions"][0]
    assert item["id"] == session["id"]
    assert item["pr_head_sha"] == new_sha
    assert item["worktree_path"] == ""
    assert item["recovery_ref"].endswith(f"before-refresh-{old_sha[:12]}")
    assert not old_path.exists()
    assert _sha(root, f"refs/heads/{old_branch}") == old_sha
    assert _sha(root, item["recovery_ref"]) == old_sha
