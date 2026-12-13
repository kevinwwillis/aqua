import os
import sys

import anyio
import httpx
import pytest

pytest.importorskip("mcp")
from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

async def call(url, tool, args, user=None, metadata=None):
    env = {k: v for k, v in os.environ.items() if k != "AQUA_USER_NAME"}
    env.update({"AQUA_URL": url, "AQUA_SESSION_NAME": "MCP test", **({"AQUA_USER_NAME": user} if user else {})})
    env.update(AQUA_CONSUMER_ID="test-installation", AQUA_OPENCODE_SERVICE_FILE=str(__file__))
    # Only native admission is replaced; MCP framing and HTTP storage use real local transports.
    code = "import aqua.mcp_server as m; m._native_ready = lambda n: True; m.opencode_admit = lambda *a: None; m.main()"
    params = StdioServerParameters(command=sys.executable, args=["-c", code], env=env)
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        schemas = {t.name: t for t in (await s.list_tools()).tools}
        tools = set(schemas)
        assert {"ask_user", "check_answer", "withdraw_question"} <= tools
        assert "wait_for_answer" not in tools
        assert "blocking" not in schemas["ask_user"].input_schema.get("properties", {})
        assert (f"ask_{user.lower()}" in tools) if user else not any(n.startswith("ask_") and n != "ask_user" for n in tools)
        res = await s.call_tool(tool, args, meta=metadata)
        return res, "".join(c.text for c in res.content if getattr(c, "text", None))


def test_mcp_ask_returns_before_answer_with_origin_bound(server):
    res, text = anyio.run(call, server, "ask_user", {
        "title": "MCP round trip", "context": "**ctx**",
        "questions": [{"question": "Pick?", "options": [{"label": "a"}, {"label": "b"}], "multiSelect": True}]},
        None, {"ai.opencode/sessionID": "origin-a"})
    assert not res.is_error, text
    assert "Background delivery is registered" in text
    q = httpx.get(server + "/api/questions?status=waiting").json()["items"][0]
    assert q["title"] == "MCP round trip" and q["session_name"] == "MCP test"
    assert q["session_id"] == "origin-a" and not q["blocking"]
    route = httpx.get(f"{server}/api/questions/{q['id']}/delivery").json()
    assert route["session_id"] == "origin-a" and route["state"] == "waiting"


def test_mcp_missing_origin_does_not_create_an_undeliverable_question(server):
    res, text = anyio.run(call, server, "ask_user", {"title": "T", "questions": [{"question": "Q?"}]})
    assert res.is_error and "No verified background delivery route" in text
    assert httpx.get(server + "/api/questions").json()["items"] == []
    for unknown in ["nope", "0123456789ab"]:
        res, text = anyio.run(call, server, "check_answer", {"question_id": unknown},
                             None, {"ai.opencode/sessionID": "origin-a"})
        assert res.is_error and "No question with this ID is registered to this conversation" in text


def test_mcp_user_name_alias(server):
    """AQUA_USER_NAME=Ada also offers ask_ada, so agents that call it by name keep working, and texts use the name."""
    res, text = anyio.run(call, server, "ask_ada", {"title": "T", "context": "Why.", "questions": [{"question": "Q?"}]},
                          "Ada", {"ai.opencode/sessionID": "origin-a"})
    assert not res.is_error and "Asked Ada: question" in text


def test_consumer_survives_url_alias_and_separates_native_profiles(tmp_path, monkeypatch):
    from aqua.mcp_server import _consumer_id
    from aqua.store import Store
    from test_delivery import question
    profile_a = tmp_path / "profile-a" / "service.json"
    profile_b = tmp_path / "profile-b" / "service.json"
    monkeypatch.setenv("AQUA_URL", "http://localhost:18451")
    original = _consumer_id("persisted-installation-id", profile_a)
    store = Store(tmp_path / "questions.db")
    q = store.create(question(consumer=original))
    store.finish(q["id"], "answered", {"answers": ["PDF"]})
    monkeypatch.setenv("AQUA_URL", "http://127.0.0.1:18451")
    restarted = _consumer_id("persisted-installation-id", profile_a)
    assert restarted == original
    assert store.claim_deliveries(_consumer_id("persisted-installation-id", profile_b)) == []
    assert store.claim_deliveries(restarted)[0]["question"]["id"] == q["id"]


def test_mcp_configuration_is_pinned_for_reads_and_withdrawal(server, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from aqua import mcp_server as m
    from test_delivery import question
    async def scenario():
        async with m.lifespan(None) as state:
            q = httpx.post(server + "/api/questions", json=question(consumer=state["consumer"])).json()
            ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=state,
                meta={"ai.opencode/sessionID": "session-a"}))
            monkeypatch.setenv("AQUA_URL", "http://127.0.0.1:1")
            assert "still waiting" in await m.check_answer(q["id"], ctx)
            assert "Withdrew question" in await m.withdraw_question(q["id"], ctx)
    asyncio.run(scenario())


@pytest.mark.parametrize("mismatch", ["session", "consumer", "client", "missing_origin", "unregistered"])
def test_mcp_does_not_return_or_withdraw_another_origins_decision(server, mismatch):
    import asyncio
    from types import SimpleNamespace
    from aqua import mcp_server as m
    from test_delivery import question
    async def scenario():
        async with m.lifespan(None) as state:
            body = question(consumer=state["consumer"])
            if mismatch == "session":
                body["session_id"] = body["delivery"]["session_id"] = "session-b"
            elif mismatch == "consumer":
                body["delivery"]["consumer_id"] = "other-consumer"
            elif mismatch == "client":
                body["delivery"]["client"] = "codex-app"
            elif mismatch == "unregistered":
                del body["delivery"]
            q = httpx.post(server + "/api/questions", json=body).json()
            ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=state,
                meta={} if mismatch == "missing_origin" else {"ai.opencode/sessionID": "session-a"}))
            # Withdrawal is tried while the card still waits, since the server already refuses to delete answered cards.
            expected = "No verified origin" if mismatch == "missing_origin" else "No question with this ID is registered"
            with pytest.raises(m.ToolError, match=expected):
                await m.withdraw_question(q["id"], ctx)
            assert httpx.get(server + f"/api/questions/{q['id']}").json()["status"] == "waiting"
            response = httpx.post(server + f"/api/questions/{q['id']}/answer", json={"answers": ["PDF"]})
            assert response.status_code == 200
            with pytest.raises(m.ToolError, match=expected) as error:
                await m.check_answer(q["id"], ctx)
            assert "PDF" not in str(error.value)
            assert httpx.get(server + f"/api/questions/{q['id']}").json()["status"] == "answered"
    asyncio.run(scenario())


def test_mcp_returns_the_owning_conversations_answer(server):
    import asyncio
    from types import SimpleNamespace
    from aqua import mcp_server as m
    from test_delivery import question
    async def scenario():
        async with m.lifespan(None) as state:
            q = httpx.post(server + "/api/questions", json=question(consumer=state["consumer"])).json()
            response = httpx.post(server + f"/api/questions/{q['id']}/answer", json={"answers": ["PDF"]})
            assert response.status_code == 200
            ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=state,
                meta={"ai.opencode/sessionID": "session-a"}))
            assert "PDF" in await m.check_answer(q["id"], ctx)
            # Path characters must not let a lookup reach a different record than the one named.
            for crafted in [q["id"] + "/delivery?", "x/../" + q["id"], q["id"] + "#", "", q["id"].upper()]:
                with pytest.raises(m.ToolError, match="No question with this ID is registered"):
                    await m.check_answer(crafted, ctx)
    asyncio.run(scenario())


def test_codex_origin_accepts_executor_metadata_and_rejects_conflicts():
    from aqua.mcp_server import _origin
    assert _origin({"x-codex-turn-metadata": '{"thread_id":"origin-a","turn_id":"turn-a"}'}, "codex-app") == "origin-a"
    assert _origin({"openai/threadId": "origin-a", "thread": {"id": "origin-a"}}, "codex-app") == "origin-a"
    for metadata in [{}, {"openai/threadId": ""}, {"openai/threadId": 12},
                     {"openai/threadId": "a", "thread_id": "b"},
                     {"openai/threadId": "a", "x-codex-turn-metadata": "malformed"},
                     {"openai/threadId": "a", "ai.opencode/sessionID": "a"}]:
        assert _origin(metadata, "codex-app") is None
    assert _origin({"ai.opencode/sessionID": "a", "openai/threadId": "a"}, "opencode") is None


def test_inbox_identity_survives_reopen_and_separates_databases(tmp_path):
    from aqua.store import Store
    from test_delivery import question
    path = tmp_path / "inbox.db"
    original = Store(path)
    q = original.create(question())
    original.finish(q["id"], "answered", {"answers": ["answer"]})
    resumed = Store(path)
    assert resumed.inbox_id == original.inbox_id
    assert Store(tmp_path / "other.db").inbox_id != original.inbox_id
    assert resumed.claim_deliveries("consumer-a")[0]["delivery"]["inbox_id"] == original.inbox_id


def test_codex_lifespan_binding_and_question_registration(server, tmp_path, monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from aqua import mcp_server as m
    profile = tmp_path / "profile"
    profile.mkdir()
    other = tmp_path / "other-profile"
    other.mkdir()
    node, bridge = tmp_path / "node.exe", profile / "bridge.mjs"
    node.touch()
    bridge.touch()
    env = {"CODEX_HOME": str(profile), "AQUA_CODEX_PROFILE": str(profile),
           "AQUA_NATIVE_CLIENT": "codex-app", "AQUA_CONSUMER_ID": "test-installation",
           "CODEX_MCP_NODE_PATH": str(node), "AQUA_CODEX_BRIDGE_PATH": str(bridge),
           "CODEX_APP_TOOLS_PIPE_PATH": "fake-not-connected", "CODEX_APP_TOOLS_CALLER_HOST_ID": "local",
           "AQUA_DELIVERY_JOURNAL": str(tmp_path / "journal-a.db"), "AQUA_URL": server}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    class NoNativeWorker:
        def __init__(self, *args, **kwargs):
            pass
        @asynccontextmanager
        async def running(self):
            yield self
    monkeypatch.setattr(m, "BackgroundDelivery", NoNativeWorker)
    async def scenario():
        async with m.lifespan(None) as state:
            assert state["ready"] and state["client"] == "codex-app"
            consumer = state["consumer"]
            ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=state,
                meta={"x-codex-turn-metadata": '{"thread_id":"native-origin"}'}))
            assert "Background delivery is registered" in await m.ask_user("Test", [m.Question(question="Q?")], ctx, context="Why.")
        q = httpx.get(server + "/api/questions").json()["items"][0]
        route = httpx.get(server + f"/api/questions/{q['id']}/delivery").json()
        assert route["client"] == "codex-app" and route["consumer_id"] == consumer
        assert route["session_id"] == q["session_id"] == "native-origin"
        monkeypatch.setenv("AQUA_DELIVERY_JOURNAL", str(tmp_path / "journal-b.db"))
        async with m.lifespan(None) as state:
            assert state["ready"] and state["consumer"] != consumer
        monkeypatch.setenv("AQUA_CODEX_PROFILE", str(other))
        async with m.lifespan(None) as state:
            assert not state["ready"]
            ctx.request_context.lifespan_context = state
            with pytest.raises(m.ToolError, match="prerequisites"):
                await m.ask_user("Do not create", [m.Question(question="Q?")], ctx)
        assert len(httpx.get(server + "/api/questions").json()["items"]) == 1
    asyncio.run(scenario())


def test_claude_lifespan_binds_calls_through_the_hook_record(server, tmp_path, monkeypatch):
    import asyncio
    import uuid
    from types import SimpleNamespace
    from aqua import mcp_server as m
    from aqua.claude_delivery import BindingStore
    store_path = tmp_path / "claude-bindings.db"
    for key, value in {"AQUA_NATIVE_CLIENT": "claude-code", "AQUA_CONSUMER_ID": "test-installation",
                       "AQUA_CLAUDE_BINDING_STORE": str(store_path), "AQUA_URL": server}.items():
        monkeypatch.setenv(key, value)
    sessions = {"a": "0de957e1-0e16-4135-97a8-659a3d907173", "b": "11111111-2222-3333-4444-555555555555"}
    store = BindingStore(store_path)
    for name, session in sessions.items():
        for call in [f"toolu_{name}_ask", f"toolu_{name}_check"]:
            (tmp_path / f"{session}.jsonl").touch()
            store.record({"hook_event_name": "PreToolUse", "session_id": session, "tool_use_id": call,
                          "transcript_path": str(tmp_path / f"{session}.jsonl")},
                         {"CLAUDE_CODE_MESSAGING_SOCKET": (r"\\.\pipe\LOCAL\cc-msg-" + uuid.uuid4().hex if os.name == "nt"
                                           else str(tmp_path / f"cc-msg-{name}.sock")),  # recorded, never connected to
                          "CLAUDE_CODE_MESSAGING_TOKEN": "t", "CLAUDE_CODE_SESSION_ID": session})
    def ctx(state, call):
        return SimpleNamespace(request_context=SimpleNamespace(lifespan_context=state,
                                                               meta={"claudecode/toolUseId": call}))
    async def scenario():
        async with m.lifespan(None) as state:
            assert state["ready"] and state["client"] == "claude-code"
            assert "Background delivery is registered" in await m.ask_user(
                "Test", [m.Question(question="Q?")], ctx(state, "toolu_a_ask"), context="Why.")
            with pytest.raises(m.ToolError, match="No verified background delivery route"):
                await m.ask_user("Unbound", [m.Question(question="Q?")], ctx(state, "toolu_never_hooked"))
            q = httpx.get(server + "/api/questions").json()["items"][0]
            route = httpx.get(server + f"/api/questions/{q['id']}/delivery").json()
            assert route["client"] == "claude-code" and route["session_id"] == q["session_id"] == sessions["a"]
            assert route["consumer_id"] == state["consumer"]
            assert "still waiting" in await m.check_answer(q["id"], ctx(state, "toolu_a_check"))
            with pytest.raises(m.ToolError, match="No question with this ID is registered"):
                await m.check_answer(q["id"], ctx(state, "toolu_b_check"))
        assert len(httpx.get(server + "/api/questions").json()["items"]) == 1
    asyncio.run(scenario())


def test_a_binding_store_failure_reaches_the_agent_as_its_cause():
    import sqlite3
    from aqua import mcp_server as m

    class Broken:
        def caller(self, _call):
            raise sqlite3.OperationalError("no such column: s.live")

    state = {"client": "claude-code", "bindings": Broken()}
    with pytest.raises(m.ToolError, match="binding store unavailable.*no such column"):
        m._caller({"claudecode/toolUseId": "toolu_a"}, state)


def test_a_failed_request_names_the_exception_that_stopped_it():
    import asyncio
    from types import SimpleNamespace
    from aqua import mcp_server as m

    class Down:
        async def request(self, *_a, **_k):
            raise httpx.ConnectError("All connection attempts failed")

    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context={"api": Down()}))
    with pytest.raises(m.ToolError, match=r"did not confirm the operation \(ConnectError: All connection attempts failed\)"):
        asyncio.run(m._request(ctx, "POST", "/api/questions", {}))
