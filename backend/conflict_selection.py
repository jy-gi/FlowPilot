"""Precise test selection for conflict merge verification."""
import ast
import difflib
import json
from pathlib import PurePosixPath
import re

import git_tree
import repositories


DIRECT = "直接改动"
NAME = "名称匹配"
CONTENT = "内容引用"
SUITE = "套件兜底"
_REASON_ORDER = (DIRECT, NAME, CONTENT, SUITE)

_ARTIFACT_DIRECTORIES = {
    ".angular", ".cache", ".next", ".nuxt", ".output", ".parcel-cache",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".svelte-kit", ".turbo",
    ".vite", "__pycache__", "build", "coverage", "dist", "htmlcov",
    "node_modules", "out", "storybook-static", "target", "vendor",
}


def _git(path, *args):
    return git_tree._run(path, list(args), timeout=120).stdout.decode("utf-8")


def _paths(path, *args):
    return set(_git(path, *args).split("\0")) - {""}


def _test_kind(name):
    path = PurePosixPath(name)
    if path.suffix == ".py" and (path.stem.startswith("test_") or path.stem.endswith("_test")):
        return "pytest"
    if re.search(r"\.(?:test|spec)\.[cm]?[jt]s$", path.name):
        return "node"
    return ""


def _stem(path):
    name = PurePosixPath(path).stem.lower().removeprefix("test_").removesuffix("_test")
    return re.sub(r"[-_.]", "_", name.removesuffix(".test").removesuffix(".spec"))


def _matches(source, test):
    stem = _stem(source)
    test_stem = _stem(test)
    return source == test or bool(stem and f"_{stem}_" in f"_{test_stem}_")


def _code(path):
    return PurePosixPath(path).suffix.lower() in {
        ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    }


def _area(name):
    if name.startswith("frontend/"):
        return "node"
    if name.startswith("backend/") or name.endswith(".py"):
        return "pytest"
    if _code(name) or name.endswith((".css", ".html")) or name in (
            "package.json", "package-lock.json"):
        return "node"
    return ""


def _artifact(name):
    parts = PurePosixPath(name.replace("\\", "/")).parts
    return any(part.casefold() in _ARTIFACT_DIRECTORIES for part in parts[:-1])


def _patterns(source):
    file = PurePosixPath(source)
    if file.suffix == ".py" and file.stem != "__init__":
        return {f"import {file.stem}", f"from {file.stem} import"}
    if _code(source):
        return {f"/{file.name}"}
    return set()


def _grep(path, tree, patterns, tests):
    # Keep literal paths within the Windows command-line limit.
    names = sorted(tests)
    for start in range(0, len(names), 64):
        matches = repositories._git(
            str(path), "--literal-pathspecs", "grep", "-l", "-z", "-I", "-F", "-f", "-", tree,
            "--", *names[start:start + 64],
            input_bytes="\n".join(sorted(patterns)).encode("utf-8"), allowed=(0, 1),
        )
        for row in matches.split(b"\0"):
            if row:
                yield row.decode("utf-8").partition(":")[2]


def _associate(path, tree, tests, sources):
    selected = {}
    eligible = {name for name in tests if _test_kind(name) and not _artifact(name)}
    sources = {name for name in sources if not _artifact(name)}

    for source in sources & eligible:
        selected[source] = {DIRECT}

    by_area = {}
    for test in eligible:
        if _area(test) == _test_kind(test):
            by_area.setdefault(_area(test), set()).add(test)
    source_by_area = {}
    for source in sources - eligible:
        area = _area(source)
        if area:
            source_by_area.setdefault(area, set()).add(source)

    for area, area_sources in source_by_area.items():
        area_tests = by_area.get(area, set())
        for source in area_sources:
            for test in area_tests:
                if _matches(source, test) and DIRECT not in selected.get(test, set()):
                    selected.setdefault(test, set()).add(NAME)

        patterns = set()
        for source in area_sources:
            patterns.update(_patterns(source))
        if patterns:
            for test in _grep(path, tree, patterns, area_tests):
                if DIRECT not in selected.get(test, set()):
                    selected.setdefault(test, set()).add(CONTENT)
    return selected


def _merge_selection(target, incoming):
    for name, reasons in incoming.items():
        target.setdefault(name, set()).update(reasons)


def _selected_tests(path, tree, tests, sources):
    return set(_associate(path, tree, tests, sources))


def _reason_text(reasons):
    if DIRECT in reasons:
        return DIRECT
    return "、".join(reason for reason in _REASON_ORDER if reason in reasons)


def plan(path, tree, base, head, conflicts, select_optional):
    changed = _paths(path, "diff", "--name-only", "--no-renames", "-z", base, tree)
    original = _paths(path, "ls-tree", "-r", "--name-only", "-z", base)
    candidate = _paths(path, "ls-tree", "-r", "--name-only", "-z", tree)
    previous = _paths(path, "ls-tree", "-r", "--name-only", "-z", head)
    tests = {
        name for name in original | candidate | previous
        if _test_kind(name) and not _artifact(name)
    }
    conflicts = {name for name in conflicts if not _artifact(name)}

    required_selection = {}
    unmatched = set()
    for source in sorted(conflicts):
        associated = _associate(path, tree, tests, {source})
        _merge_selection(required_selection, associated)
        area = _area(source)
        if area and not associated:
            unmatched.add(area)
    optional_selection = (
        _associate(path, tree, tests, changed - conflicts) if select_optional else {}
    )

    reasons = {}
    _merge_selection(reasons, required_selection)
    _merge_selection(reasons, optional_selection)
    required = set(required_selection)
    selected = required | set(optional_selection)

    if select_optional:
        for source in changed:
            area = _area(source)
            if not area or _artifact(source):
                continue
            if not any(_area(name) == area for name in selected):
                unmatched.add(area)

    suites = {}
    if "node" in unmatched and "package.json" in candidate:
        package = json.loads(_git(path, "show", f"{tree}:package.json"))
        if package.get("scripts", {}).get("test"):
            suites["npm test"] = "node"
    if "pytest" in unmatched:
        suites["pytest"] = "pytest"

    selected = {
        name for name in selected
        if name not in candidate or DIRECT in reasons[name] or _test_kind(name) not in suites.values()
    }
    reasons = {name: value for name, value in reasons.items() if name in selected}
    selected.update(suites)
    required = (required & selected) | suites.keys()
    for name in suites:
        reasons[name] = {SUITE}

    return (
        changed,
        original,
        candidate,
        required,
        selected,
        suites,
        {name: _reason_text(reasons[name]) for name in sorted(selected)},
    )


def _tree_source(path, tree, name):
    try:
        return _git(path, "show", f"{tree}:{name}")
    except Exception:
        return None


def _changed_line_ranges(before, after):
    if before is None:
        return None
    if after is None:
        return []
    old = before.splitlines()
    new_lines = after.splitlines()
    ranges = []
    matcher = difflib.SequenceMatcher(None, old, new_lines)
    for tag, _old_start, _old_end, new_start, new_end in matcher.get_opcodes():
        if tag in ("replace", "insert") and new_end > new_start:
            ranges.append((new_start + 1, new_end))
    return ranges


def _python_module_stem(module):
    return _stem(module.replace(".", "/") + ".py") if module else ""


def _node_names(node):
    names = set()
    called = set()
    for item in ast.walk(node):
        if isinstance(item, ast.Name):
            names.add(item.id)
        elif isinstance(item, ast.Call):
            function = item.func
            if isinstance(function, ast.Name):
                called.add(function.id)
            elif isinstance(function, ast.Attribute):
                called.add(function.attr)
    return names, called


def _python_cases(source, file):
    try:
        parsed = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    imports = {}
    constants = {}
    symbol_spans = []
    functions = {
        node.name: node for node in ast.walk(parsed)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    for node in ast.walk(parsed):
        if isinstance(node, ast.Import):
            names = set()
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                imports[local] = _python_module_stem(alias.name)
                names.add(local)
            symbol_spans.append((
                node.lineno, node.end_lineno or node.lineno, names,
            ))
        elif isinstance(node, ast.ImportFrom) and node.module:
            dependency = _python_module_stem(node.module)
            names = set()
            for alias in node.names:
                local = alias.asname or alias.name
                imports[local] = dependency
                names.add(local)
            symbol_spans.append((
                node.lineno, node.end_lineno or node.lineno, names,
            ))
        elif isinstance(node, ast.Assign):
            names, _ = _node_names(node.value)
            dependencies = {
                imports[name] for name in names if name in imports
            }
            if dependencies:
                targets = set()
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        constants[target.id] = dependencies
                        targets.add(target.id)
                if targets:
                    symbol_spans.append((
                        node.lineno, node.end_lineno or node.lineno, targets,
                    ))

    def dependencies(node, extra_names=()):
        found_names = set()
        found_calls = set()
        spans = []
        pending = [node]
        extra = list(extra_names)
        seen = set()
        while pending or extra:
            current = pending.pop() if pending else functions.get(extra.pop())
            if current is None or id(current) in seen:
                continue
            seen.add(id(current))
            spans.append((
                getattr(current, "lineno", 1),
                getattr(current, "end_lineno", getattr(current, "lineno", 1)),
            ))
            names, calls = _node_names(current)
            found_names.update(names)
            found_calls.update(calls)
            for argument in getattr(current, "args", ast.arguments()).args:
                extra.append(argument.arg)
            for name in calls:
                if name in functions:
                    pending.append(functions[name])
        dependencies = {
            imports[name] for name in found_names if name in imports
        }
        for name in found_names:
            dependencies.update(constants.get(name, ()))
        for start, end, names in symbol_spans:
            if found_names & names:
                spans.append((start, end))
        return dependencies, sorted(set(spans))

    cases = []
    for node in getattr(parsed, "body", []):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            start = min([node.lineno, *[item.lineno for item in node.decorator_list]])
            case_dependencies, case_spans = dependencies(node)
            cases.append({
                "name": node.name,
                "display": node.name,
                "id": f"{file}::{node.name}",
                "selector": f"{file}::{node.name}",
                "span": (start, node.end_lineno or node.lineno),
                "dependencies": case_dependencies,
                "dependency_spans": case_spans,
                "runnable": True,
            })
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            setup = [
                item for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                and item.name in ("setUp", "setUpClass")
            ]
            for method in node.body:
                if (isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and method.name.startswith("test_")):
                    start = min([
                        method.lineno, *[item.lineno for item in method.decorator_list],
                    ])
                    method_dependencies, method_spans = dependencies(method)
                    for setup_method in setup:
                        setup_dependencies, setup_spans = dependencies(setup_method)
                        method_dependencies.update(setup_dependencies)
                        method_spans.extend(setup_spans)
                    display = f"{node.name}::{method.name}"
                    cases.append({
                        "name": method.name,
                        "display": display,
                        "id": f"{file}::{display}",
                        "selector": f"{file}::{display}",
                        "span": (start, method.end_lineno or method.lineno),
                        "dependencies": method_dependencies,
                        "dependency_spans": sorted(set(method_spans)),
                        "runnable": True,
                    })
    return cases


def _js_call_end(text, open_brace):
    depth = 0
    quote = ""
    escaped = False
    index = open_brace
    while index < len(text):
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
        index += 1
    return len(text)


def _js_calls(source):
    pattern = re.compile(
        r"(?m)^[ \t]*(?:await[ \t]+)?(test|it|describe)"
        r"(?:\.(?:only|skip|concurrent))?[ \t]*\([ \t]*(['\"`])",
    )
    calls = []
    for match in pattern.finditer(source):
        quote = match.group(2)
        start = match.end()
        end = start
        escaped = False
        while end < len(source):
            char = source[end]
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                break
            end += 1
        if end >= len(source):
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
            "span": (
                source.count("\n", 0, match.start()) + 1,
                source.count("\n", 0, finish) + 1,
            ),
            "body": source[brace + 1:finish - 1],
        })
    return calls


def _js_import_records(source):
    records = []
    for match in re.finditer(
            r"(?m)^[ \t]*import[ \t]+(.+?)[ \t]+from[ \t]+['\"]([^'\"]+)['\"]",
            source,
    ):
        dependency = _stem(match.group(2).split("/")[-1])
        clause = match.group(1).strip()
        locals_ = set()
        named = re.search(r"\{([^}]+)\}", clause)
        if named:
            for item in named.group(1).split(","):
                parts = item.strip().split()
                local = parts[-1] if parts else ""
                if local:
                    locals_.add(local)
        namespace = re.search(r"\*\s+as\s+([A-Za-z_$][\w$]*)", clause)
        if namespace:
            locals_.add(namespace.group(1))
        default = clause.split(",", 1)[0].strip()
        if default and not default.startswith(("{", "*")):
            locals_.add(default)
        records.append((
            source.count("\n", 0, match.start()) + 1,
            source.count("\n", 0, match.end()) + 1,
            dependency,
            locals_,
        ))
    for match in re.finditer(
            r"(?m)^[ \t]*(?:const|let|var)[ \t]+([A-Za-z_$][\w$]*)"
            r"[ \t]*=[ \t]*require\([ \t]*['\"]([^'\"]+)['\"]",
            source,
    ):
        records.append((
            source.count("\n", 0, match.start()) + 1,
            source.count("\n", 0, match.end()) + 1,
            _stem(match.group(2).split("/")[-1]),
            {match.group(1)},
        ))
    return records


def _js_imports(source):
    imports = {}
    for _start, _end, dependency, locals_ in _js_import_records(source):
        for local in locals_:
            imports[local] = dependency
    return imports


def _js_helpers(source):
    helpers = {}
    patterns = (
        re.compile(r"(?m)^[ \t]*function[ \t]+([A-Za-z_$][\w$]*)[ \t]*\("),
        re.compile(
            r"(?m)^[ \t]*(?:const|let|var)[ \t]+([A-Za-z_$][\w$]*)"
            r"[ \t]*=[ \t]*(?:async[ \t]+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)"
            r"[ \t]*=>[ \t]*\{",
        ),
    )
    for pattern in patterns:
        for match in pattern.finditer(source):
            brace = source.find("{", match.end())
            if brace < 0:
                continue
            finish = _js_call_end(source, brace)
            helpers[match.group(1)] = {
                "body": source[brace + 1:finish - 1],
                "span": (
                    source.count("\n", 0, match.start()) + 1,
                    source.count("\n", 0, finish) + 1,
                ),
            }
    return helpers


def _js_dependencies(body, imports, helpers):
    pending = [body]
    found = set()
    spans = []
    seen = set()
    while pending:
        current = pending.pop()
        if not current or current in seen:
            continue
        seen.add(current)
        names = set(re.findall(r"[A-Za-z_$][\w$]*", current))
        found.update(names)
        for name in names:
            helper = helpers.get(name)
            if helper:
                spans.append(helper["span"])
                pending.append(helper["body"])
    dependencies = {imports[name] for name in found if name in imports}
    return dependencies, sorted(set(spans)), found


def _js_cases(source, file):
    imports = _js_imports(source)
    import_records = _js_import_records(source)
    helpers = _js_helpers(source)
    calls = _js_calls(source)
    suites = [call for call in calls if call["kind"] == "describe"]
    cases = []
    for call in calls:
        if call["kind"] == "describe":
            continue
        parents = sorted(
            (
                suite for suite in suites
                if suite["start"] < call["start"] and suite["end"] >= call["end"]
            ),
            key=lambda suite: suite["start"],
        )
        parts = [suite["name"] for suite in parents] + [call["name"]]
        display = " > ".join(parts)
        dependencies, spans, identifiers = _js_dependencies(
            call["body"], imports, helpers,
        )
        for start, end, _dependency, locals_ in import_records:
            if identifiers & locals_:
                spans.append((start, end))
        cases.append({
            "name": call["name"],
            "display": display,
            "id": f"{file}::{display}",
            "selector": display,
            "span": call["span"],
            "dependencies": dependencies,
            "dependency_spans": sorted(set(spans)),
            "runnable": True,
        })
    return cases


def _discover_cases(path, tree, file):
    source = _tree_source(path, tree, file)
    if source is None:
        return []
    kind = _test_kind(file)
    if kind == "pytest":
        return _python_cases(source, file)
    if kind == "node":
        return _js_cases(source, file)
    return []


def _reason_order(reasons):
    return [reason for reason in _REASON_ORDER if reason in reasons]


def case_plan(path, tree, base, head, conflicts, select_optional, *, base_plan=None):
    changed, original, candidate, required, selected, suites, reasons = (base_plan or plan)(
        path, tree, base, head, conflicts, select_optional,
    )
    changed_sources = set(conflicts)
    if select_optional:
        changed_sources.update(changed - changed_sources)
    result = []
    for file in sorted(selected):
        if file in suites:
            result.append({
                "file": file, "kind": suites[file], "required": True,
                "selection_reason": SUITE,
                "cases": [{
                    "id": file, "name": "全量套件兜底", "selector": "",
                    "whole_file": True, "required": True, "reason": SUITE,
                    "status": "pending",
                }],
            })
            continue
        kind = _test_kind(file)
        if not kind:
            continue
        before = _tree_source(path, base, file)
        after = _tree_source(path, tree, file)
        before_cases = _discover_cases(path, base, file) if before is not None else []
        cases = _discover_cases(path, tree, file) if after is not None else []
        if not cases and before is not None and after is None:
            cases = [dict(case) for case in before_cases]
            for case in cases:
                case["runnable"] = False
        if not cases:
            result.append({
                "file": file, "kind": kind, "required": True,
                "selection_reason": reasons[file],
                "cases": [{
                    "id": file, "name": "整文件（无法解析用例）",
                    "selector": file, "whole_file": True, "required": True,
                    "reason": reasons[file], "status": "pending",
                    "runnable": after is not None,
                }],
            })
            continue
        changed_ranges = _changed_line_ranges(before, after)
        selected_cases = []
        file_reasons = set(reasons[file].split("、"))
        for case in cases:
            case_reasons = set()
            if DIRECT in file_reasons:
                if changed_ranges is None or case.get("runnable") is False:
                    case_reasons.add(DIRECT)
                elif changed_ranges:
                    affected_spans = [case["span"], *case.get("dependency_spans", [])]
                    if any(
                            start <= span_end and end >= span_start
                            for start, end in changed_ranges
                            for span_start, span_end in affected_spans):
                        case_reasons.add(DIRECT)
            for source in changed_sources:
                if source == file or _test_kind(source):
                    continue
                if _matches(source, case["display"]) or _matches(source, case["name"]):
                    case_reasons.add(NAME)
                if _stem(source) in case["dependencies"]:
                    case_reasons.add(CONTENT)
            if not case_reasons:
                continue
            selected_cases.append({
                "id": case["id"],
                "name": case["display"],
                "selector": case["selector"],
                "whole_file": False,
                "required": True,
                "reason": _reason_text(case_reasons),
                "status": "pending",
                "runnable": case.get("runnable", True),
            })
        after_ids = {case["id"] for case in cases}
        if DIRECT in file_reasons:
            for case in before_cases:
                if case["id"] in after_ids:
                    continue
                selected_cases.append({
                    "id": case["id"], "name": case["display"],
                    "selector": "", "whole_file": False, "required": True,
                    "reason": "测试用例被删除", "status": "blocked",
                    "runnable": False,
                })
        if not selected_cases:
            if DIRECT in file_reasons and changed_ranges:
                # Import/helper changes can affect every case even when no test body changed.
                selected_cases = [{
                    "id": case["id"], "name": case["display"],
                    "selector": case["selector"], "whole_file": False,
                    "required": True,
                    "reason": "测试文件公共代码改动",
                    "status": "pending", "runnable": case.get("runnable", True),
                } for case in cases]
            else:
                continue
        result.append({
            "file": file,
            "kind": kind,
            "required": True,
            "selection_reason": reasons[file],
            "cases": selected_cases,
        })
    return {
        "changed": changed,
        "original": original,
        "candidate": candidate,
        "required": required,
        "selected": selected,
        "suites": suites,
        "reasons": reasons,
        "files": result,
        "required_cases": [
            case["id"]
            for file in result for case in file["cases"] if case.get("required")
        ],
    }
