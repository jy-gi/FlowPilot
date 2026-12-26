from time import perf_counter

from test_main_agents import service, WORKBENCH


def test_list_and_timeline_share_session_revision(tmp_path):
    client, _ = service(tmp_path)
    url = WORKBENCH + "/main-agents"
    with client.app.state.connect() as conn:
        conn.execute("""INSERT INTO wb_main_agent
            (id,requirement_id,requirement_title,repo_root,branch,worktree_path,base_commit,
             context_json,created,updated) VALUES('a','r','test',?,'main',?,'base','{}','','')""",
            (str(tmp_path), str(tmp_path)))
    first = client.get(url + "/a/timeline").json()
    assert client.get(url).json()["items"][0]["state_revision"] == first["state_revision"]
    with client.app.state.connect() as conn:
        conn.execute("UPDATE wb_main_agent SET status='error', run_status='failed' WHERE id='a'")
    delta = client.get(url + "/a/timeline", params={"cursor": first["cursor"]}).json()
    assert delta["state_revision"] > first["state_revision"]
    assert delta["status"] == "error"
    assert client.get(url).json()["items"][0]["state_revision"] == delta["state_revision"]


def test_long_timeline(tmp_path):
    client, _ = service(tmp_path)
    url = WORKBENCH + "/main-agents/a0/timeline"
    with client.app.state.connect() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] >= 3000
        for n in range(20):
            conn.execute("""INSERT INTO wb_main_agent
                (id,requirement_id,requirement_title,repo_root,branch,worktree_path,base_commit,
                 context_json,created,updated) VALUES(?,?,'test',?,'main',?,'base','{}','','')""",
                (f"a{n}", str(n), str(tmp_path), str(tmp_path / str(n))))
        conn.executemany("""INSERT INTO wb_main_agent_message(id,agent_id,role,content,created)
            VALUES(?,'a0','assistant',?,'')""", ((str(i), "x"*3000) for i in range(566)))
    first = client.get(url)
    data = first.json()
    assert len(first.content) < 130000
    assert len(data["messages"]) == 40
    query = {"cursor": data["cursor"]}
    assert client.get(url, params=query).status_code == 204
    ids = [m["id"] for m in data["messages"]]
    while data["before"]:
        data = client.get(url, params={"before": data["before"]}).json()
        ids = [m["id"] for m in data["messages"]] + ids
    assert ids == list(map(str, range(566)))
    with client.app.state.connect() as conn:
        conn.execute("UPDATE wb_main_agent_message SET metadata='{}' WHERE id='565'")
        conn.execute("INSERT INTO wb_main_agent_event(id,agent_id,kind,created) VALUES('e','a0','test','')")
    change = client.get(url, params=query).json()
    assert "messages" not in change and "context_packet" not in change
    assert change["edits"][0]["id"] == "565"
    assert change["events"][0]["id"] == "e"
    assert client.get(url, params={"cursor": change["cursor"]}).status_code == 204
    assert client.get(url, params={"cursor": "bad"}).status_code == 422
    with client.app.state.connect() as conn:
        conn.executemany("""INSERT INTO wb_main_agent_message(id,agent_id,role,content,created)
            VALUES(?,'a0','user','next','')""", ((str(i),) for i in range(566, 620)))
    batch = client.get(url, params={"cursor": change["cursor"]}).json()
    assert batch["more"] and len(batch["messages"]) == 40
    tail = client.get(url, params={"cursor": batch["cursor"]}).json()
    assert len(tail["messages"]) == 14 and not tail.get("more")
    assert "context_packet" not in tail
    started = perf_counter()
    for _ in range(10):
        assert client.get(url, params={"cursor": tail["cursor"]}).status_code == 204
    print("Mean idle poll ms", round((perf_counter() - started) * 100, 2))
    print("First page bytes", len(first.content))
