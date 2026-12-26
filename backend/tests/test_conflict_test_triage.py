"""Exercise the conflict HTTP workflow with local Git and an isolated test database."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import conflict_agent
import conflict_test_triage as triage
from test_conflict_resolution import _client, _git, _repo, _requirement, requirement_lock_remote


def _write(root, name, content):
    (root / name).write_text(content, encoding="utf-8")


def _case_verify_environment(tmp_path, monkeypatch, *, groups, results, report=None):
    base, head, tree = "b" * 40, "h" * 40, "t" * 40
    calls = []

    def git(path, *args):
        return {
            ("rev-parse", "HEAD"): head,
            ("write-tree",): tree,
        }[args]

    def execute(root, current_tree, jobs, **options):
        calls.extend(item["argv"] for _entry, item in jobs)
        return {
            entry["file"]: dict(results[entry["file"]])
            for entry, _item in jobs
        }

    planned = {
        "changed": set(),
        "original": set(),
        "candidate": {group["file"] for group in groups},
        "required": {group["file"] for group in groups if group.get("required")},
        "selected": {group["file"] for group in groups},
        "suites": {},
        "reasons": {
            group["file"]: group["selection_reason"] for group in groups
        },
        "files": groups,
        "required_cases": [
            case["id"]
            for group in groups for case in group["cases"]
            if case.get("required")
        ],
        "commands": [],
        "scope": "affected_modules",
        "summary": "按 Agent 清单执行",
        "limitations": [],
        "coverage": [],
        "preserved": [],
        "skip": False,
    }
    monkeypatch.setattr(triage, "_paths", lambda *args: set())
    monkeypatch.setattr(triage, "_git", git)
    monkeypatch.setattr(
        triage.selection, "build_plan", lambda *args, **kwargs: planned,
    )
    monkeypatch.setattr(triage.git_tree, "_operation_blocker", lambda path: "")
    monkeypatch.setattr(triage.git_tree, "_is_ancestor", lambda *args: True)
    monkeypatch.setattr(
        triage.git_tree, "_run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0),
    )
    monkeypatch.setattr(triage.conflict_checks, "execute", execute)
    current = {
        "base": base, "head": head, "conflicts": [], "tests": [],
        **(report or {}),
    }

    def verify(**options):
        return triage.verify(
            {"worktree_path": str(tmp_path)}, current, select_optional=True,
            event=lambda *_: None, on_process=None, cancelled=lambda: False,
            **options,
        )

    return current, calls, verify, tree


def _case_group(file, kind, cases):
    return {
        "file": file,
        "kind": kind,
        "required": True,
        "selection_reason": "精准选测",
        "cases": cases,
    }


def _case(case_id, selector, name, *, whole_file=False):
    return {
        "id": case_id,
        "name": name,
        "selector": selector,
        "whole_file": whole_file,
        "required": True,
        "reason": "内容引用",
        "status": "pending",
    }


def test_case_triage_runs_exact_pytest_nodeids_and_requires_each_case(tmp_path, monkeypatch):
    first = "backend/test_core.py::test_value"
    second = "backend/test_core.py::test_other"
    group = _case_group("backend/test_core.py", "pytest", [
        _case(first, first, "test_value"),
        _case(second, second, "test_other"),
    ])
    report, calls, verify, tree = _case_verify_environment(
        tmp_path,
        monkeypatch,
        groups=[group],
        results={"backend/test_core.py": {
            "status": "passed", "reason": "通过", "output": "",
            "timed_out": False, "completed_cases": 2, "elapsed_seconds": 1,
            "passed_cases": [first, second],
        }},
    )
    assert verify() == tree
    assert first in calls[0] and second in calls[0]
    assert "./backend/test_core.py" not in calls[0]
    assert [case["status"] for case in report["tests"][0]["cases"]] == [
        "passed", "passed",
    ]

    report, _calls, verify, _tree = _case_verify_environment(
        tmp_path,
        monkeypatch,
        groups=[group],
        results={"backend/test_core.py": {
            "status": "passed", "reason": "通过", "output": "",
            "timed_out": False, "completed_cases": 2, "elapsed_seconds": 1,
            "passed_cases": [first],
        }},
    )
    with pytest.raises(RuntimeError, match="未通过"):
        verify()
    assert [case["status"] for case in report["tests"][0]["cases"]] == [
        "passed", "blocked",
    ]

    report, _calls, verify, _tree = _case_verify_environment(
        tmp_path,
        monkeypatch,
        groups=[group],
        results={"backend/test_core.py": {
            "status": "passed", "reason": "通过",
            "output": "backend/test_core.py::test_other SKIPPED\n",
            "timed_out": False, "completed_cases": 2, "elapsed_seconds": 1,
            "passed_cases": [first, second],
        }},
    )
    with pytest.raises(RuntimeError, match="未通过"):
        verify()
    assert report["tests"][0]["status"] == "blocked"
    assert {case["status"] for case in report["tests"][0]["cases"]} == {"blocked"}


def test_case_triage_runs_node_name_pattern_instead_of_whole_file(tmp_path, monkeypatch):
    group = _case_group("frontend/core.test.mjs", "node", [
        _case("frontend/core.test.mjs::alpha", "alpha", "alpha"),
        _case("frontend/core.test.mjs::beta", "beta", "beta"),
    ])
    _report, calls, verify, tree = _case_verify_environment(
        tmp_path,
        monkeypatch,
        groups=[group],
        results={"frontend/core.test.mjs": {
            "status": "passed", "reason": "通过", "output": "",
            "timed_out": False, "completed_cases": 2, "elapsed_seconds": 1,
            "passed_cases": ["alpha", "beta"],
        }},
    )
    assert verify() == tree
    assert "--test-name-pattern=^(?:alpha|beta)$" in calls[0]
    assert "./frontend/core.test.mjs" in calls[0]
    assert calls[0].count("./frontend/core.test.mjs") == 1


def test_case_triage_keeps_previous_required_case_when_agent_renames_it(tmp_path, monkeypatch):
    removed = "backend/test_core.py::test_removed"
    kept = "backend/test_core.py::test_kept"
    group = _case_group("backend/test_core.py", "pytest", [
        _case(kept, kept, "test_kept"),
    ])
    report, _calls, verify, _tree = _case_verify_environment(
        tmp_path,
        monkeypatch,
        groups=[group],
        results={"backend/test_core.py": {
            "status": "passed", "reason": "通过", "output": "",
            "timed_out": False, "completed_cases": 1, "elapsed_seconds": 1,
            "passed_cases": [kept],
        }},
        report={"required_case_ids": [removed]},
    )
    with pytest.raises(RuntimeError, match="未通过"):
        verify()
    assert set(report["required_case_ids"]) == {removed, kept}
    missing = next(
        case for test in report["tests"] for case in test["cases"]
        if case["id"] == removed
    )
    assert missing["status"] == "blocked"
    assert missing["runnable"] is False


def test_case_triage_adds_agent_supplied_case_to_required_checklist(tmp_path, monkeypatch):
    existing = "backend/test_core.py::test_existing"
    added = "backend/test_core.py::test_added"
    group = _case_group("backend/test_core.py", "pytest", [
        _case(existing, existing, "test_existing"),
        _case(added, added, "test_added"),
    ])
    report, _calls, verify, tree = _case_verify_environment(
        tmp_path,
        monkeypatch,
        groups=[group],
        results={"backend/test_core.py": {
            "status": "passed", "reason": "通过", "output": "",
            "timed_out": False, "completed_cases": 2, "elapsed_seconds": 1,
            "passed_cases": [existing, added],
        }},
        report={"required_case_ids": [existing]},
    )
    assert verify() == tree
    assert report["required_case_ids"] == [added, existing]
    assert report["planned_cases"] == 2
    assert {case["id"] for case in report["tests"][0]["cases"]} == {existing, added}


def test_conflict_prompt_lists_required_cases_and_forbids_removal(tmp_path):
    report = {
        "base": "b" * 40,
        "conflicts": [],
        "tests": [{
            "file": "backend/test_core.py", "status": "failed",
            "cases": [{
                "id": "backend/test_core.py::test_value",
                "name": "test_value", "status": "failed",
                "required": True, "reason": "内容引用",
            }],
        }],
    }
    prompt = conflict_agent._build_conflict_prompt(
        {
            "worktree_path": str(tmp_path),
            "pr_number": 1,
            "base_branch": "main",
        },
        "",
        report,
    )
    assert "backend/test_core.py · test_value · 内容引用" in prompt
    assert "只能补充，不能删减或跳过" in prompt


def test_conflict_prompt_requests_expanded_selection_and_safe_baseline_fixes(tmp_path):
    report = {
        "base": "b" * 40,
        "conflicts": ["backend/core.py"],
        "tests": [],
        "selection_error": "选测清单未覆盖规则要求的改动或冲突路径：backend/helper.py",
    }
    prompt = conflict_agent._build_conflict_prompt(
        {
            "worktree_path": str(tmp_path),
            "pr_number": 1,
            "base_branch": "main",
        },
        "",
        report,
    )
    assert "选测清单未通过规则校验" in prompt
    assert "backend/helper.py" in prompt
    assert "重新输出完整选测清单" in prompt
    assert "main 上本来就存在但可安全修复的问题也要顺手在当前 PR 修复" in prompt
    assert "可安全修复的也要顺手在当前 PR 修复" in prompt


@pytest.mark.parametrize("case", [
    "related", "unrelated", "new", "unknown", "candidate_timeout",
    "baseline_timeout", "environment",
])
def test_automatic_mode_compares_main_and_classifies_failures(tmp_path, monkeypatch, case):
    base, head, tree = "b" * 40, "h" * 40, "t" * 40
    selected_names = {"test_core.py", "test_extra.py"}
    configured = ["{}"]
    failing_name = "test_core.py" if case == "related" else "test_extra.py"
    select_optional = []

    def plan(*args):
        select_optional.append(args[-1])
        return (
            {"core.py"},
            {"test_core.py", "test_extra.py", triage.conflict_checks.CONFIG},
            selected_names,
            {"test_core.py"}, selected_names, {},
            {"test_core.py": "名称匹配", "test_extra.py": "内容引用"},
        )

    def build_plan_with_cases(path, tree, base, conflicts, select_optional, report):
        planned = plan(path, tree, base, head, conflicts, select_optional)
        changed, original, candidate, required, selected, suites, reasons = planned
        files = [
            {
                "file": name,
                "kind": "pytest",
                "required": True,
                "selection_reason": reasons[name],
                "cases": [{
                    "id": name,
                    "name": "整文件",
                    "selector": "",
                    "whole_file": True,
                    "required": True,
                    "reason": reasons[name],
                    "status": "pending",
                }],
            }
            for name in sorted(selected)
        ]
        return {
            "changed": changed,
            "original": original,
            "candidate": candidate,
            "required": required,
            "selected": selected,
            "suites": suites,
            "reasons": reasons,
            "files": files,
            "required_cases": [name for name in sorted(selected)],
            "commands": [],
            "scope": "affected_modules",
            "summary": "",
            "limitations": [],
            "coverage": [],
            "preserved": [],
            "skip": False,
        }

    def paths(*args):
        return set()

    def git(path, *args):
        return {
            ("rev-parse", "HEAD"): head,
            ("write-tree",): tree,
            ("show", f"{base}:{triage.conflict_checks.CONFIG}"): configured[0],
        }[args]

    failed = dict(
        status="failed", reason="检查命令退出码非零",
        output="FAILED test_case - AssertionError: boom\n1 failed\n",
        timed_out=False, completed_cases=0, elapsed_seconds=1,
    )
    baseline = failed
    if case == "candidate_timeout":
        failed = dict(
            status="blocked", reason="检查超时，已终止整个进程树。",
            output="partial test output", timed_out=True, completed_cases=1,
            elapsed_seconds=2,
        )
        baseline = dict(
            status="passed", reason="通过", output="1 passed",
            timed_out=False, completed_cases=1, elapsed_seconds=1,
        )
    elif case == "new":
        baseline = failed | {
            "output": "FAILED test_case - AssertionError: old\n1 failed\n",
        }
    elif case == "unknown":
        baseline = dict(
            status="blocked", reason="pytest 未收集到测试用例",
            output="no tests ran", timed_out=False,
            completed_cases=0, elapsed_seconds=1,
        )
    elif case == "baseline_timeout":
        baseline = dict(
            status="blocked", reason="超时", output="partial",
            timed_out=True, completed_cases=1, elapsed_seconds=2,
        )
    elif case == "environment":
        failed = dict(
            status="blocked", reason="测试依赖或运行程序缺失。",
            output="ModuleNotFoundError: No module named 'missing_dep'",
            timed_out=False, completed_cases=0, elapsed_seconds=1,
        )
        baseline = failed

    calls = []

    def execute(root, current_tree, jobs, **options):
        calls.append((current_tree, options["automatic"],
                      [entry["file"] for entry, _ in jobs], options["concurrency"]))
        if len(calls) == 1:
            configured[0] = '{"concurrency":6}'
        results = {}
        if current_tree == tree:
            for entry, _ in jobs:
                result = failed if entry["file"] == failing_name else dict(
                    status="passed", reason="通过", output="1 passed",
                    timed_out=False, completed_cases=1, elapsed_seconds=1,
                )
                entry.update({key: result[key] for key in
                              ("status", "reason", "timed_out", "completed_cases",
                               "elapsed_seconds")})
                results[entry["file"]] = result
        else:
            assert len(jobs) == 1
            comparison, _ = jobs[0]
            comparison.update({key: baseline[key] for key in
                               ("status", "reason", "timed_out", "completed_cases",
                                "elapsed_seconds")})
            results[comparison["file"]] = baseline
        return results

    monkeypatch.setattr(triage, "_paths", paths)
    monkeypatch.setattr(triage, "_git", git)
    monkeypatch.setattr(triage.selection, "build_plan", build_plan_with_cases)
    monkeypatch.setattr(triage.git_tree, "_operation_blocker", lambda path: "")
    monkeypatch.setattr(triage.git_tree, "_is_ancestor", lambda *args: True)
    monkeypatch.setattr(
        triage.git_tree, "_run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0),
    )
    monkeypatch.setattr(triage.conflict_checks, "execute", execute)
    report = {"base": base, "head": head, "conflicts": ["core.py"], "tests": []}

    def verify(**options):
        return triage.verify(
            {"worktree_path": str(tmp_path)}, report, select_optional=True,
            automatic=True, event=lambda *_: None, on_process=None,
            cancelled=lambda: False, **options,
        )

    if case in ("related", "unrelated"):
        assert verify() == tree
        assert report["status"] == "passed"
        assert report["test_concurrency_limit"] == 4
        assert all(call[-1] == 4 for call in calls)
        assert select_optional == [True]
        target = next(test for test in report["tests"] if test["file"] == failing_name)
        assert target["status"] == "deferred"
        assert [failure["kind"] for failure in target["failures"]] == [case]
        assert f"1 项既有{'相关' if case == 'related' else '无关'}失败" in report["summary"]
    else:
        with pytest.raises(RuntimeError, match="未通过"):
            verify()
        assert report["test_concurrency_limit"] == 4
        assert all(call[-1] == 4 for call in calls)
        if case == "baseline_timeout":
            assert report["status"] == "manual"
        else:
            assert report["status"] == "failed"
        target = next(test for test in report["tests"] if test["file"] == failing_name)
        if case in ("new", "candidate_timeout"):
            assert target["status"] == "failed"
            assert target["failures"][0]["kind"] == "new"
        elif case == "environment":
            assert target["status"] == "blocked"
            assert target["blocked_kind"] == "environment"
            assert "验证环境受阻" in report["summary"]
            assert len(calls) == 1
            assert triage.accept_reviewed_baseline(report) is False
            with pytest.raises(RuntimeError):
                conflict_agent._require_auto_tests(report)
        else:
            assert target["status"] == "blocked"
            assert target.get("timed_out", False) is (case == "baseline_timeout")
    assert calls[0] == (tree, True, ["test_core.py", "test_extra.py"], 4)
    if case != "environment":
        assert calls[1] == (base, False, [failing_name], 4)
    assert report["planned"] == 2
    assert len(report["tests"]) == 2
    calls.clear()
    if case in ("related", "unrelated"):
        assert verify() == tree
    else:
        with pytest.raises(RuntimeError, match="未通过"):
            verify()
    assert report["test_concurrency_limit"] == 6
    assert calls and all(call[-1] == 6 for call in calls)
    if case in ("related", "unrelated"):
        calls.clear()
        with pytest.raises(RuntimeError, match="未通过"):
            verify(prefer_repair=True, repair_attempts=0)
        assert report["status"] == "failed"
        assert conflict_agent._repairable(report) is True
        assert verify(prefer_repair=True, repair_attempts=1) == tree
        assert report["status"] == "passed"
        assert report.get("agent_reviewed_failures") is True
        failing = next(
            test for test in report["tests"] if test["file"] == failing_name
        )
        assert failing["status"] == "deferred"


@pytest.mark.parametrize("case", ["mixed", "empty", "failed"])
def test_unmapped_conflicts_use_area_suites(tmp_path, monkeypatch, case):
    root, worktree = _repo(tmp_path)
    files = ["backend/service.py"]
    (root / "backend").mkdir()
    if case == "mixed":
        (root / "frontend").mkdir()
        files.append("frontend/theme.css")
        _write(root, "package.json", '{"scripts":{"test":"node --test"}}')
        _write(root, "frontend/other.test.mjs", "throw Error('unrelated file')\n")
        # Exercise the Windows npm entry point without relying on a global npm install.
        script = tmp_path / "node_modules/npm/bin/npm-cli.js"
        script.parent.mkdir(parents=True)
        script.write_text("require('node:test')('npm test', () => require('node:assert').equal(process.argv[2], 'test'))",
                          encoding="utf-8")
        which = triage.shutil.which
        monkeypatch.setattr(triage.shutil, "which", lambda name, **kw: (
            str(tmp_path / "npm.cmd") if name == "npm" else which(name, **kw)
        ))
    if case != "empty":
        _write(root, "test_other.py", """from pathlib import Path
def test_value():
    assert '4' not in Path('backend/service.py').read_text(encoding='utf-8')
""")
    for name in files:
        _write(root, name, "value = 0\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "fixtures")
    _git(worktree, "merge", "--ff-only", "main")
    for name in files:
        _write(root, name, "value = 1\n")
        _write(worktree, name, "value = 2\n")
    _git(root, "commit", "-am", "base")
    _git(worktree, "commit", "-am", "feature")
    session = {"worktree_path": str(worktree)}
    report = triage.prepare(session)
    assert report["conflicts"] == files
    for name in files:
        _write(worktree, name, f"value = {4 if case == 'failed' else 3}\n")
    triage._git(worktree, "add", "--", *files)

    if case == "empty":
        manifest = {
            "scope": "conflict_modules",
            "summary": "仓库没有对应自动化测试，使用标准静态编译检查并标记局限",
            "checks": [{
                "kind": "command",
                "argv": ["python", "-m", "compileall", "-q", "backend"],
                "purpose": "static",
                "label": "static",
                "reason": "没有对应自动化测试",
                "limitation": "静态编译检查不能覆盖运行时行为",
            }],
            "coverage": [{
                "paths": files,
                "checks": ["command::python -m compileall -q backend"],
                "reason": "后端冲突文件缺少对应自动化测试",
            }],
            "limitations": ["静态编译检查不能覆盖运行时行为"],
        }
    elif case == "mixed":
        manifest = {
            "scope": "full",
            "summary": "前后端跨模块冲突且影响范围不清，执行 pytest 与 npm test 全量套件",
            "checks": [
                {"kind": "suite", "runner": "pytest", "reason": "后端冲突需运行 pytest 套件"},
                {"kind": "suite", "runner": "npm test", "reason": "前端冲突需运行 npm test 套件"},
            ],
            "coverage": [{
                "paths": files,
                "checks": ["suite::pytest", "suite::npm test"],
                "reason": "跨前后端冲突，需要两端全套测试",
            }],
            "limitations": [],
        }
    else:
        manifest = {
            "scope": "full",
            "summary": "后端冲突影响范围不明，由现有 pytest 套件覆盖",
            "checks": [{
                "kind": "suite", "runner": "pytest",
                "reason": "后端冲突需运行 pytest 套件",
            }],
            "coverage": [{
                "paths": files,
                "checks": ["suite::pytest"],
                "reason": "后端冲突文件由 pytest 覆盖",
            }],
            "limitations": [],
        }
    report["agent_selection"] = triage.selection._normalize_manifest(manifest)

    def verify(**options):
        triage.verify(session, report, select_optional=True, event=lambda *_: None,
                      on_process=None, cancelled=lambda: False, **options)

    if case == "empty":
        verify()
        assert report["status"] == "passed"
        assert report["selection_source"] == "agent"
        assert report["selection_scope"] == "conflict_modules"
        assert [t["file"] for t in report["tests"]] == ["static · static"]
        assert report["tests"][0]["case_mode"] == "command"
        assert report["tests"][0]["limitation"]
    else:
        if case == "failed":
            with pytest.raises(RuntimeError, match="提交前测试未通过"):
                verify()
            assert report["tests"][0]["failures"][0]["kind"] == "new"
        else:
            verify()
            assert report["status"] == "passed"
            assert [t["status"] for t in report["tests"]] == ["passed", "passed"]
        assert [t["file"] for t in report["tests"]] == (
            ["npm test", "pytest"] if case == "mixed" else ["pytest"]
        )


@pytest.mark.parametrize("asked", [False, True])
def test_missing_selection_retries_without_running_full_suites(tmp_path, monkeypatch, asked):
    def git(path, *args):
        return {
            ("rev-parse", "HEAD"): "h" * 40,
            ("write-tree",): "t" * 40,
        }[args]

    monkeypatch.setattr(triage, "_paths", lambda *args: set())
    monkeypatch.setattr(triage, "_git", git)
    monkeypatch.setattr(triage.git_tree, "_operation_blocker", lambda *args: "")
    monkeypatch.setattr(triage.git_tree, "_is_ancestor", lambda *args: True)
    monkeypatch.setattr(
        triage.git_tree, "_run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0),
    )
    monkeypatch.setattr(
        triage.conflict_checks, "execute",
        lambda *args, **kwargs: pytest.fail("选测失败不应运行任何测试"),
    )
    monkeypatch.setattr(
        triage.selection, "collect_facts",
        lambda *args: {
            "changed": {"backend/core.py"},
            "diff_stat": "",
            "original": set(),
            "candidate": {"backend/core.py", "backend/test_core.py"},
            "conflicts": set(),
            "source_changed": {"backend/core.py"},
            "source_conflicts": set(),
            "tests_changed": set(),
            "required_paths": {"backend/core.py"},
            "minimum_scope": "affected_modules",
            "modules": set(),
            "test_files": {"backend/test_core.py"},
            "has_python": True,
            "has_python_source": True,
            "package_test": "node --test",
            "package_build": False,
            "instructions": "",
        },
    )
    report = {
        "base": "b" * 40, "head": "h" * 40,
        "conflicts": ["backend/core.py"], "tests": [],
    }
    if asked:
        report["selection_asked"] = True
    calls = []

    def selection_agent(problem, tree):
        calls.append(problem)
        return "没有有效清单"

    events = []
    with pytest.raises(RuntimeError, match="选测"):
        triage.verify(
            {"worktree_path": str(tmp_path)}, report, select_optional=True,
            event=lambda title, detail: events.append((title, detail)),
            on_process=None, cancelled=lambda: False,
            selection_agent=selection_agent,
        )
    assert len(calls) == (1 if asked else 2)
    assert report["status"] == "failed"
    assert report["selection_source"] == "selection_failed"
    assert "选测清单" in report["selection_error"]
    assert any("选测失败" in title for title, _detail in events)


def test_invalid_selection_retry_drops_rejected_checks_and_runs_valid_manifest(
    tmp_path, monkeypatch,
):
    def git(path, *args):
        return {
            ("rev-parse", "HEAD"): "h" * 40,
            ("write-tree",): "t" * 40,
        }[args]

    monkeypatch.setattr(triage, "_paths", lambda *args: set())
    monkeypatch.setattr(triage, "_git", git)
    monkeypatch.setattr(triage.git_tree, "_operation_blocker", lambda *args: "")
    monkeypatch.setattr(triage.git_tree, "_is_ancestor", lambda *args: True)
    monkeypatch.setattr(
        triage.git_tree, "_run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0),
    )
    monkeypatch.setattr(
        triage.selection, "collect_facts",
        lambda *args: {
            "changed": {"backend/core.py"},
            "diff_stat": "",
            "original": set(),
            "candidate": {"backend/core.py", "backend/test_core.py"},
            "conflicts": set(),
            "source_changed": {"backend/core.py"},
            "source_conflicts": set(),
            "tests_changed": set(),
            "required_paths": {"backend/core.py"},
            "minimum_scope": "affected_modules",
            "modules": set(),
            "test_files": {"backend/test_core.py"},
            "has_python": True,
            "has_python_source": True,
            "package_test": None,
            "package_build": False,
            "instructions": "`python -m pytest -q`",
        },
    )
    monkeypatch.setattr(
        triage.selection, "_tree_source",
        lambda *args: "def test_ok():\n    pass\n",
    )
    executed = []

    def execute(root, tree, jobs, **options):
        results = {}
        for entry, item in jobs:
            executed.extend(item["argv"])
            cases = entry.get("cases") or []
            selectors = [case.get("selector") or case["id"] for case in cases]
            entry.update(
                status="passed", reason="通过", timed_out=False,
                completed_cases=len(cases), elapsed_seconds=0.1,
            )
            results[entry["file"]] = {
                "status": "passed", "reason": "通过", "output": "",
                "timed_out": False, "completed_cases": len(cases),
                "elapsed_seconds": 0.1, "passed_cases": selectors,
            }
        return results

    monkeypatch.setattr(triage.conflict_checks, "execute", execute)

    def reply(selector):
        return (
            triage.selection.SELECTION_START + "\n" + json.dumps({
                "scope": "affected_modules",
                "summary": "core.py 改动由该用例覆盖",
                "checks": [{
                    "kind": "pytest", "file": "backend/test_core.py",
                    "selector": selector, "reason": "直接依赖 core.py",
                }],
                "coverage": [{
                    "paths": ["backend/core.py"],
                    "checks": [f"pytest::backend/test_core.py::{selector}"],
                    "reason": "test_core 直接依赖 core.py",
                }],
                "limitations": [],
            }, ensure_ascii=False) + "\n" + triage.selection.SELECTION_END
        )

    calls = []
    replies = [reply("test_missing"), reply("test_ok")]

    def selection_agent(problem, tree):
        calls.append(problem)
        return replies.pop(0)

    report = {"base": "b" * 40, "head": "h" * 40, "conflicts": [], "tests": []}
    tree = triage.verify(
        {"worktree_path": str(tmp_path)}, report, select_optional=True,
        event=lambda *_: None, on_process=None, cancelled=lambda: False,
        selection_agent=selection_agent,
    )
    assert tree == "t" * 40
    assert len(calls) == 2
    assert "用例不存在" in calls[1]
    assert report["status"] == "passed"
    assert report["selection_source"] == "agent"
    assert [item["id"] for item in report["agent_selection"]["checks"]] == [
        "pytest::backend/test_core.py::test_ok",
    ]
    assert any("test_ok" in arg for arg in executed)
    assert all("test_missing" not in arg for arg in executed)


def test_user_full_request_is_reported_and_emitted(tmp_path, monkeypatch):
    def git(path, *args):
        return {
            ("rev-parse", "HEAD"): "h" * 40,
            ("write-tree",): "t" * 40,
        }[args]

    monkeypatch.setattr(triage, "_paths", lambda *args: set())
    monkeypatch.setattr(triage, "_git", git)
    monkeypatch.setattr(triage.git_tree, "_operation_blocker", lambda *args: "")
    monkeypatch.setattr(triage.git_tree, "_is_ancestor", lambda *args: True)
    monkeypatch.setattr(
        triage.git_tree, "_run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0),
    )
    group = _case_group("pytest", "pytest", [
        _case("suite::pytest", "", "pytest", whole_file=True),
    ])
    monkeypatch.setattr(triage.selection, "build_plan", lambda *args: {
        "changed": {"core.py"}, "original": set(), "candidate": set(),
        "required": set(), "selected": {"pytest"}, "suites": {"pytest": "pytest"},
        "files": [group], "commands": [], "required_cases": ["suite::pytest"], "skip": False,
        "scope": "full", "summary": "用户明确要求执行全量测试",
        "limitations": [], "coverage": [], "preserved": [],
        "selection_source": "user_full", "skip_reason": "",
    })
    monkeypatch.setattr(triage.conflict_checks, "execute", lambda *args, **kwargs: {
        "pytest": {"status": "passed", "completed_cases": 1},
    })
    report = {
        "base": "b" * 40, "head": "h" * 40, "conflicts": [], "tests": [],
        "user_requested_full": True,
    }
    events = []
    triage.verify(
        {"worktree_path": str(tmp_path)}, report, select_optional=True,
        event=lambda title, detail: events.append((title, detail)),
        on_process=None, cancelled=lambda: False,
    )
    assert report["selection_source"] == "user_full"
    assert report["selection_scope"] == "full"
    assert ("用户明确要求全量测试", "用户明确要求执行全量测试") in events


@pytest.mark.parametrize("changed, expected", [
    (set(), "无净改动"),
    ({"docs/guide.md"}, "仅文档改动"),
])
def test_rule_skip_does_not_call_selection_agent_or_run_tests(
    tmp_path, monkeypatch, changed, expected,
):
    def git(path, *args):
        return {
            ("rev-parse", "HEAD"): "h" * 40,
            ("write-tree",): "t" * 40,
        }[args]

    monkeypatch.setattr(triage, "_paths", lambda *args: set())
    monkeypatch.setattr(triage, "_git", git)
    monkeypatch.setattr(triage.git_tree, "_operation_blocker", lambda *args: "")
    monkeypatch.setattr(triage.git_tree, "_is_ancestor", lambda *args: True)
    monkeypatch.setattr(
        triage.git_tree, "_run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0),
    )
    monkeypatch.setattr(
        triage.conflict_checks, "execute",
        lambda *args, **kwargs: pytest.fail("规则跳过不应运行测试"),
    )
    monkeypatch.setattr(
        triage.selection, "collect_facts",
        lambda *args: {
            "changed": changed,
            "diff_stat": "",
            "original": set(changed),
            "candidate": set(changed),
            "conflicts": set(),
            "source_changed": set(),
            "source_conflicts": set(),
            "tests_changed": set(),
            "required_paths": set(),
            "minimum_scope": "docs_only",
            "modules": set(),
            "test_files": set(),
            "has_python": False,
            "has_python_source": False,
            "package_test": "node --test",
            "package_build": False,
            "instructions": "",
        },
    )
    report = {
        "base": "b" * 40, "head": "h" * 40, "conflicts": [], "tests": [],
    }
    events = []
    tree = triage.verify(
        {"worktree_path": str(tmp_path)}, report, select_optional=True,
        event=lambda title, detail: events.append((title, detail)),
        on_process=None, cancelled=lambda: False,
        selection_agent=lambda *args: pytest.fail("规则跳过不应调用选测 Agent"),
    )
    assert tree == "t" * 40
    assert report["status"] == "skipped"
    assert report["selection_source"] == "rule_skip"
    assert expected in report["summary"]
    assert any("按规则跳过" in title for title, _detail in events)


@pytest.mark.parametrize("failure", ["new", "related", "unrelated"])
def test_conflict_tests_gate_commit_and_record_followup(tmp_path, monkeypatch, failure, requirement_lock_remote):
    client = _client(tmp_path)
    root, worktree = _repo(tmp_path)
    expected_core = 3 if failure != "related" else 4
    _write(root, "core.py", "value = 0\n")
    _write(root, "widget.py", "value = 0\n")
    _write(root, "test_core.py", f"""
from core import value

def test_core():
    assert value in (0, 1, {expected_core})
""")
    if failure == "related":
        _write(root, "test_core.py", """
import pytest
from core import value

def test_core():
    if value != 4:
        pytest.fail('existing core failure')
""")
    _write(root, "test_widget.py", f"""
def test_widget():
    assert {failure != 'unrelated'}, 'existing widget failure'
""")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "add test fixtures")
    _git(worktree, "merge", "--ff-only", "main")
    _write(worktree, "core.py", "value = 2\n")
    _write(worktree, "widget.py", "value = 2\n")
    _git(worktree, "commit", "-am", "feature")
    original_head = triage._git(worktree, "rev-parse", "HEAD").strip()
    _write(root, "core.py", "value = 1\n")
    _git(root, "commit", "-am", "main change")

    monkeypatch.setattr(conflict_agent.github_pr, "get_pull", lambda *a, **kw: {"pull": {
        "head": {"ref": "feature/conflict"}, "base": {"ref": "main"},
    }})
    monkeypatch.setattr(conflict_agent, "_build_env_overrides", lambda *a: {})
    monkeypatch.setattr(conflict_agent, "_requirement_pushed_tip",
                        lambda db, session: conflict_agent._check_workspace(session, allow_untracked=True))
    client.app.state.workbench_scheduler.enqueue = lambda **kwargs: kwargs["runner"]()
    req = _requirement(client, root, worktree)
    base = "/api/workbench/conflict-agents"
    session = client.post(f"{base}/from-requirement/{req}").json()["session"]
    url = f"{base}/sessions/{session['id']}"
    manifest = {
        "scope": "conflict_modules",
        "summary": "core 冲突与 widget 改动分别由对应测试覆盖",
        "checks": [
            {"kind": "pytest", "file": "test_core.py", "selector": "test_core",
             "reason": "覆盖 core 冲突"},
            {"kind": "pytest", "file": "test_widget.py", "selector": "test_widget",
             "reason": "覆盖 widget 改动"},
        ],
        "coverage": [
            {"paths": ["core.py"], "checks": ["pytest::test_core.py::test_core"],
             "reason": "core 是冲突文件"},
            {"paths": ["widget.py"], "checks": ["pytest::test_widget.py::test_widget"],
             "reason": "widget 是本 PR 改动"},
        ],
        "limitations": [],
    }
    resolved_text = (
        "合并已解决\n" + triage.selection.SELECTION_START + "\n"
        + json.dumps(manifest, ensure_ascii=False) + "\n"
        + triage.selection.SELECTION_END
    )

    def resolve(**kwargs):
        checkout = Path(kwargs["worktree_path"])
        assert (checkout / ".git").exists()
        assert triage._paths(checkout, "diff", "--name-only", "--diff-filter=U", "-z") == {"core.py"}
        _write(checkout, "core.py", f"value = {3 if failure == 'unrelated' else 9}\n")
        assert "禁止暂存" in kwargs["prompt"]
        return SimpleNamespace(ok=True, text=resolved_text, error="", status="completed")

    if failure == "unrelated":
        def unresolved(**kwargs):
            return SimpleNamespace(ok=True, text="未实际处理冲突", error="", status="completed")

        monkeypatch.setattr(conflict_agent, "run_cli_harness", unresolved)
        assert client.post(f"{url}/run", json={}).status_code == 202
        pending = client.get(url).json()
        assert pending["session"]["status"] == "failed"
        assert "未标记为已解决" in pending["session"]["last_error"]
        assert pending["triage"]["tests"] == []
        assert triage._git(worktree, "rev-parse", "HEAD").strip() == original_head
        _write(worktree, "test_unrelated_draft.py", "raise AssertionError('无关未跟踪文件')\n")

    monkeypatch.setattr(conflict_agent, "run_cli_harness", resolve)
    assert client.post(f"{url}/run", json={}).status_code == 202
    result = client.get(url).json()
    report = result["triage"]
    assert report["conflicts"] == ["core.py"]
    assert report["planned"] == 2
    assert [(test["file"], test["required"]) for test in report["tests"]] == [
        ("test_core.py", True), ("test_widget.py", True),
    ]
    errors = [entry for test in report["tests"] for entry in test["failures"]]
    assert [entry["kind"] for entry in errors] == [failure], result
    followup = f"{url}/failures/{errors[0]['id']}/followup"
    if failure == "related":
        assert result["session"]["status"] == "awaiting_acceptance", result
        assert "1 项既有相关失败" in report["summary"]
        assert report["tests"][0]["status"] == "deferred"
        followed = client.post(followup)
        assert followed.status_code == 200, followed.text
        assert followed.json()["requirement_id"]
    elif failure == "unrelated":
        assert "1 项既有无关失败" in report["summary"]
        assert result["session"]["status"] == "awaiting_acceptance", result
        assert triage._git(worktree, "rev-parse", "HEAD").strip() != original_head
        assert (worktree / "test_unrelated_draft.py").is_file()
        assert "test_unrelated_draft.py" not in triage._paths(
            worktree, "ls-tree", "-r", "--name-only", "-z", "HEAD",
        )
        first = client.post(followup)
        assert first.status_code == 200, first.text
        assert client.post(followup).json() == first.json()
        cards = client.get("/api/kanban").json()
        backlog = [card for card in cards if card["status"] == "backlog"]
        assert [card["id"] for card in backlog] == [first.json()["requirement_id"]]
        assert "existing widget failure" in backlog[0]["detail"]
    else:
        assert result["session"]["status"] == "failed", result
        assert triage._git(worktree, "rev-parse", "HEAD").strip() == original_head
        followed = client.post(followup)
        assert followed.status_code == 200, followed.text
        assert followed.json()["requirement_id"]
        assert client.post(f"{url}/accept", json={}).status_code == 409

        def repair(**kwargs):
            assert "test_core.py" in kwargs["prompt"]
            checkout = Path(kwargs["worktree_path"])
            _write(checkout, "core.py", f"value = {expected_core}\n")
            return SimpleNamespace(ok=True, text="已修复 core", error="", status="completed")

        monkeypatch.setattr(conflict_agent, "run_cli_harness", repair)
        assert client.post(f"{url}/run", json={}).status_code == 202
        retried = client.get(url).json()
        assert retried["session"]["status"] == "awaiting_acceptance", retried
        assert retried["triage"]["status"] == "passed"
