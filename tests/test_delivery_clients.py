import json
import subprocess

import pytest

from aqua.delivery_clients import DeliveryError, notification, opencode_admit


@pytest.fixture
def delivery(tmp_path):
    executable = tmp_path / "opencode.exe"
    executable.write_bytes(b"test fixture, never executed")
    question = {"id": "abc123", "session_id": "session-a", "status": "answered", "answered_at": 1000,
                "questions": [{"question": "Proceed?"}], "answer": {"answers": ["Yes"], "note": ""}}
    return executable, question, {"client": "opencode", "session_id": "session-a"}


def fake_result(args, **kwargs):
    body = json.loads(kwargs["input"])
    payload = body["payload"]
    assert kwargs["timeout"] == 20 and kwargs["capture_output"]
    assert payload["resume"] is True
    data = {"id": payload["id"], "sessionID": body["sessionID"], "type": "synthetic",
            "delivery": payload["delivery"],
            "payload": {k: payload[k] for k in ("text", "description", "metadata")}}
    return subprocess.CompletedProcess(args, 0, json.dumps({"data": data}).encode(), b"")


def test_native_admission_uses_stable_id_and_exact_notification(delivery, monkeypatch):
    calls = []
    def run(args, **kwargs):
        calls.append(kwargs["input"])
        return fake_result(args, **kwargs)
    monkeypatch.setattr(subprocess, "run", run)
    opencode_admit(*delivery)
    opencode_admit(*delivery)
    assert calls[0] == calls[1]
    assert json.loads(calls[0])["payload"]["text"] == notification(delivery[1])


@pytest.mark.parametrize("bad", ["wrong-target", "wrong-payload", "error-json", "invalid-json"])
def test_native_response_must_confirm_payload_and_recipient(delivery, monkeypatch, bad):
    def run(args, **kwargs):
        result = fake_result(args, **kwargs)
        data = json.loads(result.stdout)
        if bad == "wrong-target":
            data["data"]["sessionID"] = "session-b"
        elif bad == "wrong-payload":
            data["data"]["payload"]["text"] = "different answer"
        elif bad == "error-json":
            data = {"error": "not accepted"}
        result.stdout = b"not json" if bad == "invalid-json" else json.dumps(data).encode()
        return result
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(DeliveryError, match="exact destination"):
        opencode_admit(*delivery)


def test_unknown_outcome_is_not_reported_as_admitted(delivery, monkeypatch):
    def run(*args, **kwargs):
        raise subprocess.TimeoutExpired("native-client", 20, output="sensitive answer")
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(DeliveryError, match="outcome unknown") as error:
        opencode_admit(*delivery)
    assert "sensitive" not in str(error.value)


def test_wrong_binding_never_calls_client(delivery, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Client called for the wrong recipient")
    monkeypatch.setattr(subprocess, "run", unexpected)
    delivery[2]["session_id"] = "other-session"
    with pytest.raises(DeliveryError, match="binding mismatch"):
        opencode_admit(*delivery)


def test_large_unicode_answer_stays_out_of_the_message(delivery, monkeypatch):
    delivery[1]["answer"]["note"] = "汉字🌊" * 25000
    def run(args, **kwargs):
        assert len(subprocess.list2cmdline(args)) < 1000
        assert "汉字".encode() not in kwargs["input"] and len(kwargs["input"]) < 1000
        return fake_result(args, **kwargs)
    monkeypatch.setattr(subprocess, "run", run)
    opencode_admit(*delivery)


def test_settings_and_timezone_do_not_change_notification(delivery, monkeypatch):
    before = notification(delivery[1])
    monkeypatch.setenv("AQUA_USER_NAME", "Changed user")
    monkeypatch.setenv("TZ", "Pacific/Honolulu")
    assert notification(delivery[1]) == before


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_invalid_output_bytes_are_bounded(delivery, monkeypatch, stream):
    def run(args, **kwargs):
        result = fake_result(args, **kwargs)
        setattr(result, stream, b"\xffsecret")
        return result
    monkeypatch.setattr(subprocess, "run", run)
    if stream == "stdout":
        with pytest.raises(DeliveryError, match="exact destination"):
            opencode_admit(*delivery)
    else:
        opencode_admit(*delivery)  # stderr is deliberately never decoded or disclosed.


def test_answered_notification_is_a_doorbell_without_the_answers():
    # Claude Code labels the message as from another session, so agents read the answer itself through
    # check_answer, which only returns this conversation's own answers.
    q = {"id": "q1", "title": "Pick a route", "status": "answered",
         "questions": [{"header": "Route", "question": "Which?", "options": [{"label": "A", "description": "long"}]}],
         "answer": {"answers": ["Approve all"], "note": "secret note"}}
    assert notification(q) == "Answer: Aqua notification [aqua:q1]\nAnswered. Read it with check_answer."
    for text in ("Approve all", "secret note", "Route", "long", "Pick a route"):
        assert text not in notification(q)


@pytest.mark.parametrize("q, line", [
    ({"id": "q2", "title": "T", "status": "withdrawn", "questions": []}, "Withdrawn, no answer."),
    ({"id": "q3", "title": "T", "status": "answered", "questions": [], "answer": {"cancelled": True}},
     "Dismissed, no answer."),
    ({"id": "q6", "title": "T", "status": "answered", "questions": [], "answer": {"cancelled": True, "note": "  "}},
     "Dismissed, no answer."),
    ({"id": "q5", "title": "T", "status": "answered", "questions": [],
      "answer": {"cancelled": True, "note": "ask me tomorrow"}}, "Dismissed with a note. Read it with check_answer."),
])
def test_notification_for_an_unanswered_outcome(q, line):
    assert notification(q).split("\n") == [f"Answer: Aqua notification [aqua:{q['id']}]", line]


def test_gateway_admission_hands_the_notice_to_the_gateway(delivery, monkeypatch):
    from aqua.delivery_clients import gateway_admit
    executable, question, route = delivery
    seen = []

    def fake_run(args, **kwargs):
        seen.append(json.loads(kwargs["input"]))
        return subprocess.CompletedProcess(args, 0, json.dumps({"sessionId": "g1", "inputSeq": 7, "duplicate": False}).encode(), b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    gateway_admit(executable, "ws://127.0.0.1:1", question, route)
    assert seen == [{"url": "ws://127.0.0.1:1", "nativeId": "session-a", "clientId": "aqua:abc123",
                     "text": notification(question), "title": str(question.get("title") or "")[:200]}]


def test_gateway_admission_falls_back_for_a_session_the_gateway_does_not_run(delivery, monkeypatch):
    from aqua.delivery_clients import gateway_admit
    executable, question, route = delivery
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(args, 3, b"", b"gateway refused: 404"))
    used = []
    gateway_admit(executable, "ws://127.0.0.1:1", question, route, fallback=lambda q, r: used.append(q["id"]))
    assert used == ["abc123"]


def test_gateway_admission_unknown_outcome_is_retried_not_sent_elsewhere(delivery, monkeypatch):
    from aqua.delivery_clients import gateway_admit
    executable, question, route = delivery
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(args, 1, b"", b""))
    used = []
    with pytest.raises(DeliveryError):
        gateway_admit(executable, "ws://127.0.0.1:1", question, route, fallback=lambda q, r: used.append(q["id"]))
    assert used == []


def test_gateway_admission_passes_absolute_token_file_and_rejects_relative(delivery, monkeypatch, tmp_path):
    from pathlib import Path
    from aqua.delivery_clients import gateway_admit
    executable, question, route = delivery
    token_path = tmp_path / "gateway-token"
    seen = []

    def fake_run(args, **kwargs):
        seen.append(json.loads(kwargs["input"]))
        return subprocess.CompletedProcess(args, 0, json.dumps({"inputSeq": 1}).encode(), b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    gateway_admit(executable, "ws://127.0.0.1:1", question, route, token_file=token_path)
    assert seen[0]["tokenFile"] == str(token_path)
    with pytest.raises(DeliveryError, match="absolute local path"):
        gateway_admit(executable, "ws://127.0.0.1:1", question, route, token_file=Path("relative/token"))
    with pytest.raises(DeliveryError, match="loopback ws:// or wss://"):
        gateway_admit(executable, "ws://example.com:43880", question, route, token_file=token_path)
    with pytest.raises(DeliveryError, match="loopback ws:// or wss://"):
        gateway_admit(executable, "ws://user:pass@127.0.0.1:43880", question, route, token_file=token_path)


def test_mcp_lifespan_validates_chat_gateway_token_file_and_keeps_consumer_id(tmp_path, monkeypatch):
    import asyncio
    from aqua import cli
    from aqua import mcp_server as m

    service_file = tmp_path / "service.json"
    service_file.write_text("{}", encoding="utf-8")
    node = tmp_path / "node"
    node.write_text("", encoding="utf-8")
    token_file = tmp_path / "gateway-token"
    token_file.write_text("tok\n", encoding="utf-8")
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"chat_gateway_token_file": None}), encoding="utf-8")

    monkeypatch.setenv("AQUA_CONFIG", str(cfg))
    assert cli.setting("chat_gateway_token_file") == ""

    monkeypatch.setattr(m, "_native_ready", lambda p: p.is_absolute() and p.is_file())
    monkeypatch.setenv("AQUA_CONSUMER_ID", "test-inst-1")
    monkeypatch.setenv("AQUA_NATIVE_CLIENT", "opencode")
    monkeypatch.setenv("AQUA_OPENCODE_SERVICE_FILE", str(service_file))
    monkeypatch.setenv("AQUA_NODE_PATH", str(node))
    monkeypatch.setenv("AQUA_CHAT_GATEWAY_URL", "ws://127.0.0.1:43880")
    monkeypatch.delenv("AQUA_CHAT_GATEWAY_TOKEN_FILE", raising=False)
    monkeypatch.delenv("AQUA_CHAT_GATEWAY_SOCKET", raising=False)
    monkeypatch.delenv("AQUA_CHAT_GATEWAY_CLIENT", raising=False)

    async def probe():
        async with m.lifespan(None) as state:
            return state["ready"], state["store_error"], state["consumer"]

    ready0, err0, consumer0 = asyncio.run(probe())
    assert ready0 is True and err0 is None

    monkeypatch.setenv("AQUA_CHAT_GATEWAY_TOKEN_FILE", str(token_file))
    ready1, err1, consumer1 = asyncio.run(probe())
    assert ready1 is True and err1 is None and consumer1 == consumer0

    symlink_tok = tmp_path / "symlink-token"
    symlink_tok.symlink_to(token_file)
    for bad_url, bad_tok, expect in (
        ("ws://127.0.0.1:43880", "relative/tok", "absolute local path"),
        ("ws://127.0.0.1:43880", str(tmp_path / "missing"), "missing or not a regular file"),
        ("ws://127.0.0.1:43880", str(tmp_path), "missing or not a regular file"),
        ("ws://127.0.0.1:43880", str(symlink_tok), "missing or not a regular file"),
        ("ws://example.com:43880", str(token_file), "loopback ws:// or wss://"),
        ("ws://[bad", str(token_file), "loopback ws:// or wss://"),
        ("wss://", str(token_file), "loopback ws:// or wss://"),
        ("ws://127.0.0.1:abc", str(token_file), "loopback ws:// or wss://"),
    ):
        monkeypatch.setenv("AQUA_CHAT_GATEWAY_URL", bad_url)
        monkeypatch.setenv("AQUA_CHAT_GATEWAY_TOKEN_FILE", bad_tok)
        ready_bad, err_bad, _ = asyncio.run(probe())
        assert ready_bad is False and err_bad and expect in err_bad


NODE_WS_HARNESS = r"""
import crypto from "node:crypto";
import http from "node:http";
import { spawn } from "node:child_process";

const [bridgePath, mode, expectedToken, stdinPayload] = process.argv.slice(2);
const MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

function decodeFrame(buf) {
  if (buf.length < 2) return null;
  const masked = (buf[1] & 0x80) !== 0;
  let len = buf[1] & 0x7f;
  let off = 2;
  if (len === 126) { if (buf.length < 4) return null; len = buf.readUInt16BE(2); off = 4; }
  else if (len === 127) { if (buf.length < 10) return null; len = Number(buf.readBigUInt64BE(2)); off = 10; }
  const need = off + (masked ? 4 : 0) + len;
  if (buf.length < need) return null;
  let payload = buf.subarray(off + (masked ? 4 : 0), need);
  if (masked) {
    const mask = buf.subarray(off, off + 4);
    payload = Buffer.from(payload);
    for (let i = 0; i < payload.length; i++) payload[i] ^= mask[i & 3];
  }
  return payload.toString("utf8");
}

function encodeTextFrame(text) {
  const data = Buffer.from(text, "utf8");
  const head = data.length < 126 ? Buffer.from([0x81, data.length])
    : Buffer.from([0x81, 126, (data.length >> 8) & 0xff, data.length & 0xff]);
  return Buffer.concat([head, data]);
}

let upgradeCount = 0;
let seenHeader = null;
let seenRpc = null;
const server = http.createServer((_req, res) => { res.statusCode = 426; res.end(); });
server.on("upgrade", (req, socket) => {
  upgradeCount += 1;
  seenHeader = req.headers["x-io-gateway-token"] ?? null;
  if (expectedToken && seenHeader !== expectedToken) {
    socket.write("HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n");
    socket.destroy();
    return;
  }
  const accept = crypto.createHash("sha1").update(req.headers["sec-websocket-key"] + MAGIC).digest("base64");
  socket.write(
    "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n" +
    `Sec-WebSocket-Accept: ${accept}\r\n\r\n`
  );
  if (mode === "drop-before-reply") {
    socket.destroy();
    return;
  }
  let buf = Buffer.alloc(0);
  socket.on("data", (chunk) => {
    if (seenRpc) return;
    buf = Buffer.concat([buf, chunk]);
    const text = decodeFrame(buf);
    if (!text) return;
    seenRpc = JSON.parse(text);
    const reply = mode === "not-found"
      ? { id: seenRpc.id, error: { code: 404, message: "session not found" } }
      : { id: seenRpc.id, result: { sessionId: "g1", inputSeq: 42, duplicate: false } };
    socket.write(encodeTextFrame(JSON.stringify(reply)));
    if (mode !== "keep-open") socket.end();
  });
});

await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
const { port } = server.address();
const payload = JSON.parse(stdinPayload);
if (!payload.url) payload.url = `ws://127.0.0.1:${port}`;
else payload.url = payload.url.replace("__PORT__", String(port));

const child = spawn(process.execPath, [bridgePath], { env: process.env });
let stdout = "", stderr = "";
child.stdout.on("data", (d) => { stdout += d.toString("utf8"); });
child.stderr.on("data", (d) => { stderr += d.toString("utf8"); });
child.stdin.end(JSON.stringify(payload));
const code = await new Promise((resolve) => child.on("close", resolve));
server.closeAllConnections();
server.close();
process.stdout.write(JSON.stringify({ code, stdout, stderr, upgradeCount, seenHeader, seenRpc }));
"""


def test_chat_gateway_bridge_authenticates_and_falls_back(tmp_path):
    import os
    import shutil
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    ver = tuple(int(x) for x in subprocess.check_output([node, "-p", "process.versions.node"], text=True).strip().split(".")[:2])
    if ver < (22, 4):
        pytest.skip("built-in WebSocket with headers requires Node 22.4+")

    bridge = Path(__file__).parents[1] / "src" / "aqua" / "native" / "chat-gateway.mjs"
    harness = tmp_path / "ws-harness.mjs"
    harness.write_text(NODE_WS_HARNESS, encoding="utf-8")
    tok_stdin, tok_env, tok_cfg = "tok-stdin-111", "tok-env-222", "tok-cfg-333"
    f_stdin = tmp_path / "tok-stdin"
    f_env = tmp_path / "tok-env"
    f_cfg = tmp_path / "tok-cfg"
    f_stdin.write_text(tok_stdin + "\n", encoding="utf-8")
    f_env.write_text(tok_env + "\n", encoding="utf-8")
    f_cfg.write_text(tok_cfg + "\n", encoding="utf-8")
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"chat_gateway_token_file": str(f_cfg)}), encoding="utf-8")
    base_req = {"nativeId": "ses_1", "clientId": "aqua:q1", "text": "Answer: Aqua notification [aqua:q1]", "title": "T"}

    def run(mode, expected_token, payload, extra_env=None, drop_aqua_config=False):
        env = {k: v for k, v in os.environ.items()
               if k not in ("AQUA_CHAT_GATEWAY_TOKEN_FILE", "AQUA_CHAT_GATEWAY_SOCKET",
                            "AQUA_CHAT_GATEWAY_CLIENT", "AQUA_CONFIG")}
        if not drop_aqua_config:
            env["AQUA_CONFIG"] = str(tmp_path / "missing-config.json")
        if extra_env:
            env.update(extra_env)
        r = subprocess.run([node, str(harness), str(bridge), mode, expected_token, json.dumps(payload)],
                           env=env, capture_output=True, text=True, timeout=10)
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)

    # 1. Precedence: stdin tokenFile > AQUA_CHAT_GATEWAY_TOKEN_FILE > AQUA_CONFIG config.json
    res = run("ok", tok_stdin, {**base_req, "tokenFile": str(f_stdin)},
              {"AQUA_CHAT_GATEWAY_TOKEN_FILE": str(f_env), "AQUA_CONFIG": str(cfg_file)})
    assert res["code"] == 0 and res["seenHeader"] == tok_stdin and json.loads(res["stdout"])["inputSeq"] == 42
    res = run("ok", tok_env, base_req,
              {"AQUA_CHAT_GATEWAY_TOKEN_FILE": str(f_env), "AQUA_CONFIG": str(cfg_file)})
    assert res["code"] == 0 and res["seenHeader"] == tok_env
    res = run("ok", tok_cfg, base_req, {"AQUA_CONFIG": str(cfg_file)})
    assert res["code"] == 0 and res["seenHeader"] == tok_cfg

    # 2. Default ~/.config/aqua/config.json fallback when AQUA_CONFIG is unset
    fake_home = tmp_path / "home"
    (fake_home / ".config" / "aqua").mkdir(parents=True)
    (fake_home / ".config" / "aqua" / "config.json").write_text(
        json.dumps({"chat_gateway_token_file": str(f_cfg)}), encoding="utf-8")
    res = run("ok", tok_cfg, base_req, {"HOME": str(fake_home)}, drop_aqua_config=True)
    assert res["code"] == 0 and res["seenHeader"] == tok_cfg

    # 3. Persistent server keeping TCP open after reply -> bridge still exits promptly with 0
    res = run("keep-open", tok_stdin, {**base_req, "tokenFile": str(f_stdin)})
    assert res["code"] == 0 and json.loads(res["stdout"])["inputSeq"] == 42

    # 4. Server drops TCP before replying -> prompt exit 1
    res = run("drop-before-reply", tok_stdin, {**base_req, "tokenFile": str(f_stdin)})
    assert res["code"] == 1

    # 5. Authenticated gateway 404 -> exit 3 (triggers direct OpenCode fallback)
    res = run("not-found", tok_stdin, {**base_req, "tokenFile": str(f_stdin)})
    assert res["code"] == 3 and "404" in res["stderr"]

    # 6. Missing token against enforcing gateway -> HTTP 403 -> exit 1 (never leaks token)
    res = run("ok", tok_stdin, base_req)
    assert res["code"] == 1 and res["upgradeCount"] == 1 and tok_stdin not in res["stderr"]

    # 7. Fail-closed with ZERO upgrade attempts on bad token files, symlinks, bad config, or unsafe URLs
    empty_tok = tmp_path / "empty-token"
    empty_tok.write_text("  \n", encoding="utf-8")
    multiline_tok = tmp_path / "multi-token"
    multiline_tok.write_text("part1\npart2\n", encoding="utf-8")
    symlink_tok = tmp_path / "symlink-token"
    symlink_tok.symlink_to(f_stdin)
    bad_cfg = tmp_path / "corrupt-config.json"
    bad_cfg.write_text("{not json", encoding="utf-8")
    nonstring_cfg = tmp_path / "nonstring-config.json"
    nonstring_cfg.write_text(json.dumps({"chat_gateway_token_file": 123}), encoding="utf-8")

    for payload, extra in (
        ({**base_req, "tokenFile": str(tmp_path / "nonexistent")}, None),
        ({**base_req, "tokenFile": str(empty_tok)}, None),
        ({**base_req, "tokenFile": str(multiline_tok)}, None),
        ({**base_req, "tokenFile": str(symlink_tok)}, None),
        ({**base_req, "tokenFile": str(tmp_path)}, None),
        ({**base_req, "tokenFile": "relative/token"}, None),
        ({**base_req, "tokenFile": "   "}, None),
        (base_req, {"AQUA_CONFIG": str(bad_cfg)}),
        (base_req, {"AQUA_CONFIG": str(nonstring_cfg)}),
        ({**base_req, "url": "ws://example.com:43880", "tokenFile": str(f_stdin)}, None),
        ({**base_req, "url": "http://127.0.0.1:__PORT__", "tokenFile": str(f_stdin)}, None),
        ({**base_req, "url": "ws://0.0.0.0:__PORT__", "tokenFile": str(f_stdin)}, None),
        ({**base_req, "url": "ws://127.0.0.1.evil.com:43880", "tokenFile": str(f_stdin)}, None),
        ({**base_req, "url": "ws://user:pass@127.0.0.1:__PORT__", "tokenFile": str(f_stdin)}, None),
    ):
        res = run("ok", "", payload, extra)
        assert res["code"] == 1 and res["upgradeCount"] == 0 and tok_stdin not in res["stderr"], (payload, extra, res)

    # 8. Unauthenticated gateway with no token configured still works, and localhost works with token
    res = run("ok", "", base_req)
    assert res["code"] == 0 and res["seenHeader"] is None and json.loads(res["stdout"])["inputSeq"] == 42
    res = run("ok", tok_stdin, {**base_req, "url": "ws://localhost:__PORT__", "tokenFile": str(f_stdin)})
    assert res["code"] == 0 and res["seenHeader"] == tok_stdin


def test_gateway_socket_and_unix_url_validators():
    from aqua.delivery_clients import gateway_socket_path_ok, gateway_unix_socket_from_url, gateway_unix_url_ok

    assert gateway_socket_path_ok("/run/user/1000/gw/notify.sock") is True
    assert gateway_socket_path_ok("relative/notify.sock") is False
    assert gateway_socket_path_ok("//host/share/notify.sock") is False
    assert gateway_socket_path_ok("/") is False
    assert gateway_socket_path_ok("/a/b\x00c") is False

    assert gateway_unix_url_ok("ws+unix:/run/user/1000/gw/notify.sock:/") is True
    assert gateway_unix_url_ok("ws+unix:///run/user/1000/gw/notify.sock:/") is True
    assert gateway_unix_url_ok("ws+unix:/run/user/1000/gw/notify.sock") is True
    assert gateway_unix_socket_from_url("ws+unix:///run/user/1000/gw/notify.sock:/") == "/run/user/1000/gw/notify.sock"
    assert gateway_unix_url_ok("ws+unix://host/run/notify.sock:/") is False
    assert gateway_unix_url_ok("ws+unix: /run/notify.sock:/") is False
    assert gateway_unix_url_ok("ws+unix:/run/notify.sock :/") is False
    assert gateway_unix_url_ok("ws+unix:/run/notify.sock:bad") is False
    assert gateway_unix_url_ok("ws+unix:/:/") is False
    assert gateway_unix_url_ok("ws://127.0.0.1:43880") is False


def test_gateway_admission_supports_socket_path_unix_url_and_exit_2(delivery, monkeypatch, tmp_path):
    from pathlib import Path
    from aqua.delivery_clients import gateway_admit

    executable, question, route = delivery
    client_mod = tmp_path / "local-client.js"
    client_mod.write_text("", encoding="utf-8")
    seen = []

    def fake_run(args, **kwargs):
        seen.append(json.loads(kwargs["input"]))
        return subprocess.CompletedProcess(
            args, 0, json.dumps({"sessionId": "g1", "inputSeq": 9, "duplicate": False}).encode(), b""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    gateway_admit(executable, None, question, route,
                  socket_path="/run/user/1000/gw/notify.sock", client_module=client_mod)
    assert seen[-1] == {
        "socketPath": "/run/user/1000/gw/notify.sock",
        "clientModule": str(client_mod),
        "nativeId": "session-a",
        "clientId": "aqua:abc123",
        "text": notification(question),
        "title": str(question.get("title") or "")[:200],
    }

    gateway_admit(executable, "ws+unix:/run/user/1000/gw/notify.sock:/", question, route, client_module=client_mod)
    assert seen[-1]["url"] == "ws+unix:/run/user/1000/gw/notify.sock:/"
    assert "socketPath" not in seen[-1] and "tokenFile" not in seen[-1]

    with pytest.raises(DeliveryError, match="not both"):
        gateway_admit(executable, "ws://127.0.0.1:1", question, route, socket_path="/run/notify.sock")
    with pytest.raises(DeliveryError, match="required"):
        gateway_admit(executable, None, question, route)
    with pytest.raises(DeliveryError, match="absolute POSIX"):
        gateway_admit(executable, None, question, route, socket_path="relative.sock")
    with pytest.raises(DeliveryError, match="ws\\+unix"):
        gateway_admit(executable, "ws+unix://bad/notify.sock:/", question, route)
    with pytest.raises(DeliveryError, match="client module"):
        gateway_admit(executable, None, question, route,
                      socket_path="/run/notify.sock", client_module=Path("relative/client.js"))

    # Exit 2 (validation error) must raise DeliveryError and never trigger direct fallback.
    used = []
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(args, 2, b"", b"validation"))
    with pytest.raises(DeliveryError, match="invalid admission parameters"):
        gateway_admit(executable, None, question, route,
                      socket_path="/run/notify.sock", client_module=client_mod,
                      fallback=lambda q, r: used.append(q["id"]))
    assert used == []

    # Boolean inputSeq must be rejected (bool is a subclass of int in Python).
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(
        args, 0, json.dumps({"sessionId": "g1", "inputSeq": True, "duplicate": False}).encode(), b""))
    with pytest.raises(DeliveryError, match="did not confirm"):
        gateway_admit(executable, None, question, route,
                      socket_path="/run/notify.sock", client_module=client_mod)


def test_mcp_lifespan_supports_chat_gateway_socket_and_ws_unix_without_token(tmp_path, monkeypatch):
    import asyncio
    from aqua import mcp_server as m

    service_file = tmp_path / "service.json"
    service_file.write_text("{}", encoding="utf-8")
    node = tmp_path / "node"
    node.write_text("", encoding="utf-8")
    real_client = tmp_path / "release" / "local-client.js"
    real_client.parent.mkdir()
    real_client.write_text("export async function sendGatewayNotify() {}\n", encoding="utf-8")
    link_dir = tmp_path / "current"
    link_dir.symlink_to(real_client.parent)
    client_via_symlink = link_dir / "local-client.js"

    regular_file = tmp_path / "not-a-socket"
    regular_file.write_text("x", encoding="utf-8")
    sock_path = str(tmp_path / "notify.sock")

    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({
        "chat_gateway_socket": sock_path,
        "chat_gateway_client": str(client_via_symlink),
        "chat_gateway_token_file": str(tmp_path / "missing-unused-token"),
    }), encoding="utf-8")

    monkeypatch.setenv("AQUA_CONFIG", str(cfg))
    monkeypatch.setattr(m, "_native_ready", lambda p: p.is_absolute() and p.is_file())
    monkeypatch.setenv("AQUA_CONSUMER_ID", "test-inst-unix")
    monkeypatch.setenv("AQUA_NATIVE_CLIENT", "opencode")
    monkeypatch.setenv("AQUA_OPENCODE_SERVICE_FILE", str(service_file))
    monkeypatch.setenv("AQUA_NODE_PATH", str(node))
    monkeypatch.setenv("AQUA_CHAT_GATEWAY_URL", "ws://127.0.0.1:43880")
    monkeypatch.delenv("AQUA_CHAT_GATEWAY_SOCKET", raising=False)
    monkeypatch.delenv("AQUA_CHAT_GATEWAY_CLIENT", raising=False)
    monkeypatch.delenv("AQUA_CHAT_GATEWAY_TOKEN_FILE", raising=False)

    async def probe():
        async with m.lifespan(None) as state:
            return state["ready"], state["store_error"], state["consumer"]

    # Config chat_gateway_socket + symlinked chat_gateway_client works without needing chat_gateway_token_file,
    # even when a legacy TCP AQUA_CHAT_GATEWAY_URL is in the environment.
    ready0, err0, consumer0 = asyncio.run(probe())
    assert ready0 is True and err0 is None

    # Env ws+unix: URL works without token_file and preserves consumer_id.
    monkeypatch.setenv("AQUA_CHAT_GATEWAY_URL", f"ws+unix:{sock_path}:/")
    ready1, err1, consumer1 = asyncio.run(probe())
    assert ready1 is True and err1 is None and consumer1 == consumer0

    # Validation failures:
    for env_patch, expect in (
        ({"AQUA_CHAT_GATEWAY_SOCKET": "relative/notify.sock"}, "absolute POSIX"),
        ({"AQUA_CHAT_GATEWAY_SOCKET": str(regular_file)}, "not a Unix socket"),
        ({"AQUA_CHAT_GATEWAY_URL": f"ws+unix:{regular_file}:/", "AQUA_CHAT_GATEWAY_SOCKET": ""}, "not a Unix socket"),
        ({"AQUA_CHAT_GATEWAY_URL": "ws+unix://badhost/notify.sock:/", "AQUA_CHAT_GATEWAY_SOCKET": ""}, "ws+unix"),
        ({"AQUA_CHAT_GATEWAY_CLIENT": "relative/client.js"}, "chat_gateway_client"),
        ({"AQUA_CHAT_GATEWAY_CLIENT": str(tmp_path / "missing-client.js")}, "chat_gateway_client"),
    ):
        with monkeypatch.context() as mp:
            for k, v in env_patch.items():
                if v == "":
                    mp.delenv(k, raising=False)
                else:
                    mp.setenv(k, v)
            r, err, _ = asyncio.run(probe())
            assert r is False and err and expect in err, (env_patch, r, err)

    # Missing chat_gateway_client when Unix socket is configured fails readiness.
    cfg_no_client = tmp_path / "config-no-client.json"
    cfg_no_client.write_text(json.dumps({"chat_gateway_socket": sock_path}), encoding="utf-8")
    monkeypatch.setenv("AQUA_CONFIG", str(cfg_no_client))
    monkeypatch.delenv("AQUA_CHAT_GATEWAY_URL", raising=False)
    r_nc, err_nc, _ = asyncio.run(probe())
    assert r_nc is False and err_nc and "chat_gateway_client" in err_nc


FAKE_LOCAL_CLIENT = r"""
import fs from "node:fs";

export async function sendGatewayNotify(opts) {
  const recPath = process.env.TEST_CLIENT_RECORD;
  if (recPath) {
    fs.writeFileSync(recPath, JSON.stringify(opts), "utf8");
  }
  const mode = process.env.TEST_CLIENT_MODE || "delivered";
  if (mode === "delivered") {
    return { status: "delivered", sessionId: "s-live", inputSeq: 17, duplicate: false };
  }
  if (mode === "duplicate") {
    return { status: "delivered", sessionId: "s-live", inputSeq: 17, duplicate: true };
  }
  if (mode === "not_found") {
    return { status: "not_found", code: 404, category: "not_found", retryable: false, reason: "missing session" };
  }
  if (mode === "validation") {
    return { status: "error", category: "validation", retryable: false, outcomeUnknown: false, reason: "secret input invalid" };
  }
  if (mode === "unavailable") {
    return { status: "error", category: "unavailable", retryable: true, outcomeUnknown: true, reason: "ENOENT secret" };
  }
  if (mode === "bad_delivered") {
    return { status: "delivered", sessionId: "s-live", inputSeq: 1.5, duplicate: false };
  }
  throw new Error("unexpected client error");
}
"""


def test_chat_gateway_bridge_with_local_client_module_and_unix_socket(tmp_path):
    import os
    import shutil
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    bridge = Path(__file__).parents[1] / "src" / "aqua" / "native" / "chat-gateway.mjs"
    stub_client = tmp_path / "local-client.mjs"
    stub_client.write_text(FAKE_LOCAL_CLIENT, encoding="utf-8")
    record_file = tmp_path / "recorded.json"
    tok_file = tmp_path / "tok"
    tok_file.write_text("tok-secret-999\n", encoding="utf-8")
    sock_path = "/run/user/1000/test/notify.sock"
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({
        "chat_gateway_socket": sock_path,
        "chat_gateway_client": str(stub_client),
        "chat_gateway_token_file": str(tmp_path / "unused-missing-token"),
    }), encoding="utf-8")
    base_req = {"nativeId": "ses_1", "clientId": "aqua:q9", "text": "Answer: Aqua notification [aqua:q9]", "title": "T"}

    def run_bridge(payload, extra_env=None, mode="delivered"):
        if record_file.exists():
            record_file.unlink()
        env = {k: v for k, v in os.environ.items()
               if k not in ("AQUA_CHAT_GATEWAY_TOKEN_FILE", "AQUA_CHAT_GATEWAY_SOCKET",
                            "AQUA_CHAT_GATEWAY_CLIENT", "AQUA_CONFIG")}
        env["AQUA_CONFIG"] = str(tmp_path / "missing-config.json")
        env["TEST_CLIENT_RECORD"] = str(record_file)
        env["TEST_CLIENT_MODE"] = mode
        if extra_env:
            env.update(extra_env)
        r = subprocess.run([node, str(bridge)], input=json.dumps(payload), env=env,
                           capture_output=True, text=True, timeout=10)
        recorded = json.loads(record_file.read_text(encoding="utf-8")) if record_file.exists() else None
        return r, recorded

    # 1. Explicit socketPath + clientModule -> delivered (exit 0) with no token and isolated env={}
    r, rec = run_bridge({**base_req, "socketPath": sock_path, "clientModule": str(stub_client)})
    assert r.returncode == 0
    assert json.loads(r.stdout) == {"sessionId": "s-live", "inputSeq": 17, "duplicate": False}
    assert rec["socketPath"] == sock_path and "url" not in rec and "token" not in rec
    assert rec["allowWss"] is True and rec["env"] == {} and rec["lane"] == "opencode"
    assert rec["nativeId"] == "ses_1" and rec["clientId"] == "aqua:q9" and rec["sender"] == "aqua"

    # 2. Zero-restart config upgrade: legacy loopback TCP url on stdin upgrades to config chat_gateway_socket
    # even when a legacy TCP tokenFile (pointing at a retired/missing file) was passed on stdin; remote wss://
    # is NOT hijacked by local chat_gateway_socket.
    r, rec = run_bridge({**base_req, "url": "ws://127.0.0.1:43880", "tokenFile": str(tmp_path / "retired-token")},
                        {"AQUA_CONFIG": str(cfg_file)}, mode="duplicate")
    assert r.returncode == 0
    assert json.loads(r.stdout) == {"sessionId": "s-live", "inputSeq": 17, "duplicate": True}
    assert rec["socketPath"] == sock_path and "token" not in rec

    cfg_remote = tmp_path / "config-remote.json"
    cfg_remote.write_text(json.dumps({
        "chat_gateway_socket": sock_path,
        "chat_gateway_client": str(stub_client),
    }), encoding="utf-8")
    r, rec = run_bridge({**base_req, "url": "wss://remote.example/ws"}, {"AQUA_CONFIG": str(cfg_remote)})
    assert r.returncode == 0 and rec["url"] == "wss://remote.example/ws" and "socketPath" not in rec

    # 3. ws+unix: URL on stdin passes url directly with no token
    r, rec = run_bridge({**base_req, "url": f"ws+unix:{sock_path}:/", "clientModule": str(stub_client)})
    assert r.returncode == 0 and rec["url"] == f"ws+unix:{sock_path}:/" and "token" not in rec

    # 4. Outcome mapping: not_found -> exit 3, validation -> exit 2, unavailable/bad_delivered -> exit 1 (no detail leakage)
    r, _ = run_bridge({**base_req, "socketPath": sock_path, "clientModule": str(stub_client)}, mode="not_found")
    assert r.returncode == 3 and "404" in r.stderr
    r, _ = run_bridge({**base_req, "socketPath": sock_path, "clientModule": str(stub_client)}, mode="validation")
    assert r.returncode == 2 and "secret" not in r.stderr
    r, _ = run_bridge({**base_req, "socketPath": sock_path, "clientModule": str(stub_client)}, mode="unavailable")
    assert r.returncode == 1 and "secret" not in r.stderr
    r, _ = run_bridge({**base_req, "socketPath": sock_path, "clientModule": str(stub_client)}, mode="bad_delivered")
    assert r.returncode == 1

    # 5. Authenticated TCP through local-client module passes validated token and fails closed on unsafe URL
    r, rec = run_bridge({**base_req, "url": "ws://127.0.0.1:43880", "tokenFile": str(tok_file), "clientModule": str(stub_client)})
    assert r.returncode == 0 and rec["url"] == "ws://127.0.0.1:43880" and rec["token"] == "tok-secret-999"
    r, rec = run_bridge({**base_req, "url": "ws://example.com:43880", "tokenFile": str(tok_file), "clientModule": str(stub_client)})
    assert r.returncode == 1 and rec is None and "tok-secret-999" not in r.stderr

    # 6. Validation errors before calling client: Unix socket without clientModule, relative clientModule,
    # both url & socketPath, bad stdin JSON -> exit 2
    r, rec = run_bridge({**base_req, "socketPath": sock_path})
    assert r.returncode == 2 and rec is None
    r, rec = run_bridge({**base_req, "socketPath": sock_path, "clientModule": "relative/client.js"})
    assert r.returncode == 2 and rec is None
    r, rec = run_bridge({**base_req, "url": "ws://127.0.0.1:43880", "socketPath": sock_path, "clientModule": str(stub_client)})
    assert r.returncode == 2 and rec is None
    r_bad = subprocess.run([node, str(bridge)], input="{not json", capture_output=True, text=True, timeout=10)
    assert r_bad.returncode == 2
