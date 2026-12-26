import io
import os
from pathlib import Path
import subprocess
import sys

import pytest

import check_runner


def test_tap_capture_keeps_only_executed_passed_nodes():
    capture = check_runner._TailCapture(io.BytesIO(
        b"TAP version 13\n"
        b"ok 1 - first case\n"
        b"ok 2 - reused case # SKIP\n"
        b"not ok 3 - unfinished case\n",
    ))
    capture.start()
    capture.finish()
    assert capture.node_passed_cases == ["first case"]
    assert capture.completed == 2


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False).stdout.decode().strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "user.name", "Test")
    git(root, "config", "commit.gpgsign", "false")
    (root / ".gitkeep").write_text("")
    return root


def commit(root):
    git(root, "add", "--all")
    git(root, "commit", "-qm", "fixture")
    return git(root, "rev-parse", "HEAD")


def python_item(source, kind="test", timeout=10):
    return {"id": "check-1", "name": "fixture", "requirement": "fixture",
            "kind": kind, "required": True,
            "argv": [sys.executable, "-c", source], "cwd": ".", "timeout": timeout}


def test_describe_and_test_passes_from_commit_copy(repo, tmp_path):
    (repo / "test_example.py").write_text("def test_ok():\n    assert True\n")
    revision = commit(repo)
    item = {"id": "pytest", "name": "tests", "requirement": "pass", "kind": "test",
            "argv": [sys.executable, "-m", "pytest", "-q"], "cwd": ".", "timeout": 20}
    desc = check_runner.describe(item)
    assert Path(desc["program"]).is_absolute()
    assert "网络" in desc["permissions"] and "不会自动安装" in desc["permissions"]
    result = check_runner.run(str(repo), revision, item, desc)
    assert result["status"] == "passed", result
    assert result["exit_code"] == 0 and "1 passed" in result["output"]
    assert result["cwd"] and not Path(result["cwd"]).exists()
    assert list(tmp_path.glob("flowpilot-check-*")) == []


def test_describe_never_launches_program(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("describe must not start any executable")
    monkeypatch.setattr(subprocess, "run", forbidden)
    result = check_runner.describe(python_item("pass", kind="build"))
    assert Path(result["program"]).is_absolute()
    assert len(result["environment"]) == 64


def test_build_uses_exact_commit_and_never_live_workspace(repo):
    (repo / "build.py").write_text("print('old')\n")
    revision = commit(repo)
    (repo / "build.py").write_text("raise SystemExit(9)\n")
    item = python_item("print(open('build.py').read().strip())", kind="build")
    result = check_runner.run(str(repo), revision, item, check_runner.describe(item))
    assert result["status"] == "passed"
    assert "print('old')" in result["output"]
    assert str(repo) not in result["cwd"]


def test_tests_need_real_recognized_pass_count(repo):
    revision = commit(repo)
    empty = python_item("print('no tests ran')")
    result = check_runner.run(str(repo), revision, empty, check_runner.describe(empty))
    assert result["status"] == "blocked"
    failed = python_item("print('1 failed'); raise SystemExit(1)")
    result = check_runner.run(str(repo), revision, failed, check_runner.describe(failed))
    assert result["status"] == "failed" and result["failures"] == []

    empty_pytest = {"id": "empty", "name": "empty", "requirement": "empty", "kind": "test",
                    "argv": [sys.executable, "-m", "pytest", "--collect-only", "-q"],
                    "cwd": ".", "timeout": 20}
    result = check_runner.run(str(repo), revision, empty_pytest,
                              check_runner.describe(empty_pytest))
    assert result["status"] == "blocked" and result["exit_code"] == 5


def test_missing_dependency_and_absent_program_are_blocked(repo):
    revision = commit(repo)
    item = python_item("import flowpilot_missing_test_dependency_775a")
    result = check_runner.run(str(repo), revision, item, check_runner.describe(item))
    assert result["status"] == "blocked" and "依赖" in result["reason"]
    item["argv"] = ["flowpilot_missing_program_775a"]
    result = check_runner.run(str(repo), revision, item, check_runner.describe(item))
    assert result["status"] == "blocked" and result["exit_code"] is None


def test_no_synthetic_pytest_count_and_secrets_are_filtered():
    assert check_runner._test_counts(["python", "-c", "print('pytest')"], "1 passed") is None
    assert "sensitive" not in check_runner._redact('{"token":"sensitive data"}')
    assert "sensitive" not in check_runner._redact("Authorization: Bearer sensitive")


def test_timeout_and_redaction(repo):
    revision = commit(repo)
    item = python_item("import time; print('api_key=supersecret', flush=True); time.sleep(5)", timeout=1)
    result = check_runner.run(str(repo), revision, item, check_runner.describe(item))
    assert result["status"] == "blocked" and "超时" in result["reason"]
    assert "supersecret" not in result["output"] and "[已隐藏]" in result["output"]


def test_rejects_symlinks_in_commit(repo):
    (repo / "target").write_text("content")
    # Build a real symlink entry without requiring Windows developer mode.
    blob = git(repo, "hash-object", "-w", "target")
    git(repo, "update-index", "--add", "--cacheinfo", "120000", blob, "link")
    git(repo, "commit", "-qm", "unsafe tree")
    revision = git(repo, "rev-parse", "HEAD")
    item = python_item("print('must not run')", kind="build")
    result = check_runner.run(str(repo), revision, item, check_runner.describe(item))
    assert result["status"] == "blocked"
    assert "链接" in result["reason"]


def test_description_change_blocks_and_manual_skips(repo):
    revision = commit(repo)
    item = python_item("print('ok')", kind="build")
    desc = check_runner.describe(item)
    desc["environment"] = "stale"
    assert check_runner.run(str(repo), revision, item, desc)["status"] == "blocked"
    manual = {"id": "manual", "kind": "manual", "argv": []}
    result = check_runner.run(str(repo), revision, manual, check_runner.describe(manual))
    assert result["status"] == "skipped" and result["exit_code"] is None


def test_node_tap_pass_count_and_empty_suite(repo):
    assert check_runner._test_counts(["node", "--test", "--test-reporter=tap"],
                                     "TAP version 13\n1..2\nok 1 - one\nok 2 - two\n") == 2
    assert check_runner._test_counts(["node", "--test", "--test-reporter=tap"],
                                     "TAP version 13\n1..0\n") == 0
    assert check_runner._test_counts(["node", "--test"], "✔ passes (1ms)\nℹ tests 1\nℹ pass 1\n") == 1
    assert check_runner._test_counts(["node", "--test"], "# tests 2\n# pass 2\n# fail 0\n") == 2


def test_node_24_native_reporter_integration(repo):
    node = __import__("shutil").which("node")
    if not node:
        pytest.skip("Node 未安装")
    (repo / "smoke.test.js").write_text("const test = require('node:test');\n"
                                      "const assert = require('node:assert/strict');\n"
                                      "test('works', () => assert.equal(2, 2));\n")
    revision = commit(repo)
    item = {"id": "node", "name": "node", "requirement": "node", "kind": "test",
            "argv": ["node", "--test"], "cwd": ".", "timeout": 15}
    result = check_runner.run(str(repo), revision, item, check_runner.describe(item))
    assert result["status"] == "passed", result
    assert "test-reporter" not in result["output"]
