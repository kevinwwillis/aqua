"""aqua MCP server (stdio): the tools agents ask, check and withdraw questions with."""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import os
import re
import shutil
import socket
import sqlite3
import stat
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Literal

import httpx
from mcp.server.mcpserver import MCPServer, Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from . import cli
from . import antigravity_delivery as antigravity
from . import gateway_relay
from .delivery_clients import consumer_id as _consumer_id
from .delivery_clients import (
    gateway_admit,
    gateway_socket_path_ok,
    gateway_socket_verified,
    gateway_token_url_ok,
    gateway_unix_socket_from_url,
    gateway_unix_url_ok,
    opencode_admit,
)
from .delivery_worker import BackgroundDelivery
from .claude_delivery import BindingStore, ClaudeAdmission, default_store, cached_ancestry
from .delivery_clients import DeliveryError
from .claude_delivery import origin as claude_origin
from .codex_delivery import (
    AdmissionJournal,
    CodexAdmission,
    CodexCliAdmission,
    _THREAD_ID as _CODEX_THREAD_ID,
    codex_thread_info,
    default_codex_journal,
    discover_codex_bridge,
)
from .context_follow import MAX_BYTES, ContextFollower, file_stamp, read_document

USER = cli.user_name()
_QUESTION_ID = re.compile(r"^[0-9a-f]{12}$")


def _existing_non_socket(path_str: str) -> bool:
    """True only when a configured Unix socket path already exists as a non-socket (e.g. regular file or dir)."""
    try:
        return not stat.S_ISSOCK(os.stat(path_str).st_mode)
    except OSError:
        return False


def _native_ready(node: Path) -> bool:
    return node.is_absolute() and node.is_file() and (
        Path(__file__).parent / "native/node_modules/@opencode/client/package.json").is_file()


def _desktop_here() -> tuple[str, str] | None:
    """The Claude desktop app conversation this process runs in, and its current Claude Code session id. The app
    starts each conversation's Claude Code process with CLAUDE_CODE_HOST_SESSION_ID, which /clear keeps, and
    records the conversation's current session in its own session record."""
    host = os.environ.get("CLAUDE_CODE_HOST_SESSION_ID", "")
    current = cli.desktop_session().get("cliSessionId") if host else None
    return (host, current) if host and isinstance(current, str) and current else None


STORE_ERRORS = (sqlite3.Error, OSError, DeliveryError)


@asynccontextmanager
async def lifespan(_server):
    # Resolve the inbox once: creation, claims and receipts must use the same inbox even if config changes.
    url = cli.base_url()
    installation_id = cli.setting("consumer_id")
    native_client = cli.setting("native_client") or "opencode"
    consumer_binding = installation_id + ":" + native_client
    store_error = None
    consumer_override = None
    gateway_route = None
    effective_client = native_client
    codex_home: Path | None = None
    if native_client == "opencode":
        profile = Path(cli.setting("opencode_service_file"))
        node = Path(cli.setting("node_path"))
        ready = bool(installation_id) and profile.is_absolute() and _native_ready(node)
        admit = partial(opencode_admit, node, service_file=profile)
        # An OpenCode server a chat app's gateway runs gets its input through that gateway (chat_gateway_socket or
        # chat_gateway_url), so an answer notice is a turn the chat can see and stop; a session the gateway does not
        # run keeps the direct route.
        env_socket = os.environ.get("AQUA_CHAT_GATEWAY_SOCKET", "").strip()
        env_url = os.environ.get("AQUA_CHAT_GATEWAY_URL", "").strip()
        gateway_socket = cli.setting("chat_gateway_socket")
        gateway_url = cli.setting("chat_gateway_url")
        gateway_client = cli.setting("chat_gateway_client")
        client_module = Path(gateway_client) if gateway_client else None
        if env_socket:
            selected_socket, selected_url = env_socket, None
        elif env_url.startswith("ws+unix:"):
            selected_socket, selected_url = None, env_url
        elif gateway_socket:
            selected_socket, selected_url = gateway_socket, None
        elif gateway_url:
            selected_socket, selected_url = None, gateway_url
        else:
            selected_socket, selected_url = None, None
        if selected_socket is not None or selected_url is not None:
            if client_module is not None and (
                not client_module.is_absolute() or str(client_module).startswith(("\\\\", "//"))
                or not client_module.is_file()
            ):
                ready, store_error = False, "Aqua chat_gateway_client must be an absolute path to an existing file"
            elif selected_socket is not None:
                if not gateway_socket_path_ok(selected_socket):
                    ready, store_error = False, "Aqua chat_gateway_socket must be an absolute POSIX path"
                elif _existing_non_socket(selected_socket):
                    ready, store_error = False, "Aqua chat_gateway_socket exists but is not a Unix socket"
                elif client_module is None:
                    ready, store_error = False, "Aqua chat_gateway_socket requires chat_gateway_client"
                admit = partial(gateway_admit, node, None, fallback=admit,
                                socket_path=selected_socket, client_module=client_module)
            elif selected_url.startswith("ws+unix:"):
                if not gateway_unix_url_ok(selected_url):
                    ready, store_error = False, "Aqua ws+unix chat_gateway_url is invalid"
                else:
                    sock_only = gateway_unix_socket_from_url(selected_url)
                    if sock_only and _existing_non_socket(sock_only):
                        ready, store_error = False, "Aqua ws+unix chat_gateway_url path exists but is not a Unix socket"
                    elif client_module is None:
                        ready, store_error = False, "Aqua ws+unix chat_gateway_url requires chat_gateway_client"
                admit = partial(gateway_admit, node, selected_url, fallback=admit, client_module=client_module)
            else:
                gateway_token = cli.setting("chat_gateway_token_file")
                token_file = Path(gateway_token) if gateway_token else None
                if token_file is not None:
                    if not token_file.is_absolute() or str(token_file).startswith(("\\\\", "//")):
                        ready, store_error = False, "Aqua chat_gateway_token_file must be an absolute local path"
                    elif not gateway_token_url_ok(selected_url):
                        ready, store_error = False, "Aqua chat_gateway_token_file requires a loopback ws:// or wss:// chat_gateway_url"
                    elif token_file.is_symlink() or not token_file.is_file():
                        ready, store_error = False, "Aqua chat_gateway_token_file is missing or not a regular file"
                admit = partial(gateway_admit, node, selected_url, fallback=admit,
                                token_file=token_file, client_module=client_module)
    elif native_client in ("codex", "codex-app", "codex-cli"):
        codex_home_raw = os.environ.get("CODEX_HOME", "").strip()
        profile = Path(codex_home_raw or Path.home() / ".codex").resolve()
        codex_home = profile
        io_notify_socket = os.environ.get("IO_GATEWAY_NOTIFY_SOCKET", "").strip()
        pipe_path = os.environ.get("CODEX_APP_TOOLS_PIPE_PATH", "").strip()
        if native_client in ("codex", "codex-cli") and io_notify_socket:
            # Gateway-hosted Codex worker: route via persistent aqua-gateway-relay over notify.sock.
            effective_client = "codex-cli"
            profile, admit = gateway_relay.state_folder(), None
            ready = bool(installation_id) and profile.is_absolute()
            if installation_id and gateway_socket_path_ok(io_notify_socket):
                consumer_override = gateway_relay.gateway_consumer(installation_id, "codex", io_notify_socket)
            if ready and not gateway_socket_verified(io_notify_socket):
                ready, store_error = False, "Aqua IO_GATEWAY_NOTIFY_SOCKET is not a verified owner-only Unix socket"
            if ready and consumer_override is not None:
                gateway_route = {
                    "socket": io_notify_socket,
                    "lane": "codex",
                    "state_dir": profile,
                    "url": url,
                    "consumer": consumer_override,
                }
        elif native_client == "codex-app" or (native_client == "codex" and pipe_path):
            effective_client = "codex-app"
            configured_profile_raw = cli.setting("codex_profile")
            configured_profile = Path(configured_profile_raw) if configured_profile_raw else profile
            node_raw = os.environ.get("CODEX_MCP_NODE_PATH", "").strip() or cli.setting("node_path") or (shutil.which("node") or "")
            node = Path(node_raw) if node_raw else Path("")
            bridge_raw = cli.setting("codex_bridge_path")
            bridge = Path(bridge_raw) if bridge_raw else (discover_codex_bridge(profile) or Path(""))
            journal_raw = cli.setting("delivery_journal")
            journal = Path(journal_raw) if journal_raw else default_codex_journal("codex-app")
            ready = (bool(installation_id) and profile.is_dir() and configured_profile.is_absolute()
                     and configured_profile.resolve() == profile
                     and node.is_absolute() and node.is_file() and bridge.is_absolute() and bridge.is_file()
                     and journal.is_absolute() and bool(pipe_path)
                     and os.environ.get("CODEX_APP_TOOLS_CALLER_HOST_ID", "local") == "local")
            admit = None
            if ready:
                try:
                    admit = CodexAdmission(node, bridge, AdmissionJournal(journal), str(profile.resolve()), dict(os.environ))
                except STORE_ERRORS as e:
                    ready, store_error = False, f"Aqua delivery journal unavailable ({type(e).__name__}: {e})"
            # A consumer must never claim prior work against an empty replacement journal. Moving the
            # journal is an installation migration, not a runtime configuration toggle.
            consumer_binding = installation_id + ":codex-app\0" + os.path.normcase(str(journal.resolve()))
        else:
            effective_client = "codex-cli"
            configured_profile_raw = cli.setting("codex_profile")
            configured_profile = Path(configured_profile_raw) if configured_profile_raw else profile
            codex_raw = (cli.setting("codex_cli_path") or os.environ.get("CODEX_APP_RUNTIME_CLI_PATH", "").strip()
                         or (shutil.which("codex") or ""))
            codex_bin = Path(codex_raw) if codex_raw else Path("")
            journal_raw = cli.setting("codex_cli_journal") or cli.setting("delivery_journal")
            journal = Path(journal_raw) if journal_raw else default_codex_journal("codex-cli")
            ready = (bool(installation_id) and profile.is_dir() and configured_profile.is_absolute()
                     and configured_profile.resolve() == profile
                     and codex_bin.is_absolute() and codex_bin.is_file()
                     and (os.name == "nt" or os.access(codex_bin, os.X_OK))
                     and journal.is_absolute())
            admit = None
            if ready:
                try:
                    admit = CodexCliAdmission(codex_bin, AdmissionJournal(journal), str(profile.resolve()), dict(os.environ))
                except STORE_ERRORS as e:
                    ready, store_error = False, f"Aqua delivery journal unavailable ({type(e).__name__}: {e})"
            consumer_binding = installation_id + ":codex-cli\0" + os.path.normcase(str(journal.resolve()))
    elif native_client == "claude-code":
        # The hook records each Aqua call's conversation and its inbox; the same file journals sends.
        profile = Path(cli.setting("claude_binding_store") or default_store())
        ready = bool(installation_id) and profile.is_absolute()
        bindings = admit = None
        if ready:
            try:
                bindings = BindingStore(profile)
                ancestry = cached_ancestry()
                admit = ClaudeAdmission(bindings, ancestry=ancestry)
            except STORE_ERRORS as e:
                ready, store_error = False, f"Aqua binding store unavailable ({type(e).__name__}: {e})"
    elif native_client == antigravity.CLIENT:
        # Gateway-hosted `agy acp` workers receive an explicit per-process IO_GATEWAY_NOTIFY_SOCKET env var and
        # deliver through the persistent aqua-gateway-relay (so answers still wake idle-reaped sessions). Desktop
        # and standalone `agy` never set that env var (or run under language_server) and keep the per-PID relay.
        io_notify_socket = os.environ.get("IO_GATEWAY_NOTIFY_SOCKET", "").strip()
        engine = antigravity.engine_pid()
        if io_notify_socket and antigravity.engine_kind(engine) == "agy":
            profile, admit = gateway_relay.state_folder(), None
            ready = bool(installation_id) and profile.is_absolute()
            if installation_id and gateway_socket_path_ok(io_notify_socket):
                # Compute consumer identity independent of socket/relay readiness so check_answer and
                # withdraw_question still match owned cards if a respawned session wakes during a brief restart.
                consumer_override = gateway_relay.gateway_consumer(installation_id, antigravity.CLIENT, io_notify_socket)
            if ready and not gateway_socket_verified(io_notify_socket):
                ready, store_error = False, "Aqua IO_GATEWAY_NOTIFY_SOCKET is not a verified owner-only Unix socket"
            if ready and consumer_override is not None:
                gateway_route = {
                    "socket": io_notify_socket,
                    "lane": antigravity.CLIENT,
                    "state_dir": profile,
                    "url": url,
                    "consumer": consumer_override,
                }
        else:
            # The relay Antigravity starts does the sending; this process only checks, at each ask, that it is there.
            profile, admit = antigravity.state_folder(), None
            ready = bool(installation_id) and profile.is_absolute()
            store_error = antigravity.settings_conflict(url, installation_id) if ready else None
            if store_error:
                ready = False
            if ready:
                try:
                    chats = antigravity.ChatStore(profile)
                    chats.serving(engine)
                except STORE_ERRORS as e:
                    ready, store_error = False, f"Aqua chat store unavailable ({type(e).__name__}: {e})"
    else:
        profile, ready, admit = Path("."), False, None
    consumer = consumer_override or _consumer_id(consumer_binding, profile)
    headers = cli.auth_headers()
    state = {"url": url, "headers": headers, "consumer": consumer, "ready": ready, "client": effective_client,
             "store_error": store_error}
    if native_client == "claude-code":
        state["bindings"] = bindings
    if codex_home is not None:
        state["codex_home"] = codex_home
    if gateway_route is not None:
        state["gateway_relay"] = gateway_route
    elif native_client == antigravity.CLIENT and ready:
        state["chats"], state["engine"] = chats, engine
    async with httpx.AsyncClient(base_url=url, headers=headers, timeout=15) as api:
        state["api"] = api
        state["follower"] = follower = _follower(state)
        following = asyncio.create_task(follower.run())
        try:
            if ready and admit:
                # Claude Code: this process writes only to conversations in its own Claude Code process.
                own = (lambda: bindings.owned_sessions(ancestry())) if native_client == "claude-code" else None
                desktop = _desktop_here if native_client == "claude-code" else None
                worker = BackgroundDelivery(api, consumer, admit, sessions=own, desktop=desktop)
                async with worker.running():
                    yield state
            else:
                yield state
        finally:
            following.cancel()


def _follower(state: dict) -> ContextFollower:
    """Sends a waiting card's new text when the document it was asked from changes."""
    async def send(qid: str, session_id: str, markdown: str) -> int:
        r = await state["api"].put(f"/api/questions/{qid}/context", json={"session_id": session_id, "context": markdown})
        return r.status_code

    async def status(qid: str) -> str | None:
        try:
            r = await state["api"].get(f"/api/questions/{qid}")
            return r.json().get("status") if r.status_code == 200 else ("gone" if r.status_code == 404 else None)
        except (httpx.HTTPError, ValueError):
            return None

    async def render(text: str, base: Path) -> str:
        return await _render(text, base, state)

    return ContextFollower(send, status, render)

server = MCPServer(
    name="aqua",
    instructions=(
        f"Ask {USER} questions through aqua. Write everything they should read first (findings, numbers, links, local "
        f"image paths) as a markdown document at full length and pass its path as `context_file`; edit that file to "
        f"fix the waiting card. {USER} reads it in the aqua inbox, not in this chat. "
        "Give every question set a short `title`. Asking returns immediately. Keep independent work moving; "
        "the background delivery worker sends a short answer-ready message when the originating client's native route is available. "
        "Delivery stays pending while that route is unavailable. The delivered message only says the answer is "
        "ready; read the answer once with check_answer. Never ask in chat. "
        "Use one topic per card; send unrelated topics as separate calls back to back. A path written inside "
        "`context` is not read; use `context_file`. Recommendations are proposals, never approval."
    ),
    lifespan=lifespan,
)


class Option(BaseModel):
    label: str = Field(description="The choice, a few words")
    description: str = Field(default="", description="What picking it means (markdown)")


class Question(BaseModel):
    question: str = Field(description="The question (markdown)")
    header: str = Field(default="", description="Short label, a word or two")
    options: list[Option] = Field(default_factory=list, description="Choices; the user can always type their own answer")
    multiSelect: bool = Field(default=False, description="The user may pick several options (kind 'choice')")
    kind: Literal["choice", "verdict", "rank"] = Field(default="choice", description=(
        "choice: pick from options. verdict: one of the options (2-4, e.g. Approve / Reject) for each of the items, "
        "each with an optional note. rank: put the items in order (no options)"))
    items: list[str] = Field(default_factory=list, description="The items of a verdict or rank question")
    recommended: list[str] = Field(default_factory=list, description=(
        "Optional proposals, never answers: for verdict, one listed option label per item in item order; "
        "for rank, every item label exactly once in recommended order. Empty means no recommendations."))


async def _call(fn, *args):
    """Run a CLI helper in a thread; its SystemExit (server error) becomes a tool error instead of ending the server."""
    try:
        return await asyncio.to_thread(fn, *args)
    except SystemExit as e:
        raise ToolError(str(e)) from None


def _upload_once(path: Path, state: dict) -> str:
    """Each unchanged file is uploaded once per process: a document's later edits reuse its images' addresses."""
    st = path.stat()
    key = (os.path.normcase(str(path.resolve())), st.st_mtime_ns, st.st_size)
    cache = state.setdefault("uploaded", {})
    if key not in cache:
        cache[key] = _upload(path, state)
    return cache[key]


async def _render(text: str, base: Path, state: dict) -> str:
    return await _call(cli.attach_local_media, text, base, partial(_upload_once, state=state))


def _upload(path: Path, state: dict) -> str:
    try:
        with path.open("rb") as content:
            response = httpx.post(state["url"] + "/api/media", headers=state["headers"],
                                  files={"file": (path.name, content, mimetypes.guess_type(path.name)[0])}, timeout=120)
        response.raise_for_status()
        return response.json()["url"]
    except (httpx.HTTPError, OSError, ValueError, KeyError):
        raise ToolError("Aqua could not confirm media upload; question was not created.") from None


class RequestRefused(ToolError):
    """The server answered and did not do it."""


def _client_unknown(response: httpx.Response) -> bool:
    """A 422 about the delivery's client name: the server's list of clients predates this one."""
    try:
        return response.status_code == 422 and any(e["loc"][-2:] == ["delivery", "client"]
                                                   for e in response.json()["detail"])
    except (ValueError, KeyError, TypeError):
        return False


async def _request(ctx: Context, method: str, path: str, body=None) -> dict:
    try:
        response = await ctx.request_context.lifespan_context["api"].request(method, path, json=body)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as exc:
        if _client_unknown(exc.response):
            raise RequestRefused("The Aqua server is older than this client and does not know "
                                 f"{ctx.request_context.lifespan_context['client']!r}: the server needs updating. "
                                 "Question was not created.") from None
        kind = RequestRefused if 400 <= exc.response.status_code < 500 else ToolError
        raise kind(f"Aqua returned HTTP {exc.response.status_code}; operation was not confirmed.") from None
    except (httpx.HTTPError, ValueError) as exc:
        # Name the failure: a bare "did not confirm" left four agents unable to say what had stopped (2026-10-28).
        raise ToolError(f"Aqua did not confirm the operation ({type(exc).__name__}: {str(exc)[:160] or 'no detail'}); "
                        "check the inbox before retrying.") from None


def _result(q: dict) -> str:
    if q["status"] == "waiting":
        return f"Question {q['id']} is still waiting for {USER}. Keep independent work moving."
    return cli.format_answer(q)


async def ask_user(title: str, questions: list[Question], ctx: Context, context: str = "",
                   context_file: str = "") -> str:
    state = ctx.request_context.lifespan_context
    metadata = ctx.request_context.meta or {}
    session_id = _caller(metadata, state)
    if not isinstance(session_id, str) or not session_id.strip():
        raise ToolError("No verified background delivery route for this client. Question was not created. "
                        "Configure the native Aqua integration; do not fall back to asking in chat.")
    if not state["ready"]:
        if state["store_error"]:
            raise ToolError(state["store_error"] + "; question was not created.")
        raise ToolError("Aqua native delivery prerequisites are missing for the configured client. "
                        "Run native integration setup; question was not created.")
    if context and context_file:
        raise ToolError("Pass context or context_file, not both; question was not created.")
    source, base, stamp = context, Path.cwd(), None
    if context_file:
        document = Path(context_file)
        stamp = await asyncio.to_thread(file_stamp, document)  # before reading: an edit during the ask is seen later
        try:
            source = await asyncio.to_thread(read_document, document)
        except (ValueError, OSError) as e:
            raise ToolError(f"{e}; question was not created.") from None
        base = document.parent
    if not source.strip():
        raise ToolError("The card has no context: write it in a document and pass context_file. "
                        "Question was not created.")
    chats = state.get("chats")
    gw_relay = state.get("gateway_relay")
    if gw_relay is not None:
        await _gateway_relay_route(gw_relay)  # verify live socket + relay before any upload
    ag_info = await _antigravity_route(session_id, state) if chats else None  # before any upload
    codex_info = (await asyncio.to_thread(codex_thread_info, state["codex_home"], session_id)
                  if state.get("codex_home") else {})
    markdown = await _render(source, base, state)
    if len(markdown) > MAX_BYTES:
        raise ToolError("The context is over 1 MB once its local image links point at the server; shorten it. "
                        "Question was not created.")
    env_session = os.environ.get("AQUA_SESSION_NAME", "").strip()
    if env_session:
        session_name = env_session
    elif gw_relay is not None:
        raw_title = " ".join(os.environ.get("IO_GATEWAY_SESSION_TITLE", "").split())[:200]
        session_name = raw_title or codex_info.get("session_name") or f"session {session_id[:8]}"
    else:
        session_name = (ag_info or {}).get("session_name") or codex_info.get("session_name")
        if (chats or state.get("codex_home")) and not session_name:
            session_name = f"session {session_id[:8]}"
    body = {
        "title": title,
        "project": (ag_info or {}).get("project") or codex_info.get("project") or cli.project_folder(None),
        "session_name": cli.session_name(session_name),
        "session_id": session_id,
        "host": socket.gethostname(),
        "context": markdown,
        "questions": [q.model_dump() for q in questions],
        "blocking": False,
        "delivery": {"consumer_id": state["consumer"], "client": state["client"], "session_id": session_id},
    }
    if gw_relay is not None:
        await _gateway_relay_route(gw_relay)  # again: uploading images can take minutes
    q = await (_antigravity_create(ctx, metadata, state, body) if chats
               else _request(ctx, "POST", "/api/questions", body))
    if context_file:
        state["follower"].follow(q["id"], Path(context_file), session_id, source, stamp)
        return (f"Asked {USER}: question {q['id']}. Background delivery is registered for this conversation. "
                "Edits to the document now update the card while it waits.")
    return f"Asked {USER}: question {q['id']}. Background delivery is registered for this conversation."


async def _gateway_relay_route(gw_relay: dict) -> None:
    """Refuse the ask unless the gateway notify socket is verified and aqua-gateway-relay is actively serving it."""
    if not await asyncio.to_thread(gateway_socket_verified, gw_relay["socket"]):
        raise ToolError("The gateway notify socket is unavailable or not owner-only; question was not created.")
    ok = await asyncio.to_thread(
        gateway_relay.relay_running,
        gw_relay["state_dir"],
        gw_relay["lane"],
        gw_relay["socket"],
        expected_url=gw_relay["url"],
        expected_consumer=gw_relay["consumer"],
    )
    if not ok:
        raise ToolError("No Aqua gateway relay is running for this gateway notify socket, so the answer could not "
                        "reach this session after idle reap. Start aqua-gateway-relay, then ask again.")


async def _antigravity_route(chat: str, state: dict, *, need_info: bool = True) -> dict[str, str]:
    """Refuse the ask unless a relay of this Antigravity process can reach the calling chat right now."""
    if need_info:
        info = await asyncio.to_thread(antigravity.route_info, state["chats"].folder, state["engine"], chat)
        if info is not None:
            return info
    elif await asyncio.to_thread(antigravity.verified_route, state["chats"].folder, state["engine"], chat):
        return {}
    raise ToolError("No Aqua relay is running for this chat, so the answer could not reach it. Question was not "
                    f"created. {antigravity.start_instructions()}, then ask again.")


async def _antigravity_create(ctx: Context, metadata: dict, state: dict, body: dict) -> dict:
    chats, (chat, records) = state["chats"], antigravity.origin(metadata)
    await _antigravity_route(chat, state, need_info=False)  # again: uploading images can take minutes
    try:
        key = await asyncio.to_thread(chats.asking, chat, records)
    except STORE_ERRORS as e:
        raise ToolError(f"Aqua chat store unavailable ({type(e).__name__}: {e}); question was not created.") from None
    try:
        q = await _request(ctx, "POST", "/api/questions", body)
    except RequestRefused:
        await asyncio.to_thread(chats.refused, key)
        raise
    try:
        await asyncio.to_thread(chats.opened, key, q["id"], chat)
    except STORE_ERRORS:
        pass  # the card exists and the ask's key still makes relays claim for this chat; only the reminder is lost
    return q


def _caller(metadata: dict, state: dict) -> str | None:
    if state["client"] == "claude-code":
        try:
            return claude_origin(metadata, state["bindings"]) if state.get("bindings") else None
        except STORE_ERRORS as e:
            # A bare "Error executing tool" hides the cause from the agent; say what failed.
            raise ToolError(f"Aqua binding store unavailable ({type(e).__name__}: {e}); "
                            "question was not created.") from None
    if state["client"] == antigravity.CLIENT:
        found = antigravity.origin(metadata)
        return found[0] if found else None
    return _origin(metadata, state["client"])


def _origin(metadata: dict, client: str) -> str | None:
    """Executor metadata only; names, working directories and model arguments are not origins."""
    opencode = metadata.get("ai.opencode/sessionID")
    codex = [metadata.get(key) for key in ("openai/threadId", "openai/thread_id", "codexThreadId",
                                         "codex_thread_id", "threadId", "thread_id") if key in metadata]
    if "x-codex-turn-metadata" in metadata:
        decoded = metadata["x-codex-turn-metadata"]
        if isinstance(decoded, str):
            try:
                decoded = json.loads(decoded)
            except ValueError:
                return None
        if not isinstance(decoded, dict):
            return None
        if "thread_id" in decoded:
            codex.append(decoded["thread_id"])
    if "thread" in metadata:
        nested = metadata["thread"]
        if not isinstance(nested, dict):
            return None
        if "id" in nested:
            codex.append(nested["id"])
    if client == "opencode":
        return opencode if not codex else None
    if client not in ("codex-app", "codex-cli") or opencode is not None or not codex:
        return None
    if any(not isinstance(value, str) or not value.strip() for value in codex):
        return None
    if len(set(codex)) != 1 or not _CODEX_THREAD_ID.match(codex[0]):
        return None
    return codex[0]


ASK_DOC = f"""Ask {USER} questions about one topic, with the full context they need, through the aqua inbox.

title: a few words saying what the questions are about (shown in the inbox list).
context_file: the absolute path of a markdown document holding everything {USER} reads before answering
(findings, options, consequences, recommendations, links, local image paths). Preferred: aqua reads the file
itself, so its text is not written twice. While the card waits, edits to the file update the card on their own
(after 3 seconds without further edits) and {USER} sees it marked Updated; fix a mistake with a small edit to the
file instead of withdrawing and asking again. This lasts while this tool server runs.
context: the same markdown pasted as text, for a short card. Pass context or context_file, not both.
Supported local image paths within the markdown are uploaded and shown; relative paths in a context_file are
relative to the file's folder.
Send unrelated topics as separate cards back to back, each with its own context. Use multiSelect when several
choices can be true; verdict for one decision per item; rank for an ordering. Supply per-item recommendations
with `recommended` when useful; they are proposals, not the user's answer.
Returns immediately after saving the question and its background delivery registration.
Continue independent work; no foreground waiting or repeated answer polling. When {USER} answers, a short
message "Answer: Aqua notification [aqua:<id>]" arrives in this conversation (Claude labels it as from another
session; that is expected). Call check_answer with that id once and act on its result: that is {USER}'s answer.
A skipped or dismissed question is not approval.
"""
server.add_tool(ask_user, name="ask_user", description=ASK_DOC)
# With a user name set (AQUA_USER_NAME or the config file, for example "Ada"), the same tool is also offered as ask_<name> (ask_ada).
for _name in cli.ask_tool_names()[1:]:
    server.add_tool(ask_user, name=_name, description=ASK_DOC)


@server.tool()
async def check_answer(question_id: str, ctx: Context) -> str:
    """Read this conversation's own stored answer, or say it is still waiting. Does not wait.

    Call it once when an "Answer: Aqua notification [aqua:<id>]" message arrives; its result is the answer."""
    q = await _owned_question(question_id, ctx)
    chats = ctx.request_context.lifespan_context.get("chats")
    if chats and q["status"] != "waiting":
        try:
            await asyncio.to_thread(chats.read, question_id)
        except STORE_ERRORS:
            pass
    return _result(q)


async def _owned_question(question_id: str, ctx: Context) -> dict:
    """A notification's question ID is a pointer, not authority to use another chat's decision."""
    state = ctx.request_context.lifespan_context
    origin = _caller(ctx.request_context.meta or {}, state)
    if not isinstance(origin, str) or not origin.strip():
        raise ToolError("No verified origin for this answer lookup; no decision was returned.")
    # One refusal for unknown, unrouted and foreign IDs, so a conversation cannot probe which IDs exist.
    refusal = "No question with this ID is registered to this conversation; no decision was returned."
    if not _QUESTION_ID.match(question_id):
        raise ToolError(refusal)
    try:
        question = await _request(ctx, "GET", f"/api/questions/{question_id}")
        route = await _request(ctx, "GET", f"/api/questions/{question_id}/delivery")
    except ToolError as exc:
        if "HTTP 404" in str(exc):
            raise ToolError(refusal) from None
        raise
    if (question.get("id") != question_id or route.get("question_id") != question_id
            or question.get("session_id") != origin or route.get("session_id") != origin
            or route.get("consumer_id") != state["consumer"] or route.get("client") != state["client"]):
        raise ToolError(refusal)
    return question


@server.tool()
async def withdraw_question(question_id: str, ctx: Context) -> str:
    """Take back this conversation's own question when it no longer needs an answer."""
    await _owned_question(question_id, ctx)
    q = await _request(ctx, "DELETE", f"/api/questions/{question_id}")
    ctx.request_context.lifespan_context["follower"].stop(question_id)
    return f"Withdrew question {q['id']}."


def main() -> None:
    server.run("stdio")
