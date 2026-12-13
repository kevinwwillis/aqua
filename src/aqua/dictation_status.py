"""The server's view of dictation: where the relay is, whether it can work, and a watchdog that alerts when it stops.

The relay posts a heartbeat every minute and the probe posts each verdict, both with the relay token
(AQUA_DICTATION_RELAY_TOKEN on the server, `dictation_relay_token` on the PC): without it, any device on the
network could name its own address and receive the page's microphone audio.

The watchdog covers what the PC cannot report itself: the relay and the probe dead together (a broken install)
while the PC is on. Every WATCH_S it looks at the last heartbeat; when it is older than STALE_S and the relay's
tailnet port still accepts a connection (the PC is up), it sends one push to AQUA_ALERT_URL, and one more when heartbeats
come back. A PC that is off does not answer, so it is not alerted.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import socket
import subprocess
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

RELAY_FRESH_S = 180  # no heartbeat for this long: the relay (or its PC) is down
PROBE_FRESH_S = 40 * 60  # a probe verdict older than this (two runs missed) no longer speaks for the relay
WATCH_S = 5 * 60


def token() -> str:
    return os.environ.get("AQUA_DICTATION_RELAY_TOKEN", "").strip()


def token_ok(given: str) -> bool:
    expected = token()
    return bool(expected) and hmac.compare_digest(given.encode(), expected.encode())


def _read(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def _write(path: Path, value: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value), encoding="utf-8")
    tmp.replace(path)


class DictationState:
    def __init__(self, data_dir: Path):
        self.beat_file = data_dir / "dictation-relay.json"
        self.probe_file = data_dir / "dictation-probe.json"
        self.watch_file = data_dir / "dictation-watch.json"

    def heartbeat(self, beat: dict) -> None:
        if not beat.get("url"):  # a relay without a route still has the address it had: the page keeps its button
            beat = {**beat, "url": (_read(self.beat_file) or {}).get("url")}
        _write(self.beat_file, {**beat, "received_at": time.time()})

    def probe(self, verdict: dict) -> None:
        _write(self.probe_file, {**verdict, "received_at": time.time()})

    def config(self, now: float | None = None) -> dict:
        """What the page reads: the address, the state, and the last time the relay was heard from."""
        now = time.time() if now is None else now
        beat = _read(self.beat_file) or {}
        url = beat.get("url") or os.environ.get("AQUA_DICTATION_URL", "").strip()
        out = {"dictation_url": url, "dictation_seen_at": beat.get("received_at"), "dictation_detail": ""}
        if not url:
            return {**out, "dictation_status": "off"}
        probe = _read(self.probe_file) or {}
        if not beat or now - beat.get("received_at", 0) > RELAY_FRESH_S:
            status = "relay-down"
        elif beat.get("problem") == "no-route":
            status = "no-route"
        elif beat.get("login") != "ok":
            status = f"login-{beat.get('login')}"
        elif probe and not probe.get("ok") and now - probe.get("received_at", 0) <= PROBE_FRESH_S:
            status, out["dictation_detail"] = "voice-failing", str(probe.get("error") or "")[:300]
        else:
            status = "ok"
        return {**out, "dictation_status": status}

    async def watch(self, alert_url: str, reachable=None) -> None:
        """Runs with the server. Alerts once when the probe stops reporting while its PC is up, and on recovery."""
        reachable = reachable or pc_answers
        while True:
            try:
                await self.watch_once(alert_url, reachable)
            except Exception as e:  # the watchdog never takes the server down
                print(f"dictation watchdog: {type(e).__name__}: {e}", flush=True)
            await asyncio.sleep(WATCH_S)

    async def watch_once(self, alert_url: str, reachable, now: float | None = None) -> str | None:
        now = time.time() if now is None else now
        probe, beat = _read(self.probe_file), _read(self.beat_file) or {}
        state = _read(self.watch_file) or {}
        if not probe:
            return None  # the probe never ran: nothing to watch
        stale = now - probe.get("received_at", 0) > PROBE_FRESH_S
        if stale and not state.get("alerted") and beat.get("url"):
            if await asyncio.to_thread(reachable, beat["url"]):
                since = time.strftime("%Y-%m-%d %H:%M", time.localtime(probe["received_at"]))
                sent = await asyncio.to_thread(push, alert_url, "aqua dictation test stopped running",
                                               f"The PC is on, but its 15-minute dictation test has not reported since "
                                               f"{since}, so nothing is checking dictation. The test's timer or the "
                                               "aqua install on the PC is broken.")
                _write(self.watch_file, {"alerted": sent, "at": now})
                return "alerted" if sent else "push failed"
        elif not stale and state.get("alerted"):
            sent = await asyncio.to_thread(push, alert_url, "aqua dictation test is running again",
                                           "The PC's 15-minute dictation test is reporting to aqua again.")
            _write(self.watch_file, {"alerted": not sent, "at": now})
            return "recovered"
        return None


def pc_answers(relay_url: str) -> bool:
    """Whether the relay's PC is up: a TCP connection to the relay's tailnet port opens (tailscale serve listens
    there even when the relay behind it is stopped). The server's host may not use tailnet DNS,
    so a name that does not resolve is looked up in `tailscale status`."""
    parts = urlsplit(relay_url)
    host, port = parts.hostname or "", parts.port or 443
    for address in [host, tailnet_ip(host)]:
        if not address:
            continue
        try:
            socket.create_connection((address, port), timeout=8).close()
            return True
        except OSError:
            continue
    return False


def tailnet_ip(name: str) -> str | None:
    """The tailnet IP of the peer called `name`, from this host's tailscale, or None."""
    try:
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=10).stdout
        peers = (json.loads(out).get("Peer") or {}).values()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    for peer in peers:
        if peer.get("DNSName", "").rstrip(".").lower() == name.lower() and peer.get("TailscaleIPs"):
            return peer["TailscaleIPs"][0]
    return None


def push(url: str, title: str, body: str) -> bool:
    if not url:
        return False
    req = urllib.request.Request(url, data=body.encode(), method="POST", headers={"Title": title})
    try:
        with urllib.request.urlopen(req, timeout=20):
            return True
    except (OSError, ValueError) as e:
        print(f"dictation watchdog: push failed: {e}", flush=True)
        return False
