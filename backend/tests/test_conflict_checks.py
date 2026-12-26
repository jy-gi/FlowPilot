import threading
import time

import pytest

import conflict_checks as checks
import check_runner


def test_project_budgets():
    assert checks.budgets("{}") == {
        "frontend": 120, "backend": 600, "suite": 1200, "concurrency": 4,
    }
    assert checks.budgets('{"backend":42}')["backend"] == 42
    assert checks.budgets('{"concurrency":8}')["concurrency"] == 8
    for invalid in [
        '[]', '{"suite":0}', '{"backend":true}', '{"typo":120}', '{',
        '{"concurrency":0}', '{"concurrency":9}', '{"concurrency":true}',
    ]:
        with pytest.raises(ValueError):
            checks.budgets(invalid)


def _execute(monkeypatch, run, size=1, concurrency=4):
    monkeypatch.setattr(checks.conflict_cache, "fingerprint", lambda root: None)
    monkeypatch.setattr(check_runner, "describe", lambda item: {})
    monkeypatch.setattr(check_runner, "run", run)
    jobs = [({"file": f"test_{n}.py", "timeout": 600},
             {"timeout": 600, "argv": ["python"], "index": n})
            for n in range(size)]
    events = []
    owner = threading.get_ident()

    def event(title, detail):
        assert threading.get_ident() == owner
        events.append((title, jobs[0][0].get("completed_cases")))

    checks.execute(".", "tree", jobs, event=event, on_process=None,
                   cancelled=lambda: False, automatic=True, concurrency=concurrency)
    return [e for e, _ in jobs], events


@pytest.mark.parametrize("outcomes", [["failed"], ["timeout", "passed"], ["timeout", "timeout"]])
def test_only_timeouts_retry(monkeypatch, outcomes):
    calls = []

    def run(root, tree, item, desc, **kw):
        outcome = outcomes[len(calls)]
        calls.append(item["timeout"])
        kw["progress"](3, "progress")
        return dict(status="blocked" if outcome == "timeout" else outcome, reason=outcome,
                    output="tail", timed_out=outcome == "timeout", elapsed_seconds=7, completed_cases=4)

    (entry,), events = _execute(monkeypatch, run)
    assert calls == [600, 1200][:len(outcomes)]
    assert ("", 3) in events
    assert len(entry["attempts"]) == len(outcomes)
    assert entry["attempts"][0]["output"] == "tail"
    assert entry["completed_cases"] == 4 and entry["elapsed_seconds"] == 7
    if outcomes[-1] == "timeout":
        assert entry["status"] == "blocked" and "人工确认" in entry["reason"]
    else:
        assert entry["status"] == outcomes[-1]


def test_timeout_retry_deselects_pytest_cases_that_already_passed(monkeypatch):
    calls = []
    outcomes = iter([
        {
            "status": "blocked", "reason": "timeout", "timed_out": True,
            "completed_cases": 3, "passed_cases": [
                "backend/tests/test_group.py::test_one",
                "backend/tests/test_group.py::test_two[param]",
            ],
        },
        {
            "status": "passed", "reason": "通过", "timed_out": False,
            "completed_cases": 1,
        },
    ])
    monkeypatch.setattr(checks.conflict_cache, "fingerprint", lambda root: None)
    monkeypatch.setattr(check_runner, "describe", lambda item: {})

    def run(root, tree, item, description, **kwargs):
        calls.append(item["argv"])
        kwargs["progress"](1, "progress")
        return next(outcomes)

    monkeypatch.setattr(check_runner, "run", run)
    entry = {"file": "backend/tests/test_group.py", "timeout": 600}
    item = {
        "kind": "test", "timeout": 600,
        "argv": ["python", "-m", "pytest", "-v", "./backend/tests/test_group.py"],
    }
    checks.execute(".", "tree", [(entry, item)], event=lambda *_: None,
                   on_process=None, cancelled=lambda: False, automatic=True)

    assert len(calls) == 2
    assert "--deselect=backend/tests/test_group.py::test_one" not in calls[0]
    assert "--deselect=backend/tests/test_group.py::test_one" in calls[1]
    assert "--deselect=backend/tests/test_group.py::test_two[param]" in calls[1]
    assert entry["status"] == "passed"
    assert entry["completed_cases"] == 3
    assert "续跑复用前次 2 个" in entry["reason"]
    assert len(entry["attempts"]) == 2


def test_timeout_retry_skips_node_cases_that_already_passed(monkeypatch):
    calls = []
    outcomes = iter([
        {
            "status": "blocked", "reason": "timeout", "timed_out": True,
            "completed_cases": 2, "passed_cases": ["用例 A", "参数[1]"],
        },
        {
            "status": "passed", "reason": "通过", "timed_out": False,
            "completed_cases": 1,
        },
    ])
    monkeypatch.setattr(checks.conflict_cache, "fingerprint", lambda root: None)
    monkeypatch.setattr(check_runner, "describe", lambda item: {})

    def run(root, tree, item, description, **kwargs):
        calls.append(item["argv"])
        return next(outcomes)

    monkeypatch.setattr(check_runner, "run", run)
    entry = {"file": "frontend/sample.test.mjs", "timeout": 120}
    item = {
        "kind": "test", "timeout": 120,
        "argv": [
            "node", "--test", "--test-reporter=tap",
            "./frontend/sample.test.mjs",
        ],
    }
    checks.execute(".", "tree", [(entry, item)], event=lambda *_: None,
                   on_process=None, cancelled=lambda: False, automatic=True)

    assert len(calls) == 2
    assert not any(arg.startswith("--test-skip-pattern") for arg in calls[0])
    skip = next(arg for arg in calls[1] if arg.startswith("--test-skip-pattern"))
    assert skip == "--test-skip-pattern=^(?:用例\\ A|参数\\[1\\])$"
    assert entry["status"] == "passed"
    assert entry["completed_cases"] == 3


def test_limits_concurrency_without_skipping_automatic_checks(monkeypatch):
    lock = threading.Lock()
    calls = []
    active = 0
    peak = 0

    def run(*args, **kw):
        nonlocal active, peak
        with lock:
            calls.append(1)
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return dict(status="failed", reason="failed")

    entries, _ = _execute(monkeypatch, run, 5)
    assert len(calls) == 5
    assert peak == 4
    assert [entry["status"] for entry in entries] == ["failed"] * 5


def test_configurable_concurrency_fills_slots_in_fifo_order(monkeypatch):
    releases = [threading.Event() for _ in range(5)]
    starts = []
    observed = threading.Condition()
    result = {}

    def run(root, tree, item, description, **kwargs):
        with observed:
            starts.append(item["index"])
            observed.notify_all()
        releases[item["index"]].wait(timeout=5)
        return dict(status="passed", reason="通过")

    def worker():
        try:
            result["entries"], _ = _execute(monkeypatch, run, 5, concurrency=2)
        except BaseException as exc:
            result["error"] = exc

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        with observed:
            assert observed.wait_for(lambda: len(starts) >= 2, timeout=2)
            assert starts[:2] == [0, 1]
        releases[1].set()
        with observed:
            assert observed.wait_for(lambda: len(starts) >= 3, timeout=2)
            assert starts[:3] == [0, 1, 2]
    finally:
        for release in releases:
            release.set()
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert "error" not in result
    assert [entry["status"] for entry in result["entries"]] == ["passed"] * 5


def test_required_long_timeout_without_any_progress_does_not_repeat(monkeypatch):
    calls = []
    def run(root, tree, item, description, **kw):
        calls.append(item["timeout"])
        return dict(status="blocked", timed_out=True, reason="超时",
                    output="", completed_cases=0, elapsed_seconds=item["timeout"])
    monkeypatch.setattr(checks.conflict_cache, "fingerprint", lambda root: None)
    monkeypatch.setattr(check_runner, "run", run)
    item = {"argv": ["python", "-m", "pytest", "test.py::test_slow"], "kind": "test",
            "timeout": 600, "required_cases": 1}
    entry = {"file": "test.py", "timeout": 600}
    checks.execute(".", "tree", [(entry, item)], event=lambda *_: None,
                   on_process=None, cancelled=lambda: False, automatic=True)
    assert calls == [600] and entry["status"] == "blocked"
    assert "等待对照基线" in entry["reason"]


def test_real_timeout_saves_partial_output(monkeypatch):
    monkeypatch.setattr(check_runner, "_export", lambda *a: None)
    script = "import time; print('test.py::test_ok PASSED [ 50%]\\ntoken=hidden', flush=True); time.sleep(10)"
    item = {"kind": "test", "argv": ["python", "-c", script], "timeout": 2}
    samples = []
    result = check_runner.run(".", "tree", item, check_runner.describe(item),
                              progress=lambda n, out: samples.append(n))
    assert result["timed_out"] and result["status"] == "blocked"
    assert result["elapsed_seconds"] >= 2
    assert samples[-1] == result["completed_cases"] == 1
    assert result["passed_cases"] == ["test.py::test_ok"]
    assert "PASSED" in result["output"] and "hidden" not in result["output"]


def test_passes_are_reused_only_with_stable_inputs(tmp_path, monkeypatch):
    calls = []
    environment = ["v1"]
    monkeypatch.setattr(checks.conflict_cache, "fingerprint", lambda root: environment[0])

    def run(root, tree, item, description, **kwargs):
        calls.append(tree)
        return dict(status="passed", reason="通过", completed_cases=1, exit_code=0,
                    timed_out=False, no_tests=False, output="1 passed", elapsed_seconds=1)

    monkeypatch.setattr(check_runner, "run", run)

    def verify(tree="a" * 40, filename="test_core.py"):
        entry = {"file": filename, "timeout": 600}
        item = {"kind": "test", "timeout": 600, "argv": ["python", "-m", "pytest", filename]}
        checks.execute(str(tmp_path), tree, [(entry, item)], event=lambda *_: None,
                       on_process=None, cancelled=lambda: False, automatic=True)
        return entry

    assert not verify()["cached"]
    assert verify()["cached"]
    assert not verify(tree="b" * 40)["cached"]
    assert not verify(filename="test_other.py")["cached"]
    environment[0] = "v2"
    assert not verify()["cached"]
    assert len(calls) == 4
    versions = iter(["v2", "v3"])
    monkeypatch.setattr(checks.conflict_cache, "fingerprint", lambda root: next(versions))
    assert verify()["status"] == "blocked"


def test_automatic_queue_caches_only_passed_results(monkeypatch):
    cached = {}
    calls = []
    puts = []
    monkeypatch.setattr(checks.conflict_cache, "fingerprint", lambda root: "stable")
    monkeypatch.setattr(checks.conflict_cache, "key",
                        lambda root, tree, item, description, fingerprint: item["argv"][1])
    monkeypatch.setattr(checks.conflict_cache, "get", cached.get)

    def put(key, result):
        puts.append(key)
        cached[key] = result
        return True

    monkeypatch.setattr(checks.conflict_cache, "put", put)
    monkeypatch.setattr(check_runner, "describe", lambda item: {})

    def run(root, tree, item, description, **kwargs):
        name = item["argv"][1]
        calls.append(name)
        if name == "timeout":
            return dict(status="blocked", reason="timeout", output="partial",
                        timed_out=True, completed_cases=1, elapsed_seconds=1)
        return dict(status="passed" if name == "pass" else "failed", reason=name,
                    output="1 passed" if name == "pass" else "failed",
                    timed_out=False, completed_cases=1, elapsed_seconds=1)

    monkeypatch.setattr(check_runner, "run", run)

    def execute():
        jobs = [
            ({"file": f"test_{name}.py", "timeout": 1},
             {"kind": "test", "timeout": 1, "argv": ["python", name]})
            for name in ("pass", "failed", "timeout")
        ]
        checks.execute(".", "tree", jobs, event=lambda *_: None, on_process=None,
                       cancelled=lambda: False, automatic=True)
        return {entry["file"]: entry for entry, _ in jobs}

    first = execute()
    assert calls.count("pass") == 1
    assert calls.count("failed") == 1
    assert calls.count("timeout") == 2
    assert puts == ["pass"]
    assert {name: test["status"] for name, test in first.items()} == {
        "test_pass.py": "passed", "test_failed.py": "failed", "test_timeout.py": "blocked",
    }

    calls.clear()
    second = execute()
    assert calls.count("pass") == 0
    assert calls.count("failed") == 1
    assert calls.count("timeout") == 2
    assert second["test_pass.py"]["cached"] is True
    assert second["test_failed.py"]["cached"] is False
    assert second["test_timeout.py"]["cached"] is False


def test_auto_report_persists_manual_timeout_and_project_limit(tmp_path, monkeypatch):
    import conflict_test_triage as triage
    from types import SimpleNamespace

    name = "frontend/account.test.mjs"
    monkeypatch.setattr(triage, "_paths", lambda *args: set())
    monkeypatch.setattr(triage.git_tree, "_operation_blocker", lambda path: "")
    monkeypatch.setattr(triage.git_tree, "_is_ancestor", lambda *args: True)
    monkeypatch.setattr(triage.git_tree, "_run", lambda *args, **kw: SimpleNamespace(returncode=0))
    monkeypatch.setattr(triage.selection, "build_plan", lambda *args, **kw: {
        "changed": {name},
        "original": {checks.CONFIG},
        "candidate": {name},
        "required": {name},
        "selected": {name},
        "suites": {},
        "reasons": {name: "直接改动"},
        "files": [{
            "file": name,
            "kind": "node",
            "required": True,
            "selection_reason": "直接改动",
            "cases": [{
                "id": name, "name": "整文件", "selector": "",
                "whole_file": True, "required": True,
                "reason": "直接改动", "status": "pending",
            }],
        }],
        "required_cases": [name],
        "commands": [],
        "scope": "affected_modules",
        "summary": "直接改动",
        "limitations": [],
        "coverage": [],
        "preserved": [],
        "skip": False,
    })

    def git(path, *args):
        return {("rev-parse", "HEAD"): "head", ("write-tree",): "tree",
                ("show", "base:" + checks.CONFIG): '{"frontend":7}'}[args]

    calls = []

    def run(root, tree, item, description, **kw):
        calls.append(item["timeout"])
        return dict(status="blocked", timed_out=True, reason="超时",
                    completed_cases=5, output="progress", elapsed_seconds=item["timeout"])

    monkeypatch.setattr(triage, "_git", git)
    monkeypatch.setattr(checks.conflict_cache, "fingerprint", lambda root: None)
    monkeypatch.setattr(check_runner, "run", run)
    report = dict(base="base", head="head", conflicts=[])
    with pytest.raises(RuntimeError, match="未通过"):
        triage.verify({"worktree_path": str(tmp_path)}, report, select_optional=True, automatic=True,
                      event=lambda *_: None, on_process=None, cancelled=lambda: False)
    assert calls == [7, 14]
    assert report["status"] == "manual" and "人工确认" in report["summary"]
    entry, = report["tests"]
    assert entry["selection_reason"] == "直接改动"
    assert entry["timed_out"] and entry["output"] == "progress"
    assert entry["elapsed_seconds"] == 14 and entry["completed_cases"] == 5
