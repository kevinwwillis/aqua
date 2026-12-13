"""Conservative admission through the installed Codex desktop app-tools bridge.

The native send API does not promise idempotency. A shared journal reserves a send
before dispatch; an uncertain attempt is reconciled, never blindly repeated.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import subprocess
import uuid
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import MCPError

from .delivery_clients import AdmissionJournal, DeliveryError, notification

_THREAD_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\Z")


def default_codex_journal(mode: str = "codex-app") -> Path:
    """Default per-mode local admission journal for Codex delivery."""
    filename = "codex-cli-admissions.db" if mode == "codex-cli" else "codex-admissions.db"
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "aqua" / filename
    return Path.home() / ".local" / "state" / "aqua" / filename


def _version_key(name: str) -> tuple[int, ...]:
    parts = name.split(".")
    if all(part.isascii() and part.isdigit() for part in parts):
        return tuple(int(part) for part in parts)
    return ()


def discover_codex_bridge(profile: Path) -> Path | None:
    """Locate the newest bundled codex-app-tools `server.mjs` inside a Codex profile."""
    resolved_profile = profile.resolve()
    root = profile / "plugins" / "cache" / "openai-bundled" / "codex-app-tools"
    uid = os.getuid() if hasattr(os, "getuid") else None
    try:
        root_st = os.lstat(root)
    except OSError:
        return None
    if not stat.S_ISDIR(root_st.st_mode) or (uid is not None and root_st.st_uid != uid):
        return None
    candidates: list[tuple[tuple[int, ...], int, str, Path]] = []
    try:
        for entry in root.iterdir():
            try:
                entry_st = os.lstat(entry)
            except OSError:
                continue
            if not stat.S_ISDIR(entry_st.st_mode) or (uid is not None and entry_st.st_uid != uid):
                continue
            server = entry / "server.mjs"
            try:
                st = os.lstat(server)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or (uid is not None and st.st_uid != uid):
                continue
            resolved_server = server.resolve()
            if not resolved_server.is_relative_to(resolved_profile):
                continue
            candidates.append((_version_key(entry.name), st.st_mtime_ns, entry.name, resolved_server))
    except OSError:
        return None
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return candidates[0][3]


def _state_dbs(profile: Path) -> list[Path]:
    try:
        dbs = [p for p in profile.glob("state_*.sqlite") if p.is_file()]
    except OSError:
        return []

    def sort_key(p: Path) -> tuple[int, int, str]:
        m = re.match(r"\Astate_(\d+)\.sqlite\Z", p.name)
        num = int(m.group(1)) if m else -1
        try:
            mtime = p.stat().st_mtime_ns
        except OSError:
            mtime = 0
        return (num, mtime, p.name)

    return sorted(dbs, key=sort_key, reverse=True)


def _lookup_thread_row(profile: Path, thread_id: str) -> tuple[str, str, str] | None:
    if not thread_id or not profile.is_dir():
        return None
    for db_path in _state_dbs(profile):
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        try:
            con = sqlite3.connect(uri, uri=True, timeout=2.0)
            try:
                row = con.execute(
                    "SELECT title, cwd, rollout_path FROM threads WHERE id = ?",
                    (thread_id,),
                ).fetchone()
            finally:
                con.close()
        except (sqlite3.Error, OSError):
            continue
        if row:
            return (str(row[0] or ""), str(row[1] or ""), str(row[2] or ""))
    return None


def codex_thread_info(profile: Path, thread_id: str) -> dict[str, str]:
    """Read a Codex thread's title and working directory from the profile's SQLite state (read-only)."""
    row = _lookup_thread_row(profile, thread_id)
    if not row:
        return {}
    title, cwd, _ = row
    info: dict[str, str] = {}
    clean_title = " ".join(title.split())[:200]
    if clean_title:
        info["session_name"] = clean_title
    clean_cwd = cwd.strip()[:500]
    if clean_cwd:
        info["project"] = clean_cwd
    return info


def _rollout_record_has_user_payload(record: object, payload: str) -> bool:
    """Match only inbound user-message rollout events with exact payload equality (never assistant quotes)."""
    if not isinstance(record, dict):
        return False
    rec_type = record.get("type")
    body = record.get("payload")
    if not isinstance(body, dict):
        return False
    if rec_type == "response_item" and body.get("type") == "message" and body.get("role") == "user":
        content = body.get("content")
        if isinstance(content, list):
            for block in content:
                if (isinstance(block, dict) and block.get("type") == "input_text"
                        and block.get("text") == payload):
                    return True
    if rec_type == "event_msg" and body.get("type") == "user_message" and body.get("message") == payload:
        return True
    return False


def _rollout_has_payload(profile: Path, thread_id: str, payload: str) -> bool:
    """Reconcile an uncertain `codex queue` send against inbound user-message records in the thread's rollout log."""
    row = _lookup_thread_row(profile, thread_id)
    if not row:
        return False
    rollout_raw = row[2].strip()
    if not rollout_raw:
        return False
    max_bytes = 2 * 1024 * 1024
    try:
        resolved_profile = profile.resolve()
        candidate = Path(rollout_raw)
        if not candidate.is_absolute():
            candidate = resolved_profile / candidate
        resolved_rollout = candidate.resolve()
        if not resolved_rollout.is_relative_to(resolved_profile) or not resolved_rollout.is_file():
            return False
        size = resolved_rollout.stat().st_size
        seek_pos = max(0, size - max_bytes)
        with resolved_rollout.open("rb") as f:
            if seek_pos > 0:
                f.seek(seek_pos)
            raw = f.read(max_bytes)
    except OSError:
        return False
    lines = raw.decode("utf-8", errors="replace").splitlines()
    if seek_pos > 0 and lines:
        lines = lines[1:]  # skip partial line after mid-file seek
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if _rollout_record_has_user_payload(rec, payload):
            return True
    return False


def native_receipt(page: dict, target: str, payload: str) -> dict | None:
    """Accept only a complete native input envelope, never an assistant quotation."""
    thread = page.get("thread", {})
    if (page.get("schemaVersion") != 1 or thread.get("id") != target
            or thread.get("kind") != "codex" or thread.get("hostId") != "local"):
        raise DeliveryError("Codex receipt came from a different or unsupported destination")
    expected = (f"<codex_delegation>\n  <source_thread_id>{target}</source_thread_id>\n"
                f"  <input>{payload}</input>\n</codex_delegation>")
    for turn in page.get("turns", []):
        for item in turn.get("items", []):
            output = item.get("output", {})
            if (item.get("type") == "functionCallOutput" and item.get("name") == "send_message_to_thread"
                    and item.get("namespace") == "codex_app" and isinstance(output, dict)
                    and output.get("truncated") is False
                    and output.get("text") == expected and turn.get("id") and item.get("id")):
                return {"matcher": 1, "turn": turn["id"], "item": item["id"], "thread": target}
    return None


def _json_result(result, operation: str = "operation") -> dict:
    if result.is_error:
        raise DeliveryError(f"Codex native {operation} returned an error; admission was not confirmed")
    try:
        blocks = [b.text for b in result.content if getattr(b, "type", None) == "text"]
        value = json.loads("".join(blocks))
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (ValueError, TypeError):
        raise DeliveryError("Codex native response format was not recognized") from None


def _delivery_error(exc: BaseException) -> DeliveryError | None:
    """Task-group teardown can wrap our content-free diagnostic in an exception group."""
    if isinstance(exc, DeliveryError):
        return exc
    for child in getattr(exc, "exceptions", ()):
        found = _delivery_error(child)
        if found:
            return found
    return None


async def _native_call(client, operation: str, arguments: dict, target: str, qid: str) -> dict:
    # The desktop execution claim is keyed by caller/turn/call, not by tool name.
    # Every invocation (including reconciliation reads) needs a fresh call identity.
    meta = {"openai/threadId": target, "openai/turnId": f"aqua-{qid}",
            "openai/toolCallId": f"aqua-{qid}-{operation}-{uuid.uuid4().hex}"}
    try:
        return _json_result(await client.call_tool(operation, arguments, meta=meta), operation)
    except DeliveryError:
        raise
    except Exception as exc:
        timed_out = isinstance(exc, TimeoutError) or isinstance(exc, MCPError) and exc.code == -32001
        reason = "timeout" if timed_out else "transport or protocol error"
        if isinstance(exc, MCPError):
            reason += f" (MCPError code {exc.code})"
        raise DeliveryError(f"Codex native {operation} did not confirm completion: {reason}") from None


class CodexAdmission:
    """Local desktop only. Configuration and environment come from the owning MCP host."""

    def __init__(self, node: Path, bridge: Path, journal: AdmissionJournal, profile: str,
                 environment: dict[str, str]):
        self.node, self.bridge, self.journal = node, bridge, journal
        self.profile = profile
        self.environment = dict(environment)

    def __call__(self, question: dict, route: dict) -> None:
        if (route["client"] != "codex-app" or question.get("session_id") != route["session_id"]
                or question["status"] not in ("answered", "withdrawn") or not route.get("inbox_id")):
            raise DeliveryError("Codex recipient or outcome binding mismatch")
        payload = route.get("notification") or notification(question)
        destination = self.destination(route["session_id"])
        if self.journal.lookup(route["inbox_id"], question["id"], destination, payload) == "admitted":
            return
        if (not self.node.is_absolute() or not self.node.is_file()
                or not self.bridge.is_absolute() or not self.bridge.is_file()
                or not self.environment.get("CODEX_APP_TOOLS_PIPE_PATH")
                or self.environment.get("CODEX_APP_TOOLS_CALLER_HOST_ID", "local") != "local"):
            raise DeliveryError("Owning local Codex desktop bridge is unavailable before dispatch")
        try:
            anyio.run(self._admit, question, route)
        except DeliveryError:
            raise
        except Exception as exc:
            diagnostic = _delivery_error(exc)
            if diagnostic:
                raise diagnostic from None
            raise DeliveryError("Codex admission is unconfirmed; reconcile the saved attempt before any retry") from None

    def destination(self, target: str) -> str:
        return json.dumps({"profile": self.profile, "host": "local", "thread": target}, sort_keys=True)

    async def _admit(self, question: dict, route: dict) -> None:
        target, qid, inbox = route["session_id"], question["id"], route["inbox_id"]
        payload = route.get("notification") or notification(question)
        destination = self.destination(target)
        params = StdioServerParameters(command=str(self.node), args=[str(self.bridge)], env=self.environment)
        # Bound the entire native connection below the server lease; cancellation can still leave
        # a dispatch in flight, so the persistent unique reservation is the actual safety boundary.
        with anyio.fail_after(45), open(os.devnull, "w") as errors:
            async with stdio_client(params, errlog=errors) as (reader, writer):
                async with ClientSession(reader, writer, read_timeout_seconds=15.0) as client:
                    await client.initialize()
                    available = {t.name for t in (await client.list_tools()).tools}
                    if not {"read_thread", "send_message_to_thread"} <= available:
                        raise DeliveryError("Codex bridge lacks native read/send capabilities before dispatch")
                    # Verify the current owner can read this exact local target before reserving a send.
                    page = await _native_call(client, "read_thread", {
                        "threadId": target, "hostId": "local", "includeOutputs": True,
                        "maxOutputCharsPerItem": min(20000, max(10000, len(payload) + 1000)), "turnLimit": 10,
                    }, target, qid)
                    receipt = native_receipt(page, target, payload)
                    winner, state = self.journal.reserve(inbox, qid, destination, payload)
                    if state == "admitted":
                        return
                    if receipt:
                        self.journal.confirm(inbox, qid, receipt)
                        return
                    if not winner:
                        raise DeliveryError("Codex send outcome remains unknown; no matching native receipt, not resending")
                    result = await _native_call(client, "send_message_to_thread", {
                        "threadId": target, "hostId": "local", "prompt": payload,
                    }, target, qid)
                    if result.get("threadId") != target:
                        raise DeliveryError("Codex send response did not confirm the bound destination")
                    self.journal.confirm(inbox, qid, {"source": "native-send-response", "thread": target})


class CodexCliAdmission:
    """Conservative admission for standalone Codex CLI (`codex queue --thread <id> --message <text> --resume`)."""

    def __init__(self, codex: Path, journal: AdmissionJournal, profile: str,
                 environment: dict[str, str] | None = None):
        self.codex = codex
        self.journal = journal
        self.profile = profile
        self.environment = dict(os.environ if environment is None else environment)

    def destination(self, target: str) -> str:
        return json.dumps({"profile": self.profile, "mode": "codex-cli", "thread": target}, sort_keys=True)

    def __call__(self, question: dict, route: dict) -> None:
        target = route.get("session_id")
        if (route.get("client") != "codex-cli" or question.get("session_id") != target
                or not isinstance(target, str) or not _THREAD_ID.match(target)
                or question.get("status") not in ("answered", "withdrawn") or not route.get("inbox_id")):
            raise DeliveryError("Codex CLI recipient or outcome binding mismatch")
        payload = route.get("notification") or notification(question)
        inbox, qid = route["inbox_id"], question["id"]
        destination = self.destination(target)
        if self.journal.lookup(inbox, qid, destination, payload) == "admitted":
            return
        if (not self.codex.is_absolute() or not self.codex.is_file()
                or (os.name != "nt" and not os.access(self.codex, os.X_OK))):
            raise DeliveryError("Configured Codex CLI executable is unavailable before dispatch")
        profile_path = Path(self.profile)
        if not profile_path.is_dir():
            raise DeliveryError("Configured Codex profile directory is unavailable before dispatch")

        winner, state = self.journal.reserve(inbox, qid, destination, payload)
        if state == "admitted":
            return
        if not winner:
            if _rollout_has_payload(profile_path, target, payload):
                self.journal.confirm(inbox, qid, {"source": "rollout-receipt", "thread": target})
                return
            raise DeliveryError("Codex CLI send outcome remains unknown; no matching rollout receipt, not resending")

        env = dict(self.environment)
        env["CODEX_HOME"] = self.profile
        try:
            result = subprocess.run(
                [str(self.codex), "queue", f"--thread={target}", f"--message={payload}", "--resume"],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=30,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise DeliveryError("Codex CLI admission response unavailable; outcome unknown") from None
        if result.returncode != 0:
            raise DeliveryError("Codex CLI admission unconfirmed; outcome unknown")
        self.journal.confirm(inbox, qid, {"source": "codex-queue", "thread": target})
