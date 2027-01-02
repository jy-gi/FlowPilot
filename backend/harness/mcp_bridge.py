from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

import sqlite_runtime
import dsh_adapter
import flowpilot_tools

MCP_CAPABLE_CLIS = {"claude", "claudecode", "codex", "dsh", "deepseekharness"}


def cli_supports_mcp(executor_id: str) -> bool:
    normalized = executor_id.lower().replace("-", "").replace("_", "")
    return normalized in {
        c.lower().replace("-", "").replace("_", "") for c in MCP_CAPABLE_CLIS
    }


def create_mcp_config(executor_id: str, database: str, agent_id: str, turn_message_id: str) -> tuple[str | None, list[str]]:
    """根据 executor_id 返回启动参数与临时配置文件路径。"""
    backend_dir = str(Path(__file__).resolve().parent.parent)
    python_exe = sys.executable
    server_args = [
        "-P", "-X", "utf8", "-m", "harness.mcp_bridge",
        "--db", str(database),
        "--agent-id", agent_id,
        "--turn-id", turn_message_id,
    ]

    exec_lower = executor_id.lower()
    if "claude" in exec_lower:
        mcp_server_def = {
            "mcpServers": {
                "flowpilot": {
                    "command": python_exe,
                    "args": server_args,
                    "env": {"PYTHONPATH": backend_dir},
                }
            }
        }
        fd, cfg_path = tempfile.mkstemp(suffix=".json", prefix="mcp_config_")
        os_close = os.close if 'os' in globals() else __import__('os').close
        os_close(fd)
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(mcp_server_def, f, ensure_ascii=False, default=str)
        return cfg_path, ["--mcp-config", cfg_path, "--allowedTools", "mcp__flowpilot"]
    elif "codex" in exec_lower:
        args = [
            "-c",
            f'mcp_servers.flowpilot.command={json.dumps(python_exe, default=str)}',
            "-c",
            f'mcp_servers.flowpilot.args={json.dumps(server_args, default=str)}',
        ]
        for feature in flowpilot_tools.CODEX_MULTI_AGENT_FEATURES:
            args.extend(["--disable", feature])
        return (None, args)
    elif exec_lower.replace("-", "").replace("_", "") in ("dsh", "deepseekharness"):
        cfg_path = dsh_adapter.create_mcp_overlay(
            server_name="flowpilot",
            command=python_exe,
            args=server_args,
            env={"PYTHONPATH": backend_dir},
        )
        return cfg_path, ["--patch", cfg_path]
    else:
        return (None, [])


# Standalone Stdio MCP Server execution if invoked directly
if __name__ == "__main__":
    import argparse
    from contextlib import closing, contextmanager
    import os

    parser = argparse.ArgumentParser(description="FlowPilot Harness Stdio MCP Server")
    parser.add_argument("--db", required=True, help="SQLite database path")
    parser.add_argument("--agent-id", default="", help="Agent ID")
    parser.add_argument("--turn-id", default="", help="Turn Message ID")
    args = parser.parse_args()

    db_path = args.db
    agent_id = args.agent_id
    turn_id = args.turn_id

    backend_dir = str(Path(__file__).resolve().parent.parent)
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)

    import main_agents

    @contextmanager
    def connect_factory():
        with closing(sqlite_runtime.connect(
            db_path,
            operation="处理主 Agent MCP 工具调用",
            row_factory=True,
        )) as conn, conn:
            yield conn

    role = flowpilot_tools.role_for_agent_id(agent_id)
    tools_list = flowpilot_tools.mcp_tools_for_role(role)

    turn_state = {"task_ids": []}
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue

        method = req.get("method")
        msg_id = req.get("id")

        if method == "initialize":
            resp = {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "flowpilot-harness-mcp", "version": "1.0.0"},
                },
            }
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
        elif method == "notifications/initialized":
            pass
        elif method == "tools/list":
            resp = {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"tools": tools_list},
            }
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
        elif method == "ping":
            resp = {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {},
            }
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
        elif method == "tools/call":
            params = req.get("params", {})
            t_name = params.get("name")
            t_args = params.get("arguments", {})

            result_content = ""
            try:
                if not flowpilot_tools.role_allows_tool(role, t_name):
                    res_dict = {
                        "ok": False,
                        "error": flowpilot_tools.forbidden_tool_message(role, t_name),
                    }
                else:
                    with connect_factory() as conn:
                        agent = main_agents._delegation_parent(conn, agent_id)
                    if not agent:
                        agent = {"id": agent_id, "workspace_path": "."}
                    res_dict = main_agents._execute_tool(
                        connect_factory, agent, turn_id, t_name,
                        json.dumps(t_args, ensure_ascii=False), turn_state,
                    )
                result_content = json.dumps(res_dict, ensure_ascii=False)
            except Exception as e:
                result_content = json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False)

            resp = {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": result_content}]
                },
            }
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
        elif "id" in req:
            resp = {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {
                    "code": -32601,
                    "message": f"Method not found: {method}",
                },
            }
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
