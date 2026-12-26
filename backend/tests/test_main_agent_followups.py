import json
import threading
import sqlite3
from types import SimpleNamespace
from time import monotonic, sleep

from fastapi import APIRouter

import cli_agents
import codex_main_agent
import main_agent_followups
import main_agents
from test_main_agents import WORKBENCH, service


def setup_session(tmp_path, monkeypatch, executor="codex"):
    monkeypatch.setattr(cli_agents, "list_agents", lambda *args, **kwargs: [])
    monkeypatch.setattr(main_agents, "_validate_bound_workspace", lambda requirement: None)
    monkeypatch.setattr(
        main_agents, "_validate_selection",
        lambda *args, **kwargs: ("cli", executor, "", kwargs.get("turn_reasoning_effort") or "low", "code", ""),
    )
    client, _ = service(tmp_path)
    with client.app.state.connect() as conn:
        conn.execute(
            """
            INSERT INTO wb_main_agent(
                id, requirement_id, requirement_title, repo_root, branch, worktree_path,
                base_commit, executor_kind, executor_id, status, context_json, created, updated
            ) VALUES('agent','req','测试',?,'main',?,'base','cli',?,'waiting','{}','','')
            """,
            (str(tmp_path), str(tmp_path), executor),
        )
    return client, f"{WORKBENCH}/main-agents/agent"


def wait_for_status(client, path, status):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        detail = client.get(path).json()
        if detail["status"] == status:
            return detail
        sleep(0.02)
    raise AssertionError(detail)


def wait_for_queue_status(connect, queue_id, status):
    deadline = monotonic() + 5
    row = None
    while monotonic() < deadline:
        with connect() as conn:
            row = conn.execute(
                "SELECT * FROM wb_queue WHERE id=?",
                (queue_id,),
            ).fetchone()
        if row and row["status"] == status:
            return dict(row)
        sleep(0.02)
    raise AssertionError(dict(row) if row else None)


def test_followups_run_in_order_on_the_same_codex_thread(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    started, release = threading.Event(), threading.Event()
    calls = []

    def run_turn(**kwargs):
        calls.append((kwargs["user_input"], kwargs["external_session_id"], kwargs["timeout"], kwargs["reasoning_effort"]))
        if kwargs["user_input"] == "第一条":
            started.set()
            assert release.wait(5)
        return {"external_session_id": "thread", "reply": f"回复 {kwargs['user_input']}"}

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    first = client.post(path + "/messages", json={"content": "第一条"})
    assert first.status_code == 202, first.text
    try:
        assert started.wait(5)
        for content, effort in (("补充二", "high"), ("补充三", None)):
            response = client.post(path + "/messages", json={"content": content, "reasoning_effort": effort})
            assert response.status_code == 202, response.text
            assert response.json()["followup"]
            assert response.json()["queue_id"] == first.json()["queue_id"]
        detail = client.get(path).json()
        assert [item["content"] for item in detail["pending_messages"]] == ["补充二", "补充三"]
        assert [item["content"] for item in detail["messages"]] == ["第一条"]
        assert len(calls) == 1
    finally:
        release.set()
    detail = wait_for_status(client, path, "waiting")
    assert calls == [
        ("第一条", "", None, "low"),
        ("补充二", "thread", None, "high"),
        ("补充三", "thread", None, "low"),
    ]
    assert [item["content"] for item in detail["messages"]] == [
        "第一条", "回复 第一条", "补充二", "回复 补充二", "补充三", "回复 补充三",
    ]
    assert detail["pending_messages"] == []


def test_followup_is_steered_into_active_codex_turn(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    started, release = threading.Event(), threading.Event()
    calls = []

    def run_turn(**kwargs):
        calls.append(kwargs["user_input"])
        started.set()
        deadline = monotonic() + 5
        while monotonic() < deadline:
            candidate = kwargs["next_steer"]("thread", "turn-1")
            if candidate:
                kwargs["on_steered"](
                    candidate,
                    "thread",
                    "turn-1",
                    {"turnId": "turn-1"},
                )
                break
            sleep(0.01)
        assert release.wait(5)
        return {
            "external_session_id": "thread",
            "external_turn_id": "turn-1",
            "reply": "已按补充要求继续。",
        }

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    first = client.post(path + "/messages", json={"content": "第一条"})
    assert first.status_code == 202, first.text
    try:
        assert started.wait(5)
        response = client.post(path + "/messages", json={"content": "运行中补充"})
        assert response.status_code == 202, response.text
        assert response.json()["followup"] is True
        assert response.json()["delivery"] == "steer"
        deadline = monotonic() + 5
        while monotonic() < deadline:
            detail = client.get(path).json()
            if any(item["content"] == "运行中补充" for item in detail["messages"]):
                break
            sleep(0.02)
        else:
            raise AssertionError(detail)
        assert detail["status"] == "running"
        assert [item["content"] for item in detail["messages"]] == [
            "第一条",
            "运行中补充",
        ]
        assert detail["pending_messages"] == []
        assert len(calls) == 1
    finally:
        release.set()

    detail = wait_for_status(client, path, "waiting")
    assert calls == ["第一条"]
    assert [item["content"] for item in detail["messages"]] == [
        "第一条",
        "运行中补充",
        "已按补充要求继续。",
    ]
    assert detail["messages"][1]["metadata"]["event"] == "steered"
    assert detail["messages"][1]["metadata"]["external_turn_id"] == "turn-1"


def test_explicit_queue_waits_for_current_codex_turn_and_runs_in_order(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    started, release = threading.Event(), threading.Event()
    calls = []
    steer_checks = []

    def run_turn(**kwargs):
        calls.append(kwargs["user_input"])
        if kwargs["user_input"] == "第一条":
            started.set()
            assert release.wait(5)
            steer_checks.append(kwargs["next_steer"]("thread", "turn-1"))
        return {"external_session_id": "thread", "reply": f"回复 {kwargs['user_input']}"}

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    first = client.post(path + "/messages", json={"content": "第一条"})
    assert first.status_code == 202, first.text
    try:
        assert started.wait(5)
        for content in ("排队一", "排队二"):
            response = client.post(path + "/messages", json={"content": content, "delivery": "queue"})
            assert response.status_code == 202, response.text
            assert response.json()["followup"] is True
            assert response.json()["delivery"] == "queue"
            assert response.json()["queue_id"] == first.json()["queue_id"]
        detail = client.get(path).json()
        assert [item["content"] for item in detail["pending_messages"]] == ["排队一", "排队二"]
        assert [item.get("delivery") for item in detail["pending_messages"]] == ["queue", "queue"]
        assert len(calls) == 1
    finally:
        release.set()
    detail = wait_for_status(client, path, "waiting")
    assert steer_checks == [None]
    assert calls == ["第一条", "排队一", "排队二"]
    assert [item["content"] for item in detail["messages"]] == [
        "第一条", "回复 第一条", "排队一", "回复 排队一", "排队二", "回复 排队二",
    ]
    assert detail["pending_messages"] == []


def test_cancel_one_queued_message_keeps_other_pending_inputs(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    started, release = threading.Event(), threading.Event()
    calls = []

    def run_turn(**kwargs):
        calls.append(kwargs["user_input"])
        if kwargs["user_input"] == "第一条":
            started.set()
            assert release.wait(5)
        return {"external_session_id": "thread", "reply": f"回复 {kwargs['user_input']}"}

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    first = client.post(path + "/messages", json={"content": "第一条"})
    assert first.status_code == 202, first.text
    try:
        assert started.wait(5)
        for content in ("保留排队", "撤销排队"):
            response = client.post(path + "/messages", json={"content": content, "delivery": "queue"})
            assert response.status_code == 202, response.text
            assert response.json()["delivery"] == "queue"
        detail = client.get(path).json()
        target = next(item for item in detail["pending_messages"] if item["content"] == "撤销排队")
        with client.app.state.connect() as conn:
            conn.execute(
                """
                INSERT INTO wb_main_agent_attachment(
                    id, agent_id, message_id, filename, safe_name, ext, mime_type,
                    kind, size_bytes, sha256, storage_path, parse_status, created
                ) VALUES(
                    'att-cancel', 'agent', ?, 'note.txt', 'note.txt', '.txt', 'text/plain',
                    'text', 4, 'hash', '', 'parsed', '2026-12-26T00:00:00+00:00'
                )
                """,
                (target["id"],),
            )
            conn.commit()

        response = client.delete(path + f"/pending-messages/{target['id']}")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["cancelled"] is True
        assert [item["content"] for item in body["pending_messages"]] == ["保留排队"]

        detail = client.get(path).json()
        assert [item["content"] for item in detail["pending_messages"]] == ["保留排队"]
        assert not any(item["content"] == "撤销排队" for item in detail["messages"])
        with client.app.state.connect() as conn:
            attachment_count = conn.execute(
                "SELECT COUNT(*) FROM wb_main_agent_attachment WHERE id='att-cancel'"
            ).fetchone()[0]
        assert attachment_count == 0
    finally:
        release.set()

    detail = wait_for_status(client, path, "waiting")
    assert calls == ["第一条", "保留排队"]
    assert [item["content"] for item in detail["messages"]] == [
        "第一条", "回复 第一条", "保留排队", "回复 保留排队",
    ]
    assert not any(item["content"] == "撤销排队" for item in detail["messages"])


def test_cancel_pending_message_rejects_steer_and_missing_rows(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    with client.app.state.connect() as conn:
        conn.execute(
            """
            INSERT INTO wb_main_agent_followup(id, agent_id, content, metadata, created)
            VALUES('steer-1', 'agent', '直接补充', '{}', '')
            """
        )
        conn.commit()

    rejected = client.delete(path + "/pending-messages/steer-1")
    assert rejected.status_code == 409, rejected.text
    assert "排队" in rejected.json()["detail"]
    detail = client.get(path).json()
    assert [item["content"] for item in detail["pending_messages"]] == ["直接补充"]
    assert detail["messages"] == []

    missing = client.delete(path + "/pending-messages/missing")
    assert missing.status_code == 404, missing.text


def test_explicit_steer_skips_queued_rows_and_joins_active_codex_turn(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    started, release = threading.Event(), threading.Event()
    calls = []
    steered_ids = []

    def run_turn(**kwargs):
        calls.append(kwargs["user_input"])
        if kwargs["user_input"] == "第一条":
            started.set()
            deadline = monotonic() + 5
            while monotonic() < deadline:
                candidate = kwargs["next_steer"]("thread", "turn-1")
                if candidate:
                    steered_ids.append(candidate["id"])
                    kwargs["on_steered"](
                        candidate,
                        "thread",
                        "turn-1",
                        {"turnId": "turn-1"},
                    )
                    break
                sleep(0.01)
            assert release.wait(5)
        return {
            "external_session_id": "thread",
            "external_turn_id": "turn-1",
            "reply": f"回复 {kwargs['user_input']}",
        }

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    first = client.post(path + "/messages", json={"content": "第一条"})
    assert first.status_code == 202, first.text
    try:
        assert started.wait(5)
        queued = client.post(path + "/messages", json={"content": "先排队", "delivery": "queue"})
        assert queued.status_code == 202, queued.text
        assert queued.json()["delivery"] == "queue"
        steered = client.post(path + "/messages", json={"content": "显式接续", "delivery": "steer"})
        assert steered.status_code == 202, steered.text
        assert steered.json()["followup"] is True
        assert steered.json()["delivery"] == "steer"
        assert steered.json()["queue_id"] == first.json()["queue_id"]
        deadline = monotonic() + 5
        while monotonic() < deadline:
            detail = client.get(path).json()
            if any(item["content"] == "显式接续" for item in detail["messages"]):
                break
            sleep(0.02)
        else:
            raise AssertionError(detail)
        assert [item["content"] for item in detail["pending_messages"]] == ["先排队"]
        assert detail["pending_messages"][0].get("delivery") == "queue"
        assert [item["content"] for item in detail["messages"]] == ["第一条", "显式接续"]
        assert not any(item["content"] == "先排队" for item in detail["messages"])
    finally:
        release.set()
    detail = wait_for_status(client, path, "waiting")
    assert len(steered_ids) == 1
    assert calls == ["第一条", "先排队"]
    assert [item["content"] for item in detail["messages"]] == [
        "第一条", "显式接续", "回复 第一条", "先排队", "回复 先排队",
    ]
    steered_message = next(item for item in detail["messages"] if item["content"] == "显式接续")
    assert steered_message["metadata"]["event"] == "steered"
    queued_message = next(item for item in detail["messages"] if item["content"] == "先排队")
    assert queued_message["metadata"]["delivery"] == "queue"
    assert detail["pending_messages"] == []


def test_idle_queue_and_steer_requests_start_immediately(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    calls = []

    def run_turn(**kwargs):
        calls.append(kwargs["user_input"])
        return {"external_session_id": "thread", "reply": f"回复 {kwargs['user_input']}"}

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    for content, delivery in (("空闲排队", "queue"), ("空闲直发", "steer"), ("空闲默认", "")):
        response = client.post(path + "/messages", json={"content": content, "delivery": delivery})
        assert response.status_code == 202, response.text
        assert response.json()["followup"] is False
        assert response.json()["delivery"] == "start"
        wait_for_status(client, path, "waiting")
    assert calls == ["空闲排队", "空闲直发", "空闲默认"]

    invalid = client.post(path + "/messages", json={"content": "非法模式", "delivery": "later"})
    assert invalid.status_code == 422


def test_non_codex_busy_steer_downgrades_to_queue_and_runs_in_order(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch, executor="test-cli")
    started, release = threading.Event(), threading.Event()
    calls = []
    monkeypatch.setattr(main_agents.harness, "cli_supports_mcp", lambda executor: False)

    def run_cli_harness(**kwargs):
        with client.app.state.connect() as conn:
            content = conn.execute(
                "SELECT content FROM wb_main_agent_message WHERE id=?",
                (kwargs["turn_message_id"],),
            ).fetchone()["content"]
        calls.append(content)
        if len(calls) == 1:
            started.set()
            assert release.wait(5)
        return main_agents.harness.HarnessResult(ok=True, text=f"回复 {content}")

    monkeypatch.setattr(main_agents.harness, "run_cli_harness", run_cli_harness)
    first = client.post(path + "/messages", json={"content": "第一条"})
    assert first.status_code == 202, first.text
    assert first.json()["delivery"] == "start"
    try:
        assert started.wait(5)
        for content, delivery in (("显式直发", "steer"), ("显式排队", "queue"), ("默认补发", "")):
            response = client.post(path + "/messages", json={"content": content, "delivery": delivery})
            assert response.status_code == 202, response.text
            assert response.json()["followup"] is True
            assert response.json()["delivery"] == "queue"
            assert response.json()["queue_id"] == first.json()["queue_id"]
    finally:
        release.set()
    detail = wait_for_status(client, path, "waiting")
    assert calls == ["第一条", "显式直发", "显式排队", "默认补发"]
    assert detail["pending_messages"] == []


def test_queue_marker_only_skips_in_next_pending_not_take_next(tmp_path, monkeypatch):
    client, _path = setup_session(tmp_path, monkeypatch)
    with client.app.state.connect() as conn:
        conn.executemany(
            "INSERT INTO wb_main_agent_followup(id, agent_id, content, created, metadata) "
            "VALUES(?, 'agent', ?, '', ?)",
            [
                ("queue-1", "排队一", '{"delivery": "queue"}'),
                ("queue-2", "排队二", '{"delivery": "queue"}'),
                ("steer-1", "接续一", "{}"),
            ],
        )
        assert main_agent_followups.next_pending(conn, "agent")["id"] == "steer-1"
        assert main_agent_followups.take_next(conn, "agent") == "queue-1"
        assert main_agent_followups.next_pending(conn, "agent")["id"] == "steer-1"
        assert main_agent_followups.take_next(conn, "agent") == "queue-2"
        assert main_agent_followups.next_pending(conn, "agent")["id"] == "steer-1"
        assert main_agent_followups.take_next(conn, "agent") == "steer-1"
        assert main_agent_followups.next_pending(conn, "agent") is None
        conn.commit()


def test_cancel_waits_for_runner_and_cancels_pending_messages(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    started, release = threading.Event(), threading.Event()
    calls = []

    def run_turn(**kwargs):
        calls.append(kwargs["user_input"])
        started.set()
        assert release.wait(5)
        assert kwargs["cancel_check"]()
        return {"reply": "取消后返回的迟到结果"}

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    assert client.post(path + "/messages", json={"content": "执行中"}).status_code == 202
    try:
        assert started.wait(5)
        assert client.post(path + "/messages", json={"content": "待执行"}).status_code == 202
        result = client.post(path + "/cancel")
        assert result.status_code == 200, result.text
        assert result.json()["run_status"] == "cancelling"
        repeated = client.post(path + "/cancel")
        assert repeated.status_code == 200, repeated.text
        assert repeated.json()["cancelled"] is False
        assert repeated.json()["run_status"] in ("cancelling", "cancelled")
        assert client.post(path + "/messages", json={"content": "禁止抢跑"}).status_code == 409
    finally:
        release.set()
    detail = wait_for_status(client, path, "cancelled")
    assert calls == ["执行中"]
    assert detail["pending_messages"] == []
    assert not any(item["role"] == "assistant" for item in detail["messages"])
    assert any(item["metadata"].get("event") == "followup_cancelled" for item in detail["messages"])


def test_oneshot_timeout_with_partial_output_is_reported_as_timeout(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch, executor="test-cli")
    monkeypatch.setattr(main_agents.harness, "cli_supports_mcp", lambda executor: False)
    observed = []

    def execute(*args, timeout, on_output, **kwargs):
        observed.append(timeout)
        on_output("stdout", "部分输出")
        raise cli_agents.CliExecutionTimeout("测试 CLI 超时")

    monkeypatch.setattr(cli_agents, "execute_cli_agent", execute)
    created = client.post(path + "/messages", json={"content": "执行任务"})
    assert created.status_code == 202, created.text
    queue = wait_for_queue_status(
        client.app.state.connect, created.json()["queue_id"], "timeout",
    )
    assert "测试 CLI 超时" in queue["error"]
    detail = wait_for_status(client, path, "error")
    assert observed == [None]
    assert detail["run_status"] == "timeout"
    assert detail["messages"][-1]["content"] == "主 Agent 执行超时：测试 CLI 超时"


def test_queue_failure_cleans_pending_messages_and_allows_new_queue(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    started, release = threading.Event(), threading.Event()

    def fail_after_lock(*args, **kwargs):
        started.set()
        assert release.wait(5)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(main_agents, "_execute_turn", fail_after_lock)
    first = client.post(path + "/messages", json={"content": "会失败的执行"})
    assert first.status_code == 202, first.text
    first_queue_id = first.json()["queue_id"]
    assert started.wait(5)
    pending = client.post(path + "/messages", json={"content": "未消费的补充消息"})
    assert pending.status_code == 202, pending.text
    assert pending.json()["followup"] is True
    release.set()

    failed_queue = wait_for_queue_status(
        client.app.state.connect, first_queue_id, "failed",
    )
    assert "database is locked" in failed_queue["error"]
    detail = wait_for_status(client, path, "error")
    assert detail["run_status"] == "failed"
    assert "database is locked" in detail["last_error"]
    assert detail["pending_messages"] == []
    assert any(
        item["metadata"].get("event") == "followup_cancelled"
        and item["content"] == "未消费的补充消息"
        for item in detail["messages"]
    )
    assert any(
        item["metadata"].get("event") == "run_error"
        and "database is locked" in item["content"]
        for item in detail["messages"]
    )

    monkeypatch.setattr(
        main_agents,
        "_execute_turn",
        lambda *args, **kwargs: ("waiting", "completed", ""),
    )
    resumed = client.post(path + "/messages", json={"content": "重新发送"})
    assert resumed.status_code == 202, resumed.text
    assert resumed.json()["queue_id"] != first_queue_id
    assert resumed.json()["followup"] is False
    detail = wait_for_status(client, path, "waiting")
    assert detail["run_status"] == "completed"
    assert detail["pending_messages"] == []


def test_cancel_reconciles_terminal_queue_and_is_idempotent(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    with client.app.state.connect() as conn:
        conn.execute(
            """
            INSERT INTO wb_queue(
                id, kind, item_id, repository_id, status, error, created, ended
            ) VALUES(?, 'main_agent', 'agent', 'repo', 'failed', ?, ?, ?)
            """,
            ("q_failed", "执行器异常退出", "2026-12-24T00:00:00+00:00", "2026-12-24T00:01:00+00:00"),
        )
        conn.execute(
            """
            UPDATE wb_main_agent
            SET status='running', run_status='running', queue_id='q_failed',
                last_error=''
            WHERE id='agent'
            """
        )
        conn.execute(
            """
            INSERT INTO wb_main_agent_followup(id, agent_id, content, created)
            VALUES('unused-followup', 'agent', '不应残留', '')
            """
        )
        conn.commit()

    cancelled = client.post(path + "/cancel")
    assert cancelled.status_code == 200, cancelled.text
    payload = cancelled.json()
    assert payload["cancelled"] is False
    assert payload["already_finished"] is True
    assert payload["status"] == "error"
    assert payload["run_status"] == "failed"
    assert payload["queue"]["status"] == "failed"

    detail = client.get(path).json()
    assert detail["status"] == "error"
    assert detail["run_status"] == "failed"
    assert detail["last_error"] == "执行器异常退出"
    assert detail["pending_messages"] == []
    assert any(
        item["metadata"].get("event") == "run_error"
        and "执行器异常退出" in item["content"]
        for item in detail["messages"]
    )

    repeated = client.post(path + "/cancel")
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["already_finished"] is True
    queue_repeated = client.post(f"{WORKBENCH}/queue/q_failed/cancel")
    assert queue_repeated.status_code == 200, queue_repeated.text
    assert queue_repeated.json()["status"] == "failed"


def test_query_reconciles_running_queue_without_active_worker(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    with client.app.state.connect() as conn:
        conn.execute(
            """
            INSERT INTO wb_queue(
                id, kind, item_id, repository_id, status, created, started
            ) VALUES('q_orphaned', 'main_agent', 'agent', 'repo', 'running', ?, ?)
            """,
            ("2026-12-24T00:00:00+00:00", "2026-12-24T00:00:01+00:00"),
        )
        conn.execute(
            """
            UPDATE wb_main_agent
            SET status='running', run_status='running', queue_id='q_orphaned'
            WHERE id='agent'
            """
        )
        conn.commit()

    detail = client.get(path).json()
    assert detail["status"] == "error"
    assert detail["run_status"] == "failed"
    assert "未记录终态" in detail["last_error"]
    with client.app.state.connect() as conn:
        queue = conn.execute(
            "SELECT status, error FROM wb_queue WHERE id='q_orphaned'",
        ).fetchone()
    assert queue["status"] == "failed"
    assert "未记录终态" in queue["error"]


def test_context_exposes_current_state_for_tasks_beyond_recent_list(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    with client.app.state.connect() as conn:
        for index in range(21):
            conn.execute(
                """
                INSERT INTO wb_main_agent_task(
                    id, agent_id, title, task_type, instruction,
                    executor_kind, executor_id, status, error, created, updated
                ) VALUES(?, 'agent', ?, 'testing', '测试任务', 'cli', 'codex', ?, ?, ?, ?)
                """,
                (
                    f"task-{index:02d}",
                    f"任务 {index}",
                    "done" if index == 0 else "queued",
                    "旧任务失败原因" if index == 0 else "",
                    f"2026-12-24T00:{index:02d}:00+00:00",
                    f"2026-12-24T00:{index:02d}:00+00:00",
                ),
            )
        conn.commit()

    packet = client.get(path).json()["context_packet"]
    assert len(packet["tasks"]) == 20
    assert "task-00" not in {task["id"] for task in packet["tasks"]}
    assert len(packet["task_states"]) == 21
    assert packet["task_states"]["task-00"]["status"] == "done"
    assert packet["task_states"]["task-00"]["error"] == "旧任务失败原因"
    assert packet["task_states"]["task-00"]["task_type"] == "testing"
    assert packet["task_states"]["task-00"]["task_title"] == "testing"


def test_task_type_titles_use_route_title_and_handle_unknown_and_blank(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    route_titles = {
        item["task_type"]: item["title"]
        for item in client.get(f"{WORKBENCH}/main-agents/task-routes").json()["items"]
    }
    rows = (
        ("known", "implementation_general"),
        ("unknown", "future_custom_type"),
        ("blank", ""),
    )
    with client.app.state.connect() as conn:
        for index, (task_id, task_type) in enumerate(rows):
            conn.execute(
                """
                INSERT INTO wb_main_agent_task(
                    id, agent_id, title, task_type, instruction,
                    executor_kind, executor_id, status, created, updated
                ) VALUES(?, 'agent', ?, ?, '测试任务', 'cli', 'codex', 'done', ?, ?)
                """,
                (
                    task_id,
                    f"任务 {task_id}",
                    task_type,
                    f"2026-12-24T00:0{index}:00+00:00",
                    f"2026-12-24T00:0{index}:00+00:00",
                ),
            )
        conn.commit()

    packet = client.get(path).json()["context_packet"]
    tasks = {task["id"]: task for task in packet["tasks"]}
    states = packet["task_states"]
    assert tasks["known"]["task_title"] == route_titles["implementation_general"]
    assert states["known"]["task_title"] == route_titles["implementation_general"]
    assert tasks["unknown"]["task_type"] == "future_custom_type"
    assert tasks["unknown"]["task_title"] == "future_custom_type"
    assert states["unknown"]["task_title"] == "future_custom_type"
    assert tasks["blank"]["task_type"] == ""
    assert tasks["blank"]["task_title"] == "未分类"
    assert states["blank"]["task_type"] == ""
    assert states["blank"]["task_title"] == "未分类"
    assert main_agents._task_result_view({
        "id": "unknown-result", "title": "未知类型", "task_type": "future_custom_type",
        "status": "done",
    })["task_title"] == "future_custom_type"
    assert main_agents._task_result_view({
        "id": "blank-result", "title": "未分类", "task_type": "",
        "status": "done",
    })["task_title"] == "未分类"


def test_database_lock_retry_is_bounded_and_recovers(monkeypatch):
    attempts = []

    def transient():
        attempts.append(1)
        if len(attempts) < 3:
            raise sqlite3.OperationalError("database is locked")
        return "ok"

    monkeypatch.setattr(main_agents.time, "sleep", lambda _seconds: None)
    assert main_agents._retry_sqlite_operation(transient) == "ok"
    assert len(attempts) == 3

    attempts.clear()

    def exhausted():
        attempts.append(1)
        raise sqlite3.OperationalError("database is locked")

    try:
        main_agents._retry_sqlite_operation(exhausted, attempts=3)
    except sqlite3.OperationalError:
        pass
    else:
        raise AssertionError("database lock should fail after bounded retries")
    assert len(attempts) == 3


def test_workbench_cancel_stops_before_dispatch(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    monkeypatch.setenv("FLOWPILOT_QUEUE", "1")
    scheduler = client.app.state.workbench_scheduler
    scheduler.set_config(1)
    release = threading.Event()
    scheduler.enqueue(kind="test", item_id="blocker", repository_id="test", runner=lambda: release.wait(5))
    try:
        response = client.post(path + "/messages", json={"content": "尚未执行"})
        assert response.status_code == 202, response.text
        queue_id = response.json()["queue_id"]
        response = client.post(f"{WORKBENCH}/queue/{queue_id}/cancel")
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "stopped_dispatch"
        detail = client.get(path).json()
        assert detail["status"] == "cancelled"
        assert not detail["pending_messages"]
        assert [item["metadata"]["event"] for item in detail["messages"]] == ["followup_cancelled", "cancelled"]
    finally:
        release.set()


def test_restart_retains_pending_inputs_in_order(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    connect = client.app.state.connect
    scheduler = client.app.state.workbench_scheduler
    with connect() as conn:
        conn.execute("UPDATE wb_main_agent SET status='running' WHERE id='agent'")
        conn.executemany(
            "INSERT INTO wb_main_agent_followup(id, agent_id, content, created) VALUES(?,'agent',?,'')",
            [("old-first", "重启前的补充"), ("old-second", "重启前的第二条补充")],
        )
    main_agents.register(APIRouter(), connect, str(tmp_path / "main-agents.sqlite3"), scheduler)
    detail = client.get(path).json()
    assert detail["status"] == "error"
    assert len(detail["pending_messages"]) == 2

    calls = []

    def run_turn(**kwargs):
        calls.append(kwargs["user_input"])
        return {"reply": "完成", "external_session_id": "thread"}

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    assert client.post(path + "/messages", json={"content": "重启后的新消息"}).status_code == 202
    detail = wait_for_status(client, path, "waiting")
    assert calls == ["重启前的补充", "重启前的第二条补充", "重启后的新消息"]
    assert not detail["pending_messages"]


def test_followup_while_busy_keeps_active_queue_id(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    started, release = threading.Event(), threading.Event()

    def run_turn(**kwargs):
        started.set()
        assert release.wait(5)
        return {"reply": "完成", "external_session_id": "thread"}

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    first = client.post(path + "/messages", json={"content": "第一轮"})
    assert first.status_code == 202, first.text
    queue_id = first.json()["queue_id"]
    try:
        assert started.wait(5)
        second = client.post(path + "/messages", json={"content": "补充消息"})
        assert second.status_code == 202, second.text
        assert second.json()["followup"] is True
        assert second.json()["queue_id"] == queue_id
        with client.app.state.connect() as conn:
            session = conn.execute(
                "SELECT queue_id, status FROM wb_main_agent WHERE id='agent'"
            ).fetchone()
            assert session["queue_id"] == queue_id
            assert session["status"] == "running"
            count = conn.execute(
                "SELECT COUNT(*) FROM wb_queue WHERE kind='main_agent' AND item_id='agent'"
            ).fetchone()[0]
            assert count == 1
    finally:
        release.set()
    detail = wait_for_status(client, path, "waiting")
    assert detail["queue_id"] == queue_id


def test_queue_terminal_failure_syncs_session_status(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)

    def crash(*args, **kwargs):
        raise RuntimeError("队列执行异常")

    monkeypatch.setattr(main_agent_followups, "take_next", crash)
    response = client.post(path + "/messages", json={"content": "触发失败"})
    assert response.status_code == 202, response.text
    queue_id = response.json()["queue_id"]
    deadline = monotonic() + 5
    while monotonic() < deadline:
        with client.app.state.connect() as conn:
            session = conn.execute(
                "SELECT status, run_status, last_error FROM wb_main_agent WHERE id='agent'"
            ).fetchone()
            queue = conn.execute(
                "SELECT status, error FROM wb_queue WHERE id=?", (queue_id,)
            ).fetchone()
        if session["status"] == "error":
            break
        sleep(0.02)
    assert session["status"] == "error"
    assert session["run_status"] == "failed"
    assert queue["status"] == "failed"
    assert "队列执行异常" in (session["last_error"] or "")


def test_session_failure_never_precedes_queue_terminal_state(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    connect = client.app.state.connect
    notified = []
    monkeypatch.setattr(
        main_agents.desktop_notify,
        "notify_main_agent_finished",
        lambda *args, **kwargs: notified.append((args, kwargs)),
    )
    with connect() as conn:
        conn.execute(
            """
            CREATE TRIGGER assert_queue_terminal_before_session_failure
            BEFORE UPDATE OF status, run_status ON wb_main_agent
            WHEN NEW.status='error' AND NEW.run_status='failed'
                 AND OLD.status IN ('queued','running')
            BEGIN
                SELECT CASE
                    WHEN (
                        SELECT status FROM wb_queue WHERE id=NEW.queue_id
                    ) IN (
                        'completed','failed','timeout','cancelled','stopped_dispatch',
                        'interrupted','uncertain','cancel_uncertain'
                    )
                    THEN NULL
                    ELSE RAISE(ABORT, 'session failed before queue terminal state')
                END;
            END;
            """
        )
        conn.commit()

    def crash(*args, **kwargs):
        raise RuntimeError("队列执行异常")

    monkeypatch.setattr(main_agent_followups, "take_next", crash)
    response = client.post(path + "/messages", json={"content": "触发失败"})
    assert response.status_code == 202, response.text
    queue_id = response.json()["queue_id"]
    deadline = monotonic() + 5
    session = queue = None
    while monotonic() < deadline:
        with connect() as conn:
            session = conn.execute(
                "SELECT status, run_status, last_error FROM wb_main_agent WHERE id='agent'"
            ).fetchone()
            queue = conn.execute(
                "SELECT status, error FROM wb_queue WHERE id=?", (queue_id,)
            ).fetchone()
        if session["status"] == "error":
            break
        sleep(0.02)
    assert session["status"] == "error"
    assert session["run_status"] == "failed"
    assert queue["status"] == "failed"
    assert "队列执行异常" in (session["last_error"] or "")

    deadline = monotonic() + 2
    while monotonic() < deadline and not notified:
        sleep(0.02)
    assert len(notified) == 1
    for _ in range(3):
        assert client.get(path).status_code == 200
    with connect() as conn:
        rows = conn.execute(
            "SELECT metadata FROM wb_main_agent_message "
            "WHERE agent_id='agent' AND role='system'",
        ).fetchall()
        system_count = len(rows)
        events = [
            json.loads(row["metadata"] or "{}").get("event")
            for row in rows
        ]
        applied, inserted, _ = main_agents._apply_queue_terminal_state(
            conn, "agent", queue_id, "failed", "重复回调", preserve_pending=False,
        )
        conn.commit()
    assert system_count == 2
    assert events.count("run_error") == 1
    assert events.count("followup_cancelled") == 1
    assert applied is False and inserted is False
    assert len(notified) == 1
    assert client.get(path).status_code == 200
    with connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM wb_main_agent_message "
            "WHERE agent_id='agent' AND role='system'",
        ).fetchone()[0] == system_count


def test_reconcile_cleans_pending_and_subtasks_for_orphaned_failed_session(
    tmp_path, monkeypatch
):
    client, path = setup_session(tmp_path, monkeypatch)
    connect = client.app.state.connect
    _insert_subtask(connect, "task-orphan-failed", "running")
    with connect() as conn:
        conn.execute(
            """
            UPDATE wb_main_agent
            SET status='error', run_status='failed', queue_id='q_orphan_running',
                last_error='执行线程异常结束'
            WHERE id='agent'
            """
        )
        conn.execute(
            """
            INSERT INTO wb_queue(
                id, kind, item_id, attempt_id, repository_id, exclusive_write,
                status, wait_reason, lease, cancel_reliable, created, summary, error, request_id
            ) VALUES(
                'q_orphan_running', 'main_agent', 'agent', 'm', 'main-agent', 0,
                'running', '', '', 1, '2026-12-26T00:00:00+00:00', '巡检修复', '', ''
            )
            """
        )
        conn.execute(
            "INSERT INTO wb_main_agent_followup(id, agent_id, content, created) "
            "VALUES('orphan-followup', 'agent', '应被清理', '2026-12-26T00:00:00+00:00')"
        )
        conn.commit()

    detail = client.get(path).json()
    assert detail["status"] == "error"
    assert detail["run_status"] == "failed"
    assert detail["pending_messages"] == []
    assert any(
        item["metadata"].get("event") == "followup_cancelled"
        and item["content"] == "应被清理"
        for item in detail["messages"]
    )
    with connect() as conn:
        queue = conn.execute(
            "SELECT status, error FROM wb_queue WHERE id='q_orphan_running'"
        ).fetchone()
        task = conn.execute(
            "SELECT status, error FROM wb_main_agent_task WHERE id='task-orphan-failed'"
        ).fetchone()
    assert queue["status"] == "failed"
    assert "执行线程异常结束" in queue["error"]
    assert task["status"] in ("failed", "cancelled")
    assert task["error"]


def test_startup_converges_terminal_failed_queue_and_cleans_pending(
    tmp_path, monkeypatch
):
    client, _ = setup_session(tmp_path, monkeypatch)
    connect = client.app.state.connect
    scheduler = client.app.state.workbench_scheduler
    _insert_subtask(connect, "task-startup-pending", "running")
    with connect() as conn:
        conn.execute(
            """
            UPDATE wb_main_agent
            SET status='running', run_status='running', queue_id='q_startup_failed'
            WHERE id='agent'
            """
        )
        conn.execute(
            """
            INSERT INTO wb_queue(
                id, kind, item_id, attempt_id, repository_id, exclusive_write,
                status, wait_reason, lease, cancel_reliable, created, summary, error, request_id
            ) VALUES(
                'q_startup_failed', 'main_agent', 'agent', 'm', 'main-agent', 0,
                'failed', '', '', 1, '2026-12-26T00:00:00+00:00', '启动恢复',
                '执行线程异常退出', ''
            )
            """
        )
        conn.execute(
            "INSERT INTO wb_main_agent_followup(id, agent_id, content, created) "
            "VALUES('startup-followup', 'agent', '启动后应清理', '2026-12-26T00:00:00+00:00')"
        )
        conn.commit()

    main_agents.register(
        APIRouter(), connect, str(tmp_path / "main-agents.sqlite3"), scheduler,
    )
    with connect() as conn:
        session = conn.execute(
            "SELECT status, run_status, last_error FROM wb_main_agent WHERE id='agent'"
        ).fetchone()
        pending = conn.execute(
            "SELECT COUNT(*) FROM wb_main_agent_followup WHERE agent_id='agent'"
        ).fetchone()[0]
        task = conn.execute(
            "SELECT status FROM wb_main_agent_task WHERE id='task-startup-pending'"
        ).fetchone()
        rows = conn.execute(
            "SELECT metadata FROM wb_main_agent_message "
            "WHERE agent_id='agent' AND role='system'"
        ).fetchall()
    events = [
        json.loads(row["metadata"] or "{}").get("event")
        for row in rows
    ]
    assert session["status"] == "error"
    assert session["run_status"] == "failed"
    assert "执行线程异常退出" in (session["last_error"] or "")
    assert pending == 0
    assert task["status"] == "cancelled"
    assert events.count("run_error") == 1
    assert events.count("followup_cancelled") == 1


def test_queue_cancel_syncs_session_state(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    scheduler = client.app.state.workbench_scheduler
    with client.app.state.connect() as conn:
        conn.execute(
            "UPDATE wb_main_agent SET status='queued', run_status='queued', queue_id='q_cancel' "
            "WHERE id='agent'"
        )
        conn.execute(
            """
            INSERT INTO wb_queue(
                id, kind, item_id, attempt_id, repository_id, exclusive_write,
                status, wait_reason, lease, cancel_reliable, created, summary, error, request_id
            ) VALUES(
                'q_cancel', 'main_agent', 'agent', 'm', 'main-agent', 0,
                'running', '', '', 1, '2026-12-23T00:00:00+00:00', '取消同步测试', '', ''
            )
            """
        )
        conn.commit()
    result = scheduler.request_cancel("main_agent", "agent")
    assert result["status"] == "cancelled"
    deadline = monotonic() + 5
    while monotonic() < deadline:
        with client.app.state.connect() as conn:
            session = conn.execute(
                "SELECT status, run_status FROM wb_main_agent WHERE id='agent'"
            ).fetchone()
        if session["status"] == "cancelled":
            break
        sleep(0.02)
    assert session["status"] == "cancelled"
    assert session["run_status"] == "cancelled"


def test_cancel_stale_busy_session_settles_cancelled(tmp_path, monkeypatch):
    for index, queue_status in enumerate(("completed", "failed", "cancelled", None)):
        case = tmp_path / str(index)
        case.mkdir()
        client, path = setup_session(case, monkeypatch)
        with client.app.state.connect() as conn:
            conn.execute(
                "UPDATE wb_main_agent SET status='queued', run_status='queued', queue_id='q_stale' "
                "WHERE id='agent'"
            )
            if queue_status is not None:
                conn.execute(
                    """
                    INSERT INTO wb_queue(
                        id, kind, item_id, attempt_id, repository_id, exclusive_write,
                        status, wait_reason, lease, cancel_reliable, created, summary, error, request_id
                    ) VALUES(
                        'q_stale', 'main_agent', 'agent', 'm', 'main-agent', 0, ?,
                        '', '', 1, '2026-12-23T00:00:00+00:00', '残留状态', '残留错误', ''
                    )
                    """,
                    (queue_status,),
                )
            conn.commit()
        response = client.post(path + "/cancel")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["cancelled"] is True
        assert body["status"] == "cancelled"
        assert body["run_status"] == "cancelled"
        detail = client.get(path).json()
        assert detail["status"] == "cancelled"
        assert detail["run_status"] == "cancelled"


def test_startup_reconciles_sessions_with_terminal_queue(tmp_path, monkeypatch):
    client, _ = setup_session(tmp_path, monkeypatch)
    connect = client.app.state.connect
    scheduler = client.app.state.workbench_scheduler
    with connect() as conn:
        conn.execute(
            "UPDATE wb_main_agent SET status='queued', run_status='queued', queue_id='q_done' "
            "WHERE id='agent'"
        )
        conn.execute(
            """
            INSERT INTO wb_main_agent(
                id, requirement_id, requirement_title, repo_root, branch, worktree_path,
                base_commit, executor_kind, executor_id, status, run_status, queue_id,
                context_json, created, updated
            ) VALUES(
                'agent-failed', 'req-failed', '失败会话', ?, 'main', ?, 'base', 'cli', 'codex',
                'running', 'running', 'q_failed', '{}', '', ''
            )
            """,
            (str(tmp_path), str(tmp_path / "failed-worktree")),
        )
        conn.executemany(
            """
            INSERT INTO wb_queue(
                id, kind, item_id, attempt_id, repository_id, exclusive_write,
                status, wait_reason, lease, cancel_reliable, created, summary, error, request_id
            ) VALUES(
                ?, 'main_agent', ?, 'm', 'main-agent', 0, ?, '', '', 1,
                '2026-12-23T00:00:00+00:00', '启动核对', ?, ''
            )
            """,
            [
                ("q_done", "agent", "completed", ""),
                ("q_failed", "agent-failed", "failed", "子进程异常退出"),
            ],
        )
        conn.commit()
    main_agents.register(APIRouter(), connect, str(tmp_path / "main-agents.sqlite3"), scheduler)
    with connect() as conn:
        done = conn.execute(
            "SELECT status, run_status FROM wb_main_agent WHERE id='agent'"
        ).fetchone()
        failed = conn.execute(
            "SELECT status, run_status, last_error FROM wb_main_agent WHERE id='agent-failed'"
        ).fetchone()
    assert done["status"] == "waiting"
    assert done["run_status"] == "completed"
    assert failed["status"] == "error"
    assert failed["run_status"] == "failed"
    assert "子进程异常退出" in (failed["last_error"] or "")


def _insert_subtask(connect, task_id, status):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO wb_main_agent_task(
                id, agent_id, turn_message_id, title, task_type, instruction,
                permission, executor_kind, executor_id, executor_name, status,
                created, started, updated
            ) VALUES(?, 'agent', 'turn-1', ?, 'code_research', '只读调研',
                     'readonly', 'cli', 'codex', 'Codex CLI', ?,
                     '2026-12-26T00:00:00+00:00', ?, '2026-12-26T00:00:00+00:00')
            """,
            (
                task_id,
                f"残留任务 {task_id}",
                status,
                "2026-12-26T00:00:00+00:00" if status == "running" else "",
            ),
        )
        conn.commit()


def _subtask_statuses(connect, task_id):
    with connect() as conn:
        rows = conn.execute(
            "SELECT metadata FROM wb_main_agent_message WHERE agent_id='agent' ORDER BY rowid",
        ).fetchall()
    statuses = []
    for row in rows:
        try:
            metadata = json.loads(row["metadata"] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        if metadata.get("event") == "subtask_status" and metadata.get("task_id") == task_id:
            statuses.append(metadata.get("status"))
    return statuses


def test_stale_subtasks_reconcile_on_startup_read_and_wait(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    connect = client.app.state.connect
    scheduler = client.app.state.workbench_scheduler
    _insert_subtask(connect, "task-stale-startup", "running")

    main_agents.register(APIRouter(), connect, str(tmp_path / "main-agents.sqlite3"), scheduler)
    with connect() as conn:
        row = conn.execute(
            "SELECT status, error, finished FROM wb_main_agent_task WHERE id='task-stale-startup'",
        ).fetchone()
    assert row["status"] == "failed"
    assert "未回写" in row["error"]
    assert row["finished"]
    assert _subtask_statuses(connect, "task-stale-startup") == ["failed"]

    _insert_subtask(connect, "task-stale-read", "running")
    detail = client.get(path).json()
    task = next(item for item in detail["context_packet"]["tasks"] if item["id"] == "task-stale-read")
    assert task["status"] == "failed"

    _insert_subtask(connect, "task-stale-wait", "queued")
    tasks = main_agents._wait_for_task_rows(
        connect, "agent", ["task-stale-wait"], timeout=2.0,
    )
    assert tasks[0]["status"] == "failed"


def test_cancelling_main_agent_terminates_and_settles_running_subtask(tmp_path, monkeypatch):
    client, _ = setup_session(tmp_path, monkeypatch)
    connect = client.app.state.connect
    _insert_subtask(connect, "task-live", "queued")
    started, killed = threading.Event(), threading.Event()

    class FakeProcess:
        def poll(self):
            return 1 if killed.is_set() else None

        def kill(self):
            killed.set()

    def fake_harness(**kwargs):
        kwargs["on_process"](FakeProcess())
        started.set()
        assert killed.wait(5), "取消主 Agent 后子任务进程仍未终止"
        return SimpleNamespace(
            ok=False, text="", error="已终止", exit_code=-1, commands=[], file_changes=[],
        )

    monkeypatch.setattr(main_agents.harness, "run_cli_harness", fake_harness)
    worker = threading.Thread(
        target=main_agents._run_subtask,
        args=(connect, "agent", "task-live"),
        daemon=True,
    )
    worker.start()
    try:
        assert started.wait(5)
        assert main_agents._subtask_is_active("task-live")
        with connect() as conn:
            changed = main_agents._cancel_agent_subtasks(conn, "agent")
            conn.commit()
        assert changed in (0, 1)
        assert killed.wait(5)
        worker.join(5)
        assert not worker.is_alive()
    finally:
        killed.set()
        worker.join(2)

    assert not main_agents._subtask_is_active("task-live")
    with connect() as conn:
        row = conn.execute(
            "SELECT status, error, finished FROM wb_main_agent_task WHERE id='task-live'",
        ).fetchone()
    assert row["status"] == "cancelled"
    assert "已取消" in row["error"]
    assert row["finished"]
    assert _subtask_statuses(connect, "task-live") == ["running", "cancelled"]


def test_terminal_main_agent_queue_state_cascades_to_subtasks(tmp_path, monkeypatch):
    client, _ = setup_session(tmp_path, monkeypatch)
    connect = client.app.state.connect
    _insert_subtask(connect, "task-cascade", "running")
    with connect() as conn:
        conn.execute(
            """
            UPDATE wb_main_agent
            SET status='running', run_status='running', queue_id='q-cancel'
            WHERE id='agent'
            """,
        )
        conn.commit()
        changed, _, outcome = main_agents._apply_queue_terminal_state(
            conn, "agent", "q-cancel", "cancelled",
        )
        conn.commit()
    assert changed is True
    assert outcome["run_status"] == "cancelled"
    with connect() as conn:
        task = conn.execute(
            "SELECT status, error FROM wb_main_agent_task WHERE id='task-cascade'",
        ).fetchone()
    assert task["status"] == "cancelled"
    assert "已取消" in task["error"]


def test_subtask_timeout_defaults_and_env_override(monkeypatch):
    monkeypatch.delenv("FLOWPILOT_SUBTASK_TIMEOUT", raising=False)
    assert main_agents._subtask_timeout_seconds() == 1800
    monkeypatch.setenv("FLOWPILOT_SUBTASK_TIMEOUT", "900")
    assert main_agents._subtask_timeout_seconds() == 900
    monkeypatch.setenv("FLOWPILOT_SUBTASK_TIMEOUT", "0")
    assert main_agents._subtask_timeout_seconds() is None
    monkeypatch.setenv("FLOWPILOT_SUBTASK_TIMEOUT", "not-a-number")
    assert main_agents._subtask_timeout_seconds() == 1800


def test_run_subtask_uses_configured_timeout(tmp_path, monkeypatch):
    client, _ = setup_session(tmp_path, monkeypatch)
    connect = client.app.state.connect
    _insert_subtask(connect, "task-timeout-env", "queued")
    seen = {}

    def fake_harness(**kwargs):
        seen["timeout"] = kwargs["timeout"]
        return SimpleNamespace(
            ok=True, text="完成", error="", exit_code=0,
            commands=[], file_changes=[], metadata={},
        )

    monkeypatch.setattr(main_agents.harness, "run_cli_harness", fake_harness)
    monkeypatch.delenv("FLOWPILOT_SUBTASK_TIMEOUT", raising=False)
    main_agents._run_subtask(connect, "agent", "task-timeout-env")
    assert seen["timeout"] == 1800
    with connect() as conn:
        task = conn.execute(
            "SELECT status FROM wb_main_agent_task WHERE id='task-timeout-env'",
        ).fetchone()
    assert task["status"] == "done"


def test_wait_for_task_rows_yields_to_pending_steer_message(tmp_path, monkeypatch):
    client, _ = setup_session(tmp_path, monkeypatch)
    connect = client.app.state.connect
    _insert_subtask(connect, "task-steer-wait", "running")
    main_agents._register_active_subtask("task-steer-wait", "agent")
    try:
        with connect() as conn:
            conn.execute(
                "INSERT INTO wb_main_agent_followup(id, agent_id, content, created, metadata) "
                "VALUES('follow-steer','agent','先回我这条','2026-12-26T00:00:01+00:00','{}')",
            )
            conn.commit()
        began = monotonic()
        tasks = main_agents._wait_for_task_rows(
            connect, "agent", ["task-steer-wait"], timeout=10.0,
        )
        assert monotonic() - began < 2.0
        assert tasks[0]["status"] == "running"
    finally:
        main_agents._release_active_subtask("task-steer-wait")


def test_wait_for_task_rows_ignores_queued_message(tmp_path, monkeypatch):
    client, _ = setup_session(tmp_path, monkeypatch)
    connect = client.app.state.connect
    _insert_subtask(connect, "task-queue-wait", "running")
    main_agents._register_active_subtask("task-queue-wait", "agent")
    try:
        with connect() as conn:
            conn.execute(
                "INSERT INTO wb_main_agent_followup(id, agent_id, content, created, metadata) "
                "VALUES('follow-queue','agent','排队消息','2026-12-26T00:00:01+00:00',?)",
                (json.dumps({"delivery": "queue"}),),
            )
            conn.commit()
        began = monotonic()
        tasks = main_agents._wait_for_task_rows(
            connect, "agent", ["task-queue-wait"], timeout=0.5,
        )
        assert monotonic() - began >= 0.4
        assert tasks[0]["status"] == "running"
    finally:
        main_agents._release_active_subtask("task-queue-wait")


def test_wait_tasks_returns_early_when_user_message_arrives(tmp_path, monkeypatch):
    client, path = setup_session(tmp_path, monkeypatch)
    connect = client.app.state.connect
    _insert_subtask(connect, "task-wait-live", "running")
    main_agents._register_active_subtask("task-wait-live", "agent")
    started = threading.Event()
    wait_results = []
    steered = []

    def run_turn(**kwargs):
        if kwargs["user_input"] == "第一条":
            started.set()
            wait_results.append(kwargs["on_tool"](
                "wait_tasks",
                {"task_ids": ["task-wait-live"], "timeout_seconds": 20},
                "call-1",
                "turn-1",
            ))
            deadline = monotonic() + 5
            while monotonic() < deadline:
                candidate = kwargs["next_steer"]("thread", "turn-1")
                if candidate:
                    steered.append(candidate["text"])
                    kwargs["on_steered"](
                        candidate, "thread", "turn-1", {"turnId": "turn-1"},
                    )
                    break
                sleep(0.01)
        return {
            "external_session_id": "thread",
            "external_turn_id": "turn-1",
            "reply": "收到补充。",
        }

    monkeypatch.setattr(codex_main_agent, "run_turn", run_turn)
    try:
        first = client.post(path + "/messages", json={"content": "第一条"})
        assert first.status_code == 202, first.text
        assert started.wait(5)
        began = monotonic()
        followup = client.post(path + "/messages", json={"content": "先回我这条"})
        assert followup.status_code == 202, followup.text
        assert followup.json()["delivery"] == "steer"
        detail = wait_for_status(client, path, "waiting")
        assert monotonic() - began < 5
        assert wait_results and wait_results[0].get("user_message_pending") is True
        assert steered == ["先回我这条"]
        assert [item["content"] for item in detail["messages"]] == [
            "第一条", "先回我这条", "收到补充。",
        ]
    finally:
        main_agents._release_active_subtask("task-wait-live")


class _StaticThread:
    def __init__(self, alive=True):
        self.alive = alive
        self.instances = []

    def factory(self, *args, **kwargs):
        thread = SimpleNamespace(start=lambda: None, kwargs=kwargs)
        self.instances.append(thread)
        return thread

    def is_alive(self):
        return self.alive


def _insert_execution_task(
    connect,
    task_id,
    *,
    status="queued",
    task_type="code_research",
    instruction="只读调研",
    scope="",
    title=None,
    turn_message_id="turn-1",
    agent_id="agent",
):
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO wb_main_agent_task(
                id, agent_id, turn_message_id, title, task_type, instruction, scope,
                permission, executor_kind, executor_id, executor_name, status,
                created, started, updated
            ) VALUES(?, ?, ?, ?, ?, ?, ?, 'readonly', 'cli', 'codex', 'Codex CLI', ?,
                     '2026-12-26T00:00:00+00:00', ?, '2026-12-26T00:00:00+00:00')
            """,
            (
                task_id,
                agent_id,
                turn_message_id,
                title or f"任务 {task_id}",
                task_type,
                instruction,
                scope,
                status,
                "2026-12-26T00:00:00+00:00" if status == "running" else "",
            ),
        )
        conn.commit()


def _fake_dispatch_create(created):
    def create(conn, agent, message_id, args):
        task_id = f"dispatched-{len(created) + 1}"
        created.append(dict(args))
        conn.execute(
            """
            INSERT INTO wb_main_agent_task(
                id, agent_id, turn_message_id, title, task_type, instruction, scope,
                permission, executor_kind, executor_id, executor_name, status, created, updated
            ) VALUES(?, ?, ?, ?, ?, ?, ?, 'readonly', 'cli', 'codex', 'Codex CLI', 'queued',
                     '2026-12-26T00:00:00+00:00', '2026-12-26T00:00:00+00:00')
            """,
            (
                task_id,
                agent["id"],
                message_id,
                str(args.get("title") or ""),
                str(args.get("task_type") or ""),
                str(args.get("instruction") or ""),
                str(args.get("scope") or ""),
            ),
        )
        return {"ok": True, "task_id": task_id}

    return create


def test_unfinished_subtask_capacity_blocks_and_releases_after_completion(tmp_path, monkeypatch):
    client, _ = setup_session(tmp_path, monkeypatch)
    connect = client.app.state.connect
    with connect() as conn:
        conn.execute("UPDATE wb_main_agent_settings SET max_unfinished_tasks=2 WHERE id=1")
        conn.commit()
    _insert_execution_task(connect, "cap-running", status="running")
    _insert_execution_task(connect, "cap-queued", status="queued")
    main_agents._register_active_subtask("cap-running", "agent")
    main_agents._register_active_subtask("cap-queued", "agent")
    created = []
    monkeypatch.setattr(main_agents, "_create_subtask", _fake_dispatch_create(created))
    state = {"task_ids": [], "observed": set()}
    args = {
        "title": "补充切片",
        "task_type": "requirement_planning",
        "instruction": "给出下一步实施步骤",
        "scope": "只读",
    }
    try:
        blocked = main_agents._execute_tool(
            connect, {"id": "agent"}, "turn-2", "delegate_task", json.dumps(args), state,
        )
        assert blocked["ok"] is False
        assert blocked["limit"] == 2
        assert blocked["unfinished"] == 2
        assert "未完成子任务" in blocked["error"]
        assert "wait_tasks" in blocked["error"]
        assert "等待" in blocked["error"]
        assert created == []

        with connect() as conn:
            conn.execute(
                "UPDATE wb_main_agent_task SET status='done', finished=? WHERE id='cap-running'",
                ("2026-12-26T00:01:00+00:00",),
            )
            conn.commit()
        main_agents._release_active_subtask("cap-running")

        threads = _StaticThread()
        monkeypatch.setattr(main_agents.threading, "Thread", threads.factory)
        allowed = main_agents._execute_tool(
            connect, {"id": "agent"}, "turn-2", "delegate_task", json.dumps(args), state,
        )
        assert allowed["ok"] is True, allowed
        assert allowed["task_id"] == "dispatched-1"
        assert len(created) == 1
        with connect() as conn:
            assert main_agents._unfinished_task_count(conn, "agent") == 2
    finally:
        for task_id in ("cap-running", "cap-queued", "dispatched-1"):
            main_agents._release_active_subtask(task_id)


def test_single_turn_dispatches_more_than_eight_within_capacity(tmp_path, monkeypatch):
    client, _ = setup_session(tmp_path, monkeypatch)
    connect = client.app.state.connect
    created = []
    monkeypatch.setattr(main_agents, "_create_subtask", _fake_dispatch_create(created))
    monkeypatch.setattr(main_agents.threading, "Thread", _StaticThread().factory)
    state = {"task_ids": [], "observed": set()}
    results = []
    try:
        for index in range(12):
            args = {
                "title": f"独立调研 {index}",
                "task_type": "code_research",
                "instruction": f"核对模块入口 {index}",
                "scope": f"backend/module_{index}.py",
            }
            results.append(main_agents._execute_tool(
                connect,
                {"id": "agent"},
                "turn-many",
                "delegate_task",
                json.dumps(args, ensure_ascii=False),
                state,
            ))
        assert all(result["ok"] for result in results)
        assert len(created) == 12
        assert len(state["task_ids"]) == 12
    finally:
        for task_id in state["task_ids"]:
            main_agents._release_active_subtask(task_id)


def test_duplicate_dispatch_reuses_existing_task_without_consuming_capacity(tmp_path, monkeypatch):
    client, _ = setup_session(tmp_path, monkeypatch)
    connect = client.app.state.connect
    created = []
    monkeypatch.setattr(main_agents, "_create_subtask", _fake_dispatch_create(created))
    threads = _StaticThread()
    monkeypatch.setattr(main_agents.threading, "Thread", threads.factory)
    state = {"task_ids": [], "observed": set()}

    def dispatch(title, task_type="code_research", scope="frontend", instruction="核对入口", turn="turn-1", current=None):
        args = {
            "title": title,
            "task_type": task_type,
            "scope": scope,
            "instruction": instruction,
        }
        return main_agents._execute_tool(
            connect, {"id": "agent"}, turn, "delegate_task", json.dumps(args),
            current if current is not None else state,
        )

    try:
        first = dispatch("前端调研")
        assert first["ok"] is True and first["task_id"] == "dispatched-1"
        duplicate = dispatch("重新调研前端", scope=" frontend ")
        assert duplicate["ok"] is True
        assert duplicate["reused"] is True
        assert duplicate["task_id"] == first["task_id"]
        assert len(created) == 1

        different = dispatch("后端调研", scope="backend", instruction="核对接口")
        assert different["ok"] is True and different["task_id"] == "dispatched-2"
        assert len(created) == 2

        other_turn = {"task_ids": [], "observed": set()}
        duplicate_other_turn = dispatch("前端调研", turn="turn-2", current=other_turn)
        assert duplicate_other_turn["reused"] is True
        assert duplicate_other_turn["task_id"] == first["task_id"]
        assert len(created) == 2
        assert first["task_id"] in other_turn["task_ids"]
        assert len(threads.instances) == 2
    finally:
        for task_id in ("dispatched-1", "dispatched-2"):
            main_agents._release_active_subtask(task_id)


def test_repeated_failed_subtask_is_not_dispatched_again(tmp_path, monkeypatch):
    client, _ = setup_session(tmp_path, monkeypatch)
    connect = client.app.state.connect
    for index in range(2):
        _insert_execution_task(
            connect,
            f"failed-{index}",
            status="failed",
            task_type="implementation_general",
            instruction="实现模块",
            scope="backend/a.py",
            turn_message_id="turn-3",
        )
    calls = []
    monkeypatch.setattr(
        main_agents,
        "_create_subtask",
        lambda *args, **kwargs: calls.append(args) or {"ok": True, "task_id": "unexpected"},
    )
    args = {
        "title": "再次实现同一模块",
        "task_type": "implementation_general",
        "instruction": "实现模块",
        "scope": "backend/a.py",
    }
    result = main_agents._execute_tool(
        connect, {"id": "agent"}, "turn-3", "delegate_task", json.dumps(args),
        {"task_ids": [], "observed": set()},
    )
    assert result["ok"] is False
    assert result["loop_detected"] is True
    assert "失败 2 次" in result["error"]
    assert "停止" in result["error"]
    assert calls == []


def test_repeated_invalid_delegate_call_is_short_circuited(tmp_path, monkeypatch):
    client, _ = setup_session(tmp_path, monkeypatch)
    connect = client.app.state.connect
    calls = []

    def reject(conn, agent, message_id, args):
        calls.append(dict(args))
        return {"ok": False, "error": "子任务缺少 title 或 instruction。"}

    monkeypatch.setattr(main_agents, "_create_subtask", reject)
    state = {"task_ids": [], "observed": set()}
    args = {"task_type": "code_research", "instruction": "核对入口"}
    first = main_agents._execute_tool(
        connect, {"id": "agent"}, "turn-4", "delegate_task", json.dumps(args), state,
    )
    second = main_agents._execute_tool(
        connect, {"id": "agent"}, "turn-4", "delegate_task", json.dumps(args), state,
    )
    third = main_agents._execute_tool(
        connect, {"id": "agent"}, "turn-4", "delegate_task", json.dumps(args), state,
    )
    assert first["ok"] is False and "loop_detected" not in first
    assert second["ok"] is False and second["loop_detected"] is True
    assert third["ok"] is False and third["loop_detected"] is True
    assert "停止重复处理" in third["error"]
    assert len(calls) == 2


def test_dead_subtask_thread_is_reconciled_and_releases_capacity(tmp_path, monkeypatch):
    client, _ = setup_session(tmp_path, monkeypatch)
    connect = client.app.state.connect
    _insert_execution_task(connect, "dead-task", status="running")
    _insert_execution_task(connect, "live-task", status="queued")
    dead = main_agents._register_active_subtask("dead-task", "agent")
    dead["thread"] = _StaticThread(alive=False)
    live = main_agents._register_active_subtask("live-task", "agent")
    live["thread"] = _StaticThread(alive=True)
    try:
        with connect() as conn:
            changed = main_agents.reconcile_stale_subtasks(conn, "agent")
            conn.commit()
        assert changed == 1
        assert not main_agents._subtask_is_active("dead-task")
        assert main_agents._subtask_is_active("live-task")
        with connect() as conn:
            dead_row = conn.execute(
                "SELECT status, error FROM wb_main_agent_task WHERE id='dead-task'",
            ).fetchone()
            live_row = conn.execute(
                "SELECT status FROM wb_main_agent_task WHERE id='live-task'",
            ).fetchone()
            assert main_agents._unfinished_task_count(conn, "agent") == 1
        assert dead_row["status"] == "failed"
        assert "未回写" in dead_row["error"]
        assert live_row["status"] == "queued"
    finally:
        main_agents._release_active_subtask("dead-task")
        main_agents._release_active_subtask("live-task")
