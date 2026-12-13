"""Native client admission. Success here is not proof that a model consumed an answer."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import sqlite3
import stat
import subprocess
import urllib.parse
from contextlib import contextmanager
from pathlib import Path
from typing import Callable


class DeliveryError(RuntimeError):
    """A bounded diagnostic safe to save; never include a tool response or answer content."""


class DeliverySent(DeliveryError):
    """Not admitted yet, but the message has been sent to the client at least once (it may sit in its queue)."""


class DeliveryFailed(DeliveryError):
    """Terminal: the native client did not take this answer in and retrying cannot help; shown, not retried."""


def consumer_id(installation_id: str, service_file: Path) -> str:
    # The installation ID is persisted by setup. A profile's native registry is part of its binding;
    # changing an equivalent Aqua URL must not abandon that profile's pending work.
    return hashlib.sha256(f"{installation_id}\0{os.path.normcase(str(service_file.resolve()))}".encode()).hexdigest()


class AdmissionJournal:
    """Reserves each native send before dispatch so an uncertain attempt is reconciled, never blindly repeated."""

    def __init__(self, path: Path):
        if not path.is_absolute():
            raise DeliveryError("Admission journal must use an absolute shared path")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS admissions (
                inbox TEXT, question TEXT, destination TEXT NOT NULL, digest TEXT NOT NULL,
                state TEXT NOT NULL, receipt TEXT,
                PRIMARY KEY (inbox, question))""")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def reserve(self, inbox: str, question: str, destination: str, payload: str) -> tuple[bool, str]:
        digest = hashlib.sha256(payload.encode()).hexdigest()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT destination, digest, state FROM admissions WHERE inbox=? AND question=?",
                             (inbox, question)).fetchone()
            if row:
                if row[:2] != (destination, digest):
                    raise DeliveryError("Admission binding or saved notification changed")
                return False, row[2]
            db.execute("INSERT INTO admissions VALUES (?,?,?,?, 'uncertain', NULL)",
                       (inbox, question, destination, digest))
        return True, "uncertain"

    def lookup(self, inbox: str, question: str, destination: str, payload: str) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT destination, digest, state FROM admissions WHERE inbox=? AND question=?",
                             (inbox, question)).fetchone()
        if row is None:
            return None
        if row[:2] != (destination, hashlib.sha256(payload.encode()).hexdigest()):
            raise DeliveryError("Admission binding or saved notification changed")
        return row[2]

    def confirm(self, inbox: str, question: str, receipt: dict) -> None:
        with self.connect() as db:
            db.execute("UPDATE admissions SET state='admitted', receipt=? WHERE inbox=? AND question=?",
                       (json.dumps(receipt, sort_keys=True), inbox, question))


def notification(question: dict) -> str:
    """A doorbell sent into the asking conversation; the answer itself is read with check_answer.

    Claude Code shows this message as one from another session, so it carries no decision: check_answer returns
    only this conversation's own answers. Saved fields only, so retries do not depend on settings or timezone.
    The first line is how a delivery is found again in the conversation's records, so it never changes.
    """
    answer = question.get("answer") or {}
    if question.get("status") == "withdrawn":
        line = "Withdrawn, no answer."
    elif not answer.get("cancelled"):
        line = "Answered. Read it with check_answer."
    elif (answer.get("note") or "").strip():
        line = "Dismissed with a note. Read it with check_answer."
    else:
        line = "Dismissed, no answer."
    return f"Answer: Aqua notification [aqua:{question['id']}]\n{line}"


def opencode_admit(executable: Path, question: dict, route: dict, *, service_file: Path | None = None) -> None:
    """Run the OpenCode SDK bridge with Node for native discovery and durable synthetic input.

    A stable message ID permits a safe retry after a lost response. OpenCode returns the old message when the
    same ID is reused, so verify the returned destination and content before acknowledging admission.
    """
    if route["client"] != "opencode" or question.get("session_id") != route["session_id"]:
        raise DeliveryError("Recipient binding mismatch")
    if question["status"] not in ("answered", "withdrawn"):
        raise DeliveryError("Question does not have a terminal outcome")
    if not executable.is_absolute() or not executable.is_file():
        raise DeliveryError("Configured Node executable is unavailable")
    if os.name == "nt" and executable.suffix.lower() != ".exe":
        raise DeliveryError("OpenCode delivery requires a native Node executable, not a shell wrapper")
    payload = {
        "id": f"msg_aqua_{question['id']}",
        "text": route.get("notification") or notification(question),
        "description": "Aqua answer",
        "metadata": {"aquaQuestionID": question["id"]},
        "delivery": "queue",
        "resume": True,
    }
    try:
        result = subprocess.run(
            [str(executable), str(Path(__file__).parent / "native" / "opencode.mjs")],
            input=json.dumps({"sessionID": route["session_id"], "payload": payload,
                              "serviceFile": str(service_file) if service_file else None},
                             ensure_ascii=False).encode("utf-8"),
            capture_output=True, timeout=20, check=False,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise DeliveryError("OpenCode admission response unavailable; outcome unknown, retry with the same ID") from None
    if result.returncode != 0:
        raise DeliveryError("OpenCode admission unconfirmed; outcome unknown, retry with the same ID")
    try:
        admitted = json.loads(result.stdout.decode("utf-8"))["data"]
        expected = {key: payload[key] for key in ("text", "description", "metadata")}
        valid = (admitted["id"] == payload["id"] and admitted["sessionID"] == route["session_id"]
                 and admitted["type"] == "synthetic" and admitted["delivery"] == "queue"
                 and admitted["payload"] == expected)
    except (ValueError, KeyError, TypeError, UnicodeError):
        valid = False
    if not valid:
        raise DeliveryError("OpenCode did not confirm the exact destination and answer payload")


def gateway_token_url_ok(url: str) -> bool:
    """Only send a gateway auth token over wss:// or loopback ws://, with no embedded URL credentials."""
    try:
        parsed = urllib.parse.urlparse(url)
        _ = parsed.port
    except ValueError:
        return False
    if not parsed.hostname or parsed.username or parsed.password:
        return False
    return parsed.scheme == "wss" or (parsed.scheme == "ws" and parsed.hostname in ("127.0.0.1", "localhost", "::1"))


def gateway_socket_path_ok(path: str | Path) -> bool:
    """Validate an absolute POSIX Unix domain socket path without leading/trailing whitespace."""
    raw = str(path)
    if not raw or raw != raw.strip() or "\x00" in raw or not raw.startswith("/") or raw.startswith("//"):
        return False
    return posixpath.normpath(raw) != "/"


def gateway_unix_url_ok(url: str) -> bool:
    """Validate a ws+unix:/abs/socket.sock[:/path] endpoint URL."""
    raw = url.strip()
    if not raw.startswith("ws+unix:"):
        return False
    rest = raw[len("ws+unix:"):]
    if rest.startswith("///"):
        rest = rest[2:]
    elif rest.startswith("//"):
        return False
    if ":" in rest:
        raw_path, req_path = rest.split(":", 1)
    else:
        raw_path, req_path = rest, "/"
    if req_path and not req_path.startswith("/"):
        return False
    return gateway_socket_path_ok(raw_path)


def gateway_unix_socket_from_url(url: str) -> str | None:
    """Extract the normalized POSIX socket path from a valid ws+unix: URL."""
    if not gateway_unix_url_ok(url):
        return None
    rest = url.strip()[len("ws+unix:"):]
    if rest.startswith("///"):
        rest = rest[2:]
    raw_path = rest.split(":", 1)[0]
    return posixpath.normpath(raw_path)


_GATEWAY_LANE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,63}\Z")


def gateway_lane_ok(lane: str) -> bool:
    return isinstance(lane, str) and bool(_GATEWAY_LANE.match(lane))


def gateway_socket_verified(path: str | Path) -> bool:
    """True when `path` is a live owner-only (0600) Unix socket inside an owner-only (0700) directory."""
    raw = str(path)
    if not gateway_socket_path_ok(raw) or not hasattr(os, "getuid"):
        return False
    if ".." in raw.split("/"):
        return False
    parent, name = posixpath.split(raw)
    if not parent or not name or name in (".", ".."):
        return False
    uid = os.getuid()
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(parent, dir_flags)
    except OSError:
        return False
    try:
        pst = os.fstat(dir_fd)
        if not stat.S_ISDIR(pst.st_mode) or pst.st_uid != uid or (stat.S_IMODE(pst.st_mode) & 0o077) != 0:
            return False
        st = os.lstat(name, dir_fd=dir_fd)
        if not stat.S_ISSOCK(st.st_mode) or st.st_uid != uid or (stat.S_IMODE(st.st_mode) & 0o077) != 0:
            return False
    except OSError:
        return False
    finally:
        os.close(dir_fd)
    return True


def _local_absolute(path: Path) -> bool:
    return path.is_absolute() and not str(path).startswith(("\\\\", "//"))


def gateway_admit(executable: Path, gateway_url: str | None, question: dict, route: dict, *,
                  fallback: Callable[[dict, dict], None] | None = None,
                  token_file: Path | None = None,
                  socket_path: Path | str | None = None,
                  client_module: Path | None = None,
                  lane: str = "opencode",
                  expected_client: str | None = None) -> None:
    """Hand a session's answer notice to the agent gateway that runs the session.

    A session a chat app's gateway runs must get its input through that gateway so the gateway queues the notice
    as a turn of its own (and can wake idle-reaped workers). It counts an input once by its client id, so a retry
    is safe. A session the gateway does not run keeps the direct route, `fallback`, when configured.
    """
    if not gateway_lane_ok(lane):
        raise DeliveryError("Invalid gateway lane")
    client_match = expected_client or lane
    if route["client"] != client_match or question.get("session_id") != route["session_id"]:
        raise DeliveryError("Recipient binding mismatch")
    if question["status"] not in ("answered", "withdrawn"):
        raise DeliveryError("Question does not have a terminal outcome")
    if not executable.is_absolute() or not executable.is_file():
        raise DeliveryError("Configured Node executable is unavailable")
    url_str = gateway_url.strip() if gateway_url else ""
    has_url = bool(url_str)
    has_socket = socket_path is not None
    if has_url and has_socket:
        raise DeliveryError("Specify either gateway URL or socket path, not both")
    if not has_url and not has_socket:
        raise DeliveryError("Gateway URL or socket path is required")
    if client_module is not None and not _local_absolute(client_module):
        raise DeliveryError("Configured gateway client module must be an absolute local path")
    is_unix = has_socket or (has_url and url_str.startswith("ws+unix:"))
    if has_socket:
        sock_str = str(socket_path).strip()
        if not gateway_socket_path_ok(sock_str):
            raise DeliveryError("Configured gateway socket must be an absolute POSIX path")
    elif is_unix:
        if not gateway_unix_url_ok(url_str):
            raise DeliveryError("Configured ws+unix gateway URL is invalid")
    if token_file is not None:
        if not _local_absolute(token_file):
            raise DeliveryError("Configured gateway token file must be an absolute local path")
        if not is_unix and not gateway_token_url_ok(url_str):
            raise DeliveryError("Gateway token authentication requires a loopback ws:// or wss:// URL")
    request: dict[str, object] = {
        "nativeId": route["session_id"],
        "clientId": f"aqua:{question['id']}",
        "text": route.get("notification") or notification(question),
        # The chat's transcript names the question by its title on the notice's row.
        "title": str(question.get("title") or "")[:200],
    }
    if has_socket:
        request["socketPath"] = sock_str
    else:
        request["url"] = url_str
    if lane != "opencode":
        request["lane"] = lane
    if token_file is not None:
        request["tokenFile"] = str(token_file)
    if client_module is not None:
        request["clientModule"] = str(client_module)
    try:
        result = subprocess.run(
            [str(executable), str(Path(__file__).parent / "native" / "chat-gateway.mjs")],
            input=json.dumps(request, ensure_ascii=False).encode("utf-8"),
            capture_output=True, timeout=20, check=False,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise DeliveryError("Gateway admission response unavailable; outcome unknown, retry with the same ID") from None
    if result.returncode == 3:
        if fallback is None:
            raise DeliveryError("The gateway runs no such session and no direct route is configured")
        fallback(question, route)
        return
    if result.returncode == 2:
        raise DeliveryError("Gateway rejected invalid admission parameters")
    if result.returncode != 0:
        raise DeliveryError("Gateway admission unconfirmed; outcome unknown, retry with the same ID")
    try:
        accepted = json.loads(result.stdout.decode("utf-8"))
        seq = accepted.get("inputSeq")
        valid = isinstance(seq, int) and not isinstance(seq, bool)
    except (ValueError, AttributeError, UnicodeError):
        valid = False
    if not valid:
        raise DeliveryError("The gateway did not confirm the answer notice")
