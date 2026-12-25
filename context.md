# Project Context

_Last updated: 2026-12-25_

## Branches
- Work happens on `stage` only; `main` is updated by pull request.
- GitHub `schedule` events and the Worker's dispatches (`ref: main` by default) run the code on `main`. Changes on `stage` have no effect in production until merged.
- `tg-buffer-webhook/` is gitignored: Worker changes exist only on the local machine and in the Cloudflare deployment.

## Architecture
Rules pick the stories, Gemini writes an opinion and draws an image, and a human approves each post in **Kuffer**, our own dashboard, which publishes it to Bluesky. Telegram and Buffer are no longer used (Buffer's free plan holds only 10 approved posts).

1. **Trigger:** the Cloudflare Worker `tg-buffer-webhook` (cron `0 */2 * * *`) calls GitHub `workflow_dispatch` for `pipeline.yml`. The workflow's own schedule (`30 */6 * * *`) is a fallback. A `concurrency` group prevents overlapping runs.
2. **Collect:** `bot.py` reads RSS feeds and Bluesky accounts into `seen_items` (Neon). Sources are the constants in `bot.py`; `sources.json` is not read. Stories still waiting after `MAX_STORY_AGE_DAYS` (3) are dropped.
3. **Score and deduplicate:** `select_stories()` applies keyword weights, merges same-story titles, adds a bonus for coverage by several publishers, and compares against posts from the last 7 days.
4. **Find a time:** `fetch_kuffer_posts()` reads what is already in Kuffer; `pick_post_time()` returns a random time on the earliest day with room. If every day is full, no text is written.
5. **Write:** `write_opinion_post()` reads the article and asks Gemini (`GEMINI_MODELS`, tried in order; REST, no SDK) for an opinion. Post = opinion + URL, <= 295 characters. Gemini may answer `SKIP`; that story is dropped.
6. **Save:** `create_kuffer_post()` stores it as a draft with its posting time. At most `MAX_DRAFTS_PER_RUN` (5) stories are tried per run.
7. **Illustrate:** `add_missing_images()` draws an image for every upcoming post marked `needed`, soonest first, up to 10 per run: Gemini fills in `IMAGE_PROMPT`, `IMAGE_MODEL` draws it (16:9, 1K), `to_jpeg()` shrinks it.
8. **Approve:** in Kuffer. Only approved posts are published.

Tuning constants (voice, image prompts, models, keywords, `MIN_SCORE`, posting hours, posts per day, days ahead) are at the top of `bot.py`.

## Kuffer (`kuffer/`)
- One Cloudflare Worker: `public/` is the dashboard, `src/index.js` the API and scheduler, `src/bluesky.js` the Bluesky client. A Worker rather than Pages, because Pages cannot run on a timer.
- All posts and images live in one SQLite Durable Object, not in Neon. Its alarm fires at the next posting time, so nothing polls and Neon can sleep.
- The bot signs in with `KUFFER_API_TOKEN` and can only list posts, add drafts and fill in wanted images. Approving, editing and deleting need the dashboard password.
- No double posts: each post gets its Bluesky record key before the first attempt, and a repeat attempt first checks whether that record exists.
- Temporary Bluesky errors are retried after 1, 5, 15, 30 and 60 minutes; then, or on a permanent error, the post shows under Failed.
- Bluesky allows few logins per day, so the session is stored and refreshed.
- Images of posted items are deleted after 30 days, of deleted ones after a day.
- All times in the dashboard are India time.

## Behaviour worth knowing
- Schedule: 10 posts a day, 08:00-22:00 IST, today plus two days. The window is split into 10 slots of 84 minutes with one post each, at least 20 minutes apart. Today only uses times at least 2 hours away.
- Kuffer is the source of truth for free slots: deleting a draft frees its slot, and posts added by hand count toward the 10.
- A story's URL is its post's `key`; sending the same key twice returns the existing post.
- Images cost money: Gemini has no free tier for them (about $0.034 each at 1K on 2026-12-24, so $10-12 a month). The text calls are free. An image error ends the run's image work; the next run tries again.
- `import_from_buffer()` runs once: it copies Buffer drafts into Kuffer and lists posts already approved in Buffer as `in_buffer`, which Buffer still publishes itself. It changes nothing in Buffer. The marker is `buffer_imported` in `bot_state`.
- Gemini or Kuffer timeouts, rate limits and outages only add a warning; stories are retried next run. Permanent errors (such as a bad key) fail the run.
- Titles with different version numbers ("Linux 6.12" / "Linux 6.13") are never merged.
- `drafts` rows in Neon are only a history for deduplication (new rows: `in_kuffer`); they do not follow later changes. `tg_message_id` and `image_status` are unused.

## Secrets
- GitHub Actions: `DATABASE_URL`, `GEMINI_API_KEY`, `KUFFER_URL`, `KUFFER_API_TOKEN`; plus `BUFFER_API_TOKEN` and `BUFFER_BSKY_CHANNEL_ID` until the import has run. The Gemini key's project needs billing enabled.
- Worker `kuffer`: `KUFFER_PASSWORD`, `KUFFER_API_TOKEN` (same value as in GitHub), `BSKY_HANDLE`, `BSKY_APP_PASSWORD`.
- Worker `tg-buffer-webhook`: `GITHUB_PAT` (fine-grained, this repository only, Actions: Read and write). Optional overrides: `GITHUB_REPO`, `GITHUB_WORKFLOW`, `GITHUB_REF`.

## Testing
- `python -m unittest -v` runs `test_bot.py` offline (needs `requirements.txt` installed).
- `cd tg-buffer-webhook && node --test test/worker.node.mjs` tests the Worker offline.
- `cd kuffer && npm install && npm test` runs the real Worker locally against a fake Bluesky.
- On 2026-12-25 the bot also ran against a temporary Postgres and a local Kuffer with Gemini and Buffer simulated, and the dashboard was used in Firefox. Publishing to the real Bluesky and the Buffer import have only been simulated.

## Known Issues
- The Worker's `test/index.spec.js` still expects `Hello World!` and is stale.
- `README.md` still describes an older design.
- `__pycache__/bot.cpython-313.pyc` is tracked in git although `.gitignore` lists the folder.

## Next Steps
1. Deploy `kuffer`, set its secrets and the two new GitHub secrets, then merge `stage` into `main`.
2. After the first run: check the imported drafts, and publish one post with "Post now" as a live check.
3. Once Buffer's approved posts are out: remove the Buffer secrets, `import_from_buffer()` and the Buffer client from `bot.py`.
4. Tune `IMAGE_BRIEF_PROMPT` / `IMAGE_PROMPT` if the images are off.
5. Delete the unused secrets of `tg-buffer-webhook` (everything except `GITHUB_PAT`).
