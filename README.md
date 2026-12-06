<div align="center">

# 🤖 Bluesky Tech Journalist Agent

**An autonomous, $0-cost AI journalist that synthesizes engineering & semiconductor signals and publishes human-approved insights to Bluesky.**

[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Google Gemini](https://img.shields.io/badge/Gemini-3.5_Flash_Lite-8E75B2?style=for-the-badge&logo=googlegemini&logoColor=white)](https://ai.google.dev/)
[![PostgreSQL](https://img.shields.io/badge/Neon-PostgreSQL-336791?style=for-the-badge&logo=postgresql&logoColor=white)](https://neon.tech/)
[![GitHub Actions](https://img.shields.io/badge/GitHub_Actions-Serverless_Cron-2088FF?style=for-the-badge&logo=githubactions&logoColor=white)](https://github.com/features/actions)
[![Bluesky](https://img.shields.io/badge/Bluesky-AT_Protocol-0285FF?style=for-the-badge&logo=bluesky&logoColor=white)](https://bsky.app/)
[![Telegram](https://img.shields.io/badge/Telegram-Human_in_the_Loop-26A5E4?style=for-the-badge&logo=telegram&logoColor=white)](https://core.telegram.org/bots/api)

</div>

---

## ✨ Overview

**Bluesky Tech Journalist** is a lightweight, serverless AI pipeline designed to act like an analytical systems engineer and technology journalist. Instead of blindly reposting headlines or spamming links, it monitors high-signal RSS feeds and Bluesky thought leaders, connects dots across trends in **AI, semiconductors, robotics, and systems programming**, and sends concise drafts (<295 characters) to your **Telegram** for one-tap approval before publishing to **Bluesky**.

### 🎯 Key Features
* **💸 $0 Infrastructure Cost:** Runs entirely on GitHub Actions free tier, Neon Serverless PostgreSQL, and Gemini's free tier.
* **⚡ Concurrent Signal Ingestion:** Fetches 19+ curated technical RSS feeds and Bluesky public feeds in parallel via `ThreadPoolExecutor` with strict timeouts.
* **🧠 Cross-Trend Synthesis:** Powered by `gemini-3.5-flash-lite` with anti-repetition memory (checks past posted drafts) and strict style guardrails (no URLs, no hashtags, no clickbait).
* **🛡️ Human-in-the-Loop Approval:** Every draft is sent to your private Telegram chat with **✅ Approve & Post** and **❌ Reject** inline buttons—nothing goes public without your sign-off.
* **🗄️ Stateful Deduplication:** Uses PostgreSQL (`ON CONFLICT DO NOTHING`) to track seen articles, processed batches, and draft lifecycles cleanly across stateless runner wake-ups.

---

## 🏗️ System Architecture

```mermaid
flowchart LR
    A[📡 RSS Feeds & Bluesky Accounts] -->|Concurrent Fetch| B(🐍 bot.py on GitHub Actions)
    B -->|Deduplicate & Store| C[(🐘 Neon PostgreSQL)]
    C -->|Unprocessed Signals + History| D[✨ Gemini 3.5 Flash Lite]
    D -->|Draft < 295 chars| E[📲 Telegram Bot API]
    E -->|Tap Approve / Reject| B
    B -->|Publish Approved Post| F[🦋 Bluesky PDS]
```

### ⏱️ Execution Lifecycle
1. **Approval Check (`process_telegram_approvals`):** Polls Telegram `callback_query` updates. Approved drafts are immediately published to Bluesky via `atproto`, and the Telegram message updates to `✅ POSTED TO BLUESKY`.
2. **News Collection (`collect_news`):** Concurrently fetches the latest entries from `sources.json` (both RSS/Atom XML feeds and public Bluesky author feeds) and inserts new items into Neon.
3. **Draft Synthesis (`maybe_draft_post`):** If at least `3 hours` have elapsed since the last draft and ≥3 new signals exist, Gemini synthesizes a standalone observation and dispatches it to Telegram for review.

---

## 📂 Repository Structure

```text
bsky-tech-journalist/
├── .github/
│   └── workflows/
│       └── pipeline.yml      # Scheduled cron & manual dispatch workflow
├── bot.py                    # Core ingestion, Gemini synthesis, Telegram & Bluesky logic
├── sources.json              # Curated list of technical RSS feeds & Bluesky handles
├── requirements.txt          # Python dependencies
└── README.md                 # Project documentation
```

---

## 🚀 Quick Setup Guide

### 1️⃣ Prerequisites
Create free accounts and grab credentials for:
* **Neon PostgreSQL:** Create a project and copy your `postgresql://...` connection URI.
* **Google AI Studio:** Generate a `GEMINI_API_KEY`.
* **Telegram:** Create a bot via `@BotFather` (`TG_BOT_TOKEN`), start a chat with it, and grab your numeric user ID (`TG_CHAT_ID`) via `@userinfobot`.
* **Bluesky:** Generate an App Password under **Settings → Privacy and Security → App Passwords** (`BSKY_HANDLE` and `BSKY_APP_PASSWORD`).

### 2️⃣ Database Schema (Neon SQL Editor)
Run the following SQL once in your Neon project to initialize the state tables:

```sql
CREATE TABLE IF NOT EXISTS seen_items (
    url TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    summary TEXT,
    source TEXT,
    processed BOOLEAN DEFAULT FALSE,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS drafts (
    id SERIAL PRIMARY KEY,
    content TEXT NOT NULL,
    status TEXT DEFAULT 'pending', -- 'pending' | 'posted' | 'rejected'
    tg_message_id BIGINT,
    created_at TIMESTAMPTZ DEFAULT NOW()
);
```

### 3️⃣ Configure GitHub Repository Secrets
Navigate to **Settings → Secrets and variables → Actions → Repository secrets** and add:

| Secret Name | Description | Example |
| :--- | :--- | :--- |
| `DATABASE_URL` | Full Neon PostgreSQL connection URI | `postgresql://user:pass@ep-xyz.neon.tech/neondb?sslmode=require` |
| `GEMINI_API_KEY` | Google AI Studio API key | `AIzaSy...` |
| `BSKY_HANDLE` | Your Bluesky handle (without `@`) | `yourname.bsky.social` |
| `BSKY_APP_PASSWORD` | Bluesky App Password (not your main password) | `xxxx-xxxx-xxxx-xxxx` |
| `TG_BOT_TOKEN` | Telegram Bot API token from `@BotFather` | `123456789:ABCdef...` |
| `TG_CHAT_ID` | Your personal Telegram numeric chat ID | `987654321` |

### 4️⃣ Run & Verify
1. Go to the **Actions** tab in your repository.
2. Select **Bluesky Tech Journalist Bot** → **Run workflow**.
3. Check your Telegram chat—your first synthesized draft will arrive with **Approve** and **Reject** buttons.
4. Tap **✅ Approve & Post**; on the next scheduled cron run (or manual trigger), it publishes directly to Bluesky.

---

## ⚙️ Customization

* **Posting Cadence:** Adjust `POST_INTERVAL_HOURS = 3` at the top of `bot.py` to control how frequently new drafts are generated.
* **Sources (`sources.json`):** Add or remove RSS/Atom endpoints under `"rss_feeds"` or Bluesky handles under `"bsky_accounts"`.
* **Journalist Voice:** Edit the `prompt` block inside `maybe_draft_post()` in `bot.py` to tune tone, focus domains, or character limits.

---

## 📄 License

This project is open-source and available under the [MIT License](LICENSE).