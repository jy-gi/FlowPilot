"""Bounded, per-PR validation. Only the caller updates the report and SQLite."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextvars import copy_context
import json
from pathlib import Path
from queue import SimpleQueue
import re
import time

import check_runner
import conflict_cache


CONFIG = ".flowpilot/conflict-tests.json"
DEFAULTS = {"frontend": 120, "backend": 600, "suite": 1200, "concurrency": 4}


def budgets(content):
    overrides = json.loads(content)
    if (not isinstance(overrides, dict) or overrides.keys() - DEFAULTS.keys()
            or any(type(v) is not int for v in overrides.values())
            or any(not 1 <= v <= (8 if key == "concurrency" else 86400)
                   for key, v in overrides.items())):
        raise ValueError(
            f"{CONFIG} 仅接受 frontend、backend、suite 的整数秒数（1–86400），"
            "以及 concurrency 整数（1–8）。"
        )
    return DEFAULTS | overrides


def _snapshot(result, timeout):
    return {"timeout": timeout, "status": result["status"], "reason": result["reason"],
            "timed_out": result.get("timed_out", False),
            "elapsed_seconds": result.get("elapsed_seconds", 0),
            "completed_cases": result.get("completed_cases", 0),
            "output": result.get("output", "")[-4000:]}


def _pytest_command(item):
    argv = item.get("argv") or []
    if not argv:
        return False
    program = Path(str(argv[0])).stem.lower()
    return program in {"pytest", "py.test"} or (
        program.startswith("python") and argv[1:3] == ["-m", "pytest"]
    )


def _node_test_command(item):
    argv = item.get("argv") or []
    return bool(
        argv and Path(str(argv[0])).name.lower().startswith("node")
        and "--test" in argv
    )


def _resume_item(item, passed_cases):
    if not passed_cases:
        return item, 0
    argv = list(item["argv"])
    if _pytest_command(item):
        argv.extend(f"--deselect={case}" for case in passed_cases)
    elif _node_test_command(item):
        pattern = "^(?:" + "|".join(re.escape(case) for case in passed_cases) + ")$"
        argv.insert(-1, f"--test-skip-pattern={pattern}")
    else:
        return item, 0
    return dict(item, argv=argv), len(passed_cases)


def execute(root, tree, jobs, *, event, on_process, cancelled, automatic, concurrency=4):
    if not jobs:
        return {}
    if type(concurrency) is not int or not 1 <= concurrency <= 8:
        raise ValueError("测试并发上限必须是 1–8 的整数。")
    fingerprint = conflict_cache.fingerprint(root)
    updates = SimpleQueue()
    successes = []

    def run(index, item):
        def publish(title="", **fields):
            updates.put((index, title, fields))

        description = check_runner.describe(item)
        key = conflict_cache.key(root, tree, item, description, fingerprint)
        result = conflict_cache.get(key) if key else None
        if result:
            return result, key, True
        attempts = []
        passed_cases = []
        for attempt in (1, 2):
            if cancelled():
                raise RuntimeError("用户已取消执行。")
            timeout = item["timeout"] * attempt
            attempt_item, preserved = _resume_item(item, passed_cases)
            start = time.monotonic()
            publish("运行测试" if attempt == 1 else "超时，放宽预算续跑未完成用例",
                    attempt=attempt, attempts=list(attempts), timeout=timeout,
                    elapsed_seconds=0, completed_cases=0, output="", status="running")

            def progress(count, output):
                publish(elapsed_seconds=round(time.monotonic() - start, 1),
                        completed_cases=preserved + count, output=output[-4000:])

            result = check_runner.run(root, tree, dict(attempt_item, timeout=timeout), description,
                                      on_process=on_process, progress=progress, cancelled=cancelled)
            result = dict(result)
            result["completed_cases"] = preserved + int(result.get("completed_cases") or 0)
            if preserved:
                result["passed_cases"] = list(dict.fromkeys([
                    *passed_cases, *(result.get("passed_cases") or []),
                ]))
            if preserved and result.get("status") == "passed":
                result["reason"] = (
                    f"测试通过 {result['completed_cases']} 个用例"
                    f"（续跑复用前次 {preserved} 个）。"
                )
            attempts.append(_snapshot(result, timeout))
            if result["status"] == "passed":
                attempts[-1].pop("output", None)
            if (item.get("required_cases") and result.get("timed_out")
                    and not result.get("passed_cases") and not result.get("completed_cases")
                    and timeout >= 120):
                break
            if (not result.get("timed_out") or result.get("skipped_cases")
                    or (item.get("required_cases") and not _pytest_command(item)
                        and not _node_test_command(item))):
                break
            passed_cases = list(dict.fromkeys([
                *passed_cases, *(result.get("passed_cases") or []),
            ]))
        publish(attempts=attempts)
        return result, key, False

    def drain():
        while not updates.empty():
            index, title, fields = updates.get()
            entry = jobs[index][0]
            entry.update(fields)
            event(title, f"{entry['file']} · {entry['timeout']} 秒")

    # Submit only free slots while preserving all selected checks in the plan.
    pending = {}
    results = {}
    cursor = 0
    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="conflict-test") as pool:
        while pending or cursor < len(jobs):
            if cancelled():
                raise RuntimeError("用户已取消执行。")
            while cursor < len(jobs) and len(pending) < concurrency:
                entry, item = jobs[cursor]
                future = pool.submit(copy_context().run, run, cursor, item)
                pending[future] = cursor
                cursor += 1
            done, _ = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
            drain()
            for future in done:
                index = pending.pop(future)
                entry, item = jobs[index]
                result, key, cached = future.result()
                results[entry["file"]] = result
                entry.update(_snapshot(result, entry.get("timeout", item["timeout"])), cached=cached)
                if entry["timed_out"]:
                    reason = "放宽预算后仍超时，需人工确认。"
                    if item.get("required_cases"):
                        reason = "测试超时，已保留执行记录，等待对照基线并排查。"
                    entry.update(status="blocked", reason=reason)
                elif result.get("no_tests") or result.get("skipped_cases"):
                    entry["status"] = "blocked"
                elif entry["status"] == "passed":
                    entry.pop("output", None)
                    if not cached and key:
                        successes.append((key, result))
                event("验证结果复用" if cached else "测试结束", entry["file"] + " · " + entry["reason"])
    for entry, _ in jobs[cursor:]:
        entry.update(status="skipped", reason="前序检查未通过，未启动。")
    if cancelled():
        raise RuntimeError("用户已取消执行。")
    if fingerprint is not None and (successes or any(e.get("cached") for e, _ in jobs)):
        if conflict_cache.fingerprint(root) != fingerprint:
            for entry, _ in jobs:
                if entry["status"] == "passed":
                    entry.update(status="blocked", reason="验证期间依赖或运行时发生变化，需重新验证。")
                    results[entry["file"]] = dict(results[entry["file"]], status="blocked", reason=entry["reason"])
        else:
            for key, result in successes:
                conflict_cache.put(key, result)
    return results
