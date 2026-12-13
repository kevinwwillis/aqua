"""SQLite store for questions and answers."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

RETRY_MAX_S = 60  # the longest wait between delivery retries

SCHEMA = """
CREATE TABLE IF NOT EXISTS store_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS questions (
    id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    project TEXT NOT NULL,
    session_name TEXT NOT NULL,
    session_id TEXT,
    host TEXT,
    title TEXT NOT NULL,
    context TEXT NOT NULL,
    questions TEXT NOT NULL,
    blocking INTEGER NOT NULL,
    status TEXT NOT NULL,
    answer TEXT,
    answered_at REAL,
    set_aside_at REAL,
    context_version INTEGER NOT NULL DEFAULT 1,
    context_updated_at REAL
);
CREATE INDEX IF NOT EXISTS questions_status ON questions (status, created_at);
CREATE TABLE IF NOT EXISTS deliveries (
    question_id TEXT PRIMARY KEY REFERENCES questions(id),
    consumer_id TEXT NOT NULL,
    client TEXT NOT NULL,
    session_id TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'waiting',
    attempts INTEGER NOT NULL DEFAULT 0,
    available_at REAL NOT NULL DEFAULT 0,
    lease_token TEXT,
    lease_until REAL,
    last_error TEXT,
    admitted_at REAL,
    notification TEXT
);
CREATE INDEX IF NOT EXISTS deliveries_consumer ON deliveries (consumer_id, state, available_at);
CREATE TABLE IF NOT EXISTS notices (
    id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    sender TEXT NOT NULL,
    target TEXT NOT NULL,
    client TEXT NOT NULL,
    session_id TEXT NOT NULL,
    notification TEXT NOT NULL,
    expires_at REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'ready',
    attempts INTEGER NOT NULL DEFAULT 0,
    available_at REAL NOT NULL DEFAULT 0,
    consumer_id TEXT,
    lease_token TEXT,
    lease_until REAL,
    last_error TEXT,
    admitted_at REAL,
    sent_at REAL
);
CREATE INDEX IF NOT EXISTS notices_session ON notices (session_id, state, available_at);
CREATE INDEX IF NOT EXISTS notices_target ON notices (target, created_at);
CREATE INDEX IF NOT EXISTS notices_created ON notices (created_at);
CREATE TABLE IF NOT EXISTS notice_log (
    at REAL NOT NULL,
    sender TEXT NOT NULL,
    target TEXT NOT NULL,
    outcome TEXT NOT NULL,
    notice_id TEXT,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS notice_log_at ON notice_log (at);
"""

# waiting: the user has not answered. answered: the user sent an answer (or dismissed it: answer.cancelled).
# withdrawn: the agent took the question back before the user answered.
# set_aside_at: the user moved a waiting question to their "Set aside" list (still waiting; the agent sees no change).
STATUSES = ("waiting", "answered", "withdrawn")


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(SCHEMA)
            self._db.execute("INSERT OR IGNORE INTO store_metadata VALUES ('inbox_id', ?)", (uuid.uuid4().hex,))
            self.inbox_id = self._db.execute("SELECT value FROM store_metadata WHERE key='inbox_id'").fetchone()[0]
            self._db.commit()
            delivery_cols = {r[1] for r in self._db.execute("PRAGMA table_info(deliveries)")}
            if "notification" not in delivery_cols:
                self._db.execute("ALTER TABLE deliveries ADD COLUMN notification TEXT")
                self._db.commit()
            if "sent_at" not in {r[1] for r in self._db.execute("PRAGMA table_info(notices)")}:
                self._db.execute("ALTER TABLE notices ADD COLUMN sent_at REAL")  # notices made by release 9a12e61
                self._db.commit()
            cols = {r[1] for r in self._db.execute("PRAGMA table_info(questions)")}
            if "set_aside_at" not in cols:  # databases created before set aside
                self._db.execute("ALTER TABLE questions ADD COLUMN set_aside_at REAL")
                self._db.commit()
            if "context_version" not in cols:  # databases created before editable context
                self._db.execute("ALTER TABLE questions ADD COLUMN context_version INTEGER NOT NULL DEFAULT 1")
                self._db.execute("ALTER TABLE questions ADD COLUMN context_updated_at REAL")
                self._db.commit()

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        d["questions"] = json.loads(d["questions"])
        d["answer"] = json.loads(d["answer"]) if d["answer"] else None
        d["blocking"] = bool(d["blocking"])
        return d

    def create(self, q: dict) -> dict:
        qid = uuid.uuid4().hex[:12]
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO questions (id, created_at, project, session_name, session_id, host, title, context,"
                " questions, blocking, status) VALUES (?,?,?,?,?,?,?,?,?,?, 'waiting')",
                (qid, time.time(), q["project"], q["session_name"], q.get("session_id"), q.get("host"), q["title"],
                 q["context"], json.dumps(q["questions"]), int(q["blocking"])),
            )
            if route := q.get("delivery"):
                self._db.execute(
                    "INSERT INTO deliveries (question_id, consumer_id, client, session_id) VALUES (?,?,?,?)",
                    (qid, route["consumer_id"], route["client"], route["session_id"]),
                )
        return self.get(qid)

    def get(self, qid: str) -> dict | None:
        with self._lock:
            return self._row(self._db.execute("SELECT * FROM questions WHERE id = ?", (qid,)).fetchone())

    def list(self, status: str, limit: int | None = 200) -> list[dict]:
        order = "ASC" if status == "waiting" else "DESC"
        with self._lock:
            rows = self._db.execute(
                f"SELECT * FROM questions WHERE status = ? ORDER BY created_at {order} LIMIT ?",
                (status, -1 if limit is None else limit),
            ).fetchall()
        return [self._row(r) for r in rows]

    def finish(self, qid: str, status: str, answer: dict | None) -> dict | None:
        """Move a waiting question to answered or withdrawn. Returns None if it was not waiting."""
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE questions SET status = ?, answer = ?, answered_at = ? WHERE id = ? AND status = 'waiting'",
                (status, json.dumps(answer) if answer is not None else None, time.time(), qid),
            )
            if cur.rowcount == 0:
                return None
            self._db.execute("UPDATE deliveries SET state = 'ready' WHERE question_id = ?", (qid,))
        return self.get(qid)

    def delivery(self, qid: str) -> dict | None:
        """Public delivery status. Client admission is separate from model consumption."""
        if qid.startswith("n"):
            n = self.notice(qid)
            return n and {"question_id": qid, **{k: n[k] for k in (
                "consumer_id", "client", "session_id", "state", "attempts", "last_error", "admitted_at")
                if k in n}}
        with self._lock:
            row = self._db.execute(
                "SELECT question_id, consumer_id, client, session_id, state, attempts, last_error, admitted_at "
                "FROM deliveries WHERE question_id = ?", (qid,),
            ).fetchone()
        return dict(row) if row else None

    # Card-less notices (notices.py). A notice id starts with "n"; question ids are hex, so they never collide.
    def add_notice(self, sender: str, target: str, route: dict, text: str, per_hour: int, expires_after: float) -> dict:
        """Queue a notice unless the target already took `per_hour` in the last hour. Logs either way."""
        from .notices import Refused, message, recipient
        now = time.time()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            recent = self._db.execute("SELECT COUNT(*) FROM notices WHERE target = ? AND created_at > ?",
                                      (target, now - 3600)).fetchone()[0]
            nid = None
            if recent >= per_hour:  # logged and committed here; raised after the transaction, which it would undo
                self._log_notice(now, sender, target, "refused", None, f"rate cap: {per_hour} an hour")
            else:
                nid = "n" + uuid.uuid4().hex[:15]
                self._db.execute(
                    "INSERT INTO notices (id, created_at, sender, target, client, session_id, notification, "
                    "expires_at) VALUES (?,?,?,?,?,?,?,?)", (nid, now, sender, target, route["client"],
                                                             recipient(route), message(nid, sender, text),
                                                             now + expires_after))
                self._log_notice(now, sender, target, "queued", nid, None)
        if nid is None:
            raise Refused(429, f"rate cap reached: {per_hour} notices an hour for this target")
        return self.notice(nid)

    def log_notice(self, sender: str, target: str, outcome: str, detail: str | None) -> None:
        with self._lock, self._db:
            self._log_notice(time.time(), sender, target, outcome, None, detail)

    def _log_notice(self, at, sender, target, outcome, nid, detail) -> None:
        self._db.execute("INSERT INTO notice_log VALUES (?,?,?,?,?,?)",
                         (at, sender[:60], target[:60], outcome, nid, (detail or "")[:300] or None))
        self._db.execute("DELETE FROM notice_log WHERE at < ?", (at - 90 * 86400,))
        self._db.execute("DELETE FROM notices WHERE created_at < ? AND state IN ('admitted', 'failed', 'expired')",
                         (at - 90 * 86400,))

    def notice(self, nid: str) -> dict | None:
        """Public notice status: no lease token."""
        with self._lock, self._db:
            self._expire_notices(time.time())
            row = self._db.execute(
                "SELECT id, created_at, sender, target, client, session_id, state, attempts, last_error, "
                "admitted_at, expires_at FROM notices WHERE id = ?", (nid,)).fetchone()
        return dict(row) if row else None

    def notice_log(self, limit: int = 100) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM notice_log ORDER BY at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def _expire_notices(self, now: float) -> None:
        """A notice not sent before `expires_at` is dropped: a late "get update" is worse than none. Once a worker
        has sent it, it may sit in Claude's queue, so it ends through the worker (admitted, or failed when Claude
        leaves it unread for 6 h) or, if no worker ever reports again, a day later."""
        self._db.execute("UPDATE notices SET state = 'expired', lease_token = NULL, lease_until = NULL "
                         "WHERE (state = 'ready' OR (state = 'leased' AND lease_until <= ?)) "
                         "AND ((sent_at IS NULL AND expires_at <= ?) OR expires_at + 86400 <= ?)", (now, now, now))

    def _claim_notices(self, consumer_id: str, limit: int, sessions: list[str], now: float,
                       desktop: str | None = None, desktop_cli: str | None = None) -> list[dict]:
        """`desktop` and `desktop_cli`: the desktop app conversation the worker runs in and its current Claude Code
        session; a notice addressed to the desktop conversation is delivered to that session, if the worker owns it."""
        self._expire_notices(now)
        keys = list(sessions) + ([desktop] if desktop and desktop_cli in sessions else [])
        marks = ",".join("?" * len(keys))
        rows = self._db.execute(
            f"SELECT id FROM notices WHERE session_id IN ({marks}) AND "
            "((state = 'ready' AND available_at <= ?) OR (state = 'leased' AND lease_until <= ?)) "
            "ORDER BY created_at LIMIT ?", (*keys, now, now, limit)).fetchall()
        claimed = []
        for row in rows:
            token = uuid.uuid4().hex
            self._db.execute("UPDATE notices SET state = 'leased', consumer_id = ?, lease_token = ?, lease_until = ?, "
                             "attempts = attempts + 1 WHERE id = ?", (consumer_id, token, now + 60, row["id"]))
            n = dict(self._db.execute("SELECT * FROM notices WHERE id = ?", (row["id"],)).fetchone())
            session = desktop_cli if n["session_id"] == desktop else n["session_id"]
            claimed.append({
                "question": {"id": n["id"], "kind": "notice", "status": "notice", "session_id": session},
                "delivery": {"question_id": n["id"], "consumer_id": consumer_id, "client": n["client"],
                             "session_id": session, "state": "leased", "attempts": n["attempts"],
                             "lease_token": token, "lease_until": n["lease_until"], "notification": n["notification"],
                             "inbox_id": self.inbox_id},
            })
        return claimed

    def claim_deliveries(self, consumer_id: str, limit: int = 10, sessions: list[str] | None = None,
                         notices: bool = False, desktop: str | None = None, desktop_cli: str | None = None) -> list[dict]:
        """Lease terminal records atomically, including after a worker/process restart.

        Native adapters must be idempotent: a worker can die after admission but before acknowledging it here.
        `sessions` limits the claim to records for those conversations (None: any, [] : none). Every process of a
        machine shares one consumer, so a process claims only the conversations it is allowed to write to.
        """
        if sessions is not None and not sessions:
            return []
        now = time.time()
        claimed = []
        only = "" if sessions is None else f" AND session_id IN ({','.join('?' * len(sessions))})"
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            rows = self._db.execute(
                "SELECT question_id FROM deliveries WHERE consumer_id = ? AND "
                "((state = 'ready' AND available_at <= ?) OR (state = 'leased' AND lease_until <= ?))" + only +
                " ORDER BY available_at, question_id LIMIT ?", (consumer_id, now, now, *(sessions or ()), limit),
            ).fetchall()
            for row in rows:
                qid, token = row["question_id"], uuid.uuid4().hex
                question = self._row(self._db.execute("SELECT * FROM questions WHERE id = ?", (qid,)).fetchone())
                from .delivery_clients import notification
                self._db.execute(
                    "UPDATE deliveries SET state = 'leased', lease_token = ?, lease_until = ?, "
                    "attempts = attempts + 1, notification = COALESCE(notification, ?) WHERE question_id = ?",
                    (token, now + 60, notification(question), qid),
                )
                delivery = dict(self._db.execute("SELECT * FROM deliveries WHERE question_id = ?", (qid,)).fetchone())
                delivery["inbox_id"] = self.inbox_id
                question = self._row(self._db.execute("SELECT * FROM questions WHERE id = ?", (qid,)).fetchone())
                claimed.append({"question": question, "delivery": delivery})
            # Notices go only to a worker that names the conversations it owns and says it delivers notices.
            if notices and sessions and len(claimed) < limit:
                claimed += self._claim_notices(consumer_id, limit - len(claimed), sessions, now, desktop, desktop_cli)
        return claimed

    def acknowledge_delivery(self, qid: str, consumer_id: str, lease_token: str,
                             outcome: str, error: str | None = None, sent: bool = False) -> bool:
        """Acknowledge native admission, or retain a visible error and retry after a delay that grows with the
        attempts (10, 20, 40, then every RETRY_MAX_S seconds): an answer waiting for a busy or closed conversation
        is checked about once a minute, not every 10 seconds for hours."""
        now = time.time()
        table, key = ("notices", "id") if qid.startswith("n") else ("deliveries", "question_id")
        with self._lock, self._db:
            if outcome == "admitted":
                cur = self._db.execute(
                    f"UPDATE {table} SET state = 'admitted', admitted_at = COALESCE(admitted_at, ?), "
                    f"lease_until = NULL, last_error = NULL WHERE {key} = ? AND consumer_id = ? "
                    "AND lease_token = ? AND ((state = 'leased' AND lease_until > ?) OR state = 'admitted')",
                    (now, qid, consumer_id, lease_token, now),
                )
            elif outcome == "failed":
                # Terminal and visible: claims skip it, and the answer stays readable through check_answer.
                cur = self._db.execute(
                    f"UPDATE {table} SET state = 'failed', lease_token = NULL, lease_until = NULL, last_error = ? "
                    f"WHERE {key} = ? AND consumer_id = ? AND lease_token = ? AND state = 'leased' AND lease_until > ?",
                    (error, qid, consumer_id, lease_token, now),
                )
            else:
                cur = self._db.execute(
                    f"UPDATE {table} SET state = 'ready', available_at = ? + MIN({RETRY_MAX_S}, "
                    "10 * (1 << MIN(MAX(attempts - 1, 0), 3))), lease_token = NULL, "
                    f"lease_until = NULL, last_error = ? WHERE {key} = ? AND consumer_id = ? "
                    "AND lease_token = ? AND state = 'leased' AND lease_until > ?",
                    (now, error, qid, consumer_id, lease_token, now),
                )
                if sent and table == "notices" and cur.rowcount == 1:
                    self._db.execute("UPDATE notices SET sent_at = COALESCE(sent_at, ?) WHERE id = ?", (now, qid))
            return cur.rowcount == 1

    def set_context(self, qid: str, context: str) -> dict | None:
        """Replace a waiting question's context and raise its version. Returns None if it is not waiting.
        The same text again changes nothing, so a resent file does not mark the card as updated."""
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE questions SET context = ?, context_version = context_version + 1, context_updated_at = ? "
                "WHERE id = ? AND status = 'waiting' AND context != ?",
                (context, time.time(), qid, context),
            )
            if cur.rowcount == 0 and not self._db.execute(
                    "SELECT 1 FROM questions WHERE id = ? AND status = 'waiting'", (qid,)).fetchone():
                return None
        return self.get(qid)

    def set_aside(self, qid: str, aside: bool) -> dict | None:
        """Move a waiting question into or out of the Set aside list. Returns None if it is not waiting."""
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE questions SET set_aside_at = ? WHERE id = ? AND status = 'waiting'",
                (time.time() if aside else None, qid),
            )
            if cur.rowcount == 0:
                return None
        return self.get(qid)
