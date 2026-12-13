"""Keep a waiting card's text in step with the document it was asked from.

The agent asks with a document path; this process watches that file while the card waits. After an edit, it waits
for the file to stay unchanged for QUIET seconds (so a run of small edits arrives as one update), then sends the new
text. It stops following a card once the card is answered or withdrawn. Nothing is persisted: when this process
ends, edits no longer reach the card, which keeps the last text it received.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

QUIET = 3.0  # seconds a changed file must stay unchanged before it is sent
TICK = 1.0  # seconds between looks at the followed files
STATUS_EVERY = 60.0  # seconds between checks that a followed card still waits
MAX_BYTES = 1_000_000  # the server's context limit

# Sends the new text: (question_id, session_id, markdown) -> HTTP status of the update.
Send = Callable[[str, str, str], Awaitable[int]]
# Reads the card's status: question_id -> "waiting", "answered", "withdrawn", or None when unknown.
Status = Callable[[str], Awaitable[str | None]]
# Turns the document's raw text into card text (uploads local images): (text, base folder) -> markdown.
Render = Callable[[str, Path], Awaitable[str]]


def read_document(path: Path) -> str:
    """The document's text, or ValueError with a reason an agent can act on."""
    if not path.is_absolute():
        raise ValueError(f"context_file must be an absolute path: {path}")
    if not path.is_file():
        raise ValueError(f"context_file does not exist: {path}")
    if path.stat().st_size > MAX_BYTES:
        raise ValueError(f"context_file is over 1 MB: {path}")
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"context_file is not UTF-8 text: {path}") from None


def file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        s = path.stat()
        return s.st_mtime_ns, s.st_size
    except OSError:
        return None


RETRY_FIRST, RETRY_MAX = 2.0, 60.0  # seconds before retrying a failed send; doubles each time up to RETRY_MAX


@dataclass
class Followed:
    path: Path
    session_id: str
    sent_hash: str
    stamp: tuple[int, int] | None
    changed_at: float | None = None  # when a new stamp was first seen; None while the file matches what was sent
    status_checked: float = 0.0
    retry_at: float = 0.0  # no send before this time (after a failure)
    retry_delay: float = 0.0
    refused_hash: str = ""  # text the server refused (too long, invalid); not sent again until the file changes


class ContextFollower:
    def __init__(self, send: Send, status: Status, render: Render, clock=time.monotonic):
        self._send, self._status, self._render, self._clock = send, status, render, clock
        self.cards: dict[str, Followed] = {}

    def follow(self, qid: str, path: Path, session_id: str, sent_text: str,
               stamp: tuple[int, int] | None = None) -> None:
        """stamp: the file's stamp taken before sent_text was read, so an edit made while the card was being
        created is still seen as a change."""
        self.cards[qid] = Followed(path, session_id, hashlib.sha256(sent_text.encode()).hexdigest(),
                                   stamp if stamp is not None else file_stamp(path), status_checked=self._clock())

    def stop(self, qid: str) -> None:
        self.cards.pop(qid, None)

    def _retry(self, card: Followed, now: float) -> None:
        card.retry_delay = min(RETRY_MAX, card.retry_delay * 2 or RETRY_FIRST)
        card.retry_at, card.changed_at = now + card.retry_delay, now - QUIET

    async def tick(self) -> None:
        now = self._clock()
        for qid, card in list(self.cards.items()):
            if now - card.status_checked >= STATUS_EVERY:
                card.status_checked = now
                if await self._status(qid) not in ("waiting", None):
                    self.stop(qid)
                    continue
            stamp = await asyncio.to_thread(file_stamp, card.path)  # never block the tool server on a slow disk
            if stamp is None:  # moved or deleted: keep the last text, look again later
                continue
            if stamp != card.stamp:
                card.stamp, card.changed_at = stamp, now
                continue
            if card.changed_at is None or now - card.changed_at < QUIET or now < card.retry_at:
                continue
            card.changed_at = None
            try:
                text = await asyncio.to_thread(read_document, card.path)
            except (ValueError, OSError):
                continue  # half-written or too large: wait for the next edit
            digest = hashlib.sha256(text.encode()).hexdigest()
            if digest in (card.sent_hash, card.refused_hash):
                continue
            try:
                markdown = await self._render(text, card.path.parent)
                code = 413 if len(markdown) > MAX_BYTES else await self._send(qid, card.session_id, markdown)
            except Exception:  # network or upload trouble: retry later
                self._retry(card, now)
                continue
            if code == 200:
                card.sent_hash, card.retry_delay = digest, 0.0
            elif code in (403, 404, 409):  # not ours, gone, or no longer waiting
                self.stop(qid)
            elif code in (408, 429) or code >= 500:  # the server may take it later
                self._retry(card, now)
            else:  # this text was refused (too long, invalid): wait for the next edit
                card.refused_hash, card.retry_delay = digest, 0.0

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                pass  # following is a convenience; it must never take the tool server down
            await asyncio.sleep(TICK)
