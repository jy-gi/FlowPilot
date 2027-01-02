import json
import os
import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from time import sleep
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import check_runner
import git_tree
import cli_agents
import codex_main_agent
import github_pr
import key_store
import main_agent_workspaces
import main_agents
import providers
from main import create_app


@pytest.fixture(scope="session", autouse=True)
def _leave_pytest_temps_removable(tmp_path_factory):
    """Keep pytest temps deletable by older runners after Windows Git tests."""
    yield
    if os.name == "nt":
        check_runner._make_tree_writable(tmp_path_factory.getbasetemp())


BASE = "http://127.0.0.1:8131"
WORKBENCH = "/api/workbench"


def git(root, *args):
    subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def repo_with_worktree(tmp_path, branch="requirement/main-agent-link"):
    root = tmp_path / "repo"
    worktree = tmp_path / "worktree"
    root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "config", "user.name", "FlowPilot Test")
    git(root, "config", "user.email", "flowpilot@example.test")
    (root / "README.md").write_text("# test\n", encoding="utf-8")
    git(root, "add", "README.md")
    git(root, "commit", "-m", "initial")
    git(root, "worktree", "add", "-b", branch, str(worktree), "main")
    return root, worktree, branch


def drop_worktree_registration(target):
    gitfile = Path(target) / ".git"
    if gitfile.exists():
        line = gitfile.read_text(encoding="utf-8").strip()
        if line.startswith("gitdir:"):
            admin = Path(line.split(":", 1)[1].strip())
            if not admin.is_absolute():
                admin = (Path(target) / admin).resolve()
            shutil.rmtree(admin, ignore_errors=True)
        gitfile.unlink()


def service(tmp_path):
    database = tmp_path / "main-agents.sqlite3"
    client = TestClient(create_app(database), base_url=BASE)
    session = client.get(
        "/api/workbench/session",
        headers={"Origin": BASE},
    )
    assert session.status_code == 200
    client.headers.update({
        "Origin": BASE,
        "X-Workbench-Token": session.json()["token"],
    })
    return client, database


def test_development_rules_require_project_local_acceptance_samples():
    rules = main_agents.DEVELOPMENT_RULES
    assert "被开发项目" in rules
    assert "项目自身的实际页面、数据或交互" in rules
    assert "项目原有启动方式" in rules
    assert "主 Agent 页面里的演示面板" in rules
    assert "不得只写临时本地数据" in rules
    assert "正式环境默认行为" in rules
    assert "### 动手试试" not in rules


def test_development_rules_require_manual_trial_command_for_ui_changes():
    rules = main_agents.DEVELOPMENT_RULES
    assert "涉及页面或交互的改动" in rules
    assert "单独一行" in rules
    assert "手动试用" in rules
    assert r".\.venv\Scripts\python.exe desktop\host.py" in rules
    assert "预期变化" in rules
    assert "验收用例命令" in rules
    assert "dev.ps1" in rules
    assert "仅作备选" in rules


def test_retired_bailian_executor_is_removed_from_old_database(tmp_path):
    client, _database = service(tmp_path)
    stamp = "2026-12-01T00:00:00+00:00"
    with client.app.state.connect() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS wb_deepseek_setup(
                id INTEGER PRIMARY KEY CHECK(id=1),
                default_mode TEXT NOT NULL,as_main INTEGER NOT NULL,
                as_child INTEGER NOT NULL,auto_route INTEGER NOT NULL
            )"""
        )
        conn.execute("INSERT OR REPLACE INTO wb_deepseek_setup VALUES(1,'readonly',1,1,1)")
        for executor_id, base_id in (
            ("flowpilot-deepseek", ""),
            ("flowpilot-deepseek@review", "flowpilot-deepseek"),
        ):
            conn.execute(
                """INSERT OR REPLACE INTO wb_main_agent_rule(
                    kind,executor_id,base_executor_id,enabled,updated
                ) VALUES('cli',?,?,1,?)""",
                (executor_id, base_id, stamp),
            )
        conn.execute(
            """UPDATE wb_main_agent_route
               SET preferred_kind='cli',preferred_id='flowpilot-deepseek',
                   preferred_model='deepseek-v4.1-flash',preferred_reasoning_effort='max',
                   fallbacks=?,updated=?
               WHERE task_type='code_research'""",
            (
                json.dumps([
                    {"kind": "cli", "executor_id": "dsh"},
                    {"kind": "cli", "executor_id": "flowpilot-deepseek@review"},
                ]),
                stamp,
            ),
        )
        conn.execute(
            """INSERT INTO wb_main_agent(
                id,requirement_id,requirement_title,repo_root,branch,worktree_path,
                base_commit,executor_kind,executor_id,executor_name,model,reasoning_effort,
                status,context_json,created,updated
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "legacy-agent", "legacy-req", "旧会话", "C:/repo", "feat/legacy",
                "C:/repo-legacy-wt", "abc123", "cli", "flowpilot-deepseek",
                "DeepSeek CLI · 百炼", "deepseek-v4.1-flash", "max",
                "waiting", "{}", stamp, stamp,
            ),
        )
        conn.execute(
            """INSERT INTO wb_main_agent_task(
                id,agent_id,title,task_type,instruction,permission,executor_kind,
                executor_id,executor_name,status,created,updated
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "legacy-task", "legacy-agent", "旧子任务", "code_research", "检查代码",
                "readonly", "cli", "flowpilot-deepseek", "DeepSeek CLI · 百炼",
                "queued", stamp, stamp,
            ),
        )
        conn.commit()
        main_agents.init_tables(conn)
        assert conn.execute(
            "SELECT count(*) FROM wb_main_agent_rule WHERE executor_id LIKE 'flowpilot-deepseek%' "
            "OR base_executor_id='flowpilot-deepseek'"
        ).fetchone()[0] == 0
        route = dict(conn.execute(
            "SELECT * FROM wb_main_agent_route WHERE task_type='code_research'"
        ).fetchone())
        assert route["preferred_kind"] == route["preferred_id"] == ""
        assert route["preferred_model"] == route["preferred_reasoning_effort"] == ""
        assert json.loads(route["fallbacks"]) == [{"kind": "cli", "executor_id": "dsh"}]
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_deepseek_setup'"
        ).fetchone() is None
        legacy_agent = dict(conn.execute(
            "SELECT * FROM wb_main_agent WHERE id='legacy-agent'"
        ).fetchone())
        assert legacy_agent["executor_kind"] == legacy_agent["executor_id"] == ""
        assert legacy_agent["executor_name"] == legacy_agent["model"] == ""
        assert legacy_agent["status"] == "needs_selection"
        legacy_task = dict(conn.execute(
            "SELECT * FROM wb_main_agent_task WHERE id='legacy-task'"
        ).fetchone())
        assert legacy_task["status"] == "failed"
        assert "执行器已移除" in legacy_task["error"]
        conn.commit()
    rules = client.get(f"{WORKBENCH}/main-agent-rules").json()["cli"]
    assert all(not str(item["id"]).startswith("flowpilot-deepseek") for item in rules)


def test_dsh_and_unsupported_cli_collaboration_capabilities():
    def builtin_agent(executor_id):
        definition = next(item for item in cli_agents.BUILTIN_AGENTS if item["id"] == executor_id)
        return {
            "id": executor_id,
            "name": definition["name"],
            "category": "cli",
            "installed": True,
            "args_template": definition["exec_args"],
            "readonly_args": definition["readonly_args"],
            "models": ["deepseek-flash"] if executor_id == "dsh" else [],
            "reasoning_efforts": definition.get("reasoning_efforts") or [],
            "reasoning_mode": definition.get("reasoning_mode") or "",
            "supports_third_party_api": definition.get("supports_third_party_api", False),
            "api_env_map": definition.get("api_env_map") or {},
            "description": definition.get("description") or "",
            "profile": {"enabled": True},
        }

    dsh = main_agents._build_cli_executor_item(
        builtin_agent("dsh"), None, executor_id="dsh", is_preset=False, profile_map={},
    )
    assert dsh["can_delegate"] is True
    assert "通过 MCP 调用 FlowPilot 子任务路由" in dsh["collaboration_capability"]
    assert dsh["collaboration_capability"] in dsh["capabilities"]

    aider = main_agents._build_cli_executor_item(
        builtin_agent("aider"), None, executor_id="aider", is_preset=False, profile_map={},
    )
    assert aider["can_delegate"] is False
    assert aider["collaboration_capability"] == "不支持 MCP 协作工具"
    assert "不支持 MCP 协作工具" in aider["capabilities"]
    assert all(
        item["id"] != "flowpilot-deepseek"
        for item in cli_agents.BUILTIN_AGENTS
    )


def insert_claimed_requirement(client, root, worktree, branch, title="接通主 Agent"):
    with client.app.state.connect() as conn:
        requirement_id = str(uuid4())
        conn.execute(
            """
            INSERT INTO requirement(
                id,title,detail,status,priority,assignee,tags,project_repo,repo,
                branch,worktree,position,created,updated
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                requirement_id, title, "验证需求、分支和 Worktree 被完整打包。",
                "doing", "high", "tester", json.dumps(["主 Agent", "上下文"], ensure_ascii=False),
                str(root), str(root), branch, str(worktree), 1000,
                "2026-12-17T00:00:00+00:00", "2026-12-17T00:00:00+00:00",
            ),
        )
        conn.commit()
    return requirement_id


def configure_api_executor(client, monkeypatch):
    profile_id = "deepseek-test"
    settings = {
        "activeId": profile_id,
        "profiles": [{
            "id": profile_id,
            "name": "DeepSeek Test",
            "protocol": "openai",
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-test",
            "models": ["deepseek-test", "deepseek-lite"],
            "custom": False,
        }],
    }
    with client.app.state.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO model_settings(id,profiles) VALUES(1,?)",
            (json.dumps(settings, ensure_ascii=False),),
        )
        conn.commit()
    monkeypatch.setattr(
        key_store,
        "list_keys",
        lambda conn: {profile_id: {"token": "fpkey_test", "protocol": "openai", "base_url": "https://api.deepseek.com"}},
    )
    return profile_id


def test_claim_packages_requirement_and_creates_waiting_session(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    card = client.post(
        "/api/kanban",
        json={
            "title": "领取后进入主 Agent",
            "detail": "分支和 Worktree 创建后，不能自动调用模型，只等待用户发送。",
            "project_repo": str(root),
        },
    ).json()

    progress_callbacks = []

    def fake_claim_worktree(
        repo=None, branch="", path="", sync_main=False, progress=None,
    ):
        progress_callbacks.append(progress)
        assert callable(progress)
        progress("正在创建测试 Worktree…")
        return {
            "repo": str(root),
            "branch": branch,
            "path": str(worktree),
        }

    monkeypatch.setattr(git_tree, "claim_worktree", fake_claim_worktree)
    response = client.post(
        f"/api/kanban/{card['id']}/claim",
        json={"branch": branch, "path": str(worktree)},
    )
    assert response.status_code == 200, response.text
    claimed = response.json()
    assert claimed["status"] == "doing"
    assert claimed["main_agent_id"]
    assert claimed["main_agent_status"] == "needs_selection"
    assert len(progress_callbacks) == 1
    assert callable(progress_callbacks[0])

    agent = client.get(f"{WORKBENCH}/main-agents/{claimed['main_agent_id']}").json()
    assert agent["status"] == "needs_selection"
    assert agent["branch"] == branch
    assert agent["worktree_path"] == str(worktree)
    assert agent["messages"] == []
    assert agent["context_packet"]["requirement"]["title"] == "领取后进入主 Agent"
    assert "不能自动调用模型" in agent["context_packet"]["requirement"]["detail"]
    assert agent["context_packet"]["workspace"]["branch"] == branch

    repeated = main_agents.ensure_for_requirement(client.app.state.connect, card["id"])
    assert repeated["id"] == claimed["main_agent_id"]
    with client.app.state.connect() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM wb_main_agent WHERE requirement_id=?",
            (card["id"],),
        ).fetchone()[0]
    assert count == 1


def test_workspace_git_state_reads_branch_head_and_dirs_in_one_call(tmp_path, monkeypatch):
    _, worktree, branch = repo_with_worktree(tmp_path, branch="feat/single-read")
    calls = []
    original_git = main_agents.repositories._git

    def tracked_git(path, *args, **kwargs):
        calls.append((str(path), list(args)))
        return original_git(path, *args, **kwargs)

    monkeypatch.setattr(main_agents.repositories, "_git", tracked_git)
    state = main_agents._workspace_git_state(worktree)

    assert state["branch"] == branch
    assert state["head"] == git_tree._text(
        git_tree._run(worktree, ["rev-parse", "HEAD"])
    ).strip()
    assert Path(state["top"]).resolve() == worktree.resolve()
    assert Path(state["git_dir"]).is_dir()
    assert Path(state["common_dir"]).is_dir()
    assert len(calls) == 1
    assert calls[0][1][0] == "rev-parse"
    assert "HEAD^{commit}" in calls[0][1]


def test_worktree_snapshot_reads_branch_and_dirs_in_one_call(tmp_path, monkeypatch):
    _, worktree, branch = repo_with_worktree(tmp_path, branch="feat/snapshot-read")
    calls = []
    original_git = main_agents.repositories._git

    def tracked_git(path, *args, **kwargs):
        calls.append((str(path), list(args)))
        return original_git(path, *args, **kwargs)

    monkeypatch.setattr(main_agents.repositories, "_git", tracked_git)
    snapshot = main_agents._worktree_snapshot(worktree)

    assert snapshot is not None
    assert snapshot["branch"] == branch
    assert snapshot["path"] == worktree.resolve()
    assert Path(snapshot["git_dir"]).is_dir()
    assert Path(snapshot["common_dir"]).is_dir()
    assert len(calls) == 1


def test_api_main_agent_receives_requirement_workspace_and_executor_roles(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}").json()
    profile_id = configure_api_executor(client, monkeypatch)

    rulebook_before_add = client.get(f"{WORKBENCH}/main-agent-rules").json()
    assert rulebook_before_add["api"] == []
    assert rulebook_before_add["cli"] == []
    assert rulebook_before_add["candidates"]["api"] == []
    assert any(item["id"] == profile_id for item in rulebook_before_add["api_profiles"])
    assert client.get(f"{WORKBENCH}/main-agents/executors").json() == {"api": [], "cli": []}

    configured_api = client.put(
        f"{WORKBENCH}/main-agent-rules/api/{profile_id}",
        json={
            "enabled": True,
            "source": "DeepSeek",
            "billing": "api",
            "strengths": "需求拆解与文本审查",
            "limitations": "不能直接修改工作区",
            "aesthetic": 7,
            "cost": 6,
            "intelligence": 8,
            "responsibilities": ["规划", "审查"],
            "main_mode": "readonly",
        },
    )
    assert configured_api.status_code == 422
    assert "不能再加入执行器规则" in configured_api.json()["detail"]

    selected_api = client.put(
        f"{WORKBENCH}/main-agents/{agent['id']}/executor",
        json={"kind": "api", "executor_id": profile_id, "model": "deepseek-lite"},
    )
    assert selected_api.status_code == 422
    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False: codex_cli_agents(),
    )

    saved_rules = client.put(
        f"{WORKBENCH}/main-agent-rules/settings",
        json={"modules": [
            {"id": "workspace_scope", "enabled": False},
            {"id": "visual_threshold", "enabled": True, "min_score": 8},
        ]},
    )
    assert saved_rules.status_code == 200, saved_rules.text
    visual_module = next(
        item for item in saved_rules.json()["modules"] if item["id"] == "visual_threshold"
    )
    assert visual_module["min_score"] == 8
    saved_cli = client.put(
        f"{WORKBENCH}/main-agent-rules/cli/codex",
        json={
            "enabled": True,
            "source": "OpenAI",
            "billing": "membership",
            "strengths": "复杂代码修改与定位",
            "limitations": "不擅长纯视觉判断",
            "aesthetic": 6,
            "cost": 4,
            "intelligence": 9,
            "responsibilities": ["主实现", "复杂问题修复"],
            "main_mode": "readonly",
        },
    )
    assert saved_cli.status_code == 200, saved_cli.text
    assert saved_cli.json()["billing"] == "membership"
    assert saved_cli.json()["main_mode"] == "readonly"
    assert saved_cli.json()["source"] == "OpenAI"
    selected = client.put(
        f"{WORKBENCH}/main-agents/{agent['id']}/executor",
        json={"kind": "cli", "executor_id": "codex", "model": ""},
    )
    assert selected.status_code == 200, selected.text
    rulebook = client.get(f"{WORKBENCH}/main-agent-rules").json()
    assert "审美评分不低于 8" in rulebook["settings"]["delegation_rules"]
    assert "只读任务使用只读模式" not in rulebook["settings"]["delegation_rules"]
    codex_rule = next(item for item in rulebook["cli"] if item["id"] == "codex")
    assert codex_rule["strengths"] == "复杂代码修改与定位"
    assert codex_rule["intelligence"] == 9
    assert codex_rule["invocation"]["readonly"]
    assert codex_rule["invocation"]["write"]
    assert codex_rule["workspace_access"]["ready"] is True
    assert rulebook["tools"][0]["id"] == "project_workspace"
    assert rulebook["tools"][0]["status"] == "ready"
    assert len(rulebook["tools"][0]["requirements"]) >= 6
    route_saved = client.put(
        f"{WORKBENCH}/main-agent-routes/independent_review",
        json={
            "permission": "readonly",
            "preferred": {"kind": "cli", "executor_id": "codex"},
            "fallbacks": [],
            "hard_conditions": {
                "worktree_access": False,
                "source_differs": True,
                "min_aesthetic": None,
            },
            "expected_output": "问题清单",
        },
    )
    assert route_saved.status_code == 200, route_saved.text

    captured = []

    def run_turn(**kwargs):
        captured.append(kwargs)
        reply = "已收到需求包，建议先调研后实现。"
        emit = kwargs["on_event"]
        emit({"type": "thread_ready", "external_session_id": "api-boundary-session", "external_turn_id": ""})
        emit({"type": "turn_started", "external_session_id": "api-boundary-session", "external_turn_id": "api-boundary-turn"})
        emit({
            "type": "agent_message",
            "text": reply,
            "item_id": "api-boundary-reply",
            "external_session_id": "api-boundary-session",
            "external_turn_id": "api-boundary-turn",
        })
        return {
            "harness_type": "codex_app_server",
            "external_session_id": "api-boundary-session",
            "external_turn_id": "api-boundary-turn",
            "reply": reply,
        }

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    sent = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={
            "content": "独立审查当前实现，不要直接提交。",
        },
    )
    assert sent.status_code == 202, sent.text

    detail = None
    for _ in range(120):
        detail = client.get(f"{WORKBENCH}/main-agents/{agent['id']}").json()
        if detail["status"] == "waiting" and any(
            item["role"] == "assistant" for item in detail["messages"]
        ):
            break
        sleep(.05)
    assert detail
    assistant_message = next(
        item for item in reversed(detail["messages"]) if item["role"] == "assistant"
    )
    assert assistant_message["content"].startswith("已收到需求包")
    assert not any(
        item["metadata"].get("event") == "route"
        for item in detail["messages"]
    )

    system = captured[0]["developer_instructions"]
    assert "被开发项目" in system
    assert "项目自身的实际页面、数据或交互" in system
    assert "项目原有启动方式" in system
    assert "接通主 Agent" in system
    assert str(worktree) in system
    assert branch in system
    assert "子任务路由表（主 Agent 派发子任务时使用）" not in system
    assert "已派发子任务" not in system
    assert "主 Agent 工作记忆" not in system
    assert "本次路由" not in system
    assert "可选执行器能力" in system
    assert "来源：OpenAI" in system
    assert "CLI Harness" in system
    assert "FlowPilot 统一受控 Harness" in system
    assert "用户可见页面优先选择审美评分不低于 8" in system
    assert "只读任务使用只读模式" not in system
    assert "复杂代码修改与定位" in system
    assert "不擅长纯视觉判断" in system
    assert "计费：membership" in system
    assert captured[0]["user_input"] == "独立审查当前实现，不要直接提交。"


def wait_for_main_agent(client, agent_id, *, replies=1):
    detail = None
    for _ in range(200):
        detail = client.get(f"{WORKBENCH}/main-agents/{agent_id}").json()
        if detail["status"] == "error":
            raise AssertionError(detail.get("last_error") or detail)
        if detail["status"] == "waiting" and len(
            [item for item in detail["messages"] if item["role"] == "assistant"]
        ) >= replies:
            return detail
        sleep(0.05)
    assert detail
    return detail


def test_main_agent_delegates_subtask_dynamically_and_injects_ledger(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}").json()
    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False, refresh_models=False: codex_cli_agents(),
    )
    for executor_id, source in (("codex", "OpenAI"), ("child-cli", "OtherLab")):
        saved = client.put(
            f"{WORKBENCH}/main-agent-rules/cli/{executor_id}",
            json={
                "enabled": True,
                "source": source,
                "billing": "membership",
                "intelligence": 8,
                "responsibilities": ["需求规划"],
                "main_mode": "code",
            },
        )
        assert saved.status_code == 200, saved.text
    route = client.put(
        f"{WORKBENCH}/main-agent-routes/requirement_planning",
        json={
            "permission": "readonly",
            "preferred": {
                "kind": "cli",
                "executor_id": "child-cli",
                "model": "reviewer-model",
            },
            "fallbacks": [],
            "hard_conditions": {
                "worktree_access": False,
                "source_differs": False,
                "min_aesthetic": None,
            },
            "expected_output": "方案与任务拆分",
        },
    )
    assert route.status_code == 200, route.text
    selected = client.put(
        f"{WORKBENCH}/main-agents/{agent['id']}/executor",
        json={"kind": "cli", "executor_id": "codex", "model": "gpt-5.2-codex"},
    )
    assert selected.status_code == 200, selected.text

    child_calls = []

    def execute_child(executor, prompt, cwd, timeout=300, conn=None, *, mode="code", model="", **kwargs):
        child_calls.append({
            "executor": executor,
            "prompt": prompt,
            "cwd": cwd,
            "mode": mode,
            "model": model,
        })
        return {
            "stdout": "子 Agent 结论：方案拆成两步，先补测试。",
            "stderr": "",
            "exit_code": 0,
            "ok": True,
        }

    monkeypatch.setattr(cli_agents, "execute_cli_agent", execute_child)
    main_calls = []

    def run_turn(**kwargs):
        main_calls.append({
            "user_input": kwargs["user_input"],
            "developer_instructions": kwargs["developer_instructions"],
            "tools": [item["name"] for item in kwargs["tools"]],
        })
        emit = kwargs["on_event"]
        index = len(main_calls)
        session_id = kwargs["external_session_id"] or "delegate-session"
        turn_id = f"delegate-turn-{index}"
        emit({
            "type": "thread_ready",
            "external_session_id": session_id,
            "external_turn_id": "",
        })
        emit({
            "type": "turn_started",
            "external_session_id": session_id,
            "external_turn_id": turn_id,
        })
        if index == 1:
            arguments = {
                "title": "拆解实施步骤",
                "instruction": "只读查看现状，并根据父需求给出两步实施计划。",
            }
            emit({
                "type": "tool_call",
                "tool": "delegate_task",
                "arguments": arguments,
                "call_id": "call-delegate-1",
                "external_session_id": session_id,
                "external_turn_id": turn_id,
            })
            result = kwargs["on_tool"](
                "delegate_task", arguments, "call-delegate-1", turn_id,
            )
            emit({
                "type": "tool_result",
                "tool": "delegate_task",
                "arguments": arguments,
                "call_id": "call-delegate-1",
                "result": result,
                "success": result.get("ok"),
                "external_session_id": session_id,
                "external_turn_id": turn_id,
            })
            reply = "先给出初步计划，等待子 Agent。"
        else:
            assert "执行器已返回" in kwargs["user_input"]
            assert "只列 FlowPilot 已观察到的执行事实" in kwargs["user_input"]
            assert "子 Agent 结论：方案拆成两步，先补测试。" in kwargs["user_input"]
            reply = "最终答复：已整合子 Agent 的结论。"
        emit({
            "type": "agent_message",
            "text": reply,
            "item_id": f"delegate-agent-{index}",
            "external_session_id": session_id,
            "external_turn_id": turn_id,
        })
        return {
            "harness_type": "codex_app_server",
            "external_session_id": session_id,
            "external_turn_id": turn_id,
            "reply": reply,
        }

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    sent = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "请推进这个需求。每个子 Agent 最多调用 3 次工具，不运行命令。"},
    )
    assert sent.status_code == 202, sent.text
    assert "route" not in sent.json()
    detail = wait_for_main_agent(client, agent["id"], replies=2)
    assistant = [
        item for item in detail["messages"] if item["role"] == "assistant"
    ][-1]
    assert assistant["content"] == "最终答复：已整合子 Agent 的结论。"
    task = detail["context_packet"]["tasks"][0]
    path = f"{WORKBENCH}/main-agents/{agent['id']}/tasks/{task['id']}"
    timeline = client.get(f"{WORKBENCH}/main-agents/{agent['id']}/timeline").json()
    result_events = [
        event for event in timeline.get("events", [])
        if event.get("task_id") == task["id"]
        and event.get("actor") == "sub_agent"
        and event.get("kind") == "text"
    ]
    assert any(
        "方案拆成两步" in str(event.get("detail") or "")
        for event in result_events
    )
    assert timeline["task_states"][task["id"]]["status"] == "done"
    assert timeline["task_states"][task["id"]]["status_label"] == "执行器已返回"
    assert timeline["task_states"][task["id"]]["title"] == "拆解实施步骤"
    assert timeline["task_states"][task["id"]]["task_type"] == "requirement_planning"
    assert timeline["task_states"][task["id"]]["task_title"] == "需求规划与拆解"
    assert task["scope"] == ""
    assert task["status_label"] == "执行器已返回"
    facts = task["execution_facts"]
    assert facts["workspace_changed"] is False
    assert facts["workspace_isolated"] is False
    assert facts["workspace_path"] == str(worktree)
    assert child_calls[0]["cwd"] == str(worktree)
    assert child_calls[0]["mode"] == "readonly"
    assert child_calls[0]["model"] == "reviewer-model"
    with client.app.state.connect() as conn:
        conn.executemany(
            "INSERT INTO wb_main_agent_event(id,agent_id,task_id,kind,created) VALUES(?,?,?,?,?)",
            [(f"step-{i}", agent["id"], task["id"], "progress", task["created"]) for i in range(101)]
            + [("other-step", agent["id"], "other", "progress", task["created"])],
        )
        conn.commit()
    first = client.get(path).json()
    assert first["more"] and len(first["events"]) == 100
    page = client.get(path, params={"after_rowid": first["events"][-1]["rowid"]}).json()
    assert page["events"][-1]["id"] == "step-100"
    assert all(e["task_id"] == task["id"] for e in first["events"] + page["events"])
    assert any(
        e.get("actor") == "sub_agent" and e.get("kind") == "text"
        for e in first["events"] + page["events"]
    )
    assert page["task"]["result"] == task["result"]
    assert client.get(path.replace(agent["id"], "wrong-agent")).status_code == 404
    assert task["title"] == "拆解实施步骤"
    assert task["task_type"] == "requirement_planning"
    assert task["task_title"] == "需求规划与拆解"
    assert task["status"] == "done"
    assert task["executor_id"] == "child-cli"
    assert task["executor_kind"] == "cli"
    assert task["model"] == "reviewer-model"
    assert "方案拆成两步" in task["result"]
    notices = [
        item for item in detail["messages"]
        if item["metadata"].get("event") == "subtask_result"
        and item["metadata"].get("task_id") == task["id"]
    ]
    assert len(notices) == 1
    assert len(child_calls) == 1
    assert child_calls[0]["executor"] == "child-cli"
    assert child_calls[0]["mode"] == "readonly"
    assert child_calls[0]["model"] == "reviewer-model"
    assert child_calls[0]["cwd"] == str(worktree)
    assert "最多调用 3 次工具" in child_calls[0]["prompt"]
    assert "禁止运行命令" in child_calls[0]["prompt"]
    assert "主动调用 delegate_task" not in child_calls[0]["prompt"]
    assert "自动派发方式" in main_calls[0]["developer_instructions"]
    assert "任务路由只给主 Agent 提供可选的执行器选择提示" in main_calls[0]["developer_instructions"]
    assert "子任务拆分与整合约束" in main_calls[0]["developer_instructions"]
    assert "可独立交付的功能切片" in main_calls[0]["developer_instructions"]
    assert "写子任务独占该工作区" in main_calls[0]["developer_instructions"]
    assert {"delegate_task", "wait_tasks", "list_tasks", "update_context_notes"}.issubset(
        set(main_calls[0]["tools"])
    )


def test_running_subtask_streams_tool_progress_before_completion(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}").json()
    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False, refresh_models=False: codex_cli_agents(),
    )
    saved = client.put(
        f"{WORKBENCH}/main-agent-rules/cli/codex",
        json={
            "enabled": True,
            "source": "OpenAI",
            "billing": "membership",
            "intelligence": 8,
            "responsibilities": ["代码调研"],
            "main_mode": "code",
        },
    )
    assert saved.status_code == 200, saved.text
    route = client.put(
        f"{WORKBENCH}/main-agent-routes/code_research",
        json={
            "permission": "readonly",
            "preferred": {"kind": "cli", "executor_id": "codex"},
            "fallbacks": [],
            "hard_conditions": {
                "worktree_access": False,
                "source_differs": False,
                "min_aesthetic": None,
            },
            "expected_output": "执行过程",
        },
    )
    assert route.status_code == 200, route.text
    with client.app.state.connect() as conn:
        parent = main_agents._public_agent(conn.execute(
            "SELECT * FROM wb_main_agent WHERE id=?",
            (agent["id"],),
        ).fetchone())
        created = main_agents._create_subtask(conn, parent, "", {
            "title": "实时执行过程",
            "task_type": "code_research",
            "instruction": "检查代码并返回结论。",
            "scope": "只读",
        })
        conn.commit()
    assert created["ok"] is True, created
    task_id = created["task_id"]
    started = threading.Event()
    release = threading.Event()

    def execute_child(executor, prompt, cwd, timeout=300, conn=None, *, on_output=None, **kwargs):
        assert executor == "codex"
        assert on_output is not None
        on_output("stdout", json.dumps({
            "type": "thread.started",
            "thread_id": "live-thread",
        }))
        on_output("stdout", json.dumps({
            "type": "item.started",
            "item": {
                "id": "cmd-live",
                "type": "command_execution",
                "command": "Get-ChildItem",
                "status": "in_progress",
            },
        }))
        on_output("stdout", json.dumps({
            "type": "item.completed",
            "item": {
                "id": "cmd-live",
                "type": "command_execution",
                "command": "Get-ChildItem",
                "status": "completed",
                "exit_code": 0,
                "aggregated_output": "file-a.txt\nfile-b.txt",
            },
        }))
        started.set()
        assert release.wait(timeout=10)
        return {
            "ok": True,
            "exit_code": 0,
            "stdout": "完成",
            "raw_stdout": "",
            "structured": False,
            "structured_events": [],
        }

    monkeypatch.setattr(cli_agents, "execute_cli_agent", execute_child)
    worker = threading.Thread(
        target=main_agents._run_subtask,
        args=(client.app.state.connect, agent["id"], task_id),
        daemon=True,
    )
    worker.start()
    try:
        assert started.wait(timeout=10)
        path = f"{WORKBENCH}/main-agents/{agent['id']}/tasks/{task_id}"
        progress = client.get(path).json()
        assert progress["task"]["status"] == "running"
        events = progress["events"]
        assert any(
            event["kind"] == "command" and event["data"].get("phase") == "started"
            for event in events
        )
        completed = next(
            event for event in events
            if event["kind"] == "command" and event["data"].get("phase") == "completed"
        )
        assert "file-a.txt" in str(completed["data"].get("output") or "")
        cursor = events[-1]["rowid"]
        assert client.get(path, params={"after_rowid": cursor}).json()["events"] == []
        release.set()
        worker.join(timeout=10)
        final = client.get(path).json()
        assert final["task"]["status"] == "done"
        assert any(
            event["kind"] == "text" and "完成" in str(event.get("detail") or "")
            for event in final["events"]
        )
        assert final["events"][-1]["kind"] == "progress"
        assert final["events"][-1]["data"].get("status") == "done"
    finally:
        release.set()
        worker.join(timeout=10)


def test_main_prompts_leave_dispatch_and_report_format_to_agent(monkeypatch):
    from contextlib import nullcontext

    calls = []

    def run(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(ok=True, text="完成", metadata={}, file_changes=[], commands=[])

    monkeypatch.setattr(main_agents, "_tool_calling_enabled", lambda *args: True)
    monkeypatch.setattr(main_agents, "_context_text", lambda *args, **kwargs: "固定上下文")
    monkeypatch.setattr(main_agents.harness, "WorkspaceSandbox", lambda **kwargs: None)
    monkeypatch.setattr(main_agents.harness, "run_api_harness", run)
    agent = {"id": "main", "worktree_path": "."}
    for prompt in (
        "请只读检查前端草稿、后端队列以及接口风险。",
        "请审查工作台、Git 树和冲突处理。不要派发子任务。",
        "并行调研前端和后端，请详细回答并跑全套测试。",
        "帮我检查草稿恢复逻辑。",
        "请用一句话解释 Git 暂存区。",
    ):
        dialogue = [{"role": "user", "content": prompt}]
        cli = main_agents._cli_prompt(agent, None, dialogue, delegation_enabled=True)
        assert cli.endswith("用户：\n" + prompt)
        main_agents._run_api_main_loop(nullcontext, agent, None, "", dialogue, "turn")
        assert calls[-1]["messages"][1:] == dialogue
        assert "delegate_task" in {t["function"]["name"] for t in calls[-1]["extra_tools"]}
    assert all(call["messages"][0] == calls[0]["messages"][0] for call in calls)
    assert "600 字" not in calls[0]["messages"][0]["content"]


@pytest.mark.parametrize("hint, instruction, expected", [
    ("", "检查日志", ("readonly", "code_research")),
    ("", "只读检查界面修改", ("readonly", "code_research")),
    ("", "修改界面", ("code", "frontend_visual")),
    ("", "修复服务", ("code", "implementation_general")),
    ("independent_review", "核对新增功能", ("readonly", "independent_review")),
    ("testing_acceptance", "补充测试", ("code", "testing_acceptance")),
    ("testing_acceptance", "运行测试", ("readonly", "testing_acceptance")),
    ("unknown", "审查", ("readonly", "code_research")),
])
def test_subtask_routing_preserves_permission_and_optional_hint(hint, instruction, expected):
    permission, task_type, note = main_agents._subtask_permission_and_type(hint, "", instruction)
    assert (permission, task_type) == expected
    assert bool(note) == (hint == "unknown")


def test_research_reuses_only_identical_dispatch_in_current_turn(tmp_path, monkeypatch):
    from unittest.mock import Mock

    client, _ = service(tmp_path)
    connect = client.app.state.connect
    create = Mock(side_effect=[{"ok": False}, {"ok": True, "task_id": "a"},
                               {"ok": True, "task_id": "b"}])
    monkeypatch.setattr(main_agents, "_create_subtask", create)
    worker = Mock()
    monkeypatch.setattr(main_agents.threading, "Thread", worker)
    state = {"task_ids": []}

    def dispatch(title, scope):
        args = {"title": title, "scope": scope, "task_type": "code_research", "instruction": "核对入口"}
        return main_agents._execute_tool(connect, {"id": "main"}, "turn",
                                         "delegate_task", json.dumps(args), state)

    try:
        assert not dispatch("前端", "frontend")["ok"]
        assert dispatch("前端", "frontend")["task_id"] == "a"
        duplicate = dispatch("重新调研前端", "frontend ")
        assert duplicate["reused"] and duplicate["task_id"] == "a"
        assert dispatch("后端", "backend")["task_id"] == "b"
        assert state["task_ids"] == ["a", "b"]
        assert worker.return_value.start.call_count == 2
    finally:
        main_agents._release_active_subtask("a")
        main_agents._release_active_subtask("b")


def test_wait_tasks_returns_facts_without_auto_summary(monkeypatch):
    state = {"task_ids": ["a", "b"]}
    rows = [
        {"id": "a", "title": "前端", "task_type": "code_research", "status": "done", "result": "app.jsx:79"},
        {"id": "b", "title": "后端", "task_type": "code_research", "status": "running"},
    ]
    monkeypatch.setattr(main_agents, "_wait_for_task_rows",
                        lambda conn, agent, ids, *args, **kwargs: [r for r in rows if r["id"] in ids])

    def wait(*ids):
        return main_agents._execute_tool(None, {"id": "main"}, "turn", "wait_tasks",
                                         json.dumps({"task_ids": ids}), state)

    first = wait("a")
    assert first["pending"] == []
    assert "不代表目标已验证通过" in first["next"]
    assert "600 字" not in first["next"]
    pending = wait(None, None)
    assert [task["task_id"] for task in pending["tasks"]] == ["a", "b"]
    assert pending["pending"] == ["b"] and "next" not in pending
    rows[1].update(status="failed", error="读取超时")
    result = wait("a", "b")
    assert "不代表目标已验证通过" in result["next"]
    assert "600 字" not in result["next"]
    assert result["tasks"][0]["result"] == "app.jsx:79"
    assert result["tasks"][0]["task_type"] == "code_research"
    assert result["tasks"][0]["task_title"] == "代码调研"
    assert result["tasks"][1]["task_title"] == "代码调研"
    assert result["tasks"][1]["error"] == "读取超时"
    rows[1].update(task_type="implementation_general")
    updated = wait("a", "b")
    assert "不代表目标已验证通过" in updated["next"]
    assert updated["tasks"][1]["task_title"] == "后端 / 通用实现"


def test_code_subtask_without_explicit_scope_is_accepted(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}").json()
    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False, refresh_models=False: codex_cli_agents(),
    )
    saved = client.put(
        f"{WORKBENCH}/main-agent-rules/cli/codex",
        json={
            "enabled": True,
            "source": "OpenAI",
            "billing": "membership",
            "main_mode": "code",
        },
    )
    assert saved.status_code == 200, saved.text
    with client.app.state.connect() as conn:
        result = main_agents._create_subtask(
            conn,
            dict(agent),
            "message-1",
            {
                "title": "实现一个功能",
                "instruction": "在该功能涉及的文件中完成实现并补充测试。",
            },
        )
    assert result["ok"] is True, result
    assert result["status"] == "queued"
    assert result["permission"] == "code"
    assert result["task_type"] == "implementation_general"
    assert "先结束当前回合" in result["next"]


def test_dsh_subtask_runs_with_readonly_and_write_permissions(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(
        f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}",
    ).json()
    calls = []

    def run_cli(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            ok=True, text="dsh 子任务完成", exit_code=0,
            commands=[], file_changes=[], error="", metadata={},
        )

    monkeypatch.setattr(main_agents.harness, "run_cli_harness", run_cli)
    for permission in ("readonly", "code"):
        with client.app.state.connect() as conn:
            task_id = str(uuid4())
            stamp = main_agents.now()
            conn.execute(
                """INSERT INTO wb_main_agent_task(
                    id,agent_id,title,task_type,instruction,scope,expected_output,
                    permission,executor_kind,executor_id,executor_name,model,
                    reasoning_effort,status,created,updated
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'queued',?,?)""",
                (
                    task_id, agent["id"], "dsh 子任务", "implementation_general",
                    "执行子任务", "backend/dsh-subtask", "代码与测试结果",
                    permission, "cli", "dsh", "DeepSeek Harness · dsh",
                    "deepseek-v4-pro", "high", stamp, stamp,
                ),
            )
            conn.commit()
        main_agents._run_subtask(
            client.app.state.connect, agent["id"], task_id,
        )
        with client.app.state.connect() as conn:
            row = conn.execute(
                "SELECT status,result FROM wb_main_agent_task WHERE id=?",
                (task_id,),
            ).fetchone()
            assert row["status"] == "done"
            assert row["result"] == "dsh 子任务完成"

    assert [
        (call["executor_id"], call["mode"], call["model"], call["reasoning_effort"])
        for call in calls
    ] == [
        ("dsh", "readonly", "deepseek-v4-pro", "high"),
        ("dsh", "code", "deepseek-v4-pro", "high"),
    ]


def test_dsh_custom_model_flows_from_main_catalog_to_subtask(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    definition = next(item for item in cli_agents.BUILTIN_AGENTS if item["id"] == "dsh")
    custom_agents = [{
        "id": "dsh",
        "name": definition["name"],
        "category": "cli",
        "binary": "dsh",
        "installed": True,
        "args_template": definition["exec_args"],
        "readonly_args": definition["readonly_args"],
        "models": ["model-b", "model-a", "deepseek-flash", "deepseek-v4-pro"],
        "default_model": "model-b",
        "reasoning_efforts": definition["reasoning_efforts"],
        "supports_reasoning_effort": True,
        "reasoning_mode": definition["reasoning_mode"],
        "supports_third_party_api": True,
        "api_env_map": definition["api_env_map"],
        "description": definition["description"],
        "profile": {"enabled": True, "preferred_roles": ["coding"]},
    }]
    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False, refresh_models=False: custom_agents,
    )

    rule = client.put(
        f"{WORKBENCH}/main-agent-rules/cli/dsh",
        json={"enabled": True, "source": "DeepSeek", "main_mode": "code"},
    )
    assert rule.status_code == 200, rule.text
    dsh_rule = next(
        item for item in client.get(f"{WORKBENCH}/main-agent-rules").json()["cli"]
        if item["id"] == "dsh"
    )
    assert dsh_rule["effective_model"] == "model-b"
    assert "model-a" in dsh_rule["route_models"]

    saved = client.put(
        f"{WORKBENCH}/main-agent-routes/code_research",
        json={
            "permission": "readonly",
            "preferred": {"kind": "cli", "executor_id": "dsh", "model": ""},
            "fallbacks": [],
            "hard_conditions": {"worktree_access": True},
            "expected_output": "调研结论",
        },
    )
    assert saved.status_code == 200, saved.text

    with client.app.state.connect() as conn:
        created = main_agents._create_subtask(
            conn,
            {
                "id": "parent-agent",
                "executor_id": "dsh",
                "execution_mode": "code",
            },
            "turn-1",
            {
                "title": "DSH 自定义模型子任务",
                "task_type": "code_research",
                "instruction": "检查实现并返回结论。",
                "scope": "只读",
            },
        )
        assert created["ok"] is True, created
        task = conn.execute(
            "SELECT model FROM wb_main_agent_task WHERE id=?",
            (created["task_id"],),
        ).fetchone()
        assert task["model"] == "model-b"


def test_dsh_main_agent_resumes_external_session_without_duplicate_transcript(tmp_path, monkeypatch):
    definition = next(item for item in cli_agents.BUILTIN_AGENTS if item["id"] == "dsh")
    dsh_agents = [{
        "id": "dsh",
        "name": definition["name"],
        "category": "cli",
        "binary": "dsh",
        "installed": True,
        "args_template": definition["exec_args"],
        "readonly_args": definition["readonly_args"],
        "models": ["model-b", "deepseek-flash"],
        "default_model": "model-b",
        "reasoning_efforts": definition["reasoning_efforts"],
        "supports_reasoning_effort": True,
        "reasoning_mode": definition["reasoning_mode"],
        "supports_third_party_api": True,
        "api_env_map": definition["api_env_map"],
        "description": definition["description"],
        "profile": {"enabled": True, "preferred_roles": ["coding"]},
    }]
    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False, refresh_models=False: dsh_agents,
    )
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(
        f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}",
    ).json()
    session = f"{WORKBENCH}/main-agents/{agent['id']}"
    rule = client.put(
        f"{WORKBENCH}/main-agent-rules/cli/dsh",
        json={"enabled": True, "source": "DeepSeek", "main_mode": "code"},
    )
    assert rule.status_code == 200, rule.text
    selected = client.put(
        f"{session}/executor",
        json={"kind": "cli", "executor_id": "dsh"},
    )
    assert selected.status_code == 200, selected.text

    calls = []

    def run_cli(**kwargs):
        calls.append(kwargs)
        session_id = kwargs.get("resume_session_id") or "dsh-session-1"
        return SimpleNamespace(
            ok=True,
            text=f"回复{len(calls)}",
            error="",
            exit_code=0,
            commands=[],
            file_changes=[],
            metadata={"external_session_id": session_id},
        )

    monkeypatch.setattr(main_agents.harness, "run_cli_harness", run_cli)
    first = client.post(f"{session}/messages", json={"content": "第一轮问题"})
    assert first.status_code == 202, first.text
    wait_for_main_agent(client, agent["id"])
    for _ in range(60):
        with client.app.state.connect() as conn:
            queue = conn.execute(
                "SELECT status FROM wb_queue WHERE kind='main_agent' AND item_id=? "
                "ORDER BY created DESC LIMIT 1",
                (agent["id"],),
            ).fetchone()
        if not queue or queue["status"] in main_agents._TERMINAL_QUEUE_STATES:
            break
        sleep(0.05)
    second = client.post(f"{session}/messages", json={"content": "第二轮问题"})
    assert second.status_code == 202, second.text
    detail = wait_for_main_agent(client, agent["id"], replies=2)

    assert calls[0]["resume_session_id"] == ""
    assert calls[1]["resume_session_id"] == "dsh-session-1"
    assert "第二轮问题" in calls[1]["prompt"]
    assert "回复1" not in calls[1]["prompt"]
    assert detail["external_session_id"] == "dsh-session-1"


def test_main_agent_context_notes_are_injected_into_later_turns(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}").json()
    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False, refresh_models=False: codex_cli_agents(),
    )
    saved = client.put(
        f"{WORKBENCH}/main-agent-rules/cli/codex",
        json={
            "enabled": True,
            "source": "OpenAI",
            "billing": "membership",
            "main_mode": "code",
        },
    )
    assert saved.status_code == 200, saved.text
    selected = client.put(
        f"{WORKBENCH}/main-agents/{agent['id']}/executor",
        json={"kind": "cli", "executor_id": "codex", "model": ""},
    )
    assert selected.status_code == 200, selected.text
    systems = []

    def run_turn(**kwargs):
        systems.append(kwargs["developer_instructions"])
        count = len(systems)
        emit = kwargs["on_event"]
        session_id = kwargs["external_session_id"] or "notes-session"
        turn_id = f"notes-turn-{count}"
        emit({
            "type": "thread_ready",
            "external_session_id": session_id,
            "external_turn_id": "",
        })
        emit({
            "type": "turn_started",
            "external_session_id": session_id,
            "external_turn_id": turn_id,
        })
        if count == 1:
            arguments = {"notes": "已确认采用方案A；下一步先补测试。"}
            kwargs["on_tool"](
                "update_context_notes",
                arguments,
                "call-notes-1",
                turn_id,
            )
            reply = "已记录关键决策。"
        else:
            reply = "继续按方案A推进。"
        emit({
            "type": "agent_message",
            "text": reply,
            "item_id": f"notes-agent-{count}",
            "external_session_id": session_id,
            "external_turn_id": turn_id,
        })
        return {
            "harness_type": "codex_app_server",
            "external_session_id": session_id,
            "external_turn_id": turn_id,
            "reply": reply,
        }

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    first = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "我们决定采用方案A。"},
    )
    assert first.status_code == 202, first.text
    detail = wait_for_main_agent(client, agent["id"])
    assert detail["context_notes"] == "已确认采用方案A；下一步先补测试。"
    assert detail["messages"][-1]["content"] == "已记录关键决策。"
    second = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "继续。"},
    )
    assert second.status_code == 202, second.text
    detail = wait_for_main_agent(client, agent["id"], replies=2)
    assert detail["messages"][-1]["content"] == "继续按方案A推进。"
    assert "已确认采用方案A；下一步先补测试。" in systems[-1]
    assert "主 Agent 工作记忆" in systems[-1]


def test_rulebook_is_opt_in_and_blocks_removing_a_selected_executor(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}").json()
    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False: codex_cli_agents(),
    )
    payload = {
        "enabled": True,
        "billing": "membership",
        "strengths": "代码实现",
        "limitations": "",
        "aesthetic": None,
        "cost": 6,
        "intelligence": 8,
        "responsibilities": ["实现"],
        "main_mode": "code",
    }

    missing = client.put(
        f"{WORKBENCH}/main-agents/{agent['id']}/executor",
        json={"kind": "cli", "executor_id": "codex", "model": ""},
    )
    assert missing.status_code == 409
    assert "尚未加入" in missing.json()["detail"]

    added = client.put(f"{WORKBENCH}/main-agent-rules/cli/codex", json=payload)
    assert added.status_code == 200, added.text
    listed = client.get(f"{WORKBENCH}/main-agents/executors").json()
    assert listed["api"] == []
    assert [item["id"] for item in listed["cli"]] == ["codex"]

    selected = client.put(
        f"{WORKBENCH}/main-agents/{agent['id']}/executor",
        json={"kind": "cli", "executor_id": "codex", "model": ""},
    )
    assert selected.status_code == 200, selected.text

    blocked = client.delete(f"{WORKBENCH}/main-agent-rules/cli/codex")
    assert blocked.status_code == 409
    assert "仍被主 Agent 会话选用" in blocked.json()["detail"]


def test_cli_model_refresh_replaces_cached_candidates(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    calls = []

    def list_agents(conn=None, probe_versions=False, refresh_models=False):
        calls.append(refresh_models)
        agent = codex_cli_agents()[0]
        agent["models"] = (
            ["live-first", "live-second"]
            if refresh_models
            else ["removed-provider/stale-model"]
        )
        return [agent]

    monkeypatch.setattr(cli_agents, "list_agents", list_agents)
    saved = client.put(
        f"{WORKBENCH}/main-agent-rules/cli/codex",
        json={
            "enabled": True,
            "source": "OpenAI",
            "billing": "membership",
            "main_mode": "code",
            "model": "",
        },
    )
    assert saved.status_code == 200, saved.text
    initial = client.get(f"{WORKBENCH}/main-agent-rules").json()
    initial_codex = next(item for item in initial["cli"] if item["id"] == "codex")
    assert initial_codex["recommended_models"] == ["removed-provider/stale-model"]
    assert "removed-provider/stale-model" in initial_codex["models"]

    refreshed = client.post(f"{WORKBENCH}/main-agent-rules/cli/refresh-models")
    assert refreshed.status_code == 200, refreshed.text
    assert calls[-1] is True
    data = refreshed.json()
    codex = next(item for item in data["cli"] if item["id"] == "codex")
    assert codex["recommended_models"] == ["live-first", "live-second"]
    assert codex["models"] == ["live-first", "live-second"]
    assert codex["effective_model"] == "live-first"
    assert "removed-provider/stale-model" not in codex["models"]
    candidate = next(item for item in data["candidates"]["cli"] if item["id"] == "codex")
    assert candidate["models"] == ["live-first", "live-second"]
    assert data["api"] == []


def test_delegation_rules_are_stored_as_modules(tmp_path):
    client, _ = service(tmp_path)
    saved = client.put(
        f"{WORKBENCH}/main-agent-rules/settings",
        json={"modules": [
            {"id": "workspace_scope", "enabled": True},
            {"id": "cross_review", "enabled": False},
            {"id": "visual_threshold", "enabled": True, "min_score": 9},
            {"id": "cost_difficulty", "enabled": False},
            {"id": "failure_retry", "enabled": True},
        ]},
    )
    assert saved.status_code == 200, saved.text
    settings = saved.json()
    modules = {item["id"]: item for item in settings["modules"]}
    assert modules["cross_review"]["enabled"] is False
    assert modules["visual_threshold"]["min_score"] == 9
    assert "审美评分不低于 9" in settings["delegation_rules"]
    assert "几个审查报告冲突时" not in settings["delegation_rules"]
    assert "不重复调用同一失败命令" in settings["delegation_rules"]

    reloaded = client.get(f"{WORKBENCH}/main-agent-rules").json()["settings"]
    assert reloaded["modules"] == settings["modules"]


def test_unfinished_subtask_capacity_setting_is_ignored(tmp_path):
    client, _ = service(tmp_path)
    settings = client.get(f"{WORKBENCH}/main-agent-rules").json()["settings"]
    assert "max_unfinished_tasks" not in settings
    assert "max_concurrent_subtasks" not in settings
    legacy = client.put(
        f"{WORKBENCH}/main-agent-rules/settings",
        json={
            "modules": [{"id": "workspace_scope", "enabled": True}],
            "max_unfinished_tasks": 24,
            "max_concurrent_subtasks": 6,
        },
    )
    assert legacy.status_code == 200, legacy.text
    assert "max_unfinished_tasks" not in legacy.json()
    assert "max_concurrent_subtasks" not in legacy.json()


def test_task_routes_filter_hard_conditions_and_keep_fallback_order(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    profile_id = configure_api_executor(client, monkeypatch)

    def fake_cli(executor_id, name, model_override=""):
        return {
            "id": executor_id,
            "name": name,
            "binary": executor_id,
            "installed": True,
            "custom": True,
            "version": "1.0",
            "description": f"{name} test harness",
            "args_template": ["--write", "{prompt}"],
            "readonly_args": ["--readonly", "{prompt}"],
            "models": [model_override] if model_override else [],
            "profile": {
                "enabled": True,
                "preferred_roles": ["coding"],
                "strengths": {"coding": 8},
                "model_override": model_override,
            },
        }

    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False, refresh_models=False: [
            fake_cli("fake-anthropic", "Anthropic Harness", "claude-default"),
            fake_cli("fake-openai", "OpenAI Harness", "gpt-5.2"),
            fake_cli("fake-readonly", "Readonly Harness"),
        ],
    )
    settings = [
        (
            "fake-anthropic",
            {"source": "Anthropic", "aesthetic": 8, "cost": 6, "intelligence": 8,
             "main_mode": "code", "model": ""},
        ),
        (
            "fake-openai",
            {"source": "OpenAI", "aesthetic": 5, "cost": 2, "intelligence": 9,
             "main_mode": "code", "model": "gpt-5.2"},
        ),
        (
            "fake-readonly",
            {"source": "ReadonlyLab", "aesthetic": 8, "cost": 2, "intelligence": 9,
             "main_mode": "readonly"},
        ),
    ]
    for executor_id, values in settings:
        response = client.put(
            f"{WORKBENCH}/main-agent-rules/cli/{executor_id}",
            json={
                "enabled": True,
                "billing": "membership",
                "strengths": "测试能力",
                "limitations": "",
                "responsibilities": [],
                **values,
            },
        )
        assert response.status_code == 200, response.text

    routebook = client.get(f"{WORKBENCH}/main-agent-rules").json()
    assert len(routebook["routes"]) == 6
    assert {item["task_type"] for item in routebook["routes"]} == main_agents.TASK_ROUTE_TYPES
    assert routebook["api"] == []
    cli_items = {item["id"]: item for item in routebook["cli"]}
    assert cli_items["fake-anthropic"]["effective_model"] == "claude-default"
    assert cli_items["fake-openai"]["selected_model"] == "gpt-5.2"
    assert cli_items["fake-openai"]["effective_model"] == "gpt-5.2"
    api_rule = client.put(
        f"{WORKBENCH}/main-agent-rules/api/{profile_id}",
        json={
            "enabled": True,
            "source": "DeepSeek",
            "billing": "api",
            "main_mode": "readonly",
        },
    )
    assert api_rule.status_code == 422
    api_route = client.put(
        f"{WORKBENCH}/main-agent-routes/implementation_general",
        json={
            "permission": "code",
            "preferred": {"kind": "api", "executor_id": profile_id},
            "fallbacks": [],
            "hard_conditions": {
                "worktree_access": True,
                "source_differs": False,
                "min_aesthetic": None,
            },
            "expected_output": "代码与测试结果",
        },
    )
    assert api_route.status_code == 422
    readonly_route = client.put(
        f"{WORKBENCH}/main-agent-routes/implementation_general",
        json={
            "permission": "code",
            "preferred": {"kind": "cli", "executor_id": "fake-readonly"},
            "fallbacks": [],
            "hard_conditions": {
                "worktree_access": True,
                "source_differs": False,
                "min_aesthetic": None,
            },
            "expected_output": "代码与测试结果",
        },
    )
    assert readonly_route.status_code == 200, readonly_route.text
    with client.app.state.connect() as conn:
        readonly_unavailable = main_agents._resolve_task_route(
            main_agents.executor_catalog(conn, added_only=True),
            main_agents._task_route_map(conn),
            "implementation_general",
            current_executor={"executor_kind": "cli", "executor_id": "fake-openai"},
        )
    assert readonly_unavailable["selected"] is None
    assert any(
        "不满足权限" in item["reason"]
        for item in readonly_unavailable["skipped"]
    )

    frontend_route = client.put(
        f"{WORKBENCH}/main-agent-routes/frontend_visual",
        json={
            "permission": "code",
            "preferred": {"kind": "cli", "executor_id": "fake-openai"},
            "fallbacks": [{"kind": "cli", "executor_id": "fake-anthropic"}],
            "hard_conditions": {
                "worktree_access": True,
                "source_differs": False,
                "min_aesthetic": 7,
            },
            "expected_output": "页面与验证结果",
        },
    )
    assert frontend_route.status_code == 200, frontend_route.text
    review_route = client.put(
        f"{WORKBENCH}/main-agent-routes/independent_review",
        json={
            "permission": "readonly",
            "preferred": {"kind": "cli", "executor_id": "fake-openai"},
            "fallbacks": [{"kind": "cli", "executor_id": "fake-anthropic"}],
            "hard_conditions": {
                "worktree_access": False,
                "source_differs": True,
                "min_aesthetic": None,
            },
            "expected_output": "问题清单",
        },
    )
    assert review_route.status_code == 200, review_route.text
    routes_with_models = {
        item["task_type"]: item
        for item in client.get(f"{WORKBENCH}/main-agent-rules").json()["routes"]
    }
    frontend_route_detail = routes_with_models["frontend_visual"]
    assert frontend_route_detail["preferred_detail"]["effective_model"] == "gpt-5.2"
    assert frontend_route_detail["fallback_details"][0]["effective_model"] == "claude-default"

    with client.app.state.connect() as conn:
        catalog = main_agents.executor_catalog(conn, added_only=True)
        routes = main_agents._task_route_map(conn)
        current = {"executor_kind": "cli", "executor_id": "fake-openai"}
        frontend = main_agents._resolve_task_route(
            catalog, routes, "frontend_visual", current_executor=current,
        )
        review = main_agents._resolve_task_route(
            catalog, routes, "independent_review", current_executor=current,
        )
        explicit = main_agents._resolve_task_route(
            catalog,
            routes,
            "frontend_visual",
            override={"kind": "cli", "executor_id": "fake-anthropic"},
            current_executor=current,
        )
        global_limited = main_agents._resolve_task_route(
            catalog,
            routes,
            "frontend_visual",
            current_executor=current,
            global_modules=[{
                "id": "visual_threshold",
                "enabled": True,
                "min_score": 9,
            }],
        )

    assert frontend["selected"]["id"] == "fake-anthropic"
    assert frontend["selected"]["selected_model"] == "claude-default"
    assert frontend["selected"]["effective_model"] == "claude-default"
    assert frontend["selection_source"] == "fallback"
    assert any("审美评分未达到 7" in item["reason"] for item in frontend["skipped"])
    assert review["selected"]["id"] == "fake-anthropic"
    assert review["selection_source"] == "fallback"
    assert any("来源与当前实现者相同" in item["reason"] for item in review["skipped"])
    assert explicit["selected"]["id"] == "fake-anthropic"
    assert explicit["selected"]["effective_model"] == "claude-default"
    assert explicit["selection_source"] == "explicit"
    assert global_limited["selected"] is None

    no_silent_switch = client.put(
        f"{WORKBENCH}/main-agent-routes/frontend_visual",
        json={
            "permission": "code",
            "preferred": {"kind": "cli", "executor_id": "fake-openai"},
            "fallbacks": [],
            "hard_conditions": {
                "worktree_access": True,
                "source_differs": False,
                "min_aesthetic": 7,
            },
            "expected_output": "页面与验证结果",
        },
    )
    assert no_silent_switch.status_code == 200, no_silent_switch.text
    with client.app.state.connect() as conn:
        unresolved = main_agents._resolve_task_route(
            main_agents.executor_catalog(conn, added_only=True),
            main_agents._task_route_map(conn),
            "frontend_visual",
            current_executor=current,
        )
    assert unresolved["selected"] is None
    assert "不要擅自改选" in unresolved["reason"]

    blocked = client.delete(f"{WORKBENCH}/main-agent-rules/cli/fake-anthropic")
    assert blocked.status_code == 409
    assert "仍被任务路由引用" in blocked.json()["detail"]

    invalid = client.put(
        f"{WORKBENCH}/main-agent-routes/requirement_planning",
        json={
            "permission": "readonly",
            "preferred": {"kind": "cli", "executor_id": "missing"},
            "fallbacks": [],
            "hard_conditions": {},
            "expected_output": "方案与任务拆分",
        },
    )
    assert invalid.status_code == 422


def test_delivery_and_integration_routes_are_removed(tmp_path):
    client, _ = service(tmp_path)
    root, wt, branch = repo_with_worktree(tmp_path, "feat/removed-delivery")
    rid = insert_claimed_requirement(client, root, wt, branch)
    agent = client.post(f"{WORKBENCH}/main-agents/from-requirement/{rid}").json()
    url = f"{WORKBENCH}/main-agents/{agent['id']}"
    assert client.post(url + "/delivery", json={}).status_code in (404, 405)
    assert client.get(url + "/integration").status_code in (404, 405)
    assert client.post(url + "/integration", json={}).status_code in (404, 405)


def test_sync_claimed_requirements_is_visible_for_existing_cards(tmp_path):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(
        client, root, worktree, branch, title="此前已经领取的需求",
    )
    synced = client.post(f"{WORKBENCH}/main-agents/sync")
    assert synced.status_code == 200, synced.text
    assert synced.json()["errors"] == []
    item = next(item for item in synced.json()["items"] if item["requirement_id"] == requirement_id)
    listed = client.get(f"{WORKBENCH}/main-agents").json()["items"]
    assert any(entry["id"] == item["id"] for entry in listed)


@pytest.mark.parametrize("executor_id", ["fake-harness", "claude", "dsh"])
def test_cli_rule_controls_main_agent_execution_mode(tmp_path, monkeypatch, executor_id):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}").json()

    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False: [{
            "id": executor_id,
            "name": "Fake Harness",
            "binary": executor_id,
            "installed": True,
            "custom": False,
            "version": "1.0",
            "description": "测试用 CLI",
            "args_template": ["--write", "{prompt}"],
            "readonly_args": ["--readonly", "{prompt}"],
            "profile": {
                "enabled": True,
                "preferred_roles": ["review"],
                "strengths": {"review": 5},
                "model_override": "",
            },
        }],
    )
    configured = client.put(
        f"{WORKBENCH}/main-agent-rules/cli/{executor_id}",
        json={
            "enabled": True,
            "billing": "membership",
            "strengths": "独立代码审查",
            "limitations": "不做视觉实现",
            "aesthetic": 4,
            "cost": 3,
            "intelligence": 8,
            "responsibilities": ["审查"],
            "main_mode": "readonly",
        },
    )
    assert configured.status_code == 200, configured.text
    assert configured.json()["invocation"]["readonly"].endswith("--readonly <任务说明>")
    assert configured.json()["invocation"]["write"].endswith("--write <任务说明>")

    selected = client.put(
        f"{WORKBENCH}/main-agents/{agent['id']}/executor",
        json={"kind": "cli", "executor_id": executor_id, "model": ""},
    )
    assert selected.status_code == 200, selected.text
    assert selected.json()["execution_mode"] == "readonly"

    calls = []
    mcp_args = ["--mcp-config", "fake-config.json"]
    monkeypatch.setattr(main_agents.harness, "create_mcp_config", lambda *_: (None, mcp_args))

    def execute(executor, prompt, cwd, timeout=300, conn=None, *, mode="code", **kwargs):
        calls.append({
            "executor": executor,
            "prompt": prompt,
            "cwd": cwd,
            "mode": mode,
            "extra_args": kwargs.get("extra_args"),
        })
        return {"stdout": "审查完成", "stderr": "", "exit_code": 0, "ok": True}

    monkeypatch.setattr(cli_agents, "execute_cli_agent", execute)
    sent = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "审查当前需求涉及的文件。"},
    )
    assert sent.status_code == 202, sent.text
    detail = None
    for _ in range(120):
        detail = client.get(f"{WORKBENCH}/main-agents/{agent['id']}").json()
        if detail["status"] == "waiting" and len(detail["messages"]) >= 2:
            break
        sleep(.05)
    assert detail and detail["messages"][-1]["content"] == "审查完成"
    assert calls[0]["executor"] == executor_id
    assert calls[0]["mode"] == "readonly"
    assert calls[0]["cwd"] == str(worktree)
    assert "独立代码审查" in calls[0]["prompt"]
    assert "不做视觉实现" in calls[0]["prompt"]
    assert "你是本轮主 Agent" in calls[0]["prompt"]
    assert "被开发项目" in calls[0]["prompt"]
    assert "项目自身的实际页面、数据或交互" in calls[0]["prompt"]
    assert "纯问答、调研、审查" in calls[0]["prompt"]
    if executor_id in ("claude", "dsh"):
        assert calls[0]["extra_args"] == mcp_args
        assert "主动调用 delegate_task" in calls[0]["prompt"]
    else:
        assert not calls[0]["extra_args"]
        assert "不能派发子 Agent" in calls[0]["prompt"]
        assert "主动调用 delegate_task" not in calls[0]["prompt"]


def test_main_agent_can_switch_current_session_to_full_access(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}").json()
    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False, refresh_models=False: codex_cli_agents(),
    )
    configured = client.put(
        f"{WORKBENCH}/main-agent-rules/cli/codex",
        json={
            "enabled": True,
            "source": "OpenAI",
            "main_mode": "code",
        },
    )
    assert configured.status_code == 200, configured.text
    selected = client.put(
        f"{WORKBENCH}/main-agents/{agent['id']}/executor",
        json={"kind": "cli", "executor_id": "codex", "model": ""},
    )
    assert selected.status_code == 200, selected.text
    assert selected.json()["execution_modes"] == ["readonly", "code", "full"]

    changed = client.put(
        f"{WORKBENCH}/main-agents/{agent['id']}/permissions",
        json={"execution_mode": "full"},
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["execution_mode"] == "full"
    assert changed.json()["execution_modes"] == ["readonly", "code", "full"]

    modes = []

    def run_turn(**kwargs):
        modes.append(kwargs["mode"])
        return {
            "harness_type": "codex_app_server",
            "external_session_id": kwargs["external_session_id"] or "full-session",
            "external_turn_id": "full-turn",
            "reply": "已按完全访问处理。",
        }

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    sent = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "修改当前分支名。"},
    )
    assert sent.status_code == 202, sent.text
    detail = wait_for_main_agent(client, agent["id"])
    assert modes == ["full"]
    assert detail["execution_mode"] == "full"

    restricted = client.put(
        f"{WORKBENCH}/main-agent-rules/cli/codex",
        json={
            "enabled": True,
            "source": "OpenAI",
            "main_mode": "readonly",
        },
    )
    assert restricted.status_code == 200, restricted.text
    detail = client.get(f"{WORKBENCH}/main-agents/{agent['id']}").json()
    assert detail["execution_modes"] == ["readonly"]
    assert detail["execution_mode"] == "readonly"
    rejected = client.put(
        f"{WORKBENCH}/main-agents/{agent['id']}/permissions",
        json={"execution_mode": "full"},
    )
    assert rejected.status_code == 409
    assert "规则限制为只读" in rejected.json()["detail"]


@pytest.mark.parametrize("target_mode", ["full", "readonly"])
def test_main_agent_permission_switch_resets_codex_session_and_keeps_history(
    tmp_path, monkeypatch, target_mode,
):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}").json()
    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False, refresh_models=False: codex_cli_agents(),
    )
    configured = client.put(
        f"{WORKBENCH}/main-agent-rules/cli/codex",
        json={
            "enabled": True,
            "source": "OpenAI",
            "main_mode": "code",
        },
    )
    assert configured.status_code == 200, configured.text
    selected = client.put(
        f"{WORKBENCH}/main-agents/{agent['id']}/executor",
        json={"kind": "cli", "executor_id": "codex", "model": ""},
    )
    assert selected.status_code == 200, selected.text
    calls = []

    def run_turn(**kwargs):
        calls.append(kwargs)
        index = len(calls)
        return {
            "harness_type": "codex_app_server",
            "external_session_id": kwargs["external_session_id"] or f"thread-{index}",
            "external_turn_id": f"turn-{index}",
            "reply": f"回复{index}",
        }

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    first = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "第一条消息"},
    )
    assert first.status_code == 202, first.text
    detail = wait_for_main_agent(client, agent["id"])
    assert detail["external_session_id"] == "thread-1"

    changed = client.put(
        f"{WORKBENCH}/main-agents/{agent['id']}/permissions",
        json={"execution_mode": target_mode},
    )
    assert changed.status_code == 200, changed.text
    changed_detail = changed.json()
    assert changed_detail["execution_mode"] == target_mode
    assert changed_detail["external_session_id"] == ""
    assert changed_detail["external_turn_id"] == ""
    assert changed_detail["status"] == "waiting"
    assert changed_detail["run_status"] == "idle"

    second = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "第二条消息"},
    )
    assert second.status_code == 202, second.text
    detail = wait_for_main_agent(client, agent["id"], replies=2)
    assert len(calls) == 2
    assert calls[0]["mode"] == "code"
    assert calls[0]["external_session_id"] == ""
    assert calls[1]["mode"] == target_mode
    assert calls[1]["external_session_id"] == ""
    assert "第一条消息" in calls[1]["user_input"]
    assert "回复1" in calls[1]["user_input"]
    assert "第二条消息" in calls[1]["user_input"]
    assert detail["external_session_id"] == "thread-2"


def test_main_agent_rule_mode_change_resets_codex_session_before_send(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}").json()
    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False, refresh_models=False: codex_cli_agents(),
    )
    assert client.put(
        f"{WORKBENCH}/main-agent-rules/cli/codex",
        json={"enabled": True, "source": "OpenAI", "main_mode": "code"},
    ).status_code == 200
    assert client.put(
        f"{WORKBENCH}/main-agents/{agent['id']}/executor",
        json={"kind": "cli", "executor_id": "codex", "model": ""},
    ).status_code == 200
    calls = []

    def run_turn(**kwargs):
        calls.append(kwargs)
        index = len(calls)
        return {
            "harness_type": "codex_app_server",
            "external_session_id": kwargs["external_session_id"] or f"thread-{index}",
            "external_turn_id": f"turn-{index}",
            "reply": f"回复{index}",
        }

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    assert client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "第一条消息"},
    ).status_code == 202
    wait_for_main_agent(client, agent["id"])
    assert client.put(
        f"{WORKBENCH}/main-agent-rules/cli/codex",
        json={"enabled": True, "source": "OpenAI", "main_mode": "readonly"},
    ).status_code == 200
    detail = client.get(f"{WORKBENCH}/main-agents/{agent['id']}").json()
    assert detail["execution_mode"] == "readonly"
    assert detail["external_session_id"] == "thread-1"

    sent = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "规则修改后的消息"},
    )
    assert sent.status_code == 202, sent.text
    detail = wait_for_main_agent(client, agent["id"], replies=2)
    assert calls[1]["mode"] == "readonly"
    assert calls[1]["external_session_id"] == ""
    assert "第一条消息" in calls[1]["user_input"]
    assert "规则修改后的消息" in calls[1]["user_input"]
    assert detail["execution_mode"] == "readonly"
    assert detail["external_session_id"] == "thread-2"


@pytest.mark.parametrize("executor_id", ["codex", "child-cli"])
def test_main_chat_reasoning_effort_applies_to_one_turn(tmp_path, monkeypatch, executor_id):
    agents = codex_cli_agents()
    executor = next(item for item in agents if item["id"] == executor_id)
    executor.update(supports_reasoning_effort=True, reasoning_efforts=["low", "high"])
    monkeypatch.setattr(cli_agents, "list_agents", lambda *args, **kwargs: agents)
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}").json()
    session = f"{WORKBENCH}/main-agents/{agent['id']}"
    for item in agents:
        rule = client.put(
            f"{WORKBENCH}/main-agent-rules/cli/{item['id']}",
            json={"enabled": True, "main_mode": "code", "reasoning_effort": "low"},
        )
        assert rule.status_code == 200, rule.text
    choice = {"kind": "cli", "executor_id": executor_id}
    selected = client.put(f"{session}/executor", json=choice)
    assert selected.json()["reasoning_effort"] == "low"
    changed = client.put(f"{session}/permissions", json={"execution_mode": "readonly"})
    assert changed.json()["execution_mode"] == "readonly"
    other_executor = next(item["id"] for item in agents if item["id"] != executor_id)
    switched = client.put(f"{session}/executor", json={**choice, "executor_id": other_executor})
    assert switched.json()["execution_mode"] == "readonly"
    reselected = client.put(f"{session}/executor", json=choice)
    assert reselected.json()["execution_mode"] == "readonly"

    calls = []

    def codex_turn(**kwargs):
        calls.append((kwargs["mode"], kwargs["reasoning_effort"], kwargs["external_session_id"]))
        return {
            "harness_type": "codex_app_server",
            "external_session_id": "effort-session",
            "external_turn_id": "",
            "reply": "完成",
        }

    def cli_turn(**kwargs):
        calls.append((kwargs["mode"], kwargs["reasoning_effort"], ""))
        return SimpleNamespace(ok=True, text="完成", error="", exit_code=0, commands=[], file_changes=[])

    monkeypatch.setattr(codex_main_agent, "run_turn", codex_turn)
    monkeypatch.setattr(main_agents.harness, "run_cli_harness", cli_turn)
    rejected = client.post(f"{session}/messages", json={"content": "非法强度", "reasoning_effort": "max"})
    assert rejected.status_code == 422
    assert client.get(session).json()["messages"] == []

    sent = client.post(f"{session}/messages", json={"content": "本轮用高强度。", "reasoning_effort": "high"})
    assert sent.status_code == 202, sent.text
    wait_for_main_agent(client, agent["id"])
    sent = client.post(f"{session}/messages", json={"content": "本轮沿用默认。"})
    assert sent.status_code == 202, sent.text
    detail = wait_for_main_agent(client, agent["id"], replies=2)
    assert calls == [
        ("readonly", "high", ""),
        ("readonly", "low", "effort-session" if executor_id == "codex" else ""),
    ]
    assert detail["reasoning_effort"] == "low"
    assert detail["execution_mode"] == "readonly"


def test_cleanup_finished_workspace_removes_local_files_and_keeps_branch(tmp_path):
    client, _ = service(tmp_path)
    root, wt, branch = repo_with_worktree(tmp_path)
    rid = insert_claimed_requirement(client, root, wt, branch)
    agent = client.post(f"{WORKBENCH}/main-agents/from-requirement/{rid}").json()
    url = f"{WORKBENCH}/main-agents/{agent['id']}"
    def remove(confirmation_token=""):
        payload = {"branch": branch, "worktree_path": str(wt)}
        if confirmation_token:
            payload["confirmation_token"] = confirmation_token
        return client.request("DELETE", url + "/workspace", json=payload)
    assert remove().status_code == 409
    with client.app.state.connect() as conn:
        conn.execute("UPDATE requirement SET status='ready', pr_state='open' WHERE id=?", (rid,))
    assert client.get(url).json()["can_cleanup"] is False
    with client.app.state.connect() as conn:
        conn.execute("UPDATE requirement SET status='done', pr_state='merged' WHERE id=?", (rid,))
        conn.execute("UPDATE wb_main_agent SET status='running' WHERE id=?", (agent["id"],))
    assert remove().status_code == 409
    with client.app.state.connect() as conn:
        conn.execute("UPDATE wb_main_agent SET status='waiting' WHERE id=?", (agent["id"],))
    assert client.get(url).json()["can_cleanup"]
    extra = wt / "untracked.txt"
    extra.write_text("keep", encoding="utf-8")
    ignored = wt / "secret.cache"
    (root / ".git" / "info" / "exclude").write_text("secret.cache", encoding="utf-8")
    ignored.write_text("keep", encoding="utf-8")
    cache = wt / ".pytest_cache" / "state"
    cache.parent.mkdir()
    cache.write_text("keep", encoding="utf-8")
    for folder in ("data", ".trash"):
        (wt / folder).mkdir()
        (wt / folder / "local.txt").write_text("keep", encoding="utf-8")
    git(root, "worktree", "lock", str(wt))
    assert remove().status_code == 409
    git(root, "worktree", "unlock", str(wt))
    response = remove()
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "worktree_delete_confirmation_required"
    assert "- .trash" in detail["confirmation"]["message"] or "- .trash/" in detail["confirmation"]["message"]
    response = remove(detail["confirmation"]["token"])
    assert response.status_code == 200, response.text
    assert not wt.exists() and root.is_dir()
    git(root, "show-ref", "--verify", "refs/heads/" + branch)
    assert client.get(url).json()["workspace_released"]
    assert remove().status_code == 409


def test_external_pr_merge_is_synced_before_cleanup_eligibility(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(
        f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}",
    ).json()
    with client.app.state.connect() as conn:
        conn.execute(
            """
            UPDATE requirement
            SET status='done', pr_number=154, pr_state='open'
            WHERE id=?
            """,
            (requirement_id,),
        )
        conn.commit()

    def fake_list_pulls(conn, repo=None, state="open", page=1, per_page=50, **kwargs):
        assert page == 1
        return {
            "pulls": [{
                "number": 154,
                "state": "closed",
                "merged": False,
                "merged_at": "2026-12-23T18:50:08Z",
                "updated_at": "2026-12-23T18:50:08Z",
            }],
        }

    monkeypatch.setattr(github_pr, "list_pulls", fake_list_pulls)
    synced = client.post(f"{WORKBENCH}/main-agents/sync")
    assert synced.status_code == 200, synced.text
    assert synced.json()["pr_sync"]["updated"] == 1
    with client.app.state.connect() as conn:
        state = conn.execute(
            "SELECT pr_state FROM requirement WHERE id=?",
            (requirement_id,),
        ).fetchone()["pr_state"]
    assert state == "merged"
    detail = client.get(f"{WORKBENCH}/main-agents/{agent['id']}").json()
    assert detail["can_cleanup"] is True
    assert detail["can_clear_conversation"] is False


def test_protected_root_and_missing_workspace_only_allow_conversation_cleanup(tmp_path):
    root, worktree, branch = repo_with_worktree(tmp_path)
    protected = main_agents._cleanup_flags({
        "requirement_status": "done",
        "requirement_pr_state": "merged",
        "workspace_exists": True,
        "workspace_released": False,
        "worktree_path": str(root),
        "repo_root": str(root),
    }, False)
    assert protected["workspace_cleanable"] is False
    assert protected["can_cleanup"] is False
    assert protected["can_clear_conversation"] is True
    missing = main_agents._cleanup_flags({
        "requirement_status": "done",
        "requirement_pr_state": "open",
        "workspace_exists": False,
        "workspace_released": False,
        "worktree_path": str(worktree),
        "repo_root": str(root),
    }, False)
    assert missing["workspace_cleanable"] is False
    assert missing["can_cleanup"] is False
    assert missing["can_clear_conversation"] is True


def test_list_detects_missing_worktree_instead_of_trusting_cache(tmp_path):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(
        f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}",
    ).json()
    missing = tmp_path / "already-removed-worktree"
    with client.app.state.connect() as conn:
        conn.execute(
            """
            UPDATE requirement
            SET status='done', pr_number=154, pr_state='merged', worktree=?
            WHERE id=?
            """,
            (str(missing), requirement_id),
        )
        conn.execute(
            """
            UPDATE wb_main_agent
            SET status='waiting', worktree_path=?
            WHERE id=?
            """,
            (str(missing), agent["id"]),
        )
        conn.commit()
    items = client.get(f"{WORKBENCH}/main-agents?view=all").json()["items"]
    item = next(row for row in items if row["id"] == agent["id"])
    assert item["workspace_exists"] is False
    assert item["can_cleanup"] is False
    assert item["can_clear_conversation"] is True


def test_batch_cleanup_is_bound_to_confirmed_targets_and_isolates_failures(tmp_path):
    client, _ = service(tmp_path)
    root, first_wt, first_branch = repo_with_worktree(tmp_path)
    second_wt = tmp_path / "worktree-second"
    second_branch = "requirement/second-cleanup"
    git(root, "worktree", "add", "-b", second_branch, str(second_wt), "main")
    first_rid = insert_claimed_requirement(client, root, first_wt, first_branch, "已完成需求")
    second_rid = insert_claimed_requirement(client, root, second_wt, second_branch, "待合并需求")
    first_agent = client.post(f"{WORKBENCH}/main-agents/from-requirement/{first_rid}").json()
    second_agent = client.post(f"{WORKBENCH}/main-agents/from-requirement/{second_rid}").json()
    with client.app.state.connect() as conn:
        conn.execute(
            "UPDATE requirement SET status='done',pr_state='merged' WHERE id=?", (first_rid,),
        )
        conn.execute(
            "UPDATE requirement SET status='ready',pr_state='open' WHERE id=?", (second_rid,),
        )
    (first_wt / "data").mkdir()
    (first_wt / "data" / "local.txt").write_text("local", encoding="utf-8")
    (second_wt / "untracked.txt").write_text("pending", encoding="utf-8")

    before_workspace = client.delete(
        f"{WORKBENCH}/main-agents/{first_agent['id']}/conversation",
    )
    assert before_workspace.status_code == 409
    batch_items = [
        {
            "agent_id": first_agent["id"],
            "worktree_path": str(first_wt),
            "branch": first_branch,
        },
        {
            "agent_id": second_agent["id"],
            "worktree_path": str(second_wt),
            "branch": second_branch,
        },
    ]
    worktree_batch = client.post(
        f"{WORKBENCH}/main-agents/cleanup/worktrees",
        json={"items": batch_items},
    )
    assert worktree_batch.status_code == 409, worktree_batch.text
    confirmation = worktree_batch.json()["detail"]["items"][0]["confirmation"]
    batch_items[0]["confirmation_token"] = confirmation["token"]
    worktree_batch = client.post(
        f"{WORKBENCH}/main-agents/cleanup/worktrees",
        json={"items": batch_items},
    )
    assert worktree_batch.status_code == 200, worktree_batch.text
    payload = worktree_batch.json()
    assert payload["succeeded"] == 1 and payload["failed"] == 1
    assert not first_wt.exists() and second_wt.is_dir()
    git(root, "show-ref", "--verify", "refs/heads/" + first_branch)
    git(root, "show-ref", "--verify", "refs/heads/" + second_branch)
    assert client.get(f"{WORKBENCH}/main-agents/{first_agent['id']}").json()["workspace_released"]

    with client.app.state.connect() as conn:
        conn.execute(
            "UPDATE wb_main_agent SET status='running' WHERE id=?", (first_agent["id"],),
        )
        conn.execute(
            """INSERT INTO wb_main_agent_side_chat(agent_id, context_json, created, updated)
               VALUES(?, '{}', 'now', 'now')""",
            (first_agent["id"],),
        )
        conn.execute(
            """INSERT INTO wb_main_agent_side_chat_message(id, agent_id, role, content, created)
               VALUES('side-message', ?, 'user', '侧边聊天记录', 'now')""",
            (first_agent["id"],),
        )
    assert client.delete(
        f"{WORKBENCH}/main-agents/{first_agent['id']}/conversation",
    ).status_code == 409
    with client.app.state.connect() as conn:
        conn.execute(
            "UPDATE wb_main_agent SET status='waiting' WHERE id=?", (first_agent["id"],),
        )

    conversation_batch = client.post(
        f"{WORKBENCH}/main-agents/cleanup/conversations",
        json={"items": [
            {"agent_id": first_agent["id"]},
            {"agent_id": second_agent["id"]},
        ]},
    )
    assert conversation_batch.status_code == 200, conversation_batch.text
    result = conversation_batch.json()
    assert result["succeeded"] == 1 and result["failed"] == 1
    with client.app.state.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM wb_main_agent_side_chat WHERE agent_id=?",
            (first_agent["id"],),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM wb_main_agent_side_chat_message WHERE agent_id=?",
            (first_agent["id"],),
        ).fetchone()[0] == 0
    assert client.get(f"{WORKBENCH}/main-agents/{first_agent['id']}").status_code == 404
    assert client.get(f"{WORKBENCH}/main-agents/{second_agent['id']}").status_code == 200


def test_batch_cleanup_recovers_multiple_directory_not_empty_residuals(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    root, first_wt, first_branch = repo_with_worktree(tmp_path)
    second_wt = tmp_path / "worktree-second"
    second_branch = "requirement/second-residual"
    git(root, "worktree", "add", "-b", second_branch, str(second_wt), "main")
    first_rid = insert_claimed_requirement(
        client, root, first_wt, first_branch, "残留工作树一",
    )
    second_rid = insert_claimed_requirement(
        client, root, second_wt, second_branch, "残留工作树二",
    )
    first_agent = client.post(f"{WORKBENCH}/main-agents/from-requirement/{first_rid}").json()
    second_agent = client.post(f"{WORKBENCH}/main-agents/from-requirement/{second_rid}").json()
    with client.app.state.connect() as conn:
        conn.execute("UPDATE requirement SET status='done',pr_state='merged' WHERE id=?", (first_rid,))
        conn.execute("UPDATE requirement SET status='done',pr_state='merged' WHERE id=?", (second_rid,))
    (first_wt / "residual.txt").write_text("one", encoding="utf-8")
    (second_wt / "residual.txt").write_text("two", encoding="utf-8")

    original_run = git_tree._run
    removed = []

    def fake_run(base, args, **kwargs):
        if list(args)[:2] == ["worktree", "remove"]:
            target = Path(list(args)[-1])
            drop_worktree_registration(target)
            removed.append(target.name)
            return subprocess.CompletedProcess(
                list(args), 1, b"",
                b"fatal: failed to delete worktree: Directory not empty",
            )
        return original_run(base, args, **kwargs)

    monkeypatch.setattr(git_tree, "_run", fake_run)

    cleanup_items = [
        {
            "agent_id": first_agent["id"],
            "worktree_path": str(first_wt),
            "branch": first_branch,
        },
        {
            "agent_id": second_agent["id"],
            "worktree_path": str(second_wt),
            "branch": second_branch,
        },
    ]
    response = client.post(
        f"{WORKBENCH}/main-agents/cleanup/worktrees",
        json={"items": cleanup_items},
    )
    assert response.status_code == 409, response.text
    tokens = {
        item["agent_id"]: item["confirmation"]["token"]
        for item in response.json()["detail"]["items"]
    }
    for item in cleanup_items:
        item["confirmation_token"] = tokens[item["agent_id"]]
    response = client.post(
        f"{WORKBENCH}/main-agents/cleanup/worktrees",
        json={"items": cleanup_items},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["succeeded"] == 2 and payload["failed"] == 0
    assert removed == [first_wt.name, second_wt.name]
    assert not first_wt.exists() and not second_wt.exists()
    git(root, "show-ref", "--verify", f"refs/heads/{first_branch}")
    git(root, "show-ref", "--verify", f"refs/heads/{second_branch}")
    assert client.get(f"{WORKBENCH}/main-agents/{first_agent['id']}").json()["workspace_released"]
    assert client.get(f"{WORKBENCH}/main-agents/{second_agent['id']}").json()["workspace_released"]
    with client.app.state.connect() as conn:
        rows = conn.execute(
            "SELECT worktree FROM requirement WHERE id IN (?,?)",
            (first_rid, second_rid),
        ).fetchall()
    assert [row["worktree"] for row in rows] == ["", ""]


def test_main_agent_rebind_workspace_and_delete_session(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    req_id = insert_claimed_requirement(client, root, worktree, branch, "换绑与删除测试")

    res = client.post(f"{WORKBENCH}/main-agents/from-requirement/{req_id}")
    assert res.status_code in (200, 201), res.text
    agent = res.json()
    agent_id = agent["id"]
    assert agent["workspace_exists"] is True

    # Simulate original worktree directory being deleted/missing
    # We can create a second valid worktree
    worktree2 = tmp_path / "worktree2"
    branch2 = "requirement/branch2"
    git(root, "worktree", "add", "-b", branch2, str(worktree2), "main")

    # Let's test GET /main-agents/{id}/worktrees when worktree is valid
    wt_res = client.get(f"{WORKBENCH}/main-agents/{agent_id}/worktrees")
    assert wt_res.status_code == 200, wt_res.text
    wt_data = wt_res.json()
    assert wt_data["current_exists"] is True
    assert len(wt_data["items"]) >= 2

    # Now remove worktree directory to test workspace_exists is False
    # In Python, we can't easily delete git worktree files directly without git prune or rmtree, but we can rmtree worktree
    import shutil
    shutil.rmtree(worktree)

    detail_res = client.get(f"{WORKBENCH}/main-agents/{agent_id}")
    assert detail_res.status_code == 200
    assert detail_res.json()["workspace_exists"] is False

    wt_res2 = client.get(f"{WORKBENCH}/main-agents/{agent_id}/worktrees")
    assert wt_res2.status_code == 200
    assert wt_res2.json()["current_exists"] is False

    # Rebind to worktree2
    rebind_res = client.put(
        f"{WORKBENCH}/main-agents/{agent_id}/workspace",
        json={"worktree_path": str(worktree2), "branch": branch2, "repo_root": str(root)},
    )
    assert rebind_res.status_code == 200, rebind_res.text
    updated_agent = rebind_res.json()
    assert updated_agent["workspace_exists"] is True
    assert updated_agent["branch"] == branch2
    assert updated_agent["worktree_path"] == str(worktree2.resolve())
    assert updated_agent["context_packet"]["workspace"]["worktree_path"] == str(worktree2.resolve())

    with client.app.state.connect() as conn:
        conn.execute(
            """INSERT INTO wb_main_agent_side_chat(agent_id, context_json, created, updated)
               VALUES(?, '{}', 'now', 'now')""",
            (agent_id,),
        )
        conn.execute(
            """INSERT INTO wb_main_agent_side_chat_message(id, agent_id, role, content, created)
               VALUES('delete-side-message', ?, 'user', '侧边聊天记录', 'now')""",
            (agent_id,),
        )

    # Delete session with reset_requirement=True
    del_res = client.delete(f"{WORKBENCH}/main-agents/{agent_id}?reset_requirement=true")
    assert del_res.status_code == 200, del_res.text
    assert del_res.json()["deleted"] is True
    assert del_res.json()["reset_requirement"] is True

    # Verify session is deleted
    assert client.get(f"{WORKBENCH}/main-agents/{agent_id}").status_code == 404
    with client.app.state.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM wb_main_agent_side_chat WHERE agent_id=?", (agent_id,),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM wb_main_agent_side_chat_message WHERE agent_id=?", (agent_id,),
        ).fetchone()[0] == 0

    # Verify requirement status is back to backlog, branch/worktree empty, and worktree2 directory still exists on disk
    with client.app.state.connect() as conn:
        req_row = conn.execute("SELECT status, branch, worktree FROM requirement WHERE id=?", (req_id,)).fetchone()
        assert req_row["status"] == "backlog"
        assert req_row["branch"] == ""
        assert req_row["worktree"] == ""

    assert worktree2.is_dir()


def test_main_agent_syncs_renamed_branch_and_worktree_for_commit_and_pr(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    req_id = insert_claimed_requirement(client, root, worktree, branch, "自动同步绑定")
    created = client.post(f"{WORKBENCH}/main-agents/from-requirement/{req_id}")
    assert created.status_code in (200, 201), created.text
    agent_id = created.json()["id"]

    renamed_branch = "requirement/main-agent-binding-sync"
    moved_worktree = tmp_path / "renamed-worktree"
    git(worktree, "branch", "-m", branch, renamed_branch)
    worktree.rename(moved_worktree)
    with client.app.state.connect() as conn:
        conn.execute(
            "UPDATE requirement SET title=?, detail=? WHERE id=?",
            ("自动同步后的需求", "需求和绑定说明都应刷新。", req_id),
        )
        conn.commit()
    (moved_worktree / "synced.txt").write_text("rename sync\n", encoding="utf-8")

    refreshed = client.get(
        f"{WORKBENCH}/main-agents/{agent_id}", params={"reconcile": "true"},
    )
    assert refreshed.status_code == 200, refreshed.text
    agent = refreshed.json()
    assert agent["branch"] == renamed_branch
    assert agent["worktree_path"] == str(moved_worktree.resolve())
    assert agent["requirement_title"] == "自动同步后的需求"
    assert agent["context_packet"]["requirement"]["detail"] == "需求和绑定说明都应刷新。"
    assert agent["context_packet"]["workspace"]["branch"] == renamed_branch
    assert agent["context_packet"]["workspace"]["worktree_path"] == str(moved_worktree.resolve())
    with client.app.state.connect() as conn:
        requirement = conn.execute(
            "SELECT branch, worktree FROM requirement WHERE id=?",
            (req_id,),
        ).fetchone()
        assert requirement["branch"] == renamed_branch
        assert requirement["worktree"] == str(moved_worktree.resolve())

    committed = client.post(
        f"{WORKBENCH}/main-agents/{agent_id}/commit",
        json={"title": "feat(test): 同步改名后的工作区", "body": "验证 Commit 使用新分支。"},
    )
    assert committed.status_code == 200, committed.text
    assert committed.json()["agent"]["branch"] == renamed_branch

    created_pulls = []

    def find_branch_pull(*args, **kwargs):
        return None

    def create_pull(conn, payload):
        created_pulls.append(payload)
        return {
            "number": 17,
            "html_url": "https://example.test/pull/17",
            "title": payload.title,
            "body": payload.body,
            "base": {"ref": payload.base},
            "head": {"ref": payload.head},
            "state": "open",
        }

    monkeypatch.setattr(main_agents.github_pr, "find_branch_pull", find_branch_pull)
    monkeypatch.setattr(main_agents.github_pr, "create_pull", create_pull)
    monkeypatch.setattr(
        main_agents,
        "_run_draft_main_agent",
        lambda *args, **kwargs: json.dumps(
            {
                "title": "feat(test): 同步改名后的工作区",
                "background": "验证 PR 预览使用改名后的工作区绑定。",
                "changes": ["同步分支与工作树绑定"],
                "compatibility": ["无破坏性变更"],
            },
            ensure_ascii=False,
        ),
    )
    preview = client.get(f"{WORKBENCH}/main-agents/{agent_id}/acceptance-preview")
    assert preview.status_code == 200, preview.text
    assert preview.json()["pr_head"] == renamed_branch
    accepted = client.post(
        f"{WORKBENCH}/main-agents/{agent_id}/accept",
        json={
            "create_pr": True,
            "pr_title": "feat(test): 同步改名后的工作区",
            "pr_body": "## 本次改动\n- 验证 PR 使用同步后的分支。",
            "pr_base": "main",
            "pr_head": renamed_branch,
        },
    )
    assert accepted.status_code == 200, accepted.text
    assert created_pulls[0].head == renamed_branch
    assert created_pulls[0].push is True
    assert accepted.json()["requirement"]["pr_head"] == renamed_branch


def test_main_agent_send_uses_calibrated_renamed_worktree(
    tmp_path, monkeypatch
):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(
        f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}"
    ).json()
    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False, refresh_models=False: codex_cli_agents(),
    )
    assert client.put(
        f"{WORKBENCH}/main-agent-rules/cli/codex",
        json={"enabled": True, "source": "OpenAI", "main_mode": "code"},
    ).status_code == 200
    assert client.put(
        f"{WORKBENCH}/main-agents/{agent['id']}/executor",
        json={"kind": "cli", "executor_id": "codex", "model": ""},
    ).status_code == 200

    renamed_branch = "requirement/main-agent-send-sync"
    moved_worktree = tmp_path / "moved-for-send"
    git(worktree, "branch", "-m", branch, renamed_branch)
    worktree.rename(moved_worktree)
    with client.app.state.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM wb_main_agent WHERE archived_at=''"
        ).fetchall()
    assert main_agent_workspaces.request_calibration(
        client.app.state.connect, rows,
    ) is True
    assert main_agent_workspaces.wait_for_calibration(
        client.app.state.connect, timeout=5,
    )
    seen = {}

    def run_turn(**kwargs):
        seen["worktree"] = kwargs["worktree"]
        seen["mode"] = kwargs["mode"]
        return {
            "harness_type": "codex_app_server",
            "external_session_id": "thread-send",
            "external_turn_id": "turn-send",
            "reply": "已使用最新工作树绑定。",
        }

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    sent = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "使用改名后的工作树"},
    )
    assert sent.status_code == 202, sent.text
    detail = wait_for_main_agent(client, agent["id"])
    assert seen["worktree"] == str(moved_worktree.resolve())
    assert detail["branch"] == renamed_branch
    assert detail["worktree_path"] == str(moved_worktree.resolve())
    with client.app.state.connect() as conn:
        requirement = conn.execute(
            "SELECT branch, worktree FROM requirement WHERE id=?",
            (requirement_id,),
        ).fetchone()
    assert requirement["branch"] == renamed_branch
    assert requirement["worktree"] == str(moved_worktree.resolve())


def codex_cli_agents():
    return [
        {
            "id": "codex",
            "name": "Codex CLI",
            "binary": "codex",
            "installed": True,
            "custom": False,
            "version": "0.173.0",
            "description": "Codex App Server 主 Agent",
            "args_template": ["exec", "-s", "workspace-write", "-"],
            "readonly_args": ["exec", "-s", "read-only", "-"],
            "profile": {
                "enabled": True,
                "preferred_roles": ["coding"],
                "strengths": {"coding": 9},
                "model_override": "",
            },
        },
        {
            "id": "child-cli",
            "name": "Child CLI",
            "binary": "child-cli",
            "installed": True,
            "custom": False,
            "version": "1.0",
            "description": "子任务 CLI",
            "args_template": ["--write", "{prompt}"],
            "readonly_args": ["--readonly", "{prompt}"],
            "profile": {
                "enabled": True,
                "preferred_roles": ["coding"],
                "strengths": {"coding": 8},
                "model_override": "",
            },
        },
    ]


def test_codex_cli_main_agent_routes_subtasks_and_syncs_conversation(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(
        client, root, worktree, branch, title="Codex 主 Agent 协作",
    )
    agent = client.post(
        f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}",
    ).json()
    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False: codex_cli_agents(),
    )
    for executor_id, source in (("codex", "OpenAI"), ("child-cli", "OtherLab")):
        response = client.put(
            f"{WORKBENCH}/main-agent-rules/cli/{executor_id}",
            json={
                "enabled": True,
                "source": source,
                "billing": "membership",
                "strengths": "实现",
                "limitations": "",
                "intelligence": 8,
                "responsibilities": ["实现"],
                "main_mode": "code",
            },
        )
        assert response.status_code == 200, response.text
    route = client.put(
        f"{WORKBENCH}/main-agent-routes/implementation_general",
        json={
            "permission": "code",
            "preferred": {"kind": "cli", "executor_id": "child-cli"},
            "fallbacks": [],
            "hard_conditions": {
                "worktree_access": True,
                "source_differs": False,
                "min_aesthetic": None,
            },
            "expected_output": "代码改动与测试结果",
        },
    )
    assert route.status_code == 200, route.text
    selected = client.put(
        f"{WORKBENCH}/main-agents/{agent['id']}/executor",
        json={"kind": "cli", "executor_id": "codex", "model": ""},
    )
    assert selected.status_code == 200, selected.text
    assert selected.json()["harness_type"] == "codex_app_server"
    assert selected.json()["run_status"] == "idle"

    child_calls = []

    def execute_child(executor, prompt, cwd, timeout=300, conn=None, *, mode="code", **kwargs):
        child_calls.append({
            "executor": executor,
            "mode": mode,
            "cwd": cwd,
            "prompt": prompt,
        })
        return {
            "stdout": "CLI 子任务真实结果：已实现并验证。",
            "stderr": "",
            "exit_code": 0,
            "ok": True,
        }

    monkeypatch.setattr(cli_agents, "execute_cli_agent", execute_child)
    turn_calls = []

    def run_turn(**kwargs):
        turn_calls.append({
            "external_session_id": kwargs["external_session_id"],
            "user_input": kwargs["user_input"],
            "developer_instructions": kwargs["developer_instructions"],
            "application_context": kwargs.get("application_context"),
            "mode": kwargs["mode"],
            "tools": [item["name"] for item in kwargs["tools"]],
        })
        emit = kwargs["on_event"]
        index = len(turn_calls)
        session_id = kwargs["external_session_id"] or "codex-session-1"
        turn_id = f"codex-turn-{index}"
        emit({
            "type": "thread_ready",
            "external_session_id": session_id,
            "external_turn_id": "",
        })
        emit({
            "type": "turn_started",
            "external_session_id": session_id,
            "external_turn_id": turn_id,
        })
        if index == 1:
            arguments = {
                "title": "实现会话同步",
                "task_type": "implementation_general",
                "instruction": "实现并验证 Codex 主 Agent 的协作流程。",
            }
            emit({
                "type": "tool_call",
                "tool": "delegate_task",
                "arguments": arguments,
                "call_id": "call-codex-1",
                "external_session_id": session_id,
                "external_turn_id": turn_id,
            })
            result = kwargs["on_tool"](
                "delegate_task", arguments, "call-codex-1", turn_id,
            )
            emit({
                "type": "tool_result",
                "tool": "delegate_task",
                "arguments": arguments,
                "call_id": "call-codex-1",
                "result": result,
                "success": result.get("ok"),
                "external_session_id": session_id,
                "external_turn_id": turn_id,
            })
            reply = "已派发实现子任务。"
        elif index == 2:
            assert "执行器已返回" in kwargs["user_input"]
            assert "工作区变化：未观察到文件变化" in kwargs["user_input"]
            assert "CLI 子任务真实结果" in kwargs["user_input"]
            reply = "最终整合完成：已读取子 Agent 的真实结果。"
        else:
            reply = "已在恢复后的外部会话中继续。"
        emit({
            "type": "agent_message",
            "text": reply,
            "item_id": f"agent-{index}",
            "external_session_id": session_id,
            "external_turn_id": turn_id,
        })
        return {
            "harness_type": "codex_app_server",
            "external_session_id": session_id,
            "external_turn_id": turn_id,
            "reply": reply,
        }

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    sent = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "实现 Codex 外部主 Agent 的协作流程。"},
    )
    assert sent.status_code == 202, sent.text
    detail = wait_for_main_agent(client, agent["id"], replies=2)
    assert detail["harness_type"] == "codex_app_server"
    assert detail["external_session_id"] == "codex-session-1"
    assert detail["external_turn_id"] == "codex-turn-2"
    assert detail["run_status"] == "completed"
    assert detail["status"] == "waiting"
    assert turn_calls[0]["external_session_id"] == ""
    assert turn_calls[0]["application_context"] is None
    assert "Child CLI" in turn_calls[0]["developer_instructions"]
    assert turn_calls[0]["mode"] == "code"
    assert set(turn_calls[0]["tools"]) == {
        "delegate_task", "wait_tasks", "list_tasks", "update_context_notes", "read_attachment",
    }
    assert turn_calls[1]["external_session_id"] == "codex-session-1"
    task = detail["context_packet"]["tasks"][0]
    assert task["status"] == "done"
    assert task["executor_id"] == "child-cli"
    assert task["scope"] == ""
    assert task["status_label"] == "执行器已返回"
    assert "CLI 子任务真实结果" in task["result"]
    assert child_calls[0]["executor"] == "child-cli"
    assert child_calls[0]["mode"] == "code"
    child_workspace = Path(child_calls[0]["cwd"])
    assert child_workspace.is_dir()
    assert child_workspace == worktree.resolve()
    assert (child_workspace / ".git").exists()
    facts = task["execution_facts"]
    assert facts["workspace_changed"] is False
    assert facts["workspace_isolated"] is False
    assert facts["exit_code"] == 0
    assert Path(facts["workspace_path"]).resolve() == worktree.resolve()

    messages = detail["messages"]
    assert any(
        item["metadata"].get("event") == "tool_call"
        and item["metadata"].get("tool") == "delegate_task"
        for item in messages
    )
    assert any(
        item["metadata"].get("event") == "tool_result"
        and item["metadata"].get("success") is True
        for item in messages
    )
    result_notices = [
        item for item in messages
        if item["metadata"].get("event") == "subtask_result"
        and item["metadata"].get("task_id") == task["id"]
    ]
    assert len(result_notices) == 1
    assert result_notices[0]["role"] == "user"
    assert "执行器已返回" in result_notices[0]["content"]
    assert not any(
        item["metadata"].get("event") == "subtask_summary"
        for item in messages
    )
    assistant = [item for item in messages if item["role"] == "assistant"][-1]
    assert assistant["content"] == "最终整合完成：已读取子 Agent 的真实结果。"
    assert assistant["metadata"]["external_session_id"] == "codex-session-1"
    assert all(
        item["metadata"].get("event") != "reasoning"
        for item in messages
        if item.get("metadata")
    )

    followup = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "继续整合。"},
    )
    assert followup.status_code == 202, followup.text
    detail = wait_for_main_agent(client, agent["id"], replies=3)
    assert turn_calls[2]["external_session_id"] == "codex-session-1"
    assert turn_calls[2]["application_context"] is None
    assert turn_calls[2]["user_input"] == "继续整合。"
    assert sum(
        1 for item in detail["messages"]
        if item["metadata"].get("event") == "subtask_result"
        and item["metadata"].get("task_id") == task["id"]
    ) == 1
    for turn in turn_calls:
        assert "你是本轮主 Agent" in turn["developer_instructions"]
        instructions = turn["developer_instructions"]
        assert "主动调用 delegate_task" in instructions
        assert "简单问答、小改动" in instructions
        assert "不得通过派发绕过本轮权限或全局硬约束" in instructions
        assert str(worktree) in instructions
    assert detail["external_turn_id"] == "codex-turn-3"
    assert detail["messages"][-1]["content"] == "已在恢复后的外部会话中继续。"

    changed_route = client.put(
        f"{WORKBENCH}/main-agent-routes/implementation_general",
        json={
            "permission": "code",
            "preferred": {"kind": "cli", "executor_id": "codex"},
            "fallbacks": [],
            "hard_conditions": {
                "worktree_access": True,
                "source_differs": False,
                "min_aesthetic": None,
            },
            "expected_output": "代码改动与测试结果",
        },
    )
    assert changed_route.status_code == 200, changed_route.text
    refreshed = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "按刚保存的路由继续。"},
    )
    assert refreshed.status_code == 202, refreshed.text
    wait_for_main_agent(client, agent["id"], replies=4)
    refreshed_context = turn_calls[3]["application_context"]
    assert refreshed_context is None

    unchanged = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "路由没有变化，再确认一次。"},
    )
    assert unchanged.status_code == 202, unchanged.text
    wait_for_main_agent(client, agent["id"], replies=5)
    assert turn_calls[4]["application_context"] is None

    for replies, prompt in enumerate([
        "分别调研前端、后端和数据库",
        "分别调研前后端，不要调用子 Agent",
        "分析数据库入口",
        "简单回答：当前需求叫什么？",
    ], start=6):
        response = client.post(f"{WORKBENCH}/main-agents/{agent['id']}/messages", json={"content": prompt})
        assert response.status_code == 202
        wait_for_main_agent(client, agent["id"], replies=replies)
        turn = turn_calls[-1]
        assert turn["user_input"] == prompt
        assert turn["application_context"] is None
        assert "delegate_task" in turn["tools"]
        assert "不跑全套测试" not in turn["developer_instructions"]
        assert "600 字" not in turn["developer_instructions"]


def test_codex_cli_resume_failure_is_explicit_and_cancel_keeps_session_stopped(
    tmp_path, monkeypatch,
):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(
        f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}",
    ).json()
    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False: codex_cli_agents(),
    )
    assert client.put(
        f"{WORKBENCH}/main-agent-rules/cli/codex",
        json={
            "enabled": True,
            "source": "OpenAI",
            "billing": "membership",
            "main_mode": "code",
        },
    ).status_code == 200
    with client.app.state.connect() as conn:
        conn.execute(
            """
            UPDATE wb_main_agent
            SET executor_kind='cli', executor_id='codex', executor_name='Codex CLI',
                harness_type='codex_app_server', external_session_id='missing-session',
                status='waiting', run_status='idle'
            WHERE id=?
            """,
            (agent["id"],),
        )
        conn.commit()

    monkeypatch.setattr(
        codex_main_agent,
        "run_turn",
        lambda **kwargs: (_ for _ in ()).throw(
            codex_main_agent.MainAgentResumeError(
                "恢复外部 Codex 会话失败（missing-session）：thread not found",
            )
        ),
    )
    sent = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "继续之前的会话。"},
    )
    assert sent.status_code == 202, sent.text
    detail = None
    for _ in range(120):
        detail = client.get(f"{WORKBENCH}/main-agents/{agent['id']}").json()
        if detail["status"] == "error":
            break
        sleep(0.05)
    assert detail["status"] == "error"
    assert detail["run_status"] == "failed"
    assert "恢复外部 Codex 会话失败" in detail["last_error"]
    assert "missing-session" in detail["last_error"]

    started = threading.Event()
    release = threading.Event()

    def slow_turn(**kwargs):
        started.set()
        release.wait(timeout=10)
        return {
            "harness_type": "codex_app_server",
            "external_session_id": "missing-session",
            "external_turn_id": "cancelled-turn",
            "reply": "不应覆盖取消状态",
        }

    monkeypatch.setattr(codex_main_agent, "run_turn", slow_turn)
    second = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "启动一个可取消任务。"},
    )
    assert second.status_code == 202, second.text
    assert started.wait(timeout=5)
    cancelled = client.post(f"{WORKBENCH}/main-agents/{agent['id']}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["run_status"] == "cancelling"
    detail = client.get(f"{WORKBENCH}/main-agents/{agent['id']}").json()
    assert detail["status"] == "running"
    assert detail["run_status"] == "cancelling"
    release.set()
    for _ in range(100):
        detail = client.get(f"{WORKBENCH}/main-agents/{agent['id']}").json()
        if detail["status"] == "cancelled":
            break
        sleep(0.05)
    assert detail["status"] == "cancelled"
    assert detail["messages"][-1]["metadata"]["event"] == "cancelled"


def test_main_agent_list_include_tasks_returns_only_graph_fields(tmp_path):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(
        f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}",
    ).json()
    with client.app.state.connect() as conn:
        conn.execute(
            """
            INSERT INTO wb_main_agent_task(
                id, agent_id, title, task_type, instruction, executor_kind,
                executor_id, status, result, error, created, updated
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "collab-list-task", agent["id"], "检查协作图数据", "code_research",
                "确认列表接口不返回消息全集", "cli", "fake-harness", "done",
                "已完成摘要", "", "2026-12-18T00:00:00+00:00",
                "2026-12-18T00:01:00+00:00",
            ),
        )
        conn.commit()

    default_item = next(
        item
        for item in client.get(f"{WORKBENCH}/main-agents?view=all").json()["items"]
        if item["id"] == agent["id"]
    )
    assert "tasks" not in default_item
    assert "task_states" not in default_item
    assert "context_packet" not in default_item

    detail_item = next(
        item
        for item in client.get(
            f"{WORKBENCH}/main-agents?view=all&include_tasks=true",
        ).json()["items"]
        if item["id"] == agent["id"]
    )
    assert detail_item["tasks"][0]["id"] == "collab-list-task"
    assert detail_item["tasks"][0]["status"] == "done"
    assert detail_item["task_states"]["collab-list-task"]["status"] == "done"
    for excluded in ("messages", "events", "context_packet", "context_json", "context_notes"):
        assert excluded not in detail_item

    with client.app.state.connect() as conn:
        conn.execute("DELETE FROM wb_main_agent_task WHERE agent_id=?", (agent["id"],))
        conn.execute(
            "UPDATE wb_main_agent SET context_json=? WHERE id=?",
            (
                json.dumps({
                    "tasks": [{"id": "context-task", "status": "queued"}],
                    "task_states": {"context-task": {"status": "queued"}},
                }),
                agent["id"],
            ),
        )
        conn.commit()
    context_item = next(
        item
        for item in client.get(
            f"{WORKBENCH}/main-agents?view=all&include_tasks=true",
        ).json()["items"]
        if item["id"] == agent["id"]
    )
    assert context_item["tasks"] == [{"id": "context-task", "status": "queued"}]
    assert context_item["task_states"] == {"context-task": {"status": "queued"}}


def test_main_agent_sessions_can_be_archived_restored_and_deleted_without_resyncing(
    tmp_path,
):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(
        f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}"
    ).json()

    with client.app.state.connect() as conn:
        conn.execute(
            """
            INSERT INTO wb_main_agent_message(id,agent_id,role,content,created)
            VALUES(?,?,?,?,?)
            """,
            ("manage-message", agent["id"], "user", "保留中的测试消息", "2026-12-18T00:00:00+00:00"),
        )
        conn.execute(
            """
            INSERT INTO wb_main_agent_task(
                    id,agent_id,title,task_type,instruction,executor_kind,executor_id,
                    status,created,updated
                ) VALUES(?,?,?,?,?,?,?,'done',?,?)
            """,
            (
                "manage-task", agent["id"], "测试子任务", "testing", "验证会话管理",
                "cli", "fake-harness", "2026-12-18T00:00:00+00:00",
                "2026-12-18T00:00:00+00:00",
            ),
        )
        conn.execute(
            "UPDATE wb_main_agent SET status='running' WHERE id=?",
            (agent["id"],),
        )
        conn.commit()

    running_archive = client.post(f"{WORKBENCH}/main-agents/{agent['id']}/archive")
    assert running_archive.status_code == 409
    assert "完成后再归档" in running_archive.json()["detail"]
    running_delete = client.delete(f"{WORKBENCH}/main-agents/{agent['id']}")
    assert running_delete.status_code == 409
    assert "完成后再删除" in running_delete.json()["detail"]

    with client.app.state.connect() as conn:
        conn.execute(
            "UPDATE wb_main_agent SET status='waiting' WHERE id=?",
            (agent["id"],),
        )
        conn.commit()

    archived = client.post(f"{WORKBENCH}/main-agents/{agent['id']}/archive")
    assert archived.status_code == 200, archived.text
    assert archived.json()["archived"] is True
    assert archived.json()["archived_at"]

    active = client.get(f"{WORKBENCH}/main-agents").json()
    assert active["items"] == []
    assert active["counts"] == {"active": 0, "archived": 1}
    archived_list = client.get(f"{WORKBENCH}/main-agents?view=archived").json()
    assert [item["id"] for item in archived_list["items"]] == [agent["id"]]
    assert archived_list["items"][0]["archived"] is True

    archived_message = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "归档后不应发送。"},
    )
    assert archived_message.status_code == 409
    assert "请先恢复" in archived_message.json()["detail"]

    synced = client.post(f"{WORKBENCH}/main-agents/sync")
    assert synced.status_code == 200, synced.text
    assert synced.json()["items"] == []
    still_archived = client.get(f"{WORKBENCH}/main-agents?view=archived").json()
    assert [item["id"] for item in still_archived["items"]] == [agent["id"]]

    restored = client.post(f"{WORKBENCH}/main-agents/{agent['id']}/restore")
    assert restored.status_code == 200, restored.text
    assert restored.json()["archived"] is False
    assert restored.json()["archived_at"] == ""

    deleted = client.delete(f"{WORKBENCH}/main-agents/{agent['id']}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] is True
    assert client.get(f"{WORKBENCH}/main-agents/{agent['id']}").status_code == 404
    assert client.get(f"{WORKBENCH}/main-agents?view=all").json()["items"] == []

    with client.app.state.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM wb_main_agent_message WHERE agent_id=?",
            (agent["id"],),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM wb_main_agent_task WHERE agent_id=?",
            (agent["id"],),
        ).fetchone()[0] == 0
        requirement = conn.execute(
            "SELECT branch,worktree FROM requirement WHERE id=?",
            (requirement_id,),
        ).fetchone()
        assert requirement["branch"] == branch
        assert requirement["worktree"] == str(worktree)

    after_delete_sync = client.post(f"{WORKBENCH}/main-agents/sync").json()
    assert after_delete_sync["items"] == []
    assert after_delete_sync["errors"] == []
    assert client.get(f"{WORKBENCH}/main-agents?view=all").json()["items"] == []

    recreated = client.post(
        f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}"
    )
    assert recreated.status_code == 200, recreated.text
    assert recreated.json()["id"] != agent["id"]
    assert recreated.json()["archived"] is False


def test_cli_presets_keep_independent_model_effort_source_and_route(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    agents = codex_cli_agents()
    for agent in agents:
        agent["category"] = "cli"
        agent["models"] = ["gpt-5.4", "gpt-5.4-mini"]
        agent["reasoning_efforts"] = ["low", "high"]
        agent["supports_reasoning_effort"] = True
    monkeypatch.setattr(cli_agents, "list_agents", lambda conn=None, probe_versions=False: agents)
    presets = []
    for item in [
        {"base_executor_id":"codex", "display_name":"Codex 强推理", "model":"gpt-5.4", "reasoning_effort":"high", "source":"OpenAI"},
        {"base_executor_id":"codex", "display_name":"Codex 轻量", "model":"gpt-5.4-mini", "reasoning_effort":"low", "source":"OpenAI"},
        {"base_executor_id":"child-cli", "display_name":"Child via DeepSeek", "model":"deepseek-chat", "source":"DeepSeek"},
        {"base_executor_id":"child-cli", "display_name":"Child low effort", "model":"deepseek-chat", "reasoning_effort":"low", "source":"DeepSeek"},
    ]:
        response = client.post(f"{WORKBENCH}/main-agent-rules/cli-presets", json=item)
        assert response.status_code == 200, response.text
        presets.append(response.json())
    strong, light, blank, child_low = presets
    rulebook = client.get(f"{WORKBENCH}/main-agent-rules").json()
    ids = {item["id"] for item in rulebook["cli"]}
    assert {p["id"] for p in presets} <= ids
    assert "gpt-5.4" in strong["invocation"]["write"] and 'model_reasoning_effort="high"' in strong["invocation"]["write"]
    assert "gpt-5.4-mini" in light["invocation"]["readonly"] and 'model_reasoning_effort="low"' in light["invocation"]["readonly"]
    assert "--model deepseek-chat" in blank["invocation"]["write"]
    assert "--effort" not in blank["invocation"]["write"]
    route = client.put(f"{WORKBENCH}/main-agent-routes/independent_review", json={
        "permission":"readonly", "preferred":{"kind":"cli", "executor_id":blank["id"]}, "fallbacks":[],
        "hard_conditions":{"worktree_access":True,"source_differs":True,"min_aesthetic":None}, "expected_output":"审查结论"})
    assert route.status_code == 200, route.text
    assert route.json()["preferred_detail"]["source"] == "DeepSeek"
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(client, root, worktree, branch)
    agent = client.post(f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}").json()
    child_route = client.put(f"{WORKBENCH}/main-agent-routes/implementation_general", json={
        "permission":"code", "preferred":{"kind":"cli", "executor_id":child_low["id"]}, "fallbacks":[],
        "hard_conditions":{"worktree_access":True,"source_differs":False,"min_aesthetic":None}, "expected_output":"改动"})
    assert child_route.status_code == 200, child_route.text
    with client.app.state.connect() as conn:
        parent = main_agents._public_agent(conn.execute("SELECT * FROM wb_main_agent WHERE id=?", (agent["id"],)).fetchone())
        queued = main_agents._create_subtask(conn, parent, "", {
            "title":"preset child", "task_type":"implementation_general", "instruction":"implement", "scope":"backend only"})
        conn.commit()
    harness_calls = []
    def run_preset_child(**kwargs):
        harness_calls.append((kwargs["executor_id"], kwargs["model"], kwargs["reasoning_effort"]))
        return SimpleNamespace(ok=True, text="done", error="", exit_code=0, commands=[], file_changes=[])
    monkeypatch.setattr(main_agents.harness, "run_cli_harness", run_preset_child)
    main_agents._run_subtask(client.app.state.connect, agent["id"], queued["task_id"])
    assert harness_calls == [("child-cli", "deepseek-chat", "low")]
    chosen = client.put(f"{WORKBENCH}/main-agents/{agent['id']}/executor", json={"kind":"cli","executor_id":strong["id"]})
    assert chosen.status_code == 200, chosen.text
    assert chosen.json()["harness_type"] == "codex_app_server"
    assert chosen.json()["model"] == "gpt-5.4"
    assert chosen.json()["reasoning_effort"] == "high"
    codex_calls = []
    def run_preset_turn(**kwargs):
        codex_calls.append((kwargs["model"], kwargs["reasoning_effort"]))
        kwargs["on_event"]({"type":"thread_ready", "external_session_id":"preset-session", "external_turn_id":""})
        kwargs["on_event"]({"type":"turn_started", "external_session_id":"preset-session", "external_turn_id":"preset-turn"})
        kwargs["on_event"]({"type":"agent_message", "text":"完成", "item_id":"preset-reply", "external_session_id":"preset-session", "external_turn_id":"preset-turn"})
        return {"harness_type":"codex_app_server", "external_session_id":"preset-session", "external_turn_id":"preset-turn", "reply":"完成"}
    monkeypatch.setattr(codex_main_agent, "run_turn", run_preset_turn)
    sent = client.post(f"{WORKBENCH}/main-agents/{agent['id']}/messages", json={"content":"test preset model routing"})
    assert sent.status_code == 202, sent.text
    wait_for_main_agent(client, agent["id"], replies=2)
    assert codex_calls == [("gpt-5.4", "high"), ("gpt-5.4", "high")]
    overridden = client.put(f"{WORKBENCH}/main-agents/{agent['id']}/executor", json={"kind":"cli","executor_id":strong["id"],"model":"","reasoning_effort":"","override_defaults":True})
    assert overridden.status_code == 200, overridden.text
    assert overridden.json()["model"] == ""
    assert overridden.json()["reasoning_effort"] == ""
    assert client.delete(f"{WORKBENCH}/main-agent-rules/cli/{strong['id']}").status_code == 409
    assert client.delete(f"{WORKBENCH}/main-agent-rules/cli/{blank['id']}").status_code == 409


def test_cli_third_party_api_custom_key_encrypted_and_resolved(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    monkeypatch.setattr(key_store, "protect_secret", lambda secret, context: ("cipher:" + secret).encode())
    monkeypatch.setattr(key_store, "unprotect_secret", lambda cipher, context: bytes(cipher).decode().removeprefix("cipher:"))
    agents = codex_cli_agents()
    for item in agents:
        item["category"] = "cli"
    monkeypatch.setattr(cli_agents, "list_agents", lambda conn=None, probe_versions=False: agents)
    payload = {
        "base_executor_id": "child-cli", "display_name": "Custom endpoint",
        "api_mode": "custom", "api_base_url": "http://127.0.0.1:3425/v1",
        "api_key": "secret-test-key",
    }
    response = client.post(f"{WORKBENCH}/main-agent-rules/cli-presets", json=payload)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["has_api_key"] is True
    assert body["api_key_hint"] != "secret-test-key"
    assert "secret-test-key" not in response.text
    executor_id = body["id"]
    with client.app.state.connect() as conn:
        assert main_agents._resolve_cli_api_env(conn, executor_id) == {
            "OPENAI_API_KEY": "secret-test-key",
            "OPENAI_BASE_URL": "http://127.0.0.1:3425/v1",
        }
    for clear, expected in [(False, True), (True, False)]:
        updated = client.put(f"{WORKBENCH}/main-agent-rules/cli/{executor_id}", json={
            "display_name": "Custom endpoint", "model": "", "reasoning_effort": "",
            "source": "", "billing": "unknown", "strengths": "", "limitations": "",
            "responsibilities": [], "main_mode": "code", "enabled": True,
            "api_mode": "custom", "api_profile_id": "",
            "api_base_url": "http://127.0.0.1:3425/v1", "api_key": None,
            "clear_api_key": clear,
        })
        assert updated.status_code == 200, updated.text
        assert updated.json()["has_api_key"] is expected


def test_task_route_overrides_model_and_effort_for_same_cli(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    agents = codex_cli_agents()
    for item in agents:
        item["category"] = "cli"
        item["models"] = ["gpt-6.3-astra", "gpt-6-luna"]
        item["reasoning_efforts"] = ["low", "high"]
        item["supports_reasoning_effort"] = True
    monkeypatch.setattr(cli_agents, "list_agents", lambda conn=None, probe_versions=False: agents)
    created = []
    for name, model, effort in [
        ("Planning route", "gpt-6.3-astra", "high"),
        ("Research route", "gpt-6-luna", "low"),
    ]:
        result = client.post(f"{WORKBENCH}/main-agent-rules/cli-presets", json={
            "base_executor_id": "codex", "display_name": name,
            "model": model, "reasoning_effort": effort,
        })
        assert result.status_code == 200, result.text
        created.append(result.json())
    for task_type, item in zip(("requirement_planning", "code_research"), created):
        saved = client.put(f"{WORKBENCH}/main-agent-routes/{task_type}", json={
            "permission": "readonly", "preferred": {
                "kind": "cli", "executor_id": item["id"],
                "model": item["selected_model"], "reasoning_effort": item["reasoning_effort"],
            }, "fallbacks": [],
            "hard_conditions": {"worktree_access": True, "source_differs": False, "min_aesthetic": None},
            "expected_output": "调研结论",
        })
        assert saved.status_code == 200, saved.text
    routes = {item["task_type"]: item for item in client.get(f"{WORKBENCH}/main-agent-rules").json()["routes"]}
    assert routes["requirement_planning"]["preferred_detail"]["route_model"] == "gpt-6.3-astra"
    assert routes["requirement_planning"]["preferred_detail"]["route_reasoning_effort"] == "high"
    assert routes["code_research"]["preferred_detail"]["route_model"] == "gpt-6-luna"
    assert routes["code_research"]["preferred_detail"]["route_reasoning_effort"] == "low"


def test_task_route_executor_and_model_are_independent_from_main_agent(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    agents = codex_cli_agents()
    for item in agents:
        item["category"] = "cli"
        item["models"] = ["gpt-main", "gpt-route", "gpt-fallback", "gpt-preset"]
        item["reasoning_efforts"] = ["low", "high"]
        item["supports_reasoning_effort"] = True
    monkeypatch.setattr(cli_agents, "list_agents", lambda conn=None, probe_versions=False: agents)

    rule = client.put(
        f"{WORKBENCH}/main-agent-rules/cli/codex",
        json={
            "enabled": True,
            "model": "gpt-main",
            "source": "OpenAI",
            "main_mode": "code",
        },
    )
    assert rule.status_code == 200, rule.text
    preset = client.post(
        f"{WORKBENCH}/main-agent-rules/cli-presets",
        json={
            "base_executor_id": "codex",
            "display_name": "Codex preset",
            "model": "gpt-preset",
        },
    )
    assert preset.status_code == 200, preset.text

    saved = client.put(
        f"{WORKBENCH}/main-agent-routes/code_research",
        json={
            "permission": "readonly",
            "preferred": {
                "kind": "cli",
                "executor_id": "codex",
                "model": "gpt-route",
                "reasoning_effort": "high",
            },
            "fallbacks": [{
                "kind": "cli",
                "executor_id": "codex",
                "model": "gpt-fallback",
                "reasoning_effort": "low",
            }],
            "hard_conditions": {
                "worktree_access": True,
                "source_differs": False,
                "min_aesthetic": None,
            },
            "expected_output": "调研结论",
        },
    )
    assert saved.status_code == 200, saved.text
    saved_route = saved.json()
    assert saved_route["preferred"]["executor_id"] == "codex"
    assert saved_route["preferred"]["model"] == "gpt-route"
    assert saved_route["fallbacks"][0]["executor_id"] == "codex"
    assert saved_route["fallbacks"][0]["model"] == "gpt-fallback"
    duplicate = client.put(
        f"{WORKBENCH}/main-agent-routes/code_research",
        json={
            "permission": "readonly",
            "preferred": {
                "kind": "cli",
                "executor_id": "codex",
                "model": "gpt-route",
                "reasoning_effort": "high",
            },
            "fallbacks": [{
                "kind": "cli",
                "executor_id": "codex",
                "model": "gpt-route",
                "reasoning_effort": "high",
            }],
            "hard_conditions": {"worktree_access": True},
            "expected_output": "调研结论",
        },
    )
    assert duplicate.status_code == 422

    rules = client.get(f"{WORKBENCH}/main-agent-rules").json()
    codex_rule = next(item for item in rules["cli"] if item["id"] == "codex")
    assert codex_rule["selected_model"] == "gpt-main"
    assert "gpt-preset" in codex_rule["route_models"]

    with client.app.state.connect() as conn:
        catalog = main_agents.executor_catalog(conn, added_only=True)
        resolved = main_agents._resolve_task_route(
            catalog,
            main_agents._task_route_map(conn),
            "code_research",
            current_executor={"executor_kind": "cli", "executor_id": "codex"},
            global_modules=main_agents._delegation_settings(conn)["modules"],
            history=main_agents._performance(conn),
        )
        assert resolved["selected"]["id"] == "codex"
        assert resolved["selected"]["selected_model"] == "gpt-route"
        assert resolved["selected"]["reasoning_effort"] == "high"

        created = main_agents._create_subtask(
            conn,
            {
                "id": "parent-agent",
                "executor_id": "codex",
                "execution_mode": "code",
            },
            "turn-1",
            {
                "title": "独立模型路由",
                "task_type": "code_research",
                "instruction": "检查实现并返回结果。",
                "scope": "只读",
            },
        )
        assert created["ok"] is True, created
        task = conn.execute(
            "SELECT model, reasoning_effort FROM wb_main_agent_task WHERE id=?",
            (created["task_id"],),
        ).fetchone()
        assert task["model"] == "gpt-route"
        assert task["reasoning_effort"] == "high"


def test_adaptive_routing_honors_constraints_override_and_recent_results(tmp_path):
    client, _ = service(tmp_path)
    with client.app.state.connect() as conn:
        routes = main_agents._task_route_map(conn)
    a = dict(kind="api", id="a", name="A", available=True, route_permissions=["readonly"],
             workspace_access={"ready": True}, intelligence=9, aesthetic=4, cost=3, selected_model="alpha")
    b = dict(a, id="b", name="B", intelligence=7, aesthetic=10, selected_model="beta")
    route = routes["code_research"]
    route.update(preferred={"kind": "api", "executor_id": "a"}, fallbacks=[{"kind": "api", "executor_id": "b"}])
    def pick(**kwargs):
        return main_agents._resolve_task_route({"api": [a,b]}, routes, "code_research", **kwargs)["selected"]["id"]
    with client.app.state.connect() as conn:
        conn.executemany("""
            INSERT INTO wb_main_agent_task(id,agent_id,title,task_type,instruction,executor_kind,
                                            executor_id,model,status,created,updated)
            VALUES(?, 'agent', 'sample', 'code_research', 'review', 'api', ?, ?, ?, '', '')
        """, [(str(uuid4()), "a", "alpha", status) for status in ["done"] + ["failed"]*20 + ["running"]]
            + [(str(uuid4()), "b", "beta", "done") for _ in range(12)])
        history = main_agents._performance(conn)
    assert history[("code_research", "api", "a", "alpha")] == (0, 20)
    assert pick(history=history) == "a"
    route["hard_conditions"]["adaptive"] = True
    assert pick() == "a"
    assert pick(history=history) == "b"
    assert pick(history=history, override=route["preferred"]) == "a"
    b["available"] = False
    assert pick(history=history) == "a"
    assert main_agents._capability(b, None, "frontend_visual", {})["score"] > main_agents._capability(a, None, "frontend_visual", {})["score"]


def test_mcp_list_tasks_reads_existing_child(tmp_path):
    import sys
    from pathlib import Path

    client, database = service(tmp_path)
    with client.app.state.connect() as conn:
        conn.execute("""
            INSERT INTO wb_main_agent(id, requirement_id, requirement_title, repo_root, branch,
                worktree_path, base_commit, status, context_json, created, updated)
            VALUES('parent','req','测试',?,'main',?,'base','waiting','{}','','')
        """, (str(tmp_path), str(tmp_path)))
        conn.execute("""
            INSERT INTO wb_main_agent_task(id,agent_id,title,task_type,instruction,executor_kind,
                executor_id,status,result,created,updated)
            VALUES('child','parent','检查','code_research','查找','cli','claude','done','已找到','','')
        """)
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_tasks"}}
    reply = subprocess.run(
        [sys.executable, "-X", "utf8", "-B", "-m", "harness.mcp_bridge",
         "--db", str(database), "--agent-id", "parent", "--turn-id", "turn"],
        cwd=Path(main_agents.__file__).parent, input=json.dumps(request) + "\n",
        capture_output=True, encoding="utf-8", check=True, timeout=15,
    )
    result = json.loads(json.loads(reply.stdout)["result"]["content"][0]["text"])
    assert result["ok"], result
    assert [(t["task_id"], t["result"]) for t in result["tasks"]] == [("child", "已找到")]


def test_main_agent_exposes_pending_question_and_accepts_option_answer(tmp_path):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path, branch="requirement/question-options")
    requirement_id = insert_claimed_requirement(
        client, root, worktree, branch, title="主 Agent 选项",
    )
    agent = client.post(
        f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}",
    ).json()
    questions = [{
        "id": "scope",
        "header": "修改范围",
        "question": "要修改哪些页面？",
        "is_other": False,
        "is_secret": False,
        "options": [
            {"label": "仅当前页面", "description": "只改当前页"},
            {"label": "全部页面", "description": "同步所有页面"},
        ],
    }]
    with client.app.state.connect() as conn:
        conn.execute(
            """
            UPDATE wb_main_agent
            SET status='running', run_status='running', queue_id='q-question'
            WHERE id=?
            """,
            (agent["id"],),
        )
        conn.execute(
            """
            INSERT INTO wb_queue(
                id, kind, item_id, attempt_id, repository_id, exclusive_write,
                status, wait_reason, lease, cancel_reliable, created, summary, error, request_id
            ) VALUES(
                'q-question', 'main_agent', ?, 'm', 'main-agent', 0,
                'running', '', '', 1, '2026-12-23T00:00:00+00:00', '选项请求测试', '', ''
            )
            """,
            (agent["id"],),
        )
        conn.execute(
            """
            INSERT INTO wb_main_agent_user_input(
                id, agent_id, turn_message_id, external_session_id,
                external_turn_id, item_id, questions, answers,
                status, created, answered
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "prompt-1",
                agent["id"],
                "turn-message-1",
                "thread-1",
                "turn-1",
                "question-item-1",
                json.dumps(questions, ensure_ascii=False),
                "{}",
                "pending",
                "2026-12-24T00:00:00+00:00",
                "",
            ),
        )
        conn.commit()
    client.app.state.workbench_scheduler._active_workers.add("q-question")

    detail = client.get(f"{WORKBENCH}/main-agents/{agent['id']}").json()
    assert detail["pending_questions"][0]["id"] == "prompt-1"
    assert detail["pending_questions"][0]["questions"][0]["options"][0]["label"] == "仅当前页面"
    assert detail["user_input_requests"][0]["status"] == "pending"

    url = f"{WORKBENCH}/main-agents/{agent['id']}/user-input/prompt-1/answer"
    invalid = client.post(url, json={"answers": {"scope": ["不存在的选项"]}})
    assert invalid.status_code == 422
    empty = client.post(url, json={"answers": {}})
    assert empty.status_code == 422

    answered = client.post(url, json={"answers": {"scope": ["全部页面"]}})
    assert answered.status_code == 200, answered.text
    assert answered.json()["answers"] == {"scope": ["全部页面"]}
    assert client.post(url, json={"answers": {"scope": ["全部页面"]}}).status_code == 409

    detail = client.get(f"{WORKBENCH}/main-agents/{agent['id']}").json()
    assert detail["pending_questions"] == []
    request_state = detail["user_input_requests"][0]
    assert request_state["status"] == "answered"
    assert request_state["answers"] == {"scope": ["全部页面"]}


def test_codex_user_choice_round_trip_through_main_agent_api(tmp_path, monkeypatch):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path, branch="requirement/question-round-trip")
    requirement_id = insert_claimed_requirement(
        client, root, worktree, branch, title="Codex 选项回传",
    )
    agent = client.post(
        f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}",
    ).json()
    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False: codex_cli_agents(),
    )
    rule = client.put(
        f"{WORKBENCH}/main-agent-rules/cli/codex",
        json={
            "enabled": True,
            "source": "OpenAI",
            "billing": "membership",
            "strengths": "实现",
            "limitations": "",
            "intelligence": 8,
            "responsibilities": ["实现"],
            "main_mode": "code",
        },
    )
    assert rule.status_code == 200, rule.text
    selected = client.put(
        f"{WORKBENCH}/main-agents/{agent['id']}/executor",
        json={"kind": "cli", "executor_id": "codex", "model": ""},
    )
    assert selected.status_code == 200, selected.text

    received_answers = []
    questions = [{
        "id": "scope",
        "header": "修改范围",
        "question": "要修改哪些页面？",
        "is_other": False,
        "is_secret": False,
        "options": [
            {"label": "仅当前页面", "description": "只改当前页"},
            {"label": "全部页面", "description": "同步所有页面"},
        ],
    }]

    def run_turn(**kwargs):
        emit = kwargs["on_event"]
        emit({
            "type": "thread_ready",
            "external_session_id": "thread-choice",
            "external_turn_id": "",
        })
        emit({
            "type": "turn_started",
            "external_session_id": "thread-choice",
            "external_turn_id": "turn-choice",
        })
        emit({
            "type": "user_input_request",
            "prompt_id": "prompt-choice",
            "item_id": "item-choice",
            "questions": questions,
            "is_blocking": True,
            "external_session_id": "thread-choice",
            "external_turn_id": "turn-choice",
        })
        answer = None
        for _ in range(200):
            answer = kwargs["next_user_input_answer"]("prompt-choice")
            if answer is not None:
                break
            sleep(0.05)
        received_answers.append(answer)
        emit({
            "type": "user_input_resolved",
            "prompt_id": "prompt-choice",
            "item_id": "item-choice",
            "answers": answer or {},
            "reason": "answered" if answer is not None else "expired",
            "external_session_id": "thread-choice",
            "external_turn_id": "turn-choice",
        })
        emit({
            "type": "agent_message",
            "text": "已按选择继续。",
            "item_id": "agent-choice",
            "questions": [],
            "external_session_id": "thread-choice",
            "external_turn_id": "turn-choice",
        })
        return {
            "harness_type": "codex_app_server",
            "external_session_id": "thread-choice",
            "external_turn_id": "turn-choice",
            "reply": "已按选择继续。",
        }

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    sent = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "请处理页面样式。"},
    )
    assert sent.status_code == 202, sent.text

    detail = {}
    for _ in range(200):
        detail = client.get(f"{WORKBENCH}/main-agents/{agent['id']}").json()
        if detail.get("pending_questions"):
            break
        sleep(0.05)
    assert detail["pending_questions"][0]["id"] == "prompt-choice"

    answered = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/user-input/prompt-choice/answer",
        json={"answers": {"scope": ["全部页面"]}},
    )
    assert answered.status_code == 200, answered.text
    for _ in range(200):
        if received_answers:
            break
        sleep(0.05)
    assert received_answers == [{"scope": ["全部页面"]}]

    detail = wait_for_main_agent(client, agent["id"], replies=1)
    assert detail["pending_questions"] == []
    assert detail["user_input_requests"][0]["status"] == "answered"
    assert detail["user_input_requests"][0]["answers"] == {"scope": ["全部页面"]}


def test_codex_main_agent_persists_image_events_and_workspace_image_views(
    tmp_path, monkeypatch,
):
    import io

    from PIL import Image

    import attachments
    import requirement_attachments

    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(
        client, root, worktree, branch, title="图像事件持久化",
    )
    agent = client.post(
        f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}",
    ).json()
    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False, refresh_models=False: codex_cli_agents(),
    )
    assert client.put(
        f"{WORKBENCH}/main-agent-rules/cli/codex",
        json={
            "enabled": True,
            "source": "OpenAI",
            "billing": "membership",
            "main_mode": "code",
        },
    ).status_code == 200
    selected = client.put(
        f"{WORKBENCH}/main-agents/{agent['id']}/executor",
        json={"kind": "cli", "executor_id": "codex", "model": ""},
    )
    assert selected.status_code == 200, selected.text

    att_dir = tmp_path / "attachments"
    monkeypatch.setattr(attachments, "_get_base_dir", lambda custom_base=None: att_dir)
    req_att_dir = tmp_path / "requirement-attachments"
    monkeypatch.setattr(requirement_attachments, "_get_base_dir", lambda: req_att_dir)
    screens = worktree / "screens"
    screens.mkdir()
    buf = io.BytesIO()
    Image.new("RGB", (16, 12), color=(65, 118, 230)).save(buf, format="PNG")
    png = buf.getvalue()
    (screens / "seen.png").write_bytes(png)
    outside_image = tmp_path / "outside-existing.png"
    outside_image.write_bytes(png)
    upload = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/attachments",
        files={"file": ("screen.png", png, "image/png")},
    )
    assert upload.status_code == 201, upload.text
    attachment_id = upload.json()["attachment"]["id"]
    attachment_path = att_dir / agent["id"] / attachment_id / "screen.png"

    calls = []

    def run_turn(**kwargs):
        calls.append({"image_paths": list(kwargs.get("image_paths") or [])})
        emit = kwargs["on_event"]
        session_id = kwargs.get("external_session_id") or "codex-session-images"
        turn_id = "codex-turn-images"
        emit({
            "type": "thread_ready",
            "external_session_id": session_id,
            "external_turn_id": "",
        })
        emit({
            "type": "turn_started",
            "external_session_id": session_id,
            "external_turn_id": turn_id,
        })
        emit({
            "type": "image_view",
            "item_id": "view-1",
            "path": "screens/seen.png",
            "external_session_id": session_id,
            "external_turn_id": turn_id,
        })
        emit({
            "type": "image_view",
            "item_id": "view-attachment",
            "path": str(attachment_path),
            "external_session_id": session_id,
            "external_turn_id": turn_id,
        })
        emit({
            "type": "image_view",
            "item_id": "view-outside",
            "path": str(outside_image),
            "external_session_id": session_id,
            "external_turn_id": turn_id,
        })
        emit({
            "type": "image_view",
            "item_id": "view-file-url",
            "path": outside_image.as_uri(),
            "external_session_id": session_id,
            "external_turn_id": turn_id,
        })
        emit({
            "type": "agent_message",
            "text": "已查看图像。",
            "item_id": "agent-images",
            "external_session_id": session_id,
            "external_turn_id": turn_id,
        })
        return {
            "harness_type": "codex_app_server",
            "external_session_id": session_id,
            "external_turn_id": turn_id,
            "reply": "已查看图像。",
        }

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    sent = client.post(
        f"{WORKBENCH}/main-agents/{agent['id']}/messages",
        json={"content": "请查看这张图。", "attachment_ids": [attachment_id]},
    )
    assert sent.status_code == 202, sent.text
    detail = wait_for_main_agent(client, agent["id"], replies=1)

    assert len(calls) == 1
    assert len(calls[0]["image_paths"]) == 1
    image_path = Path(calls[0]["image_paths"][0])
    assert image_path.name == "screen.png"
    assert image_path.parent.name == attachment_id
    assert image_path.read_bytes() == png

    view_messages = [
        item for item in detail["messages"]
        if item["metadata"].get("event") == "image_view"
    ]
    assert len(view_messages) == 4
    views = {
        item["metadata"].get("item_id"): item
        for item in view_messages
    }
    view = views["view-1"]
    assert view["role"] == "tool"
    assert view["content"] == "查看图像：seen.png"
    assert view["metadata"]["item_id"] == "view-1"
    assert view["metadata"]["image"] == "查看图像：seen.png"
    images = view["metadata"]["images"]
    assert len(images) == 1
    assert images[0]["path"] == "screens/seen.png"
    assert images[0]["filename"] == "seen.png"
    assert images[0]["mime"] == "image/png"
    assert images[0]["url"] == (
        f"/api/workbench/main-agents/{agent['id']}/workspace-images"
        "?path=screens%2Fseen.png"
    )
    preview = client.get(images[0]["url"])
    assert preview.status_code == 200, preview.text
    assert preview.content == png

    attachment_view = views["view-attachment"]
    assert attachment_view["content"] == "查看图像：screen.png"
    attachment_images = attachment_view["metadata"]["images"]
    assert len(attachment_images) == 1
    assert attachment_images[0]["attachment_id"] == attachment_id
    assert attachment_images[0]["filename"] == "screen.png"
    assert attachment_images[0]["mime"] == "image/png"
    assert attachment_images[0]["url"] == (
        f"/api/workbench/main-agents/{agent['id']}/attachments"
        f"/{attachment_id}/content"
    )
    assert attachment_images[0]["previewable"] is True
    attachment_preview = client.get(attachment_images[0]["url"])
    assert attachment_preview.status_code == 200, attachment_preview.text
    assert attachment_preview.content == png

    outside_view = views["view-outside"]
    outside_images = outside_view["metadata"]["images"]
    assert len(outside_images) == 1
    assert outside_images[0]["filename"] == "outside-existing.png"
    assert outside_images[0]["mime"] == "image/png"
    assert outside_images[0]["previewable"] is True
    assert outside_images[0]["url"].startswith(
        f"/api/workbench/main-agents/{agent['id']}/viewed-images?path="
    )
    outside_preview = client.get(outside_images[0]["url"])
    assert outside_preview.status_code == 200, outside_preview.text
    assert outside_preview.content == png

    file_url_view = views["view-file-url"]
    file_url_images = file_url_view["metadata"]["images"]
    assert len(file_url_images) == 1
    assert file_url_images[0]["filename"] == "outside-existing.png"
    assert file_url_images[0]["previewable"] is True
    assert file_url_images[0]["url"].startswith(
        f"/api/workbench/main-agents/{agent['id']}/viewed-images?path="
    )
    file_url_preview = client.get(file_url_images[0]["url"])
    assert file_url_preview.status_code == 200, file_url_preview.text
    assert file_url_preview.content == png

    unrecorded_image = tmp_path / "unrecorded.png"
    unrecorded_image.write_bytes(png)
    unrecorded_preview = client.get(
        f"{WORKBENCH}/main-agents/{agent['id']}/viewed-images",
        params={"path": str(unrecorded_image)},
    )
    assert unrecorded_preview.status_code == 404

    outside_entries = main_agents._image_view_entries(
        {"path": str(tmp_path / "outside.png")},
        {"id": agent["id"], "worktree_path": str(worktree)},
    )
    assert len(outside_entries) == 1
    assert "url" not in outside_entries[0]
    assert outside_entries[0]["previewable"] is False

    with client.app.state.connect() as conn:
        requirement_record = requirement_attachments.save_many_records(
            conn,
            requirement_id,
            [("requirement.png", png)],
        )[0]
        conn.commit()
        requirement_entries = main_agents._image_view_entries(
            {"path": str(requirement_record["storage_path"])},
            {
                "id": agent["id"],
                "worktree_path": str(worktree),
                "requirement_id": requirement_id,
            },
            conn=conn,
        )
    assert len(requirement_entries) == 1
    assert requirement_entries[0]["attachment_id"] == requirement_record["id"]
    assert requirement_entries[0]["url"] == (
        f"/api/kanban/{requirement_id}/attachments/{requirement_record['id']}/content"
    )
    assert requirement_entries[0]["previewable"] is True
    requirement_preview = client.get(requirement_entries[0]["url"])
    assert requirement_preview.status_code == 200, requirement_preview.text
    assert requirement_preview.content == png

    with client.app.state.connect() as conn:
        legacy_row = conn.execute(
            "SELECT id, metadata FROM wb_main_agent_message WHERE agent_id=? AND metadata LIKE ?",
            (agent["id"], '%"item_id": "view-attachment"%'),
        ).fetchone()
        assert legacy_row is not None
        legacy_metadata = json.loads(legacy_row["metadata"] or "{}")
        legacy_metadata["images"] = [{
            "path": str(attachment_path),
            "filename": "screen.png",
            "mime": "image/png",
        }]
        conn.execute(
            "UPDATE wb_main_agent_message SET metadata=? WHERE id=?",
            (json.dumps(legacy_metadata, ensure_ascii=False), legacy_row["id"]),
        )
        conn.commit()
    timeline = client.get(
        f"{WORKBENCH}/main-agents/{agent['id']}/timeline",
        params={"limit": 100},
    )
    assert timeline.status_code == 200, timeline.text
    hydrated_view = next(
        item for item in timeline.json()["messages"]
        if item["metadata"].get("item_id") == "view-attachment"
    )
    assert hydrated_view["metadata"]["images"][0]["attachment_id"] == attachment_id
    assert hydrated_view["metadata"]["images"][0]["url"] == attachment_images[0]["url"]
    assert hydrated_view["metadata"]["images"][0]["previewable"] is True

    image_events = [event for event in detail["events"] if event.get("kind") == "image"]
    assert len(image_events) == 1
    image_event = image_events[0]
    assert image_event["turn_message_id"] == sent.json()["message_id"]
    assert image_event["title"] == "查看图像"
    assert image_event["detail"] == "查看图像：screen.png"
    data = image_event["data"]
    assert data["origin"] == "message_attachment"
    assert data["attachment_id"] == attachment_id
    assert data["filename"] == "screen.png"
    assert data["mime"] == "image/png"
    assert data["url"] == (
        f"/api/workbench/main-agents/{agent['id']}/attachments"
        f"/{attachment_id}/content"
    )


def test_non_codex_cli_subtask_persists_commands_images_and_workspace_preview(
    tmp_path, monkeypatch,
):
    client, _ = service(tmp_path)
    root, worktree, branch = repo_with_worktree(tmp_path)
    requirement_id = insert_claimed_requirement(
        client, root, worktree, branch, title="跨 Harness 子任务事件",
    )
    agent = client.post(
        f"{WORKBENCH}/main-agents/from-requirement/{requirement_id}",
    ).json()
    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False, refresh_models=False: codex_cli_agents(),
    )
    saved = client.put(
        f"{WORKBENCH}/main-agent-rules/cli/child-cli",
        json={
            "enabled": True,
            "source": "OtherLab",
            "billing": "membership",
            "intelligence": 8,
            "responsibilities": ["编码实现"],
            "main_mode": "code",
        },
    )
    assert saved.status_code == 200, saved.text
    route = client.put(
        f"{WORKBENCH}/main-agent-routes/implementation_general",
        json={
            "permission": "code",
            "preferred": {"kind": "cli", "executor_id": "child-cli"},
            "fallbacks": [],
            "hard_conditions": {
                "worktree_access": True,
                "source_differs": False,
                "min_aesthetic": None,
            },
            "expected_output": "代码与测试结果",
        },
    )
    assert route.status_code == 200, route.text

    with client.app.state.connect() as conn:
        parent = main_agents._public_agent(
            conn.execute(
                "SELECT * FROM wb_main_agent WHERE id=?",
                (agent["id"],),
            ).fetchone(),
        )
        queued = main_agents._create_subtask(conn, parent, "", {
            "title": "记录非 Codex 事件",
            "task_type": "implementation_general",
            "instruction": "运行测试并查看截图。",
            "scope": "backend/events-only",
        })
        conn.commit()
    assert queued["ok"] is True, queued
    task_id = queued["task_id"]

    png = b"\x89PNG\r\n\x1a\n" + b"flowpilot-image"
    child_workspaces = []
    raw_lines = [
        json.dumps({
            "type": "session.started",
            "session_id": "child-cli-session",
        }),
        json.dumps({
            "type": "function_call",
            "call_id": "child-command",
            "name": "shell",
            "arguments": '{"command":"pytest -q"}',
        }),
        json.dumps({
            "type": "function_call_output",
            "call_id": "child-command",
            "output": "10 passed",
        }),
        json.dumps({
            "type": "function_call",
            "call_id": "child-image",
            "name": "read_file",
            "arguments": '{"file_path":"screens/child.png"}',
        }),
        json.dumps({
            "type": "function_call_output",
            "call_id": "child-image",
            "output": "image loaded",
        }),
        json.dumps({
            "type": "assistant_message",
            "text": "子 Agent 已完成并查看截图。",
        }, ensure_ascii=False),
    ]
    raw_stdout = "\n".join(raw_lines)
    parsed = cli_agents.parse_cli_output("child-cli", raw_stdout)
    calls = []

    def execute_child(executor, prompt, cwd, timeout=300, conn=None, *, mode="code", **kwargs):
        child_workspaces.append(Path(cwd).resolve())
        screens = Path(cwd) / "screens"
        screens.mkdir(exist_ok=True)
        (screens / "child.png").write_bytes(png)
        calls.append({
            "executor": executor,
            "cwd": cwd,
            "mode": mode,
        })
        for line in raw_lines:
            kwargs["on_output"]("stdout", line)
        return {
            "ok": True,
            "exit_code": 0,
            "stdout": parsed["text"],
            "text": parsed["text"],
            "raw_stdout": raw_stdout,
            "stderr": "",
            "structured": True,
            "structured_events": parsed["events"],
            "usage": parsed["usage"],
            "external_session_id": parsed["session_id"],
        }

    monkeypatch.setattr(cli_agents, "execute_cli_agent", execute_child)
    main_agents._run_subtask(client.app.state.connect, agent["id"], task_id)

    assert calls == [{
        "executor": "child-cli",
        "cwd": str(child_workspaces[0]),
        "mode": "code",
    }]
    assert child_workspaces[0] == worktree.resolve()
    timeline = client.get(
        f"{WORKBENCH}/main-agents/{agent['id']}/timeline",
    )
    assert timeline.status_code == 200, timeline.text
    events = [
        event for event in timeline.json()["events"]
        if event.get("task_id") == task_id and event.get("actor") == "sub_agent"
    ]
    commands = [event for event in events if event.get("kind") == "command"]
    assert len(commands) == 2
    assert [event["data"]["phase"] for event in commands] == ["started", "completed"]
    assert {event["data"]["call_id"] for event in commands} == {"child-command"}
    assert commands[0]["data"]["command"] == "pytest -q"
    assert commands[1]["data"]["output"] == "10 passed"
    images = [event for event in events if event.get("kind") == "image"]
    assert len(images) == 1
    image_path = child_workspaces[0] / "screens" / "child.png"
    assert images[0]["data"]["path"] == "screens/child.png"
    assert images[0]["data"]["filename"] == "child.png"
    assert images[0]["data"]["mime"] == "image/png"
    assert images[0]["data"]["url"].startswith(
        f"/api/workbench/main-agents/{agent['id']}/workspace-images?path="
    )
    assert images[0]["data"]["previewable"] is True
    assert "base64" not in json.dumps(events, ensure_ascii=False)

    preview = client.get(images[0]["data"]["url"])
    assert preview.status_code == 200, preview.text
    assert preview.content == png
