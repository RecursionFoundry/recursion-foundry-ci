// Linear webhook -> GitHub `repository_dispatch` bridge (REC-67).
//
// The dispatch is only a hint: W1 re-validates the identifier and re-reads the
// issue from Linear. Nothing but the issue identifier leaves this Worker.

const MAX_BODY_BYTES = 1024 * 1024;
const MAX_SKEW_MS = 60_000;
// Lets Linear's 1-minute retry through, but not the ones after 1 and 6 hours.
const MAX_AGE_MS = 5 * 60_000;
// Linear gives up on a delivery after 5 seconds, so both GitHub calls share 4.
const GITHUB_DEADLINE_MS = 4_000;
// Longer than the GitHub deadline, shorter than Linear's first retry (1 minute).
const CLAIM_LEASE_MS = 30_000;
// Longer than Linear's last retry (6 hours).
const RETENTION_MS = 24 * 60 * 60 * 1000;

const ISSUE_ID = /^[A-Z][A-Z0-9_-]*-[1-9][0-9]*$/;
const DELIVERY_ID = /^[A-Za-z0-9-]{1,64}$/;
const TIMESTAMP = /^[0-9T:.Z+-]{1,40}$/;

const CONFIG = {
  LINEAR_WEBHOOK_SECRET: /^\S{16,}$/,
  TEAM_KEY: /^[A-Z][A-Z0-9_-]*$/,
  READY_LABEL: /\S/,
  BLOCKING_LABELS: /^/, // comma-separated; may be empty, but must be set
  ALLOWED_STATE_TYPES: /\S/, // comma-separated
  GITHUB_REPOSITORY: /^[A-Za-z0-9-]+\/[A-Za-z0-9._-]+$/,
  GITHUB_APP_CLIENT_ID: /^[A-Za-z0-9.]+$/,
  GITHUB_APP_INSTALLATION_ID: /^[1-9][0-9]*$/,
  // PKCS#8 only: Web Crypto cannot import the PKCS#1 file GitHub hands out.
  GITHUB_APP_PRIVATE_KEY: /^-----BEGIN PRIVATE KEY-----\s/,
};

const encoder = new TextEncoder();

export default {
  async fetch(request, env, ctx) {
    const work = handle(request, env).catch((error) =>
      reply(500, "error", { error: error?.name }),
    );
    // Linear hangs up after 5 seconds. Without this, Cloudflare may then stop
    // the Worker between a dispatch and the record of it.
    ctx.waitUntil(work);
    return work;
  },
};

/** Answer with a fixed word. Log only that word and values we validated. */
function reply(status, outcome, details = {}) {
  console.log(JSON.stringify({ status, outcome, ...details }));
  return new Response(`${outcome}\n`, { status });
}

async function handle(request, env) {
  const invalid = Object.keys(CONFIG).filter(
    (name) => typeof env[name] !== "string" || !CONFIG[name].test(env[name].trim()),
  );
  if (!env.DELIVERIES) invalid.push("DELIVERIES");
  if (invalid.length) return reply(500, "misconfigured", { invalid });

  if (request.method !== "POST") return reply(405, "method_not_allowed");

  const body = await readBody(request);
  if (!body) return reply(413, "too_large");

  // Nothing in the request is trusted, or even parsed, before this line passes.
  const signature = request.headers.get("linear-signature");
  if (!(await isSigned(env.LINEAR_WEBHOOK_SECRET.trim(), signature, body))) {
    return reply(401, "bad_signature");
  }

  let event;
  try {
    event = JSON.parse(new TextDecoder().decode(body));
  } catch {
    return reply(400, "bad_json");
  }

  // The body field is signed; the Linear-Timestamp header is not.
  const sentAt = event?.webhookTimestamp;
  if (!Number.isFinite(sentAt) || Math.abs(Date.now() - sentAt) > MAX_SKEW_MS) {
    return reply(401, "stale");
  }

  const issueId = readyIssueId(event, env);
  if (!issueId) return reply(200, "ignored");

  const deliveryId = request.headers.get("linear-delivery") ?? "";
  const updatedAt = event.data.updatedAt;
  // When the change happened. `webhookTimestamp` is when the webhook was sent.
  const changedAt = event.createdAt;
  if (
    !DELIVERY_ID.test(deliveryId) ||
    !isTimestamp(updatedAt) ||
    !isTimestamp(changedAt) ||
    !Number.isFinite(Date.parse(changedAt))
  ) {
    return reply(400, "bad_delivery");
  }

  // The payload is a snapshot. The poller may have started W1 since then, and
  // a dispatch now would cancel that run.
  if (Date.now() - Date.parse(changedAt) > MAX_AGE_MS) return reply(200, "too_old", { issueId });

  // Seeing either key again is a duplicate. The delivery ID header is not
  // signed, so a replay could change it; the second key is all signed data.
  const keys = [`delivery:${deliveryId}`, `change:${event.action}:${updatedAt}`];
  const guard = env.DELIVERIES.get(env.DELIVERIES.idFromName(issueId));

  const claim = await callGuard(guard, "claim", keys);
  if (claim === "done") return reply(200, "duplicate", { issueId });
  // Another request is dispatching this change and may still fail. A non-200
  // makes Linear retry, so the event is not lost if it does.
  if (claim !== "claimed") return reply(409, "in_progress", { issueId });

  try {
    await dispatch(env, issueId);
  } catch (error) {
    // Forget the claim so that Linear's first retry can dispatch. If this fails
    // too, the lease runs out before that retry.
    await callGuard(guard, "release", keys).catch(() => {});
    return reply(502, "dispatch_failed", {
      issueId,
      step: error?.step,
      githubStatus: error?.status,
      error: error?.name,
    });
  }

  // W1 has started: answer 200 even if this write fails, or Linear would retry
  // and the second dispatch would cancel the first run.
  await callGuard(guard, "done", keys).catch(() => {});
  return reply(200, "dispatched", { issueId });
}

/** The raw body, or null when it is larger than MAX_BODY_BYTES. */
async function readBody(request) {
  const chunks = [];
  let size = 0;
  for await (const chunk of request.body ?? []) {
    size += chunk.byteLength;
    if (size > MAX_BODY_BYTES) return null;
    chunks.push(chunk);
  }
  return new Uint8Array(await new Blob(chunks).arrayBuffer());
}

/** `Linear-Signature` is the hex HMAC-SHA256 of the raw body. */
async function isSigned(secret, signature, body) {
  if (!/^[0-9a-f]{64}$/i.test(signature ?? "")) return false;
  const bytes = Uint8Array.from(signature.match(/../g), (hex) => parseInt(hex, 16));
  const algorithm = { name: "HMAC", hash: "SHA-256" };
  const key = await crypto.subtle.importKey("raw", encoder.encode(secret), algorithm, false, [
    "verify",
  ]);
  return crypto.subtle.verify("HMAC", key, bytes, body); // constant time
}

/** The issue identifier if this event just made an issue ready, else null. */
function readyIssueId(event, env) {
  if (event.type !== "Issue") return null;
  if (event.action !== "create" && event.action !== "update") return null;

  const issue = event.data;
  const issueId = issue?.identifier;
  const teamKey = env.TEAM_KEY.trim();
  if (typeof issueId !== "string" || !ISSUE_ID.test(issueId)) return null;
  if (issueId.slice(0, issueId.lastIndexOf("-")) !== teamKey) return null;
  if (issue.team && issue.team.key !== teamKey) return null;

  // A started issue may have a worker running, and a new dispatch cancels it.
  if (issue.state && !list(env.ALLOWED_STATE_TYPES).includes(issue.state.type)) return null;

  if (!Array.isArray(issue.labels)) return null;
  const blocking = list(env.BLOCKING_LABELS);
  if (issue.labels.some((label) => blocking.includes(label?.name))) return null;

  const readyLabel = env.READY_LABEL.trim();
  const readyIds = issue.labels.filter((l) => l?.name === readyLabel).map((l) => l.id);
  if (!readyIds.length) return null;

  if (event.action === "update") {
    // `updatedFrom` has the previous value of each changed property. Without
    // `labelIds` the labels did not change: this is an edit of a ready issue.
    const before = event.updatedFrom?.labelIds;
    if (!Array.isArray(before) || readyIds.some((id) => before.includes(id))) return null;
  }
  return issueId;
}

function isTimestamp(value) {
  return typeof value === "string" && TIMESTAMP.test(value);
}

function list(value) {
  return value.split(",").map((item) => item.trim()).filter(Boolean);
}

/** Start W1. Throws unless GitHub accepted the event. */
async function dispatch(env, issueId) {
  const signal = AbortSignal.timeout(GITHUB_DEADLINE_MS);
  const repository = env.GITHUB_REPOSITORY.trim();
  const installation = env.GITHUB_APP_INSTALLATION_ID.trim();

  const minted = await github("token", `/app/installations/${installation}/access_tokens`, {
    signal,
    expect: 201,
    token: await appJwt(env),
    body: { repositories: [repository.split("/")[1]], permissions: { contents: "write" } },
  });
  // The token lives in this variable only. It is never stored or logged.
  const { token } = await minted.json();

  await github("dispatch", `/repos/${repository}/dispatches`, {
    signal,
    expect: 204,
    token,
    body: { event_type: "linear-issue-ready", client_payload: { issue_id: issueId } },
  });
}

async function github(step, path, { signal, expect, token, body }) {
  const response = await fetch(`https://api.github.com${path}`, {
    method: "POST",
    redirect: "manual", // never carry the token to another URL
    signal,
    headers: {
      accept: "application/vnd.github+json",
      authorization: `Bearer ${token}`,
      "content-type": "application/json",
      "user-agent": "rf-linear-webhook-bridge",
      "x-github-api-version": "2026-03-10",
    },
    body: JSON.stringify(body),
  });
  if (response.status !== expect) {
    throw Object.assign(new Error("unexpected GitHub status"), { step, status: response.status });
  }
  return response;
}

/** A GitHub App JWT (RS256), valid for 5 minutes and backdated for clock drift. */
async function appJwt(env) {
  const now = Math.floor(Date.now() / 1000);
  const claims = { iat: now - 60, exp: now + 300, iss: env.GITHUB_APP_CLIENT_ID.trim() };
  const unsigned = [{ alg: "RS256", typ: "JWT" }, claims]
    .map((part) => base64url(encoder.encode(JSON.stringify(part))))
    .join(".");

  const der = atob(env.GITHUB_APP_PRIVATE_KEY.replace(/-----[A-Z ]+-----|\s/g, ""));
  const algorithm = { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" };
  const key = await crypto.subtle.importKey(
    "pkcs8",
    Uint8Array.from(der, (char) => char.charCodeAt(0)),
    algorithm,
    false,
    ["sign"],
  );
  const signature = await crypto.subtle.sign(algorithm.name, key, encoder.encode(unsigned));
  return `${unsigned}.${base64url(new Uint8Array(signature))}`;
}

function base64url(bytes) {
  return btoa(String.fromCharCode(...bytes))
    .replaceAll("+", "-")
    .replaceAll("/", "_")
    .replaceAll("=", "");
}

async function callGuard(guard, action, keys) {
  const response = await guard.fetch(`https://guard/${action}`, {
    method: "POST",
    body: JSON.stringify(keys),
  });
  if (!response.ok) throw new Error("delivery guard failed");
  return response.text();
}

/**
 * Remembers which changes of one issue were dispatched. One object per issue.
 * Each key holds "done", or the time at which an unfinished claim runs out.
 */
export class DeliveryGuard {
  constructor(ctx) {
    this.storage = ctx.storage;
  }

  async fetch(request) {
    const action = new URL(request.url).pathname.slice(1);
    const keys = await request.json();
    const { kv } = this.storage;

    // No `await` between reading and writing, so two claims cannot both win.
    if (action === "claim") {
      const now = Date.now();
      const held = keys.map((key) => kv.get(key));
      if (held.includes("done")) return new Response("done");
      if (held.some((expiry) => expiry > now)) return new Response("in_progress");
      for (const key of keys) kv.put(key, now + CLAIM_LEASE_MS);
      await this.storage.setAlarm(now + RETENTION_MS);
      return new Response("claimed");
    }
    for (const key of keys) {
      if (action === "done") kv.put(key, "done");
      else kv.delete(key);
    }
    return new Response("ok");
  }

  async alarm() {
    await this.storage.deleteAll();
  }
}
