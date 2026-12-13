"""Dictation keeps working: the relay announces itself, the page learns why it cannot work, a probe alerts."""

import asyncio
import json
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from aqua import dictation_probe as probe
from aqua import dictation_relay as relay
from aqua import dictation_status
from aqua.server import create_app

HOSTS = ["aqua-server.example.ts.net", "127.0.0.1"]
URL = "wss://relay-pc.example.ts.net:18472/dictate"
TOKEN = "relay-secret"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("AQUA_DICTATION_URL", raising=False)
    monkeypatch.setenv("AQUA_DICTATION_RELAY_TOKEN", TOKEN)
    with TestClient(create_app(tmp_path, allowed_hosts=HOSTS), base_url="http://127.0.0.1") as c:
        yield c


def beat(client, url=URL, login="ok", token=TOKEN, problem=""):
    return client.post("/api/dictation/relay", json={"url": url, "problem": problem, "login": login,
                                                     "login_expires_at": None},
                       headers={"X-Aqua-Relay-Token": token})


def test_no_relay_hides_the_buttons(client):
    assert client.get("/api/config").json()["dictation_url"] == ""


def test_the_announced_address_wins_and_its_state_is_reported(client, monkeypatch):
    monkeypatch.setenv("AQUA_DICTATION_URL", "wss://old-pc.example.ts.net:18472/dictate")
    assert client.get("/api/config").json()["dictation_status"] == "relay-down"  # configured, never heard from
    assert beat(client).status_code == 200
    cfg = client.get("/api/config").json()
    assert cfg["dictation_url"] == URL and cfg["dictation_status"] == "ok"
    beat(client, login="expired")
    assert client.get("/api/config").json()["dictation_status"] == "login-expired"
    later = time.time() + 181
    monkeypatch.setattr(time, "time", lambda: later)
    cfg = client.get("/api/config").json()
    assert cfg["dictation_status"] == "relay-down" and cfg["dictation_url"] == URL and cfg["dictation_seen_at"]


@pytest.mark.parametrize("token", ["", "wrong", TOKEN + "x"])
def test_only_the_relay_token_may_announce_an_address(client, token):
    """Without the token, any device on the network could name its own address and receive the dictated audio."""
    assert beat(client, url="wss://evil.example.com/dictate", token=token).status_code == 403
    assert client.post("/api/dictation/probe", json={"ok": True}, headers={"X-Aqua-Relay-Token": token}).status_code == 403
    assert client.get("/api/config").json()["dictation_url"] == ""


def test_without_a_server_token_no_heartbeat_is_accepted(client, monkeypatch):
    monkeypatch.delenv("AQUA_DICTATION_RELAY_TOKEN")
    assert beat(client, token="").status_code == 403
    assert beat(client).status_code == 403


def test_a_missing_route_and_a_failing_probe_are_reported(client, monkeypatch):
    monkeypatch.setenv("AQUA_DICTATION_URL", URL)
    assert beat(client, url=None, problem="no-route").status_code == 200
    assert client.get("/api/config").json()["dictation_status"] == "no-route"
    beat(client)
    headers = {"X-Aqua-Relay-Token": TOKEN}
    assert client.post("/api/dictation/probe", json={"ok": False, "error": "wrong words"}, headers=headers).status_code == 200
    cfg = client.get("/api/config").json()
    assert cfg["dictation_status"] == "voice-failing" and cfg["dictation_detail"] == "wrong words"
    client.post("/api/dictation/probe", json={"ok": True}, headers=headers)
    assert client.get("/api/config").json()["dictation_status"] == "ok"


def test_the_watchdog_alerts_only_when_the_probe_stops_while_the_pc_is_up(tmp_path, monkeypatch):
    state = dictation_status.DictationState(tmp_path)
    pushes = []
    monkeypatch.setattr(dictation_status, "push", lambda url, title, body: pushes.append(title) or True)
    now = time.time()
    state.heartbeat({"url": URL, "login": "ok"})
    assert asyncio.run(state.watch_once("http://alerts", lambda u: True, now)) is None  # the probe never ran
    state.probe({"ok": False, "error": "relay down"})  # a failing probe is the probe's own alert, not the watchdog's
    assert asyncio.run(state.watch_once("http://alerts", lambda u: True, now + 60)) is None
    later = now + dictation_status.PROBE_FRESH_S + 60
    assert asyncio.run(state.watch_once("http://alerts", lambda u: False, later)) is None  # PC off: no alert
    assert asyncio.run(state.watch_once("http://alerts", lambda u: True, later)) == "alerted"
    assert asyncio.run(state.watch_once("http://alerts", lambda u: True, later + 300)) is None  # only once
    state.probe({"ok": True})
    assert asyncio.run(state.watch_once("http://alerts", lambda u: True)) == "recovered"
    assert pushes == ["aqua dictation test stopped running", "aqua dictation test is running again"]


def test_a_relay_without_a_route_keeps_its_button_and_says_why(client):
    """No AQUA_DICTATION_URL here: the address the relay announced before is kept, so the button stays and explains."""
    beat(client)
    assert beat(client, url=None, problem="no-route").status_code == 200
    cfg = client.get("/api/config").json()
    assert cfg["dictation_url"] == URL and cfg["dictation_status"] == "no-route"


def test_a_failed_probe_does_not_stop_the_next_probe_from_dictating(client, monkeypatch):
    """The probe's own failure must never be read back as a reason not to dictate, or one failure lasts forever."""
    beat(client)
    client.post("/api/dictation/probe", json={"ok": False, "error": "a passing network error"},
                headers={"X-Aqua-Relay-Token": TOKEN})
    assert client.get("/api/config").json()["dictation_status"] == "voice-failing"
    monkeypatch.setattr(probe.cli, "request", lambda method, path, *a, **k: client.request(method, path).json())

    async def heard(url, origin, pcm):
        return probe.PHRASE
    monkeypatch.setattr(probe, "dictate", heard)
    monkeypatch.setattr(probe.cli, "setting", lambda name: "https://aqua-server.example.ts.net")
    assert probe.check() is None


def test_the_relay_heartbeat_sends_its_token_and_reports_a_missing_route(monkeypatch):
    sent = []
    monkeypatch.setattr(relay, "tailnet_address", lambda port: None)
    monkeypatch.setattr(relay, "login_state", lambda: ("ok", None, ""))
    from aqua import cli
    monkeypatch.setattr(cli, "setting", lambda name: TOKEN if name == "dictation_relay_token" else "")
    monkeypatch.setattr(cli, "request", lambda *a, **k: sent.append((a, k)) or {})
    assert "no tailscale serve route" in relay.heartbeat(18472)
    (method, path, body), kw = sent[0]
    assert path == "/api/dictation/relay" and body["problem"] == "no-route" and body["url"] is None
    assert kw["headers"] == {"X-Aqua-Relay-Token": TOKEN}


SERVE = {"Web": {
    "relay-pc.example.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3400"}}},
    "relay-pc.example.ts.net:18472": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:18472"}}},
}}


def test_the_relay_finds_its_tailnet_address(monkeypatch):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(SERVE))
    monkeypatch.setattr(subprocess, "run", run)
    assert relay.tailnet_address(18472) == URL
    assert relay.tailnet_address(9999) is None
    assert all(c[:3] == ["tailscale", "serve", "status"] for c in calls)  # it only reads tailscale's settings


def test_the_relay_reports_its_login(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert relay.login_state()[0] == "missing"
    (tmp_path / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "t", "expiresAt": 1000}}))
    assert relay.login_state()[0] == "expired"
    (tmp_path / ".credentials.json").write_text(json.dumps(
        {"claudeAiOauth": {"accessToken": "t", "expiresAt": (time.time() + 3600) * 1000}}))
    assert relay.login_state()[0] == "ok"


def test_the_probe_alerts_once_after_two_failures_and_once_on_recovery(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    pushes = []
    monkeypatch.setattr(probe, "push", lambda title, body: pushes.append((title, body)) or True)
    monkeypatch.setattr(probe, "report", lambda failure: None)
    results = iter(["relay down", "relay down", "relay down", None, None])
    monkeypatch.setattr(probe, "check", lambda: next(results))
    codes = [probe.main() for _ in range(5)]
    assert codes == [1, 1, 1, 0, 0]
    assert [t for t, _ in pushes] == ["aqua dictation is broken", "aqua dictation works again"]
    assert pushes[0][1].startswith("relay down")


def test_the_probe_reports_a_server_side_state_without_dictating(monkeypatch):
    monkeypatch.setattr(probe.cli, "request", lambda *a, **k: {"dictation_url": URL, "dictation_status": "login-expired"})
    assert "login has expired" in probe.check()


def test_the_probe_checks_the_words(monkeypatch):
    monkeypatch.setattr(probe.cli, "request", lambda *a, **k: {"dictation_url": URL, "dictation_status": "ok"})

    async def heard(url, origin, pcm):
        assert pcm and origin.startswith("http")
        return "The quick brown fox jumps over the lazy dog."
    monkeypatch.setattr(probe, "dictate", heard)
    assert probe.check() is None

    async def wrong(url, origin, pcm):
        return "the quick brown cat"
    monkeypatch.setattr(probe, "dictate", wrong)
    assert "wrong words" in probe.check()


def test_the_watchdog_finds_the_pc_without_tailnet_dns(monkeypatch):
    status = {"Peer": {"a": {"DNSName": "relay-pc.example.ts.net.", "TailscaleIPs": ["100.64.0.7"]}}}
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(status)))
    tried = []

    def connect(address, timeout):
        tried.append(address)
        if address[0] != "100.64.0.7":
            raise OSError("name does not resolve")
        return type("Sock", (), {"close": lambda self: None})()
    monkeypatch.setattr(dictation_status.socket, "create_connection", connect)
    assert dictation_status.pc_answers(URL)
    assert tried == [("relay-pc.example.ts.net", 18472), ("100.64.0.7", 18472)]
    monkeypatch.setattr(dictation_status.socket, "create_connection", lambda a, timeout: (_ for _ in ()).throw(OSError()))
    assert not dictation_status.pc_answers(URL)


def test_the_keepalive_renews_only_near_expiry_and_cheapest_first(monkeypatch):
    from aqua import dictation_keepalive as keep
    now = time.time()
    expiry = {"at": now + 3600}
    monkeypatch.setattr(keep, "expires_at", lambda: expiry["at"])
    ran = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: ran.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    assert keep.main() == 0 and ran == []  # an hour left: nothing runs
    expiry["at"] = now + 60

    def renew_on_model_call(cmd, **kw):
        ran.append(cmd)
        if "-p" in cmd:
            assert cmd[cmd.index("--model") + 1] == "haiku" and kw["input"]
            expiry["at"] = now + 8 * 3600
        return subprocess.CompletedProcess(cmd, 0, "ok", "")
    monkeypatch.setattr(subprocess, "run", renew_on_model_call)
    assert keep.main() == 0
    assert [c[:3] for c in ran] == [["claude", "auth", "status"], ["claude", "-p", "--model"]]
    ran.clear()
    expiry["at"] = now - 60
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: ran.append(cmd) or subprocess.CompletedProcess(cmd, 1, "", "limit"))
    assert keep.main() == 1 and len(ran) == 2  # nothing renewed it: the probe alerts on the expired login
