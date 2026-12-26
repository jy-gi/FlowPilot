"""Snapshot-consistent session pages and incremental polling."""
import json

from fastapi import HTTPException, Response

import main_agent_outputs


SESSION_WITH_REVISION = """
    SELECT a.*, COALESCE((SELECT state FROM ma_revision WHERE agent_id=a.id), 0) AS state_revision
    FROM wb_main_agent a
"""


def init_tables(conn):
    conn.executescript("""
        CREATE INDEX IF NOT EXISTS ma_message_cursor ON wb_main_agent_message(agent_id);
        CREATE INDEX IF NOT EXISTS ma_event_cursor ON wb_main_agent_event(agent_id);
        CREATE TABLE IF NOT EXISTS ma_revision(
            agent_id TEXT PRIMARY KEY, state INTEGER DEFAULT 0, tasks INTEGER DEFAULT 0,
            context INTEGER DEFAULT 0);
        CREATE TRIGGER IF NOT EXISTS ma_context AFTER UPDATE OF context_json ON wb_main_agent
        WHEN OLD.context_json <> NEW.context_json BEGIN
            INSERT INTO ma_revision(agent_id,context) VALUES(NEW.id,1)
            ON CONFLICT(agent_id) DO UPDATE SET context=context+1;
        END;
        CREATE TABLE IF NOT EXISTS ma_edit(
            agent_id TEXT, message_id TEXT, revision INTEGER,
            PRIMARY KEY(agent_id,message_id));
        CREATE INDEX IF NOT EXISTS ma_edit_cursor ON ma_edit(agent_id,revision);
        CREATE TRIGGER IF NOT EXISTS ma_cleanup AFTER DELETE ON wb_main_agent BEGIN
            DELETE FROM ma_revision WHERE agent_id=OLD.id;
            DELETE FROM ma_edit WHERE agent_id=OLD.id;
        END;
    """)
    # Inserts use the existing rowid indexes. Track in-place message edits separately.
    for suffix, field, actions in [
        ("", "state", ["UPDATE"]),
        ("_task", "tasks", ["INSERT", "UPDATE", "DELETE"]),
        ("_followup", "state", ["INSERT", "UPDATE", "DELETE"]),
        ("_message", "state", ["UPDATE"]),
    ]:
        for action in actions:
            key = ("OLD" if action == "DELETE" else "NEW") + (".agent_id" if suffix else ".id")
            edit = """
                INSERT OR REPLACE INTO ma_edit
                SELECT NEW.agent_id,NEW.id,state FROM ma_revision WHERE agent_id=NEW.agent_id;
            """ if suffix == "_message" else ""
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS ma_change{suffix}_{action}
                AFTER {action} ON wb_main_agent{suffix} BEGIN
                    INSERT INTO ma_revision(agent_id,{field}) VALUES({key},1)
                    ON CONFLICT(agent_id) DO UPDATE SET {field}={field}+1;
                    {edit}
                END
            """)


def _page(conn, agent_id, kind, lower, upper, limit):
    ascending = lower is not None
    direction = "ASC" if ascending else "DESC"
    rows = conn.execute(f"""
        SELECT rowid,* FROM wb_main_agent_{kind}
        WHERE agent_id=? AND rowid>? AND rowid<? ORDER BY rowid {direction} LIMIT ?
    """, (agent_id, lower or 0, upper or 2**63-1, limit+1)).fetchall()
    page = rows[:limit]
    if not ascending:
        page.reverse()
    return page, len(rows) > limit


def _decode(row):
    item = dict(row)
    key = "metadata" if "metadata" in item else "data"
    try:
        item[key] = json.loads(item[key])
    except (ValueError, TypeError):
        item[key] = {}
    return main_agent_outputs.summarize(item)


def read(conn, agent_id, cursor="", before=0, before_event=0, limit=40):
    import main_agents as agents

    def hydrate(payload):
        if not payload:
            return payload
        messages = list(payload.get("messages") or [])
        edits = list(payload.get("edits") or [])
        if edits:
            messages.extend(edits)
        agents._hydrate_image_items(
            conn,
            agent_id,
            messages=messages,
            events=payload.get("events") or [],
        )
        return payload

    limit = max(1, min(100, limit))
    history = bool(before or before_event)
    try:
        *numbers, requirement = cursor.split(".", 5) if cursor else ("0",)*6
        mid, eid, state, tasks, context_version = map(int, numbers)
        values = (mid, eid, state, tasks, context_version, before, before_event)
        if min(values) < 0 or max(values) >= 2**63 or (history and cursor):
            raise ValueError
    except ValueError:
        raise HTTPException(422, "会话游标无效") from None

    conn.execute("BEGIN")
    version = conn.execute("""
        SELECT coalesce(v.state,0),coalesce(v.tasks,0),coalesce(v.context,0),coalesce(r.status,'')
        FROM wb_main_agent a LEFT JOIN ma_revision v ON v.agent_id=a.id
        LEFT JOIN requirement r ON r.id=a.requirement_id WHERE a.id=?
    """, (agent_id,)).fetchone()
    if not version:
        raise HTTPException(404, "主 Agent 会话不存在")
    revision, task_revision, context_revision, status = version
    result = {}
    for kind, last, upper in (("message", mid, before), ("event", eid, before_event)):
        if history and not upper:
            continue
        rows, more = _page(conn, agent_id, kind, last if cursor and not history else None, upper, limit)
        if history or not cursor:
            result["before" if kind == "message" else "before_event"] = rows[0]["rowid"] if more else 0
        elif more:
            result["more"] = True
        if rows:
            result[kind+"s"] = [_decode(row) for row in rows]
            if kind == "message":
                mid = rows[-1]["rowid"]
            else:
                eid = rows[-1]["rowid"]
    if history:
        return hydrate(result)
    token = f"{mid}.{eid}.{revision}.{task_revision}.{context_revision}.{status}"
    if token == cursor:
        return Response(status_code=204)
    if not cursor or state != revision or requirement != status:
        row = conn.execute("SELECT * FROM wb_main_agent WHERE id=?", (agent_id,)).fetchone()
        agent = agents._public_agent(row)
        agent["state_revision"] = revision
        context = agent.pop("context_packet")
        if not cursor or context_version != context_revision:
            result["context_packet"] = {k: context[k] for k in ("requirement", "workspace") if k in context}
        agent["requirement_status"] = status
        agent["can_cleanup"] = status == "done" and agent["workspace_exists"]
        agent["pending_messages"] = agents.followups.pending_messages(conn, agent_id)
        result.update(agent)
        if cursor:
            edits = conn.execute("""
                SELECT m.rowid,m.* FROM ma_edit e JOIN wb_main_agent_message m ON m.id=e.message_id
                WHERE e.agent_id=? AND e.revision>? AND m.agent_id=?
            """, (agent_id, state, agent_id))
            result["edits"] = [_decode(row) for row in edits]
    if not cursor or tasks != task_revision:
        result["tasks"] = agents._agent_tasks(conn, agent_id, limit=20, result_chars=500)
        result["task_states"] = agents._task_states(conn, agent_id)
        if "status" not in result:
            result.update(dict(conn.execute(
                "SELECT status,run_status,harness_type FROM wb_main_agent WHERE id=?", (agent_id,)
            ).fetchone()))
    if "status" in result:
        agents._live_phase(conn, result)
    result["cursor"] = token
    return hydrate(result)
