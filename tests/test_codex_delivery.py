from concurrent.futures import ThreadPoolExecutor

import pytest

pytest.importorskip("mcp")
from aqua.codex_delivery import AdmissionJournal, CodexAdmission, native_receipt
from aqua.delivery_clients import DeliveryError


def test_shared_journal_fences_overlapping_workers_and_survives_restart(tmp_path):
    path = tmp_path / "shared.db"
    AdmissionJournal(path)
    def reserve(_):
        return AdmissionJournal(path).reserve("inbox-a", "q-a", "local/profile/thread-a", "answer-a")
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(reserve, range(16)))
    assert sum(winner for winner, _ in results) == 1
    assert all(state == "uncertain" for _, state in results)
    # Stopping after reservation and before dispatch cannot turn a later lease into a new send.
    assert reserve(None) == (False, "uncertain")
    AdmissionJournal(path).confirm("inbox-a", "q-a", {"turn": "t", "item": "i"})
    # Lost server acknowledgement does not repeat a confirmed native admission.
    assert reserve(None) == (False, "admitted")


def test_journal_rejects_changed_destination_or_payload(tmp_path):
    journal = AdmissionJournal(tmp_path / "shared.db")
    journal.reserve("inbox-a", "q-a", "thread-a", "answer-a")
    for target, payload in [("thread-b", "answer-a"), ("thread-a", "changed")]:
        with pytest.raises(DeliveryError, match="changed"):
            journal.reserve("inbox-a", "q-a", target, payload)
    assert journal.reserve("inbox-b", "q-a", "thread-a", "answer-a")[0]


def test_confirmed_journal_acknowledges_without_native_prerequisites(tmp_path):
    journal = AdmissionJournal(tmp_path / "shared.db")
    adapter = CodexAdmission(tmp_path / "missing-node", tmp_path / "missing-bridge", journal, "profile-a", {})
    q = {"id": "q-a", "session_id": "thread-a", "status": "answered"}
    route = {"client": "codex-app", "inbox_id": "inbox-a", "session_id": "thread-a", "notification": "answer-a"}
    journal.reserve("inbox-a", "q-a", adapter.destination("thread-a"), "answer-a")
    journal.confirm("inbox-a", "q-a", {"source": "native-send-response"})
    adapter(q, route)
    with pytest.raises(DeliveryError, match="changed"):
        adapter(q, {**route, "notification": "changed"})


def test_missing_native_prerequisite_does_not_reserve_send(tmp_path):
    journal = AdmissionJournal(tmp_path / "shared.db")
    adapter = CodexAdmission(tmp_path / "missing-node", tmp_path / "missing-bridge", journal, "profile-a", {})
    q = {"id": "q-a", "session_id": "thread-a", "status": "answered"}
    route = {"client": "codex-app", "inbox_id": "inbox-a", "session_id": "thread-a", "notification": "answer-a"}
    with pytest.raises(DeliveryError, match="before dispatch"):
        adapter(q, route)
    assert journal.lookup("inbox-a", "q-a", adapter.destination("thread-a"), "answer-a") is None


def page(payload="answer <data> & exact text", target="thread-a"):
    return {"schemaVersion": 1, "thread": {"id": target, "kind": "codex", "hostId": "local"},
            "turns": [{"id": "turn-a", "items": [{"type": "functionCallOutput", "id": "item-a",
                "name": "send_message_to_thread", "namespace": "codex_app", "output": {
                    "truncated": False, "text": f"<codex_delegation>\n  <source_thread_id>{target}</source_thread_id>\n"
                    f"  <input>{payload}</input>\n</codex_delegation>"}}]}]}


def test_receipt_requires_exact_native_input_shape():
    payload = "answer <data> & exact text"
    assert native_receipt(page(), "thread-a", payload) == {
        "matcher": 1, "turn": "turn-a", "item": "item-a", "thread": "thread-a"}
    for field, value in [("type", "agentMessage"), ("name", "read_thread"), ("namespace", "other")]:
        data = page()
        data["turns"][0]["items"][0][field] = value
        assert native_receipt(data, "thread-a", payload) is None
    for field, value in [("truncated", True), ("text", "quotation " + payload)]:
        data = page()
        data["turns"][0]["items"][0]["output"][field] = value
        assert native_receipt(data, "thread-a", payload) is None
    assert native_receipt(page("other answer"), "thread-a", payload) is None
    data = page()
    data["turns"][0]["items"][0]["output"]["text"] = data["turns"][0]["items"][0]["output"]["text"].replace(
        "<source_thread_id>thread-a", "<source_thread_id>thread-b")
    assert native_receipt(data, "thread-a", payload) is None
    for key, value in [("id", "thread-b"), ("hostId", "remote"), ("kind", "chatgpt")]:
        data = page()
        data["thread"][key] = value
        with pytest.raises(DeliveryError, match="destination"):
            native_receipt(data, "thread-a", payload)


def test_discover_codex_bridge_and_thread_info(tmp_path):
    import os
    import sqlite3
    from aqua.codex_delivery import codex_thread_info, discover_codex_bridge

    # Profile path with `?` and `#` verifies RFC 8089 SQLite read-only URI escaping.
    profile = tmp_path / "codex?home#1"
    profile.mkdir()
    assert discover_codex_bridge(profile) is None
    assert codex_thread_info(profile, "tid-1") == {}

    root = profile / "plugins" / "cache" / "openai-bundled" / "codex-app-tools"
    # Numeric version sorting must rank 26.1209.41427 above 26.9.1 even with identical mtime.
    old_srv = root / "26.9.1" / "server.mjs"
    old_srv.parent.mkdir(parents=True)
    old_srv.write_text("old", encoding="utf-8")
    new_srv = root / "26.1209.41427" / "server.mjs"
    new_srv.parent.mkdir(parents=True)
    new_srv.write_text("new", encoding="utf-8")
    os.utime(old_srv, (1700000000, 1700000000))
    os.utime(new_srv, (1700000000, 1700000000))

    # Symlinked server.mjs AND symlinked version directory pointing outside profile must be ignored.
    sym_dir = root / "99.9999.9"
    sym_dir.mkdir()
    (sym_dir / "server.mjs").symlink_to(old_srv)
    outside = tmp_path / "outside-plugin"
    outside.mkdir()
    (outside / "server.mjs").write_text("evil", encoding="utf-8")
    (root / "99.9999.10").symlink_to(outside)

    assert discover_codex_bridge(profile) == new_srv.resolve()

    db = profile / "state_5.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT, cwd TEXT, rollout_path TEXT)")
    con.execute("INSERT INTO threads VALUES (?, ?, ?, ?)",
                ("tid-1", "My   Codex\nThread " + ("z" * 220), "/tmp/work/demo", ""))
    con.commit()
    con.close()

    info = codex_thread_info(profile, "tid-1")
    assert info["project"] == "/tmp/work/demo"
    assert "\n" not in info["session_name"] and len(info["session_name"]) == 200
    assert info["session_name"].startswith("My Codex Thread ")
    assert codex_thread_info(profile, "missing-tid") == {}


def test_codex_cli_admission_queues_reconciles_and_fences(tmp_path, monkeypatch):
    import json
    import os
    import sqlite3
    import subprocess
    from aqua.codex_delivery import CodexCliAdmission

    profile = tmp_path / "codex-home"
    profile.mkdir()
    codex_bin = tmp_path / "codex"
    codex_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    if os.name != "nt":
        codex_bin.chmod(0o755)
    journal = AdmissionJournal(tmp_path / "cli-journal.db")
    adapter = CodexCliAdmission(codex_bin, journal, str(profile), {})

    q = {"id": "abcdef012345", "session_id": "019a0000-1111-2222-3333-444444444444", "status": "answered"}
    route = {"client": "codex-cli", "inbox_id": "inbox-1", "session_id": q["session_id"],
             "notification": "Answer: Aqua notification [aqua:abcdef012345]\nAnswered. Read it with check_answer."}

    calls = []

    def ok_run(args, **kwargs):
        assert kwargs["stdin"] is subprocess.DEVNULL
        calls.append((args, kwargs["env"]["CODEX_HOME"]))
        return subprocess.CompletedProcess(args, 0, b"queued", b"")

    monkeypatch.setattr(subprocess, "run", ok_run)
    adapter(q, route)
    adapter(q, route)  # idempotent after journal confirmation
    assert len(calls) == 1
    assert calls[0][0] == [
        str(codex_bin), "queue", f"--thread={q['session_id']}", f"--message={route['notification']}", "--resume"
    ]
    assert calls[0][1] == str(profile)

    # Flag-like thread ID must be rejected without calling subprocess.
    with pytest.raises(DeliveryError, match="binding mismatch"):
        adapter({**q, "session_id": "--evil"}, {**route, "session_id": "--evil"})

    # TimeoutExpired must raise content-free DeliveryError without leaking output.
    q_to = {**q, "id": "000011112222"}
    route_to = {**route, "notification": "Answer: Aqua notification [aqua:000011112222]\nAnswered. Read it with check_answer."}

    def timeout_run(args, **kwargs):
        raise subprocess.TimeoutExpired(args, 30, output=b"sensitive-timeout-data")

    monkeypatch.setattr(subprocess, "run", timeout_run)
    with pytest.raises(DeliveryError, match="unavailable") as err_to:
        adapter(q_to, route_to)
    assert "sensitive" not in str(err_to.value)

    # Failed send leaves uncertain reservation and never blindly resends.
    q2 = {**q, "id": "fedcba987654"}
    route2 = {**route, "notification": "Answer: Aqua notification [aqua:fedcba987654]\nAnswered. Read it with check_answer."}
    run_count = [0]

    def fail_run(args, **kwargs):
        run_count[0] += 1
        return subprocess.CompletedProcess(args, 1, b"", b"secret stderr text")

    monkeypatch.setattr(subprocess, "run", fail_run)
    with pytest.raises(DeliveryError, match="unconfirmed") as err:
        adapter(q2, route2)
    assert "secret" not in str(err.value)
    assert run_count[0] == 1

    # Assistant quotation or symlinked rollout outside profile must NOT reconcile as a user receipt!
    outside_rollout = tmp_path / "outside-rollout.jsonl"
    outside_rollout.write_text(json.dumps({
        "type": "response_item",
        "payload": {"type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": route2["notification"]}]},
    }) + "\n", encoding="utf-8")
    rollout_dir = profile / "sessions"
    rollout_dir.mkdir(parents=True)
    sym_rollout = rollout_dir / "sym.jsonl"
    sym_rollout.symlink_to(outside_rollout)
    con = sqlite3.connect(profile / "state_5.sqlite")
    con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT, cwd TEXT, rollout_path TEXT)")
    con.execute("INSERT INTO threads VALUES (?, ?, ?, ?)", (q2["session_id"], "T", "/tmp", str(sym_rollout)))
    con.commit()

    with pytest.raises(DeliveryError, match="no matching rollout receipt"):
        adapter(q2, route2)

    rollout = rollout_dir / "rollout.jsonl"
    rollout.write_text(json.dumps({
        "type": "response_item",
        "payload": {"type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": route2["notification"]}]},
    }) + "\n", encoding="utf-8")
    con.execute("UPDATE threads SET rollout_path = ? WHERE id = ?", ("sessions/rollout.jsonl", q2["session_id"]))
    con.commit()

    with pytest.raises(DeliveryError, match="no matching rollout receipt"):
        adapter(q2, route2)
    assert run_count[0] == 1  # did NOT blindly resend

    # Appending an inbound user message with exact payload equality reconciles and confirms without resending.
    with rollout.open("a", encoding="utf-8") as f:
        f.write(json.dumps({
            "type": "response_item",
            "payload": {"type": "message", "role": "user",
                        "content": [{"type": "input_text", "text": route2["notification"]}]},
        }) + "\n")
    con.close()

    adapter(q2, route2)
    assert run_count[0] == 1
    assert journal.lookup("inbox-1", q2["id"], adapter.destination(q2["session_id"]), route2["notification"]) == "admitted"


def test_unified_codex_lifespan_auto_routes_gateway_desktop_and_cli(tmp_path, monkeypatch):
    import asyncio
    import json
    import os
    import socket
    import sqlite3
    import tempfile
    from pathlib import Path
    from types import SimpleNamespace
    import httpx
    from aqua import gateway_relay as gr
    from aqua import mcp_server as m

    profile = tmp_path / "codex-home"
    profile.mkdir()
    bridge = profile / "plugins" / "cache" / "openai-bundled" / "codex-app-tools" / "26.1209.41427" / "server.mjs"
    bridge.parent.mkdir(parents=True)
    bridge.write_text("", encoding="utf-8")
    node = tmp_path / "node"
    node.write_text("", encoding="utf-8")
    codex_bin = tmp_path / "codex"
    codex_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    if os.name != "nt":
        codex_bin.chmod(0o755)
    con = sqlite3.connect(profile / "state_5.sqlite")
    con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT, cwd TEXT, rollout_path TEXT)")
    con.execute("INSERT INTO threads VALUES (?, ?, ?, ?)", ("tid-cli", "SQLite Thread Title", "/tmp/proj", ""))
    con.commit()
    con.close()

    monkeypatch.setenv("CODEX_HOME", str(profile))
    monkeypatch.setenv("AQUA_NATIVE_CLIENT", "codex")
    monkeypatch.setenv("AQUA_CONSUMER_ID", "inst-codex-all")
    monkeypatch.setenv("AQUA_URL", "http://127.0.0.1:18451")
    monkeypatch.setenv("AQUA_CODEX_CLI_PATH", str(codex_bin))
    monkeypatch.setenv("AQUA_DELIVERY_JOURNAL", str(tmp_path / "journal.db"))
    monkeypatch.delenv("AQUA_CODEX_PROFILE", raising=False)
    monkeypatch.delenv("AQUA_CODEX_BRIDGE_PATH", raising=False)
    monkeypatch.delenv("AQUA_CODEX_CLI_JOURNAL", raising=False)
    monkeypatch.delenv("IO_GATEWAY_NOTIFY_SOCKET", raising=False)
    monkeypatch.delenv("IO_GATEWAY_SESSION_TITLE", raising=False)
    monkeypatch.delenv("AQUA_SESSION_NAME", raising=False)
    monkeypatch.delenv("CODEX_APP_TOOLS_PIPE_PATH", raising=False)

    async def probe():
        async with m.lifespan(None) as state:
            return state

    # 1. Standalone Codex CLI (no IO_GATEWAY_NOTIFY_SOCKET, no CODEX_APP_TOOLS_PIPE_PATH)
    s_cli = asyncio.run(probe())
    assert s_cli["ready"] is True and s_cli["client"] == "codex-cli" and "gateway_relay" not in s_cli
    assert m._origin({"openai/threadId": "tid-cli"}, "codex-cli") == "tid-cli"
    assert m._origin({"openai/threadId": "--evil"}, "codex-cli") is None

    # Verify AQUA_SESSION_NAME > codex_thread_info precedence in ask_user.
    posted = []

    def fake_api(request: httpx.Request):
        if request.method == "POST" and request.url.path == "/api/questions":
            body = json.loads(request.content.decode("utf-8"))
            posted.append(body)
            return httpx.Response(200, json={"id": "abcdef012345", **body, "status": "waiting"})
        return httpx.Response(404)

    async def check_title_precedence(state_dict, env_override):
        for k, v in env_override.items():
            if v is None:
                monkeypatch.delenv(k, raising=False)
            else:
                monkeypatch.setenv(k, v)
        async with httpx.AsyncClient(base_url="http://127.0.0.1:18451",
                                     transport=httpx.MockTransport(fake_api)) as api:
            state_dict["api"] = api
            ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=state_dict,
                                                                  meta={"openai/threadId": "tid-cli"}))
            await m.ask_user("Title", [m.Question(question="Go?")], ctx, context="Ctx")

    asyncio.run(check_title_precedence(s_cli, {"AQUA_SESSION_NAME": None}))
    assert posted[-1]["session_name"] == "SQLite Thread Title" and posted[-1]["project"] == "/tmp/proj"
    asyncio.run(check_title_precedence(s_cli, {"AQUA_SESSION_NAME": "Explicit Override"}))
    assert posted[-1]["session_name"] == "Explicit Override"

    # 2. Desktop Codex app (CODEX_APP_TOOLS_PIPE_PATH set, auto-discovers bundled server.mjs)
    monkeypatch.setenv("CODEX_APP_TOOLS_PIPE_PATH", "/tmp/fake-desktop.sock")
    monkeypatch.setenv("CODEX_MCP_NODE_PATH", str(node))
    s_app = asyncio.run(probe())
    assert s_app["ready"] is True and s_app["client"] == "codex-app" and "gateway_relay" not in s_app

    # 3. Gateway-hosted Codex lane (IO_GATEWAY_NOTIFY_SOCKET set -> routes to aqua-gateway-relay;
    # consumer_id preserved even if notify.sock is momentarily missing / ready=False).
    if os.name != "nt":
        with tempfile.TemporaryDirectory(prefix="aq-cdx-") as td:
            run_dir = Path(td) / "run"
            run_dir.mkdir(mode=0o700)
            run_dir.chmod(0o700)
            sock_path = run_dir / "notify.sock"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            sock_path.chmod(0o600)
            try:
                monkeypatch.setenv("IO_GATEWAY_NOTIFY_SOCKET", str(sock_path))
                s_gw = asyncio.run(probe())
                expected_cid = gr.gateway_consumer("inst-codex-all", "codex", sock_path)
                assert s_gw["ready"] is True and s_gw["client"] == "codex-cli"
                assert s_gw["gateway_relay"]["lane"] == "codex"
                assert s_gw["consumer"] == expected_cid

                srv.close()
                sock_path.unlink()
                s_gw_down = asyncio.run(probe())
                assert s_gw_down["ready"] is False and s_gw_down["consumer"] == expected_cid
            finally:
                try:
                    srv.close()
                except OSError:
                    pass
