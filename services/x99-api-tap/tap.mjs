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
 * - Supports optional Maintenance / Debug isolation mode (loopback-only /maintenance):
 *   blocks all non-whitelisted client IPs at :3000 with HTTP 503 + Retry-After so
 *   maintenance & benchmarks run cleanly without external traffic interference.
 * - Exposes strictly loopback-only http://127.0.0.1:3009/{health,inflight,maintenance}
 *   for x99-monitor exact user attribution and read-only status display.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";
import { fileURLToPath } from "node:url";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const TAP_BIND = process.env.TAP_BIND || "0.0.0.0";
const TAP_PORT = Number(process.env.TAP_PORT || 3000);
const UPSTREAM_HOST = process.env.UPSTREAM_HOST || "127.0.0.1";
const UPSTREAM_PORT = Number(process.env.UPSTREAM_PORT || 3001);
const ADMIN_BIND = process.env.ADMIN_BIND || "127.0.0.1";
const ADMIN_PORT = Number(process.env.ADMIN_PORT || 3009);
const NEWAPI_DB = process.env.NEWAPI_DB || `${process.env.HOME || "/var/lib"}/services/new-api/data/one-api.db`;
const PRIORITY_IPS = new Set((process.env.TAP_PRIORITY_IPS || "").split(",").map((ip) => ip.trim()).filter(Boolean));
const MODEL_ONLY_IPS = new Set((process.env.TAP_MODEL_ONLY_IPS || "").split(",").map((ip) => ip.trim()).filter(Boolean));
const MAINTENANCE_FILE = process.env.TAP_MAINTENANCE_FILE || path.join(SCRIPT_DIR, "maintenance.json");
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
const MODEL_POST_PATHS = new Set([...TRACKED_PATHS, "/v1/responses/compact"]);
const MODEL_WS_PATHS = new Set(["/v1/responses", "/v1/realtime"]);

function allowsModelHttp(method, route) {
  const modelListing = /^\/v1\/models(?:\/[A-Za-z0-9][A-Za-z0-9._:-]*)?$/.test(route);
  if (method === "OPTIONS") return modelListing || MODEL_POST_PATHS.has(route);
  if (method === "GET" || method === "HEAD") return modelListing;
  return method === "POST" && MODEL_POST_PATHS.has(route);
}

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

// ---- Maintenance / Debug IP Isolation Mode (loopback-controlled) ----
const LOOPBACK_IPS = ["127.0.0.1", "::1"];

function sanitizeReason(raw) {
  if (raw == null) return "";
  return String(raw).replace(/[\r\n\t]+/g, " ").trim().slice(0, 160);
}

function normalizeAllowIps(input, fallback = []) {
  const list = Array.isArray(input)
    ? input
    : typeof input === "string"
      ? input.split(",")
      : fallback;
  const set = new Set(LOOPBACK_IPS);
  for (const raw of list) {
    const ip = normalizeIp(String(raw || "").trim());
    if (ip) set.add(ip);
  }
  return Array.from(set).sort();
}

const DEFAULT_MAINT_ALLOW_IPS = normalizeAllowIps(
  (process.env.TAP_MAINTENANCE_ALLOW_IPS || "").trim()
    ? process.env.TAP_MAINTENANCE_ALLOW_IPS
    : (process.env.TAP_PRIORITY_IPS || "")
);

const maintenance = {
  enabled: false,
  mode: "off", // "off" | "maintenance" | "debug"
  reason: "",
  since: null,
  allow_ips: [...DEFAULT_MAINT_ALLOW_IPS],
  allow_set: new Set(DEFAULT_MAINT_ALLOW_IPS),
  blocked_count: 0,
  last_blocked_at: null,
  last_blocked_ip: null,
  last_blocked_path: null,
};

function applyMaintenanceState(patch, persist = true) {
  const prevEnabled = maintenance.enabled;
  const hasEnabled = typeof patch.enabled === "boolean";
  const rawMode = typeof patch.mode === "string" ? patch.mode.trim().toLowerCase() : "";
  let nextEnabled = prevEnabled;
  if (hasEnabled) {
    nextEnabled = patch.enabled;
  } else if (rawMode === "off" || rawMode === "normal" || rawMode === "none") {
    nextEnabled = false;
  } else if (rawMode === "maintenance" || rawMode === "debug") {
    nextEnabled = true;
  }

  let nextMode = "off";
  if (nextEnabled) {
    if (rawMode === "debug" || rawMode === "maintenance") {
      nextMode = rawMode;
    } else if (maintenance.mode === "debug" || maintenance.mode === "maintenance") {
      nextMode = maintenance.mode;
    } else {
      nextMode = "maintenance";
    }
  }

  let nextAllow = maintenance.allow_ips;
  if (patch.allow_ips !== undefined) {
    nextAllow = normalizeAllowIps(patch.allow_ips, DEFAULT_MAINT_ALLOW_IPS);
  } else if (patch.add_allow_ips !== undefined) {
    const extras = Array.isArray(patch.add_allow_ips)
      ? patch.add_allow_ips
      : String(patch.add_allow_ips || "").split(",");
    nextAllow = normalizeAllowIps([...maintenance.allow_ips, ...extras]);
  }

  maintenance.enabled = nextEnabled;
  maintenance.mode = nextMode;
  maintenance.allow_ips = nextAllow;
  maintenance.allow_set = new Set(nextAllow);

  if (nextEnabled) {
    if (patch.reason !== undefined) {
      maintenance.reason = sanitizeReason(patch.reason);
    } else if (!prevEnabled && !maintenance.reason) {
      maintenance.reason = nextMode === "debug" ? "Debug 调试维护中，暂不对外服务" : "系统维护中，暂不对外服务";
    }
    if (!prevEnabled || !maintenance.since) {
      maintenance.since = Number((Date.now() / 1000).toFixed(3));
      maintenance.blocked_count = 0;
      maintenance.last_blocked_at = null;
      maintenance.last_blocked_ip = null;
      maintenance.last_blocked_path = null;
    }
  } else {
    maintenance.reason = "";
    maintenance.since = null;
    maintenance.blocked_count = 0;
    maintenance.last_blocked_at = null;
    maintenance.last_blocked_ip = null;
    maintenance.last_blocked_path = null;
  }

  if (persist) {
    saveMaintenanceState();
  }
}

function saveMaintenanceState() {
  try {
    const tmp = `${MAINTENANCE_FILE}.tmp.${process.pid}`;
    const payload = JSON.stringify({
      enabled: maintenance.enabled,
      mode: maintenance.mode,
      reason: maintenance.reason,
      since: maintenance.since,
      allow_ips: maintenance.allow_ips,
    }, null, 2) + "\n";
    fs.writeFileSync(tmp, payload, { mode: 0o644 });
    fs.renameSync(tmp, MAINTENANCE_FILE);
  } catch (err) {
    process.stderr.write(`[x99-api-tap] maintenance save warn: ${err.message}\n`);
  }
}

function loadMaintenanceState() {
  try {
    if (fs.existsSync(MAINTENANCE_FILE)) {
      const raw = JSON.parse(fs.readFileSync(MAINTENANCE_FILE, "utf8"));
      if (raw && typeof raw === "object") {
        applyMaintenanceState({
          enabled: Boolean(raw.enabled),
          mode: raw.mode,
          reason: raw.reason,
          allow_ips: Array.isArray(raw.allow_ips) ? raw.allow_ips : DEFAULT_MAINT_ALLOW_IPS,
        }, false);
        if (maintenance.enabled && typeof raw.since === "number" && Number.isFinite(raw.since)) {
          maintenance.since = raw.since;
        }
        return;
      }
    }
  } catch (err) {
    process.stderr.write(`[x99-api-tap] maintenance load warn: ${err.message}\n`);
  }
  const envMode = (process.env.TAP_MAINTENANCE_MODE || "").trim().toLowerCase();
  if (envMode === "maintenance" || envMode === "debug") {
    applyMaintenanceState({
      enabled: true,
      mode: envMode,
      reason: process.env.TAP_MAINTENANCE_REASON || "",
      allow_ips: DEFAULT_MAINT_ALLOW_IPS,
    }, false);
  }
}

function isMaintenanceAllowed(clientIp) {
  return maintenance.allow_set.has(clientIp);
}

function maintenancePublicSummary() {
  return {
    enabled: maintenance.enabled,
    mode: maintenance.mode,
    reason: maintenance.reason,
    since: maintenance.since,
    allow_count: maintenance.allow_ips.length,
    blocked_count: maintenance.blocked_count,
    last_blocked_at: maintenance.last_blocked_at,
  };
}

function maintenanceFullStatus() {
  return {
    ...maintenancePublicSummary(),
    allow_ips: maintenance.allow_ips,
    last_blocked_ip: maintenance.last_blocked_ip,
    last_blocked_path: maintenance.last_blocked_path,
    state_file: MAINTENANCE_FILE,
  };
}

function recordMaintenanceBlock(clientIp, route, method) {
  maintenance.blocked_count += 1;
  maintenance.last_blocked_at = Number((Date.now() / 1000).toFixed(3));
  maintenance.last_blocked_ip = clientIp || "unknown";
  maintenance.last_blocked_path = route || "/";
  process.stderr.write(
    `[x99-api-tap] maintenance(${maintenance.mode}) block ${clientIp || "unknown"} ${method || "?"} ${route || "/"} (count=${maintenance.blocked_count})\n`
  );
}

function abortNonAllowedInflight() {
  const aborted = [];
  for (const [id, entry] of Array.from(inflight.entries())) {
    if (!isMaintenanceAllowed(entry.client_ip)) {
      const fn = abortHandlers.get(id);
      if (fn) {
        fn("maintenance_mode");
        aborted.push(id);
      }
    }
  }
  return aborted;
}

loadMaintenanceState();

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

  if (maintenance.enabled && !isMaintenanceAllowed(clientIp)) {
    recordMaintenanceBlock(clientIp, route || "/", req.method);
    const label = maintenance.mode === "debug" ? "Debug mode" : "Maintenance mode";
    const payload = JSON.stringify({
      error: {
        message: `${label} active${maintenance.reason ? `: ${maintenance.reason}` : ""}. External access is temporarily blocked.`,
        type: "service_unavailable",
        code: "maintenance_mode",
        mode: maintenance.mode,
        reason: maintenance.reason,
      },
    });
    res.writeHead(503, {
      "Content-Type": "application/json; charset=utf-8",
      "Content-Length": Buffer.byteLength(payload),
      "Retry-After": "60",
      "Cache-Control": "no-store",
      "Connection": "close",
      "X-X99-Maintenance": maintenance.mode,
    });
    res.end(req.method === "HEAD" ? undefined : payload);
    return;
  }

  const modelOnly = MODEL_ONLY_IPS.has(clientIp);
  if (modelOnly && !allowsModelHttp(req.method, route)) {
    res.writeHead(403, { "Content-Type": "application/json; charset=utf-8", "Connection": "close" });
    res.end(JSON.stringify({ error: { message: "This device can only use the model API.", code: "model_api_only" } }));
    return;
  }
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
    const prevXff = modelOnly ? "" : fwdHeaders["x-forwarded-for"];
    fwdHeaders["x-forwarded-for"] = prevXff ? `${prevXff}, ${clientIp}` : clientIp;
    if (modelOnly || !fwdHeaders["x-real-ip"]) fwdHeaders["x-real-ip"] = clientIp;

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
  const clientIp = normalizeIp(socket.remoteAddress || "");
  const route = (req.url || "/").split("?", 1)[0].replace(/\/+$/, "");
  if (maintenance.enabled && !isMaintenanceAllowed(clientIp)) {
    recordMaintenanceBlock(clientIp, route || "/", "WS");
    socket.end(
      `HTTP/1.1 503 Service Unavailable\r\nRetry-After: 60\r\nX-X99-Maintenance: ${maintenance.mode}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n`
    );
    return;
  }
  const modelOnly = MODEL_ONLY_IPS.has(clientIp);
  if (modelOnly && (req.method !== "GET" || !MODEL_WS_PATHS.has(route))) {
    socket.end("HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n");
    return;
  }
  if (CLIENT_KEEPALIVE_MS > 0) socket.setKeepAlive(true, CLIENT_KEEPALIVE_MS);
  const upSock = net.connect(UPSTREAM_PORT, UPSTREAM_HOST, () => {
    let raw = `${req.method} ${req.url} HTTP/${req.httpVersion}\r\n`;
    for (let i = 0; i < req.rawHeaders.length; i += 2) {
      const name = req.rawHeaders[i];
      if (modelOnly && ["x-forwarded-for", "x-real-ip"].includes(name.toLowerCase())) continue;
      raw += `${name}: ${req.rawHeaders[i + 1]}\r\n`;
    }
    if (modelOnly) {
      raw += `X-Forwarded-For: ${clientIp}\r\nX-Real-IP: ${clientIp}\r\n`;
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

function readJsonBody(req, maxBytes = 16384) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    req.on("data", (chunk) => {
      total += chunk.length;
      if (total > maxBytes) {
        reject(new Error("body_too_large"));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on("end", () => {
      const text = Buffer.concat(chunks).toString("utf8").trim();
      if (!text) return resolve({});
      try {
        const parsed = JSON.parse(text);
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
          return reject(new Error("invalid_json_object"));
        }
        resolve(parsed);
      } catch {
        reject(new Error("invalid_json"));
      }
    });
    req.on("error", reject);
  });
}

// ---- Loopback-only telemetry & admin control server for x99-monitor & local CLI ----
const adminServer = http.createServer((req, res) => {
  const reqPath = (req.url || "/").split("?", 1)[0];
  if (reqPath === "/health") {
    const body = JSON.stringify({
      status: "ok",
      tokens_loaded: tokensLoadedCount,
      active: inflight.size,
      model_only_clients: MODEL_ONLY_IPS.size,
      inference_queue: queueStatus(),
      maintenance: maintenancePublicSummary(),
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
  if (reqPath === "/inflight") {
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
      model_only_clients: MODEL_ONLY_IPS.size,
      inference_queue: queueStatus(),
      maintenance: maintenancePublicSummary(),
      timeouts: {
        client_keepalive_ms: CLIENT_KEEPALIVE_MS,
        body_idle_s: BODY_IDLE_MS / 1000,
        upstream_headers_s: UPSTREAM_HEADERS_MS / 1000,
        stream_idle_s: STREAM_IDLE_MS / 1000,
      },
      inflight: list,
      recent_done: recentDone.slice(0, 12),
    });
    res.writeHead(200, { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" });
    res.end(body);
    return;
  }
  if (reqPath === "/maintenance") {
    if (req.method === "GET") {
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" });
      res.end(JSON.stringify({ ok: true, ...maintenanceFullStatus() }));
      return;
    }
    if (req.method === "POST") {
      readJsonBody(req)
        .then((body) => {
          applyMaintenanceState(body, true);
          let aborted = [];
          if (maintenance.enabled && body.abort_others === true) {
            aborted = abortNonAllowedInflight();
          }
          process.stderr.write(
            `[x99-api-tap] maintenance updated: enabled=${maintenance.enabled} mode=${maintenance.mode} ` +
            `allow=${maintenance.allow_ips.join(",")} aborted_others=${aborted.length} reason=${JSON.stringify(maintenance.reason)}\n`
          );
          res.writeHead(200, { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" });
          res.end(JSON.stringify({ ok: true, aborted_others: aborted, ...maintenanceFullStatus() }));
        })
        .catch((err) => {
          res.writeHead(400, { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" });
          res.end(JSON.stringify({ ok: false, error: err.message || "bad_request" }));
        });
      return;
    }
    res.writeHead(405, { "Content-Type": "application/json; charset=utf-8" });
    res.end('{"ok":false,"error":"method_not_allowed"}');
    return;
  }
  if (req.method === "POST" && reqPath.startsWith("/abort/")) {
    const id = decodeURIComponent(reqPath.slice("/abort/".length)).trim();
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
    `(tokens=${tokensLoadedCount}, maint=${maintenance.enabled ? maintenance.mode : "off"}, ` +
    `keepalive=${CLIENT_KEEPALIVE_MS}ms, body_idle=${BODY_IDLE_MS / 1000}s, ` +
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
