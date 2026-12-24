"""Offline tests: no database, Buffer or Gemini access. Run: python -m unittest -v"""

import json
import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone
from unittest import mock

import bot


def story(title, summary="", source="Ars Technica", url="https://example.com/story"):
    return {"title": title, "summary": summary, "source": source, "url": url}


class ScoringTests(unittest.TestCase):
    def test_tech_article_outranks_promo(self):
        tech = bot.score_story(story("Linux kernel patch cuts Postgres latency"))
        promo = bot.score_story(story("Best AI laptop deals: discount roundup"))
        self.assertGreaterEqual(tech, bot.MIN_SCORE)
        self.assertLess(promo, bot.MIN_SCORE)
        self.assertGreater(tech, promo)

    def test_matches_whole_words_only(self):
        self.assertEqual(bot.score_story(story("Paid captains trust rapid ideals")), 0)
        self.assertGreater(bot.score_story(story("Open-source tools")), 0)

    def test_state_sponsored_is_not_an_ad(self):
        self.assertGreaterEqual(
            bot.score_story(story("State-sponsored hackers exploit VPN")), bot.MIN_SCORE
        )

    def test_hn_metadata_is_not_scored(self):
        summary = "Article URL: https://x.com/rust-linux Comments URL: https://y.com Points: 5"
        self.assertEqual(bot.score_story(story("Hello", summary)), 0)


class DedupTests(unittest.TestCase):
    def test_same_story_collapses_with_bonus(self):
        a = story("Critical Linux kernel vulnerability lets attackers gain root", url="https://a.com/1")
        b = story(
            "Linux kernel vulnerability lets attackers gain root access",
            source="Hacker News",
            url="https://b.com/2",
        )
        selected, repeats, filtered = bot.select_stories([a, b], [])
        self.assertEqual((len(selected), repeats, filtered), (1, [], []))
        self.assertEqual(len(selected[0]["duplicates"]), 1)
        self.assertEqual(
            selected[0]["score"], bot.score_story(a) + bot.MULTI_SOURCE_BONUS
        )

    def test_same_publisher_gets_no_bonus_and_article_wins(self):
        post = story("Rust compiler gets faster", source="Bluesky (@techcrunch.com)")
        article = story("Rust compiler gets faster", source="TechCrunch")
        (winner,), _, _ = bot.select_stories([post, article], [])
        self.assertEqual(winner["source"], "TechCrunch")
        self.assertEqual(winner["score"], bot.score_story(article))

    def test_different_versions_and_topics_are_kept(self):
        self.assertFalse(bot.titles_match("Linux 6.12 released", "Linux 6.13 released"))
        self.assertFalse(bot.titles_match("Rust compiler gets faster", "Postgres adds vector index"))

    def test_already_drafted_story_is_not_repeated(self):
        selected, repeats, _ = bot.select_stories(
            [story("Rust compiler gets much faster")], ["Rust compiler gets faster"]
        )
        self.assertEqual((selected, len(repeats)), ([], 1))


class OpinionTests(unittest.TestCase):
    def write(self, *replies, **kwargs):
        with (
            mock.patch.object(bot, "ask_gemini", side_effect=replies) as self.ask,
            mock.patch.object(bot, "fetch_article_text", return_value="Body text."),
        ):
            return bot.write_opinion_post(story("Rust &amp; Linux", "Summary.", **kwargs))

    def test_post_is_the_opinion_plus_url(self):
        self.assertEqual(
            self.write("\u201cThis is a mistake. #Rust deserves better. https://spam.com\u201d "),
            "This is a mistake. Rust deserves better.\n\nhttps://example.com/story",
        )
        prompt = self.ask.call_args.args[0]
        for expected in ("Rust & Linux", "Summary.", "Body text."):
            self.assertIn(expected, prompt)

    def test_length_limit_and_intact_url(self):
        long = "This sentence is a strong opinion about it. " * 20
        for url_len in (30, 100, 190):
            url = "https://example.com/a_b".ljust(url_len, "x")
            post = self.write(long, long, url=url)
            self.assertLessEqual(len(post), 295)
            self.assertTrue(post.endswith("about it.\n\n" + url))

    def test_too_long_draft_is_rewritten(self):
        self.assertTrue(self.write("word " * 100, "Short take.").startswith("Short take."))
        self.assertEqual(self.ask.call_count, 2)

    def test_nothing_to_say(self):
        self.assertIsNone(self.write("SKIP"))
        self.assertIsNone(self.write(""))
        self.assertIsNone(self.write("x" * 400, "x" * 400))
        self.assertIsNone(self.write("Take.", url="https://e.com/" + "x" * 290))

    def test_sentence_split_keeps_abbreviations(self):
        self.assertEqual(
            bot.split_sentences("The U.S. Army agreed. Dr. Lee did not."),
            ["The U.S. Army agreed.", "Dr. Lee did not."],
        )


class GeminiTests(unittest.TestCase):
    def ask(self, body, ok=True):
        resp = mock.Mock(ok=ok, status_code=200 if ok else 429, text="quota")
        resp.json.return_value = body
        with mock.patch.object(bot.requests, "post", return_value=resp):
            return bot.ask_gemini("prompt")

    def test_reads_text_and_ignores_thoughts(self):
        parts = [{"text": "hmm", "thought": True}, {"text": "Take."}]
        self.assertEqual(self.ask({"candidates": [{"content": {"parts": parts}}]}), "Take.")

    def test_blocked_reply_is_empty(self):
        self.assertEqual(self.ask({"promptFeedback": {"blockReason": "SAFETY"}}), "")

    def ask_in_sequence(self, *outcomes):
        results = [
            o if isinstance(o, Exception) else mock.Mock(
                ok=o == 200,
                status_code=o,
                text="",
                json=lambda: {"candidates": [{"content": {"parts": [{"text": "Take."}]}}]},
            )
            for o in outcomes
        ]
        with mock.patch.object(bot.requests, "post", side_effect=results) as self.post:
            return bot.ask_gemini("prompt")

    def test_second_model_takes_over(self):
        for problem in (bot.requests.ReadTimeout(), 429, 503):
            self.assertEqual(self.ask_in_sequence(problem, 200), "Take.")
            self.assertIn(bot.GEMINI_MODELS[1], self.post.call_args.args[0])

    def test_all_models_busy_is_transient(self):
        with self.assertRaises(bot.GeminiError) as ctx:
            self.ask_in_sequence(bot.requests.ReadTimeout(), 429)
        self.assertTrue(ctx.exception.transient)

    def test_bad_key_is_permanent_and_not_retried(self):
        with self.assertRaises(bot.GeminiError) as ctx:
            self.ask_in_sequence(400)
        self.assertFalse(ctx.exception.transient)


IST = bot.TIMEZONE


class ScheduleTests(unittest.TestCase):
    def fill(self, now, taken=()):
        """Keep picking times until the schedule is full."""
        taken = list(taken)
        while (due := bot.pick_post_time(taken, now)) is not None:
            self.assertLess(len(taken), 100)
            taken.append(due)
        return taken

    def test_full_schedule_follows_every_rule(self):
        now = datetime(2026, 12, 25, 3, 0, tzinfo=IST)
        for _ in range(50):
            picked = self.fill(now)
            days = Counter(due.astimezone(IST).date().day for due in picked)
            self.assertEqual(days, {25: 10, 26: 10, 27: 10})
            # Earlier days fill up before later ones.
            self.assertEqual([d.day for d in picked], sorted(d.day for d in picked))
            self.assertTrue(all(8 <= due.hour < 22 for due in picked))
            ordered = sorted(picked)
            gaps = [b - a for a, b in zip(ordered, ordered[1:])]
            self.assertGreaterEqual(min(gaps), timedelta(minutes=20))

    def test_today_leaves_time_to_approve(self):
        now = datetime(2026, 12, 25, 15, 0, tzinfo=IST)
        for _ in range(50):
            today = [d for d in self.fill(now) if d.day == 25]
            self.assertTrue(0 < len(today) < 10)
            self.assertGreaterEqual(min(today), now + timedelta(hours=2))

    def test_late_evening_moves_to_tomorrow(self):
        now = datetime(2026, 12, 25, 21, 0, tzinfo=IST)
        self.assertEqual(bot.pick_post_time([], now).day, 26)

    def test_times_are_random(self):
        now = datetime(2026, 12, 25, 3, 0, tzinfo=IST)
        self.assertGreater(len({bot.pick_post_time([], now) for _ in range(50)}), 10)

    def test_your_own_posts_count_and_utc_dates_convert(self):
        now = datetime(2026, 12, 25, 3, 0, tzinfo=IST)
        # Ten posts at 23:00-23:09 IST: outside the window, but still ten that day.
        own = [datetime(2026, 12, 25, 17, 30 + i, tzinfo=timezone.utc) for i in range(10)]
        self.assertEqual(bot.pick_post_time(own, now).day, 26)


class BufferTests(unittest.TestCase):
    def call(self, function, *args, replies, ok=True, status=200):
        responses = [mock.Mock(ok=ok, status_code=status, text="") for _ in replies]
        for response, reply in zip(responses, replies):
            response.json.return_value = reply
        with mock.patch.object(bot.requests, "post", side_effect=responses) as self.post:
            return function(*args)

    def sent(self, index=0):
        return self.post.call_args_list[index].kwargs["json"]

    DUE = datetime(2026, 12, 25, 14, 37, tzinfo=IST)

    def test_saves_a_draft_with_its_time(self):
        reply = {"data": {"createPost": {"post": {"id": "1", "status": "draft"}}}}
        self.call(bot.create_buffer_draft, "Take.", self.DUE, replies=[reply])
        sent = self.sent()["variables"]["input"]
        self.assertIs(sent["saveToDraft"], True)
        self.assertEqual(sent["dueAt"], "2026-12-25T09:07:00.000Z")
        self.assertEqual(sent["mode"], "customScheduled")

    def test_anything_but_a_draft_is_deleted(self):
        replies = [
            {"data": {"createPost": {"post": {"id": "9", "status": "scheduled"}}}},
            {"data": {"deletePost": {"__typename": "DeletePostSuccess"}}},
        ]
        with self.assertRaises(bot.BufferError):
            self.call(bot.create_buffer_draft, "Take.", self.DUE, replies=replies)
        self.assertIn("deletePost", self.sent(1)["query"])
        self.assertEqual(self.sent(1)["variables"]["input"], {"id": "9"})

    def test_errors_are_classified(self):
        def error(code):
            return {"errors": [{"message": "m", "extensions": {"code": code}}]}

        for kwargs, transient in (
            ({"replies": [error("UNAUTHORIZED")]}, False),
            ({"replies": [error("RATE_LIMIT_EXCEEDED")]}, True),
            ({"replies": [{}], "ok": False, "status": 429}, True),
            ({"replies": [{}], "ok": False, "status": 401}, False),
        ):
            with self.assertRaises(bot.BufferError) as ctx:
                self.call(bot.buffer_request, "q", {}, **kwargs)
            self.assertIs(ctx.exception.transient, transient)

    def test_reads_every_page(self):
        def page(due, more):
            return {
                "data": {
                    "posts": {
                        "edges": [{"node": {"text": "t", "dueAt": due}}],
                        "pageInfo": {"hasNextPage": more, "endCursor": "c"},
                    }
                }
            }

        posts = self.call(
            bot.fetch_buffer_posts,
            "org",
            self.DUE,
            replies=[page("2026-12-25T09:07:00.000Z", True), page("2026-12-26T09:07:00Z", False)],
        )
        self.assertEqual([p["due"].day for p in posts], [25, 26])
        self.assertEqual(posts[0]["due"], self.DUE)
        window = self.sent()["variables"]["input"]["filter"]["dueAt"]
        self.assertEqual(window["start"], "2026-12-24T18:30:00.000Z")
        self.assertEqual(window["end"], "2026-12-27T18:30:00.000Z")


BRIEF = {
    "metaphor": "A narrow bridge",
    "left": "Racks",
    "center": "Bridge",
    "right": "Lattice",
    "labels": ["Grid limit", "Latency", "Cache", "Die"],
    "alt_text": "A bridge between racks and a lattice.",
}


def response(body=None, status=200, text=""):
    resp = mock.Mock(ok=status < 400, status_code=status, text=text)
    resp.json.return_value = body
    return resp


def gemini_reply(*parts):
    return response({"candidates": [{"content": {"parts": list(parts)}}]})


class ImageTests(unittest.TestCase):
    def run_with(self, function, *args, replies):
        with mock.patch.object(bot.requests, "post", side_effect=replies) as self.post:
            return function(*args)

    def test_template_is_filled_and_image_returned(self):
        image = {"inlineData": {"mimeType": "image/png", "data": "aGk="}}
        result = self.run_with(
            bot.generate_image,
            "Take. https://example.com/x",
            replies=[gemini_reply({"text": json.dumps(BRIEF)}), gemini_reply({"text": "ok"}, image)],
        )
        self.assertEqual(result, (b"hi", "image/png", BRIEF["alt_text"]))
        brief_body, image_body = [c.kwargs["json"] for c in self.post.call_args_list]
        self.assertNotIn("example.com", brief_body["contents"][0]["parts"][0]["text"])
        prompt = image_body["contents"][0]["parts"][0]["text"]
        for expected in ("core tension: A narrow bridge", "Source: Racks", '"GRID LIMIT"', "#080C14"):
            self.assertIn(expected, prompt)
        self.assertNotRegex(prompt, r"\{\w+\}|\[(INSERT|DESCRIBE|LABEL)")

    def test_declined_image_is_none(self):
        replies = [gemini_reply({"text": json.dumps(BRIEF)}), response({"candidates": []})]
        self.assertIsNone(self.run_with(bot.generate_image, "Take.", replies=replies))

    def test_billing_hint(self):
        replies = [gemini_reply({"text": json.dumps(BRIEF)}), response(status=429, text="quota")]
        with self.assertRaisesRegex(bot.GeminiError, "billing"):
            self.run_with(bot.generate_image, "Take.", replies=replies)

    def test_upload_follows_buffers_protocol(self):
        asset_id = self.run_with(
            bot.upload_image, "org1", b"12345", "image/png", replies=[response({"id": "a1"}, 201)]
        )
        self.assertEqual(asset_id, "a1")
        headers = self.post.call_args.kwargs["headers"]
        self.assertEqual(headers["Upload-Length"], "5")
        self.assertEqual(
            headers["Upload-Metadata"], "filename aW1hZ2UucG5n,organizationId b3JnMQ=="
        )

    def test_missing_upload_permission_is_explained(self):
        denied = response(status=403, text='{"error": "insufficient_scope"}')
        with self.assertRaisesRegex(bot.BufferError, "assets:write") as ctx:
            self.run_with(bot.upload_image, "org1", b"1", "image/png", replies=[denied])
        self.assertFalse(ctx.exception.transient)

    def edit(self, before, after):
        with mock.patch.object(
            bot,
            "buffer_request",
            side_effect=[{"post": before}, *({"editPost": {"post": a}} for a in after)],
        ) as self.request:
            bot.add_image_to_post("p1", {"image": {"id": "a1"}})
        return [c.args[1]["input"] for c in self.request.call_args_list[1:]]

    def test_scheduled_post_stays_scheduled(self):
        state = {"status": "scheduled", "dueAt": "T", "assets": []}
        (sent,) = self.edit(state, [state])
        self.assertEqual(sent, {"id": "p1", "assets": [{"image": {"id": "a1"}}]})

    def test_draft_stays_draft(self):
        state = {"status": "draft", "dueAt": "T", "assets": []}
        (sent,) = self.edit(state, [state])
        self.assertIs(sent["saveToDraft"], True)

    def test_post_with_image_or_already_sent_is_left_alone(self):
        for status, assets in (("draft", [{"id": "own"}]), ("sent", [])):
            self.assertEqual(self.edit({"status": status, "dueAt": "T", "assets": assets}, []), [])

    def test_accidental_approval_is_undone(self):
        draft = {"status": "draft", "dueAt": "T", "assets": []}
        with self.assertRaisesRegex(bot.BufferError, "set back"):
            self.edit(draft, [{"status": "scheduled", "dueAt": "T"}, draft])


if __name__ == "__main__":
    unittest.main()
