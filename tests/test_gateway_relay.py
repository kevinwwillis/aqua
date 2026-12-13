"""Tests for persistent aqua-gateway-relay and gateway-hosted Antigravity (agy acp) delivery routing."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from aqua import antigravity_delivery as ag
from aqua import gateway_relay as gr
from aqua import mcp_server as m
from aqua.delivery_clients import DeliveryError, gateway_admit, gateway_lane_ok, gateway_socket_verified

POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="POSIX Unix socket / flock tests")


def _make_owner_only_unix_socket(folder: Path, name: str = "notify.sock"):
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    sock_path = folder / name
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    sock_path.chmod(0o600)
    return srv, sock_path


@POSIX_ONLY
def test_gateway_lane_and_verified_socket_checks():
    assert gateway_lane_ok("opencode") is True
    assert gateway_lane_ok("antigravity") is True
    assert gateway_lane_ok("codex") is True
    assert gateway_lane_ok("Bad Lane") is False
    assert gateway_lane_ok("antigravity\n") is False
    assert gateway_lane_ok("") is False
    assert gr.parse_lane_spec("antigravity") == ("antigravity", "antigravity")
    assert gr.parse_lane_spec("codex=codex-cli") == ("codex", "codex-cli")
    with pytest.raises(DeliveryError, match="Invalid gateway lane"):
        gr.parse_lane_spec("codex=Bad Client")

    # Use a short temp dir under /tmp to stay well below AF_UNIX's 108-byte path limit.
    with tempfile.TemporaryDirectory(prefix="aq-sock-") as td:
        base = Path(td)
        srv, sock_path = _make_owner_only_unix_socket(base / "run")
        try:
            assert gateway_socket_verified(sock_path) is True

            # World/group readable socket must be rejected.
            sock_path.chmod(0o640)
            assert gateway_socket_verified(sock_path) is False
            sock_path.chmod(0o600)

            # Group-accessible parent directory must be rejected.
            (base / "run").chmod(0o750)
            assert gateway_socket_verified(sock_path) is False
            (base / "run").chmod(0o700)
            assert gateway_socket_verified(sock_path) is True

            # Symlink to a valid socket must be rejected (lstat check).
            sym = base / "run" / "sym.sock"
            sym.symlink_to(sock_path)
            assert gateway_socket_verified(sym) is False

            # Symlinked parent directory + `..` traversal must be rejected.
            world_dir = base / "world"
            world_dir.mkdir(mode=0o755)
            world_dir.chmod(0o755)
            world_inner = world_dir / "inner"
            world_inner.mkdir(mode=0o755)
            world_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            world_sock = world_dir / "notify.sock"
            world_srv.bind(str(world_sock))
            world_sock.chmod(0o600)
            try:
                (base / "run" / "sub").symlink_to(world_inner)
                assert gateway_socket_verified(f"{base}/run/sub/../notify.sock") is False
                # Direct symlinked immediate parent dir must also be rejected (O_NOFOLLOW).
                (base / "run-link").symlink_to(base / "run")
                assert gateway_socket_verified(base / "run-link" / "notify.sock") is False
            finally:
                world_srv.close()

            # Regular file must be rejected.
            reg = base / "run" / "not-a-sock"
            reg.write_text("x", encoding="utf-8")
            reg.chmod(0o600)
            assert gateway_socket_verified(reg) is False
        finally:
            srv.close()


def test_gateway_admit_passes_custom_lane_and_validates_client_binding(tmp_path, monkeypatch):
    node = tmp_path / "node"
    node.write_text("", encoding="utf-8")
    client_mod = tmp_path / "local-client.js"
    client_mod.write_text("", encoding="utf-8")
    question = {
        "id": "abcdef012345",
        "session_id": "11111111-2222-3333-4444-555555555555",
        "status": "answered",
        "title": "Test card",
        "answer": {"answers": ["Yes"]},
    }
    route = {"client": "antigravity", "session_id": question["session_id"]}
    seen = []

    def fake_run(args, **kwargs):
        seen.append(json.loads(kwargs["input"]))
        return subprocess.CompletedProcess(
            args, 0, json.dumps({"sessionId": "g1", "inputSeq": 3, "duplicate": False}).encode(), b""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    gateway_admit(
        node,
        None,
        question,
        route,
        socket_path="/run/user/1000/gw/notify.sock",
        client_module=client_mod,
        lane="antigravity",
    )
    assert seen[-1]["lane"] == "antigravity"
    assert seen[-1]["socketPath"] == "/run/user/1000/gw/notify.sock"
    assert seen[-1]["clientId"] == "aqua:abcdef012345"

    # Mismatched client binding and invalid lane (including trailing newline) must fail without calling subprocess.
    with pytest.raises(DeliveryError, match="binding mismatch"):
        gateway_admit(node, None, question, {"client": "opencode", "session_id": question["session_id"]},
                      socket_path="/run/user/1000/gw/notify.sock", client_module=client_mod, lane="antigravity")
    for bad_lane in ("BAD LANE", "antigravity\n"):
        with pytest.raises(DeliveryError, match="Invalid gateway lane"):
            gateway_admit(node, None, question, route,
                          socket_path="/run/user/1000/gw/notify.sock", client_module=client_mod, lane=bad_lane)


def test_chat_gateway_bridge_forwards_and_validates_lane(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    bridge = Path(__file__).parents[1] / "src" / "aqua" / "native" / "chat-gateway.mjs"
    record = tmp_path / "rec.json"
    stub = tmp_path / "client.mjs"
    stub.write_text(
        'import fs from "node:fs";\n'
        'export async function sendGatewayNotify(opts) {\n'
        '  fs.writeFileSync(process.env.REC, JSON.stringify(opts), "utf8");\n'
        '  return { status: "delivered", sessionId: "s1", inputSeq: 5, duplicate: false };\n'
        '}\n',
        encoding="utf-8",
    )
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("AQUA_CHAT_GATEWAY_TOKEN_FILE", "AQUA_CHAT_GATEWAY_SOCKET", "AQUA_CHAT_GATEWAY_CLIENT", "AQUA_CONFIG")
    }
    env["AQUA_CONFIG"] = str(tmp_path / "missing.json")
    env["REC"] = str(record)

    payload = {
        "socketPath": "/run/user/1000/test/notify.sock",
        "clientModule": str(stub),
        "lane": "antigravity",
        "nativeId": "11111111-2222-3333-4444-555555555555",
        "clientId": "aqua:abcdef012345",
        "text": "Answer: Aqua notification [aqua:abcdef012345]\nAnswered. Read it with check_answer.",
        "title": "Test",
    }
    r = subprocess.run([node, str(bridge)], input=json.dumps(payload), env=env, capture_output=True, text=True, timeout=10)
    assert r.returncode == 0
    assert json.loads(record.read_text(encoding="utf-8"))["lane"] == "antigravity"

    r_bad = subprocess.run([node, str(bridge)], input=json.dumps({**payload, "lane": "Bad Lane"}),
                           env=env, capture_output=True, text=True, timeout=10)
    assert r_bad.returncode == 2


@POSIX_ONLY
def test_route_lock_and_relay_running_liveness(tmp_path):
    state_dir = tmp_path / "relay-state"
    sock = "/run/user/1000/gw/notify.sock"
    cid = gr.gateway_consumer("inst-1", "antigravity", sock)
    assert cid == gr.gateway_consumer("inst-1", "antigravity", "/run/user/1000/gw/sub/../notify.sock")
    assert cid != gr.gateway_consumer("inst-1", "antigravity", "/run/user/1000/gw-dev/notify.sock")
    assert gr.relay_running(state_dir, "antigravity", sock) is False

    lock = gr.RouteLock(state_dir, "antigravity", sock, cid, "https://example.test:8460/")
    try:
        # From another process (simulated via subprocess), shared flock probe detects live owner & metadata match.
        script = (
            "import pathlib, sys; from aqua import gateway_relay as gr; "
            "s = pathlib.Path(sys.argv[1]); sock = sys.argv[2]; cid = sys.argv[3]; "
            "assert gr.relay_running(s, 'antigravity', sock, expected_url='https://example.test:8460', expected_consumer=cid) is True; "
            "assert gr.relay_running(s, 'antigravity', sock, expected_url='https://wrong.test', expected_consumer=cid) is False; "
            "assert gr.relay_running(s, 'antigravity', sock, expected_url='https://example.test:8460', expected_consumer='wrong') is False; "
            "print('OK')"
        )
        r = subprocess.run(
            [sys.executable, "-c", script, str(state_dir), sock, cid],
            capture_output=True, text=True, timeout=10,
        )
        assert r.returncode == 0 and r.stdout.strip() == "OK", r.stderr

        # Second exclusive lock in same/another process fails cleanly.
        with pytest.raises(DeliveryError, match="already owns"):
            gr.RouteLock(state_dir, "antigravity", sock, cid, "https://example.test:8460")
    finally:
        lock.close()

    # Once closed, concurrent probes on a stale lock file must report False (LOCK_SH never blocks another LOCK_SH).
    assert gr.relay_running(state_dir, "antigravity", sock, expected_url="https://example.test:8460", expected_consumer=cid) is False


@POSIX_ONLY
def test_run_relay_preflight_dedup_validation_and_shutdown(tmp_path, monkeypatch):
    node = tmp_path / "node"
    node.write_text("#!/bin/sh\n", encoding="utf-8")
    node.chmod(0o755)
    client_mod = tmp_path / "client.js"
    client_mod.write_text("", encoding="utf-8")
    state_dir = tmp_path / "relay-state"

    monkeypatch.setenv("AQUA_URL", "http://aqua.test")
    monkeypatch.setenv("AQUA_CONSUMER_ID", "inst-relay-run")
    monkeypatch.delenv("AQUA_TOKEN", raising=False)

    # Validation checks: bad interval, conflicting lane mapping.
    with pytest.raises(DeliveryError, match="positive finite"):
        asyncio.run(gr.run_relay(sockets=["/run/a.sock"], lanes=["antigravity"], node=node,
                                 client_module=client_mod, state_dir=state_dir, interval=0))
    with pytest.raises(DeliveryError, match="Conflicting Aqua client"):
        asyncio.run(gr.run_relay(sockets=["/run/a.sock"], lanes=["codex=codex-cli", "codex=codex-app"],
                                 node=node, client_module=client_mod, state_dir=state_dir))

    # Preflight failure must NOT leave a lock held (locks acquired only after /api/changes succeeds).
    def failing_transport(_request):
        return httpx.Response(401, json={"detail": "unauthorized"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(gr.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(failing_transport), **kw))
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(gr.run_relay(sockets=["/run/a.sock"], lanes=["antigravity"],
                                 node=node, client_module=client_mod, state_dir=state_dir))
    assert not list(state_dir.glob("*.lock")) if state_dir.exists() else True

    # Duplicate normalized sockets & identical lanes deduplicate cleanly and release locks on cancellation.
    seen_consumers = set()

    def ok_transport(request):
        if request.url.path == "/api/changes":
            return httpx.Response(200, json={"build": "test"})
        if request.url.path.startswith("/api/deliveries/"):
            seen_consumers.add(request.url.path.split("/")[3])
            return httpx.Response(200, json={"items": []})
        return httpx.Response(404)

    monkeypatch.setattr(gr.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(ok_transport), **kw))

    async def run_and_stop():
        task = asyncio.create_task(gr.run_relay(
            sockets=["/run/a.sock", "/run/sub/../a.sock", "/run/b.sock"],
            lanes=["antigravity", "antigravity", "codex=codex-cli"],
            node=node,
            client_module=client_mod,
            state_dir=state_dir,
            interval=0.05,
        ))
        for _ in range(40):
            if len(seen_consumers) == 4:
                break
            await asyncio.sleep(0.02)
        assert len(seen_consumers) == 4
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run_and_stop())
    assert gr.relay_running(state_dir, "antigravity", "/run/a.sock") is False


@POSIX_ONLY
def test_mcp_lifespan_ask_respawn_check_and_hook_for_gateway_hosted_agy(tmp_path, monkeypatch):
    with tempfile.TemporaryDirectory(prefix="aq-agy-") as td:
        base = Path(td)
        srv, sock_path = _make_owner_only_unix_socket(base / "run")
        try:
            relay_state = tmp_path / "relay-state"
            cfg = tmp_path / "config.json"
            cfg.write_text(json.dumps({
                "url": "http://127.0.0.1:18451",
                "consumer_id": "inst-gw-test",
                "chat_gateway_socket": str(sock_path),
                "gateway_relay_state": str(relay_state),
            }), encoding="utf-8")

            long_title = "Gateway   Hosted\nAgy Chat " + ("x" * 250)
            monkeypatch.setenv("AQUA_CONFIG", str(cfg))
            monkeypatch.setenv("AQUA_NATIVE_CLIENT", "antigravity")
            monkeypatch.setenv("IO_GATEWAY_NOTIFY_SOCKET", str(sock_path))
            monkeypatch.setenv("IO_GATEWAY_SESSION_TITLE", long_title)
            monkeypatch.delenv("AQUA_URL", raising=False)
            monkeypatch.delenv("AQUA_CONSUMER_ID", raising=False)
            monkeypatch.delenv("AQUA_SESSION_NAME", raising=False)
            monkeypatch.delenv("AQUA_CHAT_GATEWAY_CLIENT", raising=False)
            monkeypatch.setattr(ag, "engine_pid", lambda: 99999)
            monkeypatch.setattr(ag, "engine_kind", lambda pid: "agy" if pid == 99999 else None)

            async def probe():
                async with m.lifespan(None) as state:
                    return state

            # Works even without chat_gateway_client in config.json (only aqua-gateway-relay invokes it).
            state = asyncio.run(probe())
            expected_cid = gr.gateway_consumer("inst-gw-test", "antigravity", sock_path)
            assert state["ready"] is True and state["store_error"] is None
            assert state["consumer"] == expected_cid
            assert "gateway_relay" in state and "chats" not in state

            # Without a live aqua-gateway-relay, _gateway_relay_route refuses the ask.
            with pytest.raises(ToolError, match="No Aqua gateway relay is running"):
                asyncio.run(m._gateway_relay_route(state["gateway_relay"]))

            # Simulate ask_user -> idle reap -> respawn during brief socket absence -> check_answer ownership intact.
            chat_id = "11111111-2222-3333-4444-555555555555"
            meta = {
                "antigravity.google/conversation_id": chat_id,
                "antigravity.google/root_conversation_id": chat_id,
                "antigravity.google/artifacts_dir": str(tmp_path / "brain" / chat_id),
            }
            created_bodies = []

            def fake_api_handler(request: httpx.Request):
                if request.method == "POST" and request.url.path == "/api/questions":
                    body = json.loads(request.content.decode("utf-8"))
                    created_bodies.append(body)
                    return httpx.Response(200, json={"id": "abcdef012345", **body, "status": "waiting"})
                if request.method == "GET" and request.url.path == "/api/questions/abcdef012345":
                    return httpx.Response(200, json={
                        "id": "abcdef012345",
                        "session_id": chat_id,
                        "status": "answered",
                        "answered_at": 1700000000,
                        "questions": [{"question": "Go?"}],
                        "answer": {"answers": ["Yes"], "note": ""},
                    })
                if request.method == "GET" and request.url.path == "/api/questions/abcdef012345/delivery":
                    return httpx.Response(200, json={
                        "question_id": "abcdef012345",
                        "consumer_id": expected_cid,
                        "client": "antigravity",
                        "session_id": chat_id,
                    })
                return httpx.Response(404)

            async def ask_and_recheck():
                async with httpx.AsyncClient(base_url="http://127.0.0.1:18451",
                                             transport=httpx.MockTransport(fake_api_handler)) as api:
                    state["api"] = api
                    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=state, meta=meta))
                    # Hold a live relay lock from a child process so flock probe succeeds.
                    holder = subprocess.Popen(
                        [sys.executable, "-c",
                         "import pathlib, sys, time; from aqua.gateway_relay import RouteLock; "
                         "lk = RouteLock(pathlib.Path(sys.argv[1]), 'antigravity', sys.argv[2], sys.argv[3], sys.argv[4]); "
                         "print('LOCKED', flush=True); time.sleep(30)",
                         str(relay_state), str(sock_path), expected_cid, "http://127.0.0.1:18451"],
                        stdout=subprocess.PIPE, text=True,
                    )
                    try:
                        assert holder.stdout.readline().strip() == "LOCKED"
                        res = await m.ask_user("Title", [m.Question(question="Go?")], ctx, context="Context")
                        assert "abcdef012345" in res
                    finally:
                        holder.terminate()
                        holder.wait(timeout=5)

                    # Verify session_name was whitespace-collapsed and capped at 200 chars.
                    assert len(created_bodies) == 1
                    assert "\n" not in created_bodies[0]["session_name"]
                    assert len(created_bodies[0]["session_name"]) == 200
                    assert created_bodies[0]["session_name"].startswith("Gateway Hosted Agy Chat ")

                    # Simulate respawn while notify.sock is momentarily missing (ready=False): consumer_id MUST still match!
                    srv.close()
                    sock_path.unlink()
                    async with m.lifespan(None) as respawned:
                        assert respawned["ready"] is False
                        assert respawned["consumer"] == expected_cid
                        respawned["api"] = api
                        ctx2 = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=respawned, meta=meta))
                        ans = await m.check_answer("abcdef012345", ctx2)
                        assert "Yes" in ans

            asyncio.run(ask_and_recheck())

            # Hook must no-op when IO_GATEWAY_NOTIFY_SOCKET is set under agy (even with pending ChatStore cards).
            ag_state = tmp_path / "ag-state"
            store = ag.ChatStore(ag_state)
            k = store.asking(chat_id, tmp_path / "brain" / chat_id)
            store.opened(k, "q12345678901", chat_id)
            assert ag.hook_output({"conversationId": chat_id, "invocationNum": 0}, ag_state, 99999,
                                  environ={"IO_GATEWAY_NOTIFY_SOCKET": str(sock_path)}) == {}

            # Desktop language_server must NOT enter gateway mode even if IO_GATEWAY_NOTIFY_SOCKET is present,
            # and config.json chat_gateway_socket alone must NOT trigger gateway mode for standalone agy.
            monkeypatch.setattr(ag, "engine_kind", lambda pid: "desktop")
            monkeypatch.setattr(ag, "settings_conflict", lambda u, i: None)
            monkeypatch.setattr(ag, "state_folder", lambda: ag_state)
            desktop_state = asyncio.run(probe())
            assert "gateway_relay" not in desktop_state and "chats" in desktop_state

            monkeypatch.setattr(ag, "engine_kind", lambda pid: "agy")
            monkeypatch.delenv("IO_GATEWAY_NOTIFY_SOCKET", raising=False)
            standalone_state = asyncio.run(probe())
            assert "gateway_relay" not in standalone_state and "chats" in standalone_state
        finally:
            try:
                srv.close()
            except OSError:
                pass
