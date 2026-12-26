import json
import subprocess
from uuid import uuid4

from fastapi.testclient import TestClient

import main_agent_workspaces
import main_agents
import repositories
from main import create_app


BASE = "http://127.0.0.1:8131"
WORKBENCH = "/api/workbench"


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()


def make_repository(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "config", "user.name", "FlowPilot Test")
    git(root, "config", "user.email", "flowpilot@example.test")
    (root / "README.md").write_text("# test\n", encoding="utf-8")
    git(root, "add", "README.md")
    git(root, "commit", "-m", "initial")
    return root


def add_worktree(root, path, branch):
    git(root, "worktree", "add", "-b", branch, str(path), "main")
    return path


def service(tmp_path):
    client = TestClient(
        create_app(tmp_path / "main-agents.sqlite3"),
        base_url=BASE,
    )
    session = client.get("/api/workbench/session", headers={"Origin": BASE})
    assert session.status_code == 200
    client.headers.update({
        "Origin": BASE,
        "X-Workbench-Token": session.json()["token"],
    })
    return client


def insert_agent(client, root, worktree, branch):
    requirement_id = str(uuid4())
    agent_id = str(uuid4())
    context = {
        "workspace": {
            "repo_root": str(root.resolve()),
            "worktree_path": str(worktree.resolve()),
            "branch": branch,
            "git_dir": git(worktree, "rev-parse", "--absolute-git-dir"),
        }
    }
    with client.app.state.connect() as conn:
        conn.execute(
            """
            INSERT INTO requirement(
                id,title,detail,status,priority,assignee,tags,project_repo,repo,
                branch,worktree,position,created,updated
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                requirement_id,
                "summary list",
                "summary list",
                "doing",
                "medium",
                "",
                "[]",
                str(root),
                str(root),
                branch,
                str(worktree),
                1,
                "2026-12-24T00:00:00+00:00",
                "2026-12-24T00:00:00+00:00",
            ),
        )
        conn.execute(
            """
            INSERT INTO wb_main_agent(
                id,requirement_id,requirement_title,repo_root,branch,worktree_path,
                base_commit,context_json,created,updated
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (
                agent_id,
                requirement_id,
                "summary list",
                str(root),
                branch,
                str(worktree),
                "abc123",
                json.dumps(context, ensure_ascii=False),
                "2026-12-24T00:00:00+00:00",
                "2026-12-24T00:00:00+00:00",
            ),
        )
    return agent_id, requirement_id


def active_rows(client):
    with client.app.state.connect() as conn:
        return conn.execute(
            "SELECT * FROM wb_main_agent WHERE archived_at=''"
        ).fetchall()


def test_session_list_is_database_only_and_does_not_run_git(tmp_path, monkeypatch):
    root = make_repository(tmp_path)
    first = add_worktree(root, tmp_path / "worktree-one", "feat/one")
    second = add_worktree(root, tmp_path / "worktree-two", "feat/two")
    with service(tmp_path) as client:
        insert_agent(client, root, first, "feat/one")
        insert_agent(client, root, second, "feat/two")

        requests = []
        monkeypatch.setattr(
            main_agent_workspaces,
            "request_calibration",
            lambda connect, rows: requests.append(len(rows)) or False,
        )
        monkeypatch.setattr(
            repositories,
            "_git",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("list GET must not start Git")
            ),
        )
        monkeypatch.setattr(
            main_agents,
            "_reconcile_agent_workspace",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("list GET must not reconcile per session")
            ),
        )
        monkeypatch.setattr(
            main_agents,
            "executor_catalog",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("list GET must reuse cached executor data")
            ),
        )

        response = client.get(f"{WORKBENCH}/main-agents")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["counts"] == {"active": 2, "archived": 0}
    assert len(payload["items"]) == 2
    assert requests == [2]
    assert all("context_packet" not in item for item in payload["items"])
    assert all("context_json" not in item for item in payload["items"])
    assert all("context_notes" not in item for item in payload["items"])
    assert all(item["workspace_exists"] is True for item in payload["items"])


def test_workspace_calibration_batches_by_repository_and_caches_unchanged_agents(
    tmp_path, monkeypatch
):
    root = make_repository(tmp_path)
    first = add_worktree(root, tmp_path / "worktree-one", "feat/one")
    second = add_worktree(root, tmp_path / "worktree-two", "feat/two")
    with service(tmp_path) as client:
        insert_agent(client, root, first, "feat/one")
        insert_agent(client, root, second, "feat/two")
        connect = client.app.state.connect
        rows = active_rows(client)

        original_git = repositories._git
        calls = []

        def tracked_git(path, *args, **kwargs):
            calls.append(tuple(args))
            return original_git(path, *args, **kwargs)

        monkeypatch.setattr(repositories, "_git", tracked_git)
        assert main_agent_workspaces.request_calibration(connect, rows) is True
        assert main_agent_workspaces.wait_for_calibration(connect, timeout=5)
        assert [args[:3] for args in calls].count(("worktree", "list", "--porcelain")) == 1

        changed_rows = active_rows(client)
        assert main_agent_workspaces.request_calibration(connect, changed_rows) is False
        assert main_agent_workspaces.wait_for_calibration(connect, timeout=5)
        assert [args[:3] for args in calls].count(("worktree", "list", "--porcelain")) == 1

        with connect() as conn:
            stored = conn.execute(
                "SELECT context_json FROM wb_main_agent ORDER BY id"
            ).fetchall()
        states = [json.loads(row["context_json"])["workspace"] for row in stored]
        assert all(item["exists"] is True for item in states)
        assert all(item["status"] == "ok" for item in states)
        assert all(item["checked_at"] for item in states)

        monkeypatch.setattr(
            main_agent_workspaces,
            "request_calibration",
            lambda *args, **kwargs: False,
        )
        with connect() as conn:
            row = conn.execute(
                "SELECT id, context_json FROM wb_main_agent ORDER BY id LIMIT 1"
            ).fetchone()
            cached = json.loads(row["context_json"])
            cached["workspace"]["exists"] = False
            conn.execute(
                "UPDATE wb_main_agent SET context_json=? WHERE id=?",
                (json.dumps(cached), row["id"]),
            )
        response = client.get(f"{WORKBENCH}/main-agents")
        assert response.status_code == 200, response.text
        items = response.json()["items"]
        assert any(item["workspace_exists"] is False for item in items)
        assert all(item["workspace_state"] == "ok" for item in items)


def test_background_calibration_recovers_a_moved_worktree(tmp_path, monkeypatch):
    root = make_repository(tmp_path)
    worktree = add_worktree(root, tmp_path / "worktree-one", "feat/moved")
    with service(tmp_path) as client:
        agent_id, requirement_id = insert_agent(client, root, worktree, "feat/moved")
        rows = active_rows(client)
        moved = tmp_path / "worktree-moved"
        renamed_branch = "feat/moved-renamed"
        git(worktree, "branch", "-m", "feat/moved", renamed_branch)
        worktree.rename(moved)

        monkeypatch.setattr(
            main_agent_workspaces,
            "request_calibration",
            lambda *args, **kwargs: False,
        )
        stats, _ = main_agent_workspaces.calibrate_database(client.app.state.connect)
        assert stats["repositories"] == 1
        assert stats["updated"] == 1

        with client.app.state.connect() as conn:
            stored = conn.execute(
                "SELECT branch, worktree_path, context_json FROM wb_main_agent WHERE id=?",
                (agent_id,),
            ).fetchone()
            requirement = conn.execute(
                "SELECT branch, worktree FROM requirement WHERE id=?",
                (requirement_id,),
            ).fetchone()
        workspace = json.loads(stored["context_json"])["workspace"]
        assert stored["branch"] == renamed_branch
        assert stored["worktree_path"] == str(moved.resolve())
        assert workspace["branch"] == renamed_branch
        assert workspace["worktree_path"] == str(moved.resolve())
        assert workspace["exists"] is True
        assert requirement["branch"] == renamed_branch
        assert requirement["worktree"] == str(moved.resolve())

        response = client.get(f"{WORKBENCH}/main-agents")
    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["branch"] == renamed_branch
    assert item["worktree_path"] == str(moved.resolve())
    assert rows
