from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import subprocess
import os
import sqlite3
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest

import conflict_agent
import conflict_repo_lock
import kanban
import main_agents
import github_pr
import github_issues
import harness
import sqlite_runtime
from main import create_app


def test_workspace_uses_origin_without_upstream(monkeypatch, tmp_path):
    origin = {"full_name": "owner/repo", "owner": "owner", "name": "repo", "default_branch": "main"}
    monkeypatch.setattr(github_pr.git_tree, "_repo", lambda repo: tmp_path)
    monkeypatch.setattr(github_pr.git_tree, "_remote_names", lambda base: ["origin"])
    monkeypatch.setattr(github_pr.git_tree, "_remote_url", lambda base, remote: "https://github.com/owner/repo.git")
    monkeypatch.setattr(github_pr, "parse_github_remote", lambda url: origin.copy())
    monkeypatch.setattr(github_pr, "_default_branch", lambda base, remote: "main")
    workspace = github_pr._workspace(tmp_path, require_upstream=True)
    assert workspace["base"] == origin | {
        "remote": "origin", "default_branch": "main", "git_url": "https://github.com/owner/repo.git",
    }
    assert "git_url" not in github_pr._workspace_public(workspace)["base"]
    assert workspace["is_fork"] is False


def test_create_mcp_config_accepts_path_database(tmp_path):
    config_path, args = harness.create_mcp_config("claude", Path("C:/tmp/test.db"), "a1", "m1")
    try:
        assert config_path
        config = json.loads(Path(config_path).read_text(encoding="utf-8"))
        server = config["mcpServers"]["flowpilot"]
        assert server["command"] == sys.executable
        assert server["args"] == [
            "-m", "harness.mcp_bridge",
            "--db", str(Path("C:/tmp/test.db")),
            "--agent-id", "a1", "--turn-id", "m1",
        ]
        backend_dir = str(Path(harness.__file__).resolve().parent.parent)
        assert server["env"] == {"PYTHONPATH": backend_dir}
        assert "--mcp-config" in args

        db_path = tmp_path / "mcp.sqlite3"
        env = os.environ.copy()
        env.update(server["env"])
        result = subprocess.run(
            [server["command"], *server["args"], "--db", str(db_path)],
            input='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n',
            capture_output=True, text=True, env=env, timeout=15,
        )
        assert result.returncode == 0, result.stderr
        response = json.loads(result.stdout.strip())
        assert response["jsonrpc"] == "2.0" and response["id"] == 1
        assert response["result"]["serverInfo"]["name"] == "flowpilot-harness-mcp"
    finally:
        if config_path:
            Path(config_path).unlink(missing_ok=True)


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)


def _client(tmp_path):
    client = TestClient(create_app(tmp_path / "conflict.sqlite3"), base_url="http://127.0.0.1:8131")
    session = client.get("/api/workbench/session", headers={"Origin": "http://127.0.0.1:8131"})
    client.headers.update({"Origin": "http://127.0.0.1:8131", "X-Workbench-Token": session.json()["token"]})
    return client


def _repo(tmp_path):
    root, worktree = tmp_path / "repo", tmp_path / "worktree"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.test")
    (root / "README.md").write_text("seed\n", encoding="utf-8")
    (root / "AGENTS.md").write_text(
        "```powershell\npython -m pytest -q\nnode --test\nnpm test\n"
        "python -m compileall -q backend\n```\n", encoding="utf-8",
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "seed")
    _git(root, "worktree", "add", "-b", "feature/conflict", str(worktree), "main")
    return root, worktree


def _advance_base(root):
    (root / "README.md").write_text("updated base\n", encoding="utf-8")
    _git(root, "commit", "-am", "advance base")


@pytest.fixture
def requirement_lock_remote(tmp_path, monkeypatch):
    remote = tmp_path / "锁.git"
    remote.mkdir()
    _git(remote, "init", "--bare")
    monkeypatch.setattr(github_pr, "_workspace", lambda repo, require_upstream=False: {
        "path": Path(repo),
        "origin": {"full_name": "owner/repo"},
        "base": {"full_name": "owner/repo", "owner": "owner", "name": "repo", "git_url": str(remote)},
    })
    return remote


def _requirement(client, root, worktree, **fields):
    card = client.post("/api/kanban", json={"title": "Requirement title", "detail": "Issue requirement details", "project_repo": str(root)}).json()
    with client.app.state.connect() as conn:
        conn.execute("UPDATE requirement SET status='ready', branch=?,worktree=?,project_repo=?,pr_number=?,pr_url=?,pr_title=?,pr_body=?,pr_base=?,pr_head=?,pr_state=? WHERE id=?",
                     ("feature/conflict", str(worktree), str(root), fields.get("pr_number", 42), fields.get("pr_url", "https://github.test/pr/42"), fields.get("pr_title", "PR 冲突标题"), fields.get("pr_body", "PR 描述中的验收要求"), fields.get("pr_base", "main"), "feature/conflict", fields.get("pr_state", "open"), card["id"]))
        conn.commit()
    return card["id"]


def _awaiting(client, session_id):
    with client.app.state.connect() as conn:
        conn.execute(
            "UPDATE wb_conflict_session SET status='awaiting_acceptance',"
            "pr_head_sha='' WHERE id=?",
            (session_id,),
        )
        conn.commit()


def _enable_draft_agent(client, agent_id, monkeypatch, *, commit=None, pr=None, calls=None):
    with client.app.state.connect() as conn:
        conn.execute(
            """UPDATE wb_main_agent
               SET executor_kind='cli', executor_id='codex', executor_name='Codex CLI',
                   execution_mode='code', status='waiting', last_error='',
                   external_session_id='thread-original',
                   external_turn_id='turn-original', updated='2026-12-21T00:00:00+00:00'
               WHERE id=?""",
            (agent_id,),
        )
        conn.commit()
    recorded = calls if calls is not None else []
    commit_reply = commit or {
        "title": "feat: 根据真实差异生成 Commit 文案",
        "body": "## 本次改动\n- 根据当前未提交改动的真实差异生成说明。",
    }
    pr_reply = pr or {
        "title": "feat: 根据真实差异生成 PR 文案",
        "background": "根据需求上下文与分支完整代码差异整理本次改动。",
        "changes": ["新增并调整了需求相关的真实功能。"],
        "compatibility": ["未发现明确的破坏性接口或数据格式变更。"],
    }

    def fake_run_turn(**kwargs):
        recorded.append(kwargs)
        prompt_text = str(kwargs.get("user_input") or "")
        reply = pr_reply if "生成 PR 标题和说明" in prompt_text else commit_reply
        return {
            "reply": json.dumps(reply, ensure_ascii=False),
            "external_session_id": "thread-ephemeral",
            "external_turn_id": "turn-ephemeral",
        }

    monkeypatch.setattr(main_agents.codex_main_agent, "run_turn", fake_run_turn)
    return recorded, commit_reply, pr_reply


def _agent_state(client, agent_id):
    with client.app.state.connect() as conn:
        row = conn.execute(
            "SELECT status, external_session_id, external_turn_id FROM wb_main_agent WHERE id=?",
            (agent_id,),
        ).fetchone()
        count = conn.execute(
            "SELECT COUNT(*) FROM wb_main_agent_message WHERE agent_id=?",
            (agent_id,),
        ).fetchone()[0]
    return dict(row), count


def _insert_dialogue(client, agent_id, role, content):
    with client.app.state.connect() as conn:
        conn.execute(
            """INSERT INTO wb_main_agent_message(id,agent_id,role,content,metadata,created)
               VALUES(?,?,?,?,?,?)""",
            (
                str(uuid4()), agent_id, role, content, "{}",
                "2026-12-21T00:00:00+00:00",
            ),
        )
        conn.commit()


def test_kanban_pr_fields_and_main_agent_acceptance(tmp_path, monkeypatch):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    _git(worktree, "checkout", "-b", "feature/x")
    (worktree / "feature.py").write_text(
        "def kanban_pr_field():\n    return 'ok'\n", encoding="utf-8",
    )
    _git(worktree, "add", "feature.py")
    _git(worktree, "commit", "-m", "feat: 增加看板 PR 字段")
    card = client.post("/api/kanban", json={"title": "Requirement title"}).json()
    fields = {"pr_number": 12, "pr_url": "https://github.test/pr/12", "pr_title": "标题", "pr_body": "描述", "pr_base": "main", "pr_head": "feature/x", "pr_state": "open"}
    response = client.patch(f"/api/kanban/{card['id']}", json=fields)
    assert response.status_code == 200
    assert {key: response.json()[key] for key in fields} == fields
    with client.app.state.connect() as conn:
        conn.execute("UPDATE requirement SET status='doing',branch='feature/x',worktree=?,project_repo=?,github_number=73,github_url='https://github.test/issues/73',detail='Issue requirement details',pr_title='',pr_body='' WHERE id=?", (str(worktree), str(root), card["id"]))
        conn.commit()
    agent_id = main_agents.ensure_for_requirement(client.app.state.connect, card["id"])["id"]
    calls, _, pr_reply = _enable_draft_agent(client, agent_id, monkeypatch)
    state_before, count_before = _agent_state(client, agent_id)
    pr = {"number": 88, "html_url": "https://github.test/pr/88", "title": "匹配 PR", "body": "PR 内容", "state": "open", "base": {"ref": "main"}, "head": {"ref": "feature/x"}}
    monkeypatch.setattr(main_agents.github_pr, "list_pulls", lambda *a, **k: {"pulls": [pr]})
    preview = client.get(f"/api/workbench/main-agents/{agent_id}/acceptance-preview").json()
    assert preview["matched"] and preview["source"] == "github_pr"
    assert preview["pr_number"] == 88
    assert preview["pr_title"] == pr_reply["title"]
    assert preview["generated_by"].startswith("Codex CLI")
    assert "- 需求：Requirement title" in preview["pr_body"]
    assert "Closes #73" in preview["pr_body"]
    assert "kanban_pr_field" in calls[0]["user_input"]
    assert "feat: 增加看板 PR 字段" in calls[0]["user_input"]
    assert calls[0]["ephemeral"] is True
    assert calls[0]["external_session_id"] == ""
    assert calls[0]["mode"] == "readonly"
    assert calls[0]["tools"] == []
    monkeypatch.setattr(main_agents.github_pr, "list_pulls", lambda *a, **k: {"pulls": []})
    preview = client.get(f"/api/workbench/main-agents/{agent_id}/acceptance-preview").json()
    assert preview["matched"] is False and preview["source"] == "issue"
    assert preview["pr_number"] is None
    assert preview["pr_title"] == pr_reply["title"]
    assert "- 需求：Requirement title" in preview["pr_body"]
    assert "Closes #73" in preview["pr_body"]
    state_after, count_after = _agent_state(client, agent_id)
    assert state_after == state_before
    assert count_after == count_before
    accepted = client.post(f"/api/workbench/main-agents/{agent_id}/accept", json={**{k: preview[k] for k in fields}, "create_pr": False})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["requirement"]["status"] == "ready"
    assert accepted.json()["agent"]["status"] == "done"
    assert {key: accepted.json()["requirement"][key] for key in fields} == {key: preview[key] for key in fields}
    with client.app.state.connect() as conn:
        event = conn.execute("SELECT metadata FROM wb_main_agent_message WHERE agent_id=? ORDER BY rowid DESC LIMIT 1", (agent_id,)).fetchone()
    assert json.loads(event[0])["event"] == "accepted"


def test_acceptance_creates_real_pr_and_saves_details(tmp_path, monkeypatch):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    card = client.post("/api/kanban", json={"title": "Create PR", "project_repo": str(root)}).json()
    with client.app.state.connect() as conn:
        conn.execute("UPDATE requirement SET status='doing',branch='feature/conflict',worktree=?,project_repo=?,github_number=73,github_url='https://github.test/issues/73' WHERE id=?", (str(worktree), str(root), card["id"]))
        conn.commit()
    agent_id = main_agents.ensure_for_requirement(client.app.state.connect, card["id"])["id"]
    monkeypatch.setattr(main_agents.github_pr, "list_pulls", lambda *a, **k: {"pulls": []})
    calls = []
    def create(conn, body):
        calls.append(body)
        return {"pull": {"number": 91, "html_url": "https://github.test/pr/91", "title": body.title,
                "body": body.body, "state": "open", "base": {"ref": body.base}, "head": {"ref": body.head}}
                }
    monkeypatch.setattr(main_agents.github_pr, "create_pull", create)
    response = client.post(f"/api/workbench/main-agents/{agent_id}/accept", json={"pr_title": "Feature", "pr_body": "Closes #73"})
    assert response.status_code == 200, response.text
    req = response.json()["requirement"]
    assert req["pr_number"] == 91 and req["pr_url"] == "https://github.test/pr/91"
    assert response.json()["agent"]["local_accepted_at"]
    assert response.json()["agent"]["status"] == "done"
    assert calls[0].push and calls[0].head == "feature/conflict"


def test_pr_acceptance_releases_sqlite_lock_during_pr_creation(tmp_path, monkeypatch):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    card = client.post(
        "/api/kanban",
        json={"title": "Concurrent PR", "project_repo": str(root)},
    ).json()
    with client.app.state.connect() as conn:
        conn.execute(
            """UPDATE requirement
               SET status='doing',branch='feature/conflict',worktree=?,project_repo=?
               WHERE id=?""",
            (str(worktree), str(root), card["id"]),
        )
        conn.commit()
    agent_id = main_agents.ensure_for_requirement(
        client.app.state.connect, card["id"],
    )["id"]
    monkeypatch.setattr(main_agents.github_pr, "list_pulls", lambda *a, **k: {"pulls": []})
    creating = threading.Event()
    release = threading.Event()

    def create(conn, body):
        creating.set()
        assert release.wait(5)
        return {
            "pull": {
                "number": 101,
                "html_url": "https://github.test/pr/101",
                "title": body.title,
                "body": body.body,
                "state": "open",
                "base": {"ref": body.base},
                "head": {"ref": body.head},
            },
        }

    monkeypatch.setattr(main_agents.github_pr, "create_pull", create)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            client.post,
            f"/api/workbench/main-agents/{agent_id}/accept",
            json={"pr_title": "Feature", "pr_body": "Closes #73"},
        )
        assert creating.wait(5)
        try:
            with sqlite3.connect(tmp_path / "conflict.sqlite3", timeout=0.2) as other:
                other.execute(
                    "UPDATE requirement SET detail=? WHERE id=?",
                    ("concurrent write", card["id"]),
                )
                other.commit()
        finally:
            release.set()
        response = future.result(timeout=10)
    assert response.status_code == 200, response.text


def test_pr_acceptance_releases_sqlite_lock_during_issue_sync(tmp_path, monkeypatch):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    card = client.post(
        "/api/kanban",
        json={"title": "Concurrent issue sync", "project_repo": str(root)},
    ).json()
    with client.app.state.connect() as conn:
        conn.execute(
            """UPDATE requirement
               SET status='doing',source='github',branch='feature/conflict',
                   worktree=?,project_repo=?,github_number=73,
                   github_url='https://github.test/issues/73'
               WHERE id=?""",
            (str(worktree), str(root), card["id"]),
        )
        conn.commit()
    agent_id = main_agents.ensure_for_requirement(
        client.app.state.connect, card["id"],
    )["id"]
    monkeypatch.setattr(main_agents.github_pr, "list_pulls", lambda *a, **k: {"pulls": []})
    monkeypatch.setattr(main_agents.github_pr, "create_pull", lambda conn, body: {
        "pull": {
            "number": 102,
            "html_url": "https://github.test/pr/102",
            "title": body.title,
            "body": body.body,
            "state": "open",
            "base": {"ref": body.base},
            "head": {"ref": body.head},
        },
    })
    syncing = threading.Event()
    release = threading.Event()

    def sync_issue(conn, repo, current, remote="upstream", **kwargs):
        syncing.set()
        assert release.wait(5)
        return {
            "github_updated_at": "2026-12-23T00:00:00+00:00",
            "github_url": "https://github.test/issues/73?synced=1",
        }

    monkeypatch.setattr(github_issues, "update_issue", sync_issue)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            client.post,
            f"/api/workbench/main-agents/{agent_id}/accept",
            json={"pr_title": "Feature", "pr_body": "Closes #73"},
        )
        assert syncing.wait(5)
        try:
            with sqlite3.connect(tmp_path / "conflict.sqlite3", timeout=0.2) as other:
                other.execute(
                    "UPDATE requirement SET detail=? WHERE id=?",
                    ("concurrent write", card["id"]),
                )
                other.commit()
        finally:
            release.set()
        response = future.result(timeout=10)
    assert response.status_code == 200, response.text
    assert response.json()["requirement"]["github_url"].endswith("?synced=1")


def test_acceptance_preview_calls_ephemeral_main_agent_with_diff_and_dialogue(
    tmp_path, monkeypatch,
):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    (worktree / "feature.py").write_text(
        "def run_cli_only():\n    return True\n",
        encoding="utf-8",
    )
    _git(worktree, "add", "feature.py")
    _git(worktree, "commit", "-m", "补充执行器能力")
    card = client.post("/api/kanban", json={
        "title": "仅允许 CLI 作为执行器",
        "detail": "模型 API 不再作为执行器。",
        "project_repo": str(root),
    }).json()
    with client.app.state.connect() as conn:
        conn.execute(
            """UPDATE requirement
               SET status='doing',branch='feature/conflict',worktree=?,project_repo=?
               WHERE id=?""",
            (str(worktree), str(root), card["id"]),
        )
        conn.commit()
    agent_id = main_agents.ensure_for_requirement(
        client.app.state.connect, card["id"],
    )["id"]
    _insert_dialogue(
        client, agent_id, "user",
        "把模型 API 从执行器移除，只保留纯文本用途。",
    )
    _insert_dialogue(
        client, agent_id, "assistant",
        "已移除 API 执行器，保留需求拆解等纯文本功能。",
    )
    calls, _, pr_reply = _enable_draft_agent(client, agent_id, monkeypatch)
    state_before, count_before = _agent_state(client, agent_id)
    monkeypatch.setattr(main_agents.github_pr, "list_pulls", lambda *a, **k: {"pulls": []})

    preview = client.get(
        f"/api/workbench/main-agents/{agent_id}/acceptance-preview",
    ).json()
    assert preview["pr_title"] == pr_reply["title"]
    assert preview["generated_by"].startswith("Codex CLI")
    body = preview["pr_body"]
    assert "## 背景" in body
    assert "- 需求：仅允许 CLI 作为执行器" in body
    assert "模型 API 不再作为执行器。" in body
    assert "根据需求上下文与分支完整代码差异整理本次改动。" in body
    assert "新增并调整了需求相关的真实功能。" in body
    assert "未发现明确的破坏性接口或数据格式变更。" in body
    assert "## 改动内容" in body
    assert "## 兼容性说明" in body
    assert "## 验证结果" in body
    assert "未检测到可统计的自动化测试结果。" in body

    call = calls[0]
    assert call["ephemeral"] is True
    assert call["external_session_id"] == ""
    assert call["mode"] == "readonly"
    assert call["tools"] == []
    prompt = call["user_input"]
    assert "feature.py" in prompt
    assert "run_cli_only" in prompt
    assert "补充执行器能力" in prompt
    assert "模型 API 不再作为执行器。" in prompt
    assert "把模型 API 从执行器移除，只保留纯文本用途。" in prompt
    assert "已移除 API 执行器，保留需求拆解等纯文本功能。" in prompt
    assert "代码差异和提交记录是主要事实依据" in prompt
    assert "最近对话只用于辅助理解背景" in prompt
    state_after, count_after = _agent_state(client, agent_id)
    assert state_after == state_before
    assert count_after == count_before


def test_acceptance_draft_uses_main_diff_and_recorded_tests(tmp_path, monkeypatch):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    (worktree / "feature.txt").write_text("new result\n", encoding="utf-8")
    _git(worktree, "add", "feature.txt")
    _git(worktree, "commit", "-m", "feat: 增加真实功能结果")
    card = client.post("/api/kanban", json={
        "title": "需求原始标题",
        "detail": "需求原始描述\n需要兼容旧配置与历史缓存。",
        "project_repo": str(root),
    }).json()
    with client.app.state.connect() as conn:
        conn.execute(
            """UPDATE requirement
               SET status='doing',branch='feature/conflict',worktree=?,project_repo=?,
                   github_number=73,github_url='https://github.test/issues/73',
                   detail='需求原始描述
需要兼容旧配置与历史缓存。'
               WHERE id=?""",
            (str(worktree), str(root), card["id"]),
        )
        conn.commit()
    agent_id = main_agents.ensure_for_requirement(
        client.app.state.connect, card["id"],
    )["id"]
    calls, _, pr_draft = _enable_draft_agent(client, agent_id, monkeypatch)
    with client.app.state.connect() as conn:
        conn.execute(
            """INSERT INTO wb_main_agent_event(
                   id,agent_id,turn_message_id,task_id,actor,kind,title,detail,data,created
               ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                "test-event", agent_id, "", "", "main_agent", "command",
                "执行命令: pytest", "退出码: 0",
                json.dumps({
                    "command": "python -m pytest backend/tests/test_example.py",
                    "exit_code": 0,
                    "tests": {"total": 2, "passed": 2},
                }),
                "2026-12-21T00:00:00+00:00",
            ),
        )
        conn.commit()

    monkeypatch.setattr(main_agents.github_pr, "list_pulls", lambda *a, **k: {"pulls": []})
    preview = client.get(
        f"/api/workbench/main-agents/{agent_id}/acceptance-preview",
    ).json()
    body = preview["pr_body"]
    assert preview["pr_title"] == pr_draft["title"]
    headings = ["## 背景", "## 改动内容", "## 兼容性说明", "## 验证结果"]
    assert [body.index(heading) for heading in headings] == sorted(
        body.index(heading) for heading in headings
    )
    assert "- 需求：需求原始标题" in body
    assert f"- 看板需求：`{card['id']}`" in body
    assert "- 关联 Issue：#73（[查看 Issue](https://github.test/issues/73)）" in body
    assert "需求原始描述" in body
    assert "需要兼容旧配置与历史缓存。" in body
    assert "Closes #73" in body
    assert pr_draft["background"] in body
    assert f"- {pr_draft['changes'][0]}" in body
    assert f"- {pr_draft['compatibility'][0]}" in body
    assert "通过 2/2" in body
    assert "## 实现结果" not in body
    assert "## 新增功能" not in body
    assert "## 测试结果" not in body
    prompt = calls[0]["user_input"]
    assert "feature.txt" in prompt
    assert "new result" in prompt
    assert "feat: 增加真实功能结果" in prompt

    created = []
    def create(conn, body):
        created.append(body)
        return {
            "pull": {
                "number": 93, "html_url": "https://github.test/pr/93",
                "title": body.title, "body": body.body, "state": "open",
                "base": {"ref": body.base}, "head": {"ref": body.head},
            },
        }
    monkeypatch.setattr(main_agents.github_pr, "create_pull", create)
    accepted = client.post(
        f"/api/workbench/main-agents/{agent_id}/accept",
        json={"create_pr": True},
    )
    assert accepted.status_code == 200, accepted.text
    assert len(calls) == 2
    assert created[0].title == preview["pr_title"]
    assert created[0].body == preview["pr_body"]
    assert accepted.json()["requirement"]["status"] == "ready"


def test_commit_preview_commits_current_changes_before_pr(tmp_path, monkeypatch):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    (worktree / "README.md").write_text("seed\nupdated\n", encoding="utf-8")
    (worktree / "feature.py").write_text(
        "def build_feature():\n    return 'ok'\n", encoding="utf-8",
    )
    card = client.post("/api/kanban", json={
        "title": "增加构建能力", "detail": "需求原始描述", "project_repo": str(root),
    }).json()
    with client.app.state.connect() as conn:
        conn.execute(
            """UPDATE requirement
               SET status='doing',branch='feature/conflict',worktree=?,project_repo=?,
                   github_number=74
               WHERE id=?""",
            (str(worktree), str(root), card["id"]),
        )
        conn.commit()
    agent_id = main_agents.ensure_for_requirement(
        client.app.state.connect, card["id"],
    )["id"]
    calls, commit_reply, pr_reply = _enable_draft_agent(
        client, agent_id, monkeypatch,
    )
    with client.app.state.connect() as conn:
        conn.execute(
            """INSERT INTO wb_main_agent_event(
                   id,agent_id,turn_message_id,task_id,actor,kind,title,detail,data,created
               ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                "commit-test-event", agent_id, "", "", "main_agent", "command",
                "执行命令: pytest", "退出码: 0",
                json.dumps({
                    "command": "python -m pytest tests/test_feature.py",
                    "exit_code": 0,
                    "tests": {"total": 4, "passed": 4},
                }),
                "2026-12-21T00:00:00+00:00",
            ),
        )
        conn.commit()

    monkeypatch.setattr(main_agents.github_pr, "list_pulls", lambda *a, **k: {"pulls": []})
    blocked = client.post(
        f"/api/workbench/main-agents/{agent_id}/accept",
        json={"create_pr": True},
    )
    assert blocked.status_code == 409
    assert "Commit" in blocked.json()["detail"]
    blocked_preview = client.get(
        f"/api/workbench/main-agents/{agent_id}/acceptance-preview",
    )
    assert blocked_preview.status_code == 409
    assert "Commit" in blocked_preview.json()["detail"]

    preview = client.get(
        f"/api/workbench/main-agents/{agent_id}/commit-preview",
    )
    assert preview.status_code == 200, preview.text
    data = preview.json()
    assert data["title"] == commit_reply["title"]
    assert "## 本次改动" in data["body"]
    assert "根据当前未提交改动的真实差异生成说明。" in data["body"]
    assert data["generated_by"].startswith("Codex CLI")
    prompt = calls[0]["user_input"]
    assert "README.md" in prompt
    assert "feature.py" in prompt
    assert "build_feature" in prompt
    assert calls[0]["ephemeral"] is True
    assert calls[0]["external_session_id"] == ""
    assert calls[0]["mode"] == "readonly"
    assert "## 新增功能" not in data["body"]
    assert "## 测试结果" in data["body"]
    assert "pytest：通过 4/4" in data["body"]

    committed = client.post(
        f"/api/workbench/main-agents/{agent_id}/commit",
        json={"title": data["title"], "body": data["body"]},
    )
    assert committed.status_code == 200, committed.text
    commit = committed.json()["commit"]
    assert len(commit["sha"]) == 40
    assert committed.json()["agent"]["local_accepted_at"]
    assert committed.json()["requirement"]["status"] == "doing"
    status = subprocess.check_output(
        ["git", "-C", str(worktree), "status", "--porcelain"],
        text=True,
    ).strip()
    assert status == ""

    with client.app.state.connect() as conn:
        conn.execute(
            """INSERT INTO wb_main_agent_message(
                   id,agent_id,role,content,metadata,created
               ) VALUES(?,?,?,?,?,?)""",
            (
                "commit-node-test-result", agent_id, "tool",
                "ℹ tests 3\nℹ pass 3\nℹ fail 0",
                json.dumps({
                    "event": "command_result",
                    "command": "node --test frontend/example.test.mjs",
                    "exit_code": 0,
                }),
                "2026-12-21T00:00:01+00:00",
            ),
        )
        conn.commit()

    pr_preview = client.get(
        f"/api/workbench/main-agents/{agent_id}/acceptance-preview",
    ).json()
    assert pr_preview["pr_title"] == pr_reply["title"]
    assert "## 背景" in pr_preview["pr_body"]
    assert "## 改动内容" in pr_preview["pr_body"]
    assert "## 兼容性说明" in pr_preview["pr_body"]
    assert "## 验证结果" in pr_preview["pr_body"]
    assert "## 新增功能" not in pr_preview["pr_body"]
    assert "## 修改功能" not in pr_preview["pr_body"]
    assert "## 测试结果" not in pr_preview["pr_body"]
    assert pr_reply["background"] in pr_preview["pr_body"]
    assert "- 新增并调整了需求相关的真实功能。" in pr_preview["pr_body"]
    assert "通过 4/4" in pr_preview["pr_body"]
    assert "通过 3/3" in pr_preview["pr_body"]


def test_commit_draft_uses_real_main_agent_with_full_diff_and_dialogue(
    tmp_path, monkeypatch,
):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    (worktree / "backend").mkdir(exist_ok=True)
    (worktree / "backend" / "codex_main_agent.py").write_text(
        "def _sandbox_policy():\n    return 'full'\n\n"
        "def _resume_external_thread():\n    return True\n",
        encoding="utf-8",
    )
    (worktree / "backend" / "main_agents.py").write_text(
        "def update_main_agent_permissions():\n    return True\n\n"
        "def _acceptance_pr_draft():\n    return True\n",
        encoding="utf-8",
    )
    (worktree / "frontend" / "dist").mkdir(parents=True, exist_ok=True)
    (worktree / "frontend" / "dist" / "main-agents.js").write_text(
        "function changePermission() { return true }\n",
        encoding="utf-8",
    )
    card = client.post("/api/kanban", json={
        "title": "修改与同步需求看板",
        "detail": "这是旧需求标题，不代表本次真实代码改动。",
        "project_repo": str(root),
    }).json()
    with client.app.state.connect() as conn:
        conn.execute(
            """UPDATE requirement
               SET status='doing',branch='feature/conflict',worktree=?,project_repo=?
               WHERE id=?""",
            (str(worktree), str(root), card["id"]),
        )
        conn.commit()
    agent_id = main_agents.ensure_for_requirement(
        client.app.state.connect, card["id"],
    )["id"]
    commit_reply = {
        "title": "fix(agent): 调整权限与验收交互",
        "body": "## 本次改动\n- 调整主 Agent 权限设置、验收文案和前端交互。",
    }
    calls, _, _ = _enable_draft_agent(
        client, agent_id, monkeypatch, commit=commit_reply,
    )
    _insert_dialogue(
        client, agent_id, "user",
        "权限 UI 太丑，生成说明时也要参考真实差异。",
    )
    state_before, count_before = _agent_state(client, agent_id)

    preview = client.get(
        f"/api/workbench/main-agents/{agent_id}/commit-preview",
    ).json()
    assert preview["title"] == commit_reply["title"]
    assert "调整主 Agent 权限设置、验收文案和前端交互。" in preview["body"]
    assert "完成「修改与同步需求看板」" not in preview["body"]
    prompt = calls[0]["user_input"]
    for expected in (
        "backend/codex_main_agent.py",
        "_sandbox_policy",
        "_resume_external_thread",
        "backend/main_agents.py",
        "update_main_agent_permissions",
        "_acceptance_pr_draft",
        "frontend/dist/main-agents.js",
        "changePermission",
        "权限 UI 太丑，生成说明时也要参考真实差异。",
        "代码差异是主要事实依据",
    ):
        assert expected in prompt
    assert "最近对话只用于辅助理解意图" in prompt
    assert calls[0]["ephemeral"] is True
    assert calls[0]["external_session_id"] == ""
    assert calls[0]["mode"] == "readonly"
    state_after, count_after = _agent_state(client, agent_id)
    assert state_after == state_before
    assert count_after == count_before


def test_pr_preview_rebuilds_all_branch_changes_after_additional_commit(
    tmp_path, monkeypatch,
):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    (worktree / "first.py").write_text(
        "def first_change():\n    return 'first'\n",
        encoding="utf-8",
    )
    _git(worktree, "add", "first.py")
    _git(worktree, "commit", "-m", "feat: 第一轮改动")
    card = client.post("/api/kanban", json={
        "title": "持续更新同一个 PR",
        "detail": "PR 每次打开都应包含分支相对 main 的全部改动。",
        "project_repo": str(root),
    }).json()
    with client.app.state.connect() as conn:
        conn.execute(
            """UPDATE requirement
               SET status='doing',branch='feature/conflict',worktree=?,project_repo=?
               WHERE id=?""",
            (str(worktree), str(root), card["id"]),
        )
        conn.commit()
    agent_id = main_agents.ensure_for_requirement(
        client.app.state.connect, card["id"],
    )["id"]
    calls, _, pr_reply = _enable_draft_agent(client, agent_id, monkeypatch)
    monkeypatch.setattr(main_agents.github_pr, "list_pulls", lambda *a, **k: {"pulls": []})

    def create(conn, body):
        return {
            "pull": {
                "number": 101, "html_url": "https://github.test/pr/101",
                "title": body.title, "body": body.body, "state": "open",
                "base": {"ref": body.base}, "head": {"ref": body.head},
            },
        }

    monkeypatch.setattr(main_agents.github_pr, "create_pull", create)
    first_preview = client.get(
        f"/api/workbench/main-agents/{agent_id}/acceptance-preview",
    ).json()
    assert first_preview["pr_title"] == pr_reply["title"]
    assert "first_change" in calls[0]["user_input"]
    assert "second_change" not in calls[0]["user_input"]
    accepted = client.post(
        f"/api/workbench/main-agents/{agent_id}/accept",
        json={
            "create_pr": True,
            "pr_title": first_preview["pr_title"],
            "pr_body": first_preview["pr_body"],
            "pr_head": "feature/conflict",
            "pr_base": "main",
        },
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["requirement"]["status"] == "ready"

    (worktree / "second.py").write_text(
        "def second_change():\n    return 'second'\n",
        encoding="utf-8",
    )
    second_commit = client.get(
        f"/api/workbench/main-agents/{agent_id}/commit-preview",
    )
    assert second_commit.status_code == 200, second_commit.text
    committed = client.post(
        f"/api/workbench/main-agents/{agent_id}/commit",
        json={
            "title": second_commit.json()["title"],
            "body": second_commit.json()["body"],
        },
    )
    assert committed.status_code == 200, committed.text
    assert committed.json()["requirement"]["status"] == "ready"
    second_preview = client.get(
        f"/api/workbench/main-agents/{agent_id}/acceptance-preview",
    ).json()
    assert second_preview["pr_title"] == pr_reply["title"]
    second_prompt = calls[-1]["user_input"]
    assert "first_change" in second_prompt
    assert "second_change" in second_prompt
    assert "feat: 第一轮改动" in second_prompt
    assert "## 改动内容" in second_preview["pr_body"]
    assert "## 验证结果" in second_preview["pr_body"]


def test_pr_button_updates_matched_pr_with_main_diff_content(tmp_path, monkeypatch):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    (worktree / "feature.py").write_text(
        "def added_feature():\n    return 'new'\n", encoding="utf-8",
    )
    _git(worktree, "add", "feature.py")
    _git(worktree, "commit", "-m", "feat: 新增可交付功能")
    card = client.post("/api/kanban", json={
        "title": "需求标题", "project_repo": str(root),
    }).json()
    with client.app.state.connect() as conn:
        conn.execute(
            """UPDATE requirement
               SET status='doing',branch='feature/conflict',worktree=?,project_repo=?,
                   github_number=75
               WHERE id=?""",
            (str(worktree), str(root), card["id"]),
        )
        conn.commit()
    agent_id = main_agents.ensure_for_requirement(
        client.app.state.connect, card["id"],
    )["id"]
    calls, _, pr_reply = _enable_draft_agent(client, agent_id, monkeypatch)
    existing = {
        "number": 77, "html_url": "https://github.test/pr/77",
        "title": "旧 PR 标题", "body": "旧 PR 正文", "state": "open",
        "base": {"ref": "main"}, "head": {"ref": "feature/conflict"},
    }
    monkeypatch.setattr(
        main_agents.github_pr, "list_pulls",
        lambda *a, **k: {"pulls": [existing]},
    )
    updated = []
    def update(conn, number, body):
        updated.append((number, body))
        return {
            **existing,
            "title": body.title,
            "body": body.body,
        }
    monkeypatch.setattr(main_agents.github_pr, "update_pull", update)

    preview = client.get(
        f"/api/workbench/main-agents/{agent_id}/acceptance-preview",
    ).json()
    assert preview["matched"]
    assert preview["pr_title"] == pr_reply["title"]
    assert "added_feature" in calls[0]["user_input"]
    accepted = client.post(
        f"/api/workbench/main-agents/{agent_id}/accept",
        json={
            "create_pr": True,
            "pr_title": preview["pr_title"],
            "pr_body": preview["pr_body"],
            "pr_head": "feature/conflict",
            "pr_base": "main",
        },
    )
    assert accepted.status_code == 200, accepted.text
    assert updated and updated[0][0] == 77
    assert updated[0][1].title == preview["pr_title"]
    assert pr_reply["background"] in updated[0][1].body
    assert accepted.json()["requirement"]["status"] == "ready"


def test_commit_and_pr_allow_bound_main_worktree_after_confirmation(tmp_path, monkeypatch):
    client = _client(tmp_path)
    root, _ = _repo(tmp_path)
    _git(root, "checkout", "-b", "maincopy")
    (root / "README.md").write_text("seed\nmain worktree edit\n", encoding="utf-8")
    (root / "backend").mkdir()
    (root / "backend" / "kanban.py").write_text(
        "def requirement_state():\n    return 'ok'\n\ndef clear_trash():\n    return True\n",
        encoding="utf-8",
    )
    (root / "backend" / "main_agents.py").write_text(
        "def open_commit():\n    return True\n\ndef open_acceptance():\n    return True\n",
        encoding="utf-8",
    )
    card = client.post("/api/kanban", json={
        "title": "允许主工作树提交", "project_repo": str(root),
    }).json()
    with client.app.state.connect() as conn:
        conn.execute(
            """UPDATE requirement
               SET status='doing',branch='maincopy',worktree=?,project_repo=?
               WHERE id=?""",
            (str(root), str(root), card["id"]),
        )
        conn.commit()
    agent_id = main_agents.ensure_for_requirement(
        client.app.state.connect, card["id"],
    )["id"]
    calls, commit_reply, pr_reply = _enable_draft_agent(
        client, agent_id, monkeypatch,
    )

    preview = client.get(
        f"/api/workbench/main-agents/{agent_id}/commit-preview",
    )
    assert preview.status_code == 200, preview.text
    data = preview.json()
    assert data["main_worktree"] is True
    assert data["title"] == commit_reply["title"]
    assert "允许主工作树提交" not in data["title"]
    assert "根据当前未提交改动的真实差异生成说明。" in data["body"]
    prompt = calls[0]["user_input"]
    assert "backend/kanban.py" in prompt
    assert "requirement_state" in prompt
    assert "clear_trash" in prompt
    assert "backend/main_agents.py" in prompt

    denied = client.post(
        f"/api/workbench/main-agents/{agent_id}/commit",
        json={"title": data["title"], "body": data["body"]},
    )
    assert denied.status_code == 409
    assert "显式确认" in denied.json()["detail"]
    assert subprocess.check_output(
        ["git", "-C", str(root), "status", "--porcelain"],
        text=True,
    ).strip()

    committed = client.post(
        f"/api/workbench/main-agents/{agent_id}/commit",
        json={
            "title": data["title"],
            "body": data["body"],
            "confirm_main_worktree": True,
        },
    )
    assert committed.status_code == 200, committed.text
    assert committed.json()["requirement"]["status"] == "doing"
    assert subprocess.check_output(
        ["git", "-C", str(root), "status", "--porcelain"],
        text=True,
    ).strip() == ""

    monkeypatch.setattr(main_agents.github_pr, "list_pulls", lambda *a, **k: {"pulls": []})
    monkeypatch.setattr(main_agents.github_pr, "create_pull", lambda conn, body: {
        "pull": {
            "number": 94, "html_url": "https://github.test/pr/94",
            "title": body.title, "body": body.body, "state": "open",
            "base": {"ref": body.base}, "head": {"ref": body.head},
        },
    })
    accepted = client.post(
        f"/api/workbench/main-agents/{agent_id}/accept",
        json={"create_pr": True},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["requirement"]["status"] == "ready"
    assert accepted.json()["requirement"]["pr_number"] == 94
    assert accepted.json()["requirement"]["pr_title"] == pr_reply["title"]


def test_local_acceptance_stays_doing_until_real_pr_is_submitted(tmp_path, monkeypatch):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    card = client.post("/api/kanban", json={
        "title": "先本地验收再提交 PR", "project_repo": str(root),
    }).json()
    with client.app.state.connect() as conn:
        conn.execute(
            """UPDATE requirement
               SET status='doing',branch='feature/conflict',worktree=?,project_repo=?
               WHERE id=?""",
            (str(worktree), str(root), card["id"]),
        )
        conn.commit()
    agent_id = main_agents.ensure_for_requirement(client.app.state.connect, card["id"])["id"]

    accepted = client.post(
        f"/api/workbench/main-agents/{agent_id}/accept",
        json={"create_pr": False},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["requirement"]["status"] == "doing"
    assert accepted.json()["agent"]["local_accepted_at"]
    with client.app.state.connect() as conn:
        event = conn.execute(
            "SELECT metadata FROM wb_main_agent_message WHERE agent_id=? ORDER BY rowid DESC LIMIT 1",
            (agent_id,),
        ).fetchone()
    assert json.loads(event[0])["event"] == "local_accepted"

    monkeypatch.setattr(main_agents.github_pr, "list_pulls", lambda *a, **k: {"pulls": []})
    monkeypatch.setattr(main_agents.github_pr, "create_pull", lambda conn, body: {
        "pull": {
            "number": 92, "html_url": "https://github.test/pr/92",
            "title": body.title, "body": body.body, "state": "open",
            "base": {"ref": body.base}, "head": {"ref": body.head},
        },
    })
    submitted = client.post(
        f"/api/workbench/main-agents/{agent_id}/accept",
        json={"create_pr": True, "pr_title": "提交真实 PR", "pr_body": "说明"},
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["requirement"]["status"] == "ready"
    assert submitted.json()["requirement"]["pr_number"] == 92


def _verified(client, sid, root, remote):
    _git(root, "push", str(remote), "main")
    tip = conflict_agent.git_tree._head(root)["sha"]
    with client.app.state.connect() as db:
        db.execute("UPDATE wb_conflict_session SET status='awaiting_acceptance', pr_head_sha=? WHERE id=?",
                   (tip, sid))
        conflict_agent.triage.save(db, sid, {"status": "passed", "base": tip, "tests": []})


def test_manual_merge_pr_cleans_worktree_and_completes_requirement(tmp_path, monkeypatch, requirement_lock_remote):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    req_id = _requirement(client, root, worktree)
    session = client.post(f"/api/workbench/conflict-agents/from-requirement/{req_id}").json()["session"]
    _verified(client, session["id"], root, requirement_lock_remote)
    client.put("/api/workbench/conflict-agents/config", json={"auto_cleanup_worktree": True})
    calls = []
    monkeypatch.setattr(conflict_agent.github_pr, "merge_pull", lambda conn, number, body, **kwargs: calls.append((number, body.method)) or {"merged": True, "worktree_cleanup": {"deleted": False}, "pull": {"html_url": "https://github.test/pr/42"}})
    response = client.post(f"/api/workbench/conflict-agents/sessions/{session['id']}/merge", json={"method": "squash"})
    assert response.status_code == 200, response.text
    assert calls == [(42, "squash")]
    assert response.json()["session"]["status"] == "merged_cleaned"
    assert response.json()["session"]["worktree_deleted"] == 1 and not worktree.exists()
    assert client.get("/api/kanban").json()[0]["status"] == "done"



def test_manual_merge_replaces_legacy_issue_number_with_real_pr(tmp_path, monkeypatch, requirement_lock_remote):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    req_id = _requirement(client, root, worktree, pr_number=29, pr_url="")
    session = client.post(f"/api/workbench/conflict-agents/from-requirement/{req_id}").json()["session"]
    _verified(client, session["id"], root, requirement_lock_remote)
    monkeypatch.setattr(conflict_agent.github_pr, "list_pulls", lambda *a, **k: {"pulls": []})
    created, merged = [], []

    def create_pull(conn, body, **kwargs):
        created.append(body)
        return {"pull": {"number": 36, "html_url": "https://github.test/pr/36", "title": body.title,
                "body": body.body, "state": "open", "base": {"ref": body.base},
                "head": {"ref": body.head}}
                }

    def merge_pull(conn, number, body, **kwargs):
        merged.append((number, body.method))
        return {"merged": True, "worktree_cleanup": {"deleted": False},
                "pull": {"html_url": "https://github.test/pr/36"}}

    monkeypatch.setattr(conflict_agent.github_pr, "create_pull", create_pull)
    monkeypatch.setattr(conflict_agent.github_pr, "merge_pull", merge_pull)
    response = client.post(f"/api/workbench/conflict-agents/sessions/{session['id']}/merge", json={"method": "merge"})
    assert response.status_code == 200, response.text
    data = response.json()
    assert len(created) == 1 and created[0].head == "feature/conflict" and created[0].push
    assert merged == [(36, "merge")]
    assert data["session"]["pr_number"] == 36 and data["session"]["pr_url"] == "https://github.test/pr/36"
    assert data["session"]["status"] == "completed" and worktree.is_dir()
    assert {key: data[key] for key in ("session", "messages", "events", "merge")} .keys() == {"session", "messages", "events", "merge"}
    requirement = client.get("/api/kanban").json()[0]
    assert requirement["status"] == "done" and requirement["pr_number"] == 36


def test_auto_merge_config_no_longer_skips_manual_acceptance(tmp_path, monkeypatch, requirement_lock_remote):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    req_id = _requirement(client, root, worktree)
    saved = client.put("/api/workbench/conflict-agents/config", json={"auto_merge_pr": True, "auto_cleanup_worktree": True})
    assert saved.status_code == 200 and saved.json()["config"]["auto_merge_pr"] == 1
    session = client.post(f"/api/workbench/conflict-agents/from-requirement/{req_id}").json()["session"]
    tip = subprocess.check_output(
        ["git", "-C", str(worktree), "rev-parse", "HEAD"], text=True,
    ).strip()
    monkeypatch.setattr(conflict_agent.github_pr, "get_pull", lambda *a, **k: {"pull": {
        "number": 42, "merged": False, "state": "open",
        "head": {"ref": "feature/conflict", "sha": tip},
        "base": {"ref": "main"},
    }})
    def unexpected(*args, **kwargs):
        pytest.fail("已包含基线，不应调用 CLI、验证或提交")

    monkeypatch.setattr(conflict_agent, "_build_env_overrides", unexpected)
    monkeypatch.setattr(conflict_agent, "run_cli_harness", unexpected)
    monkeypatch.setattr(conflict_agent.triage, "verify", unexpected)
    monkeypatch.setattr(conflict_agent.triage, "commit", unexpected)
    merges = []
    monkeypatch.setattr(conflict_agent.github_pr, "merge_pull", lambda conn, number, body: merges.append(number) or {"merged": True, "worktree_cleanup": {"deleted": False}, "pull": {}})
    client.app.state.workbench_scheduler.enqueue = lambda **kwargs: kwargs["runner"]()
    response = client.post(f"/api/workbench/conflict-agents/sessions/{session['id']}/run", json={})
    assert response.status_code == 202, response.text
    assert merges == []
    state = client.get(f"/api/workbench/conflict-agents/sessions/{session['id']}").json()["session"]
    assert state["status"] == "awaiting_acceptance" and worktree.exists()
    assert state["last_output"] == "无需解决冲突" and state["pr_head_sha"] == tip
    titles = [e["title"] for e in client.get(
        f"/api/workbench/conflict-agents/sessions/{session['id']}").json()["events"]]
    assert titles.index("正在释放仓库锁") < titles.index("已释放仓库锁") < titles.index("无需解决冲突")


def test_github_acceptance_status_survives_stale_issue_refresh(tmp_path, monkeypatch):
    client = _client(tmp_path)
    root, _ = _repo(tmp_path)
    card = client.post("/api/kanban", json={"title": "GitHub requirement", "project_repo": str(root)}).json()
    with client.app.state.connect() as conn:
        conn.execute("UPDATE requirement SET source='github',github_repo='owner/repo',github_number=73,status='doing' WHERE id=?", (card["id"],))
        conn.commit()

        calls = []
        def fake_update_issue(conn, repo, issue, *, remote, **kwargs):
            calls.append((repo, issue["status"], remote))
            return {"github_updated_at": "2026-12-19T00:00:00Z", "github_url": "https://github.test/issues/73"}
        monkeypatch.setattr(kanban.github_issues, "update_issue", fake_update_issue)
        accepted = kanban.update_requirement_pr(conn, card["id"], status="ready", pr_title="Demo")
        assert accepted["status"] == "ready"
        assert accepted["github_updated_at"] == "2026-12-19T00:00:00Z"
        assert calls and calls[0][1] == "ready"

        def issue(status):
            return {"github_repo": "owner/repo", "github_number": 73, "title": "GitHub requirement",
                    "detail": "", "status": status, "priority": "medium", "assignee": "",
                    "tags": [], "github_url": "https://github.test/issues/73",
                    "github_updated_at": "2026-12-19T00:01:00Z"}
        kanban.save_github_cards(conn, str(root), [issue("doing")])
        assert conn.execute("SELECT status FROM requirement WHERE id=?", (card["id"],)).fetchone()[0] == "ready"
        kanban.save_github_cards(conn, str(root), [issue("done")])
        assert conn.execute("SELECT status FROM requirement WHERE id=?", (card["id"],)).fetchone()[0] == "done"


def test_conflict_config_context_run_and_cleanup(tmp_path, monkeypatch, requirement_lock_remote):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    _advance_base(root)
    req_id = _requirement(client, root, worktree)
    config = {"cli_id": "codex", "provider_mode": "third_party", "provider_id": "custom", "api_base_url": "https://api.example.test", "api_key": "secret-token", "api_key_hint": "token", "model": "model-x", "reasoning_effort": "high", "auto_test": True, "auto_commit_push": True, "auto_cleanup_worktree": True}
    saved = client.put("/api/workbench/conflict-agents/config", json=config)
    assert saved.status_code == 200, saved.text
    readback = client.get("/api/workbench/conflict-agents/config").json()["config"]
    assert all(readback[k] == v for k, v in config.items() if k != "api_key")
    assert "api_key_cipher" not in readback
    with client.app.state.connect() as conn:
        cipher = conn.execute("SELECT api_key_cipher FROM wb_conflict_agent_config WHERE id=1").fetchone()[0]
    assert cipher and b"secret-token" not in bytes(cipher)
    created = client.post(f"/api/workbench/conflict-agents/from-requirement/{req_id}")
    assert created.status_code == 200, created.text
    session = created.json()["session"]
    assert session["pr_title"] == "PR 冲突标题" and session["pr_body"] == "PR 描述中的验收要求"
    assert any(json.loads(m["metadata"]).get("event") == "pr_context_injected" for m in created.json()["messages"])

    captured = {}
    monkeypatch.setattr(conflict_agent, "_build_env_overrides", lambda conn, cli, cfg: captured.update(env_cfg=cfg) or {"TEST_KEY": "yes"})
    def fake_harness(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(ok=True, text="done", error="", status="completed")
    monkeypatch.setattr(conflict_agent, "run_cli_harness", fake_harness)
    client.app.state.workbench_scheduler.enqueue = lambda **kwargs: kwargs["runner"]()
    run = client.post(f"/api/workbench/conflict-agents/sessions/{session['id']}/run", json={"instruction": "额外要求", "provider_mode": "third_party", "provider_id": "override", "model": "run-model", "reasoning_effort": "medium"})
    assert run.status_code == 202, run.text
    call = captured
    assert "PR 冲突标题" in call["prompt"] and "PR 描述中的验收要求" in call["prompt"]
    assert "运行项目相关测试" in call["prompt"] and "禁止执行 git commit" in call["prompt"]
    assert "禁止自行运行任何测试（包括 npm test、全量 pytest）或浏览器探针" in call["prompt"]
    assert call["model"] == "run-model" and call["reasoning_effort"] == "medium"
    assert call["env_overrides"] == {"TEST_KEY": "yes"}
    assert call["env_cfg"]["provider_id"] == "override"
    protected = conflict_agent.cleanup_worktree_for_branch(str(root), worktree_path=str(root))
    assert not protected["deleted"] and protected["reason"] == "main_repo_protected"
    monkeypatch.setattr(github_pr, "get_pull", lambda *a, **k: {"pull": {
        "merged": True, "head": {"ref": "feature/conflict", "repo": "owner/repo"}, "base": {"ref": "main"}}})
    completed = client.post(f"/api/workbench/conflict-agents/sessions/{session['id']}/complete", json={"force": True})
    assert completed.status_code == 200, completed.text
    assert not worktree.exists() and root.is_dir()
    assert completed.json()["session"]["status"] == "merged_cleaned"
    assert completed.json()["session"]["worktree_deleted"] == 1
    assert completed.json()["worktree_cleanup"]["deleted"] is True
    assert client.get("/api/kanban").json()[0]["status"] == "done"


def test_conflict_events_and_stream_json_result(tmp_path, monkeypatch, requirement_lock_remote):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    _advance_base(root)
    req_id = _requirement(client, root, worktree)
    session = client.post(f"/api/workbench/conflict-agents/from-requirement/{req_id}").json()["session"]
    captured = {}
    def fake_harness(**kwargs):
        captured.update(kwargs)
        kwargs["on_event"]({"kind": "progress", "title": "CLI 输出", "detail": '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Bash","input":{"command":"git status"}},{"type":"text","text":"正在检查"}]}}'})
        kwargs["on_event"]({"kind": "progress", "title": "CLI 输出", "detail": '{"type":"result","result":"干净的最终总结"}'})
        return SimpleNamespace(ok=True, text="原始 JSON", error="", status="completed")
    monkeypatch.setattr(conflict_agent, "run_cli_harness", fake_harness)
    client.app.state.workbench_scheduler.enqueue = lambda **kwargs: kwargs["runner"]()
    resp = client.post(f"/api/workbench/conflict-agents/sessions/{session['id']}/run", json={"cli_id": "claude"})
    assert resp.status_code == 202, resp.text
    events = client.get(f"/api/workbench/conflict-agents/sessions/{session['id']}").json()["events"]
    assert any(e["kind"] == "tool_call" and "Bash" in e["title"] for e in events)
    assert any(e["kind"] == "text" and e["detail"] == "正在检查" for e in events)
    assert any(e["kind"] == "result" and e["detail"] == "干净的最终总结" for e in events)
    with client.app.state.connect() as conn:
        assert conn.execute("SELECT last_output FROM wb_conflict_session WHERE id=?", (session["id"],)).fetchone()[0] == "干净的最终总结"
    parsed = conflict_agent._parse_claude_stream_line('{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Read","input":{"file":"a"}},{"type":"text","text":"hello"}]}}')
    assert [e[0] for e in parsed] == ["tool_call", "text"]


def test_conflict_codex_jsonl_result_and_event_data(tmp_path, monkeypatch, requirement_lock_remote):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    _advance_base(root)
    req_id = _requirement(client, root, worktree)
    session = client.post(f"/api/workbench/conflict-agents/from-requirement/{req_id}").json()["session"]
    raw = "\n".join(json.dumps(item, ensure_ascii=False) for item in [
        {"type": "item.completed", "item": {
            "id": "cmd-1", "type": "command_execution",
            "command": "pytest -q", "status": "completed", "exit_code": 0,
        }},
        {"type": "item.completed", "item": {
            "id": "msg-1", "type": "agent_message", "text": "Codex 最终总结",
        }},
        {"type": "turn.completed", "usage": {
            "input_tokens": 50, "output_tokens": 10,
        }},
    ])

    def fake_harness(**kwargs):
        return SimpleNamespace(ok=True, text=raw, error="", status="completed")

    monkeypatch.setattr(conflict_agent, "run_cli_harness", fake_harness)
    client.app.state.workbench_scheduler.enqueue = lambda **kwargs: kwargs["runner"]()
    resp = client.post(
        f"/api/workbench/conflict-agents/sessions/{session['id']}/run",
        json={"cli_id": "codex"},
    )
    assert resp.status_code == 202, resp.text

    payload = client.get(f"/api/workbench/conflict-agents/sessions/{session['id']}").json()
    assert payload["session"]["last_output"] == "Codex 最终总结"
    assert any(event["kind"] == "text" and event["detail"] == "Codex 最终总结"
               for event in payload["events"])
    command_event = next(
        event for event in payload["events"]
        if event["kind"] == "command" and "pytest -q" in event["detail"]
    )
    command_data = json.loads(command_event["data"])
    assert command_data.get("exit_code") == 0 or (
        command_data["items"][0]["data"]["exit_code"] == 0
    )
    usage_event = next(event for event in payload["events"] if event["title"] == "Token 统计")
    usage_data = json.loads(usage_event["data"])
    usage = usage_data.get("usage") or usage_data["items"][0]["data"]["usage"]
    assert usage["total_tokens"] == 60


def test_conflict_event_batch_preserves_order_and_caller_transaction(monkeypatch):
    import sqlite3
    from contextlib import closing

    monkeypatch.setattr(conflict_agent, "_now", lambda: "2026-01-01T00:00:00+00:00")
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conflict_agent._init(conn)
        events = [{"kind": "command", "title": "执行命令", "detail": str(i)} for i in range(40)]
        conflict_agent._insert_events(conn, "s1", events)
        recent = conflict_agent._events(conn, "s1", limit=3)
        assert [event["detail"] for event in recent] == ["37", "38", "39"]
        conn.rollback()
        assert conflict_agent._events(conn, "s1") == []


@pytest.mark.parametrize("exit_code", [0, 2])
def test_conflict_codex_aggregates_stderr(tmp_path, monkeypatch, requirement_lock_remote, exit_code):
    import io

    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    req_id = _requirement(client, root, worktree, pr_number=0)
    api = "/api/workbench/conflict-agents"
    client.put(f"{api}/config", json={"auto_commit_push": False}).raise_for_status()
    sid = client.post(f"{api}/from-requirement/{req_id}").json()["session"]["id"]
    url = f"{api}/sessions/{sid}"
    stdout = "\n".join(json.dumps({
        "type": "item.completed", "item": {"type": "agent_message", "text": text},
    }) for text in ["处理中", "最终回复"])
    stderr = "首行\n" + "warning\n" * 2100 + "末尾诊断\n"
    calls = []

    original = subprocess.Popen

    def popen(args, **kwargs):
        if args[0] != "fake-codex":
            return original(args, **kwargs)
        calls.append(args)
        return SimpleNamespace(
            stdin=None, stdout=io.BytesIO(stdout.encode("utf-8")),
            stderr=io.BytesIO(stderr.encode("utf-8")),
            wait=lambda timeout: exit_code, returncode=exit_code,
        )

    cli = conflict_agent.cli_agents
    monkeypatch.setattr(cli, "codex_adapter", SimpleNamespace(executable=lambda: "fake-codex"))
    monkeypatch.setattr(subprocess, "Popen", popen)
    client.app.state.workbench_scheduler.enqueue = lambda **kwargs: kwargs["runner"]()
    client.post(f"{url}/run", json={"cli_id": "codex"}).raise_for_status()
    payload = client.get(url).json()
    assert calls[0][:5] == ["fake-codex", "-a", "never", "exec", "--json"]
    assert payload["session"]["last_output"] == "最终回复"
    assert payload["session"]["status"] == ("failed" if exit_code else "completed")
    logs = [event for event in payload["events"] if event["title"] == "CLI 日志"]
    assert len(logs) == 1
    data = json.loads(logs[0]["data"])
    assert data["stream"] == "stderr" and data["truncated"]
    assert data["raw"].startswith("首行") and logs[0]["detail"].endswith("末尾诊断")
    if exit_code:
        assert "末尾诊断" in payload["session"]["last_error"]
        assert "首行" not in payload["session"]["last_error"]
    else:
        assert [m["content"] for m in payload["messages"] if m["role"] == "assistant"] == ["最终回复"]


def test_conflict_cancel_and_stale_session_recovery(tmp_path):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    req_id = _requirement(client, root, worktree)
    session = client.post(f"/api/workbench/conflict-agents/from-requirement/{req_id}").json()["session"]
    client.app.state.workbench_scheduler.enqueue = lambda **kwargs: kwargs
    run = client.post(f"/api/workbench/conflict-agents/sessions/{session['id']}/run", json={})
    assert run.status_code == 202
    cancelled = client.post(f"/api/workbench/conflict-agents/sessions/{session['id']}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["session"]["status"] == "cancelled"
    assert cancelled.json()["session"]["last_error"] == "用户已取消执行"

    with client.app.state.connect() as conn:
        conn.execute("UPDATE wb_conflict_session SET status='running' WHERE id=?", (session["id"],))
        conn.commit()
    conflict_agent._ACTIVE_RUNS.pop(session["id"], None)
    fetched = client.get(f"/api/workbench/conflict-agents/sessions/{session['id']}").json()
    assert fetched["session"]["status"] == "failed"
    assert "上次执行已中断" in fetched["session"]["last_error"]


def test_cleanup_refuses_untracked_files_after_merge(tmp_path, monkeypatch, requirement_lock_remote):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    req_id = _requirement(client, root, worktree)
    client.put("/api/workbench/conflict-agents/config", json={"auto_cleanup_worktree": True})
    session = client.post(f"/api/workbench/conflict-agents/from-requirement/{req_id}").json()["session"]
    _verified(client, session["id"], root, requirement_lock_remote)
    (worktree / "notes.txt").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(github_pr, "merge_pull", lambda *a, **k: {"merged": True})
    reply = client.post(f"/api/workbench/conflict-agents/sessions/{session['id']}/merge", json={})
    assert reply.status_code == 200
    assert reply.json()["session"]["pr_state"] == "merged"
    assert not reply.json()["merge"]["worktree_cleanup"]["deleted"]
    assert (worktree / "notes.txt").read_text(encoding="utf-8") == "keep"
    url = f"/api/workbench/conflict-agents/sessions/{session['id']}"
    detail = client.get(url).json()
    assert detail["session"]["cleanup_state"] == "blocked"
    assert "notes.txt" in detail["session"]["cleanup_reason"]
    assert any("notes.txt" in item["detail"] for item in detail["events"])
    (worktree / "notes.txt").rename(tmp_path / "saved.txt")
    retried = client.post(url + "/complete", json={}).json()["session"]
    assert retried["cleanup_state"] == "deleted" and not retried["cleanup_reason"]
    assert not worktree.exists() and (tmp_path / "saved.txt").is_file()
    assert client.post(url + "/complete", json={}).json()["session"]["recovery_ref"] == retried["recovery_ref"]


def test_terminate_cleanup_preserves_new_edits_then_retries_recorded_merge(tmp_path):
    client = _client(tmp_path)
    root, wt = _repo(tmp_path)
    _git(wt, "branch", "-m", "conflict/pr-228")
    _advance_base(root)
    sid = str(uuid4())
    api = "/api/workbench/conflict-agents"
    report = conflict_agent.triage.prepare({"worktree_path": str(wt)})
    git = conflict_agent.triage._git
    report["tree"] = git(wt, "write-tree").strip()
    with client.app.state.connect() as conn:
        conflict_agent._init(conn)
        conn.execute("""INSERT INTO wb_conflict_batch
            (id,repo_root,status,current_session_id,auto_cleanup_worktree,created,updated)
            VALUES('b',?,'failed',?,1,'','')""", (str(root), sid))
        conn.execute("""INSERT INTO wb_conflict_session
            (id,requirement_id,source_kind,batch_id,branch,worktree_path,repo_root,
             pr_number,pr_head_sha,status,created,updated)
            VALUES(?,'r','github_pr','b','conflict/pr-228',?,?,228,?,'failed','','')""",
            (sid, str(wt), str(root), report["head"]))
        conflict_agent.triage.save(conn, sid, report)
    readme = wt / "README.md"
    staged = readme.read_bytes()
    readme.write_text("user edit", encoding="utf-8")
    _git(wt, "add", "README.md")
    client.post(api + "/batches/b/terminate").raise_for_status()
    assert readme.read_text() == "user edit"
    assert git(wt, "rev-parse", "MERGE_HEAD").strip() == report["base"]
    url = f"{api}/sessions/{sid}/complete"
    readme.write_bytes(staged)
    _git(wt, "add", "README.md")
    readme.write_text("unstaged", encoding="utf-8")
    assert not client.post(url, json={}).json()["worktree_cleanup"]["deleted"]
    assert readme.read_text() == "unstaged"
    readme.write_bytes(staged)
    result = client.post(url, json={}).json()["worktree_cleanup"]
    assert result["deleted"] and not wt.exists(), result
    assert git(root, "rev-parse", result["recovery_ref"]).strip() == report["head"]
    assert git(root, "rev-parse", "refs/flowpilot/recover/trees/" + report["tree"]).strip() == report["tree"]


def test_conflict_cleanup_only_removes_its_missing_registration(tmp_path):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    req_id = _requirement(client, root, worktree)
    session = client.post(f"/api/workbench/conflict-agents/from-requirement/{req_id}").json()["session"]
    other = tmp_path / "other"
    _git(root, "worktree", "add", "-b", "other", str(other), "main")
    worktree.rename(tmp_path / "saved")
    other.rename(tmp_path / "other-saved")
    with client.app.state.connect() as conn:
        conn.execute("UPDATE wb_conflict_session SET status='completed',pr_state='merged' WHERE id=?", (session["id"],))
        conn.commit()
    response = client.post(f"/api/workbench/conflict-agents/sessions/{session['id']}/complete", json={})
    result = response.json()["worktree_cleanup"]
    assert result["deleted"], result
    assert conflict_agent.git_tree._run(root, ["rev-parse", "--verify", result["recovery_ref"]]).returncode == 0
    branches = [item["branch"] for item in conflict_agent.git_tree._worktrees(root, include_status=False)]
    assert "other" in branches and session["branch"] not in branches


def test_conflict_run_rejects_changed_branch_and_local_edits(tmp_path):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    req_id = _requirement(client, root, worktree)
    session = client.post(f"/api/workbench/conflict-agents/from-requirement/{req_id}").json()["session"]
    url = f"/api/workbench/conflict-agents/sessions/{session['id']}/run"
    (worktree / "README.md").write_text("local work")
    assert client.post(url, json={}).status_code == 409
    assert (worktree / "README.md").read_text() == "local work"
    _git(worktree, "switch", "-c", "different")
    _git(worktree, "commit", "-am", "local changes")
    assert client.post(url, json={}).status_code == 409

def test_conflict_models_follow_harness_catalog_and_preserve_saved_ids(tmp_path, monkeypatch):
    monkeypatch.setattr(conflict_agent.cli_agents, "_LIVE_MODEL_CACHE", {})
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text('model_catalog_json = "routes.json"', encoding="utf-8")
    catalog = tmp_path / "routes.json"
    catalog.write_text(json.dumps({"models": [{"slug": "local/one"}]}), encoding="utf-8")
    client = _client(tmp_path)
    root = "/api/workbench"
    config_url = root + "/conflict-agents/config"
    assert client.put(config_url, json={"cli_id": "codex", "model": "saved"}).is_success
    for cli_id, name, model in [
        ("codex", "Local preset", "preset"),
        ("codex", "Duplicate preset", "preset"),
        ("claude", "Claude preset", "claude-only"),
    ]:
        response = client.post(root + "/main-agent-rules/cli-presets", json={
            "base_executor_id": cli_id, "display_name": name, "model": model,
        })
        assert response.is_success, response.text

    def conflict_models():
        response = client.get(config_url)
        assert response.is_success, response.text
        return {row["id"]: row["models"] for row in response.json()["clis"]}

    def main_codex():
        response = client.get(root + "/main-agent-rules")
        assert response.is_success, response.text
        return next(row for row in response.json()["candidates"]["cli"] if row["id"] == "codex")

    models = conflict_models()
    assert models["codex"] == ["local/one", "preset", "saved"]
    assert models["claude"][-1] == "claude-only"
    assert len(models["claude"])
    assert len(models["claude"] ) == len(set(models["claude"]))
    assert main_codex()["recommended_models"] == ["local/one"]

    catalog.write_text(json.dumps({"models": [{"slug": "local/two"}]}), encoding="utf-8")
    assert main_codex()["models"] == ["local/two", "preset"]
    assert conflict_models()["codex"] == ["local/two", "preset", "saved"]

    catalog.write_text(json.dumps({"models": [{"slug": "local/two"}, {"slug": "preset"}]}), encoding="utf-8")
    assert client.put(config_url, json={"model": "preset"}).is_success
    assert conflict_models()["codex"] == ["local/two", "preset"]


def _remote_batch_fixture(client, tmp_path, monkeypatch, numbers=(7,), head_repo="me/repo"):
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    root, worktree = _repo(tmp_path)
    remote = tmp_path / "upstream.git"
    remote.mkdir()
    _git(remote, "init", "--bare")
    _git(root, "remote", "add", "upstream", str(remote))
    _git(root, "push", "upstream", "refs/heads/main:refs/heads/main")
    (worktree / "remote-feature.txt").write_text("remote feature\n", encoding="utf-8")
    _git(worktree, "add", "remote-feature.txt")
    _git(worktree, "commit", "-m", "remote feature")
    sha = subprocess.check_output(
        ["git", "-C", str(worktree), "rev-parse", "HEAD"], text=True,
    ).strip()
    pulls = []
    for number in numbers:
        _git(root, "push", "upstream", f"{sha}:refs/pull/{number}/head")
        pulls.append({
            "number": number,
            "title": f"Remote PR {number}",
            "body": "Remote PR body",
            "state": "open",
            "merged": False,
            "html_url": f"https://github.test/pull/{number}",
            "base": {"ref": "main", "repo": "upstream/repo", "sha": ""},
            "head": {"ref": f"feature/remote-{number}", "repo": head_repo, "sha": sha},
            "mergeable_state": "dirty",
        })
    workspace = {
        "path": root,
        "origin_remote": "origin",
        "upstream_remote": "upstream",
        "origin": {"full_name": "me/repo", "remote": "origin", "default_branch": "main"},
        "upstream": {"full_name": "upstream/repo", "remote": "upstream", "default_branch": "main"},
        "base": {
            "full_name": "upstream/repo", "remote": "upstream",
            "default_branch": "main", "owner": "upstream", "name": "repo", "git_url": str(remote),
        },
        "is_fork": True,
    }
    monkeypatch.setattr(github_pr, "_workspace", lambda repo=None, require_upstream=False: workspace)
    monkeypatch.setattr(github_pr, "list_pulls", lambda *a, **k: {
        "repository": workspace["base"], "pulls": pulls,
    })
    return root, worktree, pulls, sha


def test_remote_pr_batch_creates_dedicated_worktree_and_lists_session(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("pr")
    client = _client(tmp_path)
    root, _worktree, _pulls, sha = _remote_batch_fixture(client, tmp_path, monkeypatch)
    queued = []
    client.app.state.workbench_scheduler.enqueue = lambda **kwargs: queued.append(kwargs) or {"id": "q"}

    response = client.post("/api/workbench/conflict-agents/batches", json={
        "repo": str(root), "pr_numbers": [7], "instruction": "按 PR 说明处理",
    })
    assert response.status_code == 202, response.text
    data = response.json()
    session = data["sessions"][0]
    assert session["source_kind"] == "github_pr"
    assert session["pr_number"] == 7 and session["pr_head_ref"] == "feature/remote-7"
    assert session["pr_head_repo"] == "me/repo" and session["base_remote"] == "upstream"
    assert session["pub_ok"] == 1 and session["batch_order"] == 1
    assert session["status"] == "queued" and not session["worktree_exists"]
    with client.app.state.connect() as conn:
        session = conflict_agent._ensure_remote_worktree(conn, session)
    assert Path(session["worktree_path"]).is_dir()
    assert session["worktree_path"] != str(_worktree)
    assert session["branch"].startswith("conflict/pr-7")
    assert subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "refs/remotes/upstream/pull/7"], text=True,
    ).strip() == sha
    assert queued and queued[0]["summary"].endswith("等待人工验收")

    listing = client.get(
        "/api/workbench/conflict-agents/pulls", params={"repo": str(root)},
    )
    assert listing.status_code == 200, listing.text
    assert listing.json()["pulls"][0]["conflict_session"]["id"] == session["id"]


def test_remote_worktree_recreation_falls_back_to_saved_pull_fields(tmp_path, monkeypatch):
    client = _client(tmp_path)
    client.app.state.workbench_scheduler.enqueue = lambda **kwargs: None
    root, _worktree, _pulls, sha = _remote_batch_fixture(client, tmp_path, monkeypatch)
    created = client.post("/api/workbench/conflict-agents/batches", json={
        "repo": str(root), "pr_numbers": [7],
    })
    assert created.status_code == 202, created.text
    session = created.json()["sessions"][0]
    assert not session["worktree_path"]
    monkeypatch.setattr(conflict_agent.github_pr, "get_pull", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("offline")))
    with client.app.state.connect() as conn:
        result = conflict_agent._ensure_remote_worktree(
            conn, conflict_agent._session(conn, session["id"]),
        )
    assert Path(result["worktree_path"]).is_dir()
    assert result["pr_head_sha"] == sha


def test_archive_restore_and_delete_requirement_session_preserves_worktree(tmp_path):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    req_id = _requirement(client, root, worktree)
    session = client.post(f"/api/workbench/conflict-agents/from-requirement/{req_id}").json()["session"]
    prefix = "/api/workbench/conflict-agents"
    archived = client.post(f"{prefix}/sessions/{session['id']}/archive")
    assert archived.status_code == 200 and archived.json()["session"]["archived"] == 1
    assert session["id"] not in [item["id"] for item in client.get(f"{prefix}/sessions").json()["sessions"]]
    assert session["id"] in [item["id"] for item in client.get(f"{prefix}/sessions", params={"include_archived": 1}).json()["sessions"]]
    restored = client.post(f"{prefix}/sessions/{session['id']}/restore")
    assert restored.status_code == 200 and restored.json()["session"]["archived"] == 0
    deleted = client.delete(f"{prefix}/sessions/{session['id']}")
    assert deleted.status_code == 200, deleted.text
    assert worktree.is_dir()


def test_archive_running_session_returns_conflict(tmp_path):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    req_id = _requirement(client, root, worktree)
    session = client.post(f"/api/workbench/conflict-agents/from-requirement/{req_id}").json()["session"]
    with client.app.state.connect() as conn:
        conn.execute("UPDATE wb_conflict_session SET status='running' WHERE id=?", (session["id"],))
        conn.commit()
    response = client.post(f"/api/workbench/conflict-agents/sessions/{session['id']}/archive")
    assert response.status_code == 409


def test_delete_remote_pr_cascades_and_allows_recreation_with_missing_worktree(tmp_path, monkeypatch):
    client = _client(tmp_path)
    client.app.state.workbench_scheduler.enqueue = lambda **kwargs: None
    root, _worktree, _pulls, _sha = _remote_batch_fixture(client, tmp_path, monkeypatch)
    created = client.post("/api/workbench/conflict-agents/batches", json={
        "repo": str(root), "pr_numbers": [7],
    })
    assert created.status_code == 202, created.text
    session = created.json()["sessions"][0]
    with client.app.state.connect() as conn:
        conn.execute("UPDATE wb_conflict_session SET status='ready' WHERE id=?", (session["id"],))
        conn.commit()
    with conflict_agent._ACTIVE_LOCK:
        conflict_agent._ACTIVE_RUNS.pop(session["id"], None)
    assert not session["worktree_path"]
    with client.app.state.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM wb_conflict_message WHERE session_id=?", (session["id"],)).fetchone()[0]
    deleted = client.delete(f"/api/workbench/conflict-agents/sessions/{session['id']}")
    assert deleted.status_code == 200, deleted.text
    with client.app.state.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM wb_conflict_session WHERE id=?", (session["id"],)).fetchone()[0] == 0
        for table in ("wb_conflict_message", "wb_conflict_event", "wb_conflict_triage"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE session_id=?", (session["id"],)).fetchone()[0] == 0
    recreated = client.post("/api/workbench/conflict-agents/batches", json={
        "repo": str(root), "pr_numbers": [7],
    })
    assert recreated.status_code == 202, recreated.text
    assert recreated.json()["sessions"][0]["id"] != session["id"]


def test_delete_archived_awaiting_acceptance_session_cleans_worktree(tmp_path, monkeypatch):
    client = _client(tmp_path)
    client.app.state.workbench_scheduler.enqueue = lambda **kwargs: None
    root, _worktree, _pulls, _sha = _remote_batch_fixture(client, tmp_path, monkeypatch)
    created = client.post("/api/workbench/conflict-agents/batches", json={
        "repo": str(root), "pr_numbers": [7],
    })
    assert created.status_code == 202, created.text
    session = created.json()["sessions"][0]
    with client.app.state.connect() as conn:
        session = conflict_agent._ensure_remote_worktree(
            conn, conflict_agent._session(conn, session["id"]),
        )
    worktree = Path(session["worktree_path"])
    with conflict_agent._ACTIVE_LOCK:
        conflict_agent._ACTIVE_RUNS.pop(session["id"], None)
    _awaiting(client, session["id"])
    prefix = f"/api/workbench/conflict-agents/sessions/{session['id']}"
    archived = client.post(f"{prefix}/archive")
    assert archived.status_code == 200, archived.text
    deleted = client.delete(prefix)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["worktree_cleanup"]["deleted"] is True
    assert not worktree.exists()


def test_delete_locked_session_requires_force_release(tmp_path, monkeypatch):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    req_id = _requirement(client, root, worktree)
    session = client.post(f"/api/workbench/conflict-agents/from-requirement/{req_id}").json()["session"]
    with client.app.state.connect() as conn:
        conn.execute("UPDATE wb_conflict_session SET repo_lock_held=1,repo_lock_oid='lock-1' WHERE id=?", (session["id"],))
        conn.commit()
    prefix = f"/api/workbench/conflict-agents/sessions/{session['id']}"
    protected = client.delete(prefix)
    assert protected.status_code == 409 and "仓库锁" in protected.json()["detail"]
    released = []
    monkeypatch.setattr(conflict_agent, "_lock_workspace", lambda session: {})
    monkeypatch.setattr(
        conflict_repo_lock, "release_if_owned",
        lambda workspace, session_id, version, **kwargs: (
            released.append((session_id, version))
            or {"status": "released", "oid": "lock-1", "owner": {}}
        ),
    )
    with client.app.state.connect() as conn:
        expected_version = conn.execute(
            "SELECT repo_lock_version FROM wb_conflict_session WHERE id=?",
            (session["id"],),
        ).fetchone()[0]
    deleted = client.delete(prefix, params={"force_release_lock": "true"})
    assert deleted.status_code == 200, deleted.text
    assert released == [(session["id"], expected_version)]
    assert deleted.json()["lock_released"] is True


def test_remote_batch_stops_for_acceptance_then_advances_after_merge(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("pr")
    client = _client(tmp_path)
    root, _worktree, _pulls, _sha = _remote_batch_fixture(
        client, tmp_path, monkeypatch, numbers=(7, 8),
    )
    requirement = client.post("/api/kanban", json={
        "title": "远端 PR 关联需求", "project_repo": str(root),
    }).json()
    with client.app.state.connect() as conn:
        conn.execute(
            """UPDATE requirement
               SET status='ready',branch='feature/remote-7',pr_number=7,
                   pr_url='https://github.test/pull/7',pr_head='feature/remote-7'
               WHERE id=?""",
            (requirement["id"],),
        )
        conn.commit()
    queued = []
    client.app.state.workbench_scheduler.enqueue = lambda **kwargs: queued.append(kwargs) or {"id": "q"}
    def unexpected(*args, **kwargs):
        pytest.fail("已包含基线，不应启动 Agent 或发布交付 PR")

    monkeypatch.setattr(conflict_agent, "run_cli_harness", unexpected)
    monkeypatch.setattr(conflict_agent, "_publish_remote_resolution", unexpected)
    merges = []

    def fake_merge(conn, number, body, *, conflict_guard, conflict_repo):
        assert conflict_repo == "upstream/repo"
        conflict_guard()
        assert conflict_repo_lock.current(github_pr._workspace(body.repo))
        merges.append(number)
        return {
            "merged": True, "worktree_cleanup": {"deleted": False},
            "pull": {"html_url": f"https://github.test/pull/{number}"},
        }

    monkeypatch.setattr(conflict_agent.github_pr, "merge_pull", fake_merge)
    created = client.post("/api/workbench/conflict-agents/batches", json={
        "repo": str(root), "pr_numbers": [7, 8],
    })
    assert created.status_code == 202, created.text
    sessions = created.json()["sessions"]
    first, second = sessions
    assert first["worktree_path"] == second["worktree_path"] == ""
    assert first["kanban_requirement_id"] == requirement["id"]
    assert second["kanban_requirement_id"] == ""

    with monkeypatch.context() as clean:
        clean.setattr(conflict_repo_lock, "_push", unexpected)
        clean.setattr(conflict_agent.triage, "prepare", unexpected)
        queued.pop()["runner"]()
    state = client.get(
        f"/api/workbench/conflict-agents/sessions/{first['id']}",
    ).json()["session"]
    assert state["status"] == "awaiting_acceptance"
    assert state["batch"]["status"] == "waiting_acceptance"
    assert state["pr_head_sha"] == _sha and state["last_output"] == "无需解决冲突"
    monkeypatch.setattr(conflict_agent.conflict_preview, "launch",
                        lambda s: {"message": "已启动", "url": "http://127.0.0.1:8181/"})
    prefix = "/api/workbench/conflict-agents/sessions/"
    assert client.post(prefix + first["id"] + "/launch").json()["message"] == "已启动"
    assert client.post(prefix + second["id"] + "/launch").status_code == 409
    assert merges == []
    assert not state["repo_lock_held"] and not conflict_repo_lock.current(github_pr._workspace(root))
    assert client.get(
        f"/api/workbench/conflict-agents/sessions/{second['id']}",
    ).json()["session"]["status"] == "ready"
    blocked = client.post(
        f"/api/workbench/conflict-agents/sessions/{second['id']}/run", json={},
    )
    assert blocked.status_code == 409
    assert "人工验收并合并后" in blocked.json()["detail"]

    accepted = client.post(
        f"/api/workbench/conflict-agents/sessions/{first['id']}/accept",
        json={"method": "merge"},
    )
    assert accepted.status_code == 200, accepted.text
    assert merges == [7]
    with client.app.state.connect() as conn:
        assert conn.execute(
            "SELECT status FROM requirement WHERE id=?", (requirement["id"],),
        ).fetchone()[0] == "done"
    assert accepted.json()["session"]["status"] == "completed"
    assert accepted.json()["next_session"]["id"] == second["id"]
    assert not accepted.json()["next_session"]["worktree_path"]
    next_state = client.get(
        f"/api/workbench/conflict-agents/sessions/{second['id']}",
    ).json()["session"]
    assert next_state["status"] == "queued" and next_state["batch"]["status"] == "processing"
    assert merges == [7]


def test_external_fork_uses_maintainer_delivery_pr_and_closes_original(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("pr")
    client = _client(tmp_path)
    root, _worktree, _pulls, _sha = _remote_batch_fixture(
        client, tmp_path, monkeypatch, numbers=(7,), head_repo="other/fork",
    )
    _advance_base(root)
    _git(root, "push", "upstream", "main")
    requirement = client.post("/api/kanban", json={
        "title": "外部 fork 关联需求", "project_repo": str(root),
    }).json()
    with client.app.state.connect() as conn:
        conn.execute(
            """UPDATE requirement
               SET status='ready',pr_number=7,pr_url='https://github.test/pull/7'
               WHERE id=?""",
            (requirement["id"],),
        )
        conn.commit()
    queued = []
    client.app.state.workbench_scheduler.enqueue = lambda **kwargs: queued.append(kwargs)
    monkeypatch.setattr(conflict_agent, "_build_env_overrides", lambda *args: {})
    monkeypatch.setattr(conflict_agent, "run_cli_harness", lambda **kwargs: SimpleNamespace(
        ok=True, text="solved", error="", status="completed",
    ))
    created = client.post("/api/workbench/conflict-agents/batches", json={
        "repo": str(root), "pr_numbers": [7],
    })
    assert created.status_code == 202, created.text
    session = created.json()["sessions"][0]
    assert session["pr_head_repo"] == "other/fork" and session["pub_ok"] == 0
    assert session["kanban_requirement_id"] == requirement["id"]

    published = []
    monkeypatch.setattr(conflict_agent.github_pr, "create_pull", lambda conn, body, **kwargs: published.append(body) or {
        "number": 99, "html_url": "https://github.test/pull/99",
    })
    queued.pop()["runner"]()
    detail = client.get(f"/api/workbench/conflict-agents/sessions/{session['id']}").json()
    updated = detail["session"]
    assert updated["status"] == "awaiting_acceptance" and not updated["repo_lock_held"]
    assert _sha != updated["pr_head_sha"]
    assert detail["triage"]["summary"] == "无关联自动化测试，需人工确认"
    assert updated["pr_head_sha"] == conflict_agent.git_tree._head(Path(updated["worktree_path"]))["sha"]
    assert updated["delivery_pr_number"] == 99
    assert updated["delivery_head"] == updated["branch"]
    assert published and published[0].head == updated["branch"] and published[0].push

    merges, closed = [], []
    def fake_merge(conn, number, body, *, conflict_guard, conflict_repo):
        assert conflict_repo == "upstream/repo"
        conflict_guard()
        assert conflict_repo_lock.current(github_pr._workspace(body.repo))
        merges.append(number)
        return {"merged": True, "worktree_cleanup": {"deleted": False}, "pull": {}}

    monkeypatch.setattr(conflict_agent.github_pr, "merge_pull", fake_merge)
    monkeypatch.setattr(
        conflict_agent.github_pr, "update_pull",
        lambda conn, number, body: closed.append((number, body.state)) or {"state": body.state},
    )
    accepted = client.post(
        f"/api/workbench/conflict-agents/sessions/{session['id']}/accept",
        json={"method": "merge"},
    )
    assert accepted.status_code == 200, accepted.text
    assert merges == [99] and closed == [(7, "closed")]
    with client.app.state.connect() as conn:
        linked = conn.execute(
            "SELECT status,pr_number,pr_url FROM requirement WHERE id=?",
            (requirement["id"],),
        ).fetchone()
    assert tuple(linked) == ("done", 99, "https://github.test/pull/99")


def test_repo_lock_released_after_failure_wait_and_merge(tmp_path, monkeypatch, requirement_lock_remote):
    first_path, second_path = tmp_path / "first", tmp_path / "second"
    for path in (first_path, second_path):
        path.mkdir()
    first, second = _client(first_path), _client(second_path)
    first_repo, first_tree = _repo(first_path)
    _advance_base(first_repo)
    second_repo, second_tree = _repo(second_path)
    prefix = "/api/workbench/conflict-agents"
    first_id = first.post(f"{prefix}/from-requirement/{_requirement(first, first_repo, first_tree)}").json()["session"]["id"]
    second_id = second.post(f"{prefix}/from-requirement/{_requirement(second, second_repo, second_tree, pr_number=43)}").json()["session"]["id"]
    workspace = github_pr._workspace(first_repo)
    _git(first_repo, "push", str(requirement_lock_remote), "main")
    agent_ok = False

    def harness_run(**kwargs):
        isolated = Path(kwargs["worktree_path"])
        assert isolated not in (first_tree, second_tree)
        if not agent_ok:
            (isolated / "README.md").write_text("failed edit", encoding="utf-8")
            _git(isolated, "add", "README.md")
        return SimpleNamespace(ok=agent_ok, text="agent", error="" if agent_ok else "test failure", status="completed")

    monkeypatch.setattr(conflict_agent, "_build_env_overrides", lambda *args: {})
    monkeypatch.setattr(conflict_agent, "run_cli_harness", harness_run)
    for client in (first, second):
        client.app.state.workbench_scheduler.enqueue = lambda **kwargs: kwargs["runner"]()
    monkeypatch.setattr(github_pr, "_read_connection", lambda conn: "")
    monkeypatch.setattr(github_pr, "_sync_after_merge", lambda *args: {})
    merged = False
    allow_merge = False
    put_count = 0

    def fake_api(request):
        nonlocal merged, put_count
        if request.method == "PUT":
            put_count += 1
            assert conflict_repo_lock.current(workspace)
            if not allow_merge:
                return httpx.Response(409, json={"message": "checks pending"})
            assert json.loads(request.content)["sha"] == conflict_agent.git_tree._head(first_tree)["sha"]
            merged = True
            return httpx.Response(200, json={"merged": True, "sha": "f" * 40})
        if "/git/matching-refs/" in request.url.path:
            return httpx.Response(200, json=[{"ref": conflict_repo_lock.REF}] if conflict_repo_lock.current(workspace) else [])
        if request.url.path.endswith(("/pulls/42", "/pulls/43")):
            number = int(request.url.path.rsplit("/", 1)[-1])
            tip = conflict_agent.git_tree._head(first_tree if number == 42 else second_tree)["sha"]
            return httpx.Response(200, json={
                "number": number, "state": "closed" if merged else "open", "merged": merged,
                "head": {"ref": "feature/conflict", "sha": tip, "repo": {"full_name": "owner/repo"}},
                "base": {"ref": "main", "repo": {"full_name": "owner/repo"}},
            })
        return httpx.Response(404, json={"message": "Not Found"})

    monkeypatch.setattr(github_pr, "_make_client", lambda token: httpx.Client(
        base_url="https://api.github.test", transport=httpx.MockTransport(fake_api), trust_env=False,
    ))

    def run(client, sid):
        response = client.post(f"{prefix}/sessions/{sid}/run", json={})
        assert response.status_code == 202, response.text
        return client.get(f"{prefix}/sessions/{sid}").json()["session"]

    first_attempt = run(first, first_id)
    assert first_attempt["status"] == "failed" and not first_attempt["repo_lock_held"]
    assert first_attempt["last_output"] == "agent" and first_attempt["last_error"] == "test failure"
    assert (first_tree / "README.md").read_text(encoding="utf-8") == "updated base\n"
    assert not conflict_repo_lock.current(workspace)
    owner = conflict_repo_lock.new_owner(first_repo, "other", 12)
    conflict_repo_lock.acquire(workspace, owner)
    other = run(second, second_id)
    assert other["status"] == "failed" and "持锁" in other["last_error"]
    assert not other["repo_lock_oid"]
    bypass = second.post("/api/github/pulls/42/merge", json={"repo": str(second_repo), "confirm": True})
    assert bypass.status_code == 409 and put_count == 0

    conflict_repo_lock.release_after_merge(workspace, owner)
    agent_ok = True
    assert run(first, first_id)["status"] == "awaiting_acceptance"
    assert not conflict_repo_lock.current(workspace)
    assert run(second, second_id)["status"] == "awaiting_acceptance"
    accept_url = f"{prefix}/sessions/{first_id}/accept"
    assert first.post(accept_url, json={}).status_code == 409
    assert not conflict_repo_lock.current(workspace)
    allow_merge = True
    accepted = first.post(accept_url, json={})
    assert accepted.status_code == 200, accepted.text
    assert put_count == 2 and not accepted.json()["session"]["repo_lock_held"]
    assert not conflict_repo_lock.current(workspace)


def test_repo_lock_git_hooks_and_compare_and_swap(tmp_path, monkeypatch, requirement_lock_remote):
    other = tmp_path / "second"
    other.mkdir()
    first_path, _ = _repo(tmp_path)
    second_path, _ = _repo(other)
    first = github_pr._workspace(first_path)
    second = github_pr._workspace(second_path)
    first_owner = conflict_repo_lock.new_owner(first_path, "first", 42)
    second_owner = conflict_repo_lock.new_owner(second_path, "second", 43)

    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook = hooks / "pre-push"
    hook.write_bytes(b"#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    _git(first_path, "config", "core.hooksPath", str(hooks))
    with pytest.raises(conflict_repo_lock.LockNotAcquired):
        conflict_repo_lock.acquire(first, first_owner)
    assert not conflict_repo_lock.current(first)
    _git(first_path, "config", "--unset", "core.hooksPath")

    push = conflict_repo_lock._push
    race = threading.Barrier(2)

    def competing_push(*args):
        race.wait(timeout=10)
        return push(*args)

    def acquire(workspace, owner):
        try:
            conflict_repo_lock.acquire(workspace, owner)
        except conflict_repo_lock.LockNotAcquired:
            return None
        return workspace, owner

    monkeypatch.setattr(conflict_repo_lock, "_push", competing_push)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(acquire, first, first_owner), pool.submit(acquire, second, second_owner)]
        winners = [result for task in results if (result := task.result())]
    assert len(winners) == 1
    winner, owner = winners[0]
    successor, next_owner = (second, second_owner) if owner == first_owner else (first, first_owner)
    assert conflict_repo_lock.current(winner) == owner

    def replace_before_stale_delete(workspace, expected, source):
        assert push(winner, owner, "").returncode == 0
        assert push(successor, "", next_owner).returncode == 0
        stale_delete = push(workspace, expected, source)
        assert stale_delete.returncode != 0
        return stale_delete

    monkeypatch.setattr(conflict_repo_lock, "_push", replace_before_stale_delete)
    conflict_repo_lock.release_after_merge(winner, owner)
    assert conflict_repo_lock.current(successor) == next_owner


def test_merge_releases_sqlite_lock_before_issue_sync(
    tmp_path, monkeypatch, requirement_lock_remote,
):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    requirement_id = _requirement(client, root, worktree)
    session = client.post(
        f"/api/workbench/conflict-agents/from-requirement/{requirement_id}"
    ).json()["session"]
    _verified(client, session["id"], root, requirement_lock_remote)
    with client.app.state.connect() as conn:
        conn.execute(
            "UPDATE requirement SET source='github',github_number=73 "
            "WHERE id=?",
            (requirement_id,),
        )
        conn.commit()

    monkeypatch.setattr(
        conflict_agent.github_pr,
        "merge_pull",
        lambda *args, **kwargs: {
            "merged": True,
            "worktree_cleanup": {"deleted": False},
            "pull": {"html_url": "https://github.test/pr/42"},
        },
    )
    syncing = threading.Event()
    release = threading.Event()

    def blocking_issue_sync(conn, repo, card, *, remote="upstream", **kwargs):
        syncing.set()
        assert release.wait(5)
        return {
            "github_updated_at": "2026-12-25T00:00:00+00:00",
            "github_url": "https://github.test/issues/73",
        }

    monkeypatch.setattr(kanban.github_issues, "update_issue", blocking_issue_sync)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            client.post,
            f"/api/workbench/conflict-agents/sessions/{session['id']}/merge",
            json={"method": "merge"},
        )
        assert syncing.wait(5)
        try:
            with sqlite3.connect(tmp_path / "conflict.sqlite3", timeout=0.2) as other:
                other.execute(
                    "UPDATE requirement SET detail=? WHERE id=?",
                    ("concurrent write", requirement_id),
                )
                other.commit()
        finally:
            release.set()
        response = future.result(timeout=10)
    assert response.status_code == 200, response.text
    assert response.json()["session"]["pr_state"] == "merged"


def test_merge_waits_for_github_without_sqlite_write_transaction(
    tmp_path, monkeypatch, requirement_lock_remote,
):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    requirement_id = _requirement(client, root, worktree)
    session = client.post(
        f"/api/workbench/conflict-agents/from-requirement/{requirement_id}"
    ).json()["session"]
    _verified(client, session["id"], root, requirement_lock_remote)
    merging = threading.Event()
    release = threading.Event()

    def blocking_merge(conn, number, body, **kwargs):
        assert not conn.in_transaction
        merging.set()
        assert release.wait(5)
        return {
            "merged": True,
            "worktree_cleanup": {"deleted": False},
            "pull": {"html_url": f"https://github.test/pr/{number}"},
        }

    monkeypatch.setattr(conflict_agent.github_pr, "merge_pull", blocking_merge)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            client.post,
            f"/api/workbench/conflict-agents/sessions/{session['id']}/merge",
            json={"method": "merge"},
        )
        assert merging.wait(5)
        try:
            with sqlite3.connect(tmp_path / "conflict.sqlite3", timeout=0.2) as other:
                other.execute(
                    "UPDATE requirement SET detail=? WHERE id=?",
                    ("concurrent while merging", requirement_id),
                )
                other.commit()
        finally:
            release.set()
        response = future.result(timeout=10)
    assert response.status_code == 200, response.text


def test_remote_worktree_preparation_commits_before_git_fetch(tmp_path, monkeypatch):
    db = sqlite_runtime.connect(":memory:", operation="测试远端工作树准备")
    conflict_agent._init(db)
    now = "2026-12-25T00:00:00+00:00"
    db.execute(
        """INSERT INTO wb_conflict_session(
               id,requirement_id,source_kind,repo_root,pr_number,base_branch,created,updated
           ) VALUES(?,?,?,?,?,?,?,?)""",
        ("sid", "github:owner/repo#7", "github_pr", str(tmp_path), 7, "main", now, now),
    )
    db.commit()
    session = dict(db.execute(
        "SELECT * FROM wb_conflict_session WHERE id='sid'",
    ).fetchone())
    seen = {}

    monkeypatch.setattr(
        conflict_agent.github_pr,
        "_workspace",
        lambda repo, require_upstream=False: {
            "path": tmp_path,
            "origin": {"full_name": "owner/repo"},
        },
    )

    def fake_fetch(root, workspace, pull):
        seen["in_transaction"] = db.in_transaction
        return "upstream", "refs/pull/7/head", "a" * 40, "a" * 40

    monkeypatch.setattr(conflict_agent, "_fetch_pull_head", fake_fetch)
    monkeypatch.setattr(conflict_agent, "_unique_conflict_branch", lambda root, number: "conflict/pr-7")
    monkeypatch.setattr(conflict_agent, "_unique_worktree_path", lambda root, pull: tmp_path / "wt")
    monkeypatch.setattr(
        conflict_agent.git_tree,
        "create_worktree",
        lambda **kwargs: {"path": str(tmp_path / "wt")},
    )
    monkeypatch.setattr(
        conflict_agent,
        "_session",
        lambda conn, sid: dict(conn.execute(
            "SELECT * FROM wb_conflict_session WHERE id=?", (sid,),
        ).fetchone()),
    )

    db.execute("UPDATE wb_conflict_session SET requirement_title='pending' WHERE id='sid'")
    assert db.in_transaction
    result = conflict_agent._ensure_remote_worktree(db, session)

    assert result["worktree_path"] == str(tmp_path / "wt")
    assert seen == {"in_transaction": False}
    db.close()


def test_conflict_agent_releases_pending_write_before_isolated_cli_copy(monkeypatch):
    db = sqlite_runtime.connect(":memory:", operation="测试冲突 CLI 启动")
    conflict_agent._init(db)
    session = {
        "id": "sid",
        "worktree_path": "unused",
        "external_session_id": "",
        "external_session_cli": "",
        "batch_id": "",
    }
    monkeypatch.setattr(conflict_agent, "_build_conflict_prompt", lambda *args, **kwargs: "prompt")
    monkeypatch.setattr(conflict_agent, "_build_env_overrides", lambda *args: {})

    @contextmanager
    def isolated(conn, lease, current, report):
        assert not conn.in_transaction
        raise RuntimeError("stop after release check")
        yield

    monkeypatch.setattr(conflict_agent.conflict_cli_workspace, "isolated", isolated)

    db.execute(
        """INSERT INTO wb_conflict_event(id,session_id,kind,title,detail,data,created)
           VALUES('e1','sid','progress','pending','','{}','now')""",
    )
    assert db.in_transaction
    with pytest.raises(RuntimeError, match="stop after release check"):
        conflict_agent._invoke_conflict_agent(
            db, SimpleNamespace(version=1), session, {}, None, "",
            repair=False,
            cfg={"provider_mode": "official", "provider_id": ""},
            cli="codex", model="", effort="",
            on_process=None, is_cancelled=lambda: False,
        )
    db.close()


def test_merge_recovers_when_github_already_merged_and_main_advanced(
    tmp_path, monkeypatch, requirement_lock_remote,
):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    requirement_id = _requirement(client, root, worktree)
    session = client.post(
        f"/api/workbench/conflict-agents/from-requirement/{requirement_id}"
    ).json()["session"]
    _verified(client, session["id"], root, requirement_lock_remote)
    with client.app.state.connect() as conn:
        tip = conn.execute(
            "SELECT pr_head_sha FROM wb_conflict_session WHERE id=?",
            (session["id"],),
        ).fetchone()[0]

    (root / "advanced.txt").write_text("remote merge\n", encoding="utf-8")
    _git(root, "add", "advanced.txt")
    _git(root, "commit", "-m", "simulate GitHub merge")
    _git(root, "push", str(requirement_lock_remote), "main")

    merged_calls = []

    def unexpected_merge(*args, **kwargs):
        merged_calls.append(args)
        raise AssertionError("already merged PR must not be merged again")

    monkeypatch.setattr(conflict_agent.github_pr, "merge_pull", unexpected_merge)
    monkeypatch.setattr(
        conflict_agent.github_pr,
        "get_pull",
        lambda *args, **kwargs: {
            "pull": {
                "number": 42,
                "html_url": "https://github.test/pr/42",
                "merged": True,
                "state": "closed",
                "head": {
                    "ref": "feature/conflict",
                    "sha": tip,
                    "repo": {"full_name": "owner/repo"},
                },
                "base": {"ref": "main"},
                "merge_commit_sha": "f" * 40,
            },
        },
    )

    response = client.post(
        f"/api/workbench/conflict-agents/sessions/{session['id']}/merge",
        json={"method": "merge"},
    )
    assert response.status_code == 200, response.text
    assert merged_calls == []
    assert response.json()["session"]["pr_state"] == "merged"
    assert response.json()["session"]["status"] == "completed"
    assert response.json()["session"]["last_error"] == ""
    requirement = client.get("/api/kanban").json()[0]
    assert requirement["status"] == "done"
    assert requirement["pr_state"] == "merged"


def test_merge_recovers_after_github_merge_succeeds_and_local_write_fails(
    tmp_path, monkeypatch, requirement_lock_remote,
):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    requirement_id = _requirement(client, root, worktree)
    session = client.post(
        f"/api/workbench/conflict-agents/from-requirement/{requirement_id}"
    ).json()["session"]
    _verified(client, session["id"], root, requirement_lock_remote)
    state = {"merged": False, "merge_attempts": 0}

    def unstable_merge(conn, number, body, **kwargs):
        if not state["merged"]:
            state["merge_attempts"] += 1
            state["merged"] = True
            raise sqlite3.OperationalError("simulated local merge write failure")
        return {
            "merged": True,
            "recovered": True,
            "worktree_cleanup": {"deleted": False},
            "pull": {"html_url": f"https://github.test/pr/{number}"},
        }

    monkeypatch.setattr(conflict_agent.github_pr, "merge_pull", unstable_merge)
    with pytest.raises(sqlite3.OperationalError, match="simulated local merge write failure"):
        client.post(
            f"/api/workbench/conflict-agents/sessions/{session['id']}/merge",
            json={"method": "merge"},
        )
    with client.app.state.connect() as conn:
        pending = dict(conn.execute(
            "SELECT status,pr_state,repo_lock_held FROM wb_conflict_session WHERE id=?",
            (session["id"],),
        ).fetchone())
    assert pending == {
        "status": "awaiting_acceptance",
        "pr_state": "open",
        "repo_lock_held": 0,
    }

    recovered = client.post(
        f"/api/workbench/conflict-agents/sessions/{session['id']}/merge",
        json={"method": "merge"},
    )
    assert recovered.status_code == 200, recovered.text
    assert state["merge_attempts"] == 1
    assert recovered.json()["merge"]["result"]["recovered"] is True
    assert recovered.json()["session"]["pr_state"] == "merged"
    assert recovered.json()["session"]["status"] == "completed"
    requirement = client.get("/api/kanban").json()[0]
    assert requirement["status"] == "done"
    assert requirement["pr_state"] == "merged"
