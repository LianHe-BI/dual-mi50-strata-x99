#!/usr/bin/env node
/**
 * x99-api-tap: Ultra-lightweight transparent HTTP/SSE/WS reverse proxy in front of New API.
 * - Listens on :3000 (client-facing, zero URL changes) -> forwards to 127.0.0.1:3001 (New API)
 * - Maps Authorization/x-api-key via SHA-256 against read-only one-api.db tokens table in RAM
 *   (ZERO raw keys logged, ZERO keys persisted, ZERO prompt body buffered or inspected)
 * - Enforces optional priority-aware front-door inference queue (TAP_PRIORITY_IPS)
 * - Guards against half-open / stalled zombie connections holding concurrency slots:
 *   inbound TCP keepalive, request-body upload idle timeout, upstream response-headers
 *   ceiling, stream idle timeout, and loopback-only POST /abort/<id>.
 * - Exposes strictly loopback-only http://127.0.0.1:3009/inflight for x99-monitor exact user attribution
 */

import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import { DatabaseSync } from "node:sqlite";

const TAP_BIND = process.env.TAP_BIND || "0.0.0.0";
const TAP_PORT = Number(process.env.TAP_PORT || 3000);
const UPSTREAM_HOST = process.env.UPSTREAM_HOST || "127.0.0.1";
const UPSTREAM_PORT = Number(process.env.UPSTREAM_PORT || 3001);
const ADMIN_BIND = process.env.ADMIN_BIND || "127.0.0.1";
const ADMIN_PORT = Number(process.env.ADMIN_PORT || 3009);
const NEWAPI_DB = process.env.NEWAPI_DB || `${process.env.HOME || "/var/lib"}/services/new-api/data/one-api.db`;
const PRIORITY_IPS = new Set((process.env.TAP_PRIORITY_IPS || "").split(",").map((ip) => ip.trim()).filter(Boolean));
const INFERENCE_PARALLEL = Number(process.env.TAP_INFERENCE_PARALLEL || 2);
const MAX_WAITING = Number(process.env.TAP_INFERENCE_MAX_QUEUE || 6);
const WAIT_TIMEOUT_MS = Number(process.env.TAP_INFERENCE_WAIT_S || 180) * 1000;

// Anti-zombie socket & phase timeout guardrails (0 disables an individual timeout).
// Defaults preserve slow-but-alive DERP uploads and long 248K prefills / thinking streams,
// while reaping truly stalled half-open sockets so they can never pin a concurrency slot.
const CLIENT_KEEPALIVE_MS = Number(process.env.TAP_CLIENT_KEEPALIVE_MS ?? 15000);
const BODY_IDLE_MS = Number(process.env.TAP_BODY_IDLE_S ?? 90) * 1000;
const UPSTREAM_HEADERS_MS = Number(process.env.TAP_UPSTREAM_HEADERS_S ?? 900) * 1000;
const STREAM_IDLE_MS = Number(process.env.TAP_STREAM_IDLE_S ?? 600) * 1000;

if (!Number.isSafeInteger(INFERENCE_PARALLEL) || INFERENCE_PARALLEL < 1 ||
    !Number.isSafeInteger(MAX_WAITING) || MAX_WAITING < 1 ||
    !Number.isSafeInteger(WAIT_TIMEOUT_MS) || WAIT_TIMEOUT_MS < 1 || WAIT_TIMEOUT_MS > 2147483647) {
  throw new Error("Invalid inference queue settings");
}
for (const [name, val] of [
  ["TAP_CLIENT_KEEPALIVE_MS", CLIENT_KEEPALIVE_MS],
  ["TAP_BODY_IDLE_S", BODY_IDLE_MS],
  ["TAP_UPSTREAM_HEADERS_S", UPSTREAM_HEADERS_MS],
  ["TAP_STREAM_IDLE_S", STREAM_IDLE_MS],
]) {
  if (!Number.isFinite(val) || val < 0 || val > 2147483647) {
    throw new Error(`Invalid timeout setting ${name}=${val}`);
  }
}

const TRACKED_PATHS = new Set([
  "/v1/chat/completions",
  "/v1/messages",
  "/v1/responses",
  "/v1/completions",
  "/v1/images/generations",
]);

function sha256Hex(str) {
  return crypto.createHash("sha256").update(str, "utf8").digest("hex");
}

// ---- Read-only SHA-256 token lookup map (never retains plaintext keys) ----
let tokenHashMap = new Map();
let lastTokenReloadMs = 0;
let tokensLoadedCount = 0;

function reloadTokens(force = false) {
  const now = Date.now();
  if (!force && now - lastTokenReloadMs < 3000) return;
  lastTokenReloadMs = now;
  if (!fs.existsSync(NEWAPI_DB)) return;
  let db = null;
  try {
    db = new DatabaseSync(NEWAPI_DB, { readOnly: true });
    const rows = db
      .prepare("SELECT id, name, key FROM tokens WHERE deleted_at IS NULL")
      .all();
    const next = new Map();
    for (const r of rows) {
      if (!r || !r.key) continue;
      const raw = String(r.key).trim();
      const label = String(r.name || `token-${r.id}`).trim();
      const meta = { id: Number(r.id), name: label };
      next.set(sha256Hex(raw), meta);
      if (!raw.startsWith("sk-")) {
        next.set(sha256Hex("sk-" + raw), meta);
      } else {
        next.set(sha256Hex(raw.slice(3)), meta);
      }
    }
    tokenHashMap = next;
    tokensLoadedCount = rows.length;
  } catch (err) {
    process.stderr.write(`[x99-api-tap] token reload warn: ${err.message}\n`);
  } finally {
    if (db) {
      try {
        db.close();
      } catch {}
    }
  }
}

function extractRawCredential(headers) {
  const auth = headers["authorization"];
  if (typeof auth === "string" && auth.trim()) {
    const trimmed = auth.trim();
    if (/^bearer\s+/i.test(trimmed)) return trimmed.replace(/^bearer\s+/i, "").trim();
    return trimmed;
  }
  const xak = headers["x-api-key"];
  if (typeof xak === "string" && xak.trim()) return xak.trim();
  const xgak = headers["x-goog-api-key"];
  if (typeof xgak === "string" && xgak.trim()) return xgak.trim();
  return "";
}

function resolveTokenName(headers) {
  const cred = extractRawCredential(headers);
  if (!cred) return "anonymous";
  const lookup = (tok) => tokenHashMap.get(sha256Hex(tok));
  let hit = lookup(cred);
  // New API supports optional channel suffix "sk-<48chars>-<channel>"
  if (!hit && cred.startsWith("sk-") && cred.length > 51 && cred[51] === "-") {
    hit = lookup(cred.slice(0, 51));
  }
  if (!hit) {
    reloadTokens(false);
    hit = lookup(cred);
    if (!hit && cred.startsWith("sk-") && cred.length > 51 && cred[51] === "-") {
      hit = lookup(cred.slice(0, 51));
    }
  }
  return hit ? hit.name : "unknown";
}

function parseClientApp(ua) {
  if (!ua || typeof ua !== "string") return "";
  const s = ua.trim();
  if (!s) return "";
  const lower = s.toLowerCase();
  if (lower.includes("opencode")) return "opencode";
  if (lower.includes("claude-code") || lower.includes("claude-cli")) return "claude-code";
  if (lower.includes("cherry")) return "CherryStudio";
  if (lower.includes("cline")) return "Cline";
  if (lower.includes("cursor")) return "Cursor";
  if (lower.includes("continue")) return "Continue";
  if (lower.includes("openai/js") || lower.includes("openai-node")) return "OpenAI-JS";
  if (lower.includes("openai/python")) return "OpenAI-Py";
  if (lower.includes("anthropic/js") || lower.includes("anthropic-sdk")) return "Anthropic-SDK";
  if (lower.includes("ai-sdk") || lower.includes("vercel")) return "AI-SDK";
  if (lower.includes("python-httpx")) return "httpx";
  if (lower.includes("python-urllib")) return "urllib";
  if (lower.includes("curl/")) return "curl";
  if (lower.includes("mozilla/")) return "Browser";
  const first = s.split(/[\s/]+/)[0].replace(/[^a-zA-Z0-9._-]/g, "");
  return first.slice(0, 20);
}

function normalizeIp(remoteAddress) {
  if (!remoteAddress) return "";
  return remoteAddress.startsWith("::ffff:") ? remoteAddress.slice(7) : remoteAddress;
}

// Hold pending inference at the front door so the next slot can honor device priority.
const waiting = [];
let dispatched = 0;

function dispatchNext() {
  while (dispatched < INFERENCE_PARALLEL && waiting.length) {
    const priorityIndex = waiting.findIndex((job) => job.priority);
    const [job] = waiting.splice(priorityIndex < 0 ? 0 : priorityIndex, 1);
    clearTimeout(job.timer);
    dispatched++;
    job.forward(() => {
      dispatched--;
      dispatchNext();
    });
  }
}

function queueStatus() {
  return {
    enabled: PRIORITY_IPS.size > 0,
    parallel: INFERENCE_PARALLEL,
    dispatched,
    waiting: waiting.length,
    priority_waiting: waiting.filter((job) => job.priority).length,
  };
}

// ---- Active in-flight registry ----
const inflight = new Map();
const abortHandlers = new Map();
const recentDone = [];
const RECENT_MAX = 24;
let seqCounter = 0;

function recordDone(entry) {
  const nowSec = Date.now() / 1000;
  recentDone.unshift({
    id: entry.id,
    token_name: entry.token_name,
    client_ip: entry.client_ip,
    client_app: entry.client_app,
    path: entry.path,
    started_at: entry.started_at,
    forwarded_at: entry.forwarded_at,
    ended_at: Number(nowSec.toFixed(3)),
    elapsed_s: Number((nowSec - entry.started_at).toFixed(2)),
    ttft_s: entry.first_data_at ? Number((entry.first_data_at - entry.started_at).toFixed(2)) : null,
    req_bytes: entry.req_bytes,
    streamed_req_bytes: entry.streamed_req_bytes,
    body_done: entry.body_done,
    resp_bytes: entry.resp_bytes,
    status_code: entry.status_code,
    aborted: entry.aborted,
    abort_reason: entry.abort_reason,
  });
  if (recentDone.length > RECENT_MAX) recentDone.length = RECENT_MAX;
}

function isPayloadChunk(buf) {
  if (!buf || buf.length === 0) return false;
  // Ignore pure SSE keepalive comments like ": keep-alive\n\n" or whitespace
  const head = buf.subarray(0, Math.min(buf.length, 64)).toString("utf8").trim();
  if (!head) return false;
  if (head.startsWith(":") && !head.includes("\ndata:") && !head.includes("data:")) {
    return false;
  }
  return true;
}

// ---- Upstream HTTP Agent (keep-alive, no artificial timeouts for long 5+ min streams) ----
const upstreamAgent = new http.Agent({
  keepAlive: true,
  keepAliveMsecs: 30000,
  maxSockets: 256,
  timeout: 0,
});

const proxyServer = http.createServer((req, res) => {
  req.socket?.setNoDelay(true);
  res.socket?.setNoDelay(true);
  if (CLIENT_KEEPALIVE_MS > 0) {
    req.socket?.setKeepAlive(true, CLIENT_KEEPALIVE_MS);
  }

  const clientIp = normalizeIp(req.socket?.remoteAddress || "");
  const requestPath = (req.url || "/").split("?", 1)[0];
  const route = requestPath.replace(/\/+$/, "");
  const tracked = req.method === "POST" && TRACKED_PATHS.has(route);
  const scheduled = PRIORITY_IPS.size > 0 && tracked && route !== "/v1/images/generations";
  const priority = scheduled && PRIORITY_IPS.has(clientIp);
  let entry = null;

  if (tracked) {
    const id = `tap-${++seqCounter}`;
    const nowSec = Date.now() / 1000;
    entry = {
      id,
      token_name: resolveTokenName(req.headers),
      client_ip: clientIp,
      client_app: parseClientApp(req.headers["user-agent"]),
      path: requestPath,
      started_at: Number(nowSec.toFixed(3)),
      forwarded_at: null,
      queue_state: scheduled ? "waiting" : "forwarded",
      priority,
      first_headers_at: null,
      first_data_at: null,
      req_bytes: Number(req.headers["content-length"]) || 0,
      streamed_req_bytes: 0,
      body_done: false,
      resp_bytes: 0,
      status_code: null,
      aborted: false,
      abort_reason: null,
    };
    inflight.set(id, entry);
  }

  let cleaned = false;
  let job = null;
  let release = null;
  let upReq = null;
  let upResRef = null;
  let bodyIdleTimer = null;
  let upstreamHeadersTimer = null;
  let streamIdleTimer = null;

  const clearPhaseTimers = () => {
    if (bodyIdleTimer) { clearTimeout(bodyIdleTimer); bodyIdleTimer = null; }
    if (upstreamHeadersTimer) { clearTimeout(upstreamHeadersTimer); upstreamHeadersTimer = null; }
    if (streamIdleTimer) { clearTimeout(streamIdleTimer); streamIdleTimer = null; }
  };

  const finish = (aborted = false, reason = null) => {
    if (cleaned) return;
    cleaned = true;
    clearPhaseTimers();
    if (job) {
      clearTimeout(job.timer);
      const index = waiting.indexOf(job);
      if (index >= 0) waiting.splice(index, 1);
    }
    if (entry) {
      entry.aborted = aborted;
      if (aborted && reason && !entry.abort_reason) entry.abort_reason = reason;
      inflight.delete(entry.id);
      abortHandlers.delete(entry.id);
      recordDone(entry);
    }
    release?.();
  };

  const failAndClose = (statusCode, code, message, reason) => {
    if (cleaned) return;
    if (entry) {
      entry.status_code = statusCode;
      entry.abort_reason = reason;
    }
    process.stderr.write(
      `[x99-api-tap] abort ${entry ? entry.id : route} (${entry ? entry.token_name : clientIp} ${clientIp}): ${reason} -> HTTP ${statusCode}\n`
    );
    upReq?.destroy();
    upResRef?.destroy();
    if (!res.destroyed && !res.headersSent) {
      const payload = JSON.stringify({ error: { message, type: "proxy_timeout", code } });
      try {
        res.writeHead(statusCode, {
          "Content-Type": "application/json; charset=utf-8",
          "Content-Length": Buffer.byteLength(payload),
          "Connection": "close",
        });
        res.end(payload, () => {
          if (!req.socket?.destroyed) req.socket?.destroy();
        });
      } catch {
        if (!res.destroyed) res.destroy();
        if (!req.socket?.destroyed) req.socket?.destroy();
      }
    } else {
      if (!res.destroyed) res.destroy();
      if (!req.socket?.destroyed) req.socket?.destroy();
    }
    finish(true, reason);
  };

  const abort = (reason = "client_aborted", destroyClient = false) => {
    if (cleaned) return;
    if (entry && reason && !entry.abort_reason) entry.abort_reason = reason;
    upReq?.destroy();
    upResRef?.destroy();
    if (destroyClient) {
      if (!res.destroyed) res.destroy();
      if (!req.socket?.destroyed) req.socket?.destroy();
    }
    finish(true, reason);
  };

  if (entry) {
    abortHandlers.set(entry.id, (reason = "admin_abort") => {
      failAndClose(499, reason, `Request terminated by gateway (${reason}).`, reason);
    });
  }

  req.on("aborted", () => abort("client_aborted"));
  req.on("error", () => abort("client_error"));
  res.on("finish", () => finish(false));
  res.on("close", () => res.writableEnded ? finish(false) : abort("client_closed"));

  const rejectQueue = (code, message) => {
    if (res.destroyed) return;
    if (entry) entry.status_code = 429;
    res.writeHead(429, { "Content-Type": "application/json; charset=utf-8", "Retry-After": "2", "Connection": "close" });
    res.end(JSON.stringify({ error: { message, type: "rate_limit_error", code } }));
  };

  const forward = (onRelease = null) => {
    release = onRelease;
    if (entry) {
      entry.queue_state = "forwarded";
      entry.forwarded_at = Date.now() / 1000;
    }

    const armBodyIdle = () => {
      if (BODY_IDLE_MS <= 0 || cleaned || (entry && entry.body_done) || req.readableEnded) return;
      if (bodyIdleTimer) clearTimeout(bodyIdleTimer);
      bodyIdleTimer = setTimeout(() => {
        failAndClose(
          408,
          "body_idle_timeout",
          `Request body stalled with no bytes received for ${Math.round(BODY_IDLE_MS / 1000)}s.`,
          "body_idle_timeout"
        );
      }, BODY_IDLE_MS);
    };

    const armUpstreamHeaders = () => {
      if (UPSTREAM_HEADERS_MS <= 0 || cleaned || upResRef) return;
      if (upstreamHeadersTimer) clearTimeout(upstreamHeadersTimer);
      upstreamHeadersTimer = setTimeout(() => {
        failAndClose(
          504,
          "upstream_headers_timeout",
          `Upstream produced no response headers within ${Math.round(UPSTREAM_HEADERS_MS / 1000)}s.`,
          "upstream_headers_timeout"
        );
      }, UPSTREAM_HEADERS_MS);
    };

    const armStreamIdle = () => {
      if (STREAM_IDLE_MS <= 0 || cleaned) return;
      if (streamIdleTimer) clearTimeout(streamIdleTimer);
      streamIdleTimer = setTimeout(() => {
        process.stderr.write(
          `[x99-api-tap] abort ${entry ? entry.id : route} (${entry ? entry.token_name : clientIp}): stream_idle_timeout after ${Math.round(STREAM_IDLE_MS / 1000)}s\n`
        );
        abort("stream_idle_timeout", true);
      }, STREAM_IDLE_MS);
    };

    const fwdHeaders = { ...req.headers };
    delete fwdHeaders["connection"];
    delete fwdHeaders["keep-alive"];
    delete fwdHeaders["proxy-connection"];
    delete fwdHeaders["expect"];
    const prevXff = fwdHeaders["x-forwarded-for"];
    fwdHeaders["x-forwarded-for"] = prevXff ? `${prevXff}, ${clientIp}` : clientIp;
    if (!fwdHeaders["x-real-ip"]) fwdHeaders["x-real-ip"] = clientIp;

    upReq = http.request(
      {
        host: UPSTREAM_HOST,
        port: UPSTREAM_PORT,
        method: req.method,
        path: req.url,
        headers: fwdHeaders,
        agent: upstreamAgent,
      },
      (upRes) => {
        upResRef = upRes;
        if (upstreamHeadersTimer) { clearTimeout(upstreamHeadersTimer); upstreamHeadersTimer = null; }
        if (entry) {
          entry.status_code = upRes.statusCode || 0;
          entry.first_headers_at = Number((Date.now() / 1000).toFixed(3));
        }
        res.writeHead(upRes.statusCode || 502, upRes.headers);
        if (typeof res.flushHeaders === "function") res.flushHeaders();

        armStreamIdle();
        upRes.on("data", (chunk) => {
          armStreamIdle();
          if (entry) {
            entry.resp_bytes += chunk.length;
            if (!entry.first_data_at && isPayloadChunk(chunk)) {
              entry.first_data_at = Number((Date.now() / 1000).toFixed(3));
            }
          }
        });

        upRes.pipe(res);
        upRes.on("error", () => {
          abort("upstream_stream_error", true);
        });
      }
    );

    upReq.setTimeout(0);
    upReq.setNoDelay(true);

    req.on("data", (chunk) => {
      armBodyIdle();
      if (entry) {
        entry.streamed_req_bytes += chunk.length;
        if (entry.streamed_req_bytes > entry.req_bytes) {
          entry.req_bytes = entry.streamed_req_bytes;
        }
      }
    });

    req.on("end", () => {
      if (entry) entry.body_done = true;
      if (bodyIdleTimer) { clearTimeout(bodyIdleTimer); bodyIdleTimer = null; }
      armUpstreamHeaders();
    });

    upReq.on("error", (err) => {
      if (cleaned) return;
      finish(true, "upstream_error");
      if (res.destroyed) return;
      if (res.headersSent) {
        res.destroy();
        return;
      }
      const payload = JSON.stringify({
        error: {
          message: `upstream new-api error: ${err.code || err.message}`,
          type: "bad_gateway",
        },
      });
      res.writeHead(502, {
        "Content-Type": "application/json; charset=utf-8",
        "Content-Length": Buffer.byteLength(payload),
      });
      res.end(payload);
    });

    if (req.readableEnded) {
      if (entry) entry.body_done = true;
      armUpstreamHeaders();
    } else {
      armBodyIdle();
    }
    req.pipe(upReq);
  };

  if (!scheduled) {
    forward();
    return;
  }
  // One extra waiting place lets the preferred device join a full ordinary queue.
  if (waiting.length >= MAX_WAITING + Number(priority)) {
    rejectQueue("queue_full", "The inference queue is full. Retry shortly.");
    return;
  }
  job = { priority, forward, timer: null };
  job.timer = setTimeout(() => {
    rejectQueue("queue_timeout", "The inference queue wait expired. Retry shortly.");
    finish(true, "queue_timeout");
  }, WAIT_TIMEOUT_MS);
  waiting.push(job);
  dispatchNext();
});

// Disable Node v22 default 5-minute requestTimeout so long 5-15 min generations never get cut!
proxyServer.requestTimeout = 0;
proxyServer.headersTimeout = 0;
proxyServer.keepAliveTimeout = 65000;
proxyServer.setTimeout(0);

// Pass through WebSocket upgrades cleanly (New API admin UI compatibility)
proxyServer.on("upgrade", (req, socket, head) => {
  if (CLIENT_KEEPALIVE_MS > 0) socket.setKeepAlive(true, CLIENT_KEEPALIVE_MS);
  const upSock = net.connect(UPSTREAM_PORT, UPSTREAM_HOST, () => {
    let raw = `${req.method} ${req.url} HTTP/${req.httpVersion}\r\n`;
    for (let i = 0; i < req.rawHeaders.length; i += 2) {
      raw += `${req.rawHeaders[i]}: ${req.rawHeaders[i + 1]}\r\n`;
    }
    raw += "\r\n";
    upSock.write(raw);
    if (head && head.length) upSock.write(head);
    upSock.pipe(socket);
    socket.pipe(upSock);
  });
  upSock.on("error", () => socket.destroy());
  socket.on("error", () => upSock.destroy());
});

// ---- Loopback-only telemetry & admin abort server for x99-monitor ----
const adminServer = http.createServer((req, res) => {
  const path = (req.url || "/").split("?", 1)[0];
  if (path === "/health") {
    const body = JSON.stringify({
      status: "ok",
      tokens_loaded: tokensLoadedCount,
      active: inflight.size,
      inference_queue: queueStatus(),
      timeouts: {
        client_keepalive_ms: CLIENT_KEEPALIVE_MS,
        body_idle_s: BODY_IDLE_MS / 1000,
        upstream_headers_s: UPSTREAM_HEADERS_MS / 1000,
        stream_idle_s: STREAM_IDLE_MS / 1000,
      },
    });
    res.writeHead(200, { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" });
    res.end(body);
    return;
  }
  if (path === "/inflight") {
    const nowSec = Date.now() / 1000;
    const list = [];
    for (const e of inflight.values()) {
      list.push({
        id: e.id,
        token_name: e.token_name,
        client_ip: e.client_ip,
        client_app: e.client_app,
        path: e.path,
        started_at: e.started_at,
        forwarded_at: e.forwarded_at,
        queue_state: e.queue_state,
        priority: e.priority,
        elapsed_s: Number(Math.max(0, nowSec - e.started_at).toFixed(1)),
        ttft_s: e.first_data_at ? Number(Math.max(0, e.first_data_at - e.started_at).toFixed(2)) : null,
        first_data_at: e.first_data_at,
        req_bytes: e.req_bytes,
        streamed_req_bytes: e.streamed_req_bytes,
        body_done: e.body_done,
        resp_bytes: e.resp_bytes,
        status_code: e.status_code,
      });
    }
    list.sort((a, b) => a.started_at - b.started_at);
    const body = JSON.stringify({
      status: "ok",
      ts: Number(nowSec.toFixed(3)),
      tokens_loaded: tokensLoadedCount,
      active_count: list.length,
      inflight: list,
      recent_done: recentDone.slice(0, 12),
    });
    res.writeHead(200, { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" });
    res.end(body);
    return;
  }
  if (req.method === "POST" && path.startsWith("/abort/")) {
    const id = decodeURIComponent(path.slice("/abort/".length)).trim();
    const fn = abortHandlers.get(id);
    if (!fn) {
      res.writeHead(404, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({ ok: false, error: "not_found", id }));
      return;
    }
    fn("admin_abort");
    res.writeHead(200, { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" });
    res.end(JSON.stringify({ ok: true, aborted: id }));
    return;
  }
  res.writeHead(404, { "Content-Type": "application/json; charset=utf-8" });
  res.end('{"error":"not_found"}');
});

reloadTokens(true);
const refreshTimer = setInterval(() => reloadTokens(true), 15000);
refreshTimer.unref();

adminServer.listen(ADMIN_PORT, ADMIN_BIND, () => {
  process.stderr.write(`[x99-api-tap] telemetry listening strictly on http://${ADMIN_BIND}:${ADMIN_PORT}\n`);
});

proxyServer.listen(TAP_PORT, TAP_BIND, () => {
  process.stderr.write(
    `[x99-api-tap] proxy listening on http://${TAP_BIND}:${TAP_PORT} -> http://${UPSTREAM_HOST}:${UPSTREAM_PORT} ` +
    `(tokens=${tokensLoadedCount}, keepalive=${CLIENT_KEEPALIVE_MS}ms, body_idle=${BODY_IDLE_MS / 1000}s, ` +
    `up_hdr=${UPSTREAM_HEADERS_MS / 1000}s, stream_idle=${STREAM_IDLE_MS / 1000}s)\n`
  );
});

function shutdown() {
  clearInterval(refreshTimer);
  proxyServer.close();
  adminServer.close();
  setTimeout(() => process.exit(0), 1500).unref();
}
process.on("SIGTERM", shutdown);
process.on("SIGINT", shutdown);
