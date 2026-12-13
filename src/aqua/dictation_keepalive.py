"""Keeps the PC's Claude login fresh, so dictation does not stop when no Claude session has run for hours.

The relay borrows the login Claude Code keeps and never renews it itself (two programs renewing one login can sign
each other out). Claude Code renews it only when it runs and finds it within a few minutes of expiry (seen
2026-11-15: calls with 18 and 8 minutes left did not renew; a Claude process 4 minutes before expiry did). A timer
runs this every 2 minutes; it does nothing until the login has under RENEW_WITHIN_S left, or has expired. Then it runs Claude Code, cheapest first:

1. `claude auth status` (no model call);
2. one tiny call to the newest Haiku at low effort, with no tools, from an empty folder.

It stops at the first one after which the login's expiry moved later. Exit 0 when the login is fresh, 1 when it
could not be renewed (the probe then reports the expired login and alerts). Run: `aqua-claude-keepalive`.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import time

from .dictation_relay import login_state

RENEW_WITHIN_S = 4 * 60  # inside Claude Code's own renewal window; two timer runs before expiry
MODEL, EFFORT = "haiku", "low"  # the family alias runs its newest model; overridable here
STEPS = [
    ("claude auth status", ["claude", "auth", "status"], None),
    (f"one {MODEL} call", ["claude", "-p", "--model", MODEL, "--effort", EFFORT, "--no-session-persistence",
                            "--tools", ""], "Reply with the single word: ok"),
]


def expires_at() -> float | None:
    return login_state()[1]


def main() -> int:
    before = expires_at()
    if before is None:
        print("claude keep-alive: no Claude login on this PC; nothing to renew", flush=True)
        return 1
    left = before - time.time()
    if left > RENEW_WITHIN_S:
        print(f"claude keep-alive: login fresh for {left / 3600:.1f} h; nothing to do", flush=True)
        return 0
    with tempfile.TemporaryDirectory(prefix="aqua-keepalive-") as empty:
        for name, cmd, stdin in STEPS:
            try:
                done = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=120, cwd=empty)
                said = (done.stdout + done.stderr).strip().splitlines()[-1:] or [""]
            except (OSError, subprocess.SubprocessError) as e:
                said = [f"{type(e).__name__}: {e}"]
            after = expires_at()
            if after is not None and after > before:
                print(f"claude keep-alive: {name} renewed the login, now until "
                      f"{time.strftime('%Y-%m-%d %H:%M %Z', time.localtime(after))}", flush=True)
                return 0
            print(f"claude keep-alive: {name} did not renew the login ({said[0][:200]})", flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
