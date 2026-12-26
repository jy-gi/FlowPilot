import json

import pytest

import conflict_test_policy as policy


def _facts(**overrides):
    value = {
        "changed": {"backend/core.py"},
        "original": set(),
        "candidate": {"backend/core.py", "backend/tests/test_core.py"},
        "conflicts": set(),
        "source_changed": {"backend/core.py"},
        "source_conflicts": set(),
        "tests_changed": set(),
        "required_paths": {"backend/core.py"},
        "minimum_scope": "affected_modules",
        "modules": set(),
        "test_files": {"backend/tests/test_core.py"},
        "has_python": True,
        "has_python_source": True,
        "package_test": None,
        "package_build": False,
        "instructions": "`python -m pytest -q` `npm test` `node --test`",
    }
    value.update(overrides)
    return value


def _selection(scope, checks, coverage=None, limitations=None):
    return {
        "scope": scope,
        "summary": "依据真实依赖选择",
        "checks": checks,
        "coverage": coverage or [],
        "limitations": limitations or [],
        "preserved": [],
    }


def _pytest_case(identifier="backend/tests/test_core.py::test_value"):
    file, selector = identifier.split("::", 1)
    return {
        "id": "pytest::" + identifier,
        "kind": "pytest",
        "file": file,
        "selector": selector,
        "name": selector,
        "whole_file": False,
        "reason": "直接依赖 core",
        "integration": False,
    }


def test_file_only_broad_plan_reports_all_missing_selectors_and_integration(monkeypatch):
    import conflict_agent as agent

    files = ["backend/tests/test_main_agents.py", "backend/tests/test_attachments.py"]
    plan = {"scope": "broad", "summary": "跨模块验证", "checks": [
        {"kind": "pytest", "file": name, "name": "回归", "reason": "附件查询"}
        for name in files
    ]}
    with pytest.raises(ValueError) as error:
        policy._normalize_manifest(plan)
    for field in [*files, "selector", "integration=true"]:
        assert field in str(error.value)
    prompt = agent._build_selection_only_prompt(
        {}, {"required_case_ids": ["old.py::test_keep"]},
        _facts(instructions="x" * 6800 + "命令表"), str(error.value),
    )
    assert '"integration":true' in prompt and "old.py::test_keep" in prompt and "命令表" in prompt
    for item in plan["checks"]:
        item.update(selector="test_attach", whole_file=True)
    with pytest.raises(ValueError, match="整文件"):
        policy._normalize_manifest(plan)
    for item in plan["checks"]:
        item.pop("whole_file")
    plan["checks"][0]["integration"] = "false"
    with pytest.raises(ValueError, match="布尔"):
        policy._normalize_manifest(plan)
    plan["checks"][0]["integration"] = True
    plan["coverage"] = [{"paths": ["backend/core.py"], "reason": "验证附件查询链路",
                         "checks": ["pytest::" + name + "::test_attach" for name in files]}]
    monkeypatch.setattr(policy, "_tree_source", lambda *args: "def test_attach(): pass")
    policy.validate_selection(policy._normalize_manifest(plan), ".", "tree", _facts(candidate=set(files)))


def test_prompt_example_parses_and_dependencies_are_not_documents():
    example = policy.extract_selection(policy.selection_contract())
    assert example["scope"] == "integration" and example["checks"][0]["integration"]
    for name in ("requirements.txt", "backend/requirements/dev.txt", "CMakeLists.txt"):
        assert not policy._document(name)
    assert policy._document("docs/help.txt")


def test_node_subset_requires_unchanged_declared_npm_runner_and_matching_path():
    script = "node --test frontend/*.test.mjs"
    facts = _facts(base_package_test=script, package_test=script)
    file = "frontend/main-agents.test.mjs"
    assert policy._declared_node_test({"npm test"}, facts, file)
    assert not policy._declared_node_test(set(), facts, file)
    assert not policy._declared_node_test({"npm test"}, facts, "other/" + file)
    facts["package_test"] = "node --test"
    assert not policy._declared_node_test({"npm test"}, facts, file)
    facts.update(base_package_test="npm run custom", package_test="npm run custom")
    assert not policy._declared_node_test({"npm test"}, facts, file)


def test_docs_only_scope_allows_skipping_functional_tests(monkeypatch):
    facts = _facts(
        changed={"docs/guide.md"},
        source_changed=set(),
        required_paths=set(),
        minimum_scope="docs_only",
        has_python=False,
    )
    monkeypatch.setattr(policy, "_check_exists", lambda *args: None)
    checks, coverage = policy.validate_selection(
        _selection("docs_only", []), ".", "tree", facts,
    )
    assert checks == {} and coverage == {}


def test_agent_scope_must_cover_path_minimum_and_not_understate_conflicts(monkeypatch):
    monkeypatch.setattr(policy, "_check_exists", lambda *args: None)
    with pytest.raises(ValueError, match="未覆盖规则下限"):
        policy.validate_selection(
            _selection("docs_only", []), ".", "tree",
            _facts(minimum_scope="conflict_modules", source_conflicts={"backend/core.py"}),
        )
    with pytest.raises(ValueError, match="未覆盖规则要求"):
        policy.validate_selection(
            _selection("affected_modules", [_pytest_case()]), ".", "tree", _facts(),
        )


def test_cross_module_scope_requires_integration_or_suite(monkeypatch):
    facts = _facts(minimum_scope="integration", modules={"backend", "frontend"})
    monkeypatch.setattr(policy, "_check_exists", lambda *args: None)
    check = _pytest_case()
    selection = _selection("integration", [check], [{
        "paths": ["backend/core.py"], "checks": [check["id"]],
        "reason": "真实依赖",
    }])
    with pytest.raises(ValueError, match="集成测试或全量套件"):
        policy.validate_selection(selection, ".", "tree", facts)
    check["integration"] = True
    policy.validate_selection(selection, ".", "tree", facts)


def test_missing_tests_require_limited_build_or_static_check(monkeypatch):
    facts = _facts(
        instructions=(
            "```powershell\n"
            ".\\scripts\\build.ps1\n"
            "```\n"
        ),
    )
    command = {
        "id": "command::scripts/build.ps1",
        "kind": "command",
        "argv": ["scripts/build.ps1"],
        "purpose": "build",
        "label": "构建",
        "reason": "模块没有对应测试",
        "limitation": "构建不能覆盖运行时行为",
        "integration": False,
    }
    selection = _selection("affected_modules", [command], [{
        "paths": ["backend/core.py"], "checks": [command["id"]],
        "reason": "没有对应测试",
    }])
    monkeypatch.setattr(policy, "_check_exists", lambda *args: None)
    with pytest.raises(ValueError, match="标记验证局限"):
        command["limitation"] = ""
        policy.validate_selection(selection, ".", "tree", facts)
    command["limitation"] = "构建不能覆盖运行时行为"
    policy.validate_selection(selection, ".", "tree", facts)


def test_command_must_be_declared_in_agents(monkeypatch):
    command = {
        "id": "command::python -m arbitrary",
        "kind": "command",
        "argv": ["python", "-m", "arbitrary"],
        "purpose": "static",
        "label": "任意检查",
        "reason": "补充检查",
        "limitation": "未覆盖运行时",
        "integration": False,
    }
    monkeypatch.setattr(policy, "_check_exists", lambda *args: None)
    with pytest.raises(ValueError, match="AGENTS.md"):
        policy.validate_selection(
            _selection("affected_modules", [command], [{
                "paths": ["backend/core.py"], "checks": [command["id"]],
                "reason": "补充",
            }]),
            ".", "tree", _facts(),
        )


def test_full_scope_requires_all_standard_suites(monkeypatch):
    facts = _facts(minimum_scope="full", package_test="node --test")
    suite = {
        "id": "suite::pytest", "kind": "suite", "runner": "pytest",
        "reason": "全量", "integration": True,
    }
    monkeypatch.setattr(policy, "_check_exists", lambda *args: None)
    with pytest.raises(ValueError, match="npm test"):
        policy.validate_selection(
            _selection("full", [suite], [{
                "paths": ["backend/core.py"], "checks": [suite["id"]],
                "reason": "全量验证",
            }]),
            ".", "tree", facts,
        )


def test_marker_parser_and_merge_only_add_checks():
    old = policy._normalize_manifest({
        "scope": "affected_modules",
        "summary": "首次选择",
        "checks": [{
            "kind": "pytest",
            "file": "backend/tests/test_core.py",
            "selector": "test_value",
            "reason": "直接依赖",
        }],
        "coverage": [{
            "paths": ["backend/core.py"],
            "checks": ["pytest::backend/tests/test_core.py::test_value"],
            "reason": "调用 core.value",
        }],
    })
    text = policy.SELECTION_START + "\n" + json.dumps({
        "scope": "affected_modules",
        "summary": "补充另一用例",
        "checks": [{
            "kind": "pytest",
            "file": "backend/tests/test_other.py",
            "selector": "test_extra",
            "reason": "同为公共接口调用方",
        }],
    }) + "\n" + policy.SELECTION_END
    merged = policy.merge_selection(old, policy.extract_selection(text))
    identifiers = {item["id"] for item in merged["checks"]}
    assert identifiers == {
        "pytest::backend/tests/test_core.py::test_value",
        "pytest::backend/tests/test_other.py::test_extra",
    }
    assert "pytest::backend/tests/test_core.py::test_value" in merged["preserved"]


def test_agent_selection_builds_exact_case_plan(monkeypatch):
    facts = _facts()
    report = {
        "agent_selection": _selection(
            "affected_modules",
            [_pytest_case()],
            [{
                "paths": ["backend/core.py"],
                "checks": ["pytest::backend/tests/test_core.py::test_value"],
                "reason": "test_value 直接使用 core",
            }],
        ),
    }
    monkeypatch.setattr(
        policy, "collect_facts", lambda *args: facts,
    )
    monkeypatch.setattr(policy, "_check_exists", lambda *args: None)
    plan = policy.build_plan(
        ".", "tree", "base", [], True, report,
    )
    group, = plan["files"]
    assert group["file"] == "backend/tests/test_core.py"
    assert [case["selector"] for case in group["cases"]] == [
        "backend/tests/test_core.py::test_value",
    ]
    assert group["cases"][0]["reason"] == "直接依赖 core"
    assert plan["required_cases"] == [
        "backend/tests/test_core.py::test_value",
    ]


def test_repair_changes_require_expanded_coverage_and_keep_old_checks(monkeypatch):
    old_check = _pytest_case()
    old = _selection("affected_modules", [old_check], [{
        "paths": ["backend/core.py"], "checks": [old_check["id"]],
        "reason": "直接依赖 core",
    }])
    facts = _facts(
        changed={"backend/core.py", "backend/helper.py"},
        source_changed={"backend/core.py", "backend/helper.py"},
        required_paths={"backend/core.py", "backend/helper.py"},
    )
    monkeypatch.setattr(policy, "collect_facts", lambda *args: facts)
    monkeypatch.setattr(policy, "_check_exists", lambda *args: None)
    report = {"agent_selection": old}
    with pytest.raises(ValueError, match="backend/helper.py"):
        policy.build_plan(".", "tree", "base", [], True, report)

    added = _pytest_case("backend/tests/test_helper.py::test_helper")
    report["agent_selection"] = policy.merge_selection(old, _selection(
        "affected_modules", [added], [{
            "paths": ["backend/helper.py"], "checks": [added["id"]],
            "reason": "修复新增对 helper 的依赖",
        }],
    ))
    plan = policy.build_plan(".", "tree", "base", [], True, report)
    assert {case["id"] for case in plan["files"] for case in case["cases"]} == {
        "backend/tests/test_core.py::test_value",
        "backend/tests/test_helper.py::test_helper",
    }
    assert old_check["id"] in plan["preserved"]
    assert "backend/helper.py" in {
        path for item in plan["coverage"] for path in item["paths"]
    }


def test_build_plan_skips_no_net_change_and_docs_only_without_agent_selection(monkeypatch):
    facts = _facts(
        changed=set(),
        source_changed=set(),
        required_paths=set(),
        minimum_scope="docs_only",
    )
    monkeypatch.setattr(policy, "collect_facts", lambda *args: facts)
    report = {}
    plan = policy.build_plan(".", "tree", "base", [], True, report)
    assert plan["skip"] is True
    assert report["selection_source"] == "rule_skip"
    assert "无净改动" in plan["summary"]
    assert plan["files"] == [] and plan["commands"] == []

    docs = _facts(
        changed={"docs/guide.md"},
        source_changed=set(),
        required_paths=set(),
        minimum_scope="docs_only",
    )
    monkeypatch.setattr(policy, "collect_facts", lambda *args: docs)
    report = {}
    plan = policy.build_plan(".", "tree", "base", [], True, report)
    assert plan["skip"] is True
    assert report["selection_source"] == "rule_skip"
    assert "仅文档改动" in plan["summary"]
    assert report.get("agent_selection") is None


def test_missing_or_invalid_selection_never_falls_back_to_full_suites(monkeypatch):
    monkeypatch.setattr(policy, "collect_facts", lambda *args: _facts())
    report = {}
    with pytest.raises(ValueError, match="缺少冲突处理 Agent 的选测清单"):
        policy.build_plan(".", "tree", "base", [], True, report)
    assert report["selection_source"] == "selection_failed"

    invalid = {"agent_selection": _selection("affected_modules", [_pytest_case()])}
    monkeypatch.setattr(policy, "_check_exists", lambda *args: None)
    with pytest.raises(ValueError, match="未覆盖规则要求"):
        policy.build_plan(".", "tree", "base", [], True, invalid)
    assert invalid["selection_source"] == "selection_failed"
    assert not any(
        item["kind"] == "suite"
        for item in invalid["agent_selection"]["checks"]
    )


def test_nonexistent_case_is_rejected(monkeypatch):
    facts = _facts()
    monkeypatch.setattr(policy, "collect_facts", lambda *args: facts)
    monkeypatch.setattr(
        policy, "_tree_source",
        lambda *args: "def test_existing():\n    pass\n",
    )
    selection = _selection("affected_modules", [_pytest_case()], [{
        "paths": ["backend/core.py"],
        "checks": ["pytest::backend/tests/test_core.py::test_value"],
        "reason": "覆盖核心改动",
    }])
    report = {"agent_selection": selection}
    with pytest.raises(ValueError, match="用例不存在"):
        policy.build_plan(".", "tree", "base", [], True, report)
    assert report["selection_source"] == "selection_failed"


def test_user_requested_full_detection_ignores_negated_requests():
    assert policy.user_requested_full("请跑全量测试，确认没有回归")
    assert policy.user_requested_full("这次执行全部测试和构建")
    assert policy.user_requested_full("请 run all tests")
    assert policy.user_requested_full("不要整组重跑，直接全量测试")
    assert not policy.user_requested_full("不要跑全量测试，只跑相关用例")
    assert not policy.user_requested_full("不用全量，按选测清单执行")
    for sentence in ("不跑全量测试", "不要默认跑全量测试", "如果有必要才跑全量测试",
                     "完整测试清单要保留", "只运行选中的所有用例"):
        assert not policy.user_requested_full(sentence)
    assert not policy.user_requested_full("继续")
    assert not policy.user_requested_full("")


def test_user_full_request_forces_full_scope_and_marks_source(monkeypatch):
    def facts():
        return _facts(minimum_scope="affected_modules", package_test="node --test")

    monkeypatch.setattr(policy, "collect_facts", lambda *args: facts())
    monkeypatch.setattr(policy, "_check_exists", lambda *args: None)
    partial = _selection("affected_modules", [_pytest_case()], [{
        "paths": ["backend/core.py"],
        "checks": ["pytest::backend/tests/test_core.py::test_value"],
        "reason": "直接依赖",
    }])
    report = {"user_requested_full": True, "agent_selection": partial}
    with pytest.raises(ValueError, match="未覆盖规则下限 full"):
        policy.build_plan(".", "tree", "base", [], True, report)
    assert report["selection_source"] == "selection_failed"

    suites = [
        {"id": "suite::pytest", "kind": "suite", "runner": "pytest",
         "reason": "用户要求全量", "integration": True},
        {"id": "suite::npm test", "kind": "suite", "runner": "npm test",
         "reason": "用户要求全量", "integration": True},
    ]
    full = _selection("full", suites, [{
        "paths": ["backend/core.py"],
        "checks": ["suite::pytest", "suite::npm test"],
        "reason": "用户明确要求全量",
    }])
    report = {"user_requested_full": True, "agent_selection": full}
    plan = policy.build_plan(".", "tree", "base", [], True, report)
    assert report["selection_source"] == "user_full"
    assert plan["selection_source"] == "user_full"
    assert plan["scope"] == "full"
    assert {group["file"] for group in plan["files"]} == {"pytest", "npm test"}

    docs = _facts(
        changed={"docs/guide.md"},
        source_changed=set(),
        required_paths=set(),
        minimum_scope="docs_only",
    )
    monkeypatch.setattr(policy, "collect_facts", lambda *args: docs)
    report = {"user_requested_full": True}
    plan = policy.build_plan(".", "tree", "base", [], True, report)
    assert plan["skip"] is True
    assert report["selection_source"] == "rule_skip"
