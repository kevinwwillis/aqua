"""aqua server: agents post questions, the user answers them in the web inbox, agents read the answer."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import mimetypes
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator

from . import notices
from . import dictation_status
from .dictation_status import DictationState
from .store import Store

STATIC = Path(__file__).parent / "static"
mimetypes.add_type("application/manifest+json", ".webmanifest")
mimetypes.add_type("font/woff2", ".woff2")  # the page's fonts


def static_build() -> str:
    """A fingerprint of the web page's files. The page compares it on every poll and reloads itself when a release
    changed it, because the iPad home-screen app otherwise keeps showing the old page until it is closed."""
    h = hashlib.sha256()
    for f in sorted(p for p in STATIC.rglob("*") if p.is_file()):
        h.update(f.relative_to(STATIC).as_posix().encode() + b"\0" + f.read_bytes())
    return h.hexdigest()[:12]
# No SVG: an SVG opened as a page runs its scripts on aqua's origin.
MEDIA_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "video/mp4", "video/webm", "application/pdf"}
MAX_MEDIA = 50 * 1024 * 1024


def looks_like(ctype: str, data: bytes) -> bool:
    """The file starts the way its claimed type does, so an SVG or HTML page cannot be stored as an image."""
    head = data[:16]
    return {
        "image/png": head.startswith(bytes([0x89]) + b"PNG"),
        "image/jpeg": head.startswith(bytes([0xFF, 0xD8, 0xFF])),
        "image/gif": head.startswith((b"GIF87a", b"GIF89a")),
        "image/webp": head.startswith(b"RIFF") and head[8:12] == b"WEBP",
        "video/mp4": head[4:8] == b"ftyp",
        "video/webm": head.startswith(bytes([0x1A, 0x45, 0xDF, 0xA3])),
        "application/pdf": head.startswith(b"%PDF-"),
    }.get(ctype, False)


class Option(BaseModel):
    label: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", max_length=20_000)


class Question(BaseModel):
    header: str = Field(default="", max_length=60)
    question: str = Field(min_length=1, max_length=20_000)
    options: list[Option] = Field(default_factory=list, max_length=12)
    multiSelect: bool = False
    # "choice": pick from options (one, or several with multiSelect). "verdict": one of the options for each of the
    # items, each with an optional note. "rank": the items put in order.
    kind: Literal["choice", "verdict", "rank"] = "choice"
    items: list[str] = Field(default_factory=list, max_length=50)
    recommended: list[str] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def fits_kind(self) -> "Question":
        if any(not i.strip() or len(i) > 2000 for i in self.items):
            raise ValueError("items must be non-blank and at most 2000 characters")
        if len(set(self.items)) != len(self.items):
            raise ValueError("items must be distinct")
        if self.kind == "choice" and self.items:
            raise ValueError("items are for kind 'verdict' or 'rank'")
        if self.kind != "choice" and self.multiSelect:
            raise ValueError("multiSelect is for kind 'choice'")
        if self.kind == "verdict" and (not self.items or not 2 <= len(self.options) <= 4):
            raise ValueError("a verdict question needs items and 2 to 4 options (the verdicts)")
        if self.kind == "verdict" and len({o.label for o in self.options}) != len(self.options):
            raise ValueError("a verdict question's options must be distinct")
        if self.kind == "rank" and (len(self.items) < 2 or self.options):
            raise ValueError("a rank question needs at least 2 items and no options")
        if self.recommended:
            if self.kind == "choice":
                raise ValueError("recommended is for kind 'verdict' or 'rank'")
            if self.kind == "verdict" and (len(self.recommended) != len(self.items)
                    or any(value not in {o.label for o in self.options} for value in self.recommended)):
                raise ValueError("verdict recommendations need one listed option per item, in item order")
            if self.kind == "rank" and sorted(self.recommended) != sorted(self.items):
                raise ValueError("rank recommendations must list every item exactly once")
        return self


class DeliveryRoute(BaseModel):
    consumer_id: str = Field(min_length=8, max_length=200, pattern=r"^[a-zA-Z0-9_-]+$")
    client: Literal["claude-code", "opencode", "codex-app", "codex-cli", "antigravity"]
    session_id: str = Field(min_length=1, max_length=200, pattern=r"^\S+$")


class DeliveryReceipt(BaseModel):
    consumer_id: str = Field(min_length=8, max_length=200)
    lease_token: str = Field(min_length=32, max_length=32)
    outcome: Literal["admitted", "retry", "failed"]
    error: str | None = Field(default=None, max_length=2000)
    sent: bool = False  # retry after the message was already sent once (it may sit in the client's queue)

    @model_validator(mode="after")
    def error_for_retry(self) -> "DeliveryReceipt":
        if self.outcome != "admitted" and not (self.error or "").strip():
            raise ValueError("retry needs a diagnostic without credentials or answer content")
        return self


class Ask(BaseModel):
    title: str = Field(min_length=1, max_length=80, description="A few words saying what the questions are about")
    project: str = Field(min_length=1, max_length=500, description="The agent's project folder")
    session_name: str = Field(min_length=1, max_length=200, description="The agent session's name")
    session_id: str | None = Field(default=None, max_length=200)
    host: str | None = Field(default=None, max_length=200)
    context: str = Field(default="", max_length=1_000_000, description="Markdown the user reads before answering")
    questions: list[Question] = Field(min_length=1, max_length=8)
    blocking: bool = False  # only MCP processes started before the removal send true; nothing displays or acts on it
    delivery: DeliveryRoute | None = None

    @model_validator(mode="after")
    def delivery_is_nonblocking(self) -> "Ask":
        if self.delivery:
            if self.blocking:
                raise ValueError("background delivery requires blocking=false")
            if self.session_id != self.delivery.session_id:
                raise ValueError("delivery session must match the question's originating session")
        return self

    @field_validator("title", "project", "session_name")
    @classmethod
    def not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be blank")
        return v.strip()


class Verdict(BaseModel):
    item: str
    verdict: str | None = None
    note: str = Field(default="", max_length=20_000)


class Answer(BaseModel):
    # One entry per question, in order: a string, a list of strings (multi-select, or a rank's items in order),
    # a list of verdicts (one per item), or null (skipped).
    answers: list[str | list[str] | list[Verdict] | None] = Field(default_factory=list)
    note: str = Field(default="", max_length=100_000)
    cancelled: bool = False
    context_version: int | None = Field(default=None, ge=1)  # the version of the context the user had on screen


class ContextUpdate(BaseModel):
    """The asking agent replaces the context of its own waiting question (its document changed)."""
    session_id: str = Field(min_length=1, max_length=200)
    context: str = Field(max_length=1_000_000)


# Requests that repeat every few seconds or minutes while everything works: each session's delivery claim, each
# open page's change poll and the dictation relay's heartbeat. Logged only when they fail; at one access line each
# they were 97% of the server's journal (35,070 of 35,989 lines in an hour, 2026-11-30).
QUIET_POLLS = re.compile(r"^(POST /api/deliveries/[^/?]+/claim|GET /api/changes|POST /api/dictation/relay)(\?|$)")


class QuietPolls(logging.Filter):
    """Drops uvicorn's access line for a routine poll that succeeded; every other request, and every error, stays."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            _client, method, path, _version, status = record.args
            return not (int(status) < 400 and QUIET_POLLS.match(f"{method} {path}"))
        except (TypeError, ValueError):
            return True


def quiet_polls() -> None:
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, QuietPolls) for f in access.filters):
        access.addFilter(QuietPolls())


class RelayHeartbeat(BaseModel):
    """The dictation relay announces where the page can reach it and whether it can use Claude's login."""
    url: str | None = Field(default=None, max_length=300, pattern=r"^wss://[a-z0-9.-]+(:\d{1,5})?/dictate$")
    problem: Literal["", "no-route"] = ""
    login: Literal["ok", "expired", "missing"]
    login_expires_at: float | None = None
    detail: str = Field(default="", max_length=300)


class ProbeVerdict(BaseModel):
    ok: bool
    error: str = Field(default="", max_length=500)


class Aside(BaseModel):
    aside: bool


class Login(BaseModel):
    token: str = Field(max_length=1000)


def answer_problem(q: dict, ans) -> str | None:
    """Why this answer does not fit its question's kind, or None. Choice answers stay free-form (the user can type
    their own); a verdict needs one entry per item, in order, each a listed verdict or none; a rank needs every
    item exactly once."""
    kind, items = q.get("kind", "choice"), q.get("items", [])
    if ans is None:
        return None
    if kind == "rank":
        if not isinstance(ans, list) or sorted(map(str, ans)) != sorted(items):
            return "a rank answer lists every item exactly once"
    elif kind == "verdict":
        allowed = {o["label"] for o in q.get("options", [])}
        if not isinstance(ans, list) or [getattr(v, "item", None) for v in ans] != items:
            return "a verdict answer has one entry per item, in the question's order"
        if any(v.verdict is not None and v.verdict not in allowed for v in ans):
            return f"each verdict is one of {sorted(allowed)} or none"
    elif isinstance(ans, list) and ans and not all(isinstance(x, str) for x in ans):
        return "a choice answer is text or a list of text"
    return None


LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def request_host(header: str) -> str:
    """The host name of a Host header, without its port ('[::1]:8460' -> '::1')."""
    header = header.strip().lower()
    if header.startswith("["):
        return header[1:header.find("]")] if "]" in header else header
    return header.rsplit(":", 1)[0] if header.count(":") == 1 else header


def create_app(data_dir: Path | None = None, token: str | None = None,
               allowed_hosts: list[str] | None = None) -> FastAPI:
    """token (or AQUA_TOKEN): when set, the API and media need it; agents send it as a Bearer header, browsers get it
    as a cookie once per device by opening the page at /#token=<token>. Unset: no login, for a server only its user
    can reach.

    allowed_hosts (or AQUA_ALLOWED_HOSTS, comma-separated): the host names the server answers to; others get 400, so
    a web page cannot reach a local server by pointing its own domain at 127.0.0.1 (DNS rebinding). Default: the
    local names, or any name when a token is set. "*" allows any name."""
    data_dir = Path(data_dir or os.environ.get("AQUA_DATA", "data"))
    token = (os.environ.get("AQUA_TOKEN", "") if token is None else token).strip()
    if allowed_hosts is None:
        env_hosts = [h.strip().lower() for h in os.environ.get("AQUA_ALLOWED_HOSTS", "").split(",") if h.strip()]
        allowed_hosts = env_hosts or (["*"] if token else list(LOCAL_HOSTS))
    hosts = {request_host(h) if h != "*" else "*" for h in allowed_hosts}
    store = Store(data_dir / "aqua.db")
    media_dir = data_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    changed = asyncio.Event()  # replaced on every change; waiters wait on the current one
    state = {"event": changed, "version": 0}
    build = static_build()

    def bump() -> None:
        state["version"] += 1
        old = state["event"]
        state["event"] = asyncio.Event()
        old.set()

    dictation = DictationState(data_dir)

    @asynccontextmanager
    async def lifespan(_app):
        quiet_polls()  # after uvicorn has set up its loggers
        # The dictation watchdog (dictation_status.py) runs only where alerts are configured.
        alert_url = os.environ.get("AQUA_ALERT_URL", "").strip()
        watching = asyncio.create_task(dictation.watch(alert_url)) if alert_url else None
        try:
            yield
        finally:
            if watching:
                watching.cancel()

    app = FastAPI(title="aqua", docs_url="/api/docs", openapi_url="/api/openapi.json", lifespan=lifespan)

    @app.get("/api/config")
    async def config() -> dict:
        """Settings the page needs: the dictation relay's address and state (dictation_status.py)."""
        return dictation.config()

    def relay_only(request: Request) -> None:
        # The heartbeat decides where the page sends microphone audio: only the relay's own token may set it.
        if not dictation_status.token_ok(request.headers.get("x-aqua-relay-token", "")):
            raise HTTPException(403, "relay token required (AQUA_DICTATION_RELAY_TOKEN)")

    @app.post("/api/dictation/relay")
    async def relay_heartbeat(body: RelayHeartbeat, request: Request) -> dict:
        relay_only(request)
        if body.url is None and body.problem != "no-route":
            raise HTTPException(422, "url is required unless problem is no-route")
        dictation.heartbeat(body.model_dump())
        return {"stored": True}

    @app.post("/api/dictation/probe")
    async def probe_verdict(body: ProbeVerdict, request: Request) -> dict:
        relay_only(request)
        dictation.probe(body.model_dump())
        return {"stored": True}

    @app.post("/api/questions", status_code=201)
    async def ask(body: Ask) -> dict:
        # A card always needs its context. An agent tool started before context_file existed silently drops that
        # argument and would send an empty card; refusing it turns that into an error the agent sees.
        if not body.context.strip():
            raise HTTPException(422, "the card has no context text. If you passed context_file, this aqua tool "
                                     "predates it: pass the text as context, or restart the session")
        q = store.create(body.model_dump())
        bump()
        return q

    @app.get("/api/questions")
    async def list_questions(status: str = Query("waiting")) -> dict:
        if status not in ("waiting", "answered", "withdrawn"):
            raise HTTPException(400, "status must be waiting, answered or withdrawn")
        # every waiting question is listed; history is capped
        return {"version": state["version"], "build": build, "items": store.list(status, limit=None if status == "waiting" else 200)}

    @app.get("/api/changes")
    async def changes(since: int = Query(0), wait: float = Query(25, ge=0, le=60)) -> dict:
        """Long-poll for the inbox: returns as soon as anything changed after `since`."""
        if state["version"] == since and wait:
            try:
                await asyncio.wait_for(state["event"].wait(), timeout=wait)
            except TimeoutError:
                pass
        return {"version": state["version"], "build": build}

    @app.get("/api/questions/{qid}")
    async def get_question(qid: str) -> dict:
        q = store.get(qid)
        if not q:
            raise HTTPException(404, "no such question")
        return q

    @app.get("/api/questions/{qid}/delivery")
    async def delivery_status(qid: str) -> dict:
        # A notice's status needs its sender's token: GET /api/notices/{id}.
        delivery = None if qid.startswith("n") else store.delivery(qid)
        if delivery is None:
            raise HTTPException(404, "question has no registered background delivery")
        return delivery

    @app.post("/api/deliveries/{consumer_id}/claim")
    async def claim_deliveries(consumer_id: str, limit: int = Query(10, ge=1, le=50),
                               session: list[str] | None = Query(None),
                               want_notices: bool = Query(False, alias="notices"),
                               desktop: str | None = Query(None, max_length=200),
                               desktop_session: str | None = Query(None, max_length=200)) -> dict:
        # `session`, repeated: claim only for these conversations. Absent: any (older workers).
        # `notices`: the worker delivers card-less notices too (only for the conversations it names). `desktop` and
        # `desktop_session`: the desktop app conversation it runs in, and that conversation's current session.
        if desktop is not None and not (notices.DESKTOP.match(desktop) and desktop_session
                                        and notices.SESSION.match(desktop_session)):
            raise HTTPException(422, "desktop needs a local_ id and desktop_session a Claude Code session id")
        if session is not None and len(session) > 200:
            raise HTTPException(422, "at most 200 sessions per claim")
        return {"items": store.claim_deliveries(consumer_id, limit, session, want_notices, desktop, desktop_session)}

    @app.post("/api/notices")
    async def add_notice(request: Request) -> dict:
        """An allowed sender wakes an allowed conversation with the target's fixed message (notices.py).
        The body is read here, not by the request parser, so that every refusal, a malformed one too, is logged."""
        sender = target_name = "?"
        authenticated = False  # the sender proved its token
        try:
            try:
                body = await request.json()
            except ValueError:
                raise notices.Refused(422, "body is not JSON") from None
            if not isinstance(body, dict):
                raise notices.Refused(422, "body must be an object with sender, target and fields")
            sender, target_name = str(body.get("sender", "?")), str(body.get("target", "?"))
            if not isinstance(body.get("sender"), str) or not isinstance(body.get("target"), str):
                raise notices.Refused(422, "sender and target must be text")
            cfg = notices.load(data_dir / "notices.json")
            token = request.headers.get("x-aqua-sender-token", "")
            notices.authenticate(cfg, sender, token)
            authenticated = True
            target = notices.authorize(cfg, sender, token, target_name)
            text = notices.render(target, body.get("fields", {}))
            n = store.add_notice(sender, target_name, target, text, int(target["per_hour"]),
                                 float(target.get("expires_after", 3600)))
        except notices.Refused as e:
            if e.status != 429:  # the store logged the rate cap itself
                # Rows under a name that did not prove its token are marked, so they are not taken for the sender's.
                outcome = "refused" if authenticated or e.status == 503 else "refused-unauthenticated"
                store.log_notice(sender, target_name, outcome, e.detail or e.reason)
            raise HTTPException(e.status, e.reason) from None
        except Exception as e:  # a settings value the checks did not foresee: refuse and log, never an unlogged 500
            store.log_notice(sender, target_name, "refused", f"server error: {type(e).__name__}: {e}")
            raise HTTPException(503, "notices are unavailable; see the server's notice log") from None
        return n

    @app.get("/api/notices/{nid}")
    async def notice_status(nid: str, request: Request) -> dict:
        n = store.notice(nid) if nid.startswith("n") else None
        try:
            cfg = notices.load(data_dir / "notices.json")
            if n:
                notices.authorize(cfg, n["sender"], request.headers.get("x-aqua-sender-token", ""), n["target"])
        except notices.Refused:
            n = None
        if not n:
            raise HTTPException(404, "no such notice for this sender")
        return n

    @app.post("/api/questions/{qid}/delivery")
    async def acknowledge_delivery(qid: str, body: DeliveryReceipt) -> dict:
        before = store.delivery(qid) or {}
        if not store.acknowledge_delivery(qid, body.consumer_id, body.lease_token, body.outcome, body.error, body.sent):
            raise HTTPException(409, "delivery lease is absent, expired, or owned by another worker")
        after = store.delivery(qid) or {}
        # Open pages reload only when something they show changed, not on every retry of a waiting delivery.
        if body.outcome != "retry" or before.get("last_error") != after.get("last_error"):
            bump()
        return after

    @app.post("/api/questions/{qid}/answer")
    async def answer(qid: str, body: Answer) -> dict:
        q = store.get(qid)
        if not q:
            raise HTTPException(404, "no such question")
        if not body.cancelled and len(body.answers) != len(q["questions"]):
            raise HTTPException(422, f"expected {len(q['questions'])} answers, got {len(body.answers)}")
        if not body.cancelled:
            for i, (item, ans) in enumerate(zip(q["questions"], body.answers)):
                if problem := answer_problem(item, ans):
                    raise HTTPException(422, f"answer {i + 1}: {problem}")
        done = store.finish(qid, "answered", body.model_dump())
        if not done:
            raise HTTPException(409, f"question is already {store.get(qid)['status']}")
        bump()
        return done

    @app.put("/api/questions/{qid}/context")
    async def update_context(qid: str, body: ContextUpdate) -> dict:
        """Only the session that asked may change the text, and only while the question waits."""
        q = store.get(qid)
        if not q:
            raise HTTPException(404, "no such question")
        if not q["session_id"] or q["session_id"] != body.session_id:
            raise HTTPException(403, "only the asking session can change this question's context")
        before = q["context_version"]
        done = store.set_context(qid, body.context)
        if not done:
            raise HTTPException(409, f"question is already {store.get(qid)['status']}")
        if done["context_version"] != before:
            bump()
        return done

    @app.post("/api/questions/{qid}/aside")
    async def set_aside(qid: str, body: Aside) -> dict:
        """The user's "Set aside" list: the question stays waiting for the agent, out of the main list."""
        q = store.get(qid)
        if not q:
            raise HTTPException(404, "no such question")
        done = store.set_aside(qid, body.aside)
        if not done:
            raise HTTPException(409, f"question is already {q['status']}")
        bump()
        return done

    @app.delete("/api/questions/{qid}")
    async def withdraw(qid: str) -> dict:
        """The agent takes its question back (it no longer needs the answer)."""
        q = store.get(qid)
        if not q:
            raise HTTPException(404, "no such question")
        done = store.finish(qid, "withdrawn", None)
        if not done:
            raise HTTPException(409, f"question is already {q['status']}")
        bump()
        return done

    @app.get("/api/questions/{qid}/wait")
    async def wait_answer(qid: str, wait: float = Query(50, ge=0, le=60)) -> dict:
        """Long-poll for the agent: returns when the question leaves 'waiting', or after `wait` seconds."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while True:
            q = store.get(qid)
            if not q:
                raise HTTPException(404, "no such question")
            left = deadline - loop.time()
            if q["status"] != "waiting" or left <= 0:
                return q
            try:
                await asyncio.wait_for(state["event"].wait(), timeout=left)
            except TimeoutError:
                pass

    @app.post("/api/media", status_code=201)
    async def upload(file: UploadFile, request: Request) -> dict:
        ctype = file.content_type or mimetypes.guess_type(file.filename or "")[0] or ""
        if ctype not in MEDIA_TYPES:
            raise HTTPException(415, f"unsupported media type {ctype!r}")
        data = await file.read(MAX_MEDIA + 1)
        if len(data) > MAX_MEDIA:
            raise HTTPException(413, "file over 50 MB")
        if not looks_like(ctype, data):
            raise HTTPException(415, f"the file's contents are not {ctype}")
        ext = mimetypes.guess_extension(ctype) or ""
        name = hashlib.sha256(data).hexdigest()[:24] + ext
        (media_dir / name).write_bytes(data)
        return {"url": f"/media/{name}"}

    @app.get("/media/{name}")
    async def media(name: str) -> FileResponse:
        path = (media_dir / name).resolve()
        if path.parent != media_dir.resolve() or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, headers={"X-Content-Type-Options": "nosniff"})

    @app.post("/api/login")
    async def login(body: Login, request: Request) -> JSONResponse:
        """The page trades the token (from its #token= address, which never reaches the server) for a cookie."""
        if token and not hmac.compare_digest(body.token.encode(), token.encode()):
            raise HTTPException(401, "wrong token")
        r = JSONResponse({"ok": True})
        if token:
            r.set_cookie("aqua_token", token, max_age=400 * 86400, httponly=True, samesite="strict",
                         secure=request.url.scheme == "https")
        return r

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> FileResponse:
        # Browsers ask for this path on their own; the page itself links icons/favicon.svg.
        return FileResponse(STATIC / "icons" / "icon-192.png", media_type="image/png")

    app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")

    @app.middleware("http")
    async def require_token(request: Request, call_next):
        # The page's own files hold no questions, so they load without the token; the API and media need it.
        path = request.url.path
        if token and path != "/api/login" and (path.startswith("/api/") or path.startswith("/media/")):
            auth = request.headers.get("authorization", "")
            given = auth[7:] if auth.lower().startswith("bearer ") else request.cookies.get("aqua_token", "")
            if not hmac.compare_digest(given.encode(), token.encode()):
                return JSONResponse({"detail": "aqua token required"}, 401)
        return await call_next(request)

    @app.middleware("http")
    async def revalidate(request: Request, call_next):
        # Without a Cache-Control header Safari picks its own freshness from Last-Modified and kept the iPad on an
        # old page for hours after a release, through app restarts. no-cache: keep the file, but ask every time
        # (a 304 when nothing changed).
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-cache")
        # Images and links in a question's context point at other sites; they need not learn this server's address.
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    @app.middleware("http")
    async def check_host(request: Request, call_next):
        # Added last, so it runs first.
        if "*" not in hosts and request_host(request.headers.get("host", "")) not in hosts:
            return JSONResponse({"detail": "unknown host; add it to AQUA_ALLOWED_HOSTS"}, 400)
        return await call_next(request)

    return app


def main() -> None:
    import uvicorn

    host = os.environ.get("AQUA_HOST", "127.0.0.1")
    port = int(os.environ.get("AQUA_PORT", "18451"))
    uvicorn.run(create_app(), host=host, port=port, log_level="info")
