# Project Context

_Last updated: 2026-12-24_

## Branches
- Work happens on `stage` only; `main` is updated by pull request.
- GitHub `schedule` events, and the Worker's dispatches (`ref: main` by default), run the code on `main`. Changes on `stage` have no effect in production until merged.
- `tg-buffer-webhook/` is gitignored: Worker changes exist only on the local machine and in the Cloudflare deployment.

## Architecture (no AI API)
1. **Trigger:** the Worker's `scheduled()` handler (cron `*/10 * * * *`) calls GitHub `workflow_dispatch` for `pipeline.yml`. The workflow's own `schedule` (`3,13,23,33,43,53 * * * *`) is a fallback. A `concurrency` group stops overlapping runs from drafting the same stories twice.
2. **Collect:** `bot.py` reads RSS feeds and Bluesky accounts into `seen_items` (Neon). Sources are the constants in `bot.py`; `sources.json` is not read.
3. **Score:** `score_story()` sums keyword weights (title matches count double). Scores <= 0 are filtered at once.
4. **Deduplicate:** `dedupe_stories()` merges same-story titles (Jaccard >= 0.55 or SequenceMatcher >= 0.70) and compares against drafts from the last 3 days. Coverage by several publishers adds a bonus. Stories below `MIN_SCORE` after the bonus are filtered.
5. **Format:** `format_bluesky_post()` builds `[Source] Title`, an optional lead sentence, and the URL, always <= 295 characters.
6. **Queue:** up to `MAX_DRAFTS_PER_RUN` (5) drafts go to Telegram, best score first. The rest stay unprocessed for later runs. There is no pending-count guard and no daily cap.
7. **Review:** the Worker's `fetch()` handler processes the buttons and schedules approved posts in Buffer.

Tuning constants (keywords, `MIN_SCORE`, limits, thresholds) are at the top of `bot.py`.

## Behaviour worth knowing
- Filtered and duplicate items are set to `processed = TRUE`. Duplicates of a story still waiting in the queue are retired only when that story is sent, so it keeps its multi-source bonus.
- Titles with different version numbers ("Linux 6.12" / "Linux 6.13") are never merged.
- Each draft is committed separately. If Telegram fails, that draft is rolled back and retried next run; the run fails only if nothing could be sent.
- `bot.py` sends plain text to Telegram, but the Worker edits messages with `parse_mode: "Markdown"`. An unclosed `_`, `*`, `` ` `` or `[` would make Telegram reject the edit and leave Approve unresponsive. `format_bluesky_post()` avoids this by cleaning the text and, only if still needed, percent-encoding the character in the URL (`_` -> `%5F`, an equivalent link).

## Secrets
- GitHub Actions: `DATABASE_URL`, `TG_BOT_TOKEN`, `TG_CHAT_ID`. (`GEMINI_API_KEY` and the `BUFFER_*` secrets are no longer used by the workflow.)
- Worker: existing secrets plus `GITHUB_PAT` (fine-grained, this repository only, Actions: Read and write). Optional overrides: `GITHUB_REPO`, `GITHUB_WORKFLOW`, `GITHUB_REF`.

## Testing
- `python -m unittest -v` runs `test_bot.py` offline (needs `requirements.txt` installed).
- On 2026-12-24 the pipeline was also run against live feeds and a temporary local Postgres with Telegram stubbed, and `scheduled()` with GitHub stubbed. It has not been run against Neon, Telegram or GitHub's dispatch API.

## Known Issues
- The Worker accepts callbacks only when the sender's ID equals `TG_CHAT_ID`, so group chats do not work.
- The Worker's `test/index.spec.js` still expects `Hello World!` and is stale.
- `README.md` still describes the Gemini design and an older polling flow.
- `__pycache__/bot.cpython-313.pyc` is tracked in git although `.gitignore` lists the folder.

## Next Steps
1. Set `GITHUB_PAT` and deploy the Worker.
2. Merge `stage` into `main`.
3. Check the first run's `[SUMMARY]` line and tune `MIN_SCORE` / keywords. Old unprocessed `seen_items` are also candidates, so the first runs may send older stories.
