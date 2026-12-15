from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, time, timedelta, timezone
import json
import os
import re
import socket
from zoneinfo import ZoneInfo
import feedparser
import psycopg2
import requests
from google import genai
from google.genai import types

socket.setdefaulttimeout(10)

# Config from GitHub Secrets
DB_URL = os.environ["DATABASE_URL"]
GEMINI_KEY = os.environ["GEMINI_API_KEY"]
TG_TOKEN = os.environ["TG_BOT_TOKEN"]
TG_CHAT_ID = str(os.environ["TG_CHAT_ID"]).strip()
BUFFER_TOKEN = os.environ["BUFFER_API_TOKEN"].strip()
BUFFER_CHANNEL_ID = os.environ["BUFFER_BSKY_CHANNEL_ID"].strip()

BUFFER_API_URL = "https://api.buffer.com"
POST_INTERVAL_HOURS = 3  # Draft a new thought every 3 hours
LOCAL_TZ = ZoneInfo(os.environ.get("SCHEDULE_TIMEZONE", "Asia/Kolkata"))

# 10 daily posting slots (24h format in LOCAL_TZ).
# When all 10 slots on a day are taken, overflow moves to the next day's slots.
DAILY_SLOTS = [
    time(8, 0),
    time(9, 30),
    time(11, 0),
    time(12, 30),
    time(14, 0),
    time(15, 30),
    time(17, 0),
    time(18, 30),
    time(20, 0),
    time(21, 30),
]

HEADERS = {
    "User-Agent": "bsky-tech-journalist/1.0 (+https://github.com/us837/bsky-tech-journalist)"
}


def get_db():
    dsn = DB_URL.strip()
    if not dsn.startswith(("postgres://", "postgresql://")):
        raise ValueError("DATABASE_URL must start with postgresql://")
    return psycopg2.connect(dsn)


def ensure_drafts_schema(conn):
    cur = conn.cursor()
    cur.execute("ALTER TABLE drafts ADD COLUMN IF NOT EXISTS scheduled_for TIMESTAMPTZ")
    conn.commit()


def get_next_queue_slot(conn):
    """
    Finds the next open slot across the 10-slot/day schedule,
    rolling over to subsequent days if a day already has 10 scheduled posts.
    """
    cur = conn.cursor()
    cur.execute(
        """
        SELECT COALESCE(MAX(scheduled_for), NOW())
        FROM drafts
        WHERE status IN ('scheduled', 'posted')
        """
    )
    latest_utc = cur.fetchone()[0]
    if latest_utc.tzinfo is None:
        latest_utc = latest_utc.replace(tzinfo=timezone.utc)

    now_local = datetime.now(timezone.utc).astimezone(LOCAL_TZ)
    cursor_local = max(now_local, latest_utc.astimezone(LOCAL_TZ))

    # Search up to 30 days ahead for the earliest slot strictly after cursor_local
    for day_offset in range(30):
        day_date = (cursor_local + timedelta(days=day_offset)).date()
        for slot_time in DAILY_SLOTS:
            candidate_local = datetime.combine(day_date, slot_time, tzinfo=LOCAL_TZ)
            if candidate_local > cursor_local + timedelta(minutes=2):
                return candidate_local

    # Fallback if 30 days are somehow all packed
    return cursor_local + timedelta(hours=2)


def schedule_on_buffer(text: str, due_local: datetime) -> str:
    due_utc_str = due_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    mutation = """
    mutation CreateScheduledPost($input: CreatePostInput!) {
      createPost(input: $input) {
        ... on PostActionSuccess {
          post {
            id
            dueAt
          }
        }
        ... on MutationError {
          message
        }
      }
    }
    """
    variables = {
        "input": {
            "text": text,
            "channelId": BUFFER_CHANNEL_ID,
            "schedulingType": "automatic",
            "mode": "customScheduled",
            "dueAt": due_utc_str,
        }
    }
    resp = requests.post(
        BUFFER_API_URL,
        headers={
            "Authorization": f"Bearer {BUFFER_TOKEN}",
            "Content-Type": "application/json",
        },
        json={"query": mutation, "variables": variables},
        timeout=15,
    )
    resp.raise_for_status()
    payload = resp.json()

    if payload.get("errors"):
        raise RuntimeError(f"Buffer GraphQL errors: {payload['errors']}")

    result = (payload.get("data") or {}).get("createPost") or {}
    if "post" not in result:
        raise RuntimeError(f"Buffer createPost failed: {result}")

    return result["post"]["id"]


def fetch_rss_feed(feed):
    resp = requests.get(feed["url"], headers=HEADERS, timeout=10)
    resp.raise_for_status()
    parsed = feedparser.parse(resp.text)
    rows = []
    for entry in parsed.entries[:4]:
        url = entry.get("link", "").strip()
        title = entry.get("title", "").strip()
        summary = re.sub("<[^<]+?>", "", entry.get("summary", ""))[:500].strip()
        if url and title:
            rows.append((url, title, summary, feed["name"]))
    return rows


def fetch_bsky_account(handle):
    resp = requests.get(
        "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed",
        params={"actor": handle, "limit": 5, "filter": "posts_no_replies"},
        headers=HEADERS,
        timeout=10,
    )
    resp.raise_for_status()
    rows = []
    for item in resp.json().get("feed", []):
        post = item.get("post", {})
        uri = post.get("uri", "").strip()
        text = post.get("record", {}).get("text", "").strip()
        if uri and len(text) >= 40:
            rows.append((uri, text[:100], text[:500], f"bsky:{handle}"))
    return rows


# 1. COLLECT RSS & BLUESKY POSTS CONCURRENTLY
def collect_news(conn):
    with open("sources.json", "r", encoding="utf-8") as f:
        sources = json.load(f)

    cur = conn.cursor()
    new_count = 0
    collected_rows = []

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {}
        for feed in sources.get("rss_feeds", []):
            futures[pool.submit(fetch_rss_feed, feed)] = f"RSS:{feed['name']}"
        for handle in sources.get("bsky_accounts", []):
            futures[pool.submit(fetch_bsky_account, handle)] = f"Bsky:{handle}"

        for fut in as_completed(futures):
            label = futures[fut]
            try:
                collected_rows.extend(fut.result())
            except Exception as exc:
                print(f"Skipping {label}: {exc}")

    for url, title, summary, source in collected_rows:
        cur.execute(
            """
            INSERT INTO seen_items (url, title, summary, source)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (url) DO NOTHING
            """,
            (url, title, summary, source),
        )
        new_count += cur.rowcount

    conn.commit()
    print(f"Collected {new_count} new items.")


# 2. CHECK TELEGRAM BUTTON CLICKS -> SCHEDULE ON BUFFER
def process_telegram_approvals(conn):
    requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/deleteWebhook", timeout=10)
    resp = requests.get(
        f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates",
        params={"allowed_updates": json.dumps(["callback_query"])},
        timeout=10,
    ).json()

    if not resp.get("ok"):
        raise RuntimeError(f"Telegram getUpdates failed: {resp}")

    updates = resp.get("result", [])
    print(f"Found {len(updates)} pending Telegram callback(s).")
    if not updates:
        return

    cur = conn.cursor()
    max_update_id = 0

    for upd in updates:
        max_update_id = max(max_update_id, upd["update_id"])
        cb = upd.get("callback_query")
        if not cb or str(cb["from"]["id"]) != TG_CHAT_ID:
            continue

        action, draft_id_str = cb["data"].split(":")
        draft_id = int(draft_id_str)
        msg_id = cb["message"]["message_id"]

        cur.execute("SELECT content, status FROM drafts WHERE id = %s", (draft_id,))
        row = cur.fetchone()
        if not row or row[1] != "pending":
            continue

        content = row[0]

        if action == "approve":
            due_local = get_next_queue_slot(conn)
            due_utc = due_local.astimezone(timezone.utc)
            schedule_on_buffer(content, due_local)
            cur.execute(
                """
                UPDATE drafts
                SET status = 'scheduled', scheduled_for = %s
                WHERE id = %s
                """,
                (due_utc, draft_id),
            )
            slot_label = due_local.strftime("%d %b %Y, %I:%M %p %Z")
            status_label = f"📅 SCHEDULED ON BUFFER ({slot_label})"
        else:
            cur.execute("UPDATE drafts SET status = 'rejected' WHERE id = %s", (draft_id,))
            status_label = "❌ REJECTED"

        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/answerCallbackQuery",
            json={"callback_query_id": cb["id"], "text": status_label[:200]},
            timeout=10,
        )
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/editMessageText",
            json={
                "chat_id": TG_CHAT_ID,
                "message_id": msg_id,
                "text": f"{status_label}\n\n{content}",
            },
            timeout=10,
        )

    conn.commit()
    if max_update_id:
        requests.get(
            f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates",
            params={
                "offset": max_update_id + 1,
                "allowed_updates": json.dumps(["callback_query"]),
            },
            timeout=10,
        )


# 3. SYNTHESIZE & SEND FOR APPROVAL
def maybe_draft_post(conn):
    cur = conn.cursor()

    cur.execute(
        """
        SELECT EXTRACT(EPOCH FROM (NOW() - created_at)) / 3600
        FROM drafts ORDER BY created_at DESC LIMIT 1
        """
    )
    last_draft = cur.fetchone()
    if last_draft and last_draft[0] < POST_INTERVAL_HOURS:
        print(f"Skipping draft: last draft was {last_draft[0]:.1f}h ago.")
        return

    cur.execute(
        """
        SELECT url, title, summary, source FROM seen_items
        WHERE processed = FALSE ORDER BY created_at DESC LIMIT 25
        """
    )
    items = cur.fetchall()
    if len(items) < 3:
        print("Not enough new stories yet to connect dots.")
        return

    cur.execute(
        """
        SELECT content FROM drafts
        WHERE status IN ('scheduled', 'posted')
        ORDER BY id DESC LIMIT 5
        """
    )
    past_posts = [r[0] for r in cur.fetchall()]

    digest = "\n".join([f"- [{s}] {t}: {sm}" for _, t, sm, s in items])
    history = "\n".join([f"- {p}" for p in past_posts]) or "None yet."

    prompt = f"""
You are a sharp, insightful technology journalist and systems engineer specializing in AI, semiconductors, chip design, robotics, machine learning, and programming languages.

Read the latest industry signals below and connect the dots between two or more trends, or extract a non-obvious engineering/industry insight.

STRICT RULES:
1. Write a standalone thought/observation. Do NOT summarize articles like a news anchor.
2. Under 280 characters total (hard ceiling: 295 characters).
3. NO URLs, NO hashtags (#), NO emojis, NO quotation marks around the post.
4. Sound human, analytical, and slightly contrarian or forward-looking.
5. Do not repeat angles from your recent posts.

RECENT POSTS (avoid repeating):
{history}

LATEST SIGNALS:
{digest}
"""

    ai = genai.Client(api_key=GEMINI_KEY)
    response = ai.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(temperature=0.7),
    )

    draft = response.text.strip().strip('"')
    draft = re.sub(r"https?://\S+|#\w+", "", draft).strip()
    if len(draft) > 295:
        draft = draft[:292].rsplit(" ", 1)[0] + "..."

    cur.execute(
        "INSERT INTO drafts (content) VALUES (%s) RETURNING id",
        (draft,),
    )
    draft_id = cur.fetchone()[0]

    urls = [item[0] for item in items]
    cur.execute("UPDATE seen_items SET processed = TRUE WHERE url = ANY(%s)", (urls,))
    conn.commit()

    tg_resp = requests.post(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
        json={
            "chat_id": TG_CHAT_ID,
            "text": f"📝 *New Bluesky Draft* ({len(draft)}/295 chars)\n\n{draft}",
            "parse_mode": "Markdown",
            "reply_markup": {
                "inline_keyboard": [
                    [
                        {"text": "✅ Approve & Queue", "callback_data": f"approve:{draft_id}"},
                        {"text": "❌ Reject", "callback_data": f"reject:{draft_id}"},
                    ]
                ]
            },
        },
        timeout=10,
    ).json()

    if tg_resp.get("ok"):
        cur.execute(
            "UPDATE drafts SET tg_message_id = %s WHERE id = %s",
            (tg_resp["result"]["message_id"], draft_id),
        )
        conn.commit()
        print(f"Sent draft #{draft_id} to Telegram.")
    else:
        raise RuntimeError(f"Telegram sendMessage failed: {tg_resp}")


if __name__ == "__main__":
    conn = get_db()
    try:
        ensure_drafts_schema(conn)
        process_telegram_approvals(conn)
        collect_news(conn)
        maybe_draft_post(conn)
    finally:
        conn.close()
