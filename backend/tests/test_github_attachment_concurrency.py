from __future__ import annotations

import sqlite3
import threading
from contextlib import closing, contextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import github_issue_attachments
import github_issues
import github_pr
import kanban
import requirement_attachments
from test_github_issue_attachments import (
    FakeGitHub,
    connected_db,
    github_raw,
    insert_github_card,
    png_bytes,
)


@pytest.fixture
def attachment_dir(tmp_path: Path, monkeypatch):
    directory = tmp_path / "requirement-attachments"
    monkeypatch.setattr(requirement_attachments, "_get_base_dir", lambda: directory)
    return directory


def file_connection(database: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(database, timeout=10)
    connection.row_factory = sqlite3.Row
    return connection


def initialize_file_database(database: Path) -> None:
    with closing(file_connection(database)) as connection:
        kanban.init(connection)
        github_pr.init(connection)
        connection.execute(
            "INSERT INTO github_connection(id,login,name,avatar_url,ciphertext,updated) "
            "VALUES(1,'octocat','','',?,'2026-12-17T00:00:00Z')",
            (b"token",),
        )
        connection.commit()


def remote_attachment_fixture(
    state: FakeGitHub,
    *,
    filename: str = "远端.png",
    remote_name: str = "fp-7-reqatt_remote-远端.png",
) -> str:
    state.release = {
        "id": 501,
        "tag_name": github_issue_attachments.RELEASE_TAG,
        "name": github_issue_attachments.RELEASE_NAME,
    }
    state.asset(remote_name, png_bytes(), "image/png")
    state.issue_body = github_issue_attachments.render_issue_body(
        "需求说明",
        [
            {
                "filename": filename,
                "kind": "image",
                "remote_kind": "release-asset",
                "remote_name": remote_name,
                "remote_url": github_issue_attachments._release_url(
                    "acme/demo",
                    remote_name,
                ),
            }
        ],
        repo="acme/demo",
    )
    return state.issue_body


class BlockingDownloadGitHub(FakeGitHub):
    def __init__(self):
        super().__init__()
        self.download_started = threading.Event()
        self.allow_download = threading.Event()
        self._blocked = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if (
            not self._blocked
            and request.method == "GET"
            and request.url.path.startswith("/repos/acme/demo/releases/assets/")
        ):
            self._blocked = True
            self.download_started.set()
            if not self.allow_download.wait(10):
                return httpx.Response(504, json={"message": "timeout"}, request=request)
        return super().handler(request)


class LostUploadResponseGitHub(FakeGitHub):
    def __init__(self):
        super().__init__()
        self.drop_upload_response = True

    def handler(self, request: httpx.Request) -> httpx.Response:
        if (
            self.drop_upload_response
            and request.method == "POST"
            and request.url.host == "uploads.github.com"
        ):
            self.drop_upload_response = False
            name = request.url.params["name"]
            self.asset(
                name,
                request.content,
                request.headers.get("content-type", "application/octet-stream"),
            )
            raise httpx.ReadTimeout(
                f"response lost for {request.url.path}",
                request=request,
            )
        return super().handler(request)


class FlakyDownloadGitHub(FakeGitHub):
    def __init__(self):
        super().__init__()
        self.fail_next_download = True
        self.download_attempts = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        if (
            request.method == "GET"
            and request.url.path.startswith("/repos/acme/demo/releases/assets/")
        ):
            self.download_attempts += 1
            if self.fail_next_download:
                self.fail_next_download = False
                return httpx.Response(
                    500,
                    json={"message": "temporary failure"},
                    request=request,
                )
        return super().handler(request)


def test_legacy_attachment_table_migrates_revision():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute(
        """CREATE TABLE requirement_attachment (
            id TEXT PRIMARY KEY,
            requirement_id TEXT NOT NULL,
            filename TEXT NOT NULL,
            safe_name TEXT NOT NULL,
            ext TEXT NOT NULL,
            mime_type TEXT NOT NULL,
            kind TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            storage_path TEXT NOT NULL,
            summary_json TEXT NOT NULL DEFAULT '{}',
            created TEXT NOT NULL
        )"""
    )
    connection.execute(
        """INSERT INTO requirement_attachment (
            id,requirement_id,filename,safe_name,ext,mime_type,kind,size_bytes,
            sha256,storage_path,summary_json,created
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            "legacy",
            "req-1",
            "legacy.txt",
            "legacy.txt",
            ".txt",
            "text/plain",
            "file",
            4,
            "digest",
            "",
            "{}",
            "2026-12-17T00:00:00Z",
        ),
    )

    requirement_attachments.init(connection)

    row = connection.execute(
        "SELECT revision FROM requirement_attachment WHERE id='legacy'"
    ).fetchone()
    assert row["revision"] == 1
    item = requirement_attachments.list_for_requirement(connection, "req-1")[0]
    assert item["revision"] == 1


def test_concurrent_upload_waits_for_auto_sync_and_keeps_both_attachments(
    tmp_path: Path,
    monkeypatch,
    attachment_dir,
):
    database = tmp_path / "concurrent.sqlite3"
    initialize_file_database(database)
    state = BlockingDownloadGitHub()
    remote_attachment_fixture(state)
    state.install(monkeypatch)
    with closing(file_connection(database)) as connection:
        card = insert_github_card(connection, body=state.issue_body)

    errors: list[BaseException] = []

    def run_auto_sync():
        try:
            with closing(file_connection(database)) as connection:
                github_issue_attachments.sync_issue_attachments(
                    connection,
                    "D:/repo",
                    card,
                )
                connection.commit()
        except BaseException as error:
            errors.append(error)

    sync_thread = threading.Thread(target=run_auto_sync)
    sync_thread.start()
    assert state.download_started.wait(10)

    upload_started = threading.Event()
    upload_finished = threading.Event()

    def run_upload():
        upload_started.set()
        try:
            with github_issue_attachments.requirement_attachment_lock(card["id"]):
                with closing(file_connection(database)) as connection:
                    requirement_attachments.save_many_records(
                        connection,
                        card["id"],
                        [("新图.png", png_bytes())],
                    )
                    github_issue_attachments.sync_issue_attachments(
                        connection,
                        "D:/repo",
                        card,
                        upload_pending=True,
                        known_refs=[],
                    )
                    connection.commit()
        except BaseException as error:
            errors.append(error)
        finally:
            upload_finished.set()

    upload_thread = threading.Thread(target=run_upload)
    upload_thread.start()
    assert upload_started.wait(10)
    assert not upload_finished.wait(0.2)

    state.allow_download.set()
    sync_thread.join(15)
    upload_thread.join(15)
    assert not sync_thread.is_alive()
    assert not upload_thread.is_alive()
    assert errors == []

    with closing(file_connection(database)) as connection:
        records = requirement_attachments.list_records_for_requirement(
            connection,
            card["id"],
        )
        assert len(records) == 2
        assert len({record["id"] for record in records}) == 2
        assert {record["sync_status"] for record in records} == {"synced"}
        assert {record["filename"] for record in records} == {"远端.png", "新图.png"}
    assert len(state.assets) == 2


def test_repeated_sync_is_noop_and_keeps_stable_id_revision(
    monkeypatch,
    attachment_dir,
):
    connection = connected_db()
    state = FakeGitHub()
    remote_attachment_fixture(state)
    state.install(monkeypatch)
    card = insert_github_card(connection, body=state.issue_body)

    first = github_issue_attachments.sync_issue_attachments(
        connection,
        "D:/repo",
        card,
    )
    record = requirement_attachments.list_records_for_requirement(
        connection,
        card["id"],
    )[0]
    calls_after_first = list(state.calls)

    second = github_issue_attachments.sync_issue_attachments(
        connection,
        "D:/repo",
        card,
        upload_pending=True,
    )
    repeated = requirement_attachments.list_records_for_requirement(
        connection,
        card["id"],
    )

    assert first["downloaded"] == 1
    assert second["downloaded"] == 0
    assert second["uploaded"] == 0
    assert state.calls == calls_after_first
    assert len(repeated) == 1
    assert repeated[0]["id"] == record["id"]
    assert repeated[0]["revision"] == record["revision"]


def test_upload_response_loss_retry_reuses_remote_asset_and_local_id(
    monkeypatch,
    attachment_dir,
):
    connection = connected_db()
    card = insert_github_card(connection)
    saved = requirement_attachments.save_many_records(
        connection,
        card["id"],
        [("界面.png", png_bytes())],
    )
    connection.commit()
    state = LostUploadResponseGitHub()
    state.install(monkeypatch)

    first = github_issue_attachments.sync_issue_attachments(
        connection,
        "D:/repo",
        card,
        upload_pending=True,
        known_refs=[],
    )
    failed = requirement_attachments.get_record(connection, card["id"], saved[0]["id"])
    assert first["failed"] == 1
    assert failed is not None
    assert failed["sync_status"] == "error"
    assert not failed["remote_url"]
    assert len(state.assets) == 1

    second = github_issue_attachments.sync_issue_attachments(
        connection,
        "D:/repo",
        card,
        upload_pending=True,
        known_refs=[],
    )
    records = requirement_attachments.list_records_for_requirement(
        connection,
        card["id"],
    )

    assert second["uploaded"] == 1
    assert second["failed"] == 0
    assert len(state.assets) == 1
    assert len(records) == 1
    assert records[0]["id"] == saved[0]["id"]
    assert records[0]["sync_status"] == "synced"


def test_sync_rebinds_existing_local_upload_to_remote_asset(
    monkeypatch,
    attachment_dir,
):
    connection = connected_db()
    card = insert_github_card(connection)
    saved = requirement_attachments.save_many_records(
        connection,
        card["id"],
        [("界面.png", png_bytes())],
    )
    connection.commit()
    state = FakeGitHub()
    state.release = {
        "id": 501,
        "tag_name": github_issue_attachments.RELEASE_TAG,
        "name": github_issue_attachments.RELEASE_NAME,
    }
    remote_name = github_issue_attachments._asset_name(
        7,
        saved[0]["id"],
        saved[0]["safe_name"],
    )
    state.asset(remote_name, png_bytes(), "image/png")
    state.issue_body = github_issue_attachments.render_issue_body(
        "需求说明",
        [
            {
                "filename": "界面.png",
                "kind": "image",
                "remote_kind": "release-asset",
                "remote_name": remote_name,
                "remote_url": github_issue_attachments._release_url(
                    "acme/demo",
                    remote_name,
                ),
            }
        ],
        repo="acme/demo",
    )
    state.install(monkeypatch)

    summary = github_issue_attachments.sync_issue_attachments(
        connection,
        "D:/repo",
        card,
        upload_pending=True,
        known_refs=[],
    )
    records = requirement_attachments.list_records_for_requirement(
        connection,
        card["id"],
    )

    assert summary["uploaded"] == 0
    assert summary["downloaded"] == 0
    assert len(state.assets) == 1
    assert len(records) == 1
    assert records[0]["id"] == saved[0]["id"]
    assert records[0]["remote_name"] == remote_name
    assert records[0]["sync_status"] == "synced"


def test_upload_sync_removes_confirmed_stale_before_rewriting_body(
    monkeypatch,
    attachment_dir,
):
    connection = connected_db()
    card = insert_github_card(connection)
    requirement_attachments.save_many_records(
        connection,
        card["id"],
        [("旧图.png", png_bytes())],
    )
    connection.commit()
    state = FakeGitHub()
    state.install(monkeypatch)
    github_issue_attachments.sync_issue_attachments(
        connection,
        "D:/repo",
        card,
        upload_pending=True,
        known_refs=[],
    )
    stale = requirement_attachments.list_records_for_requirement(
        connection,
        card["id"],
    )[0]
    requirement_attachments.save_many_records(
        connection,
        card["id"],
        [("新图.png", png_bytes())],
    )
    connection.commit()

    state.issue_body = "需求说明"
    state.assets.clear()
    state.contents.clear()
    summary = github_issue_attachments.sync_issue_attachments(
        connection,
        "D:/repo",
        card,
        upload_pending=True,
        known_refs=[],
    )
    records = requirement_attachments.list_records_for_requirement(
        connection,
        card["id"],
    )

    assert summary["removed"] == 1
    assert [record["id"] for record in records] != [stale["id"]]
    assert [record["filename"] for record in records] == ["新图.png"]
    assert records[0]["sync_status"] == "synced"
    assert stale["remote_url"] not in state.issue_body
    assert "新图.png" in state.issue_body


def test_download_failure_keeps_placeholder_then_retries_same_id(
    monkeypatch,
    attachment_dir,
):
    connection = connected_db()
    state = FlakyDownloadGitHub()
    remote_body = remote_attachment_fixture(state)
    state.install(monkeypatch)
    card = insert_github_card(connection, body=remote_body)

    first = github_issue_attachments.sync_issue_attachments(
        connection,
        "D:/repo",
        card,
    )
    failed = requirement_attachments.list_records_for_requirement(
        connection,
        card["id"],
    )
    assert first["failed"] == 1
    assert len(failed) == 1
    assert failed[0]["sync_status"] == "error"
    assert failed[0]["remote_name"] == "fp-7-reqatt_remote-远端.png"
    assert requirement_attachments.content_path(failed[0]) is None
    failed_revision = failed[0]["revision"]

    state.issue_body = "需求说明"
    github_issue_attachments.sync_issue_attachments(
        connection,
        "D:/repo",
        card,
    )
    preserved = requirement_attachments.list_records_for_requirement(
        connection,
        card["id"],
    )
    assert [record["id"] for record in preserved] == [failed[0]["id"]]
    assert preserved[0]["sync_status"] == "error"

    state.issue_body = remote_body
    retried = github_issue_attachments.sync_issue_attachments(
        connection,
        "D:/repo",
        card,
    )
    completed = requirement_attachments.list_records_for_requirement(
        connection,
        card["id"],
    )

    assert retried["downloaded"] == 1
    assert retried["failed"] == 0
    assert len(completed) == 1
    assert completed[0]["id"] == failed[0]["id"]
    assert completed[0]["revision"] > failed_revision
    assert completed[0]["sync_status"] == "synced"
    assert requirement_attachments.content_path(completed[0]) is not None


def test_stale_snapshot_does_not_remove_fresh_remote_attachment(
    monkeypatch,
    attachment_dir,
):
    connection = connected_db()
    state = FakeGitHub()
    remote_body = remote_attachment_fixture(state)
    state.install(monkeypatch)
    card = insert_github_card(connection, body=remote_body)
    github_issue_attachments.sync_issue_attachments(
        connection,
        "D:/repo",
        card,
    )
    record = requirement_attachments.list_records_for_requirement(
        connection,
        card["id"],
    )[0]

    stale_card = {**card, "attachment_refs": []}
    summary = github_issue_attachments.sync_issue_attachments(
        connection,
        "D:/repo",
        stale_card,
    )
    records = requirement_attachments.list_records_for_requirement(
        connection,
        card["id"],
    )

    assert summary["removed"] == 0
    assert [item["id"] for item in records] == [record["id"]]
    assert record["remote_url"] in state.issue_body


def test_attachment_api_revision_conflicts_and_idempotent_delete(
    tmp_path: Path,
    monkeypatch,
    attachment_dir,
):
    database = tmp_path / "api.sqlite3"
    initialize_file_database(database)
    repo = str(tmp_path / "repo")
    with closing(file_connection(database)) as connection:
        kanban.save_board_settings(
            connection,
            repo,
            source="github",
            github_remote="upstream",
        )
        card = github_issues.normalize_issue(
            github_raw(7, "需求说明"),
            "acme/demo",
        )
        kanban._insert_github_card(connection, card, repo)
        connection.commit()

    state = FakeGitHub()
    state.install(monkeypatch)

    @contextmanager
    def connect():
        with closing(file_connection(database)) as connection, connection:
            yield connection

    app = FastAPI()
    kanban.register(app, connect)
    with TestClient(app) as client:
        uploaded = client.post(
            f"/api/kanban/{card['id']}/attachments",
            files={"files": ("界面.png", png_bytes(), "image/png")},
        )
        assert uploaded.status_code == 201, uploaded.text
        item = uploaded.json()["attachment"]
        assert item["sync_status"] == "synced"
        current_revision = item["revision"]
        stale_revision = current_revision - 1

        current = client.get(
            item["url"],
            params={"revision": current_revision},
        )
        assert current.status_code == 200
        assert current.headers["x-attachment-revision"] == str(current_revision)

        query_conflict = client.get(
            item["url"],
            params={"revision": stale_revision},
        )
        assert query_conflict.status_code == 409
        assert query_conflict.json()["detail"]["code"] == "attachment_updated"

        header_conflict = client.get(
            item["url"],
            headers={"X-Attachment-Revision": str(stale_revision)},
        )
        assert header_conflict.status_code == 409
        assert header_conflict.json()["detail"]["code"] == "attachment_updated"

        stale_delete = client.delete(
            f"/api/kanban/{card['id']}/attachments/{item['id']}",
            headers={"X-Attachment-Revision": str(stale_revision)},
        )
        assert stale_delete.status_code == 409
        detail = stale_delete.json()["detail"]
        assert detail["code"] == "attachment_updated"
        assert detail["message"] == "附件已在其他位置更新，请刷新后再操作。"
        assert detail["attachment"]["id"] == item["id"]
        assert detail["attachment"]["revision"] == current_revision
        assert len(state.assets) == 1

        deleted = client.delete(
            f"/api/kanban/{card['id']}/attachments/{item['id']}",
            params={"revision": current_revision},
        )
        assert deleted.status_code == 200
        assert deleted.json() == {"deleted": True, "id": item["id"]}
        assert len(state.assets) == 0

        repeated_delete = client.delete(
            f"/api/kanban/{card['id']}/attachments/{item['id']}",
            params={"revision": stale_revision},
        )
        assert repeated_delete.status_code == 200
        assert repeated_delete.json() == {
            "deleted": True,
            "id": item["id"],
            "already_deleted": True,
        }

        missing = client.get(item["url"])
        assert missing.status_code == 404
        assert missing.json()["detail"]["code"] == "attachment_not_found"


def test_concurrent_upload_requests_create_one_local_and_remote_record_each(
    tmp_path: Path,
    monkeypatch,
    attachment_dir,
):
    database = tmp_path / "concurrent-upload.sqlite3"
    initialize_file_database(database)
    repo = str(tmp_path / "repo")
    state = FakeGitHub()
    state.install(monkeypatch)
    with closing(file_connection(database)) as connection:
        kanban.save_board_settings(
            connection,
            repo,
            source="github",
            github_remote="upstream",
        )
        card = github_issues.normalize_issue(
            github_raw(7, "需求说明"),
            "acme/demo",
        )
        kanban._insert_github_card(connection, card, repo)
        connection.commit()

    @contextmanager
    def connect():
        with closing(file_connection(database)) as connection, connection:
            yield connection

    app = FastAPI()
    kanban.register(app, connect)
    barrier = threading.Barrier(2)
    results: list[tuple[int, dict]] = []
    errors: list[BaseException] = []

    with TestClient(app) as client:
        def upload(filename: str):
            try:
                barrier.wait(10)
                response = client.post(
                    f"/api/kanban/{card['id']}/attachments",
                    files=[("files", (filename, png_bytes(), "image/png"))],
                )
                results.append((response.status_code, response.json()))
            except BaseException as error:
                errors.append(error)

        threads = [
            threading.Thread(target=upload, args=("并发一.png",)),
            threading.Thread(target=upload, args=("并发二.png",)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        assert all(not thread.is_alive() for thread in threads)
        assert errors == []
        assert [status for status, _ in results] == [201, 201]

        listed = client.get(f"/api/kanban/{card['id']}/attachments")
        assert listed.status_code == 200
        items = listed.json()["attachments"]
        assert len(items) == 2
        assert len({item["id"] for item in items}) == 2
        assert {item["filename"] for item in items} == {"并发一.png", "并发二.png"}
        assert all(item["sync_status"] == "synced" for item in items)
        assert len(state.assets) == 2
        assert "并发一.png" in state.issue_body
        assert "并发二.png" in state.issue_body


def test_upload_then_immediate_delete_with_stale_sync_converges(
    tmp_path: Path,
    monkeypatch,
    attachment_dir,
):
    database = tmp_path / "upload-delete.sqlite3"
    initialize_file_database(database)
    repo = str(tmp_path / "repo")
    state = FakeGitHub()
    state.install(monkeypatch)
    with closing(file_connection(database)) as connection:
        kanban.save_board_settings(
            connection,
            repo,
            source="github",
            github_remote="upstream",
        )
        card = github_issues.normalize_issue(
            github_raw(7, "需求说明"),
            "acme/demo",
        )
        kanban._insert_github_card(connection, card, repo)
        connection.commit()

    @contextmanager
    def connect():
        with closing(file_connection(database)) as connection, connection:
            yield connection

    app = FastAPI()
    kanban.register(app, connect)
    stale_card = {**card, "attachment_refs": []}
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []
    delete_statuses: list[int] = []

    with TestClient(app) as client:
        uploaded = client.post(
            f"/api/kanban/{card['id']}/attachments",
            files=[("files", ("立即删除.png", png_bytes(), "image/png"))],
        )
        assert uploaded.status_code == 201, uploaded.text
        item = uploaded.json()["attachment"]

        def run_sync():
            try:
                barrier.wait(10)
                with closing(file_connection(database)) as connection:
                    github_issue_attachments.sync_issue_attachments(
                        connection,
                        "D:/repo",
                        stale_card,
                    )
                    connection.commit()
            except BaseException as error:
                errors.append(error)

        def run_delete():
            try:
                barrier.wait(10)
                response = client.delete(
                    f"/api/kanban/{card['id']}/attachments/{item['id']}",
                    headers={"X-Attachment-Revision": str(item["revision"])},
                )
                delete_statuses.append(response.status_code)
                if response.status_code != 200:
                    errors.append(AssertionError(response.text))
            except BaseException as error:
                errors.append(error)

        threads = [
            threading.Thread(target=run_sync),
            threading.Thread(target=run_delete),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        assert all(not thread.is_alive() for thread in threads)
        assert errors == []
        assert delete_statuses == [200]

        listed = client.get(f"/api/kanban/{card['id']}/attachments")
        assert listed.status_code == 200
        assert listed.json()["attachments"] == []
        assert state.assets == {}
        assert "立即删除.png" not in state.issue_body
