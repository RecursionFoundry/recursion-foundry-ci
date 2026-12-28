// Offline tests: GitHub and the Durable Object storage are fakes.
// Run with `node --test` from deploy/linear-webhook-bridge/.

import assert from "node:assert/strict";
import { createHmac, createVerify, generateKeyPairSync, webcrypto } from "node:crypto";
import { beforeEach, test } from "node:test";

globalThis.crypto ??= webcrypto; // Node 18

const { default: worker, DeliveryGuard } = await import("../src/index.mjs");

const SECRET = "test-signing-secret-0123456789";
const READY = { id: "label-ready", name: "Ready for work", color: "#fff" };
const OTHER = { id: "label-other", name: "bug", color: "#000" };
const { privateKey, publicKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });

let env;
let calls; // requests sent to GitHub
let github; // step -> Response, or a function that may throw
let logs;
let background; // promises given to ctx.waitUntil
const ctx = { waitUntil: (promise) => background.push(promise) };

class FakeStorage {
  data = new Map();
  alarmAt = null;
  kv = {
    get: (key) => this.data.get(key),
    put: (key, value) => void this.data.set(key, value),
    delete: (key) => this.data.delete(key),
  };
  async setAlarm(time) {
    this.alarmAt = time;
  }
  async deleteAll() {
    this.data.clear();
  }
}

class FakeNamespace {
  objects = new Map();
  idFromName = (name) => name;
  get(id) {
    if (!this.objects.has(id)) {
      const storage = new FakeStorage();
      this.objects.set(id, { storage, guard: new DeliveryGuard({ storage }) });
    }
    const { guard } = this.objects.get(id);
    return { fetch: (url, init) => guard.fetch(new Request(url, init)) };
  }
}

beforeEach(() => {
  env = {
    LINEAR_WEBHOOK_SECRET: SECRET,
    TEAM_KEY: "REC",
    READY_LABEL: "Ready for work",
    BLOCKING_LABELS: "needs-human, workflow-changes,ai-pr,epic,initiative",
    ALLOWED_STATE_TYPES: "backlog,unstarted",
    GITHUB_REPOSITORY: "example/consumer",
    GITHUB_APP_CLIENT_ID: "Iv23liTestClient",
    GITHUB_APP_INSTALLATION_ID: "4242",
    GITHUB_APP_PRIVATE_KEY: privateKey.export({ type: "pkcs8", format: "pem" }),
    DELIVERIES: new FakeNamespace(),
  };
  calls = [];
  background = [];
  github = {
    token: () => Response.json({ token: "ghs_secret_token" }, { status: 201 }),
    dispatch: () => new Response(null, { status: 204 }),
  };
  globalThis.fetch = async (url, init) => {
    calls.push({ url, ...init, body: JSON.parse(init.body) });
    return github[url.endsWith("/access_tokens") ? "token" : "dispatch"]();
  };
  logs = [];
  console.log = (line) => logs.push(line);
});

const ago = (ms) => new Date(Date.now() - ms).toISOString();

/** An update that adds the ready label. */
function labeled({ data = {}, ...event } = {}) {
  return {
    action: "update",
    type: "Issue",
    actor: { id: "u1", type: "user", name: "ACTOR-NAME", email: "actor@example.test" },
    createdAt: ago(0),
    data: {
      id: "2174add1-f7c8-44e3-bbf3-2d60b5ea8bc9",
      identifier: "REC-42",
      title: "UNTRUSTED-TITLE",
      description: "UNTRUSTED-DESCRIPTION",
      updatedAt: "2026-12-28T10:00:00.000Z",
      labelIds: [OTHER.id, READY.id],
      labels: [OTHER, READY],
      state: { id: "s1", name: "UNTRUSTED-STATE", type: "unstarted" },
      team: { id: "t1", key: "REC", name: "Recursion" },
      ...data,
    },
    updatedFrom: { updatedAt: "2026-12-28T09:00:00.000Z", labelIds: [OTHER.id] },
    webhookTimestamp: Date.now(),
    ...event,
  };
}

function sign(body, secret = SECRET) {
  return createHmac("sha256", secret).update(body).digest("hex");
}

/** Send an event; `headers` override the valid ones, and undefined drops one. */
async function send(event, headers = {}) {
  const body = typeof event === "string" ? event : JSON.stringify(event);
  const all = { "linear-signature": sign(body), "linear-delivery": "delivery-1", ...headers };
  for (const name of Object.keys(all)) if (all[name] === undefined) delete all[name];
  const request = new Request("https://bridge.test/", { method: "POST", headers: all, body });
  const response = await worker.fetch(request, env, ctx);
  return { status: response.status, text: (await response.text()).trim() };
}

async function expectNoCall(event, headers, status, text) {
  assert.deepEqual(await send(event, headers), { status, text });
  assert.equal(calls.length, 0, "GitHub must not be called");
}

const dispatches = () => calls.filter((call) => call.url.endsWith("/dispatches"));

// --- Dispatch ---------------------------------------------------------------

test("a ready-label transition dispatches only the issue identifier", async () => {
  assert.deepEqual(await send(labeled()), { status: 200, text: "dispatched" });
  assert.equal(calls.length, 2);
  const [token, dispatch] = calls;

  assert.equal(token.url, "https://api.github.com/app/installations/4242/access_tokens");
  assert.deepEqual(token.body, { repositories: ["consumer"], permissions: { contents: "write" } });

  assert.equal(dispatch.url, "https://api.github.com/repos/example/consumer/dispatches");
  assert.equal(dispatch.headers.authorization, "Bearer ghs_secret_token");
  assert.deepEqual(dispatch.body, {
    event_type: "linear-issue-ready",
    client_payload: { issue_id: "REC-42" },
  });
  for (const call of calls) {
    assert.equal(call.method, "POST");
    assert.equal(call.redirect, "manual");
    assert.ok(call.signal instanceof AbortSignal);
    assert.ok(call.headers["user-agent"]);
    assert.doesNotMatch(JSON.stringify(call.body), /UNTRUSTED|ACTOR|actor@/);
  }
});

test("the App JWT is a valid short-lived RS256 token", async () => {
  await send(labeled());
  const jwt = calls[0].headers.authorization.replace("Bearer ", "");
  const [header, claims, signature] = jwt.split(".");
  const decode = (part) => JSON.parse(Buffer.from(part, "base64url"));
  assert.deepEqual(decode(header), { alg: "RS256", typ: "JWT" });

  const { iat, exp, iss } = decode(claims);
  const now = Date.now() / 1000;
  assert.equal(iss, "Iv23liTestClient");
  assert.ok(iat <= now - 59, "iat is backdated for clock drift");
  assert.ok(exp > now && exp <= now + 600, "GitHub allows at most 10 minutes");
  assert.ok(
    createVerify("RSA-SHA256").update(`${header}.${claims}`).verify(publicKey, signature, "base64url"),
  );
});

test("an issue created with the ready label dispatches", async () => {
  const event = labeled({ action: "create", updatedFrom: undefined });
  assert.equal((await send(event)).text, "dispatched");
});

// --- Signature and replay window --------------------------------------------

test("a missing, malformed or wrong signature is rejected", async () => {
  const body = JSON.stringify(labeled());
  const wrong = [
    undefined,
    "",
    "zz",
    sign(body).slice(2),
    `${sign(body)}00`,
    sign(body, "another-secret-0123456789"),
    sign(`${body} `),
  ];
  for (const signature of wrong) {
    await expectNoCall(body, { "linear-signature": signature }, 401, "bad_signature");
  }
});

test("the signature covers the raw bytes and is checked before parsing", async () => {
  await expectNoCall("not json", { "linear-signature": "00".repeat(32) }, 401, "bad_signature");
  await expectNoCall("not json", {}, 400, "bad_json");
  // Same JSON value, different bytes than a re-serialized body would have.
  const spaced = JSON.stringify(labeled(), null, 2);
  assert.equal((await send(spaced)).text, "dispatched");
});

test("a timestamp outside the window, missing or not a number is rejected", async () => {
  const bad = [Date.now() - 61_000, Date.now() + 65_000, undefined, null, `${Date.now()}`, 0];
  for (const webhookTimestamp of bad) {
    // The unsigned header must not rescue a stale body.
    const headers = { "linear-timestamp": `${Date.now()}` };
    await expectNoCall(labeled({ webhookTimestamp }), headers, 401, "stale");
  }
  for (const body of ["null", "[]", "1"]) await expectNoCall(body, {}, 401, "stale");
});

test("a timestamp inside the window is accepted", async () => {
  const event = labeled({ webhookTimestamp: Date.now() - 50_000 });
  assert.equal((await send(event)).text, "dispatched");
});

test("an oversized body is rejected", async () => {
  await expectNoCall("x".repeat(1024 * 1024 + 1), {}, 413, "too_large");
});

test("other methods are rejected", async () => {
  const response = await worker.fetch(new Request("https://bridge.test/"), env, ctx);
  assert.equal(response.status, 405);
  assert.equal(calls.length, 0);
});

// --- Filtering --------------------------------------------------------------

const ignored = {
  "another entity": { type: "Comment" },
  "a removed issue": { action: "remove" },
  "an unknown action": { action: "restore" },
  "a missing issue": { data: undefined, issueData: {} },
  "an edit of a ready issue": { updatedFrom: { title: "old" } },
  "a missing updatedFrom": { updatedFrom: undefined },
  "another label added to a ready issue": { updatedFrom: { labelIds: [READY.id] } },
  "the ready label removed": {
    data: { labels: [OTHER], labelIds: [OTHER.id] },
    updatedFrom: { labelIds: [OTHER.id, READY.id] },
  },
  "a create without the label": { action: "create", data: { labels: [OTHER] } },
  "a label that only looks similar": { data: { labels: [{ ...READY, name: "ready for work" }] } },
  "labels missing from the payload": { data: { labels: undefined } },
  "another team": { data: { identifier: "OPS-42", team: { key: "OPS" } } },
  "a team key that only starts the same": { data: { identifier: "REC-X-42", team: undefined } },
  "a team field that disagrees": { data: { team: { key: "OPS" } } },
  "a blocking label": { data: { labels: [READY, { id: "b", name: "needs-human" }] } },
  "a second blocking label": { data: { labels: [READY, { id: "b", name: "workflow-changes" }] } },
  "a started issue": { data: { state: { type: "started" } } },
  "a completed issue": { data: { state: { type: "completed" } } },
};
for (const [name, change] of Object.entries(ignored)) {
  test(`ignored: ${name}`, async () => {
    const event = labeled(change);
    if ("data" in change && change.data === undefined) delete event.data;
    await expectNoCall(event, {}, 200, "ignored");
  });
}

test("a malformed identifier is never forwarded", async () => {
  const bad = ["REC-0", "REC-042", "REC-", "rec-42", "REC-42\n", "REC-42;id", " REC-42", "42", 42, null];
  for (const identifier of bad) await expectNoCall(labeled({ data: { identifier } }), {}, 200, "ignored");
});

// --- Duplicates -------------------------------------------------------------

test("a repeated delivery is dispatched once", async () => {
  const event = labeled();
  assert.equal((await send(event)).text, "dispatched");
  assert.deepEqual(await send(event), { status: 200, text: "duplicate" });
  assert.equal(dispatches().length, 1);
});

test("a replay with a new delivery ID is still a duplicate", async () => {
  const event = labeled();
  await send(event);
  assert.equal((await send(event, { "linear-delivery": "forged" })).text, "duplicate");
  assert.equal(dispatches().length, 1);
});

test("a known delivery ID is a duplicate even if the body differs", async () => {
  await send(labeled());
  const event = labeled({ data: { updatedAt: "2026-12-28T10:00:01.000Z" } });
  assert.equal((await send(event)).text, "duplicate");
  assert.equal(dispatches().length, 1);
});

test("adding the label again later dispatches again", async () => {
  await send(labeled());
  const again = labeled({ data: { updatedAt: "2026-12-28T11:00:00.000Z" } });
  assert.equal((await send(again, { "linear-delivery": "delivery-2" })).text, "dispatched");
  assert.equal(dispatches().length, 2);
});

test("the same change time on another issue is not a duplicate", async () => {
  await send(labeled());
  const other = labeled({ data: { identifier: "REC-43" } });
  assert.equal((await send(other, { "linear-delivery": "delivery-2" })).text, "dispatched");
});

test("concurrent copies dispatch once and the loser stays retryable", async () => {
  const event = labeled();
  const results = await Promise.all([send(event), send(event), send(event)]);
  assert.deepEqual(results.map((r) => r.text).sort(), ["dispatched", "in_progress", "in_progress"]);
  assert.ok(results.every((r) => r.status === (r.text === "dispatched" ? 200 : 409)));
  assert.equal(dispatches().length, 1);
});

test("a missing or malformed delivery ID or change time is rejected", async () => {
  for (const id of [undefined, "", "a b", "x".repeat(65)]) {
    await expectNoCall(labeled(), { "linear-delivery": id }, 400, "bad_delivery");
  }
  for (const updatedAt of [undefined, 5, "UNTRUSTED text"]) {
    await expectNoCall(labeled({ data: { updatedAt } }), {}, 400, "bad_delivery");
  }
});

test("a late retry of an old change is not dispatched, the first retry is", async () => {
  // The webhook itself was sent just now; only the change is old.
  for (const age of [3600_000, 6 * 3600_000, 5 * 60_000 + 1_000]) {
    await expectNoCall(labeled({ createdAt: ago(age) }), {}, 200, "too_old");
  }
  assert.equal((await send(labeled({ createdAt: ago(70_000) }))).text, "dispatched");
});

test("the age is that of the change, not of the issue", async () => {
  const event = labeled({ data: { createdAt: ago(30 * 24 * 3600_000) } });
  assert.equal((await send(event)).text, "dispatched");
  const old = labeled({ createdAt: ago(3600_000), data: { createdAt: ago(0) } });
  assert.equal((await send(old, { "linear-delivery": "delivery-2" })).text, "too_old");
});

test("a missing or unreadable change date is rejected", async () => {
  for (const createdAt of [undefined, null, "", 5, Date.now(), "soon", "2026-99-99T00:00:00Z"]) {
    await expectNoCall(labeled({ createdAt }), {}, 400, "bad_delivery");
  }
});

test("an abandoned claim runs out, and records are deleted after a day", async () => {
  await send(labeled());
  const { storage, guard } = env.DELIVERIES.objects.get("REC-42");
  assert.ok(storage.alarmAt > Date.now() + 23 * 3600_000);
  for (const key of storage.data.keys()) storage.data.set(key, Date.now() + 5_000);
  assert.equal((await send(labeled())).text, "in_progress");
  for (const key of storage.data.keys()) storage.data.set(key, Date.now() - 1);
  assert.equal((await send(labeled())).text, "dispatched");
  await guard.alarm();
  assert.equal(storage.data.size, 0);
});

// --- Failures ---------------------------------------------------------------

test("a failed GitHub call returns 502 and the retry dispatches", async () => {
  const failures = {
    token: [
      () => new Response("denied", { status: 401 }),
      () => Response.json({ token: "x" }, { status: 200 }),
    ],
    dispatch: [
      () => new Response("missing", { status: 404 }),
      () => new Response(null, { status: 307, headers: { location: "https://evil.test/" } }),
      () => {
        throw new DOMException("timed out", "TimeoutError");
      },
    ],
  };
  const event = labeled();
  const working = { ...github };
  for (const [step, responses] of Object.entries(failures)) {
    for (const respond of responses) {
      github = { ...working, [step]: respond };
      assert.deepEqual(await send(event), { status: 502, text: "dispatch_failed" });
    }
  }
  github = working;
  assert.equal((await send(event)).text, "dispatched");
});

test("the time limits fit Linear's 5-second timeout and 1-minute retry", async (t) => {
  let deadline;
  t.mock.method(AbortSignal, "timeout", (ms) => {
    deadline = ms;
    return AbortSignal.abort(new DOMException("timed out", "TimeoutError"));
  });
  let leases;
  globalThis.fetch = async (url, { signal }) => {
    leases = [...env.DELIVERIES.objects.get("REC-42").storage.data.values()];
    signal.throwIfAborted();
  };
  const start = Date.now();
  assert.deepEqual(await send(labeled()), { status: 502, text: "dispatch_failed" });
  assert.equal(JSON.parse(logs.at(-1)).error, "TimeoutError");
  assert.ok(deadline < 5_000);
  assert.equal(leases.length, 2);
  for (const lease of leases) {
    assert.ok(lease > start + deadline, "the claim outlives the GitHub calls");
    assert.ok(lease < start + 60_000, "the claim ends before the first retry");
  }
});

/** Make one kind of call to the delivery guard fail. */
function breakGuard(action) {
  const get = env.DELIVERIES.get.bind(env.DELIVERIES);
  env.DELIVERIES.get = (id) => ({
    fetch: (url, init) =>
      url.endsWith(`/${action}`) ? Promise.reject(new Error("UNTRUSTED")) : get(id).fetch(url, init),
  });
}

test("a claim that cannot be released still answers 502", async () => {
  breakGuard("release");
  github.dispatch = () => new Response(null, { status: 500 });
  assert.deepEqual(await send(labeled()), { status: 502, text: "dispatch_failed" });
});

test("the work outlives a disconnect", async () => {
  const body = JSON.stringify(labeled());
  const headers = { "linear-signature": sign(body), "linear-delivery": "delivery-1" };
  const request = new Request("https://bridge.test/", { method: "POST", headers, body });
  const response = worker.fetch(request, env, ctx); // not awaited: the client is gone
  assert.equal(background.length, 1);
  await background[0];
  const { storage } = env.DELIVERIES.objects.get("REC-42");
  assert.deepEqual([...storage.data.values()], ["done", "done"]);
  assert.equal((await response).status, 200);
});

test("a dispatch that cannot be recorded still answers 200", async () => {
  breakGuard("done");
  assert.deepEqual(await send(labeled()), { status: 200, text: "dispatched" });
});

test("an unavailable delivery guard fails closed", async () => {
  env.DELIVERIES.get = () => ({ fetch: async () => new Response("no", { status: 503 }) });
  await expectNoCall(labeled(), {}, 500, "error");
});

test("missing or malformed configuration fails closed", async () => {
  const valid = { ...env };
  for (const name of Object.keys(valid)) {
    env = { ...valid, [name]: undefined };
    await expectNoCall(labeled(), {}, 500, "misconfigured");
  }
  const malformed = {
    LINEAR_WEBHOOK_SECRET: "",
    TEAM_KEY: "rec",
    READY_LABEL: " ",
    GITHUB_REPOSITORY: "consumer",
    GITHUB_APP_INSTALLATION_ID: "4242/x",
    // The PKCS#1 file as downloaded from GitHub.
    GITHUB_APP_PRIVATE_KEY: privateKey.export({ type: "pkcs1", format: "pem" }),
  };
  for (const [name, value] of Object.entries(malformed)) {
    env = { ...valid, [name]: value };
    await expectNoCall(labeled(), {}, 500, "misconfigured");
    assert.deepEqual(JSON.parse(logs.at(-1)).invalid, [name]);
  }
});

test("logs contain no secrets and no text from Linear", async () => {
  await send(labeled());
  await send(labeled(), { "linear-signature": "UNTRUSTED" });
  await send(labeled({ type: "UNTRUSTED" }));
  await send(labeled(), { "linear-delivery": "UNTRUSTED text" });
  github.dispatch = () => new Response("UNTRUSTED", { status: 422 });
  await send(labeled({ data: { identifier: "REC-7" } }), { "linear-delivery": "d-7" });
  env.GITHUB_APP_PRIVATE_KEY = "UNTRUSTED";
  await send(labeled());
  assert.equal(logs.length, 6);
  const secrets = [SECRET, "ghs_secret_token", "PRIVATE KEY", "eyJ"];
  for (const text of ["UNTRUSTED", "ACTOR", "actor@", ...secrets]) {
    assert.ok(!logs.join("\n").includes(text), `logs contain ${text}`);
  }
});

test("logs name an error but never quote its message", async () => {
  github.dispatch = () => {
    throw new TypeError("UNTRUSTED");
  };
  assert.equal((await send(labeled())).status, 502);
  breakGuard("claim");
  assert.equal((await send(labeled())).status, 500);
  assert.deepEqual(logs.map((line) => JSON.parse(line).error), ["TypeError", "Error"]);
  assert.ok(!logs.join("\n").includes("UNTRUSTED"));
});
