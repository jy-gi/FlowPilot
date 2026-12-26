from __future__ import annotations

import json
import time
from typing import Any, Callable

import cli_agents
import sqlite_runtime
from harness.sandbox import diff_worktree_snapshots, snapshot_worktree_status
from harness.types import HarnessEvent, HarnessResult


_MAX_EVENT_DETAIL = 4000
_MAX_RAW_LOG = 16000
_STDOUT_PROGRESS_INTERVAL = 1.0
_MAX_STDOUT_PROGRESS_EVENTS = 12


def _clip(text: Any, limit: int) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[:limit].rstrip() + "\n…（已截断）"


def _tail(text: Any, *, max_lines: int = 40, max_chars: int = 4000) -> str:
    value = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = value.splitlines()
    tail = "\n".join(lines[-max_lines:]).strip()
    if len(tail) > max_chars:
        tail = tail[-max_chars:]
    return tail


def _raw_log(text: Any) -> dict[str, Any]:
    value = str(text or "")
    bounded = value[:_MAX_RAW_LOG]
    return {
        "raw": bounded,
        "truncated": len(value) > len(bounded),
        "chars": len(value),
    }


def _event_group_key(event: dict[str, Any]) -> tuple[str, ...]:
    kind = str(event.get("kind") or "progress")
    if kind in ("command", "file_change", "tool_call"):
        return (kind,)
    return (kind, str(event.get("title") or ""))


def _event_signature(event: dict[str, Any]) -> tuple[str, str, str, str]:
    kind = str(event.get("kind") or "progress")
    title = str(event.get("title") or "")
    detail = str(event.get("detail") or "")
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    try:
        data_text = json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        data_text = str(data)
    return kind, title, detail, data_text


def aggregate_cli_events(raw_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    order: list[tuple[str, ...]] = []
    for index, raw in enumerate(raw_events):
        if not isinstance(raw, dict):
            continue
        event = {
            "kind": str(raw.get("kind") or "progress"),
            "title": str(raw.get("title") or ""),
            "detail": str(raw.get("detail") or ""),
            "data": raw.get("data") if isinstance(raw.get("data"), dict) else {},
        }
        if event["kind"] == "image":
            key = ("__image__", str(index))
        else:
            key = _event_group_key(event)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(event)

    aggregated: list[dict[str, Any]] = []
    for key in order:
        items = groups[key]
        kind = items[0]["kind"]
        if kind == "image":
            event = items[0]
            aggregated.append({
                "kind": "image",
                "title": event["title"] or "查看图像",
                "detail": _clip(event["detail"], _MAX_EVENT_DETAIL),
                "data": dict(event["data"]),
            })
            continue
        base_title = items[0]["title"] or "CLI 事件"
        lines: list[str] = []
        for item in items:
            detail = item["detail"].strip()
            if len(items) > 1 or kind in ("command", "file_change", "tool_call"):
                label = item["title"] or base_title
                lines.append(f"{label}: {detail}" if detail else label)
            elif detail:
                lines.append(detail)

        if kind == "command":
            command_ids = {
                str((item.get("data") or {}).get("item_id"))
                for item in items
                if (item.get("data") or {}).get("item_id")
            }
            command_names = {
                str((item.get("data") or {}).get("command") or "")
                for item in items
                if (item.get("data") or {}).get("command")
            }
            count = len(command_ids) or len(command_names) or len(items)
            title = f"命令执行 × {count}"
        elif kind == "file_change":
            paths = {
                str(change.get("path") or "")
                for item in items
                for change in ((item.get("data") or {}).get("changes") or [])
                if isinstance(change, dict) and change.get("path")
            }
            count = len(paths) or len(items)
            title = f"文件变更 × {count}"
        elif len(items) > 1:
            title = f"{base_title} × {len(items)}"
        else:
            title = base_title

        summary_items = []
        for item in items[:12]:
            item_data = dict(item.get("data") or {})
            if "output" in item_data:
                item_data["output"] = _clip(item_data["output"], 400)
            if isinstance(item_data.get("changes"), list):
                item_data["changes"] = item_data["changes"][:20]
            summary_items.append({
                "title": item["title"],
                "detail": _clip(item["detail"], 800),
                "data": item_data,
            })
        aggregated.append({
            "kind": kind,
            "title": title,
            "detail": _clip("\n".join(lines), _MAX_EVENT_DETAIL),
            "data": {
                "count": len(items),
                "items": summary_items,
            },
        })
    return aggregated


def _commands_from_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    commands: list[dict[str, Any]] = []
    seen: set[str] = set()
    for event in events:
        if event.get("kind") != "command":
            continue
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if data.get("phase") != "completed":
            continue
        command = str(data.get("command") or event.get("detail") or "")
        item_id = str(data.get("item_id") or command)
        if item_id in seen:
            continue
        seen.add(item_id)
        commands.append({
            "command": command,
            "exit_code": data.get("exit_code"),
            "status": data.get("status") or "",
        })
    return commands


def run_cli_harness(
    agent_id: str,
    task_id: str,
    turn_message_id: str,
    actor: str,
    executor_id: str,
    prompt: str,
    worktree_path: str,
    mode: str = "code",
    model: str = "",
    reasoning_effort: str = "",
    timeout: int | None = 300,
    conn: Any | None = None,
    on_event: Callable[[Any], None] | None = None,
    on_process: Callable[[Any], None] | None = None,
    extra_args: list[str] | None = None,
    env_overrides: dict[str, str] | None = None,
    resume_session_id: str = "",
    include_codex_stderr: bool = False,
    bind_runtime: bool = True,
) -> HarnessResult:
    events: list[dict[str, Any]] = []
    tool_calls: list[dict[str, Any]] = []
    commands: list[dict[str, Any]] = []
    streamed_events: list[dict[str, Any]] = []

    def _emit(
        kind: str,
        title: str,
        detail: str = "",
        data: dict[str, Any] | None = None,
        *,
        record: bool = True,
        notify: bool = True,
    ):
        ev = HarnessEvent(
            id=str(__import__("uuid").uuid4()),
            kind=kind,
            actor=actor,
            agent_id=agent_id,
            task_id=task_id,
            turn_message_id=turn_message_id,
            title=title,
            detail=detail,
            data=data or {},
        )
        d = ev.to_dict()
        if record:
            events.append(d)
            if len(events) > 120:
                events.pop(0)  # keep recent 120
        if notify and on_event:
            try:
                on_event(d)
            except Exception:
                pass

    def _emit_raw(
        event: dict[str, Any],
        *,
        track_stream: bool = False,
        record: bool = True,
        notify: bool = True,
    ):
        normalized = {
            "kind": str(event.get("kind") or "progress"),
            "title": str(event.get("title") or ""),
            "detail": str(event.get("detail") or ""),
            "data": event.get("data") if isinstance(event.get("data"), dict) else {},
        }
        _emit(
            normalized["kind"],
            normalized["title"],
            normalized["detail"],
            normalized["data"],
            record=record,
            notify=notify,
        )
        if track_stream:
            streamed_events.append(normalized)

    def _emit_structured(raw_events: list[dict[str, Any]], *, skip_file_change: bool = False):
        for event in aggregate_cli_events(raw_events):
            if skip_file_change and event.get("kind") == "file_change":
                continue
            _emit_raw(event)

    def _emit_unstreamed(raw_events: list[dict[str, Any]], *, skip_file_change: bool = False):
        if not streamed_events:
            _emit_structured(raw_events, skip_file_change=skip_file_change)
            return
        remaining = list(raw_events)
        for streamed in streamed_events:
            signature = _event_signature(streamed)
            for index, candidate in enumerate(remaining):
                if _event_signature(candidate) == signature:
                    remaining.pop(index)
                    break
        for event in remaining:
            if skip_file_change and event.get("kind") == "file_change":
                continue
            _emit_raw(event)
        for event in aggregate_cli_events(streamed_events):
            if skip_file_change and event.get("kind") == "file_change":
                continue
            _emit_raw(event, record=True, notify=False)

    def _emit_cli_log(stderr_text: str, *, failure: bool = False):
        if not stderr_text.strip():
            return
        _emit(
            "progress",
            "CLI 日志",
            _tail(stderr_text, max_lines=40 if failure else 60, max_chars=4000),
            {"stream": "stderr", **_raw_log(stderr_text)},
        )

    if bind_runtime:
        if executor_id == "flowpilot-deepseek" and conn is not None:
            env_overrides = {**(env_overrides or {}),
                             "FP_DS_DB": conn.execute("PRAGMA database_list").fetchone()[2],
                             "FP_DS_AGENT": agent_id, "FP_DS_TASK": task_id, "FP_DS_TURN": turn_message_id,
                             "FP_DS_ACTOR": actor}
    else:
        env_overrides = {
            **(env_overrides or {}),
            "FLOWPILOT_HARNESS_STANDALONE": "1",
            "FLOWPILOT_HARNESS_MODE": str(mode or ""),
            "FLOWPILOT_HARNESS_WORKTREE": str(worktree_path or ""),
        }

    if conn is not None:
        sqlite_runtime.release_write_transaction(conn, f"启动 CLI 执行器 {executor_id}")
    before_snap = snapshot_worktree_status(worktree_path)

    stdout_lines: list[str] = []
    stderr_lines: list[str] = []
    last_progress_at = time.monotonic()
    stdout_progress_events = 0
    conflict_codex = actor == "conflict_agent" and executor_id == "codex"
    codex_options = {"conflict_codex": True} if conflict_codex else {}
    codex_parser = (
        cli_agents.CodexOutputParser(conflict_codex=conflict_codex)
        if executor_id == "codex" else None
    )
    structured_parser = codex_parser or cli_agents.StructuredOutputParser(executor_id)

    def _on_output(stream_name: str, line: str):
        nonlocal last_progress_at, stdout_progress_events
        if stream_name == "stderr":
            stderr_lines.append(line)
            return
        stdout_lines.append(line)
        parsed = structured_parser.feed_line(line)
        recognized = bool(parsed.get("recognized"))
        if recognized:
            for event in parsed.get("events") or []:
                if isinstance(event, dict):
                    _emit_raw(event, track_stream=True, record=False, notify=True)
        if codex_parser is not None or recognized:
            return
        text_line = str(line or "").strip()
        if not text_line or stdout_progress_events >= _MAX_STDOUT_PROGRESS_EVENTS:
            return
        now_mono = time.monotonic()
        if now_mono - last_progress_at < _STDOUT_PROGRESS_INTERVAL:
            return
        last_progress_at = now_mono
        stdout_progress_events += 1
        _emit(
            "progress",
            "CLI 输出进度",
            _clip(text_line, 800),
            {"stream": "stdout", "line": text_line[:2000], "throttled": True},
        )

    def _emit_snapshot_file_changes():
        if not file_changes:
            return
        streamed_paths = set()
        for event in streamed_events:
            if event.get("kind") != "file_change":
                continue
            for change in (event.get("data") or {}).get("changes") or []:
                if isinstance(change, dict) and change.get("path"):
                    streamed_paths.add(str(change["path"]))
        pending = [item for item in file_changes if item["path"] not in streamed_paths]
        if not pending:
            return
        _emit(
            "file_change",
            f"文件变更 × {len(pending)}",
            "\n".join(f"{item['status']} {item['path']}" for item in pending),
            {"count": len(pending), "changes": pending},
        )

    _emit("progress", "CLI 执行", f"{executor_id} · {mode}")
    try:
        res = cli_agents.execute_cli_agent(
            executor_id,
            prompt,
            worktree_path,
            timeout=timeout,
            conn=conn,
            mode=mode,
            model=model,
            reasoning_effort=reasoning_effort,
            on_output=_on_output,
            on_process=on_process,
            extra_args=extra_args,
            env_overrides=env_overrides,
            resume_session_id=resume_session_id,
            include_codex_stderr=include_codex_stderr,
            **({"idle_timeout": 600} if actor == "conflict_agent" and mode == "code" and timeout is None else {}),
            **codex_options,
        )
    except Exception as e:
        after_snap = snapshot_worktree_status(worktree_path)
        raw_diffs = diff_worktree_snapshots(before_snap, after_snap)
        file_changes = [{"path": d["path"], "status": d["status"]} for d in raw_diffs]
        raw_stdout = "\n".join(stdout_lines)
        raw_stderr = "\n".join(stderr_lines)
        parsed_output = None
        structured_events: list[dict[str, Any]] = []
        result_text = raw_stdout.strip()
        if executor_id == "codex":
            parsed_output = cli_agents.parse_codex_output(raw_stdout, **codex_options)
            result_text = str(parsed_output.get("text") or "").strip()
            structured_events = list(parsed_output.get("events") or [])
        else:
            parsed_output = cli_agents.parse_cli_output(executor_id, raw_stdout)
            if parsed_output.get("structured"):
                result_text = str(parsed_output.get("text") or "").strip()
                structured_events = list(parsed_output.get("events") or [])
        commands = _commands_from_events(structured_events)
        _emit_unstreamed(structured_events, skip_file_change=bool(file_changes))
        _emit_snapshot_file_changes()
        _emit_cli_log(raw_stderr, failure=True)
        if not any(event.get("kind") == "error" for event in events):
            _emit("error", "CLI 执行失败", _clip(str(e), _MAX_EVENT_DETAIL), {"fatal": True})
        metadata: dict[str, Any] = {}
        if isinstance(e, cli_agents.CliExecutionTimeout):
            metadata["timed_out"] = True
        if parsed_output and (executor_id == "codex" or parsed_output.get("structured")):
            if parsed_output.get("session_id"):
                metadata["external_session_id"] = parsed_output["session_id"]
            metadata["structured"] = bool(parsed_output.get("structured"))
            metadata["usage"] = parsed_output.get("usage") or {}
        if conflict_codex and not metadata.get("external_session_id") and codex_parser is not None:
            streamed_session_id = str(codex_parser.result().get("session_id") or "")
            if streamed_session_id:
                metadata["external_session_id"] = streamed_session_id
        return HarnessResult(
            ok=False,
            text=result_text,
            events=events,
            tool_calls=tool_calls,
            commands=commands,
            file_changes=file_changes,
            status="failed",
            exit_code=-1,
            error=str(e),
            metadata=metadata,
        )

    after_snap = snapshot_worktree_status(worktree_path)
    raw_diffs = diff_worktree_snapshots(before_snap, after_snap)
    file_changes = [{"path": d["path"], "status": d["status"]} for d in raw_diffs]

    ok = bool(res.get("ok", True))
    exit_code = res.get("exit_code", 0)
    stdout_val = str(res.get("stdout") or "")
    raw_stdout = res.get("raw_stdout")
    if raw_stdout is None:
        raw_stdout = "\n".join(stdout_lines) if stdout_lines else stdout_val
    raw_stderr = res.get("stderr")
    if raw_stderr is None:
        raw_stderr = "\n".join(stderr_lines)
    structured_events = list(res.get("structured_events") or [])
    structured = bool(res.get("structured", bool(structured_events)))
    usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}
    parsed_output = None
    if executor_id == "codex" and not structured_events:
        parsed = cli_agents.parse_codex_output(str(raw_stdout or ""), **codex_options)
        parsed_output = parsed
        structured_events = list(parsed.get("events") or [])
        structured = structured or bool(parsed.get("structured"))
        usage = usage or parsed.get("usage") or {}
        if structured:
            text = str(parsed.get("text") or "").strip()
        else:
            text = str(res.get("text") or stdout_val).strip()
    elif executor_id != "codex" and not structured_events:
        parsed = cli_agents.parse_cli_output(executor_id, str(raw_stdout or ""))
        parsed_output = parsed
        structured_events = list(parsed.get("events") or [])
        structured = structured or bool(parsed.get("structured"))
        usage = usage or parsed.get("usage") or {}
        if structured:
            text = str(parsed.get("text") or "").strip() or str(res.get("text") or stdout_val).strip()
        else:
            text = str(res.get("text") or stdout_val).strip()
    else:
        text = str(res.get("text") or stdout_val).strip()

    commands = _commands_from_events(structured_events)
    _emit_unstreamed(structured_events, skip_file_change=bool(file_changes))
    _emit_snapshot_file_changes()
    if include_codex_stderr or not structured or not ok:
        _emit_cli_log(str(raw_stderr), failure=not ok)
    if not ok and not any(event.get("kind") == "error" for event in events):
        error = str(res.get("error") or f"CLI 退出码 {exit_code}")
        _emit("error", "CLI 执行失败", _clip(error, _MAX_EVENT_DETAIL), {"fatal": True})

    metadata = {
        "structured": structured,
        "usage": usage,
    }
    if raw_stderr and (not structured or not ok):
        metadata["stderr_tail"] = _tail(raw_stderr, max_lines=20, max_chars=1200)
    external_session_id = str(res.get("external_session_id") or "")
    if not external_session_id and structured_parser is not None:
        external_session_id = str(structured_parser.result().get("session_id") or "")
    if not external_session_id and parsed_output:
        external_session_id = str(parsed_output.get("session_id") or "")
    if external_session_id:
        metadata["external_session_id"] = external_session_id

    return HarnessResult(
        ok=ok,
        text=text,
        events=events,
        tool_calls=tool_calls,
        commands=commands,
        file_changes=file_changes,
        status="done" if ok else "failed",
        exit_code=exit_code,
        error=res.get("error", ""),
        metadata=metadata,
    )
