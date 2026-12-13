"""Persistent background relay for gateway-hosted sessions (for example idle-reaped `agy acp` workers).

Per-session MCP servers spawned by an idle-reaped worker exit when the worker is reaped, so answers submitted
later would sit unclaimed if delivery only ran inside `aqua-mcp`. This relay runs continuously, polls Aqua for
each configured (lane, notify.sock) consumer ID, and hands answers to the gateway over its owner-only Unix socket
via the configured gateway client module.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
import posixpath
import shutil
import stat
import sys
import time
from functools import partial
from pathlib import Path

import httpx

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

from . import cli
from .delivery_clients import DeliveryError, gateway_admit, gateway_lane_ok, gateway_socket_path_ok
from .delivery_worker import BackgroundDelivery


def state_folder() -> Path:
    configured = cli.setting("gateway_relay_state")
    return Path(configured) if configured else Path.home() / ".local" / "state" / "aqua" / "gateway-relay"


def gateway_consumer(installation_id: str, lane: str, notify_socket: str | Path) -> str:
    """Deterministic Aqua delivery consumer ID for one (installation, lane, notify.sock) route."""
    norm = posixpath.normpath(str(notify_socket).strip())
    return hashlib.sha256(f"{installation_id}:gateway:{lane}\0{norm}".encode()).hexdigest()


def lock_path(state_dir: Path, lane: str, notify_socket: str | Path) -> Path:
    norm = posixpath.normpath(str(notify_socket).strip())
    key = hashlib.sha256(f"{lane}\0{norm}".encode()).hexdigest()[:16]
    return state_dir / f"{lane}-{key}.lock"


def _read_lock_metadata(fd: int) -> dict | None:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 8192).decode("utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, UnicodeError):
        return None


def relay_running(state_dir: Path, lane: str, notify_socket: str | Path, *,
                  expected_url: str | None = None, expected_consumer: str | None = None) -> bool:
    """True when a live aqua-gateway-relay holds the exclusive lock for this (lane, socket) and config."""
    if fcntl is None or not gateway_lane_ok(lane) or not gateway_socket_path_ok(notify_socket):
        return False
    norm = posixpath.normpath(str(notify_socket).strip())
    path = lock_path(state_dir, lane, norm)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return False
        try:
            # Shared non-blocking probe: concurrent probes never block each other, while a live relay's
            # exclusive lock reliably raises BlockingIOError.
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            meta = _read_lock_metadata(fd)
            if meta is None:
                time.sleep(0.05)
                meta = _read_lock_metadata(fd)
            if not meta:
                return False
            if meta.get("lane") != lane or meta.get("socket") != norm:
                return False
            if expected_url is not None and meta.get("url") != expected_url.rstrip("/"):
                return False
            if expected_consumer is not None and meta.get("consumer_id") != expected_consumer:
                return False
            return True
        else:
            # No exclusive holder: lock file is stale from a dead process.
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            return False
    finally:
        os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(data):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("short write to lock file")
        written += n


class RouteLock:
    """Exclusive per-(lane, socket) lock held for the lifetime of a running gateway relay worker."""

    def __init__(self, state_dir: Path, lane: str, notify_socket: str, consumer_id: str, url: str):
        if fcntl is None:
            raise DeliveryError("Gateway relay requires POSIX flock support")
        if not state_dir.is_absolute():
            raise DeliveryError("Gateway relay state folder must be an absolute path")
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        state_dir.chmod(0o700)
        norm = posixpath.normpath(notify_socket.strip())
        self.path = lock_path(state_dir, lane, norm)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        self.fd = os.open(self.path, flags, 0o600)
        try:
            st = os.fstat(self.fd)
            if not stat.S_ISREG(st.st_mode):
                raise DeliveryError(f"Gateway relay lock path is not a regular file: {self.path}")
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                raise DeliveryError(f"Gateway relay lock file is not owned by this user: {self.path}")
            os.fchmod(self.fd, 0o600)
            acquired = False
            for attempt in range(5):
                try:
                    fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if attempt < 4:
                        time.sleep(0.02)
            if not acquired:
                raise DeliveryError(f"Another aqua-gateway-relay already owns {lane} on {norm}")
        except Exception:
            os.close(self.fd)
            self.fd = -1
            raise
        payload = json.dumps({
            "pid": os.getpid(),
            "lane": lane,
            "socket": norm,
            "consumer_id": consumer_id,
            "url": url.rstrip("/"),
        }).encode("utf-8")
        try:
            os.ftruncate(self.fd, 0)
            os.lseek(self.fd, 0, os.SEEK_SET)
            _write_all(self.fd, payload)
            os.fsync(self.fd)
        except OSError:
            self.close()
            raise

    def close(self) -> None:
        if self.fd >= 0:
            try:
                if fcntl is not None:
                    fcntl.flock(self.fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1


def parse_lane_spec(spec: str) -> tuple[str, str]:
    """Parse `<lane>` or `<lane>=<aqua_client>` (e.g. `antigravity` or `codex=codex-cli`)."""
    raw = spec.strip()
    if "=" in raw:
        lane, client = (part.strip() for part in raw.split("=", 1))
    else:
        lane, client = raw, raw
    if not gateway_lane_ok(lane) or not gateway_lane_ok(client):
        raise DeliveryError(f"Invalid gateway lane specification: {spec}")
    return lane, client


def _resolve_node(arg: str | None) -> Path:
    raw = (arg or "").strip() or cli.setting("node_path") or (shutil.which("node") or "")
    path = Path(raw) if raw else Path("")
    if not path.is_absolute() or not path.is_file() or (os.name != "nt" and not os.access(path, os.X_OK)):
        raise DeliveryError("Configured Node executable is unavailable")
    return path


def _resolve_client_module(arg: str | None) -> Path:
    raw = (arg or "").strip() or cli.setting("chat_gateway_client")
    path = Path(raw) if raw else Path("")
    if not path.is_absolute() or str(path).startswith(("\\\\", "//")) or not path.is_file():
        raise DeliveryError("Configured chat_gateway_client must be an absolute path to an existing file")
    return path


async def run_relay(*, sockets: list[str], lanes: list[str], node: Path, client_module: Path,
                    state_dir: Path, interval: float = 2.0) -> None:
    if not math.isfinite(interval) or interval <= 0:
        raise DeliveryError("Poll interval must be a positive finite number")
    url = cli.base_url()
    installation_id = cli.setting("consumer_id")
    if not installation_id:
        raise DeliveryError("Aqua consumer_id is not set")
    if not sockets:
        raise DeliveryError("At least one gateway notify socket is required")
    if not lanes:
        raise DeliveryError("At least one gateway lane is required")

    norm_sockets: list[str] = []
    seen_sockets: set[str] = set()
    for sock in sockets:
        if not gateway_socket_path_ok(sock):
            raise DeliveryError(f"Gateway socket must be an absolute POSIX path: {sock}")
        norm = posixpath.normpath(sock)
        if norm not in seen_sockets:
            seen_sockets.add(norm)
            norm_sockets.append(norm)

    lane_clients: dict[str, str] = {}
    parsed_lanes: list[tuple[str, str]] = []
    for spec in lanes:
        lane, aqua_client = parse_lane_spec(spec)
        if lane in lane_clients:
            if lane_clients[lane] != aqua_client:
                raise DeliveryError(f"Conflicting Aqua client mapping for lane {lane!r}")
            continue
        lane_clients[lane] = aqua_client
        parsed_lanes.append((lane, aqua_client))

    locks: list[RouteLock] = []
    routes: list[tuple[str, str, str, str]] = []
    try:
        async with httpx.AsyncClient(base_url=url, headers=cli.auth_headers(), timeout=15) as http:
            # Verify Aqua connectivity/auth before claiming route locks so probes never see an unhealthy relay as live.
            (await http.get("/api/changes", params={"wait": 0})).raise_for_status()
            for lane, aqua_client in parsed_lanes:
                for norm in norm_sockets:
                    cid = gateway_consumer(installation_id, lane, norm)
                    locks.append(RouteLock(state_dir, lane, norm, cid, url))
                    routes.append((lane, aqua_client, norm, cid))
            tasks = []
            for lane, aqua_client, norm, cid in routes:
                admit = partial(
                    gateway_admit,
                    node,
                    None,
                    fallback=None,
                    socket_path=norm,
                    client_module=client_module,
                    lane=lane,
                    expected_client=aqua_client,
                )
                worker = BackgroundDelivery(http, cid, admit)
                tasks.append(asyncio.create_task(worker.run(interval=interval), name=f"aqua-gateway-relay:{lane}"))
            print(f"Aqua gateway relay is running ({len(routes)} route(s)).", flush=True)
            try:
                await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        for lock in locks:
            lock.close()


def main(argv: list[str] | None = None) -> int:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(
        prog="aqua-gateway-relay",
        description="Persistent Aqua answer delivery relay for gateway-hosted sessions over Unix notify sockets.",
    )
    parser.add_argument("--socket", action="append", default=None,
                        help="Unix notify socket path (repeatable; defaults to chat_gateway_socket setting)")
    parser.add_argument("--lane", action="append", default=None,
                        help="Gateway lane spec `<lane>` or `<lane>=<aqua_client>` (repeatable; defaults to antigravity)")
    parser.add_argument("--client-module", help="Path to gateway local-client module (default: chat_gateway_client)")
    parser.add_argument("--node", help="Path to Node executable (default: node_path setting or node on PATH)")
    parser.add_argument("--state-dir", help="State directory for relay lock files (default: ~/.local/state/aqua/gateway-relay)")
    parser.add_argument("--interval", type=float, default=2.0, help="Poll interval in seconds (default: 2.0)")
    args = parser.parse_args(argv)
    try:
        if args.socket is None:
            default_sock = cli.setting("chat_gateway_socket")
            sockets = [default_sock] if default_sock else []
        else:
            if any(not s.strip() for s in args.socket):
                raise DeliveryError("--socket cannot be empty")
            sockets = [s.strip() for s in args.socket]
        if args.lane is None:
            lanes = ["antigravity"]
        else:
            if any(not ln.strip() for ln in args.lane):
                raise DeliveryError("--lane cannot be empty")
            lanes = [ln.strip() for ln in args.lane]
        state_dir = Path(args.state_dir) if args.state_dir else state_folder()
        node = _resolve_node(args.node)
        client_module = _resolve_client_module(args.client_module)
        asyncio.run(run_relay(
            sockets=sockets,
            lanes=lanes,
            node=node,
            client_module=client_module,
            state_dir=state_dir,
            interval=args.interval,
        ))
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        sys.exit(f"Aqua gateway relay stopped: {type(exc).__name__}: {exc}")
