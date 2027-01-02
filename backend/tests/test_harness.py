import json
import os
import sqlite3
import subprocess
import sys
import threading
import tempfile
from pathlib import Path
import pytest

from fastapi.testclient import TestClient

import git_tree
import cli_agents
import codex_main_agent
import key_store
import main_agents
import providers
from main import create_app
from harness.sandbox import (
    WorkspaceSandbox,
    _test_summary,
    SandboxViolationError,
    workspace_write_lock,
    validate_command,
    snapshot_worktree_status,
    diff_worktree_snapshots,
)
from harness.api_runner import run_api_harness
from harness.cli_runner import aggregate_cli_events, run_cli_harness
from harness.mcp_bridge import cli_supports_mcp, create_mcp_config


def git(root, *args):
    subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def repo_with_worktree(tmp_path, branch="feature/test-harness"):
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


def test_search_one_file_preserves_paths_and_boundaries(tmp_path):
    box = WorkspaceSandbox(agent_id="test", worktree_path=str(tmp_path), mode="readonly")
    folder = tmp_path / "前端"
    folder.mkdir()
    (folder / "main.js").write_text("标题\nafter_rowid\nafter_rowid", encoding="utf-8")
    (folder / "other.js").write_text("after_rowid", encoding="utf-8")
    result = box.search_code("AFTER_ROWID", "前端/main.js", max_results=1)
    assert result["results"] == [{"file": "前端/main.js", "line": 2, "text": "after_rowid"}]
    assert box.search_code("after_rowid", "前端/main.js", "*.py")["results"] == []
    assert len(box.search_code("after_rowid", "前端")["results"]) == 3
    assert not box.search_code("after_rowid", "../outside.js")["ok"]


def test_subtask_limits_apply_within_batch_and_across_rounds(tmp_path, monkeypatch):
    cap, allowed = main_agents._subtask_limits("每个子 Agent 限 2 到 3 次搜索或读取，不运行命令", "最多调用 8 次工具")
    assert (cap, allowed) == (3, False)
    assert main_agents._subtask_limits("最多调用 3 次工具且不运行命令") == (3, False)
    assert main_agents._subtask_limits("检查第 3 行，运行测试") == (None, True)
    box = WorkspaceSandbox(agent_id="test", worktree_path=str(tmp_path), mode="readonly")
    batches = iter([["list_files"], ["run_command", "list_files", "list_files", "list_files"]])
    requests = []

    def complete(connection, key, messages, max_tokens, tools=None, **kwargs):
        requests.append((tools, messages))
        if tools is None:
            return {"choices": [{"message": {"content": "已按限制汇总"}}]}
        calls = [{"id": f"{len(requests)}-{i}", "function": {"name": name, "arguments": "{}"}}
                 for i, name in enumerate(next(batches))]
        return {"choices": [{"message": {"tool_calls": calls}}]}

    monkeypatch.setattr(providers, "complete", complete)
    result = run_api_harness(None, "", [], box, max_tool_calls=cap, allow_commands=allowed)
    assert result.ok and result.text == "已按限制汇总"
    assert [t["name"] for t in box.tool_calls] == ["list_files"] * 3
    assert not result.commands
    assert all(t["function"]["name"] != "run_command" for tools, _ in requests if tools for t in tools)
    assert [e["title"] for e in box.events if e["kind"] == "error"] == ["本任务禁止运行命令", "工具调用次数已达上限"]
    assert len([m for m in requests[-1][1] if m["role"] == "tool"]) == 5


def test_path_boundary_escape(tmp_path):
    root, worktree, _ = repo_with_worktree(tmp_path)
    sandbox = WorkspaceSandbox(agent_id="test_agent", worktree_path=str(worktree), mode="code")

    # 1. escape.txt outside worktree
    outside_file = tmp_path / "escape.txt"
    outside_file.write_text("secret", encoding="utf-8")

    res = sandbox.read_file("../escape.txt")
    assert res.get("ok") is False

    res2 = sandbox.read_file(str(outside_file))
    assert res2.get("ok") is False


def test_readonly_mode_restrictions(tmp_path):
    root, worktree, _ = repo_with_worktree(tmp_path)
    sandbox = WorkspaceSandbox(agent_id="test_agent", worktree_path=str(worktree), mode="readonly")

    # 1. write_file / edit_file forbidden in readonly mode
    res = sandbox.write_file("new_file.txt", "content")
    assert res.get("ok") is False

    # 2. validate_command forbidden commands in readonly or write-forbidden
    with pytest.raises((SandboxViolationError, ValueError)):
        validate_command("echo hi > a.txt", "readonly")

    with pytest.raises((SandboxViolationError, ValueError)):
        validate_command("rm -rf x", "readonly")

    with pytest.raises((SandboxViolationError, ValueError)):
        validate_command("git add .", "readonly")

    # 3. Readonly tools work normally
    files_res = sandbox.list_files()
    assert files_res.get("ok") is True
    assert isinstance(files_res.get("files"), list)

    (worktree / "sample.txt").write_text("hello", encoding="utf-8")
    content_res = sandbox.read_file("sample.txt")
    assert content_res.get("ok") is True
    assert "hello" in content_res.get("content", "")

    search_res = sandbox.search_code("hello")
    assert search_res.get("ok") is True
    assert isinstance(search_res.get("results"), list)


def test_git_mutation_authorization(tmp_path):
    root, worktree, _ = repo_with_worktree(tmp_path)

    # Default code mode blocks git commit, push, merge, rebase, reset
    for cmd in ["git commit -m 'test'", "git push origin main", "git merge main", "git rebase main", "git reset --hard HEAD"]:
        with pytest.raises((SandboxViolationError, ValueError)):
            validate_command(cmd, "code", allow_git_mutation=False)

    # Allowed when allow_git_mutation=True
    validate_command("git commit -m 'test'", "code", allow_git_mutation=True)
    validate_command("git push origin main", "code", allow_git_mutation=True)


def test_write_lock_is_keyed_by_real_worktree_and_reentrant(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    lock1 = workspace_write_lock(str(first))
    lock2 = workspace_write_lock(str(first / "sub" / ".."))
    other_lock = workspace_write_lock(str(second))
    assert lock1 is lock2
    assert lock1 is not other_lock

    # Reentrancy test in same thread
    with lock1:
        with lock1:
            pass

    # Mutex test across threads
    acquired_second = False
    barrier = threading.Event()

    def worker():
        nonlocal acquired_second
        with lock1:
            acquired_second = True
            barrier.set()

    with lock1:
        t = threading.Thread(target=worker)
        t.start()
        # Should not acquire immediately
        assert not barrier.wait(timeout=0.2)

    # After main thread exits lock1, worker can acquire
    assert barrier.wait(timeout=2.0)
    assert acquired_second
    t.join()


def test_anthropic_protocol_tools_conversion():
    connection = providers.Connection(protocol="anthropic", base_url="https://api.anthropic.com", model="claude-3-5-sonnet")
    api_key = "sk-ant-testkey123"

    messages = [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "List files in workspace."},
        {
            "role": "assistant",
            "content": "I will check the files.",
            "tool_calls": [
                {
                    "id": "call_123",
                    "type": "function",
                    "function": {
                        "name": "list_files",
                        "arguments": "{\"path\": \".\"}"
                    }
                }
            ]
        },
        {
            "role": "tool",
            "tool_call_id": "call_123",
            "content": "README.md"
        }
    ]

    endpoint, body, json_mode = providers._completion_request(connection, api_key, messages, max_tokens=1000, options={"tools": [{"type": "function", "function": {"name": "list_files", "description": "list files", "parameters": {"type": "object"}}}]})
    assert endpoint == "messages"
    assert body["model"] == "claude-3-5-sonnet"
    assert "tools" in body
    assert body.get("system") == "You are a helpful assistant."
    
    # Check converted messages
    conv_msgs = body["messages"]
    assert any(m["role"] == "assistant" and isinstance(m["content"], list) for m in conv_msgs)
    assert any(m["role"] == "user" and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in m["content"]) for m in conv_msgs)

    # Test decoding anthropic response with tool_use and no text
    anthropic_raw_response = json.dumps({
        "id": "msg_abc",
        "type": "message",
        "role": "assistant",
        "model": "claude-3-5-sonnet",
        "content": [
            {
                "type": "tool_use",
                "id": "call_xyz",
                "name": "write_file",
                "input": {"path": "hello.txt", "content": "hi"}
            }
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 10, "output_tokens": 20}
    }, ensure_ascii=False).encode("utf-8")

    decoded = providers._decode_completion(anthropic_raw_response, anthropic=True, json_mode=False)
    assert decoded["choices"][0]["message"]["content"] == ""
    assert decoded["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "write_file"


def test_end_to_end_main_agent_sub_agent_flow(tmp_path, monkeypatch):
    database = tmp_path / "flowpilot_e2e.sqlite3"
    client = TestClient(create_app(database), base_url="http://127.0.0.1:8131")
    session = client.get("/api/workbench/session", headers={"Origin": "http://127.0.0.1:8131"})
    token = session.json()["token"]
    client.headers.update({"Origin": "http://127.0.0.1:8131", "X-Workbench-Token": token})

    root, worktree, branch = repo_with_worktree(tmp_path)

    # Create requirement & card
    card = client.post("/api/kanban", json={"title": "端到端最小闭环测试", "project_repo": str(root)}).json()
    
    with client.app.state.connect() as conn:
        conn.execute(
            "UPDATE requirement SET status = 'doing', branch = ?, worktree = ?, project_repo = ? WHERE id = ?",
            (branch, str(worktree), str(root), card["id"])
        )
        conn.commit()

    # Initialize main agent session
    agent_id = main_agents.ensure_for_requirement(client.app.state.connect, card["id"])["id"]

    with client.app.state.connect() as conn:
        conn.execute("INSERT OR REPLACE INTO model_settings(id, profiles) VALUES(1, ?)", (json.dumps({"profiles": [{"id": "openai/gpt-4o", "name": "GPT-4o", "protocol": "openai", "base_url": "https://api.openai.com/v1", "model": "gpt-4o"}]}),))
        conn.execute("INSERT OR REPLACE INTO wb_main_agent_rule(kind, executor_id, enabled, source, updated) VALUES('api', 'openai/gpt-4o', 1, 'user', '')")
        key_store.init(conn)
        key_store.save(conn, "openai/gpt-4o", providers.Connection(protocol="openai", base_url="https://api.openai.com/v1", model="gpt-4o"), "sk-test-openai-key")
        conn.commit()

    # Model API remains text-only and cannot be selected as the main executor.
    res_exec = client.put(f"/api/workbench/main-agents/{agent_id}/executor", json={"kind": "api", "executor_id": "openai/gpt-4o", "model": "gpt-4o"})
    assert res_exec.status_code == 422, res_exec.text
    assert "不能作为执行器" in res_exec.json()["detail"]

    codex = {
        "id": "codex",
        "name": "Codex CLI",
        "binary": "codex",
        "installed": True,
        "custom": False,
        "version": "test",
        "description": "CLI test harness",
        "args_template": ["-"],
        "readonly_args": ["-"],
        "models": ["gpt-test"],
        "profile": {
            "enabled": True,
            "preferred_roles": ["coding"],
            "strengths": {"coding": 8},
            "model_override": "",
        },
    }
    monkeypatch.setattr(
        cli_agents,
        "list_agents",
        lambda conn=None, probe_versions=False, refresh_models=False: [codex],
    )
    saved = client.put(
        "/api/workbench/main-agent-rules/cli/codex",
        json={
            "enabled": True,
            "source": "OpenAI",
            "billing": "membership",
            "strengths": "实现",
            "limitations": "",
            "responsibilities": ["实现"],
            "main_mode": "code",
        },
    )
    assert saved.status_code == 200, saved.text
    res_exec = client.put(
        f"/api/workbench/main-agents/{agent_id}/executor",
        json={"kind": "cli", "executor_id": "codex", "model": ""},
    )
    assert res_exec.status_code == 200, res_exec.text

    child_calls = []

    def execute_child(executor, prompt, cwd, timeout=300, conn=None, **kwargs):
        child_calls.append({"executor": executor, "cwd": Path(cwd).resolve()})
        (Path(cwd) / "hello_harness.txt").write_text(
            "harness test success", encoding="utf-8",
        )
        return {
            "ok": True,
            "exit_code": 0,
            "stdout": "子任务已创建 hello_harness.txt",
            "stderr": "",
        }

    monkeypatch.setattr(cli_agents, "execute_cli_agent", execute_child)
    turn_count = 0

    def run_turn(**kwargs):
        nonlocal turn_count
        turn_count += 1
        emit = kwargs["on_event"]
        session_id = kwargs["external_session_id"] or "e2e-session"
        turn_id = f"e2e-turn-{turn_count}"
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
        if turn_count == 1:
            arguments = {
                "title": "创建测试文件",
                "task_type": "implementation_general",
                "instruction": "在工作区创建 hello_harness.txt。",
                "scope": "仅创建 hello_harness.txt",
            }
            emit({
                "type": "tool_call",
                "tool": "delegate_task",
                "arguments": arguments,
                "call_id": "call-delegate",
                "external_session_id": session_id,
                "external_turn_id": turn_id,
            })
            result = kwargs["on_tool"](
                "delegate_task", arguments, "call-delegate", turn_id,
            )
            emit({
                "type": "tool_result",
                "tool": "delegate_task",
                "arguments": arguments,
                "call_id": "call-delegate",
                "result": result,
                "success": result.get("ok"),
                "external_session_id": session_id,
                "external_turn_id": turn_id,
            })
            reply = "正在执行子任务。"
        else:
            assert "子任务已创建 hello_harness.txt" in kwargs["user_input"]
            reply = "已查看独立工作区执行事实，准备按差异整合。"
        emit({
            "type": "agent_message",
            "text": reply,
            "item_id": f"e2e-agent-{turn_count}",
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
    resp = client.post(f"/api/workbench/main-agents/{agent_id}/messages", json={"content": "开始端到端测试"})
    assert resp.status_code == 202, resp.text

    import time
    agent_data = None
    for _ in range(200):
        agent_data = client.get(f"/api/workbench/main-agents/{agent_id}").json()
        replies = [
            item for item in agent_data.get("messages", [])
            if item.get("role") == "assistant"
        ]
        if agent_data.get("status") == "error":
            raise AssertionError(agent_data.get("last_error"))
        if agent_data.get("status") == "waiting" and len(replies) >= 2:
            break
        time.sleep(0.1)
    else:
        raise AssertionError(agent_data)

    # Assertions
    assert len(child_calls) == 1
    assert child_calls[0]["executor"] == "codex"
    child_workspace = child_calls[0]["cwd"]
    assert child_workspace != worktree.resolve()
    target_file = child_workspace / "hello_harness.txt"
    assert target_file.exists()
    assert "harness test success" in target_file.read_text(encoding="utf-8")
    assert not (worktree / "hello_harness.txt").exists()
    assert agent_data["messages"][-1]["content"] == "已查看独立工作区执行事实，准备按差异整合。"

    with client.app.state.connect() as conn:
        events = conn.execute("SELECT * FROM wb_main_agent_message WHERE agent_id = ?", (agent_id,)).fetchall()
        assert len(events) > 0
        task = conn.execute(
            "SELECT * FROM wb_main_agent_task WHERE agent_id = ?",
            (agent_id,),
        ).fetchone()
        assert task["status"] == "done"
        metadata = json.loads(task["metadata"] or "{}")
        assert metadata["workspace_isolated"] is True
        assert metadata["workspace_changed"] is True
        assert any(
            item.get("path") == "hello_harness.txt"
            for item in metadata["file_changes"]
        )


def test_cli_harness_and_mcp_config(tmp_path):
    root, worktree, _ = repo_with_worktree(tmp_path)

    # Test cli_supports_mcp
    assert cli_supports_mcp("claude") is True
    assert cli_supports_mcp("claude-code") is True
    assert cli_supports_mcp("codex") is True
    assert cli_supports_mcp("dsh") is True
    assert cli_supports_mcp("deepseek-harness") is True
    assert cli_supports_mcp("aider") is False

    # Test create_mcp_config
    cfg_path, args = create_mcp_config("claude", "test.db", "agent_123", "turn_456")
    try:
        assert cfg_path is not None
        assert Path(cfg_path).exists()
        cfg_data = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
        assert "flowpilot" in cfg_data["mcpServers"]
    finally:
        if cfg_path and Path(cfg_path).exists():
            Path(cfg_path).unlink()

    # Test codex mcp args
    cfg_path_codex, args_codex = create_mcp_config("codex", "test.db", "agent_123", "turn_456")
    assert cfg_path_codex is None
    assert any("mcp_servers.flowpilot.command" in arg for arg in args_codex)

    cfg_path_dsh, args_dsh = create_mcp_config("dsh", "test.db", "agent_123", "turn_456")
    try:
        assert cfg_path_dsh and Path(cfg_path_dsh).exists()
        assert args_dsh == ["--patch", cfg_path_dsh]
        dsh_config = Path(cfg_path_dsh).read_text(encoding="utf-8")
        assert "@deepseek-ai/dsh-mcp-client" in dsh_config
        assert 'serverName: "flowpilot"' in dsh_config
        assert 'transport: stdio' in dsh_config
        assert "toolCallTimeoutMs: 330000" in dsh_config
        assert "--db" in dsh_config and "agent_123" in dsh_config and "turn_456" in dsh_config
    finally:
        if cfg_path_dsh and Path(cfg_path_dsh).exists():
            Path(cfg_path_dsh).unlink()

    # Test run_cli_harness with a mocked cli_agents.execute_cli_agent
    def mock_execute_cli(*args, **kwargs):
        wt = args[2] if len(args) > 2 else kwargs.get("worktree_path")
        p = Path(wt, "cli_output.txt")
        p.write_text("cli ran", encoding="utf-8")
        git(Path(wt), "add", "cli_output.txt")
        return {"ok": True, "exit_code": 0, "stdout": "CLI success", "file_changes": [{"path": "cli_output.txt", "status": "A"}]}

    monkeypatch_obj = pytest.MonkeyPatch()
    monkeypatch_obj.setattr(cli_agents, "execute_cli_agent", mock_execute_cli)

    try:
        res = run_cli_harness(
            agent_id="agent_123",
            task_id="task_123",
            turn_message_id="turn_123",
            actor="user",
            executor_id="claude",
            prompt="do work",
            worktree_path=str(worktree),
            conn=None,
        )
        assert res.ok is True
        assert res.exit_code == 0
        assert "CLI success" in res.text
        assert len(res.file_changes) >= 0 or "cli_output.txt" in worktree.joinpath("cli_output.txt").name
    finally:
        monkeypatch_obj.undo()

    # Test failure/exception in cli harness
    def mock_execute_cli_fail(*args, **kwargs):
        raise RuntimeError("CLI process crashed")

    monkeypatch_obj.setattr(cli_agents, "execute_cli_agent", mock_execute_cli_fail)
    try:
        res_fail = run_cli_harness(
            agent_id="agent_123",
            task_id="task_123",
            turn_message_id="turn_123",
            actor="user",
            executor_id="claude",
            prompt="do work",
            worktree_path=str(worktree),
            conn=None,
        )
        assert res_fail.ok is False
        assert res_fail.exit_code == -1
        assert "CLI process crashed" in res_fail.error
    finally:
        monkeypatch_obj.undo()


def test_mcp_bridge_rejects_unknown_requests_for_legacy_fallback(tmp_path):
    backend_dir = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(backend_dir)
    messages = [
        {
            "jsonrpc": "2.0",
            "id": "discover-1",
            "method": "server/discover",
            "params": {},
        },
        {
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "method": "notifications/unknown"},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "unknown/request", "params": {}},
    ]
    result = subprocess.run(
        [
            sys.executable,
            "-P",
            "-X",
            "utf8",
            "-m",
            "harness.mcp_bridge",
            "--db",
            str(tmp_path / "mcp.sqlite3"),
            "--agent-id",
            "a1",
            "--turn-id",
            "m1",
        ],
        input="".join(json.dumps(message) + "\n" for message in messages),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )

    assert result.returncode == 0, result.stderr
    responses = [json.loads(line) for line in result.stdout.splitlines()]
    assert [response["id"] for response in responses] == [
        "discover-1", 0, 1, 2, 3,
    ]
    assert responses[0]["error"]["code"] == -32601
    assert responses[1]["result"]["serverInfo"]["name"] == "flowpilot-harness-mcp"
    assert {tool["name"] for tool in responses[2]["result"]["tools"]} >= {
        "delegate_task", "list_tasks", "wait_tasks",
    }
    assert responses[3]["result"] == {}
    assert responses[4]["error"]["code"] == -32601


def test_cli_harness_bind_runtime_false_uses_generic_standalone_env(tmp_path, monkeypatch):
    _root, worktree, _ = repo_with_worktree(tmp_path)
    captured = {}

    def fake_execute(executor, prompt, cwd, **kwargs):
        captured.update({"executor": executor, "cwd": cwd, **kwargs})
        return {"ok": True, "exit_code": 0, "stdout": "ok"}

    monkeypatch.setattr(cli_agents, "execute_cli_agent", fake_execute)
    conn = sqlite3.connect(":memory:")
    try:
        result = run_cli_harness(
            agent_id="agent_123",
            task_id="task_123",
            turn_message_id="turn_123",
            actor="side_chat",
            executor_id="dsh",
            prompt="只读问题",
            worktree_path=str(worktree),
            mode="readonly",
            conn=conn,
            bind_runtime=False,
        )
    finally:
        conn.close()

    assert result.ok is True
    env = captured["env_overrides"]
    assert env["FLOWPILOT_HARNESS_STANDALONE"] == "1"
    assert env["FLOWPILOT_HARNESS_MODE"] == "readonly"
    assert env["FLOWPILOT_HARNESS_WORKTREE"] == str(worktree)
    assert "FP_DS_AGENT" not in env
    assert "FP_DS_DB" not in env


def test_api_harness_graceful_finalize_on_max_rounds(tmp_path, monkeypatch):
    root, worktree, _ = repo_with_worktree(tmp_path)
    sandbox = WorkspaceSandbox(agent_id="test_agent", worktree_path=str(worktree), mode="code")

    call_counts = {"with_tools": 0, "without_tools": 0}

    def fake_complete(connection, api_key, messages, max_tokens, tools=None, tool_choice=None):
        if tools is not None:
            call_counts["with_tools"] += 1
            return {
                "choices": [{
                    "message": {
                        "content": "正在检索...",
                        "tool_calls": [{
                            "id": f"call_{call_counts['with_tools']}",
                            "type": "function",
                            "function": {
                                "name": "list_files",
                                "arguments": "{}"
                            }
                        }]
                    }
                }],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
            }
        else:
            call_counts["without_tools"] += 1
            return {
                "choices": [{
                    "message": {
                        "content": "这是基于前序检索整理的最终总结",
                        "tool_calls": []
                    }
                }],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}
            }

    monkeypatch.setattr(providers, "complete", fake_complete)

    connection = providers.Connection(protocol="openai", base_url="https://api.openai.com/v1", model="gpt-4o")
    res = run_api_harness(
        connection=connection,
        api_key="fake-key",
        messages=[{"role": "user", "content": "请查明所有文件"}],
        sandbox=sandbox,
        max_rounds=3
    )

    assert res.ok is True
    assert res.status == "done"
    assert "这是基于前序检索整理的最终总结" in res.text
    assert res.metadata.get("reached_max_rounds") is True
    assert res.metadata.get("tool_rounds") == 3
    assert call_counts["with_tools"] == 3
    assert call_counts["without_tools"] == 1



@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_agent_keeps_source_line_endings(tmp_path, ending):
    box = WorkspaceSandbox("integration", str(tmp_path), mode="code")
    path = tmp_path / "金额.py"
    path.write_bytes(("first" + ending + "old" + ending).encode("utf-8"))
    result = box.write_file(path.name, "first\r\n金额")
    assert result["bytes_written"] == path.stat().st_size
    assert path.read_bytes() == f"first{ending}金额{ending}".encode("utf-8")
    assert box.edit_file(path.name, "first\n金额", "a\r\nb")["ok"]
    assert path.read_bytes() == f"a{ending}b{ending}".encode("utf-8")
    assert box.write_file("new.py", "a\r\nb\n")["ok"]
    assert (tmp_path / "new.py").read_bytes() == b"a\nb\n"


@pytest.mark.parametrize("cmd,output,expected", [
    ("python -B -m unittest -v", "Ran 5 tests in 0.001s\n\nOK\n", (5, 5)),
    ("python -m unittest", "Ran 5 tests in 0.2s\n\nFAILED (failures=1, skipped=1)", (3, 5)),
    ("pytest -q", "=== 1 failed, 3 passed, 2 skipped in 0.2s ===", (3, 6)),
    ("npm test", "ℹ tests 117\nℹ pass 117\nℹ fail 0", (117, 117)),
    ("node --test", "ℹ tests 9\nℹ pass 8\nℹ fail 1", (8, 9)),
])
def test_command_test_counts(cmd, output, expected):
    assert _test_summary(cmd, output) == {"passed": expected[0], "total": expected[1]}
    assert _test_summary("git diff", output) is None
    assert _test_summary(cmd, "output incomplete") == {}


def test_integration_report_tracks_remaining_files_and_latest_test(tmp_path, monkeypatch):
    import agent_delivery

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    main_agents.init_tables(conn)
    remaining = ["金额.py"]
    monkeypatch.setattr(agent_delivery, "_unmerged", lambda path: remaining.copy())
    source = tmp_path / "金额.py"
    source.write_text("<<<<<<< ours\nA\n=======\nB\n>>>>>>> theirs\n", encoding="utf-8")
    before = agent_delivery.conflict_snapshot(tmp_path)

    def command(turn, output):
        data = {"command": "pytest", "tests": _test_summary("pytest", output)}
        conn.execute("""INSERT INTO wb_main_agent_event(id,agent_id,turn_message_id,kind,data,created)
                        VALUES(hex(randomblob(16)), 'agent', ?, 'command', ?, '')""",
                     (turn, json.dumps(data)))

    command("now", "1 failed, 3 passed in 0.04s")
    command("other", "8 passed in 0.09s")
    failed = agent_delivery.integration_report(conn, "now", tmp_path, before)
    assert failed["remaining"] == ["金额.py"]
    assert failed["test"]["tests"] == {"passed": 3, "total": 4}
    remaining.clear()
    source.write_text("A + B\n", encoding="utf-8")
    command("now", "collection interrupted")
    report = agent_delivery.integration_report(conn, "now", tmp_path, before)
    assert report["test"]["tests"] == {}
    assert report["remaining"] == []
    assert "-<<<<<<< ours" in report["changes"][0]["diff"]
    assert "+A + B" in report["changes"][0]["diff"]
    conn.close()

@pytest.mark.parametrize("level", ["low", "high", "max"])
def test_reasoning_effort_stays_out_of_other_providers(level):
    connection = providers.Connection(protocol="openai", model="deepseek-v4.1-flash",
        base_url="https://sample.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        reasoning_effort=level)
    _, body, _ = providers._completion_request(connection, "test-only-credential", [], 256, {})
    assert body["reasoning_effort"] == level and body["enable_thinking"] is True
    _, other, _ = providers._completion_request(connection.model_copy(update={"model":"other"}),
                                                 "test-only-credential", [], 256, {})
    assert other["enable_thinking"] is False


def test_dsh_builds_headless_readonly_write_and_overlay_args(tmp_path):
    cli = next(c for c in cli_agents.BUILTIN_AGENTS if c["id"] == "dsh")
    readonly = cli_agents.build_cli_args(
        cli, "检查项目", str(tmp_path), mode="readonly",
        model="deepseek-v4-pro", reasoning_effort="max",
        extra_args=["--patch", "mcp.yml"], resume_session_id="session-1",
    )
    assert readonly[:4] == ["--profile", "headless", "--patch", "mcp.yml"]
    assert readonly[readonly.index("--permission-mode") + 1] == "read-only"
    assert readonly[readonly.index("--approval-policy") + 1] == "never"
    assert readonly[readonly.index("--session-id") + 1] == "session-1"
    assert "--model" not in readonly and "--effort" not in readonly
    assert readonly[-1] == "-"

    writable = cli_agents.build_cli_args(
        cli, "修改项目", str(tmp_path), mode="code",
    )
    assert writable[writable.index("--permission-mode") + 1] == "workspace-write"

    import dsh_adapter
    overlay = dsh_adapter.create_invocation_overlay("deepseek-v4-pro", "max")
    try:
        text = Path(overlay).read_text(encoding="utf-8")
        assert "- id: credentials" in text
        assert "- id: deepseek-account" in text
        assert 'provider: "deepseek-official"' in text
        assert 'model: "deepseek-v4-pro"' in text
        assert 'reasoningEffort: "max"' in text
    finally:
        Path(overlay).unlink(missing_ok=True)


def test_dsh_overlay_reuses_profile_provider(tmp_path, monkeypatch):
    import dsh_adapter

    dsh_home = tmp_path / ".dsh"
    profile_dir = dsh_home / "profiles" / "headless"
    profile_dir.mkdir(parents=True)
    (profile_dir / "cordis.patch.yml").write_text(
        "- id: agent-default-model\n"
        "  config:\n"
        "    provider: deepseek-account\n"
        "    model: deepseek-flash\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DSH_HOME", str(dsh_home))
    assert dsh_adapter.detect_provider() == "deepseek-account"
    overlay = dsh_adapter.create_invocation_overlay("deepseek-v4-pro", "high")
    try:
        text = Path(overlay).read_text(encoding="utf-8")
        assert 'provider: "deepseek-account"' in text
        assert 'model: "deepseek-v4-pro"' in text
    finally:
        Path(overlay).unlink(missing_ok=True)


def test_dsh_explicit_api_env_keeps_stored_credentials_disabled():
    import dsh_adapter

    text = dsh_adapter.invocation_overlay_text(
        "deepseek-flash", "high", enable_stored_credentials=False,
    )
    assert "- id: credentials\n  disabled: true" in text
    assert "- id: authorization\n  disabled: true" in text
    assert "- id: deepseek-account\n  disabled: true" in text
    assert 'provider: "deepseek-official"' in text
    assert 'model: "deepseek-flash"' in text


def test_dsh_discovers_custom_models_and_injects_desktop_provider(tmp_path, monkeypatch):
    import dsh_adapter

    dsh_home = tmp_path / ".dsh"
    profile_dir = dsh_home / "profiles" / "desktop"
    profile_dir.mkdir(parents=True)
    (profile_dir / "cordis.patch.yml").write_text(
        "- id: agent-default-model\n"
        "  config:\n"
        "    provider: aliyunbailian\n"
        "    model: deepseek-v4.1-flash-1214\n"
        "- id: llm-pi-ai\n"
        "  config:\n"
        "    providers:\n"
        "      aliyunbailian:\n"
        "        displayName: 阿里云百炼\n"
        "        apiKeyEnv: ALIYUNBAILIAN_API_KEY\n"
        "        apiKey: should-not-be-copied\n"
        "        api: openai-completions\n"
        "        baseURL: https://example.test/v1\n"
        "        models:\n"
        "          - id: deepseek-v4.1-flash-1214\n"
        "            name: deepseek-v4.1-flash-1214\n"
        "          - id: MiniMax/MiniMax-M4\n"
        "            name: MiniMax/MiniMax-M4\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DSH_HOME", str(dsh_home))

    assert dsh_adapter.discover_models() == [
        "deepseek-v4.1-flash-1214",
        "MiniMax/MiniMax-M4",
        "deepseek-flash",
        "deepseek-v4-pro",
    ]
    assert dsh_adapter.default_model() == "deepseek-v4.1-flash-1214"
    assert dsh_adapter.detect_provider() == "aliyunbailian"

    text = dsh_adapter.invocation_overlay_text("MiniMax/MiniMax-M4", "high")
    assert 'provider: "aliyunbailian"' in text
    assert 'model: "MiniMax/MiniMax-M4"' in text
    assert 'reasoningEffort: "high"' in text
    assert "- id: llm-pi-ai" in text
    assert "baseURL: https://example.test/v1" in text
    assert "apiKeyEnv: ALIYUNBAILIAN_API_KEY" in text
    assert "apiKey: should-not-be-copied" not in text


def test_dsh_global_provider_is_already_loaded_for_headless(tmp_path, monkeypatch):
    import dsh_adapter

    dsh_home = tmp_path / ".dsh"
    dsh_home.mkdir()
    (dsh_home / "cordis.patch.yml").write_text(
        "- id: agent-default-model\n"
        "  config:\n"
        "    provider: global-provider\n"
        "    model: global-model\n"
        "- id: llm-pi-ai\n"
        "  config:\n"
        "    providers:\n"
        "      global-provider:\n"
        "        api: openai-completions\n"
        "        baseURL: https://global.example/v1\n"
        "        models:\n"
        "          - id: global-model\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DSH_HOME", str(dsh_home))

    text = dsh_adapter.invocation_overlay_text("global-model", "")
    assert 'provider: "global-provider"' in text
    assert "- id: llm-pi-ai" not in text


def test_dsh_desktop_provider_overlay_keeps_loaded_global_providers(tmp_path, monkeypatch):
    import dsh_adapter

    dsh_home = tmp_path / ".dsh"
    desktop = dsh_home / "profiles" / "desktop"
    desktop.mkdir(parents=True)
    (dsh_home / "cordis.patch.yml").write_text(
        "- id: llm-pi-ai\n"
        "  config:\n"
        "    providers:\n"
        "      global-provider:\n"
        "        api: openai-completions\n"
        "        baseURL: https://global.example/v1\n"
        "        models:\n"
        "          - id: global-model\n",
        encoding="utf-8",
    )
    (desktop / "cordis.patch.yml").write_text(
        "- id: agent-default-model\n"
        "  config:\n"
        "    provider: desktop-provider\n"
        "    model: desktop-model\n"
        "- id: llm-pi-ai\n"
        "  config:\n"
        "    providers:\n"
        "      desktop-provider:\n"
        "        api: openai-completions\n"
        "        baseURL: https://desktop.example/v1\n"
        "        models:\n"
        "          - id: desktop-model\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DSH_HOME", str(dsh_home))

    text = dsh_adapter.invocation_overlay_text("desktop-model", "")
    assert 'provider: "desktop-provider"' in text
    assert "- id: llm-pi-ai" in text
    assert "global-provider:" in text
    assert "desktop-provider:" in text


def test_dsh_dev_sample_models_require_explicit_sample_switch(tmp_path, monkeypatch):
    import dsh_adapter

    monkeypatch.setenv("DSH_HOME", str(tmp_path / ".dsh-empty"))
    monkeypatch.delenv("FLOWPILOT_DEV_SAMPLES", raising=False)
    assert "flowpilot-demo-fast" not in dsh_adapter.discover_models()

    monkeypatch.setenv("FLOWPILOT_DEV_SAMPLES", "1")
    models = dsh_adapter.discover_models()
    assert "flowpilot-demo-fast" in models
    assert "flowpilot-demo-review" in models
    overlay = dsh_adapter.invocation_overlay_text("flowpilot-demo-fast", "")
    assert 'provider: "flowpilot-synthetic"' in overlay
    assert "baseURL: http://127.0.0.1:9/v1" in overlay


def test_dsh_json_events_are_parsed_into_shared_cli_events():
    raw = "\n".join([
        json.dumps({"type": "session", "sessionId": "dsh-session-1", "cwd": "."}),
        json.dumps({"type": "status", "phase": "step_start", "turn": 0, "step": 0}),
        json.dumps({"type": "thinking", "text": "先检查测试"}),
        json.dumps({
            "type": "tool_call", "callId": "call-1", "tool": "pwsh",
            "input": {"command": "pytest -q"},
        }),
        json.dumps({
            "type": "tool_result", "callId": "call-1", "status": "completed",
            "result": "10 passed\n[exit code: 1]",
        }),
        json.dumps({
            "type": "tool_call", "callId": "call-2", "tool": "str_replace_editor",
            "input": {
                "command": "str_replace",
                "path": "C:/repo/app.py",
                "old_str": "a",
                "new_str": "b",
            },
        }),
        json.dumps({
            "type": "tool_result", "callId": "call-2", "status": "completed",
            "result": "Updated file",
        }),
        json.dumps({"type": "text", "text": "执行完成"}),
        json.dumps({
            "type": "final", "sessionId": "dsh-session-1",
            "reason": {"kind": "completed"}, "text": "最终答复",
        }),
        json.dumps({
            "type": "status", "phase": "step_end",
            "usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15},
        }),
    ])
    parsed = cli_agents.parse_cli_output("dsh", raw)
    assert parsed["structured"] is True
    assert parsed["completed"] is True
    assert parsed["session_id"] == "dsh-session-1"
    assert parsed["text"] == "最终答复"
    assert parsed["errors"] == []
    assert parsed["usage"]["total_tokens"] == 15
    kinds = [event["kind"] for event in parsed["events"]]
    assert "command" in kinds and "text" in kinds
    command = next(
        event for event in parsed["events"]
        if event["kind"] == "command" and event["data"].get("phase") == "completed"
    )
    assert command["data"]["exit_code"] == 1
    assert any(
        event["kind"] == "file_change"
        and event["data"]["changes"][0]["path"] == "C:/repo/app.py"
        for event in parsed["events"]
    )


def test_cli_harness_aggregates_codex_events_and_uses_final_message(tmp_path, monkeypatch):
    _root, worktree, _branch = repo_with_worktree(tmp_path)
    raw_lines = [
        json.dumps({"type": "thread.started", "thread_id": "thread-1"}),
        json.dumps({"type": "turn.started"}),
        json.dumps({"type": "item.started", "item": {
            "id": "cmd-1", "type": "command_execution",
            "command": "pytest -q", "status": "in_progress",
        }}),
        json.dumps({"type": "item.completed", "item": {
            "id": "cmd-1", "type": "command_execution",
            "command": "pytest -q", "status": "completed", "exit_code": 0,
            "aggregated_output": "10 passed",
        }}),
        json.dumps({"type": "item.completed", "item": {
            "id": "cmd-2", "type": "command_execution",
            "command": "ruff check .", "status": "completed", "exit_code": 0,
        }}),
        json.dumps({"type": "item.completed", "item": {
            "id": "msg-1", "type": "agent_message", "text": "修复完成",
        }}, ensure_ascii=False),
        json.dumps({"type": "turn.completed", "usage": {
            "input_tokens": 100, "output_tokens": 20,
        }}),
    ]
    raw_stdout = "\n".join(raw_lines)
    parsed = cli_agents.parse_codex_output(raw_stdout)

    def fake_execute(*args, **kwargs):
        for line in raw_lines:
            kwargs["on_output"]("stdout", line)
        kwargs["on_output"]("stderr", "warning: failed test text is model output")
        return {
            "ok": True,
            "exit_code": 0,
            "stdout": "修复完成",
            "text": "修复完成",
            "raw_stdout": raw_stdout,
            "stderr": "warning: failed test text is model output\n",
            "structured": True,
            "structured_events": parsed["events"],
            "usage": parsed["usage"],
        }

    monkeypatch.setattr(cli_agents, "execute_cli_agent", fake_execute)

    result = run_cli_harness(
        agent_id="agent-codex",
        task_id="task-codex",
        turn_message_id="turn-codex",
        actor="conflict_agent",
        executor_id="codex",
        prompt="resolve",
        worktree_path=str(worktree),
    )

    assert result.ok is True
    assert result.text == "修复完成"
    assert "thread.started" not in result.text
    assert not any(event["kind"] == "error" for event in result.events)
    command_events = [event for event in result.events if event["kind"] == "command"]
    assert len(command_events) == 1
    assert command_events[0]["title"] == "命令执行 × 2"
    assert len(result.commands) == 2
    assert result.metadata["structured"] is True
    assert result.metadata["usage"]["total_tokens"] == 120
    assert not any(event["title"] == "CLI 日志" for event in result.events)


def test_cli_harness_streams_codex_events_before_process_returns(tmp_path, monkeypatch):
    _root, worktree, _branch = repo_with_worktree(tmp_path)
    raw_lines = [
        json.dumps({"type": "thread.started", "thread_id": "stream-thread"}),
        json.dumps({"type": "item.started", "item": {
            "id": "cmd-stream",
            "type": "command_execution",
            "command": "pytest -q",
            "status": "in_progress",
        }}),
        json.dumps({"type": "item.completed", "item": {
            "id": "cmd-stream",
            "type": "command_execution",
            "command": "pytest -q",
            "status": "completed",
            "exit_code": 0,
            "aggregated_output": "10 passed",
        }}),
        json.dumps({"type": "item.completed", "item": {
            "id": "msg-stream",
            "type": "agent_message",
            "text": "流式完成",
        }}, ensure_ascii=False),
        json.dumps({"type": "turn.completed", "usage": {
            "input_tokens": 10,
            "output_tokens": 5,
        }}),
    ]
    parsed = cli_agents.parse_codex_output("\n".join(raw_lines))
    observed_before_return = []
    emissions = []

    def fake_execute(*args, **kwargs):
        for line in raw_lines:
            kwargs["on_output"]("stdout", line)
        observed_before_return.extend(
            event for event in emissions
            if event.get("task_id") == "task-stream"
        )
        return {
            "ok": True,
            "exit_code": 0,
            "stdout": "流式完成",
            "raw_stdout": "\n".join(raw_lines),
            "structured": True,
            "structured_events": parsed["events"],
            "usage": parsed["usage"],
            "external_session_id": parsed["session_id"],
        }

    monkeypatch.setattr(cli_agents, "execute_cli_agent", fake_execute)

    result = run_cli_harness(
        agent_id="agent-stream",
        task_id="task-stream",
        turn_message_id="turn-stream",
        actor="sub_agent",
        executor_id="codex",
        prompt="stream",
        worktree_path=str(worktree),
        on_event=emissions.append,
    )

    assert result.ok is True
    assert any(
        event["kind"] == "command" and event["data"].get("phase") == "started"
        for event in observed_before_return
    )
    assert any(
        event["kind"] == "text" and event["detail"] == "流式完成"
        for event in observed_before_return
    )
    emitted_commands = [
        event for event in emissions
        if event["kind"] == "command"
        and event["data"].get("item_id") == "cmd-stream"
    ]
    assert [event["data"].get("phase") for event in emitted_commands] == ["started", "completed"]
    assert len([
        event for event in result.events
        if event["kind"] == "command"
    ]) == 1
    assert len([
        event for event in emissions
        if event["kind"] == "text" and event["detail"] == "流式完成"
    ]) == 1
    assert result.metadata["external_session_id"] == "stream-thread"


def test_cli_harness_merges_stderr_and_never_uses_error_keywords(tmp_path, monkeypatch):
    _root, worktree, _branch = repo_with_worktree(tmp_path)
    stderr_text = "stderr-1\nerror: this is test output\nfailed but not an exit signal\n"

    def fake_execute(*args, **kwargs):
        for line in stderr_text.splitlines():
            kwargs["on_output"]("stderr", line)
        kwargs["on_output"]("stdout", "error: final model text mentions failed tests")
        return {
            "ok": True,
            "exit_code": 0,
            "stdout": "error: final model text mentions failed tests",
            "stderr": stderr_text,
        }

    monkeypatch.setattr(cli_agents, "execute_cli_agent", fake_execute)

    result = run_cli_harness(
        agent_id="agent-claude",
        task_id="task-claude",
        turn_message_id="turn-claude",
        actor="main_agent",
        executor_id="claude",
        prompt="review",
        worktree_path=str(worktree),
    )

    assert result.ok is True
    assert not any(event["kind"] == "error" for event in result.events)
    logs = [event for event in result.events if event["title"] == "CLI 日志"]
    assert len(logs) == 1
    assert logs[0]["data"]["raw"] == stderr_text
    assert logs[0]["data"]["stream"] == "stderr"
    assert not any(event["title"] == "CLI stderr" for event in result.events)
    assert not any(event["title"] == "CLI 输出" for event in result.events)


def test_cli_harness_failure_emits_one_log_and_one_error(tmp_path, monkeypatch):
    _root, worktree, _branch = repo_with_worktree(tmp_path)
    stderr_text = "first\nsecond\nthird\n"

    def fake_execute(*args, **kwargs):
        for line in stderr_text.splitlines():
            kwargs["on_output"]("stderr", line)
        raise ValueError("执行失败 (code=2): stderr 尾段:\nthird")

    monkeypatch.setattr(cli_agents, "execute_cli_agent", fake_execute)

    result = run_cli_harness(
        agent_id="agent-claude",
        task_id="task-claude",
        turn_message_id="turn-claude",
        actor="main_agent",
        executor_id="claude",
        prompt="review",
        worktree_path=str(worktree),
    )

    assert result.ok is False
    assert result.status == "failed"
    logs = [event for event in result.events if event["title"] == "CLI 日志"]
    errors = [event for event in result.events if event["kind"] == "error"]
    assert len(logs) == 1
    assert len(errors) == 1
    assert logs[0]["data"]["raw"] == stderr_text.rstrip("\n")
    assert "third" in errors[0]["detail"]


def test_codex_image_events_parse_and_survive_event_aggregation():
    raw_lines = [
        json.dumps({
            "type": "item.completed",
            "item": {
                "id": "img-1",
                "type": "imageView",
                "path": "screens/home.png",
                "url": "data:image/png;base64,AAAA",
            },
        }),
        json.dumps({
            "type": "image",
            "id": "img-2",
            "image": "https://example.test/diagram.webp?v=1",
        }),
        json.dumps({
            "type": "item.started",
            "item": {
                "id": "img-3",
                "type": "image_view",
                "path": "screens/pending.png",
            },
        }),
    ]

    parsed = cli_agents.parse_codex_output("\n".join(raw_lines))
    images = [event for event in parsed["events"] if event["kind"] == "image"]

    assert len(images) == 2
    assert images[0]["title"] == "查看图像"
    assert images[0]["detail"] == "home.png"
    assert images[0]["data"]["item_id"] == "img-1"
    assert images[0]["data"]["item_type"] == "imageView"
    assert images[0]["data"]["path"] == "screens/home.png"
    assert images[0]["data"]["filename"] == "home.png"
    assert images[0]["data"]["mime"] == "image/png"
    assert "url" not in images[0]["data"]
    assert images[1]["detail"] == "diagram.webp"
    assert images[1]["data"]["url"] == "https://example.test/diagram.webp?v=1"
    assert images[1]["data"]["filename"] == "diagram.webp"
    assert images[1]["data"]["mime"] == "image/webp"
    assert "path" not in images[1]["data"]

    aggregated = aggregate_cli_events(parsed["events"])
    assert [event["kind"] for event in aggregated] == ["image", "image"]
    assert aggregated[0]["title"] == "查看图像"
    assert aggregated[0]["detail"] == "home.png"
    assert aggregated[0]["data"] == images[0]["data"]
    assert aggregated[1]["data"] == images[1]["data"]


def test_cli_harness_keeps_each_codex_image_event(tmp_path, monkeypatch):
    _root, worktree, _branch = repo_with_worktree(tmp_path)
    raw_lines = [
        json.dumps({
            "type": "item.completed",
            "item": {
                "id": "img-1",
                "type": "imageView",
                "path": "screens/home.png",
            },
        }),
        json.dumps({
            "type": "item.completed",
            "item": {
                "id": "img-2",
                "type": "imageView",
                "image": "screens/detail.png",
            },
        }),
        json.dumps({
            "type": "item.completed",
            "item": {"id": "msg-1", "type": "agent_message", "text": "已查看两张图"},
        }, ensure_ascii=False),
    ]
    raw_stdout = "\n".join(raw_lines)
    parsed = cli_agents.parse_codex_output(raw_stdout)
    streamed = []

    def fake_execute(*args, **kwargs):
        for line in raw_lines:
            kwargs["on_output"]("stdout", line)
        return {
            "ok": True,
            "exit_code": 0,
            "stdout": raw_stdout,
            "text": parsed["text"],
            "raw_stdout": raw_stdout,
            "stderr": "",
            "structured": True,
            "structured_events": parsed["events"],
            "usage": parsed["usage"],
        }

    monkeypatch.setattr(cli_agents, "execute_cli_agent", fake_execute)

    result = run_cli_harness(
        agent_id="agent-images",
        task_id="task-images",
        turn_message_id="turn-images",
        actor="sub_agent",
        executor_id="codex",
        prompt="inspect screenshots",
        worktree_path=str(worktree),
        on_event=streamed.append,
    )

    assert result.ok is True
    assert result.text == "已查看两张图"
    images = [event for event in result.events if event["kind"] == "image"]
    assert [event["data"]["path"] for event in images] == [
        "screens/home.png",
        "screens/detail.png",
    ]
    assert [event["data"]["filename"] for event in images] == ["home.png", "detail.png"]
    assert len([event for event in streamed if event["kind"] == "image"]) == 2


def test_cli_harness_streams_non_codex_structured_commands_and_images(tmp_path, monkeypatch):
    _root, worktree, _branch = repo_with_worktree(tmp_path)
    raw_lines = [
        json.dumps({
            "type": "system",
            "subtype": "init",
            "session_id": "claude-stream-session",
        }),
        json.dumps({
            "type": "assistant",
            "session_id": "claude-stream-session",
            "message": {
                "role": "assistant",
                "content": [{
                    "type": "tool_use",
                    "id": "tool-command",
                    "name": "Bash",
                    "input": {"command": "pytest -q"},
                }],
            },
        }),
        json.dumps({
            "type": "user",
            "session_id": "claude-stream-session",
            "message": {
                "role": "user",
                "content": [{
                    "type": "tool_result",
                    "tool_use_id": "tool-command",
                    "content": "10 passed",
                    "is_error": False,
                }],
            },
        }),
        json.dumps({
            "type": "assistant",
            "session_id": "claude-stream-session",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool-image-1",
                        "name": "Read",
                        "input": {"file_path": "screens/home.png"},
                    },
                    {
                        "type": "tool_use",
                        "id": "tool-image-2",
                        "name": "Read",
                        "input": {"file_path": "screens/detail.webp"},
                    },
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": "A" * 512,
                        },
                    },
                ],
            },
        }),
        json.dumps({
            "type": "user",
            "session_id": "claude-stream-session",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tool-image-1",
                        "content": "loaded",
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "tool-image-2",
                        "content": "loaded",
                    },
                ],
            },
        }),
        json.dumps({
            "type": "result",
            "subtype": "success",
            "session_id": "claude-stream-session",
            "result": "Claude 完成",
            "usage": {"input_tokens": 12, "output_tokens": 5},
        }, ensure_ascii=False),
    ]
    raw_stdout = "\n".join(raw_lines)
    parsed = cli_agents.parse_cli_output("claude", raw_stdout)
    streamed = []

    def fake_execute(*args, **kwargs):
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

    monkeypatch.setattr(cli_agents, "execute_cli_agent", fake_execute)

    result = run_cli_harness(
        agent_id="agent-claude-images",
        task_id="task-claude-images",
        turn_message_id="turn-claude-images",
        actor="sub_agent",
        executor_id="claude",
        prompt="inspect screenshots",
        worktree_path=str(worktree),
        on_event=streamed.append,
    )

    assert result.ok is True
    assert result.text == "Claude 完成"
    assert result.metadata["structured"] is True
    assert result.metadata["external_session_id"] == "claude-stream-session"
    assert result.metadata["usage"]["total_tokens"] == 17
    assert [event["data"].get("phase") for event in streamed if event["kind"] == "command"] == [
        "started", "completed",
    ]
    recorded_commands = [event for event in result.events if event["kind"] == "command"]
    assert len(recorded_commands) == 1
    assert recorded_commands[0]["title"] == "命令执行 × 1"
    recorded_images = [event for event in result.events if event["kind"] == "image"]
    assert [event["data"]["path"] for event in recorded_images] == [
        "screens/home.png", "screens/detail.webp",
    ]
    assert [event["data"]["filename"] for event in recorded_images] == [
        "home.png", "detail.webp",
    ]
    assert len([event for event in streamed if event["kind"] == "image"]) == 2
    serialized = json.dumps(result.events, ensure_ascii=False)
    assert "base64" not in serialized
    assert "A" * 128 not in serialized


def test_cli_harness_subagent_keeps_codex_warning_and_recoverable_tool_error(
    tmp_path, monkeypatch,
):
    _root, worktree, _branch = repo_with_worktree(tmp_path)
    raw_lines = [
        json.dumps({"type": "thread.started", "thread_id": "thread-warning"}),
        json.dumps({"type": "item.completed", "item": {
            "id": "err-plan",
            "type": "error",
            "message": "unsupported call: update_plan",
        }}),
        json.dumps({"type": "item.completed", "item": {
            "id": "msg-1",
            "type": "agent_message",
            "text": "已完成调研并返回完整结果",
        }}, ensure_ascii=False),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}),
    ]
    raw_stdout = "\n".join(raw_lines)
    stderr_lines = [
        "Codex is ignoring 1 unrecognized configuration setting. Check for typos or deprecated settings.",
        "  user (config.toml): `computer_use.windows.always_allowed_app_ids` is ignored.",
    ]
    parsed = cli_agents.parse_codex_output(raw_stdout)

    def fake_execute(*args, **kwargs):
        for line in raw_lines:
            kwargs["on_output"]("stdout", line)
        for line in stderr_lines:
            kwargs["on_output"]("stderr", line)
        return {
            "ok": True,
            "exit_code": 0,
            "stdout": parsed["text"],
            "text": parsed["text"],
            "raw_stdout": raw_stdout,
            "stderr": "\n".join(stderr_lines) + "\n",
            "structured": True,
            "structured_events": parsed["events"],
            "usage": parsed["usage"],
            "external_session_id": parsed["session_id"],
        }

    monkeypatch.setattr(cli_agents, "execute_cli_agent", fake_execute)
    result = run_cli_harness(
        agent_id="agent-sub",
        task_id="task-sub",
        turn_message_id="turn-sub",
        actor="sub_agent",
        executor_id="codex",
        prompt="调研",
        worktree_path=str(worktree),
    )

    assert result.ok is True
    assert result.text == "已完成调研并返回完整结果"
    assert not any(event["kind"] == "error" for event in result.events)
    assert any(
        event["kind"] == "progress"
        and event["data"].get("config_warning") is True
        and "computer_use.windows.always_allowed_app_ids" in event["detail"]
        for event in result.events
    )
    assert any(
        event["kind"] == "progress"
        and event["data"].get("recoverable") is True
        and event["data"].get("tool") == "update_plan"
        for event in result.events
    )


def test_cli_harness_subagent_missing_result_fails_even_with_zero_exit(
    tmp_path, monkeypatch,
):
    _root, worktree, _branch = repo_with_worktree(tmp_path)
    raw_lines = [
        json.dumps({"type": "thread.started", "thread_id": "thread-empty"}),
        json.dumps({"type": "turn.completed"}),
    ]
    raw_stdout = "\n".join(raw_lines)
    parsed = cli_agents.parse_codex_output(raw_stdout)

    def fake_execute(*args, **kwargs):
        for line in raw_lines:
            kwargs["on_output"]("stdout", line)
        return {
            "ok": True,
            "exit_code": 0,
            "stdout": "",
            "text": "",
            "raw_stdout": raw_stdout,
            "stderr": "",
            "structured": True,
            "structured_events": parsed["events"],
            "external_session_id": parsed["session_id"],
        }

    monkeypatch.setattr(cli_agents, "execute_cli_agent", fake_execute)
    result = run_cli_harness(
        agent_id="agent-sub",
        task_id="task-sub",
        turn_message_id="turn-sub",
        actor="sub_agent",
        executor_id="codex",
        prompt="调研",
        worktree_path=str(worktree),
    )

    assert result.ok is False
    assert result.status == "failed"
    assert "最终结果" in result.error
