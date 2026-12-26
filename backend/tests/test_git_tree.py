import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import git_tree


def git(repo, *args):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                            text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
def repository(tmp_path):
    repo = tmp_path / "demo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "FlowPilot Test")
    git(repo, "config", "user.email", "test@example.com")
    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "initial commit")
    git(repo, "branch", "feature/topology")
    git(repo, "switch", "feature/topology")
    (repo / "feature.txt").write_text("feature\n", encoding="utf-8")
    git(repo, "add", "feature.txt")
    git(repo, "commit", "-m", "add topology view")
    git(repo, "switch", "main")
    (repo / "main.txt").write_text("main\n", encoding="utf-8")
    git(repo, "add", "main.txt")
    git(repo, "commit", "-m", "advance main")
    git(repo, "remote", "add", "origin", "https://example.com/demo.git")
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    git(repo, "update-ref", "refs/remotes/origin/feature/topology", "feature/topology")
    git(repo, "config", "branch.main.remote", "origin")
    git(repo, "config", "branch.main.merge", "refs/heads/main")
    git(repo, "config", "branch.feature/topology.remote", "origin")
    git(repo, "config", "branch.feature/topology.merge", "refs/heads/feature/topology")
    worktree = tmp_path / "feature-worktree"
    git(repo, "worktree", "add", str(worktree), "feature/topology")
    return repo, worktree


def test_overview_and_worktrees(repository):
    repo, worktree = repository
    (worktree / "draft.txt").write_text("uncommitted\n", encoding="utf-8")

    info = git_tree.overview(str(repo))

    assert info["name"] == "demo"
    assert info["path"] == str(repo)
    assert info["key"] == str(repo)
    assert info["head"]["branch"] == "main"
    assert info["upstream"] == "origin/main"
    assert {ref["name"] for ref in info["refs"]} >= {
        "main", "feature/topology", "origin/main", "origin/feature/topology",
    }
    assert len(info["worktrees"]) == 2
    feature_tree = next(item for item in info["worktrees"] if item["branch"] == "feature/topology")
    assert feature_tree["path"] == str(worktree)
    assert feature_tree["dirty"] == 1
    assert feature_tree["label"] == "WT1"
    assert "HEAD" not in feature_tree
    assert feature_tree["head"].startswith(feature_tree["short"])


def test_commits_and_commit_detail(repository):
    repo, _ = repository

    history = git_tree.commits(repo=str(repo), ref="refs/heads/main")
    assert [item["subject"] for item in history["commits"]][:2] == [
        "advance main", "initial commit",
    ]
    assert history["has_more"] is False

    feature = git_tree.commits(repo=str(repo), ref="refs/heads/feature/topology")
    assert feature["commits"][0]["subject"] == "add topology view"
    detail = git_tree.commit_detail(repo=str(repo), sha=feature["commits"][0]["sha"])
    assert detail["subject"] == "add topology view"
    assert [item["path"] for item in detail["files"]] == ["feature.txt"]
    assert detail["additions"] == 1
    assert "+feature" in detail["patch"]

    searched = git_tree.commits(repo=str(repo), query="topology")
    assert len(searched["commits"]) == 1


def test_topology_contains_branch_pointers_and_upstream(repository):
    repo, worktree = repository
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    git_tree.init(connection)

    data = git_tree.topology(connection, repo=str(worktree))

    assert data["main"] == "main"
    assert data["key"] == str(repo)
    assert len(data["worktrees"]) == 2
    lane = next(item for item in data["lanes"] if item["branch"] == "feature/topology")
    assert lane["ahead"] == 1
    assert lane["behind"] == 1
    assert lane["merged"] is False
    assert lane["worktree"] == str(worktree)
    assert lane["upstream"] == "origin/feature/topology"
    assert lane["up_ahead"] == 0
    assert {ref["name"] for ref in lane["pointers"]} == {"origin/feature/topology"}
    assert lane["commits"][0]["subject"] == "add topology view"


def test_topology_branch_list_is_not_hidden_by_graph_focus(repository):
    repo, _ = repository
    worktree = repo.parent / "feature-worktree"
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    git_tree.init(connection)

    focused = git_tree.topology(connection, repo=str(repo), branches=["main"])

    assert "feature/topology" in {lane["branch"] for lane in focused["all_lanes"]}
    assert "feature/topology" not in {lane["branch"] for lane in focused["lanes"]}
    feature_head = next(
        item["head"] for item in focused["worktrees"]
        if item["path"] == str(worktree)
    )
    assert feature_head in {item["sha"] for item in focused["graph"]["commits"]}


def test_topology_marks_merged_remote_refs_but_keeps_main_remote(repository):
    repo, _ = repository
    root = git(repo, "rev-list", "--max-parents=0", "HEAD")
    git(repo, "update-ref", "refs/remotes/origin/merged-old", root)
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    git_tree.init(connection)

    data = git_tree.topology(connection, repo=str(repo))

    assert "origin/merged-old" in data["merged_remote_refs"]
    assert "origin/main" not in data["merged_remote_refs"]
    assert "origin/feature/topology" not in data["merged_remote_refs"]


def test_topology_reports_merged_local_refs_even_when_focus_filters_lanes(repository):
    repo, _ = repository
    root = git(repo, "rev-list", "--max-parents=0", "HEAD")
    git(repo, "branch", "merged-feature", root)
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    git_tree.init(connection)

    data = git_tree.topology(connection, repo=str(repo))
    assert "merged-feature" in data["merged_local_refs"]

    focused = git_tree.topology(connection, repo=str(repo), branches=["main"])
    assert "merged-feature" not in [lane["branch"] for lane in focused["lanes"]]
    assert "merged-feature" in focused["merged_local_refs"]


def test_rejects_missing_folder_and_invalid_ref(repository):
    repo, _ = repository
    with pytest.raises(git_tree.GitError, match="文件夹不存在"):
        git_tree.overview(str(repo / "missing"))
    with pytest.raises(git_tree.GitError, match="不合法"):
        git_tree.commits(repo=str(repo), ref="--all")
    with pytest.raises(git_tree.GitError, match="提交编号"):
        git_tree.commit_detail(repo=str(repo), sha="not-a-sha")


@pytest.fixture
def service(tmp_path):
    database = tmp_path / "git.sqlite3"

    @contextmanager
    def connect():
        with closing(sqlite3.connect(database)) as conn, conn:
            conn.row_factory = sqlite3.Row
            yield conn

    def make_app():
        app = FastAPI()
        with connect() as conn:
            git_tree.init(conn)
        git_tree.register(app, connect)
        return TestClient(app)

    return make_app


def test_api_notes_persist_per_repository(repository, service):
    repo, _ = repository
    make_app = service
    with make_app() as client:
        overview = client.get("/api/git/overview", params={"repo": str(repo)})
        assert overview.status_code == 200
        assert overview.json()["name"] == "demo"

        saved = client.put("/api/git/topology/notes", json={
            "repo": str(repo), "branch": "feature/topology",
            "agent": "Codex", "status": "testing", "note": "等待联调",
        })
        assert saved.status_code == 204

        graph = client.get("/api/git/topology", params={"repo": str(repo)}).json()
        lane = next(item for item in graph["lanes"] if item["branch"] == "feature/topology")
        assert lane["agent"] == "Codex"
        assert lane["status"] == "testing"
        assert lane["note"] == "等待联调"

    with make_app() as restarted:
        graph = restarted.get("/api/git/topology", params={"repo": str(repo)}).json()
        lane = next(item for item in graph["lanes"] if item["branch"] == "feature/topology")
        assert lane["agent"] == "Codex"


def test_api_rejects_unknown_repository(repository, service):
    repo, _ = repository
    with service() as client:
        response = client.get("/api/git/overview", params={"repo": str(repo / "missing")})
        assert response.status_code == 422
        assert "文件夹不存在" in response.json()["detail"]


def test_graph_pages_preserve_real_parents(repository):
    repo, wt = repository
    first = git_tree.graph(str(wt), limit=2)
    assert first["truncated"]
    second = git_tree.graph(str(repo), skip=2)
    assert not second["truncated"]
    root, = second["commits"]
    assert all(c["parents"] == [root["sha"]] for c in first["commits"])
    refs = git_tree.commit_detail(str(wt), git(wt, "rev-parse", "HEAD"))["refs"]
    assert {"group": "branch", "name": "feature/topology"} in refs


def test_create_and_delete_branch(repository):
    repo, _ = repository
    root = git(repo, "rev-list", "--max-parents=0", "HEAD")

    created = git_tree.create_branch(str(repo), "topic/read-only", root)
    assert created["branch"] == "topic/read-only"
    assert git(repo, "rev-parse", "topic/read-only") == root
    with pytest.raises(git_tree.GitError, match="已经存在"):
        git_tree.create_branch(str(repo), "topic/read-only", root)
    with pytest.raises(git_tree.GitError, match="不能删除集成主线"):
        git_tree.delete_branch(sqlite3.connect(":memory:"), str(repo), "main")

    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    git_tree.init(connection)
    assert git_tree.delete_branch(connection, str(repo), "topic/read-only")["branch"] == (
        "topic/read-only"
    )
    assert git(repo, "branch", "--list", "topic/read-only") == ""


def test_delete_protects_checked_out_and_unmerged_branches(repository):
    repo, _ = repository
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    git_tree.init(connection)

    with pytest.raises(git_tree.GitError, match="正在 WT1 中检出"):
        git_tree.delete_branch(connection, str(repo), "feature/topology")

    git(repo, "branch", "topic/unmerged", "feature/topology")
    with pytest.raises(git_tree.GitError, match="尚未合并到当前 HEAD"):
        git_tree.delete_branch(connection, str(repo), "topic/unmerged")
    assert git_tree.delete_branch(connection, str(repo), "topic/unmerged", force=True)


def test_merge_branch_into_target_worktree(repository):
    repo, _ = repository

    result = git_tree.merge_branch(str(repo), source="feature/topology", target="main")

    assert result["action"] == "merge"
    assert result["target"] == "main"
    assert result["short"] == git(repo, "rev-parse", "--short", "HEAD")
    assert git(repo, "merge-base", "--is-ancestor", "feature/topology", "main") == ""
    assert "Merge" in result["subject"] or "合并" in result["subject"]


def test_rebase_branch_in_source_worktree(repository):
    repo, worktree = repository

    result = git_tree.rebase_branch(str(repo), source="feature/topology", target="main")

    assert result["action"] == "rebase"
    assert result["worktree"] == str(worktree)
    assert git(repo, "merge-base", "--is-ancestor", "main", "feature/topology") == ""
    assert git(worktree, "branch", "--show-current") == "feature/topology"


def test_operations_reject_dirty_worktree(repository):
    repo, worktree = repository
    (worktree / "draft.txt").write_text("pending\n", encoding="utf-8")

    with pytest.raises(git_tree.GitError, match="未提交改动"):
        git_tree.rebase_branch(str(repo), source="feature/topology", target="main")


def test_api_branch_create_and_delete(repository, service):
    repo, _ = repository
    with service() as client:
        created = client.post("/api/git/branches", json={
            "repo": str(repo), "name": "api/topic", "start": "HEAD",
        })
        assert created.status_code == 201
        assert created.json()["branch"] == "api/topic"

        removed = client.post("/api/git/branches/delete", json={
            "repo": str(repo), "branch": "api/topic",
        })
        assert removed.status_code == 200
        assert removed.json()["branch"] == "api/topic"


def test_api_merge_and_rebase_operations(repository, service):
    repo, _ = repository
    with service() as client:
        merged = client.post("/api/git/operations", json={
            "repo": str(repo), "action": "merge",
            "source": "feature/topology", "target": "main",
        })
        assert merged.status_code == 200
        assert merged.json()["action"] == "merge"
        assert merged.json()["target"] == "main"

        rebased = client.post("/api/git/operations", json={
            "repo": str(repo), "action": "rebase",
            "source": "feature/topology", "target": "main",
        })
        assert rebased.status_code == 200
        assert rebased.json()["action"] == "rebase"


def test_topology_accepts_arbitrary_integration_branch(repository):
    repo, _ = repository
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    git_tree.init(connection)

    data = git_tree.topology(connection, repo=str(repo), integration="feature/topology")

    assert data["main"] == "feature/topology"
    assert data["integration"] == "feature/topology"
    assert data["main_sha"] == git(repo, "rev-parse", "feature/topology")
    assert data["primary"]["branch"] == "feature/topology"
    with pytest.raises(git_tree.GitError, match="找不到这个集成分支"):
        git_tree.topology(connection, repo=str(repo), integration="missing")


def test_worktree_create_and_delete(repository, tmp_path):
    repo, _ = repository
    target = tmp_path / "topic-worktree"

    created = git_tree.create_worktree(
        str(repo), path=str(target), branch="topic/worktree", create=True, start="HEAD",
    )

    assert created["branch"] == "topic/worktree"
    assert created["path"] == str(target)
    assert target.is_dir()
    assert git(target, "branch", "--show-current") == "topic/worktree"
    assert any(item["path"] == str(target) for item in git_tree.overview(str(repo))["worktrees"])

    removed = git_tree.delete_worktree(str(repo), path=str(target))
    assert removed["branch"] == "topic/worktree"
    assert not target.exists()


def test_worktree_create_modes_and_automatic_path(repository, tmp_path):
    repo, _ = repository
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    git_tree.init(connection)

    created = git_tree.create_worktree(
        str(repo), branch="topic/mode-branch", start="main", mode="branch",
        base="main", conn=connection,
    )
    assert created["mode"] == "branch"
    assert created["base"] == "main"
    assert created["start_sha"] == git(repo, "rev-parse", "main")
    assert Path(created["path"]).is_dir()
    assert Path(created["path"]).name.startswith(repo.name + "-topic-mode-branch")
    assert git(Path(created["path"]), "branch", "--show-current") == "topic/mode-branch"

    detached = git_tree.create_worktree(
        str(repo), start="main", mode="detached", base="main", conn=connection,
    )
    assert detached["mode"] == "detached"
    assert detached["branch"] == ""
    assert git(Path(detached["path"]), "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert git(Path(detached["path"]), "rev-parse", "HEAD") == git(repo, "rev-parse", "main")

    git(repo, "branch", "topic/existing", "main")
    existing = git_tree.create_worktree(
        str(repo), branch="topic/existing", mode="existing", base="main", conn=connection,
    )
    assert existing["mode"] == "existing"
    assert git(Path(existing["path"]), "branch", "--show-current") == "topic/existing"

    with pytest.raises(git_tree.GitError, match="已经在另一个工作树中检出"):
        git_tree.create_worktree(
            str(repo), branch="topic/existing", mode="existing", base="main",
        )

    data = git_tree.topology(connection, repo=str(repo))
    by_path = {item["path"]: item for item in data["worktrees"]}
    assert by_path[created["path"]]["base"] == "main"
    assert by_path[detached["path"]]["detached"] is True


def test_worktree_integration_rebases_then_fast_forwards(repository, tmp_path):
    repo, _ = repository
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    git_tree.init(connection)
    target = tmp_path / "integration-worktree"
    created = git_tree.create_worktree(
        str(repo), path=str(target), branch="topic/integrate", start="main",
        mode="branch", base="main", conn=connection,
    )
    (target / "feature.txt").write_text("feature work\n", encoding="utf-8")
    git(target, "add", "feature.txt")
    git(target, "commit", "-m", "feature integration")
    (repo / "main.txt").write_text("main moved\n", encoding="utf-8")
    git(repo, "commit", "-am", "advance before integration")
    target_before = git(repo, "rev-parse", "main")

    result = git_tree.integrate_worktrees(
        connection, repo=str(repo),
        items=[git_tree.WorktreeIntegrationItem(path=str(target), target="main")],
    )

    assert result["ok"] is True
    step = result["steps"][0]
    assert step["target_before"] == target_before
    assert step["source_after"] == step["target_after"]
    assert git(repo, "rev-parse", "main") == step["target_after"]
    assert git(repo, "merge-base", "--is-ancestor", "topic/integrate", "main") == ""
    assert git(repo, "rev-list", "--count", f"{target_before}..main") == "1"
    assert created["path"] == str(target)


def test_detached_worktree_integration_keeps_anchor(repository, tmp_path):
    repo, _ = repository
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    git_tree.init(connection)
    target = tmp_path / "detached-worktree"
    created = git_tree.create_worktree(
        str(repo), path=str(target), start="main", mode="detached", base="main",
        conn=connection,
    )
    (target / "detached.txt").write_text("detached work\n", encoding="utf-8")
    git(target, "add", "detached.txt")
    git(target, "commit", "-m", "detached integration")
    assert git(target, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"

    result = git_tree.integrate_worktrees(
        connection, repo=str(repo),
        items=[git_tree.WorktreeIntegrationItem(path=created["path"], target="main")],
    )

    assert result["ok"] is True
    step = result["steps"][0]
    assert step["detached"] is True
    assert step["anchor"].startswith("refs/flowpilot/worktrees/")
    assert git(repo, "rev-parse", step["anchor"]) == step["source_after"]
    assert git(repo, "rev-parse", "main") == step["source_after"]
    assert git(target, "log", "-1", "--format=%s") == "detached integration"


def test_integration_queue_rebases_each_worktree_on_latest_target(repository, tmp_path):
    repo, _ = repository
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    git_tree.init(connection)
    paths = []
    for name in ("alpha", "beta"):
        target = tmp_path / f"{name}-worktree"
        paths.append(target)
        git_tree.create_worktree(
            str(repo), path=str(target), branch=f"topic/{name}", start="main",
            mode="branch", base="main", conn=connection,
        )
        (target / f"{name}.txt").write_text(f"{name}\n", encoding="utf-8")
        git(target, "add", f"{name}.txt")
        git(target, "commit", "-m", f"{name} work")

    preview = git_tree.integrate_worktrees(
        connection, repo=str(repo), dry_run=True,
        items=[git_tree.WorktreeIntegrationItem(path=str(path), target="main")
               for path in paths],
    )
    assert preview["ok"] is True
    assert [step["index"] for step in preview["steps"]] == [1, 2]

    result = git_tree.integrate_worktrees(
        connection, repo=str(repo),
        items=[git_tree.WorktreeIntegrationItem(path=str(path), target="main")
               for path in paths],
    )
    assert result["ok"] is True
    first, second = result["steps"]
    assert git(repo, "merge-base", "--is-ancestor", first["source_after"],
               second["source_after"]) == ""
    assert git(repo, "rev-parse", "main") == second["source_after"]


def test_worktree_sync_target_and_integration_conflict_pause(repository, tmp_path):
    repo, worktree = repository
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    git_tree.init(connection)

    clean_path = tmp_path / "sync-worktree"
    git_tree.create_worktree(
        str(repo), path=str(clean_path), branch="topic/sync", start="main",
        mode="branch", base="main", conn=connection,
    )
    (repo / "sync-main.txt").write_text("main\n", encoding="utf-8")
    git(repo, "add", "sync-main.txt")
    git(repo, "commit", "-m", "main for sync")
    synced = git_tree.sync_worktree_to(
        str(repo), path=str(clean_path), source="main", strategy="auto",
    )
    assert synced["action"] == "ff-merge"
    assert git(clean_path, "rev-parse", "HEAD") == git(repo, "rev-parse", "main")

    (worktree / "feature-only.txt").write_text("feature\n", encoding="utf-8")
    git(worktree, "add", "feature-only.txt")
    git(worktree, "commit", "-m", "feature sync divergence")
    (repo / "main-only.txt").write_text("main\n", encoding="utf-8")
    git(repo, "add", "main-only.txt")
    git(repo, "commit", "-m", "main sync divergence")
    with pytest.raises(git_tree.GitError, match="已经分叉"):
        git_tree.sync_worktree_to(
            str(repo), path=str(worktree), source="main", strategy="auto",
        )

    (worktree / "README.md").write_text("feature integration conflict\n", encoding="utf-8")
    git(worktree, "commit", "-am", "feature conflict")
    (repo / "README.md").write_text("main integration conflict\n", encoding="utf-8")
    git(repo, "commit", "-am", "main conflict")
    paused = git_tree.integrate_worktrees(
        connection, repo=str(repo), confirm_shared=True,
        items=[git_tree.WorktreeIntegrationItem(path=str(worktree), target="main")],
    )
    assert paused["ok"] is False
    assert paused["stopped_at"] == 1
    assert paused["steps"][0]["status"] == "conflict"
    assert paused["steps"][0]["operation"] == "rebase"
    state = git_tree.operation_state(str(repo), path=str(worktree))
    assert state["in_progress"] is True
    context = state["context"]
    assert context["operation"] == "rebase"
    assert context["branch"] == "feature/topology"
    assert context["ours_ref"] == "main"
    assert context["ours_label"] == "当前 HEAD 版本"
    assert context["theirs_short"] == git(worktree, "rev-parse", "--short", "REBASE_HEAD")
    assert "conflict" in context["theirs_subject"]
    task = git_tree.conflict_agent_task(
        str(repo), path=str(worktree), agent="Codex",
        session="flow-session", harness="codex-cli",
    )
    assert task["kind"] == "flowpilot.git-conflict-task"
    assert task["agent"] == "Codex"
    assert task["operation"] == "rebase"
    assert task["files"][0]["file"] == "README.md"
    assert "main integration conflict" in task["files"][0]["ours"]
    assert "feature integration conflict" in task["files"][0]["theirs"]
    assert "take-theirs" in task["allowed_actions"]
    assert task["session"] == "flow-session"
    assert task["harness"] == "codex-cli"
    assert task["validation"]["passed"] is False

    git_tree.resolve_conflict(
        str(repo), path=str(worktree), action="take-theirs", file="README.md",
    )
    git_tree.resolve_conflict(str(repo), path=str(worktree), action="continue")
    finished = git_tree.finish_worktree_integration(
        connection, repo=str(repo), path=str(worktree), target="main",
    )
    assert finished["action"] == "worktree-integrate-finish"
    assert finished["source_after"] == git(worktree, "rev-parse", "HEAD")
    assert git(repo, "rev-parse", "main") == finished["target_after"]
    assert git(repo, "merge-base", "--is-ancestor", "feature/topology", "main") == ""
    verify = git_tree.git_agent_task(
        str(repo), path=str(worktree), target="main", phase="verify",
        agent="Codex", session="flow-session", harness="codex-cli",
    )
    assert verify["kind"] == "flowpilot.git-task"
    assert verify["phase"] == "verify"
    assert verify["interface"]["git_executor"] == "FlowPilot"
    assert verify["validation"] == {
        "status": "not_run",
        "passed": False,
        "reason": "Git 操作完成不等于集成验证通过。",
    }


def test_commit_and_checkout_local_branch(repository):
    repo, _ = repository
    (repo / "commit.txt").write_text("pending\n", encoding="utf-8")

    with pytest.raises(git_tree.GitError, match="没有已暂存"):
        git_tree.commit_changes(str(repo), message="test commit")

    committed = git_tree.commit_changes(str(repo), message="test commit", all=True)
    assert committed["subject"] == "test commit"
    assert git(repo, "status", "--porcelain") == ""

    git(repo, "branch", "topic/checkout", "HEAD")
    checked = git_tree.checkout_branch(str(repo), branch="topic/checkout")
    assert checked["branch"] == "topic/checkout"
    assert git(repo, "branch", "--show-current") == "topic/checkout"
    with pytest.raises(git_tree.GitError, match="已经在另一个工作树|已经在 .* 中检出"):
        git_tree.checkout_branch(str(repo), branch="feature/topology")


def test_switch_branch_in_selected_worktree(repository):
    repo, worktree = repository
    git(repo, "branch", "topic/worktree-switch", "main")
    (worktree / "dirty.txt").write_text("pending\n", encoding="utf-8")

    with pytest.raises(git_tree.GitError, match="携带改动切换"):
        git_tree.checkout_branch(
            str(repo), branch="topic/worktree-switch", path=str(worktree),
        )

    switched = git_tree.checkout_branch(
        str(repo), branch="topic/worktree-switch", path=str(worktree),
        carry_changes=True,
    )
    assert switched["branch"] == "topic/worktree-switch"
    assert switched["path"] == str(worktree)
    assert switched["carried_changes"] is True
    assert git(worktree, "branch", "--show-current") == "topic/worktree-switch"
    assert (worktree / "dirty.txt").read_text(encoding="utf-8") == "pending\n"
    assert git(worktree, "stash", "list") == ""


def test_carry_changes_keeps_stash_when_restore_conflicts(repository):
    repo, worktree = repository
    (repo / "README.md").write_text("target branch\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "conflicting target")
    git(repo, "branch", "topic/restore-conflict", "main")
    (worktree / "README.md").write_text("dirty local change\n", encoding="utf-8")

    switched = git_tree.checkout_branch(
        str(repo),
        branch="topic/restore-conflict",
        path=str(worktree),
        carry_changes=True,
    )

    assert switched["branch"] == "topic/restore-conflict"
    assert switched["carried_changes"] is False
    assert switched["restore_conflict"] is True
    assert switched["stash_ref"] == "stash@{0}"
    assert "FlowPilot 切换携带改动" in git(worktree, "stash", "list")


def test_edit_gitignore_refreshes_commit_files(repository):
    repo, worktree = repository
    (worktree / "build.log").write_text("runtime log\n", encoding="utf-8")
    before = git_tree.changes(str(repo), path=str(worktree))
    assert "build.log" in {item["path"] for item in before["files"]}

    initial = git_tree.read_gitignore(str(repo), path=str(worktree))
    assert initial["exists"] is False
    assert initial["content"] == ""

    created = git_tree.save_gitignore(
        str(repo), path=str(worktree), content="",
    )
    assert created["changed"] is True
    assert (worktree / ".gitignore").exists()

    saved = git_tree.save_gitignore(
        str(repo), path=str(worktree), content="*.log\n.env\n",
    )
    assert saved["changed"] is True
    assert (worktree / ".gitignore").read_text(encoding="utf-8") == "*.log\n.env\n"
    assert git_tree.read_gitignore(
        str(repo), path=str(worktree),
    )["content"] == "*.log\n.env\n"
    (worktree / ".gitignore").write_bytes(b"*.log\r\n.env\r\n")
    same_bytes = git_tree.save_gitignore(
        str(repo), path=str(worktree), content="*.log\n.env\n",
    )
    assert same_bytes["changed"] is False
    assert (worktree / ".gitignore").read_bytes() == b"*.log\r\n.env\r\n"

    after = git_tree.changes(str(repo), path=str(worktree))
    assert {item["path"] for item in after["files"]} == {".gitignore"}
    committed = git_tree.commit_changes(
        str(repo), path=str(worktree), message="add ignore rules",
        files=[".gitignore"],
    )
    assert committed["subject"] == "add ignore rules"
    assert committed["files"] == [".gitignore"]
    assert (worktree / "build.log").exists()
    assert git_tree.save_gitignore(
        str(repo), path=str(worktree), content="*.log\n.env\n",
    )["changed"] is False


def test_ignore_selected_files_refreshes_commit_files(repository):
    repo, worktree = repository
    (worktree / "build.tmp").write_text("runtime\n", encoding="utf-8")
    (worktree / "cache [1].tmp").write_text("runtime\n", encoding="utf-8")
    before = git_tree.changes(str(repo), path=str(worktree))
    assert {"build.tmp", "cache [1].tmp"} <= {
        item["path"] for item in before["files"]
    }

    with pytest.raises(git_tree.GitError, match="可忽略列表"):
        git_tree.ignore_files(
            str(repo), path=str(worktree), files=["README.md"],
        )
    ignored = git_tree.ignore_files(
        str(repo), path=str(worktree), files=["build.tmp", "cache [1].tmp"],
    )
    assert ignored["files"] == ["build.tmp", "cache [1].tmp"]
    assert ignored["added"] == ["/build.tmp", "/cache\\ \\[1\\].tmp"]
    assert (worktree / ".gitignore").read_text(encoding="utf-8").splitlines() == [
        "/build.tmp", "/cache\\ \\[1\\].tmp",
    ]
    assert git_tree.changes(
        str(repo), path=str(worktree),
    )["files"][0]["path"] == ".gitignore"


def test_changes_and_selected_commit_keep_unselected_staged(repository):
    repo, _ = repository
    (repo / "edit.txt").write_text("old\n", encoding="utf-8")
    (repo / "remove.txt").write_text("old\n", encoding="utf-8")
    git(repo, "add", "edit.txt", "remove.txt")
    git(repo, "commit", "-m", "prepare selected commit files")

    (repo / "README.md").write_text("staged only\n", encoding="utf-8")
    git(repo, "add", "README.md")
    (repo / "edit.txt").write_text("updated\n", encoding="utf-8")
    (repo / "remove.txt").unlink()
    new_name = "新文件 with space.txt"
    (repo / new_name).write_text("new\n", encoding="utf-8")

    listing = git_tree.changes(str(repo))
    by_path = {item["path"]: item for item in listing["files"]}
    assert listing["total"] == 4
    assert by_path["README.md"]["staged"] is True
    assert by_path["README.md"]["code"] == "M"
    assert by_path["edit.txt"]["code"] == "M"
    assert by_path["edit.txt"]["staged"] is False
    assert by_path["remove.txt"]["code"] == "D"
    assert by_path[new_name]["code"] == "A"
    assert by_path[new_name]["untracked"] is True
    assert by_path[new_name]["label"] == "新增"

    with pytest.raises(git_tree.GitError, match="至少选择一个"):
        git_tree.commit_changes(str(repo), message="empty", files=[])
    with pytest.raises(git_tree.GitError, match="不合法|不在当前改动列表"):
        git_tree.commit_changes(str(repo), message="bad", files=["../outside"])
    with pytest.raises(git_tree.GitError, match="不能同时"):
        git_tree.commit_changes(str(repo), message="bad", all=True, files=["edit.txt"])

    committed = git_tree.commit_changes(
        str(repo), message="selected changes", files=["edit.txt", "remove.txt", new_name],
    )
    assert committed["subject"] == "selected changes"
    assert committed["count"] == 3
    assert committed["remaining"] == 1
    committed_paths = {
        line for line in git(repo, "-c", "core.quotepath=false", "show", "--pretty=format:",
                             "--name-only", "HEAD").splitlines()
        if line
    }
    assert committed_paths == {"edit.txt", "remove.txt", new_name}
    status = git(repo, "status", "--porcelain=v1").splitlines()
    assert "M  README.md" in status
    assert not any("edit.txt" in line or new_name in line for line in status)


def test_selected_commit_handles_rename_and_keeps_other_changes(repository):
    repo, _ = repository
    git(repo, "mv", "main.txt", "renamed main.txt")
    (repo / "README.md").write_text("unstaged\n", encoding="utf-8")

    listing = git_tree.changes(str(repo))
    rename = next(item for item in listing["files"] if item["code"] == "R")
    assert rename["path"] == "renamed main.txt"
    assert rename["old_path"] == "main.txt"
    assert rename["label"] == "重命名"

    committed = git_tree.commit_changes(
        str(repo), message="rename main", files=[rename["path"]],
    )
    assert committed["count"] == 1
    assert committed["remaining"] == 1
    tracked = set(git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines())
    assert "renamed main.txt" in tracked
    assert "main.txt" not in tracked
    assert git(repo, "diff", "--name-only") == "README.md"
    assert git(repo, "diff", "--cached", "--name-only") == ""


def test_auto_fetch_main_updates_missing_ref_once_across_worktrees(repository, tmp_path, monkeypatch):
    repo, linked = repository
    remote = tmp_path / "上游仓库"
    git(tmp_path, "clone", "--no-local", str(repo), str(remote))
    (remote / "upstream.txt").write_text("updated", encoding="utf-8")
    git(remote, "add", "upstream.txt")
    git(remote, "-c", "user.name=FlowPilot Test", "-c", "user.email=test@example.com",
        "commit", "-m", "upstream main")
    expected = git(remote, "rev-parse", "refs/heads/main")
    local_main = git(repo, "rev-parse", "refs/heads/main")
    git(repo, "remote", "add", "-t", "other", "upstream", str(remote))
    git(repo, "config", "fetch.prune", "true")
    feature = git(repo, "rev-parse", "refs/heads/feature/topology")
    git(repo, "update-ref", "refs/remotes/upstream/old", feature)
    fetches = []
    run = git_tree._run

    def count_fetch(base, args, **kwargs):
        if args[0] == "fetch":
            fetches.append(base)
        return run(base, args, **kwargs)

    monkeypatch.setattr(git_tree, "_run", count_fetch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda path: git_tree.fetch_remote(str(path), "upstream", expected_main_sha=expected),
            [repo, linked],
        ))

    assert len(fetches) == 1
    assert all(result["remote"] == "upstream" and not result["prune"] for result in results)
    assert git(repo, "rev-parse", "refs/remotes/upstream/main") == expected
    assert git(repo, "rev-parse", "refs/remotes/upstream/old") == feature
    assert git(repo, "rev-parse", "refs/heads/main") == local_main
    assert not (repo / "upstream.txt").exists()


def test_fetch_push_and_sync_with_local_remote(repository, tmp_path):
    repo, worktree = repository
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    git(repo, "remote", "set-url", "origin", str(bare))
    git(repo, "push", "-u", "origin", "main")
    git(repo, "push", "-u", "origin", "feature/topology")

    assert git_tree.fetch_remote(str(repo))["remote"] == "origin"

    git(repo, "branch", "topic/push", "main")
    pushed = git_tree.push_branch(str(repo), branch="topic/push")
    assert pushed["branch"] == "topic/push"
    assert "topic/push" in git(bare, "branch", "--list")

    other = tmp_path / "other"
    subprocess.run(["git", "clone", str(bare), str(other)], check=True, capture_output=True)
    git(other, "config", "user.name", "FlowPilot Test")
    git(other, "config", "user.email", "test@example.com")
    git(other, "switch", "feature/topology")
    (other / "remote.txt").write_text("remote\n", encoding="utf-8")
    git(other, "add", "remote.txt")
    git(other, "commit", "-m", "remote advance")
    git(other, "push", "origin", "feature/topology")

    synced = git_tree.sync_worktree(str(repo), path=str(worktree))
    assert synced["branch"] == "feature/topology"
    assert git(worktree, "log", "-1", "--format=%s") == "remote advance"


def test_cherry_pick_and_revert_on_target_worktree(repository):
    repo, _ = repository
    feature_sha = git(repo, "rev-parse", "feature/topology")

    picked = git_tree.commit_operation(
        str(repo), action="cherry-pick", commit=feature_sha, target="main",
    )
    assert picked["action"] == "cherry-pick"
    assert git(repo, "log", "-1", "--format=%s") == "add topology view"

    reverted = git_tree.commit_operation(
        str(repo), action="revert", commit=picked["sha"], target="main",
    )
    assert reverted["action"] == "revert"
    assert git(repo, "log", "-1", "--format=%s").startswith("Revert")


def test_api_worktree_commit_and_commit_operation(repository, service, tmp_path):
    repo, _ = repository
    target = tmp_path / "api-worktree"
    with service() as client:
        created = client.post("/api/git/worktrees/create", json={
            "repo": str(repo), "path": str(target), "branch": "api/worktree",
            "create": True, "start": "HEAD",
        })
        assert created.status_code == 201
        assert created.json()["branch"] == "api/worktree"

        (repo / "api.txt").write_text("api\n", encoding="utf-8")
        committed = client.post("/api/git/commit", json={
            "repo": str(repo), "message": "api commit", "all": True,
        })
        assert committed.status_code == 201
        assert committed.json()["subject"] == "api commit"

        picked = client.post("/api/git/commits/action", json={
            "repo": str(repo), "action": "cherry-pick",
            "commit": git(repo, "rev-parse", "feature/topology"), "target": "main",
        })
        assert picked.status_code == 200
        assert picked.json()["action"] == "cherry-pick"

        removed = client.post("/api/git/worktrees/delete", json={
            "repo": str(repo), "path": str(target),
        })
        assert removed.status_code == 200


def test_api_changes_and_selected_commit(repository, service):
    repo, _ = repository
    (repo / "README.md").write_text("changed\n", encoding="utf-8")
    (repo / "api-new.txt").write_text("new\n", encoding="utf-8")

    with service() as client:
        listing = client.get("/api/git/changes", params={"repo": str(repo)})
        assert listing.status_code == 200
        assert {item["path"] for item in listing.json()["files"]} == {
            "README.md", "api-new.txt",
        }

        committed = client.post("/api/git/commit", json={
            "repo": str(repo), "message": "api selected", "files": ["api-new.txt"],
        })
        assert committed.status_code == 201
        body = committed.json()
        assert body["files"] == ["api-new.txt"]
        assert body["count"] == 1
        assert body["remaining"] == 1

        invalid = client.post("/api/git/commit", json={
            "repo": str(repo), "message": "bad", "files": ["../secret"],
        })
        assert invalid.status_code == 422
        assert "不合法" in invalid.json()["detail"]


def test_api_gitignore_edit_and_worktree_branch_switch(repository, service):
    repo, worktree = repository
    git(repo, "branch", "topic/api-switch", "main")

    with service() as client:
        initial = client.get("/api/git/gitignore", params={
            "repo": str(repo), "path": str(worktree),
        })
        assert initial.status_code == 200
        assert initial.json()["exists"] is False

        changed = client.post("/api/git/checkout", json={
            "repo": str(repo), "path": str(worktree), "branch": "topic/api-switch",
        })
        assert changed.status_code == 200
        assert changed.json()["branch"] == "topic/api-switch"
        assert git(worktree, "branch", "--show-current") == "topic/api-switch"

        saved = client.put("/api/git/gitignore", json={
            "repo": str(repo), "path": str(worktree),
            "content": ".cache/\n*.tmp\n",
        })
        assert saved.status_code == 200
        assert saved.json()["changed"] is True
        assert (worktree / ".gitignore").read_text(encoding="utf-8") == ".cache/\n*.tmp\n"


def test_api_ignore_selected_files(repository, service):
    repo, worktree = repository
    (worktree / "output.tmp").write_text("runtime\n", encoding="utf-8")

    with service() as client:
        ignored = client.post("/api/git/gitignore/files", json={
            "repo": str(repo), "path": str(worktree), "files": ["output.tmp"],
        })
        assert ignored.status_code == 200
        assert ignored.json()["added"] == ["/output.tmp"]
        listing = client.get("/api/git/changes", params={
            "repo": str(repo), "path": str(worktree),
        }).json()
        assert [item["path"] for item in listing["files"]] == [".gitignore"]


def _conflict(repo, worktree):
    (worktree / "README.md").write_text("feature version\n", encoding="utf-8")
    git(worktree, "commit", "-am", "feature edit")
    (repo / "README.md").write_text("main version\n", encoding="utf-8")
    git(repo, "commit", "-am", "main edit")
    with pytest.raises(git_tree.GitError, match="合并未完成"):
        git_tree.merge_branch(str(repo), source="feature/topology", target="main")


def test_conflict_state_detail_resolve_and_continue(repository):
    repo, worktree = repository
    _conflict(repo, worktree)

    state = git_tree.operation_state(str(repo))
    assert state["operation"] == "merge"
    assert state["in_progress"] is True
    assert state["conflict_count"] == 1
    assert state["conflicted"][0]["path"] == "README.md"
    assert state["conflicted"][0]["ours"] and state["conflicted"][0]["theirs"]

    detail = git_tree.conflict_detail(str(repo), file="README.md")
    assert detail["ours"].strip() == "main version"
    assert detail["theirs"].strip() == "feature version"
    assert detail["working"].strip().startswith("<<<<<<<")

    resolved = git_tree.resolve_conflict(str(repo), action="take-theirs", file="README.md")
    assert resolved["conflict_count"] == 0
    assert resolved["in_progress"] is True

    done = git_tree.resolve_conflict(str(repo), action="continue")
    assert done["in_progress"] is False
    assert (repo / "README.md").read_text(encoding="utf-8").strip() == "feature version"


def test_conflict_abort_restores_clean_worktree(repository):
    repo, worktree = repository
    _conflict(repo, worktree)

    state = git_tree.resolve_conflict(str(repo), action="abort")

    assert state["in_progress"] is False
    assert git(repo, "status", "--porcelain") == ""
    assert (repo / "README.md").read_text(encoding="utf-8").strip() == "main version"


def test_conflict_rejects_path_escape(repository):
    repo, worktree = repository
    _conflict(repo, worktree)

    with pytest.raises(git_tree.GitError, match="工作树内部"):
        git_tree.conflict_detail(str(repo), file="../outside.txt")


def test_api_conflict_state_and_abort(repository, service):
    repo, worktree = repository
    _conflict(repo, worktree)

    with service() as client:
        state = client.get("/api/git/state", params={"repo": str(repo)})
        assert state.status_code == 200
        assert state.json()["operation"] == "merge"

        detail = client.get("/api/git/conflicts", params={
            "repo": str(repo), "file": "README.md",
        })
        assert detail.status_code == 200
        assert "feature version" in detail.json()["theirs"]

        aborted = client.post("/api/git/conflicts/action", json={
            "repo": str(repo), "action": "abort",
        })
        assert aborted.status_code == 200
        assert aborted.json()["in_progress"] is False


def test_operation_log_reflog_and_restore_branch(repository, service):
    repo, _ = repository
    reflog = git_tree.reflog(str(repo), ref="main")
    assert reflog["entries"]
    assert reflog["entries"][0]["short"]

    with service() as client:
        (repo / "logged.txt").write_text("logged\n", encoding="utf-8")
        committed = client.post("/api/git/commit", json={
            "repo": str(repo), "message": "logged commit", "all": True,
        })
        assert committed.status_code == 201

        logged = client.get("/api/git/operations/log", params={"repo": str(repo)})
        assert logged.status_code == 200
        entry = logged.json()["entries"][0]
        assert entry["action"] == "commit"
        assert entry["status"] == "success"
        assert entry["ref_count"] > 0
        assert entry["before_short"] and entry["after_short"] != entry["before_short"]

        entries = client.get("/api/git/reflog", params={"repo": str(repo), "ref": "main"})
        assert entries.status_code == 200
        assert entries.json()["entries"]
        restored = client.post("/api/git/reflog/restore", json={
            "repo": str(repo), "ref": "main", "sha": reflog["entries"][0]["sha"],
            "mode": "branch", "name": "restore/reflog-test",
        })
        assert restored.status_code == 200
        assert restored.json()["branch"] == "restore/reflog-test"
        assert git(repo, "rev-parse", "restore/reflog-test") == reflog["entries"][0]["sha"]

        unsafe = client.post("/api/git/reflog/restore", json={
            "repo": str(repo), "sha": reflog["entries"][0]["sha"], "mode": "reset",
        })
        assert unsafe.status_code == 422
        assert "确认" in unsafe.json()["detail"]


def test_batch_preview_then_rebase(repository):
    repo, _ = repository
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    git_tree.init(connection)
    main_before = git(repo, "rev-parse", "main")
    step = git_tree.BatchStep(type="rebase", source="feature/topology", target="main")

    preview = git_tree.batch_operations(
        connection, repo=str(repo), steps=[step], dry_run=True,
    )
    assert preview["ok"] is True
    assert preview["steps"][0]["ready"] is True
    assert "rebase" in preview["steps"][0]["command"]
    assert git(repo, "rev-parse", "main") == main_before

    result = git_tree.batch_operations(
        connection, repo=str(repo), steps=[step], dry_run=False,
    )
    assert result["ok"] is True
    assert result["steps"][0]["status"] == "success"
    assert git(repo, "merge-base", "--is-ancestor", "main", "feature/topology") == ""
    assert any(item["action"] == "batch-rebase"
               for item in git_tree.operation_log(connection, str(repo))["entries"])


def test_batch_stops_when_a_step_is_not_ready(repository):
    repo, _ = repository
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    git_tree.init(connection)
    step = git_tree.BatchStep(type="rebase", source="missing-branch", target="main")

    preview = git_tree.batch_operations(
        connection, repo=str(repo), steps=[step], dry_run=True,
    )
    assert preview["ok"] is False
    assert preview["steps"][0]["ready"] is False
    with pytest.raises(git_tree.GitError, match="尚未就绪"):
        git_tree.batch_operations(connection, repo=str(repo), steps=[step], dry_run=False)


def test_topology_scope_and_branch_filter(repository):
    repo, _ = repository
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    git_tree.init(connection)
    feature_sha = git(repo, "rev-parse", "feature/topology")
    main_sha = git(repo, "rev-parse", "main")

    unmerged = git_tree.topology(connection, repo=str(repo), scope="unmerged")
    assert unmerged["filter"] == {
        "branch": "", "branches": [], "missing": [], "scope": "unmerged",
    }
    assert all(lane["merged"] is False for lane in unmerged["lanes"])
    assert feature_sha in {item["sha"] for item in unmerged["graph"]["commits"]}
    assert main_sha in {item["sha"] for item in unmerged["graph"]["commits"]}

    filtered = git_tree.topology(connection, repo=str(repo), branch="feature/topology")
    assert filtered["filter"]["branch"] == "feature/topology"
    assert [lane["branch"] for lane in filtered["lanes"]] == ["feature/topology"]
    assert feature_sha in {item["sha"] for item in filtered["graph"]["commits"]}
    with pytest.raises(git_tree.GitError, match="找不到这个筛选分支"):
        git_tree.topology(connection, repo=str(repo), branch="missing")


def test_topology_accepts_multiple_focus_branches_and_reports_missing(repository):
    repo, _ = repository
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    git_tree.init(connection)
    feature_sha = git(repo, "rev-parse", "feature/topology")
    main_sha = git(repo, "rev-parse", "main")
    git(repo, "remote", "add", "upstream", "https://example.com/upstream.git")
    git(repo, "update-ref", "refs/remotes/upstream/main", "main")

    focused = git_tree.topology(
        connection, repo=str(repo),
        branches=["feature/topology", "origin/main", "upstream/main", "missing"],
    )
    assert focused["filter"]["branches"] == [
        "feature/topology", "origin/main", "upstream/main",
    ]
    assert focused["filter"]["missing"] == ["missing"]
    assert [lane["branch"] for lane in focused["lanes"]] == ["feature/topology"]
    shas = {item["sha"] for item in focused["graph"]["commits"]}
    assert {feature_sha, main_sha} <= shas

    combined = git_tree.topology(
        connection, repo=str(repo), branches=["feature/topology", "origin/main"],
        scope="unmerged",
    )
    assert all(lane["merged"] is False for lane in combined["lanes"])
    assert feature_sha in {item["sha"] for item in combined["graph"]["commits"]}


def test_topology_focus_limit_and_merge_ancestry(repository):
    repo, _ = repository
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    git_tree.init(connection)
    git(repo, "merge", "--no-ff", "feature/topology", "-m", "merge feature")
    merge_sha = git(repo, "rev-parse", "main")

    merged = git_tree.topology(connection, repo=str(repo), branches=["main"])
    commits = {item["sha"]: item for item in merged["graph"]["commits"]}
    assert merge_sha in commits
    assert len(commits[merge_sha]["parents"]) == 2
    assert set(commits[merge_sha]["parents"]) <= set(commits)

    with pytest.raises(git_tree.GitError, match="一次最多关注 64 个分支"):
        git_tree.topology(
            connection, repo=str(repo),
            branches=[f"missing/{index}" for index in range(65)],
        )


def test_topology_exposes_pr_merge_records_for_squash_visualization(repository):
    repo, _ = repository
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    git_tree.init(connection)
    key = git_tree._repo_key(str(repo))
    git_tree._record(
        connection, key, "github-pr-merge", "success", "feature", "main",
        "a" * 40, "b" * 40, "", "PR #16 已合并（Squash） · 已快进本地 main。",
    )
    git_tree._record(
        connection, key, "github-pr-merge", "success", "feature", "main",
        "c" * 40, "d" * 40, "", "PR #17 已合并 · 已快进本地 main。",
    )

    records = git_tree.topology(connection, repo=str(repo))["merge_records"]
    squash = next(item for item in records if item["number"] == 16)
    legacy = next(item for item in records if item["number"] == 17)
    assert squash["method"] == "squash"
    assert squash["source_sha"] == "a" * 40
    assert squash["target_sha"] == "b" * 40
    assert legacy["method"] == ""


def test_worktree_lock_blocks_sync_and_unlock(repository):
    repo, worktree = repository

    locked = git_tree.set_worktree_lock(str(repo), path=str(worktree), locked=True,
                                        reason="agent busy")
    assert locked["locked"] is True
    info = git_tree.overview(str(repo))
    item = next(row for row in info["worktrees"] if row["path"] == str(worktree))
    assert item["locked"] is True
    assert item["lock_reason"] == "agent busy"
    with pytest.raises(git_tree.GitError, match="工作树已锁定"):
        git_tree.sync_worktree(str(repo), path=str(worktree))

    unlocked = git_tree.set_worktree_lock(str(repo), path=str(worktree), locked=False)
    assert unlocked["locked"] is False
    info = git_tree.overview(str(repo))
    item = next(row for row in info["worktrees"] if row["path"] == str(worktree))
    assert item["locked"] is False


def test_api_batch_preview_does_not_mutate(repository, service):
    repo, _ = repository
    main_before = git(repo, "rev-parse", "main")

    with service() as client:
        preview = client.post("/api/git/batch", json={
            "repo": str(repo), "dry_run": True,
            "steps": [{"type": "rebase", "source": "feature/topology", "target": "main"}],
        })
        assert preview.status_code == 200
        assert preview.json()["ok"] is True
        assert preview.json()["steps"][0]["command"]
        assert git(repo, "rev-parse", "main") == main_before


def test_api_batch_delete_worktrees_starts_jobs_and_reports_failures(
    repository, service, tmp_path,
):
    repo, worktree = repository
    extra = tmp_path / "batch-extra"
    git(repo, "worktree", "add", "-b", "batch/extra", str(extra), "main")
    missing = tmp_path / "missing-worktree"

    with service() as client:
        empty = client.post("/api/git/worktrees/delete/batch", json={
            "repo": str(repo), "paths": [],
        })
        assert empty.status_code == 422

        response = client.post("/api/git/worktrees/delete/batch", json={
            "repo": str(repo),
            "paths": [str(worktree), str(extra), str(worktree), str(missing)],
            "force": False,
        })
        assert response.status_code == 202
        body = response.json()
        assert body["started"] == 2
        assert body["failed"] == 1
        assert len(body["items"]) == 3
        jobs = [item["job"] for item in body["items"] if item["ok"]]
        failed = [item for item in body["items"] if not item["ok"]]
        assert failed[0]["path"] == str(missing)
        assert "工作树" in failed[0]["error"]

        deadline = time.time() + 30
        statuses = []
        while time.time() < deadline:
            statuses = [
                client.get(
                    f"/api/git/worktrees/delete/jobs/{job['job_id']}"
                ).json()["status"]
                for job in jobs
            ]
            if all(status in ("succeeded", "failed", "cancelled") for status in statuses):
                break
            time.sleep(0.1)
        assert statuses and all(status == "succeeded" for status in statuses)
        assert not worktree.exists()
        assert not extra.exists()
        branches = git(repo, "branch", "--format=%(refname:short)").splitlines()
        assert "feature/topology" in branches
        assert "batch/extra" in branches


def test_api_worktree_delete_requires_fresh_confirmation_snapshot(
    repository, service,
):
    repo, worktree = repository
    (repo / ".git" / "info" / "exclude").write_text(".trash/\n", encoding="utf-8")
    (worktree / ".trash").mkdir()
    trash_file = worktree / ".trash" / "old.txt"
    trash_file.write_text("first", encoding="utf-8")

    with service() as client:
        first = client.post("/api/git/worktrees/delete/start", json={
            "repo": str(repo), "path": str(worktree),
        })
        assert first.status_code == 409, first.text
        detail = first.json()["detail"]
        assert detail["code"] == "worktree_delete_confirmation_required"
        confirmation = detail["confirmation"]
        assert ".trash/" in confirmation["scope"]["ignored"]
        assert "无法通过 Git 恢复" in confirmation["message"]
        old_token = confirmation["token"]
        assert worktree.is_dir()

        trash_file.write_text("changed", encoding="utf-8")
        stale = client.post("/api/git/worktrees/delete/start", json={
            "repo": str(repo),
            "path": str(worktree),
            "confirmation_token": old_token,
        })
        assert stale.status_code == 409, stale.text
        refreshed = stale.json()["detail"]["confirmation"]
        assert refreshed["token"] != old_token
        assert worktree.is_dir()

        started = client.post("/api/git/worktrees/delete/start", json={
            "repo": str(repo),
            "path": str(worktree),
            "confirmation_token": refreshed["token"],
        })
        assert started.status_code == 202, started.text
        job_id = started.json()["job_id"]
        deadline = time.time() + 30
        status = ""
        while time.time() < deadline:
            status = client.get(
                f"/api/git/worktrees/delete/jobs/{job_id}",
            ).json()["status"]
            if status in ("succeeded", "failed", "cancelled"):
                break
            time.sleep(0.1)
        assert status == "succeeded"
        assert not worktree.exists()


def test_api_batch_delete_prompts_before_starting_any_job(
    repository, service, tmp_path,
):
    repo, worktree = repository
    extra = tmp_path / "batch-confirm"
    git(repo, "worktree", "add", "-b", "batch/confirm", str(extra), "main")
    (worktree / "data").mkdir()
    (worktree / "data" / "local.txt").write_text("local", encoding="utf-8")

    with service() as client:
        first = client.post("/api/git/worktrees/delete/batch", json={
            "repo": str(repo),
            "paths": [str(worktree), str(extra)],
        })
        assert first.status_code == 409, first.text
        detail = first.json()["detail"]
        assert detail["code"] == "worktree_delete_confirmation_required"
        assert len(detail["items"]) == 1
        assert detail["items"][0]["path"] == str(worktree)
        assert worktree.is_dir() and extra.is_dir()
        token = detail["items"][0]["confirmation"]["token"]

        started = client.post("/api/git/worktrees/delete/batch", json={
            "repo": str(repo),
            "paths": [str(worktree), str(extra)],
            "confirmations": {str(worktree): token},
        })
        assert started.status_code == 202, started.text
        body = started.json()
        assert body["started"] == 2 and body["failed"] == 0
        job_ids = [item["job"]["job_id"] for item in body["items"] if item["ok"]]
        deadline = time.time() + 30
        statuses = []
        while time.time() < deadline:
            statuses = [
                client.get(
                    f"/api/git/worktrees/delete/jobs/{job_id}",
                ).json()["status"]
                for job_id in job_ids
            ]
            if all(status in ("succeeded", "failed", "cancelled") for status in statuses):
                break
            time.sleep(0.1)
        assert statuses == ["succeeded", "succeeded"]
        assert not worktree.exists() and not extra.exists()
