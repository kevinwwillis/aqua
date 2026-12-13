// Hands an answer notice to the agent gateway that runs this OpenCode session, so the gateway queues it as a
// turn of its own, visible and stoppable, instead of a run started behind its back. The notice travels on
// stdin. Exit 0: queued (stdout is the gateway's reply). Exit 3: the gateway runs no such session. Exit 2:
// invalid request or configuration parameters (never falls back). Exit 1: outcome unknown; a retry with the
// same client id is safe, the gateway counts an input once.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "[::1]"]);
const MAX_TOKEN_BYTES = 4096;
const LANE_RE = /^[a-z0-9][a-z0-9-]{0,63}$/;

class ValidationError extends Error {}

function isLocalAbsolute(p) {
  if (typeof p !== "string" || !path.isAbsolute(p)) return false;
  if (p.startsWith("\\\\") || p.startsWith("//")) return false;
  if (process.platform === "win32" && !/^[A-Za-z]:[\\/]/.test(p)) return false;
  return true;
}

function isPosixSocketPath(p) {
  if (typeof p !== "string") return false;
  if (!p || p.includes("\0") || !p.startsWith("/") || p.startsWith("//")) return false;
  return path.posix.normalize(p) !== "/";
}

function isValidWsUnixUrl(raw) {
  if (typeof raw !== "string" || !raw.startsWith("ws+unix:")) return false;
  let rest = raw.slice("ws+unix:".length);
  if (rest.startsWith("///")) rest = rest.slice(2);
  else if (rest.startsWith("//")) return false;
  const colonIdx = rest.indexOf(":");
  const rawPath = colonIdx >= 0 ? rest.slice(0, colonIdx) : rest;
  const reqPath = colonIdx >= 0 ? rest.slice(colonIdx + 1) : "/";
  if (reqPath && !reqPath.startsWith("/")) return false;
  return isPosixSocketPath(rawPath);
}

let cachedConfig;
function readAquaConfig() {
  if (cachedConfig !== undefined) return cachedConfig;
  const cfgPath = (process.env.AQUA_CONFIG || "").trim() || path.join(os.homedir(), ".config", "aqua", "config.json");
  let rawText;
  try {
    rawText = fs.readFileSync(cfgPath, "utf8");
  } catch (err) {
    if (err && err.code === "ENOENT") {
      cachedConfig = {};
      return cachedConfig;
    }
    throw err;
  }
  const raw = JSON.parse(rawText);
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) throw new Error("invalid config");
  cachedConfig = raw;
  return cachedConfig;
}

function configString(key) {
  const raw = readAquaConfig();
  const val = raw[key];
  if (val === undefined || val === null) return "";
  if (typeof val !== "string") throw new Error(`invalid config ${key}`);
  return val.trim();
}

function resolveClientModule(stdinClientModule) {
  if (stdinClientModule !== undefined && stdinClientModule !== null) {
    if (typeof stdinClientModule !== "string" || !stdinClientModule.trim()) {
      throw new ValidationError("invalid client module");
    }
    const trimmed = stdinClientModule.trim();
    if (!isLocalAbsolute(trimmed)) throw new ValidationError("client module must be a local absolute path");
    return trimmed;
  }
  const fromEnv = (process.env.AQUA_CHAT_GATEWAY_CLIENT || "").trim();
  const resolved = fromEnv || configString("chat_gateway_client");
  if (!resolved) return "";
  if (!isLocalAbsolute(resolved)) throw new ValidationError("client module must be a local absolute path");
  return resolved;
}

function resolveTokenFile(stdinTokenFile) {
  if (stdinTokenFile !== undefined && stdinTokenFile !== null) {
    if (typeof stdinTokenFile !== "string" || !stdinTokenFile.trim()) throw new Error("invalid token file");
    return stdinTokenFile.trim();
  }
  const fromEnv = (process.env.AQUA_CHAT_GATEWAY_TOKEN_FILE || "").trim();
  if (fromEnv) return fromEnv;
  return configString("chat_gateway_token_file");
}

function resolveEndpoint(stdinSocketPath, stdinUrl) {
  const hasSocketArg = stdinSocketPath !== undefined && stdinSocketPath !== null;
  const hasUrlArg = stdinUrl !== undefined && stdinUrl !== null && String(stdinUrl).trim() !== "";
  if (hasSocketArg && hasUrlArg) throw new ValidationError("specify either url or socketPath, not both");

  if (hasSocketArg) {
    if (typeof stdinSocketPath !== "string" || !isPosixSocketPath(stdinSocketPath.trim())) {
      throw new ValidationError("invalid socket path");
    }
    return { socketPath: stdinSocketPath.trim(), isUnix: true, upgradedFromTcp: false };
  }

  if (typeof stdinUrl === "string" && stdinUrl.trim().startsWith("ws+unix:")) {
    const trimmed = stdinUrl.trim();
    if (!isValidWsUnixUrl(trimmed)) throw new ValidationError("invalid ws+unix url");
    return { url: trimmed, isUnix: true, upgradedFromTcp: false };
  }

  let trimmedUrl = "";
  let parsed = null;
  if (hasUrlArg) {
    if (typeof stdinUrl !== "string") throw new ValidationError("invalid gateway url");
    trimmedUrl = stdinUrl.trim();
    try {
      parsed = new URL(trimmedUrl);
    } catch {
      throw new Error("invalid gateway url");
    }
    if (parsed.username || parsed.password) throw new Error("refusing gateway URL with credentials");
    if (parsed.protocol !== "ws:" && parsed.protocol !== "wss:") {
      throw new Error("gateway URL must use ws:, wss:, or ws+unix:");
    }
  }

  // Zero-restart upgrade for already-running MCP processes that still pass a local loopback ws:// URL (with or
  // without a legacy TCP tokenFile): prefer configured AQUA_CHAT_GATEWAY_SOCKET / chat_gateway_socket, without
  // hijacking remote wss:// or non-loopback URLs.
  const isLoopbackWs = parsed !== null && parsed.protocol === "ws:" && LOOPBACK_HOSTS.has(parsed.hostname);
  if (!hasUrlArg || isLoopbackWs) {
    const fromEnv = (process.env.AQUA_CHAT_GATEWAY_SOCKET || "").trim();
    const sock = fromEnv || configString("chat_gateway_socket");
    if (sock) {
      if (!isPosixSocketPath(sock)) throw new ValidationError("invalid configured socket path");
      return { socketPath: sock, isUnix: true, upgradedFromTcp: hasUrlArg };
    }
  }

  if (!hasUrlArg) {
    throw new ValidationError("gateway url or socketPath is required");
  }
  return { url: trimmedUrl, isUnix: false, upgradedFromTcp: false };
}

function readGatewayToken(tokenFile, url, isUnix) {
  if (!tokenFile) return null;
  if (!isLocalAbsolute(tokenFile)) throw new Error("token file must be a local absolute path");
  if (!isUnix) {
    const parsed = new URL(url);
    if (parsed.username || parsed.password) throw new Error("refusing gateway URL with credentials");
    if (parsed.protocol !== "wss:" && !(parsed.protocol === "ws:" && LOOPBACK_HOSTS.has(parsed.hostname))) {
      throw new Error("refusing to send gateway token over non-loopback ws");
    }
  }
  const flags = fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW || 0) | (fs.constants.O_NONBLOCK || 0);
  const fd = fs.openSync(tokenFile, flags);
  let raw;
  try {
    const st = fs.fstatSync(fd);
    if (!st.isFile() || st.size <= 0 || st.size > MAX_TOKEN_BYTES) throw new Error("invalid gateway token file");
    const buf = Buffer.alloc(st.size);
    const read = fs.readSync(fd, buf, 0, st.size, 0);
    raw = buf.subarray(0, read).toString("utf8");
  } finally {
    fs.closeSync(fd);
  }
  const token = raw.trim();
  if (!/^[\x21-\x7e]+$/.test(token)) throw new Error("invalid gateway token");
  return token;
}

function exitWith(stream, text, code) {
  stream.write(text, () => process.exit(code));
}

async function sendViaClientModule(clientModule, endpoint, token, { lane, nativeId, clientId, text, title }) {
  const mod = await import(pathToFileURL(clientModule).href);
  if (typeof mod?.sendGatewayNotify !== "function") {
    throw new ValidationError("gateway client module missing sendGatewayNotify");
  }
  const outcome = await mod.sendGatewayNotify({
    ...(endpoint.socketPath ? { socketPath: endpoint.socketPath } : { url: endpoint.url }),
    ...(token ? { token } : {}),
    allowWss: true,
    env: {},
    lane,
    nativeId,
    clientId,
    sender: "aqua",
    input: text,
    ...(title ? { title } : {}),
    timeoutMs: 15000,
  });
  if (
    outcome?.status === "delivered" &&
    typeof outcome.sessionId === "string" &&
    Number.isInteger(outcome.inputSeq)
  ) {
    exitWith(
      process.stdout,
      JSON.stringify({
        sessionId: outcome.sessionId,
        inputSeq: outcome.inputSeq,
        duplicate: outcome.duplicate === true,
      }),
      0,
    );
    return;
  }
  if (outcome?.status === "not_found") {
    exitWith(process.stderr, "gateway refused: 404\n", 3);
    return;
  }
  if (outcome?.category === "validation") {
    exitWith(process.stderr, "gateway validation error\n", 2);
    return;
  }
  exitWith(process.stderr, "gateway admission unconfirmed\n", 1);
}

async function sendViaBuiltinWebSocket(endpoint, token, { lane, nativeId, clientId, text, title }) {
  const reply = await new Promise((resolve, reject) => {
    let settled = false;
    const finish = (fn, value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      fn(value);
    };
    const socket = token
      ? new WebSocket(endpoint.url, { headers: { "x-io-gateway-token": token } })
      : new WebSocket(endpoint.url);
    const closeQuietly = () => { try { socket.close(); } catch {} };
    const timer = setTimeout(() => { finish(reject, new Error("timeout")); closeQuietly(); }, 15000);
    socket.addEventListener("open", () => socket.send(JSON.stringify({
      id: 1, method: "input/notify",
      params: { lane, nativeId, clientId, sender: "aqua", input: text, ...(title ? { title } : {}) },
    })));
    socket.addEventListener("message", (event) => {
      let message;
      try { message = JSON.parse(String(event.data)); } catch { return; }
      if (message?.id !== 1) return;
      finish(resolve, message);
      closeQuietly();
    });
    socket.addEventListener("error", () => finish(reject, new Error("socket")));
    socket.addEventListener("close", () => finish(reject, new Error("closed")));
  });
  if (reply.error) {
    const errCode = Number.isInteger(reply.error.code) ? reply.error.code : "unknown";
    if (reply.error.code === 404) {
      exitWith(process.stderr, "gateway refused: 404\n", 3);
    } else if (reply.error.code === 400 || reply.error.code === 413) {
      exitWith(process.stderr, "gateway validation error\n", 2);
    } else {
      exitWith(process.stderr, `gateway refused: ${errCode}\n`, 1);
    }
  } else {
    exitWith(process.stdout, JSON.stringify(reply.result), 0);
  }
}

try {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  let parsedInput;
  try {
    parsedInput = JSON.parse(Buffer.concat(chunks).toString("utf8"));
  } catch {
    throw new ValidationError("invalid stdin json");
  }
  if (!parsedInput || typeof parsedInput !== "object" || Array.isArray(parsedInput)) {
    throw new ValidationError("stdin must be a json object");
  }
  const { url, socketPath, lane: rawLane, nativeId, clientId, text, title, tokenFile, clientModule } = parsedInput;
  const lane = rawLane === undefined || rawLane === null ? "opencode" : rawLane;
  if (typeof lane !== "string" || !LANE_RE.test(lane)) {
    throw new ValidationError("invalid gateway lane");
  }
  const endpoint = resolveEndpoint(socketPath, url);
  const resolvedClientModule = resolveClientModule(clientModule);
  // Unix sockets rely on OS permissions: never read configured TCP token files, and when a legacy loopback TCP
  // call was upgraded to chat_gateway_socket, ignore its legacy TCP stdin tokenFile as well.
  const resolvedTokenFile = endpoint.isUnix
    ? (!endpoint.upgradedFromTcp && tokenFile !== undefined && tokenFile !== null ? resolveTokenFile(tokenFile) : "")
    : resolveTokenFile(tokenFile);
  const token = readGatewayToken(resolvedTokenFile, endpoint.url, endpoint.isUnix);
  if (resolvedClientModule) {
    await sendViaClientModule(resolvedClientModule, endpoint, token, { lane, nativeId, clientId, text, title });
  } else if (endpoint.isUnix) {
    throw new ValidationError("unix socket requires chat_gateway_client");
  } else {
    await sendViaBuiltinWebSocket(endpoint, token, { lane, nativeId, clientId, text, title });
  }
} catch (err) {
  // Never expose the answer notice, token, or the gateway's reply in diagnostics.
  if (err instanceof ValidationError) {
    exitWith(process.stderr, "gateway validation error\n", 2);
  } else {
    exitWith(process.stderr, "gateway admission unconfirmed\n", 1);
  }
}
