"""Antigravity delivery: real files, sockets and MCP transport; `agentapi` is a stand-in that writes the records
Antigravity writes."""

import asyncio
import http.server
import json
import os
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import httpx
import pytest

from aqua import antigravity_delivery as ag
from aqua.delivery_worker import BackgroundDelivery
from aqua.delivery_clients import DeliveryError, DeliveryFailed, DeliverySent, notification

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the adapter needs /proc")
A, B = "11111111-2222-4333-8444-555555555555", "99999999-2222-4333-8444-555555555555"


def records(app: Path, chat: str) -> Path:
    folder = app / "brain" / chat
    (folder / ".system_generated" / "messages").mkdir(parents=True, exist_ok=True)
    (folder / ".system_generated" / "logs").mkdir(exist_ok=True)
    return folder


def write_message(folder: Path, text: str, read: bool, sender="system", recipient=None) -> None:
    mid, messages = str(uuid.uuid4()), folder / ".system_generated" / "messages"
    (messages / f"{mid}.json").write_text(json.dumps(
        {"id": mid, "recipient": recipient or folder.name, "sender": sender, "content": text}))
    if read:
        (messages / "read.json").write_text(json.dumps({mid: True}))


def write_transcript(folder: Path, text: str, sender="system", **changes) -> None:
    content = ("The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n<SYSTEM_MESSAGE>\n[Message] "
               f"timestamp=2026-01-01T00:00:00Z sender={sender} priority=MESSAGE_PRIORITY_HIGH content={text}\n</SYSTEM_MESSAGE>")
    line = {"step_index": 1, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": content, **changes}
    with (folder / ".system_generated" / "logs" / "transcript_full.jsonl").open("a") as f:
        f.write("not json SYSTEM_MESSAGE\n" + json.dumps(line) + "\n")


class Api:
    def __init__(self, app, known=(A,), on_send="read"):
        self.app, self.known, self.on_send, self.sent = app, known, on_send, []

    def root(self, chat):
        return chat if chat in self.known else None

    def send(self, chat, text):
        self.sent.append((chat, text))
        if self.on_send:
            write_message(records(self.app, chat), text, self.on_send == "read")


def case(chat=A, qid="0123456789ab"):
    return ({"id": qid, "session_id": chat, "status": "answered", "answer": {"answers": ["x"]}},
            {"client": "antigravity", "session_id": chat, "inbox_id": "inbox"})


@pytest.fixture
def short():
    with tempfile.TemporaryDirectory(prefix="aq") as folder:  # a socket path holds about 100 bytes
        yield Path(folder)


@pytest.fixture
def store(tmp_path):
    s = ag.ChatStore(tmp_path / "state")
    s.refused(s.asking(A, records(tmp_path / "app", A)))
    return s


def opened(store, qid="0123456789ab", chat=A, app=Path("/app")):
    store.opened(store.asking(chat, app / "brain" / chat), qid, chat)


def admission(store, api, **kw):
    return ag.AntigravityAdmission(store, api, **{"confirm_wait": 0, **kw})


def test_origin_comes_only_from_complete_executor_metadata():
    def meta(**changes):
        m = {"conversation_id": B, "root_conversation_id": A, "artifacts_dir": f"/data/brain/{B}", **changes}
        return {"antigravity.google/" + k: v for k, v in m.items() if v is not None}
    assert ag.origin(meta()) == (A, Path(f"/data/brain/{A}"))  # a subagent's question belongs to its root chat
    for bad in ({"conversation_id": None}, {"root_conversation_id": None}, {"root_conversation_id": "../x"},
                {"artifacts_dir": None}, {"artifacts_dir": f"/data/brain/{A}"}, {"artifacts_dir": f"brain/{B}"}):
        assert ag.origin(meta(**bad)) is None


@pytest.mark.parametrize("sender", ["system", A])
def test_outcome_reads_this_chats_own_records(tmp_path, sender):
    folder, text = records(tmp_path, A), notification(case()[0])
    assert ag.chat_outcome(folder, A, text) is None
    write_message(folder, text, True, sender=B)           # another chat wrote the same text
    write_message(folder, text, True, recipient=B)
    write_transcript(folder, text, sender=B)
    write_transcript(folder, text, sender, source="MODEL")  # quoted by the model
    write_transcript(folder, text + " more", sender)
    assert ag.chat_outcome(folder, A, text) is None
    write_message(folder, text, False, sender)
    assert ag.chat_outcome(folder, A, text) == "queued"
    write_transcript(folder, text, sender)
    assert ag.chat_outcome(folder, A, text) == "taken-in"
    with pytest.raises(DeliveryError):
        ag.chat_outcome(folder, B, text)


def test_admits_once(store, tmp_path):
    api = Api(tmp_path / "app")
    q, route = case()
    admission(store, api, confirm_wait=1)(q, route)
    admission(store, api)(q, route)  # acknowledged late: the records show it, nothing is sent again
    assert api.sent == [(A, notification(q))]


def test_queued_notice_is_never_sent_again(store, tmp_path):
    api = Api(tmp_path / "app", on_send="queued")
    for _ in range(3):
        with pytest.raises(DeliverySent):
            admission(store, api, quiet=0)(*case())
    assert len(api.sent) == 1


def test_unrecorded_send_is_repeated_once_after_quiet_then_fails(store, tmp_path):
    api = Api(tmp_path / "app", on_send=None)
    for _ in range(2):
        with pytest.raises(DeliverySent):
            admission(store, api)(*case())
    assert len(api.sent) == 1
    with pytest.raises(DeliverySent):
        admission(store, api, quiet=0)(*case())
    with pytest.raises(DeliveryFailed):
        admission(store, api, quiet=0)(*case())
    assert len(api.sent) == 2


def test_never_sends_to_a_chat_this_process_lacks_or_a_mismatched_route(store, tmp_path):
    api = Api(tmp_path / "app", known=())
    with pytest.raises(DeliveryError) as e:
        admission(store, api)(*case())
    assert not isinstance(e.value, DeliverySent)
    api.known = (A, B)
    q, route = case()
    for bad_q, bad_route in ((q, {**route, "session_id": B}), (q, {**route, "client": "opencode"}),
                             ({**q, "status": "waiting"}, route), case(B)):
        with pytest.raises(DeliveryError):
            admission(store, api)(bad_q, bad_route)
    assert api.sent == []


def test_store_claims_only_chats_with_an_undelivered_question_of_the_same_app(store, tmp_path, monkeypatch):
    app = tmp_path / "app"
    assert store.folder.stat().st_mode & 0o777 == 0o700
    assert store.waiting_chats(app) == []  # asked once, nothing open
    key = store.asking(A, app / "brain" / A)
    assert store.waiting_chats(app) == [A] and not store.has_open(A)  # the card may already exist: claim, don't remind
    store.opened(key, "0123456789ab", A)
    assert store.has_open(A) and store.waiting_chats(tmp_path / "app-cli") == []
    store.read("0123456789ab")
    assert not store.has_open(A) and store.waiting_chats(app) == [A]  # read, but its delivery is not over
    monkeypatch.setattr(ag.time, "time", lambda t=time.time(): t + 2 * ag.KEEP_CHATS)
    opened(store, "0123456789ac", B, app)
    assert store.waiting_chats(app) == [A, B]  # an open question keeps an old chat
    store.closed("0123456789ab")
    assert store.waiting_chats(app) == [B]


def test_an_answer_delivered_before_the_ask_finishes_leaves_nothing_open(store, tmp_path):
    key = store.asking(A, tmp_path / "app" / "brain" / A)
    store.closed("0123456789ab")
    store.opened(key, "0123456789ab", A)
    assert not store.has_open(A) and store.waiting_chats(tmp_path / "app") == []


def test_450_waiting_chats_are_claimed_in_batches_the_server_accepts(server, store, tmp_path):
    app, chats = tmp_path / "app", [str(uuid.uuid4()) for _ in range(450)]
    for i, chat in enumerate(chats):
        opened(store, f"{i:012x}", chat, app)
    assert httpx.post(server + "/api/deliveries/consumer-a/claim", params={"session": chats[:201]}).status_code == 422
    last = max(chats)  # in the final batch
    q = httpx.post(server + "/api/questions", json={
        "title": "T", "project": "p", "session_name": "s", "session_id": last, "questions": [{"question": "Q?"}],
        "context": "c", "delivery": {"consumer_id": "consumer-a", "client": "antigravity", "session_id": last}}).json()
    httpx.post(f"{server}/api/questions/{q['id']}/answer", json={"answers": ["x"]}).raise_for_status()
    turn, seen, got, done = ag.batches(lambda: store.waiting_chats(app)), [], [], []

    def sessions():
        seen.append(turn())
        return seen[-1]

    async def scenario():
        async with httpx.AsyncClient(base_url=server) as api:
            worker = BackgroundDelivery(api, "consumer-a", lambda q, r: got.append(r["session_id"]), sessions=sessions,
                                        settled=done.append)
            return [await worker.step() for _ in range(5)]
    assert asyncio.run(scenario()) == [False, False, False, False, True]
    assert [len(b) for b in seen] == [100, 100, 100, 100, 50] and {c for b in seen for c in b} == set(chats)
    assert got == [last] and done == [q["id"]]
    assert turn() == seen[0]


def test_relay_waits_until_the_aqua_tools_are_loaded(store, monkeypatch):
    assert not store.tools_loaded(7)
    store.serving(7)
    assert not store.tools_loaded(7)  # just started
    monkeypatch.setattr(ag, "TOOLS_SETTLE", 0)
    assert store.tools_loaded(7) and not store.tools_loaded(8)
    with store.connect() as db:
        db.execute("UPDATE servers SET pid = 999999999")
    assert not store.tools_loaded(7)  # that server has ended


def test_route_needs_a_live_relay_of_the_same_process_that_knows_the_chat(short):
    assert not ag.verified_route(short, 7, A) and not ag.verified_route(short, None, A)
    assert ag.route_info(short, 7, A) is None and ag.route_info(short, None, A) is None
    own = ag.RelaySocket(
        ag._socket_path(short, 7, A),
        lambda c: c == A,
        info=lambda c: {"session_name": "Release checklist", "project": "/tmp/demo"} if c == A else None,
    )
    try:
        assert ag.verified_route(short, 7, A)
        assert ag.route_info(short, 7, A) == {"session_name": "Release checklist", "project": "/tmp/demo"}
        assert not ag.verified_route(short, 7, B) and not ag.verified_route(short, 8, A)
        assert ag.route_info(short, 7, B) is None and ag.route_info(short, 8, A) is None
    finally:
        own.close()
    assert not ag.verified_route(short, 7, A) and ag.route_info(short, 7, A) is None

    # Max-length non-BMP Unicode titles and paths survive the socket round-trip without truncation.
    max_title, max_proj = "🚀" * ag._TITLE_LIMIT, "/" + ("🌊" * (ag._PROJECT_LIMIT - 1))
    wide = ag.RelaySocket(
        ag._socket_path(short, 7, A),
        lambda c: c == A,
        info=lambda c: {"session_name": max_title, "project": max_proj} if c == A else None,
    )
    try:
        assert ag.route_info(short, 7, A) == {"session_name": max_title, "project": max_proj}
    finally:
        wide.close()


def test_route_info_falls_back_cleanly_to_an_older_relay(short):
    path = ag._socket_path(short, 7, None)

    class LegacyHandler(socketserver.StreamRequestHandler):
        def handle(self):
            line = self.rfile.readline(128).decode("ascii", "replace").strip()
            self.wfile.write(b"ok\n" if line == A else b"no\n")

    srv = socketserver.ThreadingUnixStreamServer(str(path), LegacyHandler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert ag.route_info(short, 7, A) == {}
        assert ag.route_info(short, 7, B) is None
    finally:
        srv.shutdown()
        srv.server_close()
        path.unlink(missing_ok=True)


def _conversation_server(conversations: dict, expected_token: str = "tok"):
    seen_headers: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != "/product.v1.ConversationService/GetConversation":
                self.send_response(404)
                self.end_headers()
                return
            seen_headers.append({k.lower(): v for k, v in self.headers.items()})
            if self.headers.get("x-antigravity-csrf-token") != expected_token:
                self.send_response(403)
                self.end_headers()
                return
            length = int(self.headers.get("content-length") or 0)
            req = json.loads(self.rfile.read(length))
            cid = req.get("conversationId")
            if cid not in conversations:
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b'{"code": "not_found"}')
                return
            payload = conversations[cid]
            if isinstance(payload, tuple) and payload[0] == "redirect":
                self.send_response(payload[1])
                self.send_header("Location", payload[2])
                self.end_headers()
                return
            if payload == "malformed":
                self.wfile.write(b"NOT_HTTP\r\n\r\n")
                return
            if isinstance(payload, int):
                self.send_response(payload)
                self.end_headers()
                return
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    addr = f"127.0.0.1:{srv.server_address[1]}"
    return srv, addr, seen_headers


def test_agent_api_title_and_workspace_extraction(tmp_path):
    long_title = "A" * 240
    redirect_hits: list[dict] = []

    class SinkHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            redirect_hits.append(dict(self.headers))
            self.send_response(200)
            self.end_headers()

        do_POST = do_GET

    sink = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SinkHandler)
    threading.Thread(target=sink.serve_forever, daemon=True).start()
    sink_url = f"http://127.0.0.1:{sink.server_address[1]}/steal"

    c2 = "22222222-2222-4333-8444-555555555555"
    c3 = "33333333-2222-4333-8444-555555555555"
    c4 = "44444444-2222-4333-8444-555555555555"
    c5 = "55555555-2222-4333-8444-555555555555"
    c6 = "66666666-2222-4333-8444-555555555555"
    c7 = "77777777-2222-4333-8444-555555555555"
    c8 = "88888888-2222-4333-8444-555555555555"
    convs = {
        A: {"id": A, "annotations": {"title": "  Deploy   Manager \n"}, "state": {"summary": "Fallback summary"}},
        B: {"conversation": {"id": B, "annotations": {"title": "   "}, "state": {"summary": "Auto generated summary"}}},
        c2: {"id": c2, "annotations": {"title": long_title}},
        c3: {"id": A, "annotations": {"title": "Wrong chat"}},
        c4: 500,
        c5: {"id": c5, "annotations": {}, "state": {}},
        c6: ("redirect", 302, sink_url),
        c7: ("redirect", 303, sink_url),
        c8: "malformed",
    }
    srv, addr, seen = _conversation_server(convs)
    try:
        api = ag.AgentApi({"ANTIGRAVITY_LS_ADDRESS": addr, "ANTIGRAVITY_CSRF_TOKEN": "tok",
                           "HTTP_PROXY": "http://127.0.0.1:9"}, "/bin/true")
        assert api.title(A) == "Deploy Manager"
        assert api.title(B) == "Auto generated summary"
        truncated = api.title(c2)
        assert truncated is not None and len(truncated) == 200 and truncated.endswith("…")
        assert api.title(c3) is None
        assert api.title(c4) is None
        assert api.title(c5) is None
        assert api.title(c6) is None and api.title(c7) is None and redirect_hits == []
        assert api.title(c8) is None
        assert api.title("aaaaaaaa-2222-4333-8444-555555555555") is None
        assert seen and seen[0].get("connect-protocol-version") == "1"

        # A malformed GetConversation reply must not discard workspace metadata in chat_info().
        api.metadata = lambda c: {"rootConversationId": c, "workspaces": [{"workspaceFolderAbsoluteUri": "file:///tmp/demo"}]}
        assert api.chat_info(c8) == {"project": "/tmp/demo"}
    finally:
        srv.shutdown()
        srv.server_close()
        sink.shutdown()
        sink.server_close()

    # Never send CSRF tokens to non-loopback or malformed addresses.
    for bad in ("example.com:8080", "127.0.0.1:8080/extra", "localhost:1234/", "localhost:1234?", "localhost:1234#",
                "@localhost:1234", "user@localhost:8080", "http://localhost:8080", "localhost", "localhost:0",
                "localhost:70000"):
        assert ag._loopback_url(bad, "/x") is None
    assert ag._loopback_url("localhost:1234", "/x") == "http://localhost:1234/x"
    assert ag._loopback_url("[::1]:1234", "/x") == "http://[::1]:1234/x"

    # Workspace folder extraction from get-conversation-metadata.
    assert ag._workspace_path({"workspaces": [{"workspaceFolderAbsoluteUri": "file:///tmp/my%20repo"}]}) == "/tmp/my repo"
    assert ag._workspace_path({"workspaceUris": ["file://localhost/tmp/fallback"]}) == "/tmp/fallback"
    assert ag._workspace_path({"workspaceUris": ["https://example.com/repo", "file://otherhost/tmp/x"]}) is None


def test_second_relay_leaves_the_first_ones_socket_alone(short):
    engine = os.getpid()  # alive
    path = ag._socket_path(short, engine, A)
    stale = short / "999999999-all.sock"
    stale.touch()
    first = ag.RelaySocket(path, lambda c: True)
    try:
        with pytest.raises(ag.RelayRunning):
            ag.RelaySocket(path, lambda c: True)
        assert ag.verified_route(short, engine, A) and not stale.exists()
    finally:
        first.close()
    ag.RelaySocket(path, lambda c: True).close()  # free again


def test_instructions_name_a_command_that_exists(monkeypatch, tmp_path):
    monkeypatch.setattr(ag.sys, "executable", str(tmp_path / "python"))
    assert "lacks" in ag.start_instructions()
    (tmp_path / ag.COMMAND).touch()
    assert f"`{tmp_path / ag.COMMAND}`" in ag.start_instructions()


def test_settings_come_from_the_users_own_file_whatever_the_environment_says(monkeypatch, tmp_path):
    import pwd
    home = tmp_path / "home"
    (home / ".config" / "aqua").mkdir(parents=True)
    (home / ".config" / "aqua" / "config.json").write_text(json.dumps({"url": "http://own:1/", "consumer_id": "own-id"}))
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: type("P", (), {"pw_dir": str(home)}))
    for name, value in {"HOME": "/evil", "AQUA_CONFIG": "/evil", "AQUA_URL": "http://evil", "AQUA_TOKEN": "evil",
                        "AQUA_CONSUMER_ID": "evil", "AQUA_ANTIGRAVITY_STATE": "/evil"}.items():
        monkeypatch.setenv(name, value)
    assert ag.own_url() == "http://own:1" and ag._own("consumer_id") == "own-id" and ag._own("token") == ""
    assert ag.state_folder() == home / ".local/state/aqua/antigravity"
    assert ag.settings_conflict("http://own:1", "own-id") is None
    assert "started with different ones" in ag.settings_conflict("http://evil", "own-id")


def test_old_server_is_named_as_the_problem(short):
    from mcp.server.mcpserver.exceptions import ToolError

    from aqua import mcp_server as m
    detail = [{"type": "literal_error", "loc": ["body", "delivery", "client"], "msg": "Input should be ..."}]

    async def ask(detail):
        transport = httpx.MockTransport(lambda r: httpx.Response(422, json={"detail": detail}))
        async with httpx.AsyncClient(base_url="http://x", transport=transport) as api:
            ctx = type("C", (), {"request_context": type("R", (), {
                "lifespan_context": {"api": api, "client": "antigravity"}})})
            await m._request(ctx, "POST", "/api/questions", {})
    with pytest.raises(ToolError, match="server needs updating"):
        asyncio.run(ask(detail))
    with pytest.raises(ToolError, match="HTTP 422"):
        asyncio.run(ask("other"))


def test_hook_speaks_only_at_turn_start_of_a_chat_with_open_questions_and_no_relay(short):
    event = {"conversationId": A, "invocationNum": 0}
    assert ag.hook_output(event, short, 7) == {} and not (short / "state.db").exists()
    store = ag.ChatStore(short)
    opened(store)
    text = ag.hook_output(event, short, 7)["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert ag.COMMAND in text and "IsDaemon true" in text
    assert ag.hook_output({**event, "invocationNum": 1}, short, 7) == {}
    assert ag.hook_output({**event, "conversationId": B}, short, 7) == {}
    sidecar = ag.RelaySocket(ag._socket_path(short, 7, None), lambda c: True)
    try:
        assert ag.hook_output(event, short, 7) == {}
    finally:
        sidecar.close()


AGENTAPI = """#!{python}
import json, os, pathlib, sys, uuid
cmd, rest = sys.argv[2], [a for a in sys.argv[3:] if not a.startswith("--")]
folder = pathlib.Path(os.environ["ANTIGRAVITY_APP_DATA_DIR"], "brain", rest[0])
if cmd == "get-conversation-metadata":
    if not folder.is_dir():
        sys.exit(1)
    ws = os.environ.get("TEST_WORKSPACE_URI")
    meta = {{"rootConversationId": rest[0]}}
    if ws:
        meta["workspaces"] = [{{"workspaceFolderAbsoluteUri": ws}}]
    print(json.dumps({{"response": {{"conversationMetadata": {{"metadata": meta}}}}}}))
else:
    mid, messages = str(uuid.uuid4()), folder / ".system_generated" / "messages"
    (messages / (mid + ".json")).write_text(json.dumps(
        {{"id": mid, "recipient": rest[0], "sender": "system", "content": rest[1]}}))
    (messages / "read.json").write_text(json.dumps({{mid: True}}))
    print(json.dumps({{"response": {{}}}}))
"""


@pytest.mark.parametrize("kind", ["sidecar", "command", "sidecar, tools never seen", "sidecar, no title", "sidecar, subagent"])
def test_ask_is_refused_without_a_relay_then_delivered_by_one(server, short, tmp_path, kind):
    anyio = pytest.importorskip("anyio")
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    exe = tmp_path / "agentapi"
    exe.write_text(AGENTAPI.format(python=sys.executable))
    exe.chmod(0o700)
    app = tmp_path / "app"
    folder = records(app, A)
    no_title = "no title" in kind
    subagent = "subagent" in kind
    conv_srv = None
    ls_addr = "localhost:1"
    if no_title:
        conv_srv, ls_addr, _ = _conversation_server(
            {A: {"id": A, "annotations": {}, "state": {}}},
            expected_token="test",
        )
    else:
        conv_srv, ls_addr, _ = _conversation_server(
            {A: {"id": A, "annotations": {"title": "Billing migration"}, "state": {"summary": "Initial prompt"}}},
            expected_token="test",
        )
    base = {k: v for k, v in os.environ.items() if not k.startswith("ANTIGRAVITY_")}
    base.update({"AQUA_CONSUMER_ID": "test-installation", "AQUA_NATIVE_CLIENT": "antigravity"})
    base.pop("AQUA_USER_NAME", None)
    if no_title:
        base["AQUA_SESSION_NAME"] = "   "  # whitespace-only must still fall back cleanly
    else:
        base.pop("AQUA_SESSION_NAME", None)
    start = {"ANTIGRAVITY_AGENTAPI_EXE": "/bin/false", "AQUA_URL": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9",
             "ANTIGRAVITY_LS_ADDRESS": ls_addr,
             "ANTIGRAVITY_CSRF_TOKEN": "test", "ANTIGRAVITY_APP_DATA_DIR": str(app),
             **({} if no_title else {"TEST_WORKSPACE_URI": "file:///workspace/demo-repo"}),
             **({"ANTIGRAVITY_EXECUTABLE_DATA_DIR": str(app)} if kind != "command" else {"ANTIGRAVITY_CONVERSATION_ID": A})}
    # This test process stands in for the Antigravity process both are children of.
    own = {"url": server, "consumer_id": "test-installation", "antigravity_state": str(short)}
    code = (f"import aqua.antigravity_delivery as a; a.engine_pid = lambda *p: {os.getpid()}; "
            f"a.own_settings = lambda: {own!r}; a.agentapi_exe = lambda engine: {str(exe)!r}; ")
    relay_code = code + ("a.TOOLS_WAIT = 2; a.ChatStore.tools_loaded = lambda *x: False; " if "never" in kind else "")
    picture = tmp_path / "picture.png"
    picture.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(16))
    meta = ({"antigravity.google/conversation_id": B, "antigravity.google/root_conversation_id": A,
             "antigravity.google/artifacts_dir": str(app / "brain" / B)} if subagent else
            {"antigravity.google/conversation_id": A, "antigravity.google/root_conversation_id": A,
             "antigravity.google/artifacts_dir": str(folder)})
    ask = {"title": "T", "context": f"![Why]({picture})", "questions": [{"question": "Q?"}]}

    async def scenario():
        params = StdioServerParameters(command=sys.executable, env=base,
                                       args=["-c", code + "import aqua.mcp_server as m; m.main()"])
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            refused = await s.call_tool("ask_user", ask, meta=meta)
            assert refused.is_error and ag.COMMAND in refused.content[0].text
            assert httpx.get(server + "/api/questions").json()["items"] == []
            assert not list((tmp_path / "media").glob("*"))  # nothing uploaded for a refused ask
            relay = subprocess.Popen([sys.executable, "-c", relay_code + "a.relay_main()"], env={**base, **start},
                                     stdout=subprocess.PIPE, text=True)
            try:
                assert "Aqua delivery is running" in await anyio.to_thread.run_sync(relay.stdout.readline)
                unknown = {k: v.replace(A, B) for k, v in meta.items()}
                assert (await s.call_tool("ask_user", ask, meta=unknown)).is_error
                asked = await s.call_tool("ask_user", ask, meta=meta)
                assert not asked.is_error, asked.content[0].text
                assert list((tmp_path / "media").glob("*"))
                (q,) = httpx.get(server + "/api/questions").json()["items"]
                if no_title:
                    assert q["session_name"] == f"session {A[:8]}" and "pid " not in q["session_name"]
                else:
                    assert q["session_name"] == "Billing migration"
                    assert q["project"] == "/workspace/demo-repo"
                httpx.post(f"{server}/api/questions/{q['id']}/answer", json={"answers": ["yes"], "note": ""})
                for _ in range(100):
                    if httpx.get(f"{server}/api/questions/{q['id']}/delivery").json()["state"] == "admitted":
                        break
                    await anyio.sleep(0.1)
                else:
                    pytest.fail("not delivered")
                assert (await s.call_tool("check_answer", {"question_id": q["id"]}, meta=unknown)).is_error
                got = await s.call_tool("check_answer", {"question_id": q["id"]}, meta=meta)
                assert "-> yes" in got.content[0].text
            finally:
                relay.terminate()
                relay.wait(10)
    try:
        anyio.run(scenario)
    finally:
        if conv_srv is not None:
            conv_srv.shutdown()
            conv_srv.server_close()
    sent = [json.loads(p.read_text()) for p in (folder / ".system_generated" / "messages").glob("*-*.json")]
    assert len(sent) == 1 and sent[0]["recipient"] == A


def test_relay_outside_antigravity_says_so_without_a_traceback():
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANTIGRAVITY_")}
    r = subprocess.run([sys.executable, "-c", "import aqua.antigravity_delivery as a; a.relay_main()"], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 1 and "Not started by Antigravity" in r.stderr and "Traceback" not in r.stderr
