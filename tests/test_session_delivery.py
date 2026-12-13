"""Each Claude Code conversation's answers are written by that conversation's own aqua-mcp process.

Claude Code in `bypassPermissions` mode holds a message for approval unless it comes from the session's own
child process, and the desktop app cannot show the approval, so a message written by another conversation's
aqua-mcp is silently dropped. Every aqua-mcp on a machine shares one consumer ID, so the claim must be
limited to the conversations whose inbox belongs to the claiming process.
"""

import asyncio
import os
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

from aqua import claude_delivery as cd
from aqua.claude_delivery import BindingStore, inbox_owner_pid, process_ancestry
from aqua.delivery_worker import BackgroundDelivery
from aqua.server import create_app
from aqua.store import Store
from test_delivery import question

posix = pytest.mark.skipif(os.name == "nt", reason="Claude Code's inbox is a pid-named socket on macOS and Linux")

A = "0de957e1-0e16-4135-97a8-659a3d907173"
B = "11111111-2222-3333-4444-555555555555"


def answered(store, session):
    q = store.create(question(session=session))
    store.finish(q["id"], "answered", {"answers": ["HTML"]})
    return q["id"]


# --- the store and server: a claim can be limited to some conversations -------------------------------------

def test_claim_is_limited_to_the_named_sessions(tmp_path):
    store = Store(tmp_path / "questions.db")
    qa, qb = answered(store, A), answered(store, B)
    assert store.claim_deliveries("consumer-a", sessions=[]) == []
    claimed = store.claim_deliveries("consumer-a", sessions=[B])
    assert [c["question"]["id"] for c in claimed] == [qb]
    assert store.delivery(qa)["state"] == "ready" and store.delivery(qa)["attempts"] == 0
    assert [c["question"]["id"] for c in store.claim_deliveries("consumer-a")] == [qa]  # no filter: everything left


def test_http_claim_takes_session_filters(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        for session in (A, B):
            q = client.post("/api/questions", json=question(session=session)).json()
            client.post(f"/api/questions/{q['id']}/answer", json={"answers": ["HTML"]})
        items = client.post("/api/deliveries/consumer-a/claim", params={"session": [B, "other"]}).json()["items"]
        assert [i["delivery"]["session_id"] for i in items] == [B]


# --- the worker: it claims only what its process may write --------------------------------------------------

def test_worker_claims_only_owned_sessions(server):
    async def scenario():
        admitted = []
        async with httpx.AsyncClient(base_url=server, timeout=15) as api:
            ids = {}
            for session in (A, B):
                q = (await api.post("/api/questions", json=question(session=session))).json()
                await api.post(f"/api/questions/{q['id']}/answer", json={"answers": ["HTML"]})
                ids[session] = q["id"]
            owned = [B]
            worker = BackgroundDelivery(api, "consumer-a", lambda q, route: admitted.append(q["session_id"]),
                                        sessions=lambda: owned)
            assert await worker.step() and not await worker.step()
            assert admitted == [B]
            owned.clear()  # a process that owns no conversation claims nothing, and leaves no lease behind
            assert not await worker.step()
            assert (await api.get(f"/api/questions/{ids[A]}/delivery")).json()["attempts"] == 0
            owned.append(A)
            assert await worker.step() and admitted == [B, A]
    asyncio.run(scenario())


def test_worker_never_writes_a_session_it_does_not_own(server):
    """An older server ignores the filter: the answer must not be written from the wrong process."""
    async def scenario():
        admitted = []
        async with httpx.AsyncClient(base_url=server, timeout=15) as api:
            q = (await api.post("/api/questions", json=question(session=A))).json()
            await api.post(f"/api/questions/{q['id']}/answer", json={"answers": ["HTML"]})
            real_post = api.post

            async def unfiltered(url, **kw):
                kw["params"] = {k: v for k, v in (kw.get("params") or {}).items() if k != "session"}
                return await real_post(url, **kw)
            api.post = unfiltered
            worker = BackgroundDelivery(api, "consumer-a", lambda q, route: admitted.append(q), sessions=lambda: [B])
            assert await worker.step()
            assert admitted == []
            state = (await api.get(f"/api/questions/{q['id']}/delivery")).json()
            assert state["state"] == "ready" and "another" in state["last_error"]
    asyncio.run(scenario())


# --- ownership of an inbox ----------------------------------------------------------------------------------

def test_inbox_owner_is_the_pid_in_the_socket_name():
    assert inbox_owner_pid("/run/user/1000/cc-socks/15431.sock") == 15431
    assert inbox_owner_pid("/tmp/cc-socks-1000/7.sock") == 7
    # Any other name is owned by nobody: held back and visible, never written from a stranger.
    assert inbox_owner_pid("/run/user/1000/cc-socks/readme.sock") == -1
    assert inbox_owner_pid("/run/user/1000/cc-socks/\u00b23.sock") == -1  # isdigit() but not int()-able
    assert inbox_owner_pid("\\\\.\\pipe\\LOCAL\\cc-msg-" + "a" * 32) is None  # Windows: the token proves the sender


@posix
def test_process_ancestry_holds_this_process_and_its_parents():
    ancestry = process_ancestry()
    assert os.getpid() in ancestry and os.getppid() in ancestry
    assert process_ancestry(os.getppid()) <= ancestry


def bind_live(store, tmp_path, session, pid, live=True):
    transcript = tmp_path / f"{session}.jsonl"
    transcript.touch()
    address = f"{tmp_path}/cc-socks/{pid}.sock"
    store.record({"hook_event_name": "SessionStart", "session_id": session, "transcript_path": str(transcript)},
                 {"CLAUDE_CODE_MESSAGING_SOCKET": address, "CLAUDE_CODE_MESSAGING_TOKEN": "token",
                  "CLAUDE_CODE_SESSION_ID": session})
    return address


@posix
def test_a_process_owns_the_live_conversations_on_its_own_inbox(tmp_path):
    store = BindingStore(tmp_path / "bindings.db")
    mine = os.getppid()
    bind_live(store, tmp_path, A, mine)
    bind_live(store, tmp_path, B, 2 ** 22 + 1)  # another Claude Code process
    assert store.owned_sessions({os.getpid(), mine}) == [A]
    assert store.owned_sessions({os.getpid()}) == []
    # After /clear or /resume in the same process the earlier conversation is no longer live there.
    bind_live(store, tmp_path, "22222222-3333-4444-5555-666666666666", mine)
    assert store.owned_sessions({os.getpid(), mine}) == ["22222222-3333-4444-5555-666666666666"]


def test_windows_pipes_are_owned_by_any_process(tmp_path, monkeypatch):
    monkeypatch.setattr(cd, "valid_inbox", lambda inbox: True)
    store = BindingStore(tmp_path / "bindings.db")
    transcript = tmp_path / f"{A}.jsonl"
    transcript.touch()
    store.record({"hook_event_name": "SessionStart", "session_id": A, "transcript_path": str(transcript)},
                 {"CLAUDE_CODE_MESSAGING_SOCKET": "\\\\.\\pipe\\LOCAL\\cc-msg-" + "b" * 32,
                  "CLAUDE_CODE_MESSAGING_TOKEN": "token", "CLAUDE_CODE_SESSION_ID": A})
    assert store.owned_sessions({os.getpid()}) == [A]


@posix
def test_an_unrecognized_socket_name_is_owned_by_nobody(tmp_path):
    store = BindingStore(tmp_path / "bindings.db")
    bind_live(store, tmp_path, A, os.getppid())
    (tmp_path / f"{B}.jsonl").touch()
    store.record({"hook_event_name": "SessionStart", "session_id": B, "transcript_path": str(tmp_path / f"{B}.jsonl")},
                 {"CLAUDE_CODE_MESSAGING_SOCKET": f"{tmp_path}/cc-socks/renamed.sock",
                  "CLAUDE_CODE_MESSAGING_TOKEN": "token", "CLAUDE_CODE_SESSION_ID": B})
    assert store.owned_sessions({os.getpid(), os.getppid()}) == [A]  # and one odd row does not stop the rest


def _admission_case(tmp_path, owner_pid, ancestry):
    store = BindingStore(tmp_path / "bindings.db")
    bind_live(store, tmp_path, A, owner_pid)
    admit = cd.ClaudeAdmission(store, ancestry=lambda: ancestry)
    answer = {"id": "q1", "status": "answered", "session_id": A, "title": "T", "questions": [], "answer": {"answers": []}}
    return store, admit, answer, {"client": "claude-code", "session_id": A, "inbox_id": "inbox-1"}


@posix
def test_admission_refuses_an_inbox_that_belongs_to_another_process(tmp_path):
    """The row can change (a /resume in another process) between the claim and the write."""
    store, admit, q, route = _admission_case(tmp_path, 4194999, {os.getpid(), os.getppid()})
    with pytest.raises(cd.DeliveryError, match="another Claude Code process"):
        admit(q, route)
    assert store.sent("inbox-1", "q1") is None  # no send was reserved, so no attempt was spent


@posix
def test_admission_writes_to_the_inbox_of_its_own_process(tmp_path):
    store, admit, q, route = _admission_case(tmp_path, os.getppid(), {os.getpid(), os.getppid()})
    with pytest.raises(cd.DeliveryError, match="inbox is not open"):  # past the ownership check; no socket exists here
        admit(q, route)
