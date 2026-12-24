# Project Context

## Current State & Branches
- `main`, `origin/main`, and local `stage` point to `1064b30`. `origin/stage` is behind at `def721c`; local `stage` is 13 commits ahead of its upstream tracking branch.
- `bot.py` and `.github/workflows/pipeline.yml` are present on `main` and local `stage`.
- `.gitignore` ignores `tg-buffer-webhook`, `__pycache__/`, and `.env`. The worker directory has no nested `.git` folder.
- The working tree was clean after the audit. No application source changes were made during the audit; the bytecode cache touched by compilation was restored.

## Architecture
- `.github/workflows/pipeline.yml` schedules `bot.py` with `*/15 * * * *` and supports `workflow_dispatch`. It installs `requirements.txt` and supplies the required environment variables from repository secrets.
- `bot.py` collects RSS and Bluesky items, stores them in Neon PostgreSQL, uses Gemini to generate a Bluesky-length draft, and sends pending drafts to Telegram with `approve:<id>` and `reject:<id>` buttons. Legacy Telegram polling calls were not found.
- `tg-buffer-webhook` is a Cloudflare Worker that handles Telegram callback queries and schedules approved drafts into Buffer. Its Wrangler config points at `src/index.js`.

## Known Issues & Findings
- GitHub reports the workflow as active. Recent scheduled runs were successful, but appeared only every few hours rather than at the configured 15-minute cadence.
- A green run does not establish that a Telegram message was sent. `maybe_draft_post()` can return early when the daily draft cap (10, Asia/Kolkata) is reached, at least 3 drafts are pending, or no unprocessed stories are available.
- Anonymous GitHub API access provided run and job-step status, but run-log downloads returned HTTP 403. The latest job's setup, dependency installation, and bot steps all reported success; `[SKIP]` output could not be verified.
- Local `DATABASE_URL`, `GEMINI_API_KEY`, `TG_BOT_TOKEN`, and `TG_CHAT_ID` were unavailable. Neon counts and Telegram `getMe` / `getWebhookInfo` were therefore not checked. No credentials or raw secret values were requested or printed.
- `python3 -m py_compile bot.py` passed. Static inspection found no `deleteWebhook` or `getUpdates` calls. Workflow and bot environment names match; the configured Gemini model and RSS feeds are present.
- `node --check tg-buffer-webhook/src/index.js` passed. The initial `npm test` attempt was run at the repository root, where no test script exists. Running `npx vitest run` from the worker directory prompted to install a Vitest version different from the declared one; installation was declined, so tests remain unrun. The existing worker test expects `Hello World!`, while the worker responds `OK`, so that expectation appears stale.
- Initial Telegram callback actions match between `bot.py` and the Worker. The Worker compares the callback sender ID with its configured chat ID; this can ignore callbacks in group chats where sender and chat IDs differ.

## Findings From Your Own Chat History
- The first audit found the pipeline files only on `stage`; current refs now show the files on `main`, with local `stage` at the same commit as `main`. The old default-branch diagnosis is resolved; `origin/stage` is the ref that is now behind.
- No database or Telegram live checks were completed because local environment variables were absent. No bot run was performed, avoiding accidental live draft delivery.
- Wrangler configuration and Worker callback handling were inspected. No obvious Wrangler syntax/configuration issue or initial approve/reject callback mismatch was found.
- No webhook/Worker changes, database edits, or application code edits were made in this session. No-AI drafting has not been implemented.

## Immediate Next Steps
1. Inspect the latest `pipeline.yml` run logs in an authenticated GitHub session. Check for `[SKIP]`, collection counts, `[DRAFTED]`, and delivery/API errors; share only sanitized lines.
2. With credentials available locally and securely, query Neon for total and unprocessed `seen_items`, draft counts by status, and drafts created today in `Asia/Kolkata`. Check Telegram `getMe` and `getWebhookInfo`, reporting only `ok`, whether a webhook URL is configured, `pending_update_count`, and a redacted `last_error_message`.
3. Decide whether pending drafts should continue blocking new drafts at `>= 3`, and whether/how to drain the pending backlog. Confirm the DB counts and latest run skip reason before changing queue behavior.
4. After the queue check, transition to deterministic drafting without an AI API: score and deduplicate candidate stories, then use extractive or template-based formatting. Keep the existing human-review step unless intentionally changed.
