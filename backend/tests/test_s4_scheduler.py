import sqlite3
import threading
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from fastapi.testclient import TestClient

import pytest
from main import create_app
import scheduler

def test_scheduler_config_and_migration(tmp_path: Path):
    db_path = tmp_path / "test.sqlite3"
    # Create legacy table wb_task to trigger backup logic in init_scheduler_tables
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE wb_task (id TEXT PRIMARY KEY);")
        conn.commit()

    workers = ThreadPoolExecutor(max_workers=2)
    sch = scheduler.WorkbenchScheduler(db_path, workers, lease="test_lease")

    # Verify backup was created
    backups = list(tmp_path.glob("test.pre-s4-*.sqlite3"))
    assert len(backups) == 1

    # Verify config
    cfg = sch.get_config()
    assert cfg["max_concurrency"] == 5
    with sqlite3.connect(db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(wb_queue)")}
    assert {"pid_created", "lock_key"} <= columns

    # Test set_config valid & invalid
    updated = sch.set_config(3)
    assert updated["max_concurrency"] == 3

    with pytest.raises(ValueError):
        sch.set_config(16)
    with pytest.raises(ValueError):
        sch.set_config(0)


def test_legacy_queue_adds_pid_marker_and_workspace_lock_key(tmp_path: Path):
    db_path = tmp_path / "legacy_queue.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE wb_queue (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                item_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL DEFAULT '',
                repository_id TEXT NOT NULL,
                exclusive_write INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                wait_reason TEXT NOT NULL DEFAULT '',
                lease TEXT NOT NULL DEFAULT '',
                pid INTEGER,
                cancel_reliable INTEGER NOT NULL DEFAULT 1,
                cancel_requested TEXT NOT NULL DEFAULT '',
                heartbeat TEXT NOT NULL DEFAULT '',
                created TEXT NOT NULL,
                started TEXT NOT NULL DEFAULT '',
                ended TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                request_id TEXT NOT NULL DEFAULT ''
            );
            """
        )
        conn.commit()
    workers = ThreadPoolExecutor(max_workers=1)
    scheduler.WorkbenchScheduler(db_path, workers, lease="legacy-test")
    with sqlite3.connect(db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(wb_queue)")}
    assert {"pid_created", "lock_key"} <= columns


def test_scheduler_queue_concurrency_and_exclusive_write(tmp_path: Path):
    db_path = tmp_path / "test_queue.sqlite3"
    workers = ThreadPoolExecutor(max_workers=4)
    sch = scheduler.WorkbenchScheduler(db_path, workers, lease="test_lease")
    sch.set_config(2)

    results = []

    def make_runner(name, sleep_time=0.2):
        def runner():
            time.sleep(sleep_time)
            results.append(name)
        return runner

    # Enqueue 3 tasks for max_concurrency=2
    r1 = sch.enqueue("analyze", "item1", "repoA", make_runner("task1"), exclusive_write=False, request_id="req1", summary="Task 1")
    r2 = sch.enqueue("analyze", "item2", "repoA", make_runner("task2"), exclusive_write=False, request_id="req2", summary="Task 2")
    r3 = sch.enqueue("analyze", "item3", "repoB", make_runner("task3"), exclusive_write=False, request_id="req3", summary="Task 3")

    assert r1["status"] in ("running", "queued")
    assert r2["status"] in ("running", "queued")

    # Wait for completion
    time.sleep(1.0)
    assert set(results) == {"task1", "task2", "task3"}


def test_workspace_lock_allows_parallel_reads_and_excludes_writers(tmp_path: Path):
    db_path = tmp_path / "workspace_lock.sqlite3"
    reader_started = [threading.Event(), threading.Event()]
    release_readers = threading.Event()
    writer_started = threading.Event()
    release_writer = threading.Event()
    other_writer_started = threading.Event()
    later_reader_started = threading.Event()

    def reader(index):
        def run():
            reader_started[index].set()
            assert release_readers.wait(3)
        return run

    def writer():
        writer_started.set()
        assert release_writer.wait(3)

    def other_writer():
        other_writer_started.set()

    def later_reader():
        later_reader_started.set()

    with ThreadPoolExecutor(max_workers=5) as workers:
        sch = scheduler.WorkbenchScheduler(db_path, workers, lease="workspace-test")
        sch.set_config(5)
        try:
            first = sch.enqueue(
                "main_agent_subtask", "read-1", "repo", reader(0),
                exclusive_write=False, lock_key="worktree:a",
            )
            second = sch.enqueue(
                "main_agent_subtask", "read-2", "repo", reader(1),
                exclusive_write=False, lock_key="worktree:a",
            )
            assert first["status"] == "running" and second["status"] == "running"
            assert all(event.wait(2) for event in reader_started)

            blocked_writer = sch.enqueue(
                "main_agent_subtask", "write-a", "repo", writer,
                exclusive_write=True, lock_key="worktree:a",
            )
            other_repo_writer = sch.enqueue(
                "main_agent_subtask", "write-b", "repo", other_writer,
                exclusive_write=True, lock_key="worktree:b",
            )
            later_reader = sch.enqueue(
                "main_agent_subtask", "read-later", "repo", later_reader,
                exclusive_write=False, lock_key="worktree:a",
            )
            assert other_writer_started.wait(2)
            assert other_repo_writer["status"] == "running"
            time.sleep(0.1)
            assert not writer_started.is_set()
            assert not later_reader_started.is_set()
            assert blocked_writer["status"] == "queued"
            assert later_reader["status"] == "queued"

            release_readers.set()
            assert writer_started.wait(2)
            assert not later_reader_started.is_set()
            release_writer.set()
            assert later_reader_started.wait(2)
        finally:
            release_readers.set()
            release_writer.set()


def test_submit_failure_releases_slot_and_write_lock_without_running_rejected_work(tmp_path, monkeypatch):
    path = tmp_path / "rejection.sqlite3"
    submitted, ran, events = [], [], []
    with ThreadPoolExecutor(max_workers=1) as workers:
        sch = scheduler.WorkbenchScheduler(path, workers, lease="test")
        sch.set_config(1)
        monkeypatch.setattr(sch, "_notify_terminal", lambda row=None, **event: events.append(row or event))
        def submit(fn):
            submitted.append(fn)
            if len(submitted) == 1:
                raise RuntimeError("worker unavailable")
        monkeypatch.setattr(workers, "submit", submit)
        with pytest.raises(RuntimeError, match="worker unavailable"):
            sch.enqueue("analyze", "first", "repo", lambda: ran.append(1), exclusive_write=True)
        row = sch.enqueue("analyze", "second", "repo", lambda: ran.append(2), exclusive_write=True)
        assert row["status"] == "running"
        assert events[0]["status"] == "failed" and events[0]["item_id"] == "first"
        with sqlite3.connect(path) as conn:
            failed = conn.execute("SELECT status,ended,error FROM wb_queue WHERE item_id='first'").fetchone()
            assert failed[0] == "failed" and failed[1] and failed[2]
        submitted[0]()
        submitted[1]()
        assert ran == [2] and not sch._active_workers


def test_idempotent_request_id(tmp_path: Path):
    db_path = tmp_path / "test_idempotent.sqlite3"
    workers = ThreadPoolExecutor(max_workers=2)
    sch = scheduler.WorkbenchScheduler(db_path, workers, lease="test_lease")

    r1 = sch.enqueue("analyze", "item1", "repoA", lambda: None, request_id="same_req", summary="S1")
    r2 = sch.enqueue("analyze", "item1", "repoA", lambda: None, request_id="same_req", summary="S1")

    assert r1["id"] == r2["id"]


def test_scheduler_config_is_returned_in_overview_and_updates(tmp_path: Path):
    db_path = tmp_path / "overview.sqlite3"
    app = create_app(db_path)
    client = TestClient(app, base_url="http://127.0.0.1")
    try:
        token = client.get("/api/workbench/session").json()["token"]
        headers = {"Origin": "http://127.0.0.1", "X-Workbench-Token": token}

        initial = client.get("/api/workbench/overview", headers=headers)
        assert initial.status_code == 200
        assert initial.json()["max_concurrency"] == 5
        assert initial.json()["scheduler"]["max_concurrency"] == 5

        updated = client.put(
            "/api/workbench/scheduler/config",
            json={"max_concurrency": 15},
            headers=headers,
        )
        assert updated.status_code == 200
        assert updated.json()["max_concurrency"] == 15

        overview = client.get("/api/workbench/overview", headers=headers)
        assert overview.status_code == 200
        assert overview.json()["max_concurrency"] == 15
        assert overview.json()["scheduler"]["max_concurrency"] == 15

        invalid = client.put(
            "/api/workbench/scheduler/config",
            json={"max_concurrency": 16},
            headers=headers,
        )
        assert invalid.status_code == 422
    finally:
        client.close()
        app.state.scheduler_workers.shutdown(wait=False)
        app.state.run_workers.shutdown(wait=False)


def test_scheduler_runs_fifteen_tasks_when_configured_to_fifteen(tmp_path: Path):
    db_path = tmp_path / "concurrency.sqlite3"
    app = create_app(db_path)
    scheduler_under_test = app.state.workbench_scheduler
    started = [threading.Event() for _ in range(15)]
    release = threading.Event()
    try:
        scheduler_under_test.set_config(15)
        for index in range(15):
            scheduler_under_test.enqueue(
                kind="test",
                item_id=f"item_{index}",
                repository_id=f"repo_{index}",
                runner=lambda i=index: (started[i].set(), release.wait(10)),
                summary=f"task {index}",
            )

        assert all(event.wait(5) for event in started)
    finally:
        release.set()
        app.state.scheduler_workers.shutdown(wait=True)
        app.state.run_workers.shutdown(wait=False)
