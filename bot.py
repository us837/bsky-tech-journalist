import html
import os
import re
from difflib import SequenceMatcher

import feedparser
import psycopg2
import requests

# --- Configuration ---
DATABASE_URL = os.getenv("DATABASE_URL", "")
TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "").strip()

MAX_POST_CHARS = 295  # Bluesky's hard limit is 300 graphemes
MAX_DRAFTS_PER_RUN = 5  # Telegram flood guard; the rest stay queued for the next run
MAX_CANDIDATES = 500  # Newest unprocessed items examined per run

# --- Scoring ---
# A keyword found in the title counts TITLE_MULTIPLIER times; found only in the
# summary it counts once. Items scoring below MIN_SCORE are never drafted.
MIN_SCORE = 4
TITLE_MULTIPLIER = 2
MULTI_SOURCE_BONUS = 2  # Per extra publisher covering the same story...
MAX_MULTI_SOURCE_BONUS = 4  # ...up to this much
RSS_PREFERENCE = 2  # Favours an article over a Bluesky post when picking which duplicate to keep

# Plurals and -d/-ed forms match automatically; spaces also match hyphens.
POSITIVE_KEYWORDS = {
    # Strong engineering signal
    "rust": 3,
    "linux": 3,
    "kernel": 3,
    "postgres": 3,
    "postgresql": 3,
    "compiler": 3,
    "cve": 3,
    "webassembly": 3,
    "wasm": 3,
    "distributed": 3,
    "benchmark": 3,
    "latency": 3,
    "vulnerability": 3,
    "vulnerabilities": 3,
    "zero day": 3,
    # Solid tech signal
    "database": 2,
    "sqlite": 2,
    "security": 2,
    "exploit": 2,
    "malware": 2,
    "gpu": 2,
    "cpu": 2,
    "semiconductor": 2,
    "open source": 2,
    "architecture": 2,
    "performance": 2,
    "api": 2,
    "llm": 2,
    "programming": 2,
    "python": 2,
    # Weak on its own, useful in combination
    "ai": 1,
    "model": 1,
    "release": 1,
    "chip": 1,
    "developer": 1,
    "software": 1,
}

NEGATIVE_KEYWORDS = {
    "deal": -3,
    "discount": -5,
    "promo": -5,
    "promo code": -5,
    "coupon": -5,
    "sponsor": -4,
    "sponsored": -4,
    "podcast": -4,
    "gift guide": -8,
    "buying guide": -8,
    "roundup": -4,
    "giveaway": -8,
}

# --- Deduplication ---
JACCARD_THRESHOLD = 0.55
SEQUENCE_THRESHOLD = 0.70
DEDUP_WINDOW_DAYS = 3  # Compare against drafts created this recently
STOPWORDS = frozenset(
    "a an and are as at be by for from has have in into is it its new now of on or "
    "says that the their this to was will with after over hn show".split()
)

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

# Maps stored source names to a display label. Feeds and Bluesky accounts of one
# publisher share a label, so they do not count as independent coverage.
SOURCE_LABELS = {
    "Bluesky (@techcrunch.com)": "TechCrunch",
    "Bluesky (@theverge.com)": "The Verge",
    "Bluesky (@arstechnica.com)": "Ars Technica",
    "Bluesky (@wired.com)": "WIRED",
    "Bluesky (@404media.co)": "404 Media",
}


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
    text = re.sub(r"<!--.*?-->|</?[a-zA-Z][^>]*>", " ", raw_text or "", flags=re.S)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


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
    print(f"[COLLECT] Fetched {len(candidates)} items, inserted {inserted} new.")
    return inserted


# --- Scoring ---
def _keyword_regex(keyword: str, suffix: str, before: str) -> re.Pattern:
    body = r"[\s-]+".join(re.escape(word) for word in keyword.split())
    return re.compile(rf"(?<!{before}){body}(?:{suffix})?(?!\w)", re.I)


# "-" before a negative keyword blocks a match so "state-sponsored" isn't an ad.
KEYWORD_PATTERNS = [
    (_keyword_regex(kw, "s|es|d|ed", r"\w"), weight)
    for kw, weight in POSITIVE_KEYWORDS.items()
] + [
    (_keyword_regex(kw, "s", r"[\w-]"), weight)
    for kw, weight in NEGATIVE_KEYWORDS.items()
]


def clean_summary(raw_text: str) -> str:
    """Strip markup plus feed boilerplate (hnrss metadata, WordPress footers)."""
    text = clean_html(raw_text)
    text = re.sub(r"(?:Article|Comments) URL:\s*\S+", " ", text)
    text = re.sub(r"(?:^|\s)Points:\s*\d+|# Comments:\s*\d+", " ", text)
    text = re.sub(r"The post .{0,300}? appeared first on .*$", " ", text)
    text = re.sub(r"\s*(?:\[(?:…|\.\.\.)\]|Read more\.*|Continue reading.*)\s*$", "", text)
    return re.sub(r"\s+", " ", text).strip()


def score_story(story: dict) -> int:
    title = clean_html(story["title"])
    summary = clean_summary(story["summary"])
    score = 0
    for pattern, weight in KEYWORD_PATTERNS:
        if pattern.search(title):
            score += weight * TITLE_MULTIPLIER
        elif pattern.search(summary):
            score += weight
    return score


# --- Deduplication ---
def title_tokens(title: str) -> list[str]:
    words = re.findall(r"\d+(?:\.\d+)*|[^\W\d_]+", clean_html(title).lower())
    return [word for word in words if word not in STOPWORDS]


def tokens_match(a: list[str], b: list[str]) -> bool:
    set_a, set_b = set(a), set(b)
    if not set_a or not set_b:
        return False
    # "Linux 6.12 released" and "Linux 6.13 released" are different stories.
    nums_a = {t for t in set_a if t[0].isdigit()}
    nums_b = {t for t in set_b if t[0].isdigit()}
    if nums_a and nums_b and nums_a.isdisjoint(nums_b):
        return False
    jaccard = len(set_a & set_b) / len(set_a | set_b)
    if jaccard >= JACCARD_THRESHOLD:
        return True
    if jaccard < 0.25:  # Too little in common; skip the slow comparison
        return False
    return SequenceMatcher(None, " ".join(a), " ".join(b)).ratio() >= SEQUENCE_THRESHOLD


def titles_match(a: str, b: str) -> bool:
    return tokens_match(title_tokens(a), title_tokens(b))


def source_label(source: str) -> str:
    return SOURCE_LABELS.get(source, source or "Unknown")


def _is_bluesky(story: dict) -> bool:
    return (story["source"] or "").startswith("Bluesky")


def dedupe_stories(stories: list[dict]) -> list[dict]:
    """Collapse same-story items into the best one.

    Expects scored stories. Each returned story lists the ones it replaced under
    "duplicates" and has the multi-source bonus added to its score.
    """
    ranked = sorted(
        stories,
        key=lambda s: s["score"] + (0 if _is_bluesky(s) else RSS_PREFERENCE),
        reverse=True,
    )
    kept: list[tuple[list[str], dict]] = []
    for story in ranked:
        tokens = title_tokens(story["title"])
        for kept_tokens, winner in kept:
            if tokens_match(tokens, kept_tokens):
                winner["duplicates"].append(story)
                break
        else:
            kept.append((tokens, {**story, "duplicates": []}))

    winners = [winner for _, winner in kept]
    for winner in winners:
        publishers = {source_label(s["source"]) for s in [winner, *winner["duplicates"]]}
        winner["score"] += min(
            (len(publishers) - 1) * MULTI_SOURCE_BONUS, MAX_MULTI_SOURCE_BONUS
        )
    return winners


# --- Formatting ---
ABBREVIATION = re.compile(
    r"(?:\b(?:Mr|Mrs|Ms|Dr|Prof|St|Jr|Sr|Inc|Corp|Ltd|Co|vs|No|Gen|Sen|Rep|Gov|"
    r"Jan|Feb|Aug|Sept|Oct|Nov|Dec)|\b[A-Za-z])\.$"
)


def split_sentences(text: str) -> list[str]:
    sentences, start = [], 0
    for match in re.finditer(r"[.!?…][\"'”’)]*\s+(?=[\"'“‘(]?[A-Z0-9])", text):
        chunk = text[start : match.end()].strip()
        if ABBREVIATION.search(chunk):
            continue
        sentences.append(chunk)
        start = match.end()
    tail = text[start:].strip()
    return sentences + [tail] if tail else sentences


def truncate(text: str, limit: int) -> str:
    """Shorten to at most `limit` characters, on a word boundary where possible."""
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    if not text[limit - 1].isspace() and " " in cut[limit // 2 :]:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:-–—.") + "…"


def _strip_links(text: str) -> str:
    """Remove links Bluesky posts embed, including its shortened "site.com/a..." form."""
    text = re.sub(r"https?://\S+|\S+\.\S+/\S*(?:\.\.\.|…)", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _title_and_lead(story: dict) -> tuple[str, str]:
    title = clean_html(story["title"])
    summary = clean_summary(story["summary"])
    if _is_bluesky(story):
        # Stored title is just the post cut at 120 chars; rebuild from the full text.
        sentences = split_sentences(_strip_links(summary))
        title = sentences[0] if sentences else _strip_links(title) or title
        sentences = sentences[1:]
    else:
        # Some feeds open the summary with the headline itself.
        if summary.lower().startswith(title.lower()):
            rest = summary[len(title) :].lstrip(" .:-–—")
            if rest[:1].isupper():
                summary = rest
        sentences = split_sentences(summary)
    for sentence in sentences:
        repeats_title = sentence.lower().startswith(title.lower())
        if len(sentence) >= 25 and not repeats_title and not titles_match(sentence, title):
            return title, sentence
    return title, ""


def _compose(label: str, title: str, lead: str, url: str) -> str:
    headline = f"[{label}] {title}"
    room = MAX_POST_CHARS - len(url) - 1
    if room < len(label) + 23:
        raise ValueError(f"URL too long to fit in a post ({len(url)} chars)")
    lead_room = room - len(headline) - 2
    if lead and lead_room >= min(len(lead), 60):
        return f"{headline}\n\n{truncate(lead, lead_room)}\n{url}"
    return f"{truncate(headline, room)}\n{url}"


def is_markdown_safe(text: str) -> bool:
    """Whether Telegram's legacy Markdown parser accepts this text.

    The Worker re-sends drafts with parse_mode=Markdown, and Telegram rejects the
    whole message (so Approve appears dead) if any entity is left unclosed.
    """
    i = 0
    while i < len(text):
        char = text[i]
        if char == "\\" and text[i + 1 : i + 2] in set("_*`["):
            i += 2
            continue
        if char in "_*`[":
            end = text.find("]" if char == "[" else char, i + 1)
            if end == -1:
                return False
            if char == "[" and text[end + 1 : end + 2] == "(":
                end = text.find(")", end)
                if end == -1:
                    return False
            i = end
        i += 1
    return True


def format_bluesky_post(story: dict) -> str:
    """Build the post: always <= MAX_POST_CHARS and ending in the complete URL.

    Raises ValueError if the URL alone leaves no room for a headline.
    """
    label = source_label(story["source"])
    title, lead = _title_and_lead(story)
    url = story["url"].strip()

    post = _compose(label, title, lead, url)
    if is_markdown_safe(post):
        return post

    # Fall back to edits that keep the Worker's buttons working: first only the
    # text, then percent-encoding in the URL (an equivalent link, RFC 3986).
    scrub = str.maketrans({"_": " ", "*": "", "`": "'", "[": "(", "]": ")"})
    title, lead = title.translate(scrub), lead.translate(scrub)
    post = _compose(label, title, lead, url)
    if is_markdown_safe(post):
        return post
    for char, code in (("_", "%5F"), ("*", "%2A"), ("`", "%60"), ("[", "%5B")):
        url = url.replace(char, code)
    return _compose(label, title, lead, url)


# --- Telegram ---
class TelegramError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


def send_telegram_draft(draft_id: int, content: str) -> int | None:
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TG_CHAT_ID,
        # Plain text: headlines and URLs may contain Markdown special characters.
        "text": f"📝 New Bluesky Draft ({len(content)}/{MAX_POST_CHARS} chars)\n\n{content}",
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
    # Errors are re-raised without the request URL, which contains the bot token.
    try:
        resp = requests.post(url, json=payload, timeout=20)
    except requests.RequestException as exc:
        raise TelegramError(0, type(exc).__name__) from None
    if not resp.ok:
        raise TelegramError(resp.status_code, resp.text[:200])
    return resp.json().get("result", {}).get("message_id")


# --- Queueing ---
def fetch_unprocessed(conn) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT url, title, summary, source
            FROM seen_items
            WHERE processed = FALSE
            ORDER BY created_at DESC
            LIMIT %s
            """,
            (MAX_CANDIDATES,),
        )
        return [
            {"url": r[0], "title": r[1] or "", "summary": r[2] or "", "source": r[3] or ""}
            for r in cur.fetchall()
        ]


def recent_draft_titles(conn) -> list[str]:
    """Headlines of recently drafted stories, whatever their review status."""
    titles, urls = [], []
    with conn.cursor() as cur:
        cur.execute(
            "SELECT content FROM drafts WHERE created_at > NOW() - make_interval(days => %s)",
            (DEDUP_WINDOW_DAYS,),
        )
        for (content,) in cur.fetchall():
            match = re.match(r"\[[^\]]+\] (.+)", content)
            if match:
                titles.append(match.group(1))
            urls.extend(re.findall(r"https?://\S+", content))
        # Drafts from before templating are free-form; find their title by URL.
        if urls:
            cur.execute("SELECT title FROM seen_items WHERE url = ANY(%s)", (urls,))
            titles.extend(row[0] for row in cur.fetchall() if row[0])
    return titles


def mark_processed(conn, stories: list[dict]):
    if stories:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE seen_items SET processed = TRUE WHERE url = ANY(%s)",
                ([s["url"] for s in stories],),
            )


def select_stories(
    stories: list[dict], drafted_titles: list[str]
) -> tuple[list[dict], list[dict], list[dict]]:
    """Split candidates into (ranked stories to draft, already drafted, low-signal)."""
    drafted_tokens = [title_tokens(title) for title in drafted_titles]
    fresh, repeats, filtered = [], [], []
    for story in stories:
        story = {**story, "score": score_story(story)}
        # The multi-source bonus can lift a weak story, but never one with no signal.
        if story["score"] <= 0:
            filtered.append(story)
        elif any(tokens_match(title_tokens(story["title"]), t) for t in drafted_tokens):
            repeats.append(story)
        else:
            fresh.append(story)

    selected = []
    for winner in dedupe_stories(fresh):
        if winner["score"] >= MIN_SCORE:
            selected.append(winner)
        else:
            filtered.extend([winner, *winner["duplicates"]])
    selected.sort(key=lambda s: s["score"], reverse=True)
    return selected, repeats, filtered


def maybe_draft_post(conn) -> dict:
    """Queue the best stories to Telegram. Returns counts for the run summary."""
    candidates = fetch_unprocessed(conn)
    selected, repeats, filtered = select_stories(candidates, recent_draft_titles(conn))
    mark_processed(conn, repeats + filtered)
    conn.commit()

    for story in repeats:
        print(f"[DEDUP] Already drafted: {story['title'][:80]!r}")
    print(
        f"[FILTER] {len(candidates)} candidates: {len(filtered)} low-signal, "
        f"{len(selected)} at or above MIN_SCORE={MIN_SCORE}."
    )

    queued, deduped, dropped = 0, len(repeats), len(filtered)
    for story in selected:
        if queued >= MAX_DRAFTS_PER_RUN:
            break
        # Duplicates are retired together with their winner, so a story still waiting
        # for its turn keeps its multi-source bonus on the next run.
        group = [story, *story["duplicates"]]
        try:
            post_text = format_bluesky_post(story)
        except ValueError as exc:
            print(f"[FILTER] {story['title'][:80]!r}: {exc}")
            mark_processed(conn, group)
            conn.commit()
            dropped += len(group)
            continue

        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO drafts (content, status) VALUES (%s, 'pending') RETURNING id",
                    (post_text,),
                )
                draft_id = cur.fetchone()[0]
                tg_msg_id = send_telegram_draft(draft_id, post_text)
                cur.execute(
                    "UPDATE drafts SET tg_message_id = %s WHERE id = %s",
                    (tg_msg_id, draft_id),
                )
            mark_processed(conn, group)
            conn.commit()
        except TelegramError as exc:
            conn.rollback()  # The story stays unprocessed and is retried next run
            print(f"[TELEGRAM ERROR] {story['title'][:80]!r}: {exc}")
            if exc.status == 400:
                continue  # Specific to this message; the others may still go through
            break

        queued += 1
        deduped += len(story["duplicates"])
        for duplicate in story["duplicates"]:
            print(f"[DEDUP] {duplicate['title'][:80]!r} merged into draft #{draft_id}")
        print(f"[QUEUED] Draft #{draft_id} (score={story['score']}) sent to Telegram.")

    return {
        "queued": queued,
        "deduped": deduped,
        "filtered": dropped,
        "selected": len(selected),
    }


def main():
    missing = [
        name for name in ("DATABASE_URL", "TG_BOT_TOKEN", "TG_CHAT_ID") if not globals()[name]
    ]
    if missing:
        raise SystemExit(f"Missing environment variables: {', '.join(missing)}")

    conn = get_db()
    try:
        ensure_drafts_schema(conn)
        collected = collect_news(conn)
        stats = maybe_draft_post(conn)
    finally:
        conn.close()
    print(
        f"[SUMMARY] collected={collected}, queued={stats['queued']}, "
        f"deduped={stats['deduped']}, filtered={stats['filtered']}"
    )
    # Fail visibly if there was something to send but nothing got through.
    if stats["selected"] and not stats["queued"]:
        raise SystemExit("No drafts could be queued; see errors above.")


if __name__ == "__main__":
    main()
