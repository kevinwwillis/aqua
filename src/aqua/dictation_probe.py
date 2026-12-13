"""Dictation probe: a real dictation through the same path the page uses, with a push to the phone when it breaks.

Run by a timer every 15 minutes on the PC that runs the relay. One run:

1. asks the aqua server for the relay's address and state (GET /api/config), as the page does;
2. opens that address with the aqua page's Origin, sends a recorded sentence (probe/dictation-probe.pcm, synthetic
   speech of PHRASE, 16 kHz mono 16-bit PCM) and "stop";
3. passes when the words that come back contain PHRASE.

That covers the relay process, its tailnet route, the server's record of it, the Claude login and Claude's voice
stream. After FAIL_RUNS failed runs in a row it sends one push (ntfy) saying what failed; after the next passing run
it sends one saying dictation works again. State: $XDG_STATE_HOME/aqua/dictation-probe.json.

Run: `aqua-dictation-probe` (needs the `dictation` extra). Exit 0 when it passed, 1 when it failed.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
import urllib.request
from importlib.resources import files
from pathlib import Path

from . import cli

PHRASE = "the quick brown fox jumps over the lazy dog"
FAIL_RUNS = 2  # one failed run can be a passing network hiccup; two in a row (30 min) is a break
LOGIN_EXPIRED = "the PC's Claude login has expired (Claude has not renewed it)"
CHUNK = 3200  # 0.1 s of 16 kHz 16-bit audio
TIMEOUT_S = 45
DEFAULT_ALERT_URL = ""  # set alert_url in the aqua config (or AQUA_ALERT_URL) to get pushes


def state_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "aqua" / "dictation-probe.json"


def words(text: str) -> str:
    return " ".join(re.findall(r"[a-z]+", text.lower()))


async def dictate(url: str, origin: str, pcm: bytes) -> str:
    """The final words the relay returns for `pcm`. Raises RuntimeError with what went wrong."""
    import websockets
    finals, errors = [], []
    async with websockets.connect(url, origin=origin, open_timeout=15, max_size=2**20) as ws:
        first = json.loads(await asyncio.wait_for(ws.recv(), 20))
        if first.get("type") != "ready":
            raise RuntimeError(f"the relay did not get ready: {first.get('message') or first}")
        for i in range(0, len(pcm), CHUNK):
            await ws.send(pcm[i:i + CHUNK])
            await asyncio.sleep(0.05)
        await ws.send(bytes(CHUNK * 10))  # a second of silence lets the voice stream end the sentence
        await ws.send("stop")
        async for raw in ws:
            event = json.loads(raw)
            if event.get("type") == "final":
                finals.append(event.get("text", ""))
            elif event.get("type") == "error":
                errors.append(event.get("message", "error"))
            elif event.get("type") == "closed":
                break
    if errors and not finals:
        raise RuntimeError(f"the relay said: {errors[0]}")
    return " ".join(finals)


def check() -> str | None:
    """None when a real dictation worked, else what failed, in plain words."""
    try:
        cfg = cli.request("GET", "/api/config", timeout=20, retryable=True)
    except (OSError, ConnectionError, ValueError, SystemExit) as e:
        return f"the aqua server could not be asked for the relay's address ({e})"
    url, status = cfg.get("dictation_url"), cfg.get("dictation_status", "ok")
    if not url:
        return "the aqua server has no dictation relay address"
    # Only states that make a dictation impossible stop the probe. "voice-failing" is the probe's own last verdict:
    # reading it back would keep the probe from ever dictating again, so it dictates and finds out.
    if status in ("off", "relay-down", "no-route", "login-expired", "login-missing"):
        return {"relay-down": "the relay has not reported to the aqua server for over 3 minutes (stopped, or no network)",
                "login-expired": LOGIN_EXPIRED,
                "login-missing": "the PC has no Claude login file",
                "no-route": "the relay runs, but no tailscale serve route reaches it"}.get(status, f"the aqua server reports '{status}'")
    from .dictation_relay import allowed_origins
    origins = sorted(allowed_origins())  # the page's Origin, normalized the way the relay matches it
    if not origins:
        return "no aqua page address is configured on the PC (aqua url or dictation_origins)"
    origin = origins[0]
    pcm = (files("aqua") / "probe" / "dictation-probe.pcm").read_bytes()
    try:
        heard = asyncio.run(asyncio.wait_for(dictate(url, origin, pcm), TIMEOUT_S))
    except asyncio.TimeoutError:
        return f"no words came back from {url} within {TIMEOUT_S} s"
    except OSError as e:
        return f"the PC's tailnet address could not be reached ({e}); the PC may be off or off the tailnet"
    except Exception as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        if status == 502:  # tailscale serve answers, nothing behind it
            return "the dictation relay on the PC is not running (its tailnet route answered 502)"
        if status == 403:
            return "the relay refused the aqua page's address (origin not allowed)"
        return f"dictation through {url} failed: {type(e).__name__}: {e}"
    if PHRASE not in words(heard):
        return f"the relay returned the wrong words: {heard!r} (expected {PHRASE!r})"
    return None


def push(title: str, body: str) -> bool:
    url = cli.setting("alert_url") or DEFAULT_ALERT_URL
    if not url:
        return False
    req = urllib.request.Request(url, data=body.encode(), method="POST", headers={"Title": title})
    try:
        with urllib.request.urlopen(req, timeout=20):
            return True
    except (OSError, ValueError) as e:
        print(f"dictation probe: push failed ({e}); will try again next run", flush=True)
        return False


def report(failure: str | None) -> None:
    """Tell the aqua server the verdict, so the page can say when the voice service itself fails."""
    try:
        cli.request("POST", "/api/dictation/probe", {"ok": failure is None, "error": failure or ""}, timeout=20,
                    headers={"X-Aqua-Relay-Token": cli.setting("dictation_relay_token")})
    except (OSError, ConnectionError, ValueError, SystemExit) as e:
        print(f"dictation probe: verdict not stored on the server ({e})", flush=True)


def main() -> int:
    path = state_path()
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    now = time.time()
    stamp = time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(now))
    failure = check()
    report(failure)
    if failure is None:
        print(f"dictation probe: passed ({stamp})", flush=True)
        if state.get("alerted"):
            since = time.strftime("%Y-%m-%d %H:%M", time.localtime(state.get("failing_since", now)))
            state["alerted"] = not push("aqua dictation works again", f"A real test dictation passed at {stamp} "
                                        f"(broken since {since}).")
        state.update(failures=0, last_ok=now, last_error=None, failing_since=None)
    else:
        print(f"dictation probe: FAILED ({stamp}): {failure}", flush=True)
        state["failures"] = state.get("failures", 0) + 1
        state.setdefault("failing_since", None)
        state["failing_since"] = state["failing_since"] or now
        state["last_error"] = failure
        # an expired login means aqua-claude-keepalive could not renew it: a break like any other
        if state["failures"] >= FAIL_RUNS and not state.get("alerted"):
            since = time.strftime("%Y-%m-%d %H:%M", time.localtime(state["failing_since"]))
            state["alerted"] = push("aqua dictation is broken", f"{failure}. Failing since {since}; checked every "
                                    "15 minutes by aqua-dictation-probe on the PC.")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")
    return 0 if failure is None else 1


if __name__ == "__main__":
    sys.exit(main())
