// Runs the real Worker locally against a fake Bluesky. Run: npm test
import test, { before, after } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createServer } from "node:http";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { findFacets, newRecordKey } from "../src/bluesky.js";

const PORT = 8799;
const BASE = `http://127.0.0.1:${PORT}/api`;
const state = mkdtempSync(join(tmpdir(), "kuffer-"));
const bluesky = { records: new Map(), calls: [], next: [], blobs: [], token: 0 };
let fake, worker, cookie;

before(async () => {
  fake = createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const body = Buffer.concat(chunks);
    const url = new URL(req.url, "http://x");
    const method = url.pathname.split("/").pop();
    bluesky.calls.push(method);
    const reply = (status, json) => {
      res.writeHead(status, { "Content-Type": "application/json" });
      res.end(JSON.stringify(json));
    };
    const session = () => {
      bluesky.token++;
      return { did: "did:plc:me", accessJwt: `a${bluesky.token}`, refreshJwt: `r${bluesky.token}` };
    };
    if (method === "com.atproto.server.createSession") {
      const { password } = JSON.parse(body);
      return password === "app-pass" ? reply(200, session()) : reply(401, { error: "AuthenticationRequired", message: "Invalid identifier or password" });
    }
    if (method === "com.atproto.server.refreshSession") return reply(200, session());
    if (req.headers.authorization !== `Bearer a${bluesky.token}`) {
      return reply(400, { error: "ExpiredToken", message: "Token has expired" });
    }
    if (method === "com.atproto.repo.uploadBlob") {
      bluesky.blobs.push({ type: req.headers["content-type"], size: body.length });
      return reply(200, { blob: { $type: "blob", size: body.length } });
    }
    if (method === "com.atproto.repo.getRecord") {
      const rkey = url.searchParams.get("rkey");
      return bluesky.records.has(rkey)
        ? reply(200, { uri: `at://did:plc:me/app.bsky.feed.post/${rkey}` })
        : reply(400, { error: "RecordNotFound", message: "Could not locate record" });
    }
    const input = JSON.parse(body);
    const problem = bluesky.next.shift();
    if (problem === "refuse") return reply(400, { error: "InvalidRequest", message: "Bad record" });
    if (problem === "down") return reply(503, {});
    bluesky.records.set(input.rkey, input.record);
    if (problem === "lost reply") return reply(502, {});
    reply(200, { uri: `at://did:plc:me/app.bsky.feed.post/${input.rkey}` });
  });
  await new Promise((done) => fake.listen(0, "127.0.0.1", done));

  const vars = {
    KUFFER_PASSWORD: "open sesame",
    KUFFER_API_TOKEN: "bot-token",
    BSKY_HANDLE: "me.bsky.social",
    BSKY_APP_PASSWORD: "app-pass",
    BSKY_SERVICE: `http://127.0.0.1:${fake.address().port}`,
  };
  worker = spawn(
    "node_modules/.bin/wrangler",
    ["dev", "--port", PORT, "--ip", "127.0.0.1", "--persist-to", state, "--show-interactive-dev-session=false",
      ...Object.entries(vars).flatMap(([k, v]) => ["--var", `${k}:${v}`])],
    { stdio: ["ignore", "pipe", "pipe"], detached: true, env: { ...process.env, WRANGLER_SEND_METRICS: "false" } }
  );
  let log = "";
  for (const stream of [worker.stdout, worker.stderr]) stream.on("data", (d) => (log += d));
  const deadline = Date.now() + 40_000;
  while (!(await fetch(`${BASE}/posts`).catch(() => null))) {
    if (Date.now() > deadline || worker.exitCode !== null) throw new Error(`Worker did not start:\n${log}`);
    await sleep(200);
  }
  const res = await fetch(`${BASE}/login`, { method: "POST", body: '{"password":"open sesame"}' });
  cookie = res.headers.get("Set-Cookie").split(";")[0];
});

after(() => {
  if (worker) process.kill(-worker.pid);
  fake?.close();
  rmSync(state, { recursive: true, force: true });
});

const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
const inFuture = (ms) => new Date(Date.now() + ms).toISOString();
async function send(headers, method, path, body, type) {
  const res = await fetch(`${BASE}/${path}`, {
    method,
    headers: { ...headers, ...(type && { "Content-Type": type }) },
    body: body && (type ? body : JSON.stringify(body)),
  });
  return { status: res.status, ...(await res.json().catch(() => ({}))) };
}
const me = (...args) => send({ Cookie: cookie }, ...args);
const bot = (...args) => send({ Authorization: "Bearer bot-token" }, ...args);
const draft = async (extra = {}) =>
  (await bot("POST", "posts", { key: crypto.randomUUID(), text: "Take. https://e.com/x", dueAt: inFuture(3600_000), ...extra })).post;
const read = async (id) => (await me("GET", "posts")).posts.find((p) => p.id === id);
async function settle(id) {
  for (let i = 0; i < 60; i++) {
    const post = await read(id);
    if (post.status === "posted" || post.status === "failed" || post.retryAt) return post;
    await sleep(100);
  }
  throw new Error("The post was never handled");
}

test("nothing is reachable without signing in", async () => {
  for (const headers of [{}, { Cookie: "kuffer=9999999999999.abcd" }, { Authorization: "Bearer wrong" }, { "X-Kuffer-Role": "user" }]) {
    assert.equal((await send(headers, "GET", "posts")).status, 401);
  }
  assert.equal((await send({ Cookie: cookie, Origin: "https://evil.com" }, "POST", "posts", {})).status, 403);
});

test("password guessing is stopped", async () => {
  const guess = (password) => send({ "CF-Connecting-IP": "9.9.9.9" }, "POST", "login", { password });
  const results = [];
  for (let i = 0; i < 11; i++) results.push((await guess("nope")).status);
  assert.deepEqual([results[0], results.at(-1)], [401, 429]);
});

test("the bot can only suggest", async () => {
  const post = await draft();
  assert.equal(post.status, "draft");
  assert.equal((await bot("POST", "posts", { text: "x", dueAt: inFuture(1), status: "scheduled" })).status, 400);
  for (const [method, path] of [["PATCH", ""], ["DELETE", ""], ["POST", "/now"], ["POST", "/redraw"]]) {
    assert.equal((await bot(method, `posts/${post.id}${path}`, { status: "scheduled" })).status, 403);
  }
  const again = await bot("POST", "posts", { key: post.key, text: "Other", dueAt: inFuture(9e6) });
  assert.deepEqual([again.post.id, again.post.text], [post.id, post.text]);
});

test("approved post with image goes out at its time; a draft does not", async () => {
  const waiting = await draft({ dueAt: inFuture(1500) });
  const post = await draft({ imageStatus: "needed" });
  const image = await bot("PUT", `posts/${post.id}/image?width=1376&height=768&alt=A%20bridge`, new Uint8Array(200_000), "image/jpeg");
  assert.equal(image.post.imageStatus, "done");
  const dueAt = inFuture(2000);
  assert.equal((await me("PATCH", `posts/${post.id}`, { text: "Edited. https://e.com/x", status: "scheduled", dueAt })).post.status, "scheduled");
  await sleep(1000);
  assert.equal((await read(post.id)).status, "scheduled");
  const done = await settle(post.id);
  assert.equal(done.status, "posted");
  assert.ok(Date.parse(done.postedAt) >= Date.parse(dueAt));
  const record = bluesky.records.get(done.uri.split("/").pop());
  assert.equal(record.text, "Edited. https://e.com/x");
  assert.equal(record.facets[0].features[0].uri, "https://e.com/x");
  assert.equal(record.embed.images[0].alt, "A bridge");
  assert.deepEqual(record.embed.images[0].aspectRatio, { width: 1376, height: 768 });
  assert.deepEqual(bluesky.blobs.at(-1), { type: "image/jpeg", size: 200_000 });
  assert.equal((await read(waiting.id)).status, "draft");
  assert.equal((await me("PATCH", `posts/${post.id}`, { text: "Too late" })).status, 409);
});

test("a lost reply never causes a second post", async () => {
  const post = await draft();
  const before = bluesky.records.size;
  bluesky.next = ["lost reply"];
  await me("POST", `posts/${post.id}/now`);
  const first = await settle(post.id);
  assert.equal(first.status, "scheduled");
  assert.ok(first.retryAt && first.error);
  await me("POST", `posts/${post.id}/now`);
  await sleep(500);
  assert.equal((await settle(post.id)).status, "posted");
  assert.equal(bluesky.records.size, before + 1);
});

test("a refused post is reported and can be retried", async () => {
  const post = await draft();
  bluesky.next = ["refuse"];
  await me("POST", `posts/${post.id}/now`);
  const failed = await settle(post.id);
  assert.deepEqual([failed.status, failed.error], ["failed", "Bluesky: Bad record"]);
  await me("POST", `posts/${post.id}/now`);
  await sleep(500);
  assert.equal((await settle(post.id)).status, "posted");
});

test("one login serves many posts, and expired sessions are renewed", async () => {
  bluesky.token++; // The stored token stops working
  const post = await draft();
  await me("POST", `posts/${post.id}/now`);
  assert.equal((await settle(post.id)).status, "posted");
  assert.equal(bluesky.calls.filter((c) => c.endsWith("createSession")).length, 1);
  assert.ok(bluesky.calls.includes("com.atproto.server.refreshSession"));
});

test("invalid posts are refused", async () => {
  const { id } = await draft();
  for (const change of [{ text: " " }, { text: "é".repeat(301) }, { dueAt: "soon" }, { status: "posted" }, { status: "scheduled", dueAt: inFuture(-1000) }]) {
    assert.equal((await me("PATCH", `posts/${id}`, change)).status, 400, JSON.stringify(change));
  }
  assert.equal((await me("PATCH", `posts/${id}`, { text: "👩‍👩‍👧".repeat(300) })).status, 200);
});

test("deleting an approved post stops it; undo brings back a draft", async () => {
  const post = await draft();
  await me("PATCH", `posts/${post.id}`, { status: "scheduled", dueAt: inFuture(1000) });
  await me("DELETE", `posts/${post.id}`);
  assert.equal(await read(post.id), undefined);
  assert.equal((await me("POST", `posts/${post.id}/restore`)).post.status, "draft");
  await sleep(1300);
  assert.equal((await read(post.id)).status, "draft");
});

test("the bot only fills in wanted images", async () => {
  const post = await draft({ imageStatus: "needed" });
  const put = () => bot("PUT", `posts/${post.id}/image?width=1&height=1`, new Uint8Array(10), "image/jpeg");
  assert.equal((await put()).status, 200);
  assert.equal((await put()).status, 409);
  assert.equal((await me("POST", `posts/${post.id}/redraw`)).post.imageStatus, "needed");
  assert.equal((await put()).post.imageVersion, 2);
  assert.equal((await me("PUT", `posts/${post.id}/image?width=1&height=1`, new Uint8Array(1_000_001), "image/jpeg")).status, 400);
});

test("posts approved in Buffer are shown but never published or changed here", async () => {
  const post = await draft({ status: "in_buffer", dueAt: inFuture(500) });
  await sleep(900);
  assert.equal((await read(post.id)).status, "in_buffer");
  assert.equal((await me("POST", `posts/${post.id}/now`)).status, 409);
});

test("links and hashtags are marked by byte position", () => {
  const text = "Café — a #Rust take (https://e.com/a_b). C# #1";
  const found = findFacets(text).map(({ index, features }) => [
    Buffer.from(text).subarray(index.byteStart, index.byteEnd).toString(),
    features[0].uri ?? features[0].tag,
  ]);
  assert.deepEqual(found, [["https://e.com/a_b", "https://e.com/a_b"], ["#Rust", "Rust"]]);
  assert.match(newRecordKey(), /^[2-7a-j][2-7a-z]{12}$/);
});
