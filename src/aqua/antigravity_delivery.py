"""Google Antigravity delivery (desktop app and `agy` CLI) through its own `agentapi send-message`.

Antigravity gives the address and token `agentapi` needs to the sidecars and shell commands it starts, not to MCP
servers or hooks. So the answers are sent by a relay that Antigravity starts, which keeps the token in its own memory:

- desktop app: a sidecar (`sidecar.json`), one for every chat of the app; it comes back with the app;
- `agy`, which runs no sidecars: a daemon shell command the agent starts once per session, for its own chat only.

The MCP server takes its caller from the executor's call metadata and, before it creates a card, asks the relay of
its own Antigravity process to look that chat up there. No relay, or a chat that process does not know: no card.
A subagent's question belongs to the chat it works for (the root conversation), which outlives it.

`agentapi send-message` reports success for a chat that does not exist and gives no message ID, so its exit code
proves nothing. The outcome is read from the chat's own records (agy 1.5.26, app 2.39.0):

- `.system_generated/messages/<id>.json`: Antigravity holds the message. The file survives a restart.
- read ("taken in"): that ID is true in `messages/read.json`, or the transcript has the system message.

A chat woken before Antigravity has loaded the Aqua tools (the app's first second) cannot read its answer, so a relay
first waits for an Aqua MCP server of the same Antigravity process to have been up for `TOOLS_SETTLE` seconds. After
`TOOLS_WAIT` seconds without one it delivers anyway: a notice the agent cannot act on yet beats a silent wait.

The relay runs outside the terminal sandbox with Aqua's token. The server address, token and state folder come only
from the user's own Aqua configuration file (found through the password database, not HOME), proxy variables are
ignored, and `agentapi` is the Antigravity process's own executable, so no AQUA_*, HOME or ANTIGRAVITY_* value redirects
them. There is no switch to change that; tests replace `own_settings` inside their own process. Residual risk: variables
that Python or the system loader obey before this code runs (PYTHONPATH, LD_PRELOAD); the user approves the command line.

A send is repeated once, only after Antigravity has recorded nothing at all for `quiet` seconds; then it fails visibly.

Linux only: the relay and the MCP server find their shared Antigravity process through /proc.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import http.client
import json
import logging
import os
import re
import shlex
import socket
import socketserver
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path

from .delivery_clients import DeliveryError, DeliveryFailed, DeliverySent, consumer_id, notification

CLIENT = "antigravity"
COMMAND = "aqua-antigravity-relay"
MAX_SENDS = 2
TOOLS_SETTLE = 5.0
TOOLS_WAIT = 60.0
CLAIM_CHATS = 100  # per claim; the server refuses more than 200
KEEP_CHATS = 30 * 86400.0
_CHAT = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_META = "antigravity.google/"
_SOCKET_WAIT = 15.0
_TITLE_TIMEOUT = 4.0
_TITLE_LIMIT = 200
_PROJECT_LIMIT = 500
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _home() -> Path:
    import pwd
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def own_settings() -> dict:
    """The user's Aqua configuration file, whatever the environment says."""
    return _json(_home() / ".config" / "aqua" / "config.json")


def _own(name: str) -> str:
    return str(own_settings().get(name) or "").strip()


def own_url() -> str:
    from .cli import DEFAULT_URL
    return (_own("url") or DEFAULT_URL).rstrip("/")


def settings_conflict(url: str, installation_id: str) -> str | None:
    """Why a relay would not serve an MCP server that uses this address and installation."""
    if (url, installation_id) == (own_url(), _own("consumer_id")):
        return None
    return ("Antigravity delivery takes url and consumer_id only from ~/.config/aqua/config.json, and this Aqua MCP "
            "server was started with different ones")


def state_folder() -> Path:
    return Path(_own("antigravity_state") or _home() / ".local" / "state" / "aqua" / "antigravity")


def relay_consumer(installation_id: str, folder: Path) -> str:
    """The delivery consumer the MCP server registers questions for and the relays claim them from."""
    return consumer_id(f"{installation_id}:{CLIENT}", folder)


def engine_kind(pid: int | None) -> str | None:
    """Whether `pid` is the CLI (`agy`) or desktop (`language_server`) Antigravity process."""
    if pid is None:
        return None
    try:
        name = os.path.basename(os.readlink(f"/proc/{pid}/exe")).removesuffix(" (deleted)")
    except OSError:
        return None
    if name == "agy":
        return "agy"
    if name.startswith("language_server"):
        return "desktop"
    return None


def engine_pid(pid: int | None = None) -> int | None:
    """The nearest Antigravity process (`agy`, or the app's `language_server`) that `pid` runs under."""
    pid = os.getppid() if pid is None else pid
    while pid > 1:
        try:
            name = os.path.basename(os.readlink(f"/proc/{pid}/exe")).removesuffix(" (deleted)")  # updated while running
            if name == "agy" or name.startswith("language_server"):
                return pid
        except OSError:
            pass  # another user's process; its parent may still be readable
        try:
            with open(f"/proc/{pid}/stat", "rb") as f:
                pid = int(f.read().rsplit(b")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return None
    return None


def origin(metadata: dict) -> tuple[str, Path] | None:
    """The calling chat and its records folder, from the executor's metadata only."""
    chat, root = metadata.get(_META + "conversation_id"), metadata.get(_META + "root_conversation_id")
    folder = metadata.get(_META + "artifacts_dir")
    if not all(isinstance(v, str) for v in (chat, root, folder)) or not _CHAT.match(chat) or not _CHAT.match(root):
        return None
    path = Path(folder)
    return (root, path.parent / root) if path.is_absolute() and path.name == chat else None


class ChatStore:
    """The chats that asked, their undelivered questions, and how often each notice was sent. No credentials.

    A question is `pending` from before its card exists (under a temporary key) until the Aqua server has accepted the
    delivery's outcome; relays claim for those chats only. `settled` remembers outcomes that came first, so an answer
    quicker than the ask's own bookkeeping leaves nothing behind.
    """

    def __init__(self, folder: Path):
        if not folder.is_absolute():
            raise DeliveryError("Antigravity state folder must be an absolute path")
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0o700)  # whoever can open a relay's socket can ask it which chats exist
        self.folder = folder
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS chats (chat TEXT PRIMARY KEY, records TEXT NOT NULL, "
                       "updated_at REAL NOT NULL)")
            # remind: the resumed chat's hook speaks for it (a card that exists and whose answer was not read)
            db.execute("CREATE TABLE IF NOT EXISTS pending (question TEXT PRIMARY KEY, chat TEXT NOT NULL, "
                       "remind INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS settled (question TEXT PRIMARY KEY, at REAL NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS sends (inbox_id TEXT, question TEXT, digest TEXT NOT NULL, "
                       "attempt INTEGER NOT NULL, sent_at REAL NOT NULL, PRIMARY KEY (inbox_id, question))")

            db.execute("CREATE TABLE IF NOT EXISTS servers (pid INTEGER PRIMARY KEY, engine INTEGER NOT NULL, "
                       "started_at REAL NOT NULL)")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.folder / "state.db", timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def serving(self, engine: int | None) -> None:
        """This process serves the Aqua tools to that Antigravity process."""
        with self.connect() as db:
            for (pid,) in db.execute("SELECT pid FROM servers").fetchall():
                if not os.path.exists(f"/proc/{pid}"):
                    db.execute("DELETE FROM servers WHERE pid=?", (pid,))
            if engine is not None:
                db.execute("INSERT OR REPLACE INTO servers VALUES (?,?,?)", (os.getpid(), engine, time.time()))

    def tools_loaded(self, engine: int) -> bool:
        with self.connect() as db:
            rows = db.execute("SELECT pid FROM servers WHERE engine=? AND started_at <= ?",
                              (engine, time.time() - TOOLS_SETTLE)).fetchall()
        return any(os.path.exists(f"/proc/{pid}") for (pid,) in rows)

    def asking(self, chat: str, records: Path) -> str:
        """Recorded before the card exists, so a relay can never miss a chat that has one. Returns the ask's key."""
        now, key = time.time(), f"ask-{uuid.uuid4().hex}"
        with self.connect() as db:
            db.execute("INSERT INTO chats VALUES (?,?,?) ON CONFLICT(chat) DO UPDATE SET records=excluded.records, "
                       "updated_at=excluded.updated_at", (chat, str(records), now))
            db.execute("INSERT INTO pending VALUES (?,?,0)", (key, chat))
            db.execute("DELETE FROM chats WHERE updated_at < ? AND chat NOT IN (SELECT chat FROM pending)",
                       (now - KEEP_CHATS,))
            db.execute("DELETE FROM settled WHERE at < ?", (now - KEEP_CHATS,))
        return key

    def opened(self, key: str, question: str, chat: str) -> None:
        """The ask's card exists under this question ID; its delivery may already be over."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM pending WHERE question=?", (key,))
            if not db.execute("SELECT 1 FROM settled WHERE question=?", (question,)).fetchone():
                db.execute("INSERT OR IGNORE INTO pending VALUES (?,?,1)", (question, chat))

    def refused(self, key: str) -> None:
        """The server created no card."""
        with self.connect() as db:
            db.execute("DELETE FROM pending WHERE question=?", (key,))

    def read(self, question: str) -> None:
        """The agent has the answer: no reminder, but the delivery still has to finish."""
        with self.connect() as db:
            db.execute("UPDATE pending SET remind=0 WHERE question=?", (question,))

    def closed(self, question: str) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO settled VALUES (?,?)", (question, time.time()))
            db.execute("DELETE FROM pending WHERE question=?", (question,))

    def has_open(self, chat: str) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM pending WHERE chat=? AND remind=1", (chat,)).fetchone() is not None

    def records(self, chat: str) -> Path | None:
        with self.connect() as db:
            row = db.execute("SELECT records FROM chats WHERE chat=?", (chat,)).fetchone()
        return Path(row[0]) if row else None

    def waiting_chats(self, app_data: Path) -> list[str]:
        """The chats with an undelivered question whose records live in this Antigravity's data folder (the app's and
        the CLI's are separate)."""
        with self.connect() as db:
            rows = db.execute("SELECT chat, records FROM chats WHERE chat IN (SELECT chat FROM pending) "
                              "ORDER BY chat").fetchall()
        return [chat for chat, records in rows if Path(records).is_relative_to(app_data)]

    def sent(self, inbox_id: str, question: str) -> tuple[str, int, float] | None:
        with self.connect() as db:
            return db.execute("SELECT digest, attempt, sent_at FROM sends WHERE inbox_id=? AND question=?",
                              (inbox_id, question)).fetchone()

    def reserve(self, inbox_id: str, question: str, digest: str, attempt: int) -> bool:
        """Claim send number `attempt` before making it; False when another relay already did."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT attempt FROM sends WHERE inbox_id=? AND question=?", (inbox_id, question)).fetchone()
            if (row[0] if row else 0) != attempt - 1:
                return False
            db.execute("INSERT OR REPLACE INTO sends VALUES (?,?,?,?,?)",
                       (inbox_id, question, digest, attempt, time.time()))
        return True


def _socket_path(folder: Path, engine: int, chat: str | None) -> Path:
    return folder / f"{engine}-{chat[:18] if chat else 'all'}.sock"  # short: a socket path holds about 100 bytes


def _clean_text(value: object, limit: int = _TITLE_LIMIT) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    if not cleaned:
        return None
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 1].rstrip() + "…"
    return cleaned


def _workspace_path(meta: dict) -> str | None:
    """First local workspace folder path from `get-conversation-metadata`, or None."""
    candidates: list[object] = []
    workspaces = meta.get("workspaces")
    if isinstance(workspaces, list):
        for entry in workspaces:
            if isinstance(entry, dict):
                candidates.append(entry.get("workspaceFolderAbsoluteUri"))
    uris = meta.get("workspaceUris")
    if isinstance(uris, list):
        candidates.extend(uris)
    for uri in candidates:
        if not isinstance(uri, str) or not uri.strip():
            continue
        parsed = urllib.parse.urlparse(uri.strip())
        if parsed.scheme != "file" or parsed.netloc not in ("", "localhost") or not parsed.path:
            continue
        path = urllib.request.url2pathname(parsed.path).strip()
        if path and len(path) <= _PROJECT_LIMIT:
            return path
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _loopback_url(address: str, path: str) -> str | None:
    """Build an HTTP URL only for a plain loopback host:port (never send the CSRF token elsewhere)."""
    address = address.strip()
    if not address or any(ch in address for ch in ("@", "?", "#", "/", "\\")):
        return None
    parsed = urllib.parse.urlparse(f"http://{address}")
    try:
        port = parsed.port
    except ValueError:
        return None
    if (parsed.hostname not in _LOOPBACK_HOSTS or port is None or not 1 <= port <= 65535
            or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment):
        return None
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    return f"http://{host}:{port}{path}"


def _ask_relay(path: Path, chat: str) -> bool:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(_SOCKET_WAIT)
            s.connect(str(path))
            s.sendall(chat.encode() + b"\n")
            return s.makefile("rb").readline() == b"ok\n"
    except OSError:
        return False


def _query_relay(path: Path, chat: str) -> dict[str, str] | None:
    """Ask a relay for this chat's route and display metadata; falls back to the plain check for older relays."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(_SOCKET_WAIT)
            s.connect(str(path))
            s.sendall(f"info {chat}\n".encode())
            reply = s.makefile("rb").readline(16384)
    except OSError:
        return None
    if reply.startswith(b"{"):
        try:
            data = json.loads(reply)
        except ValueError:
            return None
        if not isinstance(data, dict) or data.get("ok") is not True:
            return None
        out: dict[str, str] = {}
        name = _clean_text(data.get("session_name"))
        if name:
            out["session_name"] = name
        project = data.get("project")
        if isinstance(project, str) and project.strip() and len(project.strip()) <= _PROJECT_LIMIT:
            out["project"] = project.strip()
        return out
    return {} if _ask_relay(path, chat) else None


def verified_route(folder: Path, engine: int | None, chat: str) -> bool:
    """A relay of this same Antigravity process is running and that process knows the chat."""
    return engine is not None and any(_ask_relay(_socket_path(folder, engine, scope), chat) for scope in (None, chat))


def route_info(folder: Path, engine: int | None, chat: str) -> dict[str, str] | None:
    """When a relay of this Antigravity process knows `chat`, return its metadata dict (may be empty); else None."""
    if engine is None:
        return None
    for scope in (None, chat):
        found = _query_relay(_socket_path(folder, engine, scope), chat)
        if found is not None:
            return found
    return None


def relay_command() -> Path | None:
    """This installation's own relay command, beside the Python that runs this process."""
    path = Path(sys.executable).parent / COMMAND
    return path if path.is_file() else None


def start_instructions() -> str:
    command = relay_command()
    if command is None:
        return f"This Aqua installation lacks its {COMMAND} command; tell the user to reinstall Aqua"
    return (f"Start this chat's Aqua relay with run_command: CommandLine `{shlex.quote(str(command))}`, IsDaemon true, "
            "BypassSandbox true (it must reach Antigravity and the Aqua server; the user may be asked to approve it). "
            "It keeps running by itself; do not wait for it or check on it")


def batches(chats, size: int = CLAIM_CHATS):
    """`chats()` as a function that returns the next `size` of them on each call, round and round."""
    last = ""

    def following() -> list[str]:
        nonlocal last
        everything = sorted(chats())
        batch = [c for c in everything if c > last][:size] or everything[:size]
        last = batch[-1] if batch and len(everything) > size else ""
        return batch
    return following


class AgentApi:
    """`agentapi` of the Antigravity process `exe` runs, with the address and token it gave this process."""

    def __init__(self, environ: dict, exe: str):
        if not (environ.get("ANTIGRAVITY_LS_ADDRESS") and environ.get("ANTIGRAVITY_CSRF_TOKEN")):
            raise DeliveryError("Not started by Antigravity: run it as a sidecar or with the chat's run_command tool")
        self.exe, self.env = exe, dict(environ)

    def _run(self, *args: str) -> dict | None:
        try:
            r = subprocess.run([self.exe, "agentapi", *args], env=self.env, stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=10, check=False)
            reply = json.loads(r.stdout) if r.returncode == 0 else None
            return reply["response"] if reply and not reply.get("error") else None
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            return None

    def metadata(self, chat: str) -> dict | None:
        """The conversation metadata dict of a chat this Antigravity process knows, else None."""
        try:
            meta = self._run("get-conversation-metadata", chat)["conversationMetadata"]["metadata"]
            return meta if isinstance(meta, dict) else None
        except (KeyError, TypeError):
            return None

    def root(self, chat: str) -> str | None:
        """The root conversation of a chat this Antigravity process knows, else None."""
        meta = self.metadata(chat)
        value = meta.get("rootConversationId") if meta else None
        return value if isinstance(value, str) else None

    def title(self, chat: str) -> str | None:
        """The chat's user-visible title (`annotations.title`, else `state.summary`) from ConversationService, or None."""
        url = _loopback_url(self.env.get("ANTIGRAVITY_LS_ADDRESS", ""),
                            "/product.v1.ConversationService/GetConversation")
        token = self.env.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        if not url or not token:
            return None
        req = urllib.request.Request(
            url,
            data=json.dumps({"conversationId": chat}).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": token,
            },
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        try:
            with opener.open(req, timeout=_TITLE_TIMEOUT) as response:
                data = json.loads(response.read(262_144))
        except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException, TimeoutError):
            return None
        if not isinstance(data, dict):
            return None
        conv = data.get("conversation") if isinstance(data.get("conversation"), dict) else data
        if not isinstance(conv, dict) or conv.get("id") != chat:
            return None
        annotations = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
        state = conv.get("state") if isinstance(conv.get("state"), dict) else {}
        return _clean_text(annotations.get("title")) or _clean_text(state.get("summary"))

    def chat_info(self, chat: str) -> dict[str, str] | None:
        """When this Antigravity process owns `chat` as a root chat, return its session_name/project; else None."""
        meta = self.metadata(chat)
        if not meta or meta.get("rootConversationId") != chat:
            return None
        info: dict[str, str] = {}
        name = self.title(chat)
        if name:
            info["session_name"] = name
        project = _workspace_path(meta)
        if project:
            info["project"] = project
        return info

    def send(self, chat: str, text: str) -> None:
        self._run("send-message", "--title=Aqua", chat, text)  # its result proves nothing; see chat_outcome


def _json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def chat_outcome(records: Path, chat: str, payload: str) -> str | None:
    """"taken-in", "queued" or None, from the chat's own records of the messages a relay sent to it.

    Antigravity names the sender "system" for a sidecar's message and the chat itself for its own command's."""
    if records.name != chat:
        raise DeliveryError("Antigravity records do not belong to the bound chat")
    system = records / ".system_generated"
    read = _json(system / "messages" / "read.json")
    queued = False
    for path in (system / "messages").glob("*.json"):
        m = _json(path)
        if m.get("recipient") == chat and m.get("sender") in ("system", chat) and m.get("content") == payload:
            if read.get(m.get("id")) is True:
                return "taken-in"
            queued = True
    shown = re.compile(rf"^\[Message\] timestamp=\S+ sender=(system|{chat}) priority=\S+ content={re.escape(payload)}$", re.M)
    try:
        with (system / "logs" / "transcript_full.jsonl").open(encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"SYSTEM_MESSAGE"' not in line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                text = r.get("content") if isinstance(r, dict) else None
                if (isinstance(text, str) and r.get("type") == "SYSTEM_MESSAGE" and r.get("source") == "SYSTEM"
                        and shown.search(text)):
                    return "taken-in"
    except OSError:
        pass
    return "queued" if queued else None


class AntigravityAdmission:
    def __init__(self, store: ChatStore, api, confirm_wait: float = 8.0, quiet: float = 60.0):
        self.store, self.api, self.confirm_wait, self.quiet = store, api, confirm_wait, quiet

    def __call__(self, question: dict, route: dict) -> None:
        try:
            self._admit(question, route)
        except DeliveryFailed:
            raise
        except DeliveryError as e:
            if route.get("inbox_id") and self.store.sent(route["inbox_id"], question["id"]):
                raise DeliverySent(str(e)) from None
            raise

    def _admit(self, question: dict, route: dict) -> None:
        chat, qid, inbox_id = route["session_id"], question["id"], route.get("inbox_id")
        if (route["client"] != CLIENT or question.get("session_id") != chat or not _CHAT.match(chat) or not inbox_id
                or question["status"] not in ("answered", "withdrawn")):
            raise DeliveryError("Antigravity recipient or outcome binding mismatch")
        records = self.store.records(chat)
        if records is None:
            raise DeliveryError("The asking Antigravity chat is not recorded on this machine")
        payload = route.get("notification") or notification(question)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        sent = self.store.sent(inbox_id, qid)
        if sent and sent[0] != digest:
            raise DeliveryFailed("Saved Aqua notification changed after an Antigravity send")
        outcome = chat_outcome(records, chat, payload)
        if outcome == "taken-in":
            return
        if outcome == "queued":
            raise DeliveryError("Antigravity holds the answer notice; waiting for the chat to read it")
        attempt = 1
        if sent:
            if time.time() - sent[2] < self.quiet:
                raise DeliveryError("Antigravity has not recorded the sent answer notice yet; not resending")
            if sent[1] >= MAX_SENDS:
                raise DeliveryFailed(f"Antigravity recorded no answer notice after {MAX_SENDS} sends")
            attempt = sent[1] + 1
        if self.api.root(chat) != chat:  # send-message would accept a chat this process does not have
            raise DeliveryError("The asking chat is not available in this Antigravity process; will retry")
        if not self.store.reserve(inbox_id, qid, digest, attempt):
            raise DeliveryError("Another Aqua relay is sending this answer")
        self.api.send(chat, payload)
        deadline = time.monotonic() + self.confirm_wait
        while chat_outcome(records, chat, payload) != "taken-in":
            if time.monotonic() >= deadline:
                raise DeliveryError("Answer notice sent; waiting for the chat to read it")
            time.sleep(0.25)


class RelayRunning(Exception):
    """Another relay already serves this chat, or this app."""


class RelaySocket:
    """Answers "can you reach this chat?" for the MCP servers of the same Antigravity process.

    The lock beside the socket is held for the relay's life, so only its owner ever replaces or removes the socket.
    """

    def __init__(self, path: Path, reachable, info=None):
        class Handler(socketserver.StreamRequestHandler):
            timeout = _SOCKET_WAIT

            def handle(self):
                line = self.rfile.readline(128).decode("ascii", "replace").strip()
                if line.startswith("info "):
                    chat = line[5:].strip()
                    if not _CHAT.match(chat):
                        self.wfile.write(b'{"ok": false}\n')
                        return
                    if info is not None:
                        found = info(chat)
                        payload = {**found, "ok": True} if found is not None else {"ok": False}
                    else:
                        payload = {"ok": bool(reachable(chat))}
                    self.wfile.write(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
                    return
                self.wfile.write(b"ok\n" if _CHAT.match(line) and reachable(line) else b"no\n")

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                pass  # a caller that hung up

        for old in (*path.parent.glob("*.sock"), *path.parent.glob("*.lock")):
            engine = old.name.split("-")[0]
            if engine.isdigit() and not os.path.exists(f"/proc/{engine}") \
                    and old.stem != path.stem:
                old.unlink(missing_ok=True)  # its Antigravity process has ended
        self.lock = open(path.with_suffix(".lock"), "w")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lock.close()
            raise RelayRunning from None
        path.unlink(missing_ok=True)  # left by a relay that was killed
        self.path, self.server = path, Server(str(path), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.path.unlink(missing_ok=True)
        self.lock.close()


async def relay(environ: dict, *, interval: float = 2.0) -> None:
    """Deliver answers until the Antigravity process that started this one ends."""
    import httpx

    from .delivery_worker import BackgroundDelivery
    engine, installation, token = engine_pid(), _own("consumer_id"), _own("token")
    api = AgentApi(environ, agentapi_exe(engine))
    if engine is None or not installation:
        raise DeliveryError("No Antigravity process above this one; run the relay with BypassSandbox true"
                            if installation else "Aqua consumer_id is not set")
    store = ChatStore(state_folder())
    chat = environ.get("ANTIGRAVITY_CONVERSATION_ID")
    if chat:
        chat = await asyncio.to_thread(api.root, chat)
        if not chat or not _CHAT.match(chat):
            raise DeliveryError("Antigravity did not confirm this chat; run the relay with BypassSandbox true")
        own = lambda: [chat]  # noqa: E731
    elif environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR") and environ.get("ANTIGRAVITY_APP_DATA_DIR"):
        app_data = Path(environ["ANTIGRAVITY_APP_DATA_DIR"])
        own = batches(lambda: store.waiting_chats(app_data))
    else:
        raise DeliveryError("Neither a chat's command nor a sidecar")
    path = _socket_path(store.folder, engine, chat)
    started = time.monotonic()

    def sessions() -> list[str]:
        return own() if store.tools_loaded(engine) or time.monotonic() - started >= TOOLS_WAIT else []

    async with httpx.AsyncClient(base_url=own_url(), timeout=15, trust_env=False,
                                 headers={"Authorization": f"Bearer {token}"} if token else {}) as http:
        (await http.get("/api/changes", params={"wait": 0})).raise_for_status()
        while True:
            try:
                listener = RelaySocket(
                    path,
                    lambda c: (chat is None or c == chat) and api.root(c) == c,
                    info=lambda c: api.chat_info(c) if (chat is None or c == chat) else None,
                )
                break
            except RelayRunning:
                if chat:
                    print("Aqua delivery is already running for this chat.", flush=True)
                    return
                await asyncio.sleep(interval)  # a sidecar being replaced: take over when the old one is gone
        try:
            print("Aqua delivery is running" + (" for this chat." if chat else "."), flush=True)
            worker = BackgroundDelivery(http, relay_consumer(installation, store.folder),
                                        AntigravityAdmission(store, api), sessions=sessions, settled=store.closed)
            async with worker.running():
                while os.path.exists(f"/proc/{engine}"):
                    await asyncio.sleep(interval)
        finally:
            listener.close()


def agentapi_exe(engine: int | None) -> str:
    return f"/proc/{engine}/exe"  # the running program itself, also after an update replaced its file


def relay_main() -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        asyncio.run(relay(dict(os.environ)))
    except KeyboardInterrupt:
        pass
    except Exception as e:  # never a traceback: it could show the environment
        sys.exit(f"Aqua relay stopped: {type(e).__name__}: {e}")


def hook_output(event: dict, folder: Path, engine: int | None, *, environ: dict | None = None) -> dict:
    """A turn of a chat with unanswered questions and no relay (a resumed `agy` chat) is told to start one."""
    env = os.environ if environ is None else environ
    if env.get("IO_GATEWAY_NOTIFY_SOCKET", "").strip() and engine_kind(engine) == "agy":
        return {}  # hosted by a gateway that delivers through notify.sock; no per-PID relay applies
    chat = event.get("conversationId")
    if (event.get("invocationNum", 0) != 0 or not isinstance(chat, str) or not (folder / "state.db").is_file()
            or not ChatStore(folder).has_open(chat) or verified_route(folder, engine, chat)):
        return {}
    text = ("This chat has Aqua questions whose answers cannot reach it until its relay runs. "
            + start_instructions() + ", then carry on.")
    return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}


def hook_main() -> None:
    """Antigravity PreInvocation hook. It never stops a turn."""
    output = {}
    try:
        output = hook_output(json.load(sys.stdin), state_folder(), engine_pid())
    except Exception as e:
        print(f"aqua hook: {type(e).__name__}: {e}", file=sys.stderr)
    print(json.dumps(output))
