import conflict_agent as ca
import sqlite_runtime


def _session(conn, session_id, *, batch_id, order, pr_number, repo_root, status="queued"):
    now = ca._now()
    conn.execute(
        """INSERT INTO wb_conflict_session(
               id,requirement_id,source_kind,batch_id,batch_order,repo_root,
               pr_number,status,created,updated
           ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (
            session_id, f"req-{session_id}", "github_pr", batch_id, order,
            repo_root, pr_number, status, now, now,
        ),
    )


def _batch(conn, batch_id, repo_root, current_session_id, status="processing"):
    now = ca._now()
    conn.execute(
        """INSERT INTO wb_conflict_batch(
               id,repo_root,current_session_id,status,created,updated
           ) VALUES(?,?,?,?,?,?)""",
        (batch_id, repo_root, current_session_id, status, now, now),
    )


def test_repo_turn_is_exclusive_across_batches_and_exposes_waiting_state(tmp_path):
    db_path = tmp_path / "conflict.sqlite3"
    repo = tmp_path / "repo"
    other_repo = tmp_path / "other"
    with sqlite_runtime.connect(db_path) as conn:
        ca._init(conn)
        _batch(conn, "batch-a", str(repo), "session-a")
        _batch(conn, "batch-b", str(repo), "session-b")
        _batch(conn, "batch-other", str(other_repo), "session-other")
        _session(
            conn, "session-a", batch_id="batch-a", order=1,
            pr_number=7, repo_root=str(repo),
        )
        _session(
            conn, "session-b", batch_id="batch-b", order=1,
            pr_number=8, repo_root=str(repo),
        )
        _session(
            conn, "session-other", batch_id="batch-other", order=1,
            pr_number=9, repo_root=str(other_repo),
        )
        conn.commit()

        assert ca._claim_repo_turn(conn, "session-a", str(repo))[0] is True
        claimed, owner = ca._claim_repo_turn(conn, "session-b", str(repo))
        assert claimed is False
        assert owner["id"] == "session-a"
        assert ca._claim_repo_turn(conn, "session-other", str(other_repo))[0] is True

        waiting = ca._session(conn, "session-b")
        assert waiting["waiting_reason"] == "等待 PR #7 合并"
        assert waiting["waiting_for"]["session_id"] == "session-a"
        assert waiting["queue_state"] == "waiting"
        assert waiting["lifecycle_state"] == "waiting"

        ca._release_repo_turn(conn, "session-a")
        conn.commit()
        assert ca._claim_repo_turn(conn, "session-b", str(repo))[0] is True


def test_later_session_in_same_batch_waits_for_current_pr(tmp_path):
    db_path = tmp_path / "conflict.sqlite3"
    repo = tmp_path / "repo"
    with sqlite_runtime.connect(db_path) as conn:
        ca._init(conn)
        _batch(conn, "batch-a", str(repo), "session-a")
        _session(
            conn, "session-a", batch_id="batch-a", order=1,
            pr_number=7, repo_root=str(repo), status="awaiting_acceptance",
        )
        _session(
            conn, "session-b", batch_id="batch-a", order=2,
            pr_number=8, repo_root=str(repo), status="ready",
        )
        conn.execute(
            "UPDATE wb_conflict_session SET turn_claimed=1 WHERE id='session-a'"
        )
        conn.commit()

        waiting = ca._session(conn, "session-b")
        assert waiting["waiting_reason"] == "等待 PR #7 合并"
        assert waiting["lifecycle_state"] == "waiting"
        assert waiting["batch_position"] == 2
        assert waiting["batch_total"] == 2


def test_abandoned_and_merged_states_override_stale_waiting_state():
    assert ca._lifecycle_state({
        "status": "queued",
        "waiting_reason": "等待 PR #7 合并",
        "batch_status": "terminated",
    }) == "abandoned"
    assert ca._lifecycle_state({
        "status": "merged_cleaned",
        "pr_state": "merged",
        "waiting_reason": "等待 PR #7 合并",
    }) == "merged"
