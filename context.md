# Project Context

_Last updated: 2026-12-24_

## Branches
- Work happens on `stage` only; `main` is updated by pull request.
- GitHub `schedule` events and the Worker's dispatches (`ref: main` by default) run the code on `main`. Changes on `stage` have no effect in production until merged.
- `tg-buffer-webhook/` is gitignored: Worker changes exist only on the local machine and in the Cloudflare deployment.

## Architecture
Rules pick the stories, Gemini writes an opinion, Buffer holds the drafts, and a human approves each one in Buffer. Telegram is no longer used.

1. **Trigger:** the Cloudflare Worker's `scheduled()` handler (cron `0 */2 * * *`) calls GitHub `workflow_dispatch` for `pipeline.yml`. The workflow's own schedule (`30 */6 * * *`) is a fallback. A `concurrency` group prevents overlapping runs.
2. **Collect:** `bot.py` reads RSS feeds and Bluesky accounts into `seen_items` (Neon). Sources are the constants in `bot.py`; `sources.json` is not read. Stories still waiting after `MAX_STORY_AGE_DAYS` (3) are dropped.
3. **Score and deduplicate:** `select_stories()` applies keyword weights, merges same-story titles, adds a bonus for coverage by several publishers, and compares against drafts from the last 7 days.
4. **Find a time:** `fetch_buffer_posts()` reads what is already in Buffer; `pick_post_time()` returns a random time on the earliest day with room. If every day is full, the run stops before calling Gemini.
5. **Write:** `write_opinion_post()` reads the article and asks Gemini (`GEMINI_MODELS`, tried in order; REST, no SDK) for an opinion. Post = opinion + URL, <= 295 characters. Gemini may answer `SKIP`; that story is dropped.
6. **Illustrate:** `generate_image()` has Gemini fill in `IMAGE_PROMPT` for the post (metaphor, three elements, four labels, alt text), then draws it with `IMAGE_MODEL` (16:9, 1K). `upload_image()` stores it in Buffer.
7. **Save:** `create_buffer_draft()` stores post and image in Buffer as a draft with its posting time set. At most `MAX_DRAFTS_PER_RUN` (5) stories are tried per run.
8. **Fill in missing images:** `add_missing_images()` gives upcoming posts without one an image, up to 10 per run, soonest first. This covers posts from before images existed and earlier failures.
9. **Approve:** in Buffer's Drafts tab, "Schedule Post" makes it publish at the set time. Without that, it is never published.

Tuning constants (voice, image prompts, models, keywords, `MIN_SCORE`, posting hours, posts per day, days ahead) are at the top of `bot.py`.

## Behaviour worth knowing
- Schedule: 10 posts a day, 08:00-22:00 IST, today plus two days. The window is split into 10 slots of 84 minutes with one post each, at least 20 minutes apart. Today only uses times at least 2 hours away.
- Buffer is the source of truth for free slots: deleting a draft frees its slot, and posts added by hand count toward the 10.
- Every request sets `saveToDraft: true`. If Buffer reports any status other than `draft`, the bot deletes the post and fails the run.
- Buffer's free plan allows 1,000 API requests per 30 days and 10 scheduled (approved) posts per channel; drafts do not count toward the 10. Keep the run frequency low. The Buffer organization ID is cached in `bot_state`.
- Images cost money: Gemini has no free tier for them (about $0.034 each at 1K on 2026-12-24, so $10-12 a month). The text calls are free.
- If an image fails, the post is saved without it and no more images are tried in that run. `drafts.image_status`: NULL = still needs one, `done`, or `none` (the model declined; not retried).
- Adding an image keeps a post's text, time and approval. Scheduled (already approved) posts get one too. Posts that already have an image, or are due within 30 minutes, are left alone. A picture removed by hand is not added again.
- If a run is cut off after Buffer saved a draft, the next run recognises it by its URL instead of adding it again.
- Gemini or Buffer timeouts, rate limits and outages only add a warning; stories are retried next run. Permanent errors (such as a bad key) fail the run.
- Titles with different version numbers ("Linux 6.12" / "Linux 6.13") are never merged.
- `drafts` rows are a history for deduplication: new rows have status `in_buffer`. The `status` does not follow later changes in Buffer. `tg_message_id` is unused.

## Secrets
- GitHub Actions: `DATABASE_URL`, `GEMINI_API_KEY`, `BUFFER_API_TOKEN`, `BUFFER_BSKY_CHANNEL_ID`.
- The Buffer key needs the `assets:write` scope for images; keys created before 2026-12-03 lack it. The Gemini key's project needs billing enabled.
- Worker: `GITHUB_PAT` (fine-grained, this repository only, Actions: Read and write). Optional overrides: `GITHUB_REPO`, `GITHUB_WORKFLOW`, `GITHUB_REF`.

## Testing
- `python -m unittest -v` runs `test_bot.py` offline (needs `requirements.txt` installed).
- `cd tg-buffer-webhook && node --test test/worker.node.mjs` tests the Worker offline.
- On 2026-12-24 the pipeline also ran against a temporary Postgres with Buffer and Gemini simulated, and the Buffer operations were compared with Buffer's published reference. Drafts were confirmed working in the real Buffer account the same day. Image generation, upload and editing have only been simulated.

## Known Issues
- The Worker's `test/index.spec.js` still expects `Hello World!` and is stale.
- `README.md` still describes an older design.
- `__pycache__/bot.cpython-313.pyc` is tracked in git although `.gitignore` lists the folder.

## Next Steps
1. Enable billing for the Gemini key and make sure the Buffer key has `assets:write`.
2. Merge `stage` into `main`, run the workflow once, and check the images in Buffer.
3. Tune `IMAGE_BRIEF_PROMPT` / `IMAGE_PROMPT` if the images are off.
4. Delete the unused Worker secrets (everything except `GITHUB_PAT`).
