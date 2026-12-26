import io
import json
import subprocess
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from harness import cli_runner


WARNING = {"type": "error", "message": "Configuration warning: unused key"}
START = {"type": "thread.started", "thread_id": "thread-1"}
MESSAGE = {"type": "agent_message", "message": "已处理文件"}


@pytest.fixture
def invoke(monkeypatch, tmp_path):
    cli = cli_runner.cli_agents
    monkeypatch.setattr(cli, "codex_adapter", SimpleNamespace(executable=lambda: "codex"))
    monkeypatch.setattr(cli_runner, "snapshot_worktree_status", lambda path: {})

    def run(*events, code=0, stderr="", actor="conflict_agent", timeout=False, **kwargs):
        args = []

        def wait(**options):
            if timeout:
                raise subprocess.TimeoutExpired("codex", 1)

        def process(argv, **options):
            args.extend(argv)
            data = "\n".join(json.dumps(event) for event in events)
            return nullcontext(SimpleNamespace(
                stdin=io.BytesIO(), stdout=io.BytesIO(data.encode()), stderr=io.BytesIO(stderr.encode()),
                returncode=code, wait=wait,
            ))

        monkeypatch.setattr(cli, "managed_process", process)
        result = cli_runner.run_cli_harness(
            "codex", "task", "turn", actor, "codex", "处理", str(tmp_path),
            include_codex_stderr=True, **kwargs,
        )
        return result, args
    return run


@pytest.mark.parametrize("event", [
    {"type": "error", "severity": "warning", "message": "optional feature unavailable"},
    {"type": "error", "message": "[WARN] Configuration warning: old setting"},
])
def test_nonfatal_diagnostics_require_successful_turn(invoke, event):
    assert invoke(event, MESSAGE, {"type": "turn.completed"})[0].ok
    assert not invoke(event)[0].ok
    assert not invoke(event, MESSAGE, code=1)[0].ok
    assert not invoke(event, MESSAGE, {"type": "turn.failed", "message": "failed"})[0].ok


def test_warning_and_success(invoke):
    result, args = invoke(START, WARNING, MESSAGE, {"type": "turn.completed"}, stderr="WARN config")
    assert result.ok and result.text == MESSAGE["message"]
    assert result.metadata["external_session_id"] == "thread-1"
    assert any(e["detail"] == WARNING["message"] for e in result.events)
    assert not any(e["kind"] == "error" for e in result.events)
    assert args[:4] == ["codex", "-a", "never", "exec"]
    assert args[args.index("-s") + 1] == "workspace-write"
    assert args[-1] == "-"


@pytest.mark.parametrize("mode,sandbox", [("readonly", "read-only"), ("code", "workspace-write")])
def test_resume_options(invoke, mode, sandbox):
    result, args = invoke(MESSAGE, mode=mode, resume_session_id="thread-1", model="test",
                          reasoning_effort="high", extra_args=["--ephemeral"])
    assert result.ok
    assert args[:7] == ["codex", "-a", "never", "exec", "-s", sandbox, "resume"]
    assert args[7:] == ["--json", "--skip-git-repo-check", "-c", 'model="test"',
                        "-c", 'model_reasoning_effort="high"', "--ephemeral", "thread-1", "-"]


@pytest.mark.parametrize("code", [0, 1])
def test_failed_turn_preserves_progress(invoke, code):
    command = {"type": "item.completed", "item": {
        "type": "command_execution", "id": "cmd", "command": "pytest", "exit_code": 0,
    }}
    result, _ = invoke(START, WARNING, command, MESSAGE, {"type": "error", "message": "retry"},
                       {"type": "turn.failed", "error": {"message": "quota exceeded"}}, code=code)
    assert not result.ok and result.exit_code == code
    assert "quota exceeded" in result.error and "warning" not in result.error
    assert result.commands[0]["command"] == "pytest"
    assert result.metadata["external_session_id"] == "thread-1"
    assert result.text == MESSAGE["message"]


@pytest.mark.parametrize("messages", [(), (MESSAGE,)])
def test_stderr_error_with_warning(invoke, messages):
    result, _ = invoke(WARNING, *messages, code=2, stderr="error: session not found\nConfiguration warning: x")
    assert not result.ok and "session not found" in result.error
    assert "Configuration warning" not in result.error
    assert "session not found" in result.metadata["stderr_tail"]


def test_no_false_success(invoke):
    for event in (WARNING, {"type": "error", "message": "invalid config.toml"},
                  {"type": "turn.failed", "message": WARNING["message"]}):
        result, _ = invoke(event)
        assert not result.ok


@pytest.mark.parametrize("event", [
    {"type": "error", "message": "Unknown configuration key `foo`; ignoring it"},
    {"type": "error", "message": "[WARN] unrecognized setting `foo`, skipped"},
    {"type": "error", "message": "配置项 `foo` 不识别，已忽略"},
    {"type": "item.completed", "item": {
        "type": "error", "message": "Unknown configuration key `foo`; ignoring it",
    }},
])
def test_unknown_config_warning_does_not_fail_successful_turn(invoke, event):
    result, _ = invoke(event, MESSAGE, {"type": "turn.completed"})
    assert result.ok and result.text == MESSAGE["message"]
    assert not any(item["kind"] == "error" for item in result.events)


@pytest.mark.parametrize("event", [
    {"type": "error", "message": "Warning: config reload failed"},
    {"type": "error", "message": "Unknown configuration key `foo` was not ignored"},
    {"type": "error", "message": "error: failed to load configuration"},
    {"type": "item.completed", "item": {
        "type": "error", "message": "Warning: config reload failed",
    }},
])
def test_real_config_errors_are_not_downgraded(invoke, event):
    result, _ = invoke(event, MESSAGE, {"type": "turn.completed"})
    assert not result.ok


def test_stderr_error_is_not_hidden_by_warning_prefix(invoke):
    result, _ = invoke(WARNING, MESSAGE, {"type": "turn.completed"},
                       stderr="warning: error: failed to write output")
    assert not result.ok and "failed to write output" in result.error


def test_idle_budget_resets_on_activity_and_expires_on_silence(monkeypatch):
    clock = [0]
    activity = [0]
    waits = []
    def wait(timeout):
        waits.append(timeout)
        clock[0] += timeout
        activity[0] = 500
        raise subprocess.TimeoutExpired("cli", timeout)
    cli = cli_runner.cli_agents
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    with pytest.raises(subprocess.TimeoutExpired):
        cli._wait_for_cli_output(SimpleNamespace(wait=wait), 600, lambda: activity[0])
    assert waits == [600, 500]


def test_timeout_retains_thread(invoke):
    result, _ = invoke(START, MESSAGE, timeout=True)
    assert not result.ok and result.metadata["timed_out"]
    assert result.metadata["external_session_id"] == "thread-1"
    assert result.text == MESSAGE["message"]


def test_main_agent_unchanged(invoke):
    result, args = invoke(WARNING, MESSAGE, actor="main_agent", resume_session_id="existing")
    assert not result.ok and WARNING["message"] in result.error
    assert args == ["codex", "exec", "resume", "existing", "--json", "-s",
                    "workspace-write", "--skip-git-repo-check", "-"]
