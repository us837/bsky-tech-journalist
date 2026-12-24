# Project Context

_Last updated: 2026-12-24_

## Branches
- Work happens on `stage` only; `main` is updated by pull request.
- GitHub `schedule` events, and the Worker's dispatches (`ref: main` by default), run the code on `main`. Changes on `stage` have no effect in production until merged.
- `tg-buffer-webhook/` is gitignored: Worker changes exist only on the local machine and in the Cloudflare deployment.

## Architecture (rules pick the stories, Gemini writes the opinion)
1. **Trigger:** the Worker's `scheduled()` handler (cron `*/10 * * * *`) calls GitHub `workflow_dispatch` for `pipeline.yml`. The workflow's own `schedule` (`3,13,23,33,43,53 * * * *`) is a fallback. A `concurrency` group stops overlapping runs from drafting the same stories twice.
2. **Collect:** `bot.py` reads RSS feeds and Bluesky accounts into `seen_items` (Neon). Sources are the constants in `bot.py`; `sources.json` is not read.
3. **Score:** `score_story()` sums keyword weights (title matches count double). Scores <= 0 are filtered at once.
4. **Deduplicate:** `dedupe_stories()` merges same-story titles (Jaccard >= 0.55 or SequenceMatcher >= 0.70) and compares against drafts from the last 3 days. Coverage by several publishers adds a bonus. Stories below `MIN_SCORE` after the bonus are filtered.
5. **Write:** `write_opinion_post()` reads the article text and asks Gemini (`GEMINI_MODELS`, tried in order; REST, no SDK) for an opinion, not a summary. Post = opinion + URL, <= 295 characters. Gemini may answer `SKIP` when there is too little to go on; that story is then dropped. The voice is `JOURNALIST_VOICE`.
6. **Queue:** up to `MAX_DRAFTS_PER_RUN` (5) stories are tried per run, best score first. The rest stay unprocessed for later runs. There is no pending-count guard and no daily cap.
7. **Review:** in Telegram, Approve instantly shows time buttons (Post now, 15 min, 1 hour, 3 hours, next slots, next free slot, other day). One tap on a time schedules in Buffer; there is no confirm step.

Tuning constants (voice, model, keywords, `MIN_SCORE`, limits, thresholds) are at the top of `bot.py`.

## Behaviour worth knowing
- Filtered and duplicate items are set to `processed = TRUE`. Duplicates of a story still waiting in the queue are retired only when that story is sent, so it keeps its multi-source bonus.
- Titles with different version numbers ("Linux 6.12" / "Linux 6.13") are never merged.
- Each draft is committed separately. If Telegram or Gemini fails, the story is retried next run. Gemini timeouts, rate limits and outages only add a warning to the run; permanent errors (such as a bad key) and Telegram errors fail it if nothing was sent.
- Both `bot.py` and the Worker send plain text to Telegram, so special characters in posts or URLs are safe.
- Worker callbacks: `approve`, `back`, `days`, `day:<id>:<offset>` only change the keyboard (no database). `in:<id>:<minutes>`, `at:<id>:<epoch minutes>` and `auto:<id>` schedule. Scheduling first claims the draft (`pending` -> `scheduling`) so a double tap cannot post twice; if Buffer refuses, it returns to `pending` and the error is shown in the message.

## Secrets
- GitHub Actions: `DATABASE_URL`, `GEMINI_API_KEY`, `TG_BOT_TOKEN`, `TG_CHAT_ID`. (The `BUFFER_*` secrets are used only by the Worker.)
- Worker: existing secrets plus `GITHUB_PAT` (fine-grained, this repository only, Actions: Read and write). Optional overrides: `GITHUB_REPO`, `GITHUB_WORKFLOW`, `GITHUB_REF`.

## Testing
- `python -m unittest -v` runs `test_bot.py` offline (needs `requirements.txt` installed).
- `cd tg-buffer-webhook && node --test test/worker.node.mjs` tests the Worker offline.
- On 2026-12-24 the pipeline was also run against live feeds and a temporary local Postgres, with Telegram and Gemini stubbed. The opinion quality has not been checked with a real Gemini key.

## Known Issues
- The Worker accepts callbacks only when the sender's ID equals `TG_CHAT_ID`, so group chats do not work (the tap now shows a "Not authorised" alert).
- The Worker's `test/index.spec.js` still expects `Hello World!` and is stale.
- `README.md` still describes an older Gemini design and an older polling flow.
- `__pycache__/bot.cpython-313.pyc` is tracked in git although `.gitignore` lists the folder.

## Next Steps
1. Merge `stage` into `main` for the Gemini timeout fix (2 of the first 3 opinion runs failed with `ReadTimeout`).
2. Decide what to do with the backlog: 86 stories were waiting on 2026-12-24.
3. Review the first opinion drafts and tune `JOURNALIST_VOICE`, `MIN_SCORE` and the keywords.
