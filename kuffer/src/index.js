// Kuffer: holds the bot's posts for review and publishes approved ones to Bluesky.
import { DurableObject } from "cloudflare:workers";
import { Bluesky, newRecordKey } from "./bluesky.js";

const MINUTE = 60_000;
const DAY = 24 * 60 * MINUTE;
const RETRY_DELAYS = [1, 5, 15, 30, 60].map((m) => m * MINUTE);
const MAX_GRAPHEMES = 300; // Bluesky's limit
const MAX_IMAGE_BYTES = 1_000_000;
const IMAGE_TYPES = ["image/jpeg", "image/png", "image/webp"];
const LOGIN_TRIES = 10; // Per address, every 15 minutes
const COOKIE_DAYS = 30;
const EDITABLE = ["draft", "scheduled", "failed"];

const json = (body, status = 200, headers = {}) =>
  Response.json(body, { status, headers: { "Cache-Control": "no-store", ...headers } });

class Refusal extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

// --- Access ---
const encode = (text) => new TextEncoder().encode(text);

async function sameSecret(given, expected) {
  const [a, b] = await Promise.all(
    [given, expected].map((s) => crypto.subtle.digest("SHA-256", encode(s)))
  );
  return crypto.subtle.timingSafeEqual(a, b);
}

async function sign(env, expires) {
  // Changing the password signs every browser out.
  const key = await crypto.subtle.importKey(
    "raw",
    encode(`${env.KUFFER_PASSWORD}\n${env.KUFFER_API_TOKEN}`),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  const mac = await crypto.subtle.sign("HMAC", key, encode(`kuffer:${expires}`));
  return `${expires}.${[...new Uint8Array(mac)].map((b) => b.toString(16).padStart(2, "0")).join("")}`;
}

const cookie = (value, maxAge) =>
  `kuffer=${value}; Path=/; Max-Age=${maxAge}; HttpOnly; Secure; SameSite=Strict`;

/** "user" for a signed-in browser, "bot" for the pipeline, otherwise null. */
async function identify(request, env) {
  const bearer = request.headers.get("Authorization")?.match(/^Bearer (.+)$/)?.[1];
  if (bearer) return (await sameSecret(bearer, env.KUFFER_API_TOKEN)) ? "bot" : null;
  const value = request.headers.get("Cookie")?.match(/(?:^|;\s*)kuffer=([^;]+)/)?.[1];
  if (!value) return null;
  const expires = Number(value.split(".")[0]);
  if (!(expires > Date.now())) return null;
  return (await sameSecret(value, await sign(env, expires))) ? "user" : null;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (!url.pathname.startsWith("/api/")) return new Response("Not found", { status: 404 });
    if (!env.KUFFER_PASSWORD || !env.KUFFER_API_TOKEN) {
      return json({ error: "Set KUFFER_PASSWORD and KUFFER_API_TOKEN in Cloudflare first" }, 503);
    }
    const origin = request.headers.get("Origin");
    if (origin && origin !== url.origin) return json({ error: "Wrong origin" }, 403);

    const kuffer = env.KUFFER.get(env.KUFFER.idFromName("main"));
    if (url.pathname === "/api/login" && request.method === "POST") {
      const address = request.headers.get("CF-Connecting-IP") || "unknown";
      if (!(await kuffer.mayTryLogin(address))) {
        return json({ error: "Too many tries. Wait 15 minutes." }, 429);
      }
      const { password } = await request.json().catch(() => ({}));
      if (!(await sameSecret(String(password ?? ""), env.KUFFER_PASSWORD))) {
        return json({ error: "Wrong password" }, 401);
      }
      await kuffer.loginSucceeded(address);
      const session = await sign(env, Date.now() + COOKIE_DAYS * DAY);
      return json({ ok: true }, 200, { "Set-Cookie": cookie(session, COOKIE_DAYS * 86400) });
    }
    if (url.pathname === "/api/logout" && request.method === "POST") {
      return json({ ok: true }, 200, { "Set-Cookie": cookie("", 0) });
    }

    const role = await identify(request, env);
    if (!role) return json({ error: "Sign in first" }, 401);
    const forwarded = new Request(request);
    forwarded.headers.set("X-Kuffer-Role", role);
    return kuffer.fetch(forwarded);
  },
};

// --- Posts ---
function checkText(text) {
  if (typeof text !== "string" || !text.trim()) throw new Refusal(400, "The post is empty");
  const length = [...new Intl.Segmenter().segment(text.trim())].length;
  if (length > MAX_GRAPHEMES) {
    throw new Refusal(400, `The post has ${length} characters; Bluesky allows ${MAX_GRAPHEMES}`);
  }
  return text.trim();
}

function checkTime(value) {
  const time = typeof value === "string" ? Date.parse(value) : NaN;
  if (Number.isNaN(time)) throw new Refusal(400, "Choose a valid date and time");
  return time;
}

function present(row) {
  const iso = (ms) => (ms === null ? null : new Date(ms).toISOString());
  return {
    id: row.id,
    key: row.key,
    text: row.text,
    status: row.status,
    dueAt: iso(row.due_at),
    imageStatus: row.image_status,
    imageVersion: row.image_version,
    imageAlt: row.image_alt,
    error: row.error,
    retryAt: row.attempts > 0 && row.status === "scheduled" ? iso(row.next_try) : null,
    uri: row.uri,
    postedAt: iso(row.posted_at),
  };
}

export class Kuffer extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.sql = ctx.storage.sql;
    this.bluesky = new Bluesky(env, ctx.storage);
    // status: draft, scheduled (approved), posting, posted, failed, deleted, or
    // in_buffer (approved in Buffer before the move; Buffer publishes it, not Kuffer).
    // image_status: needed (the bot will draw one), done, none.
    this.sql.exec(`
      CREATE TABLE IF NOT EXISTS posts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        key TEXT UNIQUE,
        text TEXT NOT NULL,
        status TEXT NOT NULL,
        due_at INTEGER NOT NULL,
        next_try INTEGER NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        error TEXT,
        rkey TEXT,
        uri TEXT,
        posted_at INTEGER,
        deleted_at INTEGER,
        image_status TEXT NOT NULL,
        image_alt TEXT NOT NULL DEFAULT '',
        image_version INTEGER NOT NULL DEFAULT 0
      );
      CREATE TABLE IF NOT EXISTS images (
        post_id INTEGER PRIMARY KEY,
        data BLOB NOT NULL,
        mime TEXT NOT NULL,
        width INTEGER NOT NULL,
        height INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS logins (address TEXT, at INTEGER);
    `);
  }

  one(query, ...values) {
    return this.sql.exec(query, ...values).toArray()[0];
  }

  mayTryLogin(address) {
    this.sql.exec("DELETE FROM logins WHERE at < ?", Date.now() - 15 * MINUTE);
    const { n } = this.one("SELECT COUNT(*) AS n FROM logins WHERE address = ?", address);
    if (n >= LOGIN_TRIES) return false;
    this.sql.exec("INSERT INTO logins VALUES (?, ?)", address, Date.now());
    return true;
  }

  loginSucceeded(address) {
    this.sql.exec("DELETE FROM logins WHERE address = ?", address);
  }

  async fetch(request) {
    try {
      return await this.route(request);
    } catch (error) {
      if (error instanceof Refusal) return json({ error: error.message }, error.status);
      console.error(error.stack);
      return json({ error: "Something went wrong in Kuffer" }, 500);
    }
  }

  async route(request) {
    const url = new URL(request.url);
    const role = request.headers.get("X-Kuffer-Role");
    const [, id, action] = url.pathname.match(/^\/api\/posts(?:\/(\d+)(?:\/(\w+))?)?$/) || [];
    const route = `${request.method} ${id ? "post" : "posts"}${action ? `/${action}` : ""}`;
    if (!url.pathname.startsWith("/api/posts")) throw new Refusal(404, "Not found");

    // The bot can suggest posts and pictures, but never approve, edit or delete.
    if (role !== "user" && !["GET posts", "POST posts", "PUT post/image"].includes(route)) {
      throw new Refusal(403, "Only you can do this, from the dashboard");
    }

    if (route === "GET posts") return json({ posts: this.list() });
    if (route === "POST posts") return this.create(await this.body(request), role);

    const post = this.one("SELECT * FROM posts WHERE id = ?", Number(id));
    if (!post) throw new Refusal(404, "This post no longer exists");
    if (route === "GET post/image") return this.image(post);
    if (route === "POST post/restore") return this.restore(post);

    const input = route === "PATCH post" ? await this.body(request) : null;
    const upload = route === "PUT post/image" ? await request.arrayBuffer() : null;
    // Reading the request takes a moment, and the post may have gone out meanwhile.
    const current = this.one("SELECT * FROM posts WHERE id = ?", post.id);
    if (!EDITABLE.includes(current.status)) {
      throw new Refusal(409, `This post can't be changed: it is ${current.status.replace("_", " ")}`);
    }
    if (route === "PATCH post") return this.edit(current, input);
    if (route === "DELETE post") return this.remove(current);
    if (route === "POST post/now") return this.postNow(current);
    if (route === "PUT post/image") {
      return this.setImage(current, upload, request.headers.get("Content-Type"), url.searchParams, role);
    }
    if (route === "DELETE post/image") return this.clearImage(current, "none");
    if (route === "POST post/redraw") return this.clearImage(current, "needed");
    throw new Refusal(404, "Not found");
  }

  async body(request) {
    const body = await request.json().catch(() => null);
    if (!body || typeof body !== "object") throw new Refusal(400, "Invalid request");
    return body;
  }

  reply(id, status = 200) {
    return json({ post: present(this.one("SELECT * FROM posts WHERE id = ?", id)) }, status);
  }

  list() {
    return this.sql
      .exec(
        `SELECT * FROM posts WHERE status NOT IN ('posted', 'deleted')
         UNION ALL
         SELECT * FROM (SELECT * FROM posts WHERE status = 'posted' ORDER BY posted_at DESC LIMIT 100)
         ORDER BY due_at`
      )
      .toArray()
      .map(present);
  }

  create({ key = null, text, dueAt, status = "draft", imageStatus = "none" }, role) {
    const allowed = role === "bot" ? ["draft", "in_buffer"] : ["draft"];
    if (!allowed.includes(status)) throw new Refusal(400, "New posts start as drafts");
    if (!["needed", "none"].includes(imageStatus)) throw new Refusal(400, "Invalid image status");
    // The same key is the same post, so a repeated request never makes a second one.
    const existing = key && this.one("SELECT id FROM posts WHERE key = ?", key);
    if (existing) return this.reply(existing.id);
    // Buffer's text is kept as it is: Kuffer only shows it.
    const checked = status === "draft" ? checkText(text) : String(text);
    const due = checkTime(dueAt);
    const { id } = this.one(
      `INSERT INTO posts (key, text, status, due_at, next_try, image_status)
       VALUES (?, ?, ?, ?, ?, ?) RETURNING id`,
      key, checked, status, due, due, imageStatus
    );
    this.tidy();
    return this.reply(id, 201);
  }

  async edit(post, { text, dueAt, status, imageAlt }) {
    if (status !== undefined && !["draft", "scheduled"].includes(status)) {
      throw new Refusal(400, "Invalid status");
    }
    const next = {
      text: text === undefined ? post.text : checkText(text),
      due: dueAt === undefined ? post.due_at : checkTime(dueAt),
      status: status ?? post.status,
      alt: imageAlt === undefined ? post.image_alt : String(imageAlt).slice(0, 2000),
    };
    const rescheduled = next.status !== post.status || next.due !== post.due_at;
    if (next.status === "scheduled" && rescheduled && next.due <= Date.now()) {
      throw new Refusal(400, "That time has passed. Choose a later one, or use Post now.");
    }
    this.sql.exec(
      "UPDATE posts SET text = ?, due_at = ?, status = ?, image_alt = ? WHERE id = ?",
      next.text, next.due, next.status, next.alt, post.id
    );
    if (rescheduled) {
      this.sql.exec(
        "UPDATE posts SET next_try = due_at, attempts = 0, error = CASE status WHEN 'failed' THEN error END WHERE id = ?",
        post.id
      );
    }
    await this.setTimer();
    return this.reply(post.id);
  }

  async postNow(post) {
    checkText(post.text);
    const now = Date.now();
    this.sql.exec(
      "UPDATE posts SET status = 'scheduled', due_at = ?, next_try = ?, attempts = 0, error = NULL WHERE id = ?",
      now, now, post.id
    );
    await this.setTimer();
    return this.reply(post.id);
  }

  async remove(post) {
    this.sql.exec(
      "UPDATE posts SET status = 'deleted', deleted_at = ? WHERE id = ?", Date.now(), post.id
    );
    await this.setTimer();
    return json({ ok: true });
  }

  // A deleted post comes back as a draft, so undoing never publishes anything.
  restore(post) {
    if (post.status !== "deleted") throw new Refusal(409, "This post is not deleted");
    this.sql.exec("UPDATE posts SET status = 'draft', deleted_at = NULL WHERE id = ?", post.id);
    return this.reply(post.id);
  }

  image(post) {
    const image = this.one("SELECT * FROM images WHERE post_id = ?", post.id);
    if (!image) throw new Refusal(404, "No image");
    return new Response(image.data, {
      headers: {
        "Content-Type": image.mime,
        "Cache-Control": "private, max-age=604800, immutable", // The URL has a version
        "X-Content-Type-Options": "nosniff",
      },
    });
  }

  setImage(post, data, mime, params, role) {
    if (role === "bot" && post.image_status !== "needed") {
      throw new Refusal(409, "This post does not need an image");
    }
    if (role === "bot" && data.byteLength === 0) return this.clearImage(post, "none"); // Declined
    if (!IMAGE_TYPES.includes(mime)) throw new Refusal(400, "Use a JPEG, PNG or WebP image");
    if (!data.byteLength || data.byteLength > MAX_IMAGE_BYTES) {
      throw new Refusal(400, "The image must be smaller than 1 MB");
    }
    const [width, height] = ["width", "height"].map((name) => Number(params.get(name)));
    if (![width, height].every((n) => Number.isInteger(n) && n > 0)) {
      throw new Refusal(400, "The image size is missing");
    }
    this.sql.exec(
      "INSERT OR REPLACE INTO images VALUES (?, ?, ?, ?, ?)", post.id, data, mime, width, height
    );
    this.sql.exec(
      "UPDATE posts SET image_status = 'done', image_version = image_version + 1, image_alt = ? WHERE id = ?",
      (params.get("alt") || "").slice(0, 2000), post.id
    );
    return this.reply(post.id);
  }

  clearImage(post, status) {
    this.sql.exec("DELETE FROM images WHERE post_id = ?", post.id);
    this.sql.exec("UPDATE posts SET image_status = ?, image_alt = '' WHERE id = ?", status, post.id);
    return this.reply(post.id);
  }

  // Old images would slowly fill the free storage.
  tidy() {
    const now = Date.now();
    this.sql.exec("DELETE FROM posts WHERE status = 'in_buffer' AND due_at < ?", now - 3 * DAY);
    this.sql.exec(
      `DELETE FROM images WHERE post_id IN (
         SELECT id FROM posts WHERE (status = 'posted' AND posted_at < ?)
                                 OR (status = 'deleted' AND deleted_at < ?))`,
      now - 30 * DAY, now - DAY
    );
    this.sql.exec(
      `UPDATE posts SET image_status = 'none'
       WHERE image_status = 'done' AND id NOT IN (SELECT post_id FROM images)`
    );
  }

  // --- Publishing ---
  async setTimer() {
    const { at } = this.one(
      "SELECT MIN(next_try) AS at FROM posts WHERE status IN ('scheduled', 'posting')"
    );
    if (at === null) await this.ctx.storage.deleteAlarm();
    else await this.ctx.storage.setAlarm(at);
  }

  async alarm() {
    try {
      let post;
      // "posting" here means an earlier attempt was cut off half-way.
      while (
        (post = this.one(
          `SELECT * FROM posts WHERE status IN ('scheduled', 'posting') AND next_try <= ?
           ORDER BY next_try LIMIT 1`,
          Date.now()
        ))
      ) {
        await this.publish(post);
      }
    } finally {
      await this.setTimer();
    }
  }

  async publish(post) {
    const triedBefore = post.rkey !== null;
    const rkey = post.rkey ?? newRecordKey();
    const attempts = post.attempts + 1;
    this.sql.exec(
      "UPDATE posts SET status = 'posting', rkey = ?, attempts = ? WHERE id = ?", rkey, attempts, post.id
    );
    // The key must be on disk before Bluesky sees it, or a crash could post twice.
    await this.ctx.storage.sync();
    try {
      // An earlier attempt may have gone through although its reply was lost.
      let uri = triedBefore ? await this.bluesky.find(rkey) : null;
      if (!uri) {
        const image = this.one("SELECT * FROM images WHERE post_id = ?", post.id);
        uri = await this.bluesky.publish({
          rkey,
          text: post.text,
          image: image && { ...image, alt: post.image_alt },
        });
      }
      this.sql.exec(
        "UPDATE posts SET status = 'posted', uri = ?, posted_at = ?, error = NULL WHERE id = ?",
        uri, Date.now(), post.id
      );
    } catch (error) {
      console.error(`Post ${post.id}, attempt ${attempts}: ${error.message}`);
      const delay = RETRY_DELAYS[attempts - 1];
      const retry = error.transient !== false && delay !== undefined;
      this.sql.exec(
        "UPDATE posts SET status = ?, next_try = ?, error = ? WHERE id = ?",
        retry ? "scheduled" : "failed", Date.now() + (delay ?? 0), error.message, post.id
      );
    }
  }
}
