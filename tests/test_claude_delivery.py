import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from multiprocessing.connection import Listener

import pytest

from aqua import claude_delivery as cd
from aqua.claude_delivery import BindingStore, ClaudeAdmission, message_id, origin, transcript_outcome
from aqua.delivery_clients import DeliveryError, DeliveryFailed, notification

windows = pytest.mark.skipif(os.name != "nt", reason="Claude Code's Windows inbox is a named pipe")

SESSION = "0de957e1-0e16-4135-97a8-659a3d907173"
OTHER = "11111111-2222-3333-4444-555555555555"


_SOCKET_FOLDERS = []


def inbox():
    """A fresh inbox address: a named pipe on Windows, a Unix socket path (short: sun_path holds ~107 bytes) elsewhere."""
    if os.name == "nt":
        return "\\\\.\\pipe\\LOCAL\\cc-msg-" + uuid.uuid4().hex
    folder = tempfile.mkdtemp(prefix="aq")
    _SOCKET_FOLDERS.append(folder)
    return os.path.join(folder, "cc-msg-" + uuid.uuid4().hex[:8] + ".sock")


def foreign_address():
    return r"\\.\pipe\other" if os.name == "nt" else "/run/other"  # not an inbox address on its platform


@pytest.fixture(autouse=True)
def _remove_socket_folders():
    yield
    while _SOCKET_FOLDERS:
        shutil.rmtree(_SOCKET_FOLDERS.pop(), ignore_errors=True)


def bind(store, tmp_path, session=SESSION, call="toolu_a", address=None, event="PreToolUse", env_session=None):
    transcript = tmp_path / f"{session}.jsonl"
    transcript.touch()
    address = address or inbox()
    store.record({"hook_event_name": event, "session_id": session, "transcript_path": str(transcript),
                  "tool_use_id": call}, {"CLAUDE_CODE_MESSAGING_SOCKET": address,
                                         "CLAUDE_CODE_MESSAGING_TOKEN": "token-" + session[:4],
                                         "CLAUDE_CODE_SESSION_ID": env_session or session})
    return transcript, address


# The records Claude Code 2.1.308 writes (observed 2026-10-23 20:05-20:35 ET in a desktop conversation).
def write(transcript, record, at=None):
    stamp = datetime.fromtimestamp(time.time() if at is None else at, timezone.utc)
    record = {"timestamp": stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z"), **record}
    with open(transcript, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, separators=(",", ":")) + "\n")


def enqueued(transcript, session, text):
    write(transcript, {"type": "queue-operation", "operation": "enqueue", "sessionId": session, "content": text})


def read_mid_turn(transcript, session, mid):
    write(transcript, {"type": "attachment", "sessionId": session, "uuid": str(uuid.uuid4()),
                       "attachment": {"type": "queued_command", "source_uuid": mid,
                                      "origin": {"kind": "peer", "from": "Aqua", "selfSent": True}}})


def read_idle(transcript, session, mid):
    write(transcript, {"type": "queue-operation", "operation": "dequeue", "sessionId": session})
    write(transcript, {"type": "user", "sessionId": session, "uuid": mid, "origin": {"kind": "peer", "selfSent": True},
                       "message": {"role": "user", "content": "..."}})


def removed(transcript, session, mid, reason):
    write(transcript, {"type": "queue-operation", "operation": "remove", "sessionId": session, "commandUuid": mid,
                       "reason": reason})


def answered(qid="0123456789ab", session=SESSION, status="answered"):
    question = {"id": qid, "session_id": session, "status": status, "title": "T", "questions": [],
                "answer": {"answers": ["PDF"]}, "answered_at": 1.0}
    route = {"client": "claude-code", "session_id": session, "inbox_id": "inbox-a"}
    return question, route


class Receiver:
    """A server standing in for one conversation's inbox (named pipe or Unix socket). `mode` is what Claude Code records."""

    def __init__(self, address, transcript, mode="read", session=SESSION):
        self.frames, self.mode, self.transcript, self.session = [], mode, transcript, session
        self.closed = False
        if os.name == "nt":
            self.listener = Listener(address, family="AF_PIPE")
        else:
            self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.listener.bind(address)
            self.listener.listen(8)
        threading.Thread(target=self.serve, daemon=True).start()

    def receive(self):
        """One connection's bytes, or None when it never completed."""
        try:
            if os.name == "nt":
                conn = self.listener.accept()
                data = conn.recv_bytes()
            else:
                conn, _ = self.listener.accept()
                data = b""
                while chunk := conn.recv(65536):
                    data += chunk
        except (EOFError, OSError):
            return None
        conn.close()
        return data

    def serve(self):
        while True:
            try:
                data = self.receive()
            except OSError:
                return
            if data is None:
                if self.closed:
                    return
                continue
            lines = [json.loads(x) for x in data.decode().splitlines()]
            self.frames.append(lines)
            auth, msg = lines
            if auth != {"type": "auth", "token": "token-" + self.session[:4]} or msg["session_id"] != self.session:
                continue  # Claude drops these without any record
            mid, text = msg["uuid"], msg["message"]["content"]
            if self.mode == "queue-blank":  # Claude left the text out of its queue record
                write(self.transcript, {"type": "queue-operation", "operation": "enqueue", "sessionId": self.session})
            elif self.mode != "silent":
                enqueued(self.transcript, self.session, text)
            if self.mode == "read":
                read_mid_turn(self.transcript, self.session, mid)
            elif self.mode == "idle":
                read_idle(self.transcript, self.session, mid)
            elif self.mode == "cancel":
                removed(self.transcript, self.session, mid, "cleared_on_cancel")

    def close(self):
        self.closed = True
        self.listener.close()


def admission(store, **timing):
    return ClaudeAdmission(store, **{"confirm_wait": 0.6, "quiet": 0.5, "resend_gap": 0.3, **timing})


@pytest.fixture
def receiver(tmp_path):
    made = []
    def make(address, transcript, mode="read"):
        made.append(Receiver(address, transcript, mode))
        return made[-1]
    yield make
    for r in made:
        r.close()


def test_hook_binds_exact_call_and_refuses_conflicts_and_foreign_events(tmp_path):
    store = BindingStore(tmp_path / "bindings.db")
    bind(store, tmp_path)
    assert origin({"claudecode/toolUseId": "toolu_a"}, store) == SESSION
    bind(store, tmp_path, session=OTHER, call="toolu_a")  # same call ID claimed by another conversation
    assert origin({"claudecode/toolUseId": "toolu_a"}, store) == SESSION
    assert origin({"claudecode/toolUseId": "toolu_unknown"}, store) is None
    assert origin({}, store) is None
    assert origin({"claudecode/toolUseId": "toolu_a", "ai.opencode/sessionID": SESSION}, store) is None
    # A command in one conversation cannot bind another conversation's ID to its own inbox.
    bind(store, tmp_path, session=OTHER, call="toolu_forged", env_session=SESSION)
    assert origin({"claudecode/toolUseId": "toolu_forged"}, store) is None


OLD_SESSIONS = ("CREATE TABLE sessions (session_id TEXT PRIMARY KEY, inbox TEXT NOT NULL, token TEXT NOT NULL, "
                "transcript TEXT NOT NULL, updated_at REAL NOT NULL)")


def old_store(path):
    """A binding store as releases before the live column made it, with one conversation in it."""
    db = sqlite3.connect(path)
    db.execute(OLD_SESSIONS)
    db.execute("INSERT INTO sessions VALUES (?, 'inbox', 'token', 'transcript', 1.0)", (SESSION,))
    db.commit()
    db.close()


def test_a_store_made_before_the_live_column_is_brought_up_to_date(tmp_path):
    old_store(tmp_path / "bindings.db")
    store = BindingStore(tmp_path / "bindings.db")
    assert store.session(SESSION) == {"inbox": "inbox", "token": "token", "transcript": "transcript", "live": 1}
    assert store.caller("toolu_none") is None


def test_processes_opening_an_old_store_together_all_succeed(tmp_path):
    # The hook and the MCP server open the store at the same moment; only one may change its layout.
    code = "import sys; from pathlib import Path; from aqua.claude_delivery import BindingStore; BindingStore(Path(sys.argv[1]))"
    paths = [tmp_path / f"b{i}.db" for i in range(20)]
    for p in paths:
        old_store(p)
    runs = [subprocess.Popen([sys.executable, "-c", code, str(p)], stderr=subprocess.PIPE, text=True)
            for p in paths for _ in range(3)]
    errors = [r.communicate()[1] for r in runs if r.wait() != 0]
    assert errors == []


def test_hook_rejects_unverifiable_records(tmp_path):
    store = BindingStore(tmp_path / "bindings.db")
    env = {"CLAUDE_CODE_MESSAGING_TOKEN": "x", "CLAUDE_CODE_SESSION_ID": SESSION}
    good = str(tmp_path / f"{SESSION}.jsonl")
    for event, extra in [
        ({"transcript_path": str(tmp_path / "someone-else.jsonl"), "tool_use_id": "t1"}, {"CLAUDE_CODE_MESSAGING_SOCKET": inbox()}),
        ({"transcript_path": good, "tool_use_id": "t2"}, {"CLAUDE_CODE_MESSAGING_SOCKET": foreign_address()}),
        ({"transcript_path": good, "tool_use_id": "t3"}, {"CLAUDE_CODE_MESSAGING_SOCKET": inbox(), "CLAUDE_CODE_SESSION_ID": ""}),
    ]:
        store.record({"hook_event_name": "PreToolUse", "session_id": SESSION, **event}, {**env, **extra})
    store.record({"hook_event_name": "PreToolUse", "session_id": "not-a-session", "transcript_path": "x",
                  "tool_use_id": "t4"}, {**env, "CLAUDE_CODE_MESSAGING_SOCKET": inbox(), "CLAUDE_CODE_SESSION_ID": "not-a-session"})
    assert all(origin({"claudecode/toolUseId": t}, store) is None for t in ["t1", "t2", "t3", "t4"])


def test_a_cleared_conversation_stops_receiving_until_resumed(tmp_path, receiver):
    store = BindingStore(tmp_path / "bindings.db")
    transcript, address = bind(store, tmp_path)
    bind(store, tmp_path, session=OTHER, call=None, address=address, event="SessionStart")  # /clear in the same window
    assert store.session(SESSION)["live"] == 0 and origin({"claudecode/toolUseId": "toolu_a"}, store) is None
    r = receiver(address, transcript)
    question, route = answered()
    with pytest.raises(DeliveryError, match="not the one open"):
        admission(store)(question, route)
    assert r.frames == [] and store.sent("inbox-a", question["id"]) is None
    bind(store, tmp_path, call=None, address=address, event="SessionStart")  # /resume back
    assert store.session(OTHER)["live"] == 0
    admission(store)(question, route)
    assert len(r.frames) == 1 and store.sent("inbox-a", question["id"])["state"] == "admitted"


@pytest.mark.parametrize("mode", ["read", "idle"])


def test_admission_sends_once_and_confirms_only_when_read(tmp_path, receiver, mode):
    store = BindingStore(tmp_path / "bindings.db")
    transcript, address = bind(store, tmp_path)
    r = receiver(address, transcript, mode)
    question, route = answered()
    admission(store)(question, route)
    auth, message = r.frames[0]
    assert auth == {"type": "auth", "token": "token-0de9"}
    assert message["session_id"] == SESSION and message["uuid"] == message_id("inbox-a", question["id"])
    assert "aqua:0123456789ab" in message["message"]["content"]
    admission(store)(question, route)  # an acknowledged admission is never sent again
    assert len(r.frames) == 1


def test_queued_but_unread_is_not_admitted_and_never_resent(tmp_path, receiver):
    store = BindingStore(tmp_path / "bindings.db")
    transcript, address = bind(store, tmp_path)
    r = receiver(address, transcript, "queue")
    question, route = answered()
    with pytest.raises(DeliveryError, match="waiting for the conversation to read it"):
        admission(store)(question, route)
    time.sleep(0.7)  # longer than quiet: a queued message is still not resent
    with pytest.raises(DeliveryError, match="queued"):
        admission(store)(question, route)
    assert len(r.frames) == 1 and store.sent("inbox-a", question["id"])["state"] == "sent"
    read_mid_turn(transcript, SESSION, r.frames[0][1]["uuid"])
    admission(store)(question, route)
    assert len(r.frames) == 1 and store.sent("inbox-a", question["id"])["state"] == "admitted"


def test_a_cancelled_message_is_resent_after_the_duplicate_window(tmp_path, receiver):
    store = BindingStore(tmp_path / "bindings.db")
    transcript, address = bind(store, tmp_path)
    r = receiver(address, transcript, "cancel")
    question, route = answered()
    with pytest.raises(DeliveryError):
        admission(store)(question, route)
    with pytest.raises(DeliveryError, match="Waiting before resending"):
        admission(store, resend_gap=60)(question, route)
    assert len(r.frames) == 1
    time.sleep(0.35)
    r.mode = "read"
    admission(store)(question, route)
    assert len(r.frames) == 2 and store.sent("inbox-a", question["id"])["state"] == "admitted"


def test_silence_gets_one_resend_then_fails_visibly(tmp_path, receiver):
    store = BindingStore(tmp_path / "bindings.db")
    transcript, address = bind(store, tmp_path)
    r = receiver(address, transcript, "silent")
    question, route = answered()
    with pytest.raises(DeliveryError):
        admission(store, confirm_wait=0.1)(question, route)
    with pytest.raises(DeliveryError, match="not resending"):
        admission(store, confirm_wait=0.1)(question, route)
    assert len(r.frames) == 1
    time.sleep(0.55)
    with pytest.raises(DeliveryError):
        admission(store, confirm_wait=0.1)(question, route)
    assert len(r.frames) == 2
    time.sleep(0.55)
    with pytest.raises(DeliveryFailed, match="after 2 sends"):
        admission(store, confirm_wait=0.1)(question, route)
    assert len(r.frames) == 2


def test_closed_conversation_reserves_nothing(tmp_path):
    store = BindingStore(tmp_path / "bindings.db")
    bind(store, tmp_path)
    question, route = answered()
    with pytest.raises(DeliveryError, match="not open"):
        admission(store)(question, route)
    assert store.sent("inbox-a", question["id"]) is None


def test_changed_notification_fails_and_bad_bindings_are_refused(tmp_path, receiver):
    store = BindingStore(tmp_path / "bindings.db")
    transcript, address = bind(store, tmp_path)
    receiver(address, transcript, "queue")
    question, route = answered()
    with pytest.raises(DeliveryError):
        admission(store)(question, route)
    with pytest.raises(DeliveryFailed, match="changed"):
        admission(store)(question, {**route, "notification": "different text"})
    for q, rt in [(question, {**route, "session_id": OTHER}), (answered(status="waiting")[0], route),
                  (question, {**route, "client": "opencode"}), (question, {**route, "inbox_id": None})]:
        with pytest.raises(DeliveryError, match="mismatch"):
            admission(store)(q, rt)


def test_only_claudes_own_records_for_this_conversation_count(tmp_path):
    transcript = tmp_path / f"{SESSION}.jsonl"
    mid = message_id("inbox-a", "0123456789ab")
    payload = notification(answered()[0])
    transcript.touch()
    # Quotations by the model or a tool, near misses, and another conversation's records are not receipts.
    for record in [
        {"type": "user", "sessionId": SESSION, "uuid": str(uuid.uuid4()), "message": {"content": mid + payload}},
        {"type": "assistant", "sessionId": SESSION, "uuid": mid, "content": payload},
        {"type": "user", "sessionId": SESSION, "uuid": mid, "origin": {"kind": "human"}},
        {"type": "attachment", "sessionId": OTHER, "attachment": {"type": "queued_command", "source_uuid": mid, "origin": {"kind": "peer"}}},
        {"type": "attachment", "sessionId": SESSION, "attachment": {"type": "queued_command", "source_uuid": mid, "origin": {"kind": "human"}}},
        {"type": "attachment", "sessionId": SESSION, "attachment": {"type": "queued_command", "source_uuid": str(uuid.uuid4()), "origin": {"kind": "peer"}}},
        {"type": "attachment", "sessionId": SESSION, "attachment": {"type": "hook_additional_context", "source_uuid": mid}},
        {"type": "queue-operation", "operation": "remove", "sessionId": SESSION, "commandUuid": str(uuid.uuid4()), "reason": "absorbed_mid_turn"},
        {"type": "queue-operation", "operation": "remove", "sessionId": SESSION, "commandUuid": mid, "reason": "something_new"},
        {"type": "queue-operation", "operation": "dequeue", "sessionId": SESSION, "content": payload},
        {"type": "queue-operation", "operation": "enqueue", "sessionId": OTHER, "content": payload},
        {"type": "queue-operation", "operation": "enqueue", "sessionId": SESSION, "content": "an unrelated message"},
        # Records that name this message UUID in another field are still not about it.
        {"type": "attachment", "sessionId": SESSION, "uuid": mid, "attachment": {"type": "queued_command", "source_uuid": str(uuid.uuid4()), "origin": {"kind": "peer"}}},
        {"type": "user", "sessionId": SESSION, "uuid": str(uuid.uuid4()), "parentUuid": mid, "origin": {"kind": "peer"}},
        {"type": "queue-operation", "operation": "remove", "sessionId": SESSION, "uuid": mid, "commandUuid": str(uuid.uuid4()), "reason": "absorbed_mid_turn"},
        {"type": "queue-operation", "operation": "remove", "sessionId": SESSION, "uuid": mid, "commandUuid": str(uuid.uuid4()), "reason": "cleared_on_cancel"},
    ]:
        write(transcript, record)
    assert transcript_outcome(str(transcript), SESSION, mid, payload) == (None, None)
    enqueued(transcript, SESSION, payload)
    assert transcript_outcome(str(transcript), SESSION, mid, payload)[0] == "queued"
    removed(transcript, SESSION, mid, "dropped_by_hook")
    assert transcript_outcome(str(transcript), SESSION, mid, payload)[0] == "dropped"
    enqueued(transcript, SESSION, payload)
    assert transcript_outcome(str(transcript), SESSION, mid, payload)[0] == "queued"
    removed(transcript, SESSION, mid, "absorbed_mid_turn")
    assert transcript_outcome(str(transcript), SESSION, mid, payload)[0] == "taken-in"
    with pytest.raises(DeliveryError):
        transcript_outcome(str(transcript), OTHER, mid, payload)


@windows


def test_binding_folder_is_private_to_this_user(tmp_path):
    folder = tmp_path / "fresh" / "aqua"
    folder.parent.mkdir()
    BindingStore(folder / "claude-bindings.db")
    acl = subprocess.run(["icacls", str(folder)], capture_output=True, text=True).stdout
    entries = [line.strip() for line in acl.splitlines()[:-2] if line.strip()]
    assert len(entries) == 1 and "(I)" not in entries[0] and "(F)" in entries[0]


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")


def test_binding_folder_is_owner_only_on_posix(tmp_path):
    folder = tmp_path / "old" / "aqua"
    folder.mkdir(parents=True, mode=0o755)
    BindingStore(folder / "claude-bindings.db")
    assert (folder.stat().st_mode & 0o777) == 0o700


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX") or os.name == "nt", reason="Unix-socket inbox")


def test_posix_inbox_is_a_unix_socket(tmp_path):
    address = str(tmp_path / "inbox.sock")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(address)
    server.listen(1)
    got = []
    def serve():
        conn, _ = server.accept()
        got.append(conn.recv(65536))
        conn.close()
    threading.Thread(target=serve, daemon=True).start()
    box = cd._Inbox(address)
    box.write(b"frame\n")
    box.close()
    time.sleep(0.2)
    assert got == [b"frame\n"]


def test_a_queue_record_without_text_is_ours_and_never_resent(tmp_path, receiver):
    store = BindingStore(tmp_path / "bindings.db")
    transcript, address = bind(store, tmp_path)
    r = receiver(address, transcript, "queue-blank")
    question, route = answered()
    with pytest.raises(DeliveryError, match="waiting for the conversation to read it"):
        admission(store)(question, route)
    time.sleep(0.7)  # longer than quiet
    with pytest.raises(DeliveryError, match="queued"):
        admission(store)(question, route)
    assert len(r.frames) == 1


def test_queue_and_drop_records_count_only_from_the_latest_send(tmp_path):
    transcript = tmp_path / f"{SESSION}.jsonl"
    mid = message_id("inbox-a", "0123456789ab")
    payload = notification(answered()[0])
    now = time.time()
    write(transcript, {"type": "queue-operation", "operation": "enqueue", "sessionId": SESSION, "content": payload}, at=now - 60)
    write(transcript, {"type": "queue-operation", "operation": "remove", "sessionId": SESSION, "commandUuid": mid,
                       "reason": "cleared_on_cancel"}, at=now - 59)
    assert transcript_outcome(str(transcript), SESSION, mid, payload)[0] == "dropped"
    assert transcript_outcome(str(transcript), SESSION, mid, payload, since=now) == (None, None)
    read_mid_turn(transcript, SESSION, mid)  # a read counts whenever it was written
    assert transcript_outcome(str(transcript), SESSION, mid, payload, since=now + 3600)[0] == "taken-in"


def test_an_earlier_sends_cancel_does_not_fail_the_resend(tmp_path, receiver):
    store = BindingStore(tmp_path / "bindings.db")
    transcript, address = bind(store, tmp_path)
    r = receiver(address, transcript, "cancel")
    question, route = answered()
    with pytest.raises(DeliveryError):
        admission(store)(question, route)
    time.sleep(2.5)  # past the clock slack, so send 1's records are older than send 2
    r.mode = "silent"
    with pytest.raises(DeliveryError):
        admission(store, confirm_wait=0.1)(question, route)
    assert len(r.frames) == 2
    with pytest.raises(DeliveryError, match="not resending"):
        admission(store, quiet=60)(question, route)


def test_an_answer_queued_past_any_turn_fails_visibly(tmp_path, receiver):
    store = BindingStore(tmp_path / "bindings.db")
    transcript, address = bind(store, tmp_path)
    receiver(address, transcript, "queue")
    question, route = answered()
    with pytest.raises(DeliveryError):
        admission(store)(question, route)
    with pytest.raises(DeliveryError, match="queued"):
        admission(store, queued_limit=60)(question, route)
    time.sleep(0.4)
    with pytest.raises(DeliveryFailed, match="queued without reading"):
        admission(store, queued_limit=0.3)(question, route)


def test_a_receiver_that_never_reads_cannot_stall_the_worker(tmp_path):
    address = inbox()
    held = []
    if os.name == "nt":
        listener = Listener(address, family="AF_PIPE")
        threading.Thread(target=lambda: held.append(listener.accept()), daemon=True).start()
    else:
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(address)
        listener.listen(1)
        threading.Thread(target=lambda: held.append(listener.accept()), daemon=True).start()  # accepts, never reads
    box = cd._Inbox(address)
    started = time.monotonic()
    with pytest.raises(OSError):
        box.write(b"x" * (4 << 20), timeout=0.5)
    closer = threading.Thread(target=box.close, daemon=True)  # a hung close fails the test instead of hanging it
    closer.start()
    closer.join(2)
    assert not closer.is_alive() and time.monotonic() - started < 3
    listener.close()


def test_send_numbers_are_claimed_once(tmp_path):
    store = BindingStore(tmp_path / "bindings.db")
    assert store.reserve("inbox-a", "q", "d", 1)
    assert not store.reserve("inbox-a", "q", "d", 1)
    assert not store.reserve("inbox-a", "q", "d", 3)
    assert store.reserve("inbox-a", "q", "d", 2)
    assert store.sent("inbox-a", "q")["attempt"] == 2


def test_old_calls_and_sessions_are_pruned(tmp_path):
    store = BindingStore(tmp_path / "bindings.db")
    bind(store, tmp_path, call="toolu_old")
    with store.connect() as db:
        db.execute("UPDATE calls SET recorded_at = recorded_at - 8 * 86400")
        db.execute("UPDATE sessions SET updated_at = updated_at - 31 * 86400")
    store.record({"hook_event_name": "PreToolUse", "session_id": OTHER, "transcript_path": "x", "tool_use_id": "t"},
                 {"CLAUDE_CODE_SESSION_ID": OTHER})
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM calls WHERE tool_use_id = 'toolu_old'").fetchone()[0] == 0
    assert store.session(SESSION) is None


@windows


def test_a_folder_made_by_an_earlier_version_is_made_private(tmp_path):
    folder = tmp_path / "old" / "aqua"
    folder.mkdir(parents=True)
    (folder / "claude-bindings.db").write_bytes(b"")
    BindingStore(folder / "claude-bindings.db")
    acl = subprocess.run(["icacls", str(folder)], capture_output=True, text=True).stdout
    entries = [line.strip() for line in acl.splitlines()[:-2] if line.strip()]
    assert len(entries) == 1 and "(I)" not in entries[0] and (folder / ".private").exists()
    db_acl = subprocess.run(["icacls", str(folder / "claude-bindings.db")], capture_output=True, text=True).stdout
    assert len([line for line in db_acl.splitlines()[:-2] if line.strip()]) == 1


PEER_PREAMBLE = "Another Claude session sent a message:\n"


@pytest.mark.parametrize("record", [
    # Claude Code 2.1.32x+: the peer user record gets Claude's own UUID; sender and question line identify it.
    lambda payload: {"type": "user", "sessionId": SESSION, "uuid": str(uuid.uuid4()), "isMeta": True,
                     "origin": {"kind": "peer", "from": "Aqua", "selfSent": True},
                     "message": {"role": "user", "content": PEER_PREAMBLE + payload + "\n\nThis came from another..."}},
    lambda payload: {"type": "attachment", "sessionId": SESSION, "attachment": {
        "type": "queued_command", "prompt": payload, "source_uuid": str(uuid.uuid4()),
        "origin": {"kind": "peer", "from": "Aqua"}}},
])


def test_aquas_peer_message_counts_under_claudes_own_uuid(tmp_path, record):
    transcript = tmp_path / f"{SESSION}.jsonl"
    payload = notification(answered()[0])
    transcript.touch()
    write(transcript, record(payload))
    assert transcript_outcome(str(transcript), SESSION, message_id("inbox-a", "0123456789ab"), payload)[0] == "taken-in"


@pytest.mark.parametrize("record", [
    # Another session quoting the line, a human pasting it, the model or a tool repeating it, another conversation,
    # and Aqua's message about a different question are not receipts.
    lambda p: {"type": "user", "sessionId": SESSION, "origin": {"kind": "peer", "from": "Some other session"},
               "message": {"content": PEER_PREAMBLE + p}},
    lambda p: {"type": "user", "sessionId": SESSION, "origin": {"kind": "human"}, "message": {"content": p}},
    lambda p: {"type": "user", "sessionId": SESSION, "message": {"content": [{"type": "tool_result", "content": p}]}},
    lambda p: {"type": "assistant", "sessionId": SESSION, "message": {"content": p}},
    lambda p: {"type": "user", "sessionId": OTHER, "origin": {"kind": "peer", "from": "Aqua"},
               "message": {"content": PEER_PREAMBLE + p}},
    lambda p: {"type": "user", "sessionId": SESSION, "origin": {"kind": "peer", "from": "Aqua"},
               "message": {"content": PEER_PREAMBLE + p.replace("0123456789ab", "ba9876543210")}},
    lambda p: {"type": "user", "sessionId": SESSION, "origin": {"kind": "peer", "from": "Aqua"},
               "message": {"content": "Earlier I saw:\nsomething\n" + p}},
])


def test_others_quoting_the_line_are_not_receipts(tmp_path, record):
    transcript = tmp_path / f"{SESSION}.jsonl"
    payload = notification(answered()[0])
    transcript.touch()
    write(transcript, record(payload))
    assert transcript_outcome(str(transcript), SESSION, message_id("inbox-a", "0123456789ab"), payload) == (None, None)


@pytest.mark.parametrize("reason", ["dropped_by_hook", "cleared_on_cancel"])


def test_a_drop_under_claudes_own_uuid_is_seen(tmp_path, reason):
    transcript = tmp_path / f"{SESSION}.jsonl"
    payload = notification(answered()[0])
    transcript.touch()
    enqueued(transcript, SESSION, payload)
    write(transcript, {"type": "queue-operation", "operation": "remove", "sessionId": SESSION, "content": payload,
                       "reason": reason, "commandUuid": str(uuid.uuid4()), "deliveryId": str(uuid.uuid4())})
    assert transcript_outcome(str(transcript), SESSION, message_id("inbox-a", "0123456789ab"), payload)[0] == "dropped"


@pytest.mark.parametrize("title", ['Zoë\'s "plan"', "天文 数据", "back\\slash"])


def test_a_marker_with_quotes_or_non_ascii_is_found(tmp_path, title):
    transcript = tmp_path / f"{SESSION}.jsonl"
    payload = f"Answer: Aqua notification [aqua:0123456789ab] {title}\nAnswered."
    transcript.touch()
    write(transcript, {"type": "user", "sessionId": SESSION, "uuid": str(uuid.uuid4()),
                       "origin": {"kind": "peer", "from": "Aqua"}, "message": {"content": PEER_PREAMBLE + payload}})
    assert transcript_outcome(str(transcript), SESSION, message_id("inbox-a", "0123456789ab"), payload)[0] == "taken-in"
