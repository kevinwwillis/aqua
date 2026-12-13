"""Claude Code delivery through the session's documented inbox socket (named pipe on Windows).

A PreToolUse/SessionStart hook records which conversation made each Aqua tool call, and that
conversation's inbox address and own-child token. The MCP server resolves its caller from the
executor's `claudecode/toolUseId` metadata, never from inherited environment: an MCP child can
outlive a conversation switch. The receiver sends no acknowledgment, so the outcome is read from the
conversation's own transcript (records Claude Code 2.1.308 writes, observed 2026-10-23):

- `enqueue`: accepted into the queue, not yet read; a cancel can still remove it. It carries no UUID, and
  Claude leaves out or rewrites its text in some configurations, so any `enqueue` written after the send
  whose text is ours or missing counts as ours: guessing "queued" wrongly only delays, a duplicate cannot.
- read ("taken in"): a `queued_command` attachment or a `user` record carrying the message UUID, or a
  `remove` with reason `absorbed_mid_turn`. Only this acknowledges admission.
- dropped: a `remove` of the UUID with reason `cleared_on_cancel` or `dropped_by_hook`.

Queue and drop records count only from the latest send on, so an earlier send's cancel is not read as the
latest's. A send is repeated only on proof it was dropped, or when Claude recorded nothing at all for longer
than it ever takes to write `enqueue`. After two sends, or when an answer stays queued longer than any turn
runs (Claude's queue lives in memory and dies with the process), the delivery fails visibly instead of looping.

Residual risk: the hook trusts `CLAUDE_CODE_SESSION_ID` from its environment, which a command the model runs
can set, so a deliberate forgery can bind another conversation's ID to its own inbox. Nothing the model cannot
set is available to check against.

Standard library only: the hook runs before every Aqua tool call.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .delivery_clients import DeliveryError, DeliveryFailed, DeliverySent, notification

CLIENT = "claude-code"
META_KEY = "claudecode/toolUseId"
_WINDOWS_INBOX = re.compile(r"^\\\\\.\\pipe\\LOCAL\\cc-msg-[0-9a-f]{32}$", re.IGNORECASE)
_SESSION = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_DROPPED = {"cleared_on_cancel", "dropped_by_hook"}
MAX_SENDS = 2
_CLOCK_SLACK = 2.0  # seconds between this machine's clock and Claude's record timestamps


def default_store() -> Path:
    base = os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "state"
    return Path(base) / "aqua" / "claude-bindings.db"


def _private_folder(folder: Path) -> None:
    """The store holds inbox tokens, which let a writer inject text into a conversation: owner-only access.

    Applied until it has succeeded once, including to a folder an earlier version created, and recorded by a
    marker written only after success, so a failed attempt is retried instead of silently left open.
    """
    folder.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        folder.chmod(0o700)
        return
    marker = folder / ".private"
    if marker.exists():
        return
    hidden = {"capture_output": True, "text": True, "creationflags": subprocess.CREATE_NO_WINDOW, "check": False}
    try:
        # The account's SID, not its short name: names from the environment do not always resolve.
        who = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], **hidden)
        sid = who.stdout.strip().rsplit(",", 1)[-1].strip('"')
        if who.returncode != 0 or not sid.startswith("S-1-"):
            raise DeliveryError("Could not identify this user to restrict the Claude binding folder")
        # Files SQLite creates here (database, journal) inherit this ACL instead of the parent's; files already
        # here hold only inherited entries, which Windows recomputes from it.
        acl = subprocess.run(["icacls", str(folder), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F"], **hidden)
        if acl.returncode != 0:
            raise DeliveryError("Could not restrict the Claude binding folder to this user")
    except OSError:
        raise DeliveryError("Could not restrict the Claude binding folder to this user") from None
    marker.touch()


class BindingStore:
    def __init__(self, path: Path):
        if not path.is_absolute():
            raise DeliveryError("Claude binding store must use an absolute path")
        _private_folder(path.parent)
        self.path = path
        with self.connect() as db:
            # One process at a time brings the layout up to date: the hook and the MCP server open it together.
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS calls (tool_use_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, "
                       "recorded_at REAL NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS sessions (session_id TEXT PRIMARY KEY, inbox TEXT NOT NULL, "
                       "token TEXT NOT NULL, transcript TEXT NOT NULL, updated_at REAL NOT NULL, "
                       "live INTEGER NOT NULL DEFAULT 1)")
            # A store made before the live column existed keeps its table: add the column to it.
            if "live" not in {r[1] for r in db.execute("PRAGMA table_info(sessions)")}:
                db.execute("ALTER TABLE sessions ADD COLUMN live INTEGER NOT NULL DEFAULT 1")
            db.execute("CREATE TABLE IF NOT EXISTS sends (inbox_id TEXT, question TEXT, digest TEXT NOT NULL, "
                       "attempt INTEGER NOT NULL, sent_at REAL NOT NULL, state TEXT NOT NULL, receipt TEXT, "
                       "PRIMARY KEY (inbox_id, question))")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def record(self, event: dict, environ: dict) -> None:
        session, transcript = event.get("session_id"), event.get("transcript_path")
        inbox, token = environ.get("CLAUDE_CODE_MESSAGING_SOCKET", ""), environ.get("CLAUDE_CODE_MESSAGING_TOKEN", "")
        # The event must describe the conversation this hook process belongs to: a command run by the model
        # cannot bind another conversation to its own inbox.
        if (not isinstance(session, str) or not _SESSION.match(session)
                or environ.get("CLAUDE_CODE_SESSION_ID") != session):
            return
        now = time.time()
        with self.connect() as db:
            if valid_inbox(inbox) and token and isinstance(transcript, str) and _transcript_matches(transcript, session):
                db.execute("INSERT INTO sessions (session_id, inbox, token, transcript, updated_at, live) "
                           "VALUES (?,?,?,?,?,1) ON CONFLICT(session_id) DO UPDATE SET "
                           "inbox=excluded.inbox, token=excluded.token, transcript=excluded.transcript, "
                           "updated_at=excluded.updated_at, live=1", (session, inbox, token, transcript, now))
                # One inbox serves one conversation at a time: after /clear or /resume the earlier one stops
                # receiving (Claude drops a message naming another session), until it is resumed again.
                db.execute("UPDATE sessions SET live=0 WHERE inbox=? AND session_id<>?", (inbox, session))
            call = event.get("tool_use_id")
            if event.get("hook_event_name") == "PreToolUse" and isinstance(call, str) and call:
                # A tool-use ID names exactly one call; a conflicting second record is refused, not overwritten.
                db.execute("INSERT OR IGNORE INTO calls (tool_use_id, session_id, recorded_at) VALUES (?,?,?)",
                           (call, session, now))
            db.execute("DELETE FROM calls WHERE recorded_at < ?", (now - 7 * 86400,))
            db.execute("DELETE FROM sessions WHERE updated_at < ?", (now - 30 * 86400,))

    def owned_sessions(self, ancestry: set[int]) -> list[str]:
        """The live conversations whose inbox belongs to a Claude Code process in `ancestry`.

        A process may write a conversation's answer only from inside that conversation's own Claude Code process:
        a session in bypassPermissions mode holds any other sender's message for approval, and the desktop app
        cannot show the approval, so the message is dropped without a trace.
        """
        with self.connect() as db:
            rows = db.execute("SELECT session_id, inbox FROM sessions WHERE live = 1 ORDER BY updated_at").fetchall()
        return [s for s, inbox in rows if (owner := inbox_owner_pid(inbox)) is None or owner in ancestry]

    def caller(self, tool_use_id: str) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT c.session_id FROM calls c JOIN sessions s USING (session_id) "
                             "WHERE c.tool_use_id = ? AND s.live = 1", (tool_use_id,)).fetchone()
        return row[0] if row else None

    def session(self, session_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT inbox, token, transcript, live FROM sessions WHERE session_id = ?",
                             (session_id,)).fetchone()
        return dict(zip(("inbox", "token", "transcript", "live"), row)) if row else None

    def sent(self, inbox_id: str, question: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT digest, attempt, sent_at, state FROM sends WHERE inbox_id=? AND question=?",
                             (inbox_id, question)).fetchone()
        return dict(zip(("digest", "attempt", "sent_at", "state"), row)) if row else None

    def reserve(self, inbox_id: str, question: str, digest: str, attempt: int) -> bool:
        """Claim send number `attempt`; False when another worker already claimed it."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT attempt FROM sends WHERE inbox_id=? AND question=?", (inbox_id, question)).fetchone()
            if (row[0] if row else 0) != attempt - 1:
                return False
            db.execute("INSERT INTO sends (inbox_id, question, digest, attempt, sent_at, state, receipt) "
                       "VALUES (?,?,?,?,?, 'sent', NULL) ON CONFLICT(inbox_id, question) DO UPDATE "
                       "SET attempt=excluded.attempt, sent_at=excluded.sent_at, state='sent'",
                       (inbox_id, question, digest, attempt, time.time()))
        return True

    def admitted(self, inbox_id: str, question: str, digest: str, receipt: dict) -> None:
        with self.connect() as db:
            db.execute("INSERT INTO sends (inbox_id, question, digest, attempt, sent_at, state, receipt) "
                       "VALUES (?,?,?,0,?, 'admitted', ?) ON CONFLICT(inbox_id, question) DO UPDATE "
                       "SET state='admitted', receipt=excluded.receipt",
                       (inbox_id, question, digest, time.time(), json.dumps(receipt, sort_keys=True)))


def inbox_owner_pid(inbox: str) -> int | None:
    """The Claude Code process that owns an inbox: its socket is `<pid>.sock` on macOS and Linux.

    None for a Windows pipe, whose name carries no pid; there the session's token proves the sender.
    -1 for any other name: no process owns it, so it is held back rather than written from a stranger.
    """
    if _WINDOWS_INBOX.match(inbox):
        return None
    stem = Path(inbox).stem if inbox.endswith(".sock") else ""
    return int(stem) if stem.isascii() and stem.isdigit() else -1


def process_ancestry(pid: int | None = None) -> set[int]:
    """`pid` (default: this process) and all its parents, up to the first one that cannot be read."""
    pid = os.getpid() if pid is None else pid
    chain = set()
    while pid > 0 and pid not in chain:
        chain.add(pid)
        try:
            with open(f"/proc/{pid}/stat", "rb") as f:
                pid = int(f.read().rsplit(b")", 1)[1].split()[1])  # the field after the state letter is the parent
        except (OSError, ValueError, IndexError):
            try:
                out = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True,
                                     timeout=5, check=False).stdout
                pid = int(out.strip() or 0)
            except (OSError, ValueError, subprocess.SubprocessError):
                break
    return chain


def cached_ancestry(ttl: float = 30.0):
    """process_ancestry() as a function, recomputed at most every `ttl` seconds (a parent changes only if it dies)."""
    box = {"at": float("-inf"), "pids": set()}

    def get() -> set[int]:
        if time.monotonic() - box["at"] >= ttl:
            box["pids"], box["at"] = process_ancestry(), time.monotonic()
        return box["pids"]
    return get


def valid_inbox(inbox: str) -> bool:
    if os.name == "nt":
        return bool(_WINDOWS_INBOX.match(inbox))
    return inbox.endswith(".sock") and Path(inbox).is_absolute()


def _transcript_matches(transcript: str, session: str) -> bool:
    path = Path(transcript)
    return path.is_absolute() and path.name == f"{session}.jsonl"


def origin(metadata: dict, store: BindingStore) -> str | None:
    """The calling conversation, from the executor's tool-use ID and the hook's record of that exact call."""
    call = metadata.get(META_KEY)
    foreign = ("ai.opencode/sessionID", "openai/threadId", "x-codex-turn-metadata", "thread_id", "threadId")
    if not isinstance(call, str) or not call.strip() or any(key in metadata for key in foreign):
        return None
    return store.caller(call)


def message_id(inbox_id: str, question_id: str) -> str:
    # Stable per question, so a transcript record identifies this notification and no other.
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"aqua:{inbox_id}:{question_id}"))


def _record_time(record: dict) -> float:
    try:
        return datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).timestamp()
    except (KeyError, AttributeError, TypeError, ValueError):
        return 0.0


def transcript_outcome(transcript: str, session: str, mid: str, payload: str,
                       since: float | None = None) -> tuple[str | None, dict | None]:
    """("taken-in" | "dropped" | "queued" | None, receipt), from Claude Code's own records, in file order.

    Quoted text is never evidence: only queue-operation, attachment and peer user records of this
    conversation count, matched by the message UUID (or, for `enqueue`, which has none, its text). A read
    counts whenever it was written; queue and drop records count only from `since` (the latest send) on.

    Claude Code 2.1.32x and later record a peer message under a UUID of their own, not the one sent, so a
    peer record whose sender is Aqua also counts when it carries this notification's first line (which names
    the question). Only Aqua's own process can send as Aqua into this conversation, so that is not quoted text.
    """
    if not _transcript_matches(transcript, session):
        raise DeliveryError("Claude transcript does not belong to the bound conversation")
    marker = payload.split("\n", 1)[0]
    try:
        with Path(transcript).open("rb") as f:
            # the line as it appears inside a JSON string, raw UTF-8 or \u-escaped
            tags = {json.dumps(marker, ensure_ascii=False)[1:-1].encode(), json.dumps(marker)[1:-1].encode()}
            lines = [line for line in f
                     if mid.encode() in line or b'"enqueue"' in line or any(t in line for t in tags)]
    except OSError:
        return None, None
    state = None
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict) or r.get("sessionId") != session:
            continue
        kind, op, a = r.get("type"), r.get("operation"), r.get("attachment")
        peer = lambda o: isinstance(o, dict) and o.get("kind") == "peer"  # noqa: E731
        aqua = lambda o: peer(o) and o.get("from") == "Aqua"  # noqa: E731
        queued_command = kind == "attachment" and isinstance(a, dict) and a.get("type") == "queued_command"
        message = r.get("message") if isinstance(r.get("message"), dict) else {}
        text = message.get("content") if isinstance(message.get("content"), str) else ""
        if ((queued_command and a.get("source_uuid") == mid and peer(a.get("origin")))
                or (kind == "user" and r.get("uuid") == mid and peer(r.get("origin")))
                or (queued_command and aqua(a.get("origin")) and isinstance(a.get("prompt"), str)
                    and a["prompt"].split("\n", 1)[0] == marker)
                or (kind == "user" and aqua(r.get("origin")) and marker in text.split("\n")[:2])
                or (kind == "queue-operation" and op == "remove" and r.get("commandUuid") == mid
                    and r.get("reason") == "absorbed_mid_turn")):
            return "taken-in", {"source": "claude-transcript", "session": session, "record": kind,
                                "at": r.get("timestamp")}
        if kind != "queue-operation" or (since is not None and _record_time(r) < since - _CLOCK_SLACK):
            continue
        content = r.get("content")
        # Claude Code 2.1.32x+ names a dropped command by its own UUID; its content's first line is the marker.
        # A false match here only costs a resend, never a lost answer.
        first = content.split("\n", 1)[0] if isinstance(content, str) else None
        if op == "remove" and (r.get("commandUuid") == mid or first == marker) and r.get("reason") in _DROPPED:
            state = "dropped"
        elif op == "enqueue" and (content is None or (isinstance(content, str) and marker in content)):
            state = "queued"
    return state, None


class _Inbox:
    """One connection to a conversation's inbox; connecting proves it is open before anything is claimed.

    Once `write` starts, the writer thread owns the connection and closes it: on Windows, closing a pipe
    handle blocks while a synchronous write on it is still pending.
    """

    def __init__(self, address: str):
        if os.name == "nt":
            self.conn = open(address, "wb", buffering=0)
            self.send = self.conn.write
        else:
            self.conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.conn.settimeout(10)
            self.conn.connect(address)
            self.send = self.conn.sendall

    def write(self, data: bytes, timeout: float = 10.0) -> None:
        # A hung receiver must not stall the delivery worker's only thread.
        failure = []
        def run():
            try:
                self.send(data)
            except OSError as exc:
                failure.append(exc)
            finally:
                self._close()
        self.writer = threading.Thread(target=run, daemon=True)
        self.writer.start()
        self.writer.join(timeout)
        if self.writer.is_alive() or failure:
            raise OSError("inbox write did not complete")

    def close(self) -> None:
        if getattr(self, "writer", None) is None:
            self._close()

    def _close(self) -> None:
        try:
            self.conn.close()
        except OSError:
            pass


class ClaudeAdmission:
    def __init__(self, store: BindingStore, confirm_wait: float = 8.0, quiet: float = 120.0, resend_gap: float = 35.0,
                 queued_limit: float = 6 * 3600.0, ancestry=None):
        # quiet: Claude writes `enqueue` within a second of accepting a message, so silence this long means it was
        # not accepted. resend_gap: Claude drops an identical message repeated within 30 s. queued_limit: a queued
        # message is read at the next tool call or turn end, so one unread after this died with its process.
        self.store, self.confirm_wait, self.quiet, self.resend_gap = store, confirm_wait, quiet, resend_gap
        self.queued_limit = queued_limit
        # ancestry(): this process and its parents. When given, an answer is written only to an inbox that belongs
        # to one of them: Claude Code silently drops a message from any other process in bypassPermissions mode.
        self.ancestry = ancestry

    def __call__(self, question: dict, route: dict) -> None:
        try:
            self._admit(question, route)
        except DeliveryFailed:
            raise
        except DeliveryError as e:
            # A retry after a send: the message may be in Claude's queue, so the server must not drop it as unsent.
            if route.get("inbox_id") and self.store.sent(route["inbox_id"], question["id"]):
                raise DeliverySent(str(e)) from None
            raise

    def _admit(self, question: dict, route: dict) -> None:
        target, qid, inbox_id = route["session_id"], question["id"], route.get("inbox_id")
        if (route["client"] != CLIENT or question.get("session_id") != target
                or question["status"] not in ("answered", "withdrawn", "notice") or not inbox_id):
            raise DeliveryError("Claude recipient or outcome binding mismatch")
        if question["status"] == "notice" and not route.get("notification"):
            raise DeliveryError("Notice without its saved message")
        payload = route.get("notification") or notification(question)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        mid = message_id(inbox_id, qid)
        sent = self.store.sent(inbox_id, qid)
        if sent and sent["digest"] != digest:
            raise DeliveryFailed("Saved Aqua notification changed after a Claude send")
        if sent and sent["state"] == "admitted":
            return
        bound = self.store.session(target)
        if not bound:
            raise DeliveryError("No recorded inbox for the originating Claude conversation")
        outcome, receipt = transcript_outcome(bound["transcript"], target, mid, payload,
                                              since=sent["sent_at"] if sent else None)
        if outcome == "taken-in":
            self.store.admitted(inbox_id, qid, digest, receipt)
            return
        attempt = 1
        if sent:
            elapsed = time.time() - sent["sent_at"]
            if outcome == "queued":
                if elapsed >= self.queued_limit:
                    raise DeliveryFailed("Claude kept the answer queued without reading it; its conversation "
                                         "process likely ended")
                raise DeliveryError("Claude queued the answer; waiting for the conversation to read it")
            if outcome != "dropped" and elapsed < self.quiet:
                raise DeliveryError("Claude has not recorded the sent answer yet; not resending")
            if sent["attempt"] >= MAX_SENDS:
                raise DeliveryFailed(f"Claude did not take the answer in after {MAX_SENDS} sends "
                                     f"({'removed from its queue' if outcome == 'dropped' else 'no record of it'})")
            if elapsed < self.resend_gap:
                raise DeliveryError("Waiting before resending an answer Claude did not take in")
            attempt = sent["attempt"] + 1
        if not bound["live"]:
            raise DeliveryError("Originating Claude conversation is not the one open in its window; will deliver when resumed")
        if self.ancestry is not None:
            owner = inbox_owner_pid(bound["inbox"])  # the row just read, the very inbox about to be written
            if owner is not None and owner not in self.ancestry():
                raise DeliveryError("The conversation's inbox belongs to another Claude Code process; "
                                    "not written from here")
        try:
            inbox = _Inbox(bound["inbox"])
        except OSError:
            raise DeliveryError("Originating Claude conversation's inbox is not open; will retry") from None
        started = time.time()
        try:
            if not self.store.reserve(inbox_id, qid, digest, attempt):
                raise DeliveryError("Another Aqua worker is sending this answer")
            frame = (json.dumps({"type": "auth", "token": bound["token"]}) + "\n"
                     + json.dumps({"type": "user", "session_id": target, "uuid": mid, "from": "Aqua",
                                   "message": {"role": "user", "content": payload}}, ensure_ascii=False) + "\n")
            try:
                inbox.write(frame.encode("utf-8"))
            except OSError:
                raise DeliveryError("Claude inbox write was interrupted; outcome unknown, not resending yet") from None
        finally:
            inbox.close()
        deadline = time.monotonic() + self.confirm_wait
        while True:
            outcome, receipt = transcript_outcome(bound["transcript"], target, mid, payload, since=started)
            if outcome == "taken-in":
                self.store.admitted(inbox_id, qid, digest, receipt)
                return
            if time.monotonic() >= deadline:
                raise DeliveryError("Claude has the answer queued or pending; waiting for the conversation to read it")
            time.sleep(0.25)


def hook_main() -> None:
    """Claude Code hook command. It never blocks a tool call; a failed record only makes Aqua fail closed."""
    try:
        event = json.load(sys.stdin)
        from .cli import setting
        BindingStore(Path(setting("claude_binding_store") or default_store())).record(event, dict(os.environ))
    except Exception as e:
        print(f"aqua hook: call not recorded: {type(e).__name__}: {e}", file=sys.stderr)
