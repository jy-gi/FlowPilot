"""Agent-selected conflict tests with explicit minimum-scope validation."""
import ast
import json
from pathlib import PurePosixPath
import re

import git_tree


SELECTION_START = "<<<FLOWPILOT_TEST_PLAN>>>"
SELECTION_END = "<<<END_FLOWPILOT_TEST_PLAN>>>"

SCOPES = (
    "docs_only",
    "affected_modules",
    "conflict_modules",
    "integration",
    "broad",
    "full",
)
SCOPE_RANK = {name: index for index, name in enumerate(SCOPES)}

DOCUMENT_SUFFIXES = {
    ".adoc", ".md", ".mdx", ".rst", ".txt",
}

SELECTION_RULES = """\
1. 仅文档冲突：跳过功能测试，但仍核对文档路径和引用。
2. 无冲突源码改动：至少验证受影响模块。
3. 源码冲突：至少验证冲突模块及相关功能。
4. 跨模块冲突：在模块验证外补充集成测试。
5. 公共接口、核心逻辑或影响范围不清：扩大范围，必要时执行全量测试。
6. 缺少对应测试：用 AGENTS.md 中的构建或静态检查补充，并明确标记验证局限。
7. 仅 scope=full 可选 suite，必须说明需要全量的原因。用户明确要求全量测试时，必须选择 scope=full 并覆盖 AGENTS.md 声明的全部标准测试套件。
"""

FAILURE_RULES = """\
1. 修复产生新的代码改动后重新评估影响范围：保留所有旧必跑项，并为新增改动补充相关用例。
2. 候选侧新增失败必须修复并重新验证，不得转成既有问题跳过。
3. main 上本来就存在的失败要与新增失败分开记录和判定；其中可安全修复的也要顺手在当前 PR 修复并重新验证，无法安全修复的再转需求待办，不阻断批次。
4. 依赖缺失、程序不可用、配置无效或检查无法启动属于验证环境受阻，不能判定为测试通过。
"""

_FULL_REQUEST = re.compile(
    r"(?:请|请务必|务必|必须|直接|请直接|本次|这次|本轮|要求|需要|再|都|要|\s)*"
    r"(?:(?:执行|跑|运行|做)(?:一遍|一轮|一次|个)?\s*)?"
    r"(?:全量|全套|全部|所有)(?:的)?\s*(?:测试|用例|回归测试)(?:和构建|吧)?"
    r"|(?:请\s*|please\s+)?run\s+(?:all\s+(?:the\s+)?tests|(?:the\s+)?full\s+(?:test\s+)?suite)",
    re.IGNORECASE,
)


def user_requested_full(text):
    return any(
        _FULL_REQUEST.fullmatch(clause.strip())
        for sentence in re.split(r"[。！!；;\n]", str(text or ""))
        if not re.search(r"如果|必要时|若|除非|[？?]|\bif\b", sentence, re.I)
        for clause in re.split(r"[，,]", sentence)
    )


def _git(path, *args):
    return git_tree._run(path, list(args), timeout=120).stdout.decode("utf-8")


def _paths(path, *args):
    return set(_git(path, *args).split("\0")) - {""}


def _test_kind(name):
    path = PurePosixPath(name)
    if path.suffix == ".py" and (
            path.stem.startswith("test_") or path.stem.endswith("_test")):
        return "pytest"
    if re.search(r"\.(?:test|spec)\.[cm]?[jt]s$", path.name):
        return "node"
    return ""



def _document(name):
    path = PurePosixPath(name)
    if path.suffix.casefold() == ".txt" and (
            path.stem.casefold().startswith(("requirements", "constraints", "cmakelists"))
            or path.parent.name.casefold() == "requirements"):
        return False
    return path.suffix.casefold() in DOCUMENT_SUFFIXES


def _safe_path(name):
    if not isinstance(name, str) or not name or "\x00" in name or "\\" in name:
        return False
    path = PurePosixPath(name)
    return not path.is_absolute() and ".." not in path.parts and str(path) == name


def _module(name):
    directories = PurePosixPath(name).parts[:-1]
    if not directories:
        return "."
    if (
        len(directories) >= 2
        and directories[1] not in {"build", "dist", "tests"}
    ):
        return "/".join(directories[:2])
    return directories[0]


def _python_cases(source):
    try:
        parsed = ast.parse(source)
    except (SyntaxError, ValueError):
        return set()
    cases = set()
    for node in getattr(parsed, "body", []):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test_")
        ):
            cases.add(node.name)
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            for item in node.body:
                if (
                    isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and item.name.startswith("test_")
                ):
                    cases.add(f"{node.name}::{item.name}")
    return cases


def _js_call_end(text, open_brace):
    depth = 0
    quote = ""
    escaped = False
    for index in range(open_brace, len(text)):
        char = text[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
        elif char in ("'", '"', "`"):
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index + 1
    return len(text)


def _js_cases(source):
    pattern = re.compile(
        r"(?m)^[ \t]*(?:await[ \t]+)?(test|it|describe)"
        r"(?:\.(?:only|skip|concurrent))?[ \t]*\([ \t]*(['\"`])",
    )
    calls = []
    for match in pattern.finditer(source):
        quote = match.group(2)
        start = match.end()
        end = source.find(quote, start)
        if end < 0:
            continue
        name = source[start:end]
        if quote == "`" and "${" in name:
            continue
        comma = source.find(",", end + 1)
        if comma < 0:
            continue
        brace = source.find("{", comma + 1)
        if brace < 0:
            continue
        finish = _js_call_end(source, brace)
        calls.append({
            "kind": match.group(1),
            "name": name.replace("\\'", "'").replace('\\"', '"'),
            "start": match.start(),
            "end": finish,
        })
    describe = [call for call in calls if call["kind"] == "describe"]
    cases = set()
    for call in calls:
        if call["kind"] == "describe":
            continue
        parents = sorted(
            (
                suite for suite in describe
                if suite["start"] < call["start"] and suite["end"] >= call["end"]
            ),
            key=lambda suite: suite["start"],
        )
        cases.add(" > ".join([suite["name"] for suite in parents] + [call["name"]]))
    return cases


def _tree_source(path, tree, name):
    try:
        return _git(path, "show", f"{tree}:{name}")
    except Exception:
        return ""


def _commands_from_text(text):
    commands = set()
    source = str(text or "")

    def add(line):
        line = re.sub(r"\s+#.*$", "", line.strip())
        if not line or any(operator in line for operator in ("|", "&&", ";", ">")):
            return
        tokens = [
            token[1:-1] if token[:1] == token[-1:] and token[:1] in ("'", '"') else token
            for token in re.findall(r'"[^"]*"|\'[^\']*\'|[^\s]+', line)
        ]
        if tokens:
            commands.add(_command_key(tokens))

    fenced = False
    for raw in source.splitlines():
        line = raw.strip()
        if line.startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            if line and not line.startswith(("#", "//", ">")):
                add(line)
            continue
        for match in re.finditer(r"`([^`\n]+)`", line):
            candidate = match.group(1).strip()
            first = candidate.split(None, 1)[0] if candidate else ""
            if (
                first.casefold() in {"node", "npm", "pytest", "python", "python3"}
                or first.startswith((".\\", "./"))
                or first.casefold().endswith((".exe", ".ps1", ".cmd", ".bat"))
            ):
                add(candidate)
    return commands


def _command_key(argv):
    normalized = []
    for value in argv:
        item = str(value).replace("\\", "/")
        while item.startswith("./"):
            item = item[2:]
        normalized.append(item.casefold())
    return " ".join(normalized)


def _standard_commands(instructions):
    commands = _commands_from_text(instructions)
    for command in tuple(commands):
        if command.startswith(".venv/scripts/python.exe -m "):
            commands.add("python " + command.split(" ", 1)[1])
    return commands


def _declared_node_test(commands, facts, file):
    if "node --test" in commands:
        return True
    if "npm test" not in commands:
        return False
    script = facts.get("base_package_test") or ""
    if not isinstance(script, str) or script != facts.get("package_test"):
        return False
    match = re.fullmatch(r"node --test ((?:[\w.-]+/)*[\w.*-]+)", script)
    if not match:
        return False
    pattern = PurePosixPath(match[1])
    path = PurePosixPath(file)
    return path.parent == pattern.parent and path.match(pattern.name)


def collect_facts(path, tree, base, conflicts, select_optional):
    changed = _paths(path, "diff", "--name-only", "--no-renames", "-z", base, tree)
    original = _paths(path, "ls-tree", "-r", "--name-only", "-z", base)
    candidate = _paths(path, "ls-tree", "-r", "--name-only", "-z", tree)
    try:
        diff_stat = _git(path, "diff", "--stat", "--no-renames", base, tree).strip()
    except Exception:
        diff_stat = ""
    conflicts = {
        name for name in conflicts
        if _safe_path(name)
    }
    if any(not _safe_path(name) for name in changed):
        raise ValueError("改动包含无法安全识别的路径，不能跳过验证。")
    test_files = {name for name in original | candidate if _test_kind(name)}
    tests_changed = changed & test_files
    source_changed = {
        name for name in changed
        if name not in test_files and not _document(name)
    }
    source_conflicts = {
        name for name in conflicts
        if name not in test_files and not _document(name)
    }
    required_paths = source_conflicts | source_changed | tests_changed
    modules = {_module(name) for name in source_conflicts}
    if len(modules) >= 2:
        minimum = "integration"
    elif source_conflicts:
        minimum = "conflict_modules"
    elif required_paths:
        minimum = "affected_modules"
    else:
        minimum = "docs_only"
    package = _tree_source(path, tree, "package.json")
    package_data = {}
    if package:
        try:
            package_data = json.loads(package)
        except ValueError:
            package_data = {}
    scripts = package_data.get("scripts") if isinstance(package_data, dict) else {}
    scripts = scripts if isinstance(scripts, dict) else {}
    base_test = scripts.get("test")
    if "package.json" in changed:
        try:
            base_test = json.loads(_tree_source(path, base, "package.json"))["scripts"]["test"]
        except (ValueError, KeyError, TypeError):
            base_test = None
    return {
        "base_package_test": base_test,
        "changed": changed,
        "diff_stat": diff_stat,
        "original": original,
        "candidate": candidate,
        "conflicts": conflicts,
        "source_changed": source_changed,
        "source_conflicts": source_conflicts,
        "tests_changed": tests_changed,
        "required_paths": required_paths,
        "minimum_scope": minimum,
        "modules": modules,
        "test_files": test_files & candidate,
        "has_python": any(_test_kind(name) == "pytest" for name in test_files & candidate),
        "has_python_source": any(
            PurePosixPath(name).suffix.casefold() in {".py", ".pyw"}
            for name in candidate
        ),
        "package_test": scripts.get("test"),
        "package_build": bool(scripts.get("build")),
        "instructions": _tree_source(path, base, "AGENTS.md"),
    }


def _normalize_manifest(value):
    if not isinstance(value, dict):
        raise ValueError("选测清单必须是 JSON 对象。")
    allowed = {"scope", "summary", "checks", "coverage", "limitations"}
    unknown = set(value) - allowed
    if unknown:
        raise ValueError("选测清单包含未知字段：" + "、".join(sorted(unknown)))
    scope = value.get("scope")
    if scope not in SCOPES:
        raise ValueError("选测范围无效。")
    summary = str(value.get("summary") or "").strip()
    if not summary:
        raise ValueError("选测清单必须说明选择依据。")
    checks = []
    seen = set()
    raw_checks = value.get("checks")
    if not isinstance(raw_checks, list) or len(raw_checks) > 200:
        raise ValueError("checks 必须是有限数组。")
    missing = sorted({
        raw["file"] for raw in raw_checks
        if isinstance(raw, dict) and raw.get("kind") in ("pytest", "node")
        and _safe_path(raw.get("file"))
        and (not str(raw.get("selector") or "").strip() or raw.get("whole_file"))
    })
    if missing:
        hint = "、".join(missing) + " 未指定具体用例。每条检查必须填写 selector，不能只填 name 或选择整文件。"
        if scope in ("integration", "broad"):
            hint += "还需在真实集成用例上填写 integration=true 并说明跨模块依赖。"
        raise ValueError(hint)
    for raw in raw_checks:
        if not isinstance(raw, dict):
            raise ValueError("每个检查项必须是对象。")
        kind = raw.get("kind")
        reason = str(raw.get("reason") or "").strip()
        if not reason:
            raise ValueError("每个检查项必须说明选择原因。")
        integration = raw.get("integration", False)
        if not isinstance(integration, bool):
            raise ValueError("integration 必须为 JSON 布尔值。")
        if kind in ("pytest", "node"):
            file = raw.get("file")
            if not _safe_path(file) or _test_kind(file) != kind:
                raise ValueError(f"测试文件与运行器不匹配：{file}")
            selector = str(raw.get("selector") or "").strip()
            if kind == "pytest" and selector.startswith(file + "::"):
                selector = selector[len(file) + 2:]
            if not selector:
                raise ValueError(f"{file} 未指定具体用例，请填写 selector。")
            name = str(raw.get("name") or selector).strip()
            identifier = f"{kind}::{file}::{selector}"
            item = {
                "id": identifier, "kind": kind, "file": file,
                "selector": selector, "name": name, "whole_file": False,
                "reason": reason, "integration": integration,
            }
        elif kind == "suite":
            runner = raw.get("runner")
            if runner not in ("pytest", "npm test"):
                raise ValueError("套件只支持 pytest 或 npm test。")
            item = {
                "id": f"suite::{runner}", "kind": "suite", "runner": runner,
                "reason": reason, "integration": True,
            }
        elif kind == "command":
            argv = raw.get("argv")
            if (
                not isinstance(argv, list) or not argv or len(argv) > 30
                or any(not isinstance(arg, str) or not arg or len(arg) > 500 for arg in argv)
            ):
                raise ValueError("command.argv 必须是有限的非空参数数组。")
            purpose = raw.get("purpose")
            if purpose not in ("build", "static"):
                raise ValueError("补充命令必须标记为 build 或 static。")
            key = _command_key(argv)
            item = {
                "id": "command::" + key,
                "kind": "command", "argv": argv, "purpose": purpose,
                "label": str(raw.get("label") or purpose).strip(),
                "reason": reason,
                "limitation": str(raw.get("limitation") or "").strip(),
                "integration": integration,
            }
        else:
            raise ValueError("不支持的检查类型。")
        if item["id"] in seen:
            raise ValueError("选测清单包含重复检查项。")
        seen.add(item["id"])
        checks.append(item)
    coverage = []
    raw_coverage = value.get("coverage", [])
    if not isinstance(raw_coverage, list) or len(raw_coverage) > 200:
        raise ValueError("coverage 必须是有限数组。")
    for raw in raw_coverage:
        if not isinstance(raw, dict):
            raise ValueError("每个覆盖项必须是对象。")
        paths = raw.get("paths")
        if isinstance(paths, str):
            paths = [paths]
        if (
            not isinstance(paths, list) or not paths
            or any(not _safe_path(name) for name in paths)
        ):
            raise ValueError("覆盖项必须列出有效项目路径。")
        references = raw.get("checks")
        if (
            not isinstance(references, list) or not references
            or any(not isinstance(item, str) or item not in seen for item in references)
        ):
            raise ValueError("覆盖项必须引用本轮已选检查。")
        reason = str(raw.get("reason") or "").strip()
        if not reason:
            raise ValueError("覆盖项必须说明依赖关系。")
        coverage.append({
            "paths": sorted(set(paths)),
            "checks": sorted(set(references)),
            "reason": reason,
        })
    limitations = value.get("limitations")
    if limitations is None:
        limitations = []
    if (
        not isinstance(limitations, list)
        or any(not isinstance(item, str) or not item.strip() for item in limitations)
    ):
        raise ValueError("limitations 必须是说明文本数组。")
    return {
        "scope": scope,
        "summary": summary[:2000],
        "checks": checks,
        "coverage": coverage,
        "limitations": [item.strip()[:1000] for item in limitations],
    }


def extract_selection(text):
    pattern = re.compile(
        re.escape(SELECTION_START) + r"\s*(.*?)\s*"
        + re.escape(SELECTION_END),
        re.DOTALL,
    )
    matches = pattern.findall(str(text or ""))
    if not matches:
        return None
    payload = matches[-1].strip()
    if payload.startswith("```"):
        payload = re.sub(r"^```(?:json)?\s*|\s*```$", "", payload, flags=re.DOTALL)
    try:
        return _normalize_manifest(json.loads(payload))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Agent 选测清单无效：{exc}") from exc


def merge_selection(old, new):
    if not old:
        return dict(new, preserved=[])
    checks = {item["id"]: dict(item) for item in old.get("checks", [])}
    preserved = set(old.get("preserved") or [])
    for item in new["checks"]:
        if item["id"] in checks:
            current = checks[item["id"]]
            if item.get("reason") and item["reason"] not in current["reason"]:
                current["reason"] += "；" + item["reason"]
            if item.get("integration"):
                current["integration"] = True
            for key in ("limitation", "label", "purpose", "argv"):
                if item.get(key):
                    current[key] = item[key]
        else:
            checks[item["id"]] = dict(item)
    incoming = {item["id"] for item in new["checks"]}
    for identifier in checks:
        if identifier not in incoming:
            preserved.add(identifier)
    coverage = {}
    for item in [*old.get("coverage", []), *new["coverage"]]:
        key = tuple(item["paths"])
        current = coverage.setdefault(key, {
            "paths": item["paths"], "checks": [], "reason": "",
        })
        current["checks"] = sorted(set(current["checks"]) | set(item["checks"]))
        if item["reason"] and item["reason"] not in current["reason"]:
            current["reason"] += ("；" if current["reason"] else "") + item["reason"]
    old_scope = old.get("scope", "docs_only")
    scope = max((old_scope, new["scope"]), key=lambda name: SCOPE_RANK[name])
    summary = new["summary"]
    if old.get("summary") and old["summary"] != summary:
        summary = (summary + "；" + old["summary"])[:2000]
    return {
        "scope": scope,
        "summary": summary,
        "checks": sorted(checks.values(), key=lambda item: item["id"]),
        "coverage": sorted(coverage.values(), key=lambda item: item["paths"]),
        "limitations": list(dict.fromkeys([
            *old.get("limitations", []), *new["limitations"],
        ])),
        "preserved": sorted(preserved),
    }


def capture_selection(report, text, *, required=False):
    manifest = extract_selection(text)
    if manifest is None:
        if required:
            raise ValueError(
                "Agent 未返回选测清单。请在回复末尾输出 "
                f"{SELECTION_START} JSON {SELECTION_END}。"
            )
        return False
    report["agent_selection"] = merge_selection(
        report.get("agent_selection"), manifest,
    )
    return True


def rule_skip_reason(facts):
    changed = set(facts.get("changed") or ())
    if not changed:
        return "合并结果与目标分支无净改动，按规则跳过功能测试。"
    if not facts.get("source_conflicts") and all(_document(name) for name in changed):
        return "仅文档改动，按规则跳过功能测试。"
    return ""


def validate_report_selection(report, path, tree, facts):
    selection = report.get("agent_selection")
    if not selection:
        return "缺少冲突处理 Agent 的选测清单。"
    try:
        validate_selection(selection, path, tree, facts)
    except ValueError as exc:
        return str(exc)
    return ""


def _check_exists(path, tree, check, candidate, case_index):
    kind = check["kind"]
    if kind == "suite":
        runner = check["runner"]
        if runner == "pytest":
            if not any(_test_kind(name) == "pytest" for name in candidate):
                raise ValueError("项目中没有 pytest 测试文件，不能选择 pytest 全量套件。")
        return
    if kind == "command":
        return
    file = check["file"]
    if file not in candidate:
        raise ValueError(f"选中的测试文件不存在：{file}")
    if check.get("whole_file") or not check.get("selector"):
        raise ValueError(f"{file} 未指定具体用例，请填写 selector。")
    if file not in case_index:
        source = _tree_source(path, tree, file)
        case_index[file] = _python_cases(source) if kind == "pytest" else _js_cases(source)
    selector = check["selector"]
    if kind == "pytest":
        selector = selector.split("::", 1)[-1] if selector.startswith(file + "::") else selector
        base = selector.split("[", 1)[0]
        if base not in case_index[file]:
            raise ValueError(f"pytest 用例不存在：{file}::{selector}")
    else:
        if selector not in case_index[file]:
            raise ValueError(f"Node 用例不存在：{file}::{selector}")


def _required_suites(facts):
    suites = set()
    if facts["has_python"]:
        suites.add("pytest")
    if facts["package_test"]:
        suites.add("npm test")
    return suites


def validate_selection(selection, path, tree, facts):
    if not selection:
        raise ValueError("缺少冲突处理 Agent 的选测清单。")
    scope = selection["scope"]
    minimum = facts["minimum_scope"]
    if SCOPE_RANK[scope] < SCOPE_RANK[minimum]:
        raise ValueError(
            f"选测范围 {scope} 未覆盖规则下限 {minimum}。"
        )
    checks = {item["id"]: item for item in selection["checks"]}
    case_index = {}
    for check in checks.values():
        if check["kind"] == "suite" and scope != "full":
            raise ValueError("仅在明确需要全量测试时可选择套件，请使用 full 并说明理由。")
        _check_exists(path, tree, check, facts["candidate"], case_index)
    allowed_commands = _standard_commands(facts["instructions"])
    for check in checks.values():
        runner = check.get("runner") or check["kind"]
        if runner == "pytest" and not allowed_commands.intersection({
                "pytest", "pytest -q", "python -m pytest", "python -m pytest -q"}):
            raise ValueError("AGENTS.md 未声明 pytest 标准入口。")
        if runner == "node" and not _declared_node_test(allowed_commands, facts, check["file"]):
            raise ValueError("AGENTS.md 未声明 node --test。")
        if runner == "npm test" and "npm test" not in allowed_commands:
            raise ValueError("AGENTS.md 未声明 npm test。")
        if check["kind"] == "command":
            key = _command_key(check["argv"])
            if (key not in allowed_commands or key in {"npm test", "node --test"}
                    or re.search(r"(?:^| )pytest(?: |$)", key)):
                raise ValueError(
                    "补充命令未在 AGENTS.md 的标准验证命令中声明："
                    + " ".join(check["argv"])
                )
    coverage = {}
    for item in selection["coverage"]:
        for covered_path in item["paths"]:
            coverage.setdefault(covered_path, set()).update(item["checks"])
    missing = sorted(facts["required_paths"] - set(coverage))
    if missing:
        raise ValueError(
            "选测清单未覆盖规则要求的改动或冲突路径：" + "、".join(missing)
        )
    for covered_path in sorted(facts["required_paths"]):
        referenced = [checks[item] for item in coverage.get(covered_path, ())]
        has_test = any(item["kind"] in ("pytest", "node", "suite") for item in referenced)
        has_limited_command = any(
            item["kind"] == "command" and item.get("limitation")
            for item in referenced
        )
        if not has_test and not has_limited_command:
            raise ValueError(
                f"{covered_path} 缺少对应测试，必须补充构建/静态检查并标记验证局限。"
            )
        if not has_test and not selection["limitations"] and not has_limited_command:
            raise ValueError(f"{covered_path} 缺少对应测试但未标记验证局限。")
    if scope in ("integration", "broad") and not any(
        item["kind"] == "suite" or item.get("integration")
        for item in checks.values()
    ):
        raise ValueError("跨模块或扩大范围时至少需要集成测试或全量套件。请在真实集成用例的 checks 项中填写 integration=true，并在 reason 说明验证的模块交互。")
    if scope == "full":
        selected_suites = {
            item["runner"] for item in checks.values() if item["kind"] == "suite"
        }
        if not selected_suites or selected_suites - _required_suites(facts):
            raise ValueError("全量验证必须选择项目中实际存在的测试套件。")
        missing_suites = sorted(_required_suites(facts) - selected_suites)
        if missing_suites:
            raise ValueError(
                "全量测试范围缺少套件：" + "、".join(missing_suites)
            )
    return checks, coverage


def build_plan(path, tree, base, conflicts, select_optional, report):
    facts = collect_facts(path, tree, base, conflicts, select_optional)
    skip_reason = rule_skip_reason(facts)
    if skip_reason and not report.get("required_case_ids"):
        report["selection_source"] = "rule_skip"
        report["selection_skip_reason"] = skip_reason
        report.pop("selection_error", None)
        return {
            "changed": facts["changed"],
            "original": facts["original"],
            "candidate": facts["candidate"],
            "required": set(),
            "selected": set(),
            "suites": {},
            "reasons": {},
            "files": [],
            "commands": [],
            "required_cases": [],
            "skip": True,
            "scope": "docs_only",
            "summary": skip_reason,
            "limitations": [],
            "coverage": [],
            "preserved": [],
            "selection_source": "rule_skip",
            "skip_reason": skip_reason,
        }
    requested_full = bool(report.get("user_requested_full"))
    if requested_full:
        facts["minimum_scope"] = "full"
    selection = report.get("agent_selection")
    if not selection:
        report["selection_source"] = "selection_failed"
        raise ValueError("缺少冲突处理 Agent 的选测清单。")
    source = (
        "user_full"
        if requested_full and selection.get("scope") == "full"
        else "agent"
    )
    report["selection_source"] = source
    report.pop("selection_skip_reason", None)
    try:
        checks, coverage = validate_selection(selection, path, tree, facts)
    except ValueError:
        report["selection_source"] = "selection_failed"
        raise
    if not checks:
        raise ValueError("已有必跑项，不能以空清单跳过验证。")
    conflict_check_ids = {
        identifier
        for item in selection["coverage"]
        if set(item["paths"]) & facts["source_conflicts"]
        for identifier in item["checks"]
    }
    groups = {}
    suites = {}
    commands = []
    required = set()
    for check in checks.values():
        if check["kind"] in ("pytest", "node"):
            group = groups.setdefault(check["file"], {
                "file": check["file"],
                "kind": check["kind"],
                "required": True,
                "selection_reason": check["reason"],
                "cases": [],
            })
            selector = check["selector"]
            if check["kind"] == "pytest" and selector:
                selector = check["file"] + "::" + selector
            group["cases"].append({
                "id": check["file"] if check.get("whole_file") else check["file"] + "::" + check["selector"],
                "name": check["name"],
                "selector": "" if check.get("whole_file") else selector,
                "whole_file": bool(check.get("whole_file")),
                "required": True,
                "reason": check["reason"],
                "status": "pending",
                "runnable": True,
                "check_id": check["id"],
            })
            if check["id"] in conflict_check_ids:
                required.add(check["file"])
        elif check["kind"] == "suite":
            runner = check["runner"]
            kind = "pytest" if runner == "pytest" else "node"
            suites[runner] = kind
            groups[runner] = {
                "file": runner,
                "kind": kind,
                "required": True,
                "selection_reason": check["reason"],
                "cases": [{
                    "id": check["id"], "name": f"全量套件：{runner}",
                    "selector": "", "whole_file": True, "required": True,
                    "reason": check["reason"], "status": "pending",
                    "runnable": True, "check_id": check["id"],
                }],
            }
        else:
            commands.append(check)
    reasons = {name: group["selection_reason"] for name, group in groups.items()}
    required_cases = [
        case["id"] for group in groups.values() for case in group["cases"]
    ] + [item["id"] for item in commands]
    return {
        "changed": facts["changed"],
        "original": facts["original"],
        "candidate": facts["candidate"],
        "required": required,
        "selected": set(groups),
        "suites": suites,
        "reasons": reasons,
        "files": list(groups.values()),
        "commands": commands,
        "required_cases": required_cases,
        "skip": False,
        "scope": selection["scope"],
        "summary": selection["summary"],
        "limitations": selection["limitations"],
        "coverage": selection["coverage"],
        "preserved": selection.get("preserved") or [],
        "selection_source": source,
        "skip_reason": "",
    }


def selection_contract():
    return f"""\
请根据待合并改动、冲突内容和真实依赖关系自主选择测试文件与具体用例，不按文件名猜测固定映射。
最低规则：
{SELECTION_RULES}
失败与返工规则：
{FAILURE_RULES}
FlowPilot 会校验上述规则下限。只能补充，不能删减此前必跑清单。
每个 pytest/node 检查项必须填写 selector，每个用例单列一项，禁止只填文件、用 name 替代 selector 或指定整文件。
pytest 用函数名或 TestClass::test_method，Node 用真实用例标题（嵌套用「父标题 > 子标题」）。coverage.checks 必须引用与 selector 完全一致的 ID。
scope 为 integration 或 broad 时，至少一个真实集成用例必须在 checks 项内显式写 "integration":true，并用 reason 说明实际验证的模块交互。不要给普通单测虚标，也不要用全量套件规避。
scope 取 affected_modules、conflict_modules、integration、broad、full 或 docs_only 之一。
只有明确需要全量时才使用 {{"kind":"suite","runner":"pytest","reason":"影响范围不清，执行全量测试"}} 等套件项。
缺少测试时可用 {{"kind":"command","argv":["npm","run","build"],"purpose":"build","label":"构建","reason":"缺少对应测试","limitation":"未覆盖运行时行为"}} 等已声明命令。
最终回复末尾必须包含带标记的 JSON 清单。下面是跨模块选测示例，按真实路径和用例填写，不要照抄：
{SELECTION_START}
{{
  "scope": "integration",
  "summary": "总体选择依据",
  "checks": [
    {{"kind":"pytest","file":"tests/test_x.py","selector":"test_case","integration":true,"reason":"通过真实接口验证模块间交互"}},
    {{"kind":"node","file":"frontend/x.test.mjs","selector":"case name","reason":"调用对应接口"}}
  ],
  "coverage": [
    {{"paths":["backend/module.py","frontend/view.js"],"checks":["pytest::tests/test_x.py::test_case","node::frontend/x.test.mjs::case name"],"reason":"界面调用后端接口"}}
  ],
  "limitations": []
}}
{SELECTION_END}
检查项 ID 格式：pytest/node 为“运行器::文件::用例”，套件为“suite::pytest”或“suite::npm test”。命令 ID 为 command::小写命令及参数（斜杠分隔路径），只在目标基线 AGENTS.md 已声明的标准验证命令中选择。"""
