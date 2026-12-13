"""Card-less notices: an allowed local script wakes one named agent conversation with a fixed message.

Nothing about a notice shows in the user's inbox. The server builds the message from a template in its own
configuration file (`notices.json` in the data folder); the sender supplies only field values, each checked against
a fixed list or a pattern. The conversation's own aqua-mcp delivers it exactly as it delivers answer-ready messages,
because a Claude Code conversation that runs without permission prompts takes inbox messages only from its own
child processes.

notices.json:

    {
      "senders": {
        "<sender>": {"token_sha256": "<sha256 hex of the sender's token>", "targets": ["<target>", ...]}
      },
      "targets": {
        "<target>": {
          "client": "claude-code",
          "desktop_session": "local_<the desktop app's session id>",   (or "session_id": "<Claude Code session id>")
          "template": "Text with {field} placeholders",
          "fields": {"<field>": {"choices": ["a", "b"]} | {"pattern": "<regex, matched in full>"}},
          "per_hour": 6,
          "expires_after": 3600
        }
      }
    }

Name a Claude desktop app conversation by its `desktop_session` id: it stays the same through /clear, which gives
the conversation a new Claude Code session id. The worker inside that conversation's process reports both ids
(CLAUDE_CODE_HOST_SESSION_ID and the desktop record's cliSessionId), and the notice is written to the current one.

The file is read on every request, so an edit takes effect without a restart. A missing or invalid file refuses
every notice.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import string
from pathlib import Path

CLIENTS = ("claude-code",)  # the clients whose workers claim notices
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,59}$")
FIELD = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
SESSION = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
DESKTOP = re.compile(r"^local_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MAX_FIELD = 80
MAX_TEXT = 500
MAX_PER_HOUR = 60
MAX_EXPIRY = 24 * 3600


class Refused(Exception):
    """A notice that is not queued. `status` is the HTTP status; the message is safe to show the sender and log."""

    def __init__(self, status: int, reason: str, detail: str | None = None):
        """reason: shown to the caller. detail: logged only."""
        super().__init__(reason)
        self.status, self.reason, self.detail = status, reason, detail


def load(path: Path) -> dict:
    """The validated configuration. Raises Refused(503) when it is missing or invalid."""
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise Refused(503, "notices are unavailable on this server", "notices.json missing") from None
    except (OSError, ValueError) as e:
        raise Refused(503, "notices are unavailable on this server", f"notices.json unreadable: {e}") from None
    try:
        check(cfg)
    except Exception as e:  # any shape of bad file; the detail goes to the log only, never to the caller
        raise Refused(503, "notices are unavailable on this server", f"configuration invalid: {type(e).__name__}: {e}") from None
    return cfg


def check(cfg: dict) -> None:
    targets = cfg["targets"]
    for name, t in targets.items():
        if not NAME.match(name):
            raise ValueError(f"target name {name!r}")
        if t["client"] not in CLIENTS:
            raise ValueError(f"target {name}: client must be one of {CLIENTS}")
        if ("session_id" in t) == ("desktop_session" in t):
            raise ValueError(f"target {name}: give session_id or desktop_session, not both")
        if not (SESSION.match(t["session_id"]) if "session_id" in t else DESKTOP.match(t["desktop_session"])):
            raise ValueError(f"target {name}: session_id or desktop_session")
        if not 1 <= int(t["per_hour"]) <= MAX_PER_HOUR:
            raise ValueError(f"target {name}: per_hour 1..{MAX_PER_HOUR}")
        if not 60 <= int(t.get("expires_after", 3600)) <= MAX_EXPIRY:
            raise ValueError(f"target {name}: expires_after 60..{MAX_EXPIRY}")
        fields = t.get("fields", {})
        if not isinstance(t["template"], str) or not 0 < len(t["template"]) <= MAX_TEXT:
            raise ValueError(f"target {name}: template")
        parts = [p for p in string.Formatter().parse(t["template"]) if p[1] is not None]
        if any(not FIELD.match(f) or spec or conv for _, f, spec, conv in parts):
            raise ValueError(f"target {name}: placeholders are plain names, like {{area}}")
        used = {f for _, f, _, _ in parts}
        if used != set(fields):
            raise ValueError(f"target {name}: template placeholders {sorted(used)} must match fields {sorted(fields)}")
        for f, rule in fields.items():
            if ("choices" in rule) == ("pattern" in rule):
                raise ValueError(f"target {name}: field {f} needs choices or pattern")
            if "choices" in rule and not all(isinstance(c, str) and _plain(c) for c in rule["choices"]):
                raise ValueError(f"target {name}: field {f} choices")
            if "pattern" in rule:
                re.compile(rule["pattern"], re.ASCII)  # as render() uses it
    for name, s in cfg["senders"].items():
        if not NAME.match(name):
            raise ValueError(f"sender name {name!r}")
        if not re.fullmatch(r"[0-9a-f]{64}", s["token_sha256"]):
            raise ValueError(f"sender {name}: token_sha256")
        if not s["targets"] or any(t not in targets for t in s["targets"]):
            raise ValueError(f"sender {name}: targets must be configured targets")


def _plain(value: str) -> bool:
    return 0 < len(value) <= MAX_FIELD and value.isprintable() and not set(value) & set("{}")


def authenticate(cfg: dict, sender: str, token: str) -> None:
    """Refuse unless `sender` is configured and `token` is its token."""
    s = cfg["senders"].get(sender)
    digest = hashlib.sha256(token.encode()).hexdigest()
    if s is None or not hmac.compare_digest(digest, s["token_sha256"]):
        raise Refused(403, "unknown sender or wrong sender token")


def authorize(cfg: dict, sender: str, token: str, target: str) -> dict:
    """The target's configuration, when this sender holds its token and may notify this target."""
    authenticate(cfg, sender, token)
    if target not in cfg["senders"][sender]["targets"]:
        raise Refused(403, "this sender may not notify this target")
    return cfg["targets"][target]


def render(target: dict, values: dict) -> str:
    """The message text: the template with each field's checked value. Nothing else from the sender."""
    fields = target.get("fields", {})
    if not isinstance(values, dict) or set(values) != set(fields):
        raise Refused(422, f"fields must be exactly {sorted(fields)}")
    for name, value in values.items():
        rule = fields[name]
        if not isinstance(value, str) or not value.isascii() or not _plain(value):
            raise Refused(422, f"field {name}: plain ASCII text up to {MAX_FIELD} characters")
        if "choices" in rule and value not in rule["choices"]:
            raise Refused(422, f"field {name}: not an allowed value")
        if "pattern" in rule and not re.fullmatch(rule["pattern"], value, re.ASCII):
            raise Refused(422, f"field {name}: does not match its pattern")
    text = target["template"].format_map(values)
    if len(text) > MAX_TEXT:
        raise Refused(422, f"message longer than {MAX_TEXT} characters")
    return text


def recipient(target: dict) -> str:
    """What a notice is addressed to: a Claude Code session id, or a desktop app session id (local_...)."""
    return target.get("session_id") or target["desktop_session"]


def message(notice_id: str, sender: str, text: str) -> str:
    """What the conversation receives. The first line identifies the delivery in Claude's records and never
    changes for a given notice."""
    return f"Notice: Aqua notice [aqua-notice:{notice_id}] from {sender}\n{text}"
