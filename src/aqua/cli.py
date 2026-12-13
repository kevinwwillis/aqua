"""aqua CLI: read or withdraw a question; agents ask through the aqua MCP tool. Shared helpers for that server.

Standard library only, so it runs anywhere Python 3.10+ runs.
"""

from __future__ import annotations

import argparse
import glob
import json
import mimetypes
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

DEFAULT_URL = "http://127.0.0.1:18451"  # aqua-server's default address
# The media types the server accepts (server.MEDIA_TYPES).
UPLOAD_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "video/mp4", "video/webm", "application/pdf"}
EXIT_WAITING = 3  # the question is still waiting (aqua answer, or --wait timed out)
EXIT_USE_TOOL = 4  # this agent must ask through the MCP tool, which brings the answer back


def setting(name: str) -> str:
    """AQUA_<NAME> from the environment, else <name> from the config file, else ""."""
    value = os.environ.get(f"AQUA_{name.upper()}", "").strip()
    if value:
        return value
    path = Path(os.environ.get("AQUA_CONFIG") or Path.home() / ".config" / "aqua" / "config.json")
    try:
        value = json.loads(path.read_text(encoding="utf-8")).get(name.lower())
        return "" if value is None else str(value).strip()
    except (OSError, ValueError, AttributeError):
        return ""


def user_name(cap: bool = False) -> str:
    """Who answers, as agents should call them: the user_name setting, or "the user"."""
    name = setting("user_name") or "the user"
    return name[:1].upper() + name[1:] if cap else name


def auth_headers() -> dict:
    token = setting("token")
    return {"Authorization": f"Bearer {token}"} if token else {}


def base_url() -> str:
    return (setting("url") or DEFAULT_URL).rstrip("/")


def request(method: str, path: str, body: dict | None = None, timeout: float = 70, retryable: bool = False,
            headers: dict | None = None) -> dict:
    """retryable: a gateway or unavailable answer (502/503/504, as while the server restarts) is raised as a
    ConnectionError for the caller to retry, instead of ending the command."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base_url() + path, data=data, method=method,
                                 headers={**auth_headers(), **({"Content-Type": "application/json"} if data else {}),
                                          **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        if retryable and e.code in (502, 503, 504):
            raise ConnectionError(f"server said {e.code}") from None
        detail = e.read().decode(errors="replace")
        raise SystemExit(f"aqua: server said {e.code}: {detail}") from None


def upload(path: Path) -> str:
    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    boundary = uuid.uuid4().hex
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{path.name}\"\r\n"
            f"Content-Type: {ctype}\r\n\r\n").encode()
    body = head + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(base_url() + "/api/media", data=body, method="POST",
                                 headers={**auth_headers(), "Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read())["url"]
    except urllib.error.HTTPError as e:
        raise SystemExit(f"aqua: upload of {path} failed: {e.code} {e.read().decode(errors='replace')}") from None


LOCAL_LINK = re.compile(r"(!?\[[^\]]*\]\()(<[^>]+>|[^)\s]+)(\s+\"[^\"]*\")?\)")


def attach_local_media(markdown: str, base: Path, upload_file=None) -> str:
    """Upload local files referenced as ![..](path) or [..](path) and point the links at the server copy."""
    def repl(m: re.Match) -> str:
        target = m.group(2).strip("<>")
        if re.match(r"^[a-z][a-z0-9+.-]*://", target, re.I) or target.startswith(("#", "mailto:", "/media/")):
            return m.group(0)
        p = Path(target)
        p = p if p.is_absolute() else base / p
        if not p.is_file() or mimetypes.guess_type(p.name)[0] not in UPLOAD_TYPES:
            return m.group(0)  # other files (text, SVG, ...) stay plain links; the server would refuse them
        return f"{m.group(1)}{(upload_file or upload)(p)}{m.group(3) or ''})"
    return LOCAL_LINK.sub(repl, markdown)


def desktop_app_data_dirs() -> list[str]:
    r"""Where the Claude desktop app keeps its user data. Windows: %APPDATA%\Claude, or in newer versions
    %LOCALAPPDATA%\Claude-Data\<profile> (the app moved it and left a marker file in the old folder).
    Linux: $XDG_CONFIG_HOME/Claude (default ~/.config/Claude). macOS: ~/Library/Application Support/Claude."""
    home = Path.home()
    dirs = [os.path.join(os.environ.get("XDG_CONFIG_HOME") or home / ".config", "Claude"),
            str(home / "Library" / "Application Support" / "Claude")]
    if os.environ.get("APPDATA"):
        dirs.append(os.path.join(os.environ["APPDATA"], "Claude"))
    if os.environ.get("LOCALAPPDATA"):
        dirs += sorted(glob.glob(os.path.join(glob.escape(os.environ["LOCALAPPDATA"]), "Claude-Data", "*")))
    return dirs


def mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def desktop_session() -> dict:
    """The Claude desktop app's record of this session (title, project folder), when the agent runs inside the app.
    A record left behind in an old data folder is older than the live one, so the newest record wins."""
    sid = os.environ.get("CLAUDE_CODE_HOST_SESSION_ID")
    if not sid:
        return {}
    found = [f for d in desktop_app_data_dirs()
             for f in glob.glob(os.path.join(glob.escape(d), "claude-code-sessions", "*", "*", glob.escape(f"{sid}.json")))]
    for f in sorted(found, key=mtime, reverse=True):
        try:
            rec = json.loads(Path(f).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict):
            return rec
    return {}


def session_name(arg: str | None) -> str:
    return (arg or os.environ.get("AQUA_SESSION_NAME") or desktop_session().get("title")
            or (f"session {os.environ['CLAUDE_CODE_SESSION_ID'][:8]}" if os.environ.get("CLAUDE_CODE_SESSION_ID")
                else f"{socket.gethostname()} pid {os.getppid()}"))


def project_folder(arg: str | None) -> str:
    """The asking session's project folder: the desktop app's project for the session (an agent may ask from a
    scratch or worktree folder), else the current folder."""
    if arg:
        return arg
    s = desktop_session()
    return s.get("originCwd") or s.get("cwd") or os.getcwd()


def format_answer(q: dict) -> str:
    if q["status"] == "withdrawn":
        return f"Question {q['id']} was withdrawn; {user_name()} did not answer it."
    if q["status"] == "waiting":
        return f"Question {q['id']} is still waiting for {user_name()}."
    a = q["answer"] or {}
    when = datetime.fromtimestamp(q["answered_at"]).strftime("%Y-%m-%d %H:%M")
    if a.get("cancelled"):
        lines = [f"{user_name(True)} dismissed question {q['id']} ({when}) without answering."]
    else:
        lines = [f"{user_name(True)} answered question {q['id']} ({when}):"]
        for item, ans in zip(q["questions"], a.get("answers", [])):
            label = f"[{item['header']}] " if item.get("header") else ""
            lines.append(f"\n{label}{item['question']}")
            if ans is None:
                lines.append("-> (skipped)")
            elif item.get("kind") == "rank":
                lines.extend(f"-> {n}. {x}" for n, x in enumerate(ans, 1))
            elif item.get("kind") == "verdict":
                for v in ans:
                    note = f" (note: {v['note']})" if v.get("note") else ""
                    lines.append(f"-> {v['item']}: {v.get('verdict') or 'no verdict'}{note}")
            elif isinstance(ans, list):
                lines.extend(f"-> {x}" for x in ans)
            else:
                lines.append(f"-> {ans}")
    if a.get("note"):
        lines.append(f"\nNote from {user_name()}:\n{a['note']}")
    if (latest := q.get("context_version") or 1) > 1 and not a.get("cancelled"):  # its text was edited after asking
        seen = a.get("context_version")
        if seen is None:
            lines.append(f"\nThe card's text was updated (version {latest}); which version {user_name()} read is not recorded.")
        elif seen < latest:
            lines.append(f"\nWARNING: {user_name()} answered with version {seen} of the card's text on screen; it was "
                         f"updated to version {latest} before the answer was sent, so the latest changes may not have "
                         "been read.")
        else:
            lines.append(f"\n{user_name()} answered the latest version of the card's text (version {latest}).")
    return "\n".join(lines)


def wait_for(qid: str, timeout: float | None) -> dict:
    start = time.monotonic()
    while True:
        left = None if timeout is None else timeout - (time.monotonic() - start)
        if left is not None and left <= 0:
            return request("GET", f"/api/questions/{qid}")
        step = 50 if left is None else max(1, min(50, left))
        try:
            q = request("GET", f"/api/questions/{qid}/wait?wait={step:.0f}", timeout=step + 20, retryable=True)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            print(f"aqua: connection problem ({e}); retrying in 10 s", file=sys.stderr)
            time.sleep(10)
            continue
        if q["status"] != "waiting":
            return q


def emit(q: dict, as_json: bool) -> int:
    print(json.dumps(q, indent=1) if as_json else format_answer(q))
    return EXIT_WAITING if q["status"] == "waiting" else 0


def ask_tool_names() -> list[str]:
    """The MCP server's ask tool and, with a user name set (for example "Ada"), its alias (ask_ada)."""
    alias = re.sub(r"[^a-z0-9]+", "_", setting("user_name").lower()).strip("_")
    return ["ask_user"] + ([f"ask_{alias}"] if alias and alias != "user" else [])


def cmd_ask(a: argparse.Namespace) -> int:
    # Removed: a CLI ask registers no delivery, so its answer never came back into the conversation by itself.
    names = " or ".join(f"mcp__aqua__{t}" for t in ask_tool_names()[::-1])
    print(f"aqua: 'aqua ask' was removed and asked nothing. Ask with the MCP tool {names} (load its schema first "
          "if it is deferred): title is --title, context is the text of the context file (not its path), questions "
          "is the list of questions. It returns at once; where this client has native delivery the answer arrives "
          "in the conversation by itself, otherwise get it with check_answer.", file=sys.stderr)
    return EXIT_USE_TOOL


def cmd_answer(a: argparse.Namespace) -> int:
    q = wait_for(a.id, a.timeout) if a.wait else request("GET", f"/api/questions/{a.id}")
    return emit(q, a.json)


def cmd_withdraw(a: argparse.Namespace) -> int:
    q = request("DELETE", f"/api/questions/{a.id}")
    print(f"Withdrew question {q['id']}.")
    return 0


EXIT_NOTICE_PENDING = 1  # notify --wait: queued or sent, not yet taken in by the conversation
EXIT_NOTICE_REFUSED = 2  # notify: refused (sender, target, field, rate cap) or failed or expired
EXIT_NOTICE_UNKNOWN = 3  # notify: no answer from the server; the notice may or may not have been queued


def cmd_notify(a: argparse.Namespace) -> int:
    """Wake an allowed conversation with its fixed notice (server notices.py). Prints the notice's status as JSON."""
    try:
        token = Path(a.token_file).read_text(encoding="utf-8").strip() if a.token_file else setting("sender_token")
    except OSError as e:
        print(f"aqua: cannot read the sender token: {e}", file=sys.stderr)
        return EXIT_NOTICE_REFUSED
    if not token:
        print("aqua: no sender token (--token-file, AQUA_SENDER_TOKEN or sender_token in the config)", file=sys.stderr)
        return EXIT_NOTICE_REFUSED
    fields = {}
    for item in a.field:
        name, sep, value = item.partition("=")
        if not sep:
            print(f"aqua: --field takes name=value, got {item!r}", file=sys.stderr)
            return EXIT_NOTICE_REFUSED
        fields[name] = value
    headers = {"X-Aqua-Sender-Token": token}
    try:
        n = request("POST", "/api/notices", {"sender": a.sender, "target": a.target, "fields": fields},
                    timeout=30, headers=headers)
    except SystemExit as e:  # the server answered with a refusal
        print(f"aqua: notice not queued: {e}", file=sys.stderr)
        return EXIT_NOTICE_REFUSED
    except (OSError, ValueError) as e:  # no usable answer: it may have been queued, so do not just ring again
        print(f"aqua: no answer from the server; the notice may have been queued: {e}", file=sys.stderr)
        return EXIT_NOTICE_UNKNOWN
    deadline = time.monotonic() + a.wait
    while n["state"] not in ("admitted", "failed", "expired") and time.monotonic() < deadline:
        time.sleep(2)
        try:
            n = request("GET", f"/api/notices/{n['id']}", timeout=30, headers=headers)
        except (SystemExit, OSError, ValueError):
            continue  # queued already; only its status is unknown for now
    print(json.dumps(n))
    if n["state"] == "admitted":
        return 0
    return EXIT_NOTICE_REFUSED if n["state"] in ("failed", "expired") else (EXIT_NOTICE_PENDING if a.wait else 0)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="aqua",
                                description="Read or withdraw aqua questions; agents ask through the aqua MCP tool.")
    sub = p.add_subparsers(dest="cmd", required=True)

    ask = sub.add_parser("ask", add_help=False, help="removed: ask with the aqua MCP tool")
    ask.set_defaults(fn=cmd_ask)

    ans = sub.add_parser("answer", help="print the answer to a question (exit 3 if still waiting)")
    ans.add_argument("id")
    ans.add_argument("--wait", action="store_true", help="wait until the user answers")
    ans.add_argument("--timeout", type=float, help="with --wait: stop after this many seconds (exit 3)")
    ans.add_argument("--json", action="store_true")
    ans.set_defaults(fn=cmd_answer)

    wd = sub.add_parser("withdraw", help="take back a question that no longer needs an answer")
    wd.add_argument("id")
    wd.set_defaults(fn=cmd_withdraw)

    nt = sub.add_parser("notify", help="wake an allowed conversation with its fixed notice (allowed senders only)")
    nt.add_argument("target", help="the target's name in the server's notices.json")
    nt.add_argument("--sender", required=True, help="this sender's name in the server's notices.json")
    nt.add_argument("--field", action="append", default=[], metavar="NAME=VALUE", help="a template field, repeated")
    nt.add_argument("--token-file", help="file holding this sender's token (default: the sender_token setting)")
    nt.add_argument("--wait", type=float, default=0, metavar="SECONDS",
                    help="wait up to this long for the conversation to take it in (exit 1 if it has not)")
    nt.set_defaults(fn=cmd_notify)

    a, extra = p.parse_known_args(argv)
    if extra and a.cmd != "ask":  # the removed ask accepts its old arguments, to explain where to ask instead
        p.error(f"unrecognized arguments: {' '.join(extra)}")
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")
    return a.fn(a)
