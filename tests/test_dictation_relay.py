import asyncio
import json
import time

import pytest

websockets = pytest.importorskip("websockets")
from websockets.asyncio.client import connect  # noqa: E402

from aqua import dictation_relay as relay  # noqa: E402

ORIGIN = "https://aqua.example"


@pytest.fixture
def login(tmp_path, monkeypatch):
    def write(token="tok-1", expires_in=3600):
        (tmp_path / ".credentials.json").write_text(json.dumps(
            {"claudeAiOauth": {"accessToken": token, "expiresAt": int((time.time() + expires_in) * 1000)}}))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(relay, "cli_version", lambda: "9.9.9")
    write()
    return write


class Upstream:
    """A stand-in for Claude's voice stream that records what it receives."""

    def __init__(self, script, status=None):
        self.script, self.status = script, status
        self.audio, self.texts, self.headers, self.path = [], [], None, None

    async def process(self, connection, request):
        self.headers, self.path = request.headers, request.path
        if self.status:
            return connection.respond(self.status, "no\n")

    async def handle(self, ws):
        async for data in ws:
            if isinstance(data, bytes):
                self.audio.append(data)
                if len(self.audio) == 1:
                    await ws.send(json.dumps({"type": "TranscriptText", "data": "hello"}))
                    await ws.send(json.dumps({"type": "TranscriptText", "data": "hello world"}))
            else:
                self.texts.append(data)
                if json.loads(data)["type"] == "CloseStream":
                    for message in self.script:
                        await ws.send(json.dumps(message))
                    await ws.close()


async def start(upstream, origins=None):
    up = await websockets.serve(upstream.handle, "127.0.0.1", 0, process_request=upstream.process)
    up_origin = f"ws://127.0.0.1:{up.sockets[0].getsockname()[1]}"
    rel = await relay.serve(port=0, upstream_origin=up_origin, origins=origins or {ORIGIN})
    return up, rel, f"ws://127.0.0.1:{rel.sockets[0].getsockname()[1]}/dictate"


async def events(page):
    out = []
    try:
        async for message in page:
            out.append(json.loads(message))
    except websockets.exceptions.ConnectionClosed:
        pass
    return out


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 20))


def test_audio_goes_up_and_words_come_back(login):
    upstream = Upstream([{"type": "TranscriptEndpoint"}])

    async def go():
        up, rel, url = await start(upstream)
        async with connect(url, origin=ORIGIN) as page:
            assert json.loads(await page.recv()) == {"type": "ready"}
            await page.send(b"\x01\x02" * 100)
            await asyncio.sleep(0.3)
            await page.send("stop")
            got = await events(page)
        up.close(); rel.close()
        return got

    got = run(go())
    assert got == [{"type": "interim", "text": "hello"}, {"type": "interim", "text": "hello world"},
                   {"type": "final", "text": "hello world"}, {"type": "closed"}]
    assert upstream.audio == [b"\x01\x02" * 100]
    assert upstream.headers["Authorization"] == "Bearer tok-1"
    assert upstream.headers["User-Agent"] == "claude-cli/9.9.9 (external, cli)"
    assert "sample_rate=16000" in upstream.path and "encoding=linear16" in upstream.path
    assert [json.loads(t)["type"] for t in upstream.texts] == ["KeepAlive", "CloseStream"]


def test_words_after_a_pause_still_arrive_after_stop(login):
    """An endpoint heard before the stop must not end the wait for the stream's reply to CloseStream."""
    upstream = Upstream([{"type": "TranscriptText", "data": "tail words"}, {"type": "TranscriptEndpoint"}])
    original = upstream.handle

    async def handle(ws):
        sent = False
        async for data in ws:
            if isinstance(data, bytes) and not sent:
                sent = True
                await ws.send(json.dumps({"type": "TranscriptText", "data": "first sentence"}))
                await ws.send(json.dumps({"type": "TranscriptEndpoint"}))
            elif not isinstance(data, bytes) and json.loads(data)["type"] == "CloseStream":
                await asyncio.sleep(0.3)
                for message in upstream.script:
                    await ws.send(json.dumps(message))
                await ws.close()
    upstream.handle = handle

    async def go():
        up, rel, url = await start(upstream)
        async with connect(url, origin=ORIGIN) as page:
            await page.recv()
            await page.send(b"\x00\x00")
            await asyncio.sleep(0.3)
            await page.send("stop")
            got = await events(page)
        up.close(); rel.close()
        return got

    assert [e for e in run(go()) if e["type"] == "final"] == [
        {"type": "final", "text": "first sentence"}, {"type": "final", "text": "tail words"}]


def test_unfinished_words_are_committed_when_the_stream_ends_without_an_endpoint(login):
    upstream = Upstream([])

    async def go():
        up, rel, url = await start(upstream)
        async with connect(url, origin=ORIGIN) as page:
            await page.recv()
            await page.send(b"\x00\x00")
            await asyncio.sleep(0.3)
            await page.send("stop")
            got = await events(page)
        up.close(); rel.close()
        return got

    assert run(go())[-2:] == [{"type": "final", "text": "hello world"}, {"type": "closed"}]


def test_a_page_from_another_origin_is_refused(login):
    async def go():
        up, rel, url = await start(Upstream([]))
        with pytest.raises(websockets.exceptions.InvalidStatus) as refused:
            async with connect(url, origin="https://evil.example"):
                pass
        with pytest.raises(websockets.exceptions.InvalidStatus):
            async with connect(url):
                pass
        up.close(); rel.close()
        return refused.value.response.status_code

    assert run(go()) == 403


def test_an_expired_login_is_reported_and_nothing_is_opened(login):
    login(expires_in=-10)
    upstream = Upstream([])

    async def go():
        up, rel, url = await start(upstream)
        async with connect(url, origin=ORIGIN) as page:
            got = await events(page)
        up.close(); rel.close()
        return got

    assert run(go()) == [{"type": "error", "message": relay.NOT_RENEWED}]
    assert upstream.headers is None


def test_a_refused_login_is_read_again_once(login):
    upstream = Upstream([], status=401)

    async def go():
        up, rel, url = await start(upstream)
        async with connect(url, origin=ORIGIN) as page:
            got = await events(page)
        up.close(); rel.close()
        return got

    got = run(go())
    assert got[0]["type"] == "error" and "refused its login" in got[0]["message"]


def test_a_missing_login_file_is_reported(login, tmp_path):
    (tmp_path / ".credentials.json").unlink()
    with pytest.raises(relay.LoginError, match="No Claude.ai login"):
        relay.read_login()


def test_origins_come_from_the_settings(monkeypatch):
    monkeypatch.setenv("AQUA_DICTATION_ORIGINS", "https://A.example:8460/x, http://b.example")
    assert relay.allowed_origins() == {"https://a.example:8460", "http://b.example"}
    monkeypatch.delenv("AQUA_DICTATION_ORIGINS")
    monkeypatch.setenv("AQUA_URL", "https://c.example:8460")
    monkeypatch.setenv("AQUA_CONFIG", "missing.json")
    assert relay.allowed_origins() == {"https://c.example:8460"}


def test_an_origin_without_the_default_port_matches(monkeypatch):
    monkeypatch.setenv("AQUA_DICTATION_ORIGINS", "https://a.example:443, http://b.example:80, https://c.example:8460")
    assert relay.allowed_origins() == {"https://a.example", "http://b.example", "https://c.example:8460"}


def test_claude_version_is_read_without_a_console_window(monkeypatch):
    import subprocess
    seen = {}

    def fake(*args, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(args, 0, "7.8.9 (Claude Code)", "")
    monkeypatch.setattr(relay.subprocess, "run", fake)
    monkeypatch.setattr(relay, "_cli_version", None)
    assert relay.cli_version() == "7.8.9"
    assert seen["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)


def test_the_login_is_never_written_or_refreshed(login, tmp_path):
    before = (tmp_path / ".credentials.json").read_text()
    relay.read_login()
    assert (tmp_path / ".credentials.json").read_text() == before
