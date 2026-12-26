"""Pre-commit test selection and main-branch comparison for conflict sessions."""
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import re
import shutil

from fastapi import HTTPException

import check_runner
import git_tree
import kanban
import conflict_checks
import conflict_test_policy as selection
from conflict_test_policy import _test_kind, _git, _paths


SCHEMA = """
CREATE TABLE IF NOT EXISTS wb_conflict_triage (
 session_id TEXT PRIMARY KEY, report TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS wb_conflict_followup (
 repo TEXT NOT NULL, fingerprint TEXT NOT NULL, requirement_id TEXT NOT NULL,
 PRIMARY KEY(repo, fingerprint)
);
"""


def prepare(session):
    path = Path(session["worktree_path"])
    branch = session.get("base_branch") or "main"
    remotes = git_tree._remote_names(path)
    remote = session.get("base_remote") or next(
        (name for name in ("upstream", "origin") if name in remotes), "",
    )
    if remote:
        _git(path, "fetch", "--no-tags", "--", remote, f"refs/heads/{branch}")
    base = _git(path, "rev-parse", "FETCH_HEAD" if remote else f"refs/heads/{branch}").strip()
    head = _git(path, "rev-parse", "HEAD").strip()
    result = git_tree._run(path, ["merge", "--no-ff", "--no-commit", base],
                           check=False, timeout=120)
    conflicts = sorted(_paths(path, "diff", "--name-only", "--diff-filter=U", "-z"))
    if result.returncode and not conflicts:
        raise RuntimeError(git_tree._failure_text(result))
    return {"base": base, "head": head, "conflicts": conflicts, "status": "resolving", "tests": []}


def _npm_test():
    # The runner rejects Windows batch wrappers. Invoke npm's Node entry point directly.
    npm = shutil.which("npm")
    if npm and Path(npm).suffix.lower() == ".cmd":
        script = Path(npm).parent / "node_modules/npm/bin/npm-cli.js"
        if script.is_file():
            return ["node", str(script), "test"]
    return ["npm", "test"]


def _failure_keys(kind, result):
    if result.get("timed_out"):
        tail = result.get("output", "").strip()
        detail = "测试进程未在预算内结束。"
        if tail:
            detail += "\n最后输出：\n" + tail[-1200:]
        return {"测试超时（未完成）": detail}
    output = result["output"].replace("\r\n", "\n")
    if kind == "pytest":
        # Collection/setup failures cannot establish that a test case regressed.
        cases = {line.split(" - ", 1)[0]: line for line in
                 re.findall(r"(?m)^FAILED (.+)$", output)}
        lines = output.splitlines()
        summary = lines[-1] if lines else ""
        count = re.search(r"\b(\d+) failed\b", summary)
        if not count or len(cases) != int(count[1]) or re.search(r"\b\d+ errors?\b", summary):
            return {}
        return cases
    cases = {}
    for match in re.finditer(r"(?m)^( *)not ok \d+ - (.+)$", output):
        indent, name = match.groups()
        rest = output[match.end():]
        end = rest.find(f"\n{indent}  ...")
        details = rest[:end] if end >= 0 else ""
        prefix = f"\n{indent}  "
        if f"{prefix}failureType: 'subtestsFailed'" in details:
            continue
        if f"{prefix}failureType: 'testCodeFailure'" not in details or name in cases:
            return {}
        error = details.partition(f"{prefix}error: ")[2].partition(f"{prefix}stack:")[0].strip()
        if not error:
            return {}
        cases[name] = error
    count = re.search(r"(?m)^# fail (\d+)\s*$", output)
    return cases if count and len(cases) == int(count[1]) else {}


def _skipped_count(kind, output):
    if kind == "pytest":
        return len(re.findall(r"(?m)^.+?::.+?\s+(?:SKIPPED|XFAIL)\b", output))
    if kind == "node":
        return len(re.findall(r"(?m)^\s*(?:ok|not ok)\s+\d+\s+-.+#\s+(?:SKIP|TODO)\b", output))
    return 0


def _case_matches_failure(kind, case, failure_name):
    if case.get("whole_file"):
        return True
    if kind == "pytest":
        selector = case.get("selector") or ""
        return failure_name == selector or failure_name.startswith(selector + "[")
    return failure_name == case.get("selector")


def _case_covered(kind, case, result, count_covered):
    if not count_covered:
        return False
    if case.get("whole_file"):
        return True
    passed_cases = result.get("passed_cases") or []
    return any(
        _case_matches_failure(kind, case, name)
        for name in passed_cases
    )


def verify(session, report, *, select_optional, event, on_process, cancelled, automatic=False,
           prefer_repair=False, repair_attempts=0, selection_agent=None):
    path = Path(session["worktree_path"])
    base, head = report["base"], report["head"]
    if _git(path, "rev-parse", "HEAD").strip() != head:
        raise RuntimeError("Agent 改变了 HEAD，无法验证未提交的合并结果。")
    if _paths(path, "diff", "--name-only", "--diff-filter=U", "-z"):
        raise RuntimeError("仍有未解决的冲突，请检查冲突内容后重新处理，FlowPilot 将统一暂存。")
    if git_tree._operation_blocker(path) not in ("", "合并"):
        raise RuntimeError("工作树存在其他未结束的 Git 操作。")
    ancestor = git_tree._is_ancestor(path, base, head)
    if not ancestor and _git(path, "rev-parse", "MERGE_HEAD").strip() != base:
        raise RuntimeError("合并目标与固定的基线不一致。")

    if _paths(path, "diff", "--name-only", "-z"):
        raise RuntimeError("有未暂存的已跟踪文件，请检查改动并仅暂存与本次冲突处理有关的文件。")
    diff_error = git_tree._run(path, ["diff", "--cached", "--check"], check=False)
    if diff_error.returncode:
        raise RuntimeError("合并结果存在冲突标记或空白错误。\n" + git_tree._text(diff_error))
    tree = _git(path, "write-tree").strip()
    report.pop("summary", None)
    report.update(tree=tree, status="testing")
    planned = None
    selection_problem = ""
    try:
        if report.get("selection_error") and report.get("selection_asked") and report.get("required_case_ids"):
            raise ValueError(report["selection_error"])
        planned = selection.build_plan(
            path, tree, base, report["conflicts"], select_optional, report,
        )
    except ValueError as exc:
        selection_problem = str(exc)
        if not report.get("agent_selection") and report.get("selection_error"):
            selection_problem = report["selection_error"]
    if planned is None:
        allowed_attempts = 1 if report.get("selection_asked") else 2
        for _attempt in range(allowed_attempts):
            if selection_agent is None or cancelled():
                break
            validated = report.get("validated_selection")
            if validated is not None:
                report["agent_selection"] = json.loads(json.dumps(validated))
            elif not report.get("required_case_ids"):
                report.pop("agent_selection", None)
            report["selection_attempts"] = int(report.get("selection_attempts") or 0) + 1
            report.update(status="selecting", selection_source="selecting")
            report.pop("selection_error", None)
            report.pop("summary", None)
            event("Agent 只读选测", selection_problem if _attempt or report.get("selection_asked") else "正在分析改动和依赖。")
            text = selection_agent(selection_problem, tree)
            if text is None:
                selection_problem = (
                    report.get("selection_error")
                    or "只读选测 Agent 未返回有效结果。"
                )
            else:
                try:
                    selection.capture_selection(report, text, required=True)
                except ValueError as exc:
                    selection_problem = str(exc)
                else:
                    try:
                        planned = selection.build_plan(
                            path, tree, base, report["conflicts"], select_optional,
                            report,
                        )
                        break
                    except ValueError as exc:
                        selection_problem = str(exc)
            if _attempt + 1 < allowed_attempts:
                event("测试选测待补充", selection_problem)
    if planned is None:
        report.update(
            status="failed",
            tree=tree,
            summary="选测失败：" + selection_problem,
            selection_error=selection_problem,
            selection_source="selection_failed",
            selection_scope=(report.get("agent_selection") or {}).get("scope"),
            selection_summary=(report.get("agent_selection") or {}).get("summary") or selection_problem,
            selection_limitations=(report.get("agent_selection") or {}).get("limitations") or [],
            selection_coverage=(report.get("agent_selection") or {}).get("coverage") or [],
        )
        event("测试选测失败", selection_problem)
        raise RuntimeError("测试选测清单未通过规则校验：" + selection_problem)
    report.pop("selection_error", None)
    report.pop("summary", None)
    report["status"] = "testing"
    if report.get("agent_selection"):
        report["validated_selection"] = json.loads(json.dumps(
            report["agent_selection"], ensure_ascii=False,
        ))
    else:
        report.pop("validated_selection", None)
    report.update(
        selection_scope=planned["scope"],
        selection_summary=planned["summary"],
        selection_limitations=planned["limitations"],
        selection_coverage=planned["coverage"],
        selection_preserved=planned.get("preserved") or [],
        selection_source=planned.get("selection_source") or "agent",
    )
    if report.get("selection_source") == "user_full":
        event("用户明确要求全量测试", planned["summary"])
    if planned.get("skip"):
        reason = (
            planned.get("skip_reason")
            or planned["summary"]
            or "按规则跳过功能测试。"
        )
        if report.get("required_case_ids"):
            raise RuntimeError("已有必跑项，不能跳过验证。")
        report.pop("agent_selection", None)
        report.pop("validated_selection", None)
        report.update(
            tests=[], planned=0, planned_cases=0,
            required_case_ids=[], status="skipped",
            summary=reason,
            skip_reason=reason,
            selection_summary=planned["summary"] or reason,
            selection_source=planned.get("selection_source") or "rule_skip",
        )
        event(
            "按规则跳过功能测试"
            if report.get("selection_source") == "rule_skip"
            else "Agent 判断跳过功能测试",
            reason,
        )
        return tree
    changed = planned["changed"]
    original = planned["original"]
    candidate = planned["candidate"]
    required = planned["required"]
    selected = planned["selected"]
    suites = planned["suites"]
    previous_required = set(report.get("required_case_ids") or [])
    selected_ids = set(planned["required_cases"])
    required_case_ids = previous_required | selected_ids
    report.update(
        tests=[],
        planned=len(planned["files"]) + len(planned.get("commands") or []),
        planned_cases=len(required_case_ids),
        required_case_ids=sorted(required_case_ids),
    )
    try:
        config = conflict_checks.CONFIG
        limits = conflict_checks.budgets(_git(path, "show", f"{base}:{config}") if config in original else "{}")
    except ValueError as exc:
        report.update(status="blocked", summary=f"项目测试配置无效：{exc}")
        raise RuntimeError(report["summary"]) from exc
    concurrency = limits["concurrency"]
    report["test_concurrency_limit"] = concurrency

    jobs = []
    seen_case_ids = {
        case["id"] for group in planned["files"] for case in group["cases"]
    }
    seen_case_ids.update(item["id"] for item in planned.get("commands") or [])
    groups = {group["file"]: group for group in planned["files"]}
    for case_id in sorted(previous_required - seen_case_ids):
        if case_id.startswith("command::"):
            report["tests"].append({
                "file": case_id,
                "required": True,
                "failures": [],
                "status": "blocked",
                "reason": "此前必跑补充检查已从 Agent 清单中消失。",
                "selection_reason": "此前必跑清单",
                "cases": [{
                    "id": case_id, "name": case_id, "selector": "",
                    "whole_file": True, "required": True,
                    "reason": "此前必跑清单", "status": "blocked",
                    "runnable": False,
                }],
            })
            continue
        if case_id.startswith("suite::"):
            file = case_id.split("::", 1)[1]
            kind = "pytest" if file == "pytest" else "node"
        else:
            file = case_id.split("::", 1)[0]
            kind = _test_kind(file) or "suite"
        group = groups.setdefault(file, {
            "file": file,
            "kind": kind,
            "required": True,
            "selection_reason": "此前必跑清单",
            "cases": [],
        })
        selector = case_id if kind == "pytest" else case_id.split("::", 1)[-1]
        group["cases"].append({
            "id": case_id,
            "name": case_id.split("::", 1)[-1],
            "selector": selector,
            "whole_file": False,
            "required": True,
            "reason": "此前必跑清单",
            "status": "blocked",
            "runnable": False,
        })

    for name, group in sorted(groups.items()):
        kind = group["kind"]
        cases = group["cases"]
        runnable = [case for case in cases if case.get("runnable", True)]
        whole_file = any(case.get("whole_file") for case in runnable)
        if name in suites:
            args = (
                _npm_test() if kind == "node"
                else ["python", "-m", "pytest", "-v", "-r", "fE", "--color=no"]
            )
        elif kind == "pytest":
            args = ["python", "-m", "pytest", "-v", "-r", "fE", "--color=no"]
            if whole_file or not runnable:
                args.append("./" + name)
            else:
                args.extend(case["selector"] for case in runnable)
        elif kind == "node":
            if whole_file:
                args = ["node", "--test", "--test-reporter=tap", "./" + name]
            else:
                names = [case["selector"] for case in runnable]
                pattern = "^(?:" + "|".join(
                    re.escape(item) for item in names
                ) + ")$"
                args = [
                    "node", "--test", "--test-reporter=tap",
                    f"--test-name-pattern={pattern}", "./" + name,
                ]
        else:
            args = ["node", "--test"]
        timeout = limits["suite" if name in suites else "backend" if kind == "pytest" else "frontend"]
        entry = {
            "file": name, "required": True, "failures": [], "status": "pending",
            "selection_reason": group["selection_reason"], "timeout": timeout,
            "cases": cases, "case_mode": kind, "whole_file": whole_file,
        }
        report["tests"].append(entry)
        if not runnable or any(not case.get("runnable", True) for case in cases):
            entry.update(
                status="blocked",
                reason="必跑清单包含已删除或无法执行的测试用例。",
            )
        if runnable:
            jobs.append((entry, {
                "argv": args, "kind": "test", "timeout": timeout,
                "required_cases": len(runnable),
            }))
    for check in planned.get("commands") or []:
        label = f"{check['purpose']} · {check['label']}"
        if any(entry["file"] == label for entry in report["tests"]):
            label += " · " + check["id"]
        entry = {
            "file": label,
            "required": True,
            "failures": [],
            "status": "pending",
            "selection_reason": check["reason"],
            "timeout": limits["suite"],
            "case_mode": "command",
            "command_id": check["id"],
            "command": check["argv"],
            "limitation": check.get("limitation", ""),
            "cases": [{
                "id": check["id"],
                "name": check["label"],
                "selector": "",
                "whole_file": True,
                "required": True,
                "reason": check["reason"],
                "status": "pending",
                "runnable": True,
                "check_id": check["id"],
            }],
        }
        report["tests"].append(entry)
        jobs.append((entry, {
            "argv": check["argv"],
            "kind": "check",
            "timeout": limits["suite"],
            "required_cases": 1,
        }))
    event(
        "测试计划",
        f"必跑 {len(required_case_ids)} 项，分布在 {len(report['tests'])} 个测试、套件或补充检查。",
    )
    results = conflict_checks.execute(str(path), tree, jobs, event=event, on_process=on_process,
                                      cancelled=cancelled, automatic=automatic,
                                      concurrency=concurrency)
    for entry, item in jobs:
        name = entry["file"]
        kind = entry.get("case_mode") or suites.get(name) or _test_kind(name)
        result = results[name]
        cases = entry.get("cases") or []
        runnable_cases = [case for case in cases if case.get("runnable", True)]
        if entry.get("command_id"):
            case = runnable_cases[0]
            if result.get("status") == "passed":
                case["status"] = "passed"
                entry["status"] = "passed"
            else:
                timed_out = bool(result.get("timed_out"))
                detail = (
                    result.get("reason") or result.get("output")
                    or "补充检查未通过。"
                )
                failure_id = hashlib.sha256(
                    f"{entry['command_id']}\0{detail}".encode("utf-8"),
                ).hexdigest()
                entry["failures"].append({
                    "id": failure_id,
                    "case": entry["command_id"],
                    "kind": "new",
                    "detail": check_runner._redact(detail)[:2000],
                })
                case["status"] = "blocked" if timed_out else "failed"
                case["failure_ids"] = [failure_id]
                entry["status"] = "blocked" if timed_out else "failed"
                entry["timed_out"] = timed_out
                entry["reason"] = result.get("reason") or "补充检查未通过。"
                entry["output"] = result.get("output", "")[-4000:]
            continue
        if result.get("no_tests"):
            entry.update(status="blocked", reason=result.get("reason") or "未发现测试用例。")
            for case in cases:
                case["status"] = "blocked"
            continue
        output = result.get("output", "")
        skipped = result.get("skipped_cases") or _skipped_count(kind, output)
        covered = (
            bool(runnable_cases)
            and not result.get("no_tests")
            and int(result.get("completed_cases") or 0) >= len(runnable_cases)
            and skipped == 0
        )
        if result.get("status") == "passed":
            for case in cases:
                case["status"] = (
                    "passed"
                    if case.get("runnable", True)
                    and _case_covered(kind, case, result, covered)
                    else "blocked"
                )
                if case["status"] == "blocked":
                    case["reason"] = "必跑用例未全部执行或被跳过。"
            entry["status"] = (
                "passed"
                if all(case.get("status") == "passed" for case in cases)
                else "blocked"
            )
            if entry["status"] != "passed":
                entry["reason"] = "必跑清单未全部执行，不能判定通过。"
            continue
        if result.get("status") == "blocked" and not result.get("timed_out"):
            reason = result.get("reason") or "验证程序或执行环境不可用。"
            entry.update(
                status="blocked",
                reason="验证受阻：" + reason,
                blocked_kind="environment",
                output=result.get("output", "")[-4000:],
            )
            for case in cases:
                case["status"] = "blocked"
                case["reason"] = entry["reason"]
            continue
        event("对照目标分支", f"{name} · {base[:12]}")
        if cancelled():
            raise RuntimeError("用户已取消执行。")
        baseline = None
        baseline_timed_out = False
        if name in original or name in suites:
            comparison = {"file": name, "timeout": item["timeout"], "status": "pending"}
            entry["comparison"] = comparison
            baseline = conflict_checks.execute(
                str(path), base, [(comparison, item)], event=event, on_process=on_process,
                cancelled=cancelled, automatic=False, concurrency=concurrency,
            )[name]
            if comparison["status"] == "blocked":
                baseline = comparison
            if comparison.get("timed_out"):
                baseline_timed_out = True
                if not result.get("timed_out"):
                    entry.update(
                        status="blocked", timed_out=True,
                        reason="基线测试重试仍超时，无法可靠对照当前失败。",
                    )
                    for case in cases:
                        case["status"] = "blocked"
                        case["reason"] = entry["reason"]
                    continue
        entry["baseline"] = (
            "timeout" if baseline_timed_out else baseline["status"] if baseline else "missing"
        )
        current = _failure_keys(kind, result)
        old = (
            current if baseline_timed_out else
            _failure_keys(kind, baseline) if baseline and baseline["status"] == "failed" else {}
        )
        if not current or (not baseline_timed_out and baseline and (
                baseline["status"] == "blocked"
                or (baseline["status"] == "failed" and not old))):
            entry.update(status="blocked", reason="无法可靠对照失败用例。", output=result["output"][-4000:])
            for case in cases:
                case["status"] = "blocked"
                case["reason"] = entry["reason"]
            continue
        for case, signature in current.items():
            classification = "new"
            if old.get(case) == signature:
                # A changed test file or conflict-associated test may need a fix here.
                classification = "related" if name in required or name in changed else "unrelated"
            key = hashlib.sha256(f"{name}\0{case}\0{signature}".encode()).hexdigest()
            entry["failures"].append({"id": key, "case": case, "kind": classification,
                                      "detail": check_runner._redact(signature)[:2000]})
        for case in cases:
            if not case.get("runnable", True):
                case["status"] = "blocked"
                continue
            matched = [
                failure for failure in entry["failures"]
                if _case_matches_failure(kind, case, failure["case"])
            ]
            if matched:
                case["failure_ids"] = [failure["id"] for failure in matched]
                if any(failure["kind"] == "new" for failure in matched):
                    case["status"] = "failed"
                else:
                    case["status"] = "deferred"
            elif _case_covered(kind, case, result, covered):
                case["status"] = "passed"
            else:
                case["status"] = "blocked"
                case["reason"] = "必跑用例未在本次执行结果中完成。"
        case_states = {case.get("status") for case in cases}
        if "failed" in case_states:
            entry["status"] = "failed"
        elif "blocked" in case_states or (
                not covered and entry.get("timed_out")):
            entry["status"] = "blocked"
            entry.setdefault("reason", "必跑清单未全部执行，不能判定通过。")
        elif entry["failures"]:
            entry["status"] = "deferred"
        else:
            entry["status"] = "passed"
        if prefer_repair and repair_attempts < 1 and entry["failures"]:
            entry["status"] = "failed"
    blocked = [t["file"] for t in report["tests"] if t["status"] in ("failed", "blocked")]
    report["status"] = "failed" if blocked else "passed"
    failures = [f for test in report["tests"] for f in test["failures"]]
    environment_blocked = sum(
        test.get("blocked_kind") == "environment"
        for test in report["tests"]
    )
    environment = (
        f"其中 {environment_blocked} 项验证环境受阻，"
        if environment_blocked else ""
    )
    report["summary"] = (
        f"{len(blocked)} 项阻断，"
        + environment
        + f"{sum(f['kind'] == 'related' for f in failures)} 项既有相关失败，"
        + f"{sum(f['kind'] == 'unrelated' for f in failures)} 项既有无关失败。"
    )
    if any(
            t.get("timed_out") and (
                t.get("status") in ("blocked", "deferred")
                or t.get("baseline") in ("missing", "timeout")
            )
            for t in report["tests"]):
        if prefer_repair:
            report.update(status="failed", summary="测试超时，验证受阻。" + report["summary"])
        else:
            report.update(status="manual", summary="测试重试仍超时，需人工确认。" + report["summary"])
    if not report["tests"]:
        report.update(status="blocked", summary="缺少实际执行的必跑项。")
        raise RuntimeError(report["summary"])
    if repair_attempts and any(
            t.get("status") == "deferred"
            and t.get("baseline") in ("failed", "timeout")
            and t.get("failures")
            for t in report["tests"]):
        report["agent_reviewed_failures"] = True
    event("测试归属判定完成", report["summary"])
    if blocked:
        raise RuntimeError("提交前测试未通过，请修复或停止。\n" + "\n".join(blocked))
    return tree


def commit(session, tree, auto_push):
    path = Path(session["worktree_path"])
    if _git(path, "write-tree").strip() != tree or _git(path, "diff", "--name-only").strip():
        raise RuntimeError("测试后工作树发生变化，请重新验证。")
    pending = git_tree._operation_blocker(path) == "合并"
    if pending or _git(path, "rev-parse", "HEAD^{tree}").strip() != tree:
        _git(path, "commit", "-m", "Resolve merge conflicts")
    if _git(path, "rev-parse", "HEAD^{tree}").strip() != tree:
        raise RuntimeError("提交内容与通过验证的目录树不一致。")
    if auto_push and session.get("source_kind") != "github_pr" and git_tree._remote_names(path):
        target = session.get("pr_head_ref") or session["branch"]
        _git(path, "push", "origin", f"HEAD:refs/heads/{target}")


def save(conn, sid, report):
    conn.execute("INSERT OR REPLACE INTO wb_conflict_triage VALUES(?,?)",
                 (sid, json.dumps(report, ensure_ascii=False)))
    conn.commit()


def load(conn, sid, repo):
    row = conn.execute("SELECT report FROM wb_conflict_triage WHERE session_id=?", (sid,)).fetchone()
    if not row:
        return None
    report = json.loads(row[0])
    existing = dict(conn.execute(
        "SELECT fingerprint, requirement_id FROM wb_conflict_followup WHERE repo=?", (repo,),
    ).fetchall())
    for test in report["tests"]:
        for failure in test["failures"]:
            failure["requirement_id"] = existing.get(failure["id"], "")
    return report


def accept_reviewed_baseline(report):
    reviewed = False
    for test in report.get("tests") or []:
        failures = test.get("failures") or []
        if (test.get("status") == "failed" and failures
                and test.get("baseline") in ("failed", "timeout")
                and all(failure.get("kind") in ("related", "unrelated")
                        for failure in failures)):
            test["status"] = "deferred"
            matched_ids = {
                failure.get("id") for failure in failures
                if failure.get("kind") in ("related", "unrelated")
            }
            for case in test.get("cases") or []:
                if set(case.get("failure_ids") or []) & matched_ids:
                    case["status"] = "deferred"
            reviewed = True
    if any(
            test.get("status") in ("failed", "blocked")
            or any(case.get("status") in ("failed", "blocked", "pending", "running")
                   for case in test.get("cases") or [])
            for test in report.get("tests") or []):
        return False
    if not reviewed and not report.get("agent_reviewed_failures"):
        return False
    failures = [
        failure for test in report.get("tests") or []
        for failure in test.get("failures") or []
    ]
    report.update(
        status="passed",
        agent_reviewed_failures=True,
        summary=(
            "0 项阻断，"
            f"{sum(failure.get('kind') == 'related' for failure in failures)} 项既有相关失败，"
            f"{sum(failure.get('kind') == 'unrelated' for failure in failures)} 项既有无关失败。"
        ),
    )
    return True


def ensure_followups(conn, session, report, *, include_blocking=False):
    save(conn, session["id"], report)
    created = []
    for test in report.get("tests") or []:
        for failure in test.get("failures") or []:
            eligible = failure.get("kind") in ("related", "unrelated")
            if not eligible and not (include_blocking and failure.get("kind") == "new"):
                continue
            if failure.get("requirement_id"):
                continue
            requirement_id = create_followup(conn, session, failure["id"])
            failure["requirement_id"] = requirement_id
            created.append(requirement_id)
    if created:
        save(conn, session["id"], report)
    return created


def create_followup(conn, session, fingerprint):
    conn.execute("BEGIN IMMEDIATE")
    repo = session["repo_root"]
    report = load(conn, session["id"], repo)
    for result in (report or {}).get("tests", []):
        for failure in result["failures"]:
            if failure["id"] != fingerprint:
                continue
            if failure["requirement_id"]:
                conn.commit()
                return failure["requirement_id"]
            number = session.get("pr_number")
            card = kanban.create_card_record(lambda: nullcontext(conn), kanban.CardCreate(
                title=f"修复测试失败 · {failure['case']}"[:200],
                detail=(f"来源：冲突处理会话 {session['id']} · PR #{number or '—'}\n"
                        f"{session.get('pr_url', '')}\n"
                        f"目标分支基线：{report['base']}\n测试文件：{result['file']}\n"
                        f"用例：{failure['case']}\n分类：{failure['kind']}\n"
                        f"失败：{failure['detail']}")[:5000],
                project_repo=repo, tags=["测试缺陷"],
            ))
            conn.execute("INSERT INTO wb_conflict_followup VALUES(?,?,?)",
                         (repo, fingerprint, card["id"]))
            conn.commit()
            return card["id"]
    raise HTTPException(404, "找不到可转待办的测试失败。")
