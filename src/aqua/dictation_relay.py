"""Dictation relay: carries the page's microphone audio to Claude's voice stream and the words back.

The AQUA page opens a WebSocket here, sends 16 kHz mono 16-bit little-endian PCM as binary frames and the text
"stop" when the person taps stop. The relay answers with JSON text frames:

    {"type": "ready"}                      the voice stream is open; send audio now
    {"type": "interim", "text": "..."}     the whole text of the current utterance so far
    {"type": "final", "text": "..."}       that utterance is committed
    {"type": "error", "message": "..."}
    {"type": "closed"}                     the last words have been sent; the socket closes next

It reads the Claude.ai login that Claude Code keeps in its own credentials file and never writes, copies or
renews it: Claude renews it whenever it runs, and a refusal says so instead of refreshing. The login stays on this
machine. Only pages from an allowed origin may connect, and the relay listens on 127.0.0.1 (a tailnet HTTPS address
in front of it is set up with `tailscale serve`).

Every HEARTBEAT_S it tells the aqua server where pages can reach it and whether Claude's login is usable
(POST /api/dictation/relay). The address is read from `tailscale serve` (the HTTPS port that forwards to this relay),
so a renamed machine or a moved port needs no setting; the page asks the server for it before each dictation.

Run: `python -m aqua.dictation_relay` (needs the `dictation` extra: websockets).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from .cli import setting

DEFAULT_PORT = 18472
UPSTREAM_ORIGIN = "wss://api.anthropic.com"
VOICE_STREAM_PATH = "/api/ws/speech_to_text/voice_stream"
KEEPALIVE_S = 8
STOP_WAIT_S = 5
OPEN_TIMEOUT_S = 10
FALLBACK_CLI_VERSION = "2.1.310"
HEARTBEAT_S = 60
NOT_RENEWED = "Claude's login has expired and Claude has not renewed it yet; use Claude once, then try again"


class LoginError(Exception):
    """No usable Claude.ai login on this machine."""


def credentials_path() -> Path:
    home = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(home) if home else Path.home() / ".claude") / ".credentials.json"


def read_login(now: float | None = None) -> str:
    """The access token Claude Code keeps, read fresh each time. Never refreshed here (Claude does that)."""
    try:
        oauth = json.loads(credentials_path().read_text(encoding="utf-8"))["claudeAiOauth"]
        token, expires = oauth["accessToken"], oauth["expiresAt"] / 1000
    except (OSError, ValueError, KeyError, TypeError):
        raise LoginError("No Claude.ai login found on this PC; sign in to Claude Code once") from None
    if not token or expires <= (now if now is not None else time.time()) + 30:
        raise LoginError(NOT_RENEWED)
    return token


_cli_version: str | None = None


def cli_version() -> str:
    """The installed Claude Code version, which the voice stream sees as the client's identity."""
    global _cli_version
    if _cli_version is None:
        try:
            out = subprocess.run(["claude", "--version"], capture_output=True, text=True, timeout=10,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
            found = re.search(r"\d+\.\d+\.\d+", out)
            _cli_version = found.group(0) if found else FALLBACK_CLI_VERSION
        except (OSError, subprocess.SubprocessError):
            _cli_version = FALLBACK_CLI_VERSION
        if _cli_version == FALLBACK_CLI_VERSION:  # the voice stream may refuse an old identity; say why it might
            print(f"dictation relay: could not read `claude --version`; identifying as {FALLBACK_CLI_VERSION}",
                  file=sys.stderr, flush=True)
    return _cli_version


def upstream_url(origin: str = UPSTREAM_ORIGIN) -> str:
    query = urlencode({"encoding": "linear16", "sample_rate": "16000", "channels": "1", "endpointing_ms": "300",
                       "utterance_end_ms": "1000", "language": "en", "use_conversation_engine": "true"})
    return f"{origin.rstrip('/')}{VOICE_STREAM_PATH}?{query}"


def upstream_headers(token: str, version: str | None = None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "User-Agent": f"claude-cli/{version or cli_version()} (external, cli)",
            "x-app": "cli", "anthropic-client-platform": f"cli_{sys.platform}"}


def allowed_origins() -> set[str]:
    """Origins of the pages that may dictate: AQUA_DICTATION_ORIGINS (comma separated), else the aqua server's own."""
    configured = setting("dictation_origins")
    urls = [u.strip() for u in configured.split(",") if u.strip()] if configured else [setting("url")]
    origins = set()
    for url in urls:
        parts = urlsplit(url)
        if parts.scheme and parts.netloc:
            netloc = parts.netloc.lower()
            if netloc.endswith({"http": ":80", "https": ":443"}.get(parts.scheme.lower(), "\0")):
                netloc = netloc.rsplit(":", 1)[0]  # a browser leaves its scheme's default port out of the Origin
            origins.add(f"{parts.scheme.lower()}://{netloc}")
    return origins


class Utterances:
    """Turns the voice stream's messages into the page's events: interim text, then final at each endpoint."""

    def __init__(self) -> None:
        self.interim = ""

    def message(self, data: str) -> list[dict]:
        try:
            msg = json.loads(data)
        except ValueError:
            return []
        kind = msg.get("type")
        if kind in ("TranscriptText", "TranscriptInterim"):
            text = msg.get("data")
            if isinstance(text, str) and text:
                self.interim = text
                return [{"type": "interim", "text": text}]
        elif kind == "TranscriptEndpoint":
            return self.finalize()
        elif kind == "TranscriptError":
            detail = msg.get("description") or msg.get("error_code") or "transcription error"
            return [{"type": "error", "message": str(detail)}]
        elif kind == "error":
            return [{"type": "error", "message": str(msg.get("message") or "transcription error")}]
        return []

    def finalize(self) -> list[dict]:
        text, self.interim = self.interim.strip(), ""
        return [{"type": "final", "text": text}] if text else []


async def open_upstream(connect, origin: str):
    """Open the voice stream; on a 401 read the login again once, in case Claude renewed it meanwhile."""
    from websockets.exceptions import InvalidStatus
    token = read_login()
    version = await asyncio.to_thread(cli_version)  # runs `claude --version` once; not on the event loop
    for attempt in (1, 2):
        try:
            return await connect(upstream_url(origin), additional_headers=upstream_headers(token, version),
                                 open_timeout=OPEN_TIMEOUT_S, max_size=None)
        except InvalidStatus as e:
            if e.response.status_code != 401:
                raise
            fresh = read_login()
            if attempt == 2 or fresh == token:
                raise LoginError("Claude.ai refused its login; use Claude once, then try again") from None
            token = fresh


async def relay(page, upstream_origin: str = UPSTREAM_ORIGIN) -> None:
    """One dictation: the page's socket on one side, Claude's voice stream on the other."""
    import websockets
    from websockets.exceptions import ConnectionClosed

    async def send(event: dict) -> None:
        try:
            await page.send(json.dumps(event))
        except ConnectionClosed:
            pass

    try:
        upstream = await open_upstream(websockets.connect, upstream_origin)
    except LoginError as e:
        await send({"type": "error", "message": str(e)})
        return
    except (OSError, asyncio.TimeoutError, websockets.exceptions.WebSocketException) as e:
        await send({"type": "error", "message": f"Could not reach Claude's voice stream: {e}"})
        return

    utterances = Utterances()
    endpoint = asyncio.Event()
    stopping = False

    async def keepalive() -> None:
        while True:
            await asyncio.sleep(KEEPALIVE_S)
            await upstream.send(json.dumps({"type": "KeepAlive"}))

    async def from_upstream() -> None:
        try:
            async for data in upstream:
                if isinstance(data, bytes):
                    continue
                for event in utterances.message(data):
                    await send(event)
                if '"TranscriptEndpoint"' in data:
                    endpoint.set()
        except ConnectionClosed as e:
            if not stopping:
                code = e.rcvd.code if e.rcvd else 1006
                if code not in (1000, 1005):
                    await send({"type": "error", "message": f"Connection closed: code {code}"})
        finally:
            endpoint.set()

    async def from_page() -> None:
        nonlocal stopping
        async for data in page:
            if isinstance(data, bytes):
                await upstream.send(data)
            elif data == "stop":
                stopping = True
                endpoint.clear()  # an endpoint from before the stop must not end the wait for the reply to it
                await upstream.send(json.dumps({"type": "CloseStream"}))
                try:
                    await asyncio.wait_for(endpoint.wait(), STOP_WAIT_S)
                except asyncio.TimeoutError:
                    pass
                return

    tasks: list[asyncio.Task] = []
    try:
        await upstream.send(json.dumps({"type": "KeepAlive"}))
        await send({"type": "ready"})
        tasks = [asyncio.create_task(t()) for t in (keepalive, from_upstream, from_page)]
        # The dictation ends when the page stops or goes away, or Claude's side closes.
        await asyncio.wait(tasks[1:], return_when=asyncio.FIRST_COMPLETED)
    except ConnectionClosed:
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for event in utterances.finalize():
            await send(event)
        await send({"type": "closed"})
        await upstream.close()


async def handler(page, upstream_origin: str = UPSTREAM_ORIGIN) -> None:
    if urlsplit(page.request.path).path != "/dictate":
        await page.close(1008, "not found")
        return
    await relay(page, upstream_origin)


def origin_check(origins: set[str]):
    """Refuses a page whose Origin is not allowed, with HTTP 403, before the socket opens."""
    def process_request(connection, request):
        origin = (request.headers.get("Origin") or "").lower()
        if origin not in origins:
            return connection.respond(403, "origin not allowed\n")
        return None
    return process_request


async def serve(host: str = "127.0.0.1", port: int = DEFAULT_PORT, upstream_origin: str = UPSTREAM_ORIGIN,
                origins: set[str] | None = None):
    import websockets
    origins = allowed_origins() if origins is None else origins

    async def on_connection(page):
        await handler(page, upstream_origin)

    return await websockets.serve(on_connection, host, port, process_request=origin_check(origins), max_size=2**20)


def tailnet_address(port: int) -> str | None:
    """wss://<host>[:port]/dictate for the `tailscale serve` HTTPS route that forwards to this relay, or None."""
    try:
        out = subprocess.run(["tailscale", "serve", "status", "--json"], capture_output=True, text=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        web = json.loads(out.stdout or "{}").get("Web") or {}
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        return None
    targets = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
    for hostport, conf in sorted(web.items()):
        if (((conf or {}).get("Handlers") or {}).get("/") or {}).get("Proxy", "").rstrip("/") in targets:
            host = hostport[:-4] if hostport.endswith(":443") else hostport
            return f"wss://{host.lower()}/dictate"
    return None


def login_state() -> tuple[str, float | None, str]:
    """("ok" | "expired" | "missing", when the login expires, a short reason)."""
    try:
        oauth = json.loads(credentials_path().read_text(encoding="utf-8"))["claudeAiOauth"]
        expires = oauth["expiresAt"] / 1000
    except (OSError, ValueError, KeyError, TypeError):
        return "missing", None, "No Claude.ai login found on the PC"
    try:
        read_login()
    except LoginError as e:
        return "expired", expires, str(e)
    return "ok", expires, ""


def heartbeat(port: int) -> str:
    """Tell the aqua server where this relay is and whether it can work. Returns what happened, for the log."""
    import urllib.error
    from . import cli
    # The route is added once by hand: sudo tailscale serve --bg --https=<port> http://127.0.0.1:<port>
    address = tailnet_address(port)
    login, expires, detail = login_state()
    beat = {"url": address, "problem": "" if address else "no-route", "login": login, "login_expires_at": expires,
            "detail": detail}
    try:
        cli.request("POST", "/api/dictation/relay", beat, timeout=20, retryable=True,
                    headers={"X-Aqua-Relay-Token": cli.setting("dictation_relay_token")})
    except (OSError, ConnectionError, ValueError, urllib.error.URLError) as e:
        return f"aqua server not reached: {e}"
    except SystemExit as e:
        return f"aqua server refused the heartbeat: {e}"
    if address is None:
        return "no tailscale serve route forwards to this relay; the page cannot reach it (reported to aqua)"
    return f"announced {address} (login {login})"


async def heartbeats(port: int) -> None:
    last = None
    while True:
        try:
            said = await asyncio.to_thread(heartbeat, port)
        except Exception as e:  # one odd failure must not end the heartbeats while the relay keeps running
            said = f"heartbeat failed: {type(e).__name__}: {e}"
        if said != last:  # log changes only
            print(f"heartbeat: {said}", flush=True)
            last = said
        await asyncio.sleep(HEARTBEAT_S)


def main() -> None:
    port = int(setting("dictation_port") or DEFAULT_PORT)
    origins = allowed_origins()
    if not origins:
        raise SystemExit("aqua-dictation-relay: set AQUA_DICTATION_ORIGINS (or the url setting) to the AQUA page's address")

    async def run() -> None:
        server = await serve(port=port, origins=origins)
        print(f"aqua dictation relay on 127.0.0.1:{port} for {', '.join(sorted(origins))}", flush=True)
        beats = asyncio.create_task(heartbeats(port))
        try:
            await server.serve_forever()
        finally:
            beats.cancel()

    asyncio.run(run())


if __name__ == "__main__":
    main()
