// Minimal Bluesky client: keeps one session alive and publishes posts.

export class BlueskyError extends Error {
  constructor(message, transient, code) {
    super(message);
    this.transient = transient; // Likely to work on a later try
    this.code = code;
  }
}

async function call(base, method, { token, query, json, body, type } = {}) {
  const url = `${base}/xrpc/${method}${query ? `?${new URLSearchParams(query)}` : ""}`;
  const headers = {};
  if (token) headers.Authorization = `Bearer ${token}`;
  if (json) headers["Content-Type"] = "application/json";
  if (type) headers["Content-Type"] = type;
  let res;
  try {
    res = await fetch(url, {
      method: query ? "GET" : "POST",
      headers,
      body: json ? JSON.stringify(json) : body,
      signal: AbortSignal.timeout(30_000),
    });
  } catch {
    throw new BlueskyError("Bluesky could not be reached", true);
  }
  const reply = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new BlueskyError(
      `Bluesky: ${reply.message || reply.error || `HTTP ${res.status}`}`,
      res.status === 429 || res.status >= 500,
      reply.error
    );
  }
  return reply;
}

export class Bluesky {
  constructor(env, storage) {
    this.env = env;
    this.storage = storage;
    this.service = env.BSKY_SERVICE || "https://bsky.social";
  }

  async login() {
    const { BSKY_HANDLE: identifier, BSKY_APP_PASSWORD: password } = this.env;
    if (!identifier || !password) {
      throw new BlueskyError("BSKY_HANDLE or BSKY_APP_PASSWORD is not set in Cloudflare", false);
    }
    return this.save(
      await call(this.service, "com.atproto.server.createSession", {
        json: { identifier: identifier.trim().replace(/^@/, ""), password: password.trim() },
      })
    );
  }

  async save(reply) {
    // Posts go to the server that hosts the account, which bsky.social only fronts.
    const host = reply.didDoc?.service?.find((s) => s.id.endsWith("#atproto_pds"));
    const session = {
      identifier: this.env.BSKY_HANDLE,
      did: reply.did,
      access: reply.accessJwt,
      refresh: reply.refreshJwt,
      host: host?.serviceEndpoint || this.service,
    };
    await this.storage.put("session", session);
    return session;
  }

  // Bluesky allows few logins per day, so renew the stored session instead.
  async renew(session) {
    try {
      return await this.save(
        await call(this.service, "com.atproto.server.refreshSession", { token: session.refresh })
      );
    } catch (error) {
      if (error.transient) throw error;
      return this.login();
    }
  }

  async request(method, options) {
    let session = await this.storage.get("session");
    if (session?.identifier !== this.env.BSKY_HANDLE) session = await this.login();
    const send = () =>
      call(session.host, method, { ...options(session), token: session.access });
    try {
      return await send();
    } catch (error) {
      if (!["ExpiredToken", "InvalidToken", "AuthenticationRequired"].includes(error.code)) throw error;
      session = await this.renew(session);
      return send();
    }
  }

  /** URI of the record if it already exists, else null. */
  async find(rkey) {
    try {
      const reply = await this.request("com.atproto.repo.getRecord", ({ did }) => ({
        query: { repo: did, collection: "app.bsky.feed.post", rkey },
      }));
      return reply.uri;
    } catch (error) {
      if (error.code === "RecordNotFound" || /could not locate record/i.test(error.message)) {
        return null;
      }
      throw error;
    }
  }

  async publish({ rkey, text, image }) {
    const record = {
      $type: "app.bsky.feed.post",
      text,
      facets: findFacets(text),
      langs: ["en"],
      createdAt: new Date().toISOString(),
    };
    if (image) {
      const { blob } = await this.request("com.atproto.repo.uploadBlob", () => ({
        body: image.data,
        type: image.mime,
      }));
      record.embed = {
        $type: "app.bsky.embed.images",
        images: [
          {
            image: blob,
            alt: image.alt || "",
            aspectRatio: { width: image.width, height: image.height },
          },
        ],
      };
    }
    const reply = await this.request("com.atproto.repo.createRecord", ({ did }) => ({
      json: { repo: did, collection: "app.bsky.feed.post", rkey, record },
    }));
    return reply.uri;
  }
}

/** Marks links and hashtags as clickable. Bluesky counts positions in UTF-8 bytes. */
export function findFacets(text) {
  const bytes = (s) => new TextEncoder().encode(s).length;
  const facets = [];
  const add = (start, value, feature) => {
    const byteStart = bytes(text.slice(0, start));
    facets.push({
      index: { byteStart, byteEnd: byteStart + bytes(value) },
      features: [feature],
    });
  };
  for (const match of text.matchAll(/https?:\/\/[^\s"“”<>]+/g)) {
    let uri = match[0].replace(/[.,;:!?'’]+$/, "");
    if (uri.endsWith(")") && !uri.includes("(")) uri = uri.slice(0, -1);
    add(match.index, uri, { $type: "app.bsky.richtext.facet#link", uri });
  }
  for (const match of text.matchAll(/(?<=^|\s)#(?=[^\s#]*\p{L})[\p{L}\p{N}_]{1,64}/gu)) {
    add(match.index, match[0], { $type: "app.bsky.richtext.facet#tag", tag: match[0].slice(1) });
  }
  return facets;
}

/** Record key in Bluesky's timestamp format. */
export function newRecordKey() {
  const digits = "234567abcdefghijklmnopqrstuvwxyz";
  let n = (BigInt(Date.now()) * 1000n << 10n) | BigInt(Math.floor(Math.random() * 1024));
  let key = "";
  for (let i = 0; i < 13; i++, n >>= 5n) key = digits[Number(n & 31n)] + key;
  return key;
}
