import os
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import feedparser
import psycopg2
import requests
from google import genai
from google.genai import types

# --- Configuration ---
DATABASE_URL = os.environ["DATABASE_URL"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
TG_BOT_TOKEN = os.environ["TG_BOT_TOKEN"]
TG_CHAT_ID = os.environ["TG_CHAT_ID"].strip()

TIMEZONE = ZoneInfo(os.getenv("SCHEDULE_TIMEZONE", "Asia/Kolkata"))
MAX_DAILY_DRAFTS = int(os.getenv("MAX_DAILY_DRAFTS", "10"))
MAX_POST_CHARS = 295

RSS_FEEDS = [
    ("Hacker News", "https://hnrss.org/frontpage"),
    ("TechCrunch", "https://techcrunch.com/feed/"),
    ("The Verge", "https://www.theverge.com/rss/index.xml"),
    ("Ars Technica", "https://feeds.arstechnica.com/arstechnica/index"),
    ("MIT Tech Review", "https://www.technologyreview.com/feed/"),
]

BSKY_ACCOUNTS = [
    "techcrunch.com",
    "theverge.com",
    "arstechnica.com",
    "wired.com",
    "404media.co",
]


def get_db():
    return psycopg2.connect(DATABASE_URL)


def ensure_drafts_schema(conn):
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS seen_items (
                url TEXT PRIMARY KEY,
                title TEXT,
                summary TEXT,
                source TEXT,
                processed BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT NOW()
            );
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS drafts (
                id SERIAL PRIMARY KEY,
                content TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                tg_message_id BIGINT,
                scheduled_for TIMESTAMPTZ,
                created_at TIMESTAMP DEFAULT NOW()
            );
            """
        )
        cur.execute(
            """
            ALTER TABLE drafts
            ADD COLUMN IF NOT EXISTS scheduled_for TIMESTAMPTZ;
            """
        )
    conn.commit()


def clean_html(raw_text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw_text or "")
    return re.sub(r"\s+", " ", text).strip()


def fetch_rss_items(limit_per_feed: int = 8) -> list[dict]:
    items = []
    for source_name, feed_url in RSS_FEEDS:
        try:
            parsed = feedparser.parse(feed_url)
            for entry in parsed.entries[:limit_per_feed]:
                url = (entry.get("link") or "").strip()
                title = clean_html(entry.get("title") or "")
                summary = clean_html(
                    entry.get("summary") or entry.get("description") or ""
                )[:600]
                if url and title:
                    items.append(
                        {
                            "url": url,
                            "title": title,
                            "summary": summary,
                            "source": source_name,
                        }
                    )
        except Exception as exc:
            print(f"[RSS WARN] {source_name}: {exc}")
    return items


def fetch_bsky_account(actor: str, limit: int = 5) -> list[dict]:
    endpoint = "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed"
    items = []
    try:
        resp = requests.get(
            endpoint,
            params={"actor": actor, "limit": limit, "filter": "posts_no_replies"},
            timeout=15,
        )
        resp.raise_for_status()
        feed = resp.json().get("feed", [])
        for entry in feed:
            post = entry.get("post", {})
            record = post.get("record", {})
            text = (record.get("text") or "").strip()
            uri = post.get("uri", "")
            if not text or not uri:
                continue
            rkey = uri.split("/")[-1]
            web_url = f"https://bsky.app/profile/{actor}/post/{rkey}"
            items.append(
                {
                    "url": web_url,
                    "title": text[:120],
                    "summary": text[:600],
                    "source": f"Bluesky (@{actor})",
                }
            )
    except Exception as exc:
        print(f"[BSKY WARN] {actor}: {exc}")
    return items


def collect_news(conn) -> int:
    candidates = fetch_rss_items()
    for actor in BSKY_ACCOUNTS:
        candidates.extend(fetch_bsky_account(actor))

    inserted = 0
    with conn.cursor() as cur:
        for item in candidates:
            cur.execute(
                """
                INSERT INTO seen_items (url, title, summary, source)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (url) DO NOTHING
                """,
                (item["url"], item["title"], item["summary"], item["source"]),
            )
            inserted += cur.rowcount
    conn.commit()
    print(f"[COLLECT] Inserted {inserted} new items.")
    return inserted


def drafts_created_today(conn) -> int:
    now_local = datetime.now(TIMEZONE)
    start_of_day_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    start_of_day_utc = start_of_day_local.astimezone(timezone.utc).replace(tzinfo=None)

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT COUNT(*)
            FROM drafts
            WHERE created_at >= %s
              AND status != 'rejected'
            """,
            (start_of_day_utc,),
        )
        return cur.fetchone()[0]


def generate_bluesky_post(story: dict) -> str:
    client = genai.Client(api_key=GEMINI_API_KEY)
    prompt = f"""You are a sharp, credible tech journalist writing for Bluesky.
Write a single high-signal post summarizing this story and why it matters.

Rules:
- Strictly under {MAX_POST_CHARS} characters total (including the URL).
- Include the exact source URL at the end: {story['url']}
- No hashtags, no emojis, no clickbait, no "Breaking:" filler.
- Tone: concise, analytical, peer-to-peer tech reporting.
- Output ONLY the final post text.

Source: {story['source']}
Headline: {story['title']}
Summary: {story['summary']}
"""
    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
        config=types.GenerateContentConfig(temperature=0.4),
    )
    post_text = (response.text or "").strip().strip('"')

    # Enforce strict Bluesky character cap while preserving the URL
    if len(post_text) > MAX_POST_CHARS:
        url = story["url"]
        max_body = MAX_POST_CHARS - len(url) - 2
        body = post_text.replace(url, "").strip()[:max_body].rstrip(" ,;:-") + "…"
        post_text = f"{body}\n{url}"

    return post_text


def send_telegram_draft(draft_id: int, content: str) -> int | None:
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TG_CHAT_ID,
        "text": f"📝 *New Bluesky Draft* ({len(content)}/{MAX_POST_CHARS} chars)\n\n{content}",
        "parse_mode": "Markdown",
        "disable_web_page_preview": False,
        "reply_markup": {
            "inline_keyboard": [
                [
                    {"text": "✅ Approve", "callback_data": f"approve:{draft_id}"},
                    {"text": "❌ Reject", "callback_data": f"reject:{draft_id}"},
                ]
            ]
        },
    }
    resp = requests.post(url, json=payload, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    return data.get("result", {}).get("message_id")


def maybe_draft_post(conn):
    today_count = drafts_created_today(conn)
    if today_count >= MAX_DAILY_DRAFTS:
        print(f"[SKIP] Daily draft cap reached ({today_count}/{MAX_DAILY_DRAFTS}).")
        return

    with conn.cursor() as cur:
        # Don't flood Telegram if there are already 3+ unreviewed pending drafts
        cur.execute("SELECT COUNT(*) FROM drafts WHERE status = 'pending'")
        pending_count = cur.fetchone()[0]
        if pending_count >= 3:
            print(f"[SKIP] {pending_count} drafts already awaiting approval in Telegram.")
            return

        cur.execute(
            """
            SELECT url, title, summary, source
            FROM seen_items
            WHERE processed = FALSE
            ORDER BY created_at DESC
            LIMIT 1
            """
        )
        row = cur.fetchone()
        if not row:
            print("[SKIP] No unprocessed stories available.")
            return

        story = {
            "url": row[0],
            "title": row[1],
            "summary": row[2],
            "source": row[3],
        }

        post_text = generate_bluesky_post(story)

        cur.execute(
            """
            INSERT INTO drafts (content, status)
            VALUES (%s, 'pending')
            RETURNING id
            """,
            (post_text,),
        )
        draft_id = cur.fetchone()[0]

        tg_msg_id = send_telegram_draft(draft_id, post_text)
        cur.execute(
            "UPDATE drafts SET tg_message_id = %s WHERE id = %s",
            (tg_msg_id, draft_id),
        )
        cur.execute(
            "UPDATE seen_items SET processed = TRUE WHERE url = %s",
            (story["url"],),
        )
    conn.commit()
    print(f"[DRAFTED] Draft #{draft_id} sent to Telegram.")


if __name__ == "__main__":
    conn = get_db()
    try:
        ensure_drafts_schema(conn)
        collect_news(conn)
        maybe_draft_post(conn)
    finally:
        conn.close()
