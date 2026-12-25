"""Offline tests: no database, Kuffer or Gemini access. Run: python -m unittest -v"""

import io
import json
import unittest
from collections import Counter
from datetime import datetime, timedelta, timezone
from unittest import mock

from PIL import Image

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


DUE = datetime(2026, 12, 25, 14, 37, tzinfo=IST)


def kuffer_post(**changes):
    return {
        "id": 7,
        "key": "k",
        "text": "Take.",
        "status": "draft",
        "dueAt": "2026-12-25T09:07:00.000Z",
        "imageStatus": "needed",
    } | changes


class KufferTests(unittest.TestCase):
    def call(self, function, *args, reply):
        effect = {"side_effect": reply} if isinstance(reply, Exception) else {"return_value": reply}
        with mock.patch.object(bot.requests, "request", **effect) as self.request:
            return function(*args)

    def test_saves_a_draft_with_its_time(self):
        post = self.call(
            bot.create_kuffer_post, "k", "Take.", DUE, reply=response({"post": kuffer_post()}, 201)
        )
        sent = self.request.call_args.kwargs["json"]
        self.assertEqual((sent["status"], sent["imageStatus"]), ("draft", "needed"))
        self.assertEqual(datetime.fromisoformat(sent["dueAt"]), DUE)
        self.assertEqual(post["due"], DUE)

    def test_errors_are_classified(self):
        for reply, transient in (
            (response({"error": "Sign in first"}, 401), False),
            (response({}, 503), True),
            (response({}, 429), True),
            (bot.requests.ConnectionError(), True),
            (response({}, 200), False),  # Some other website answered
        ):
            with self.assertRaises(bot.KufferError) as ctx:
                self.call(bot.kuffer_request, "GET", "posts", reply=reply)
            self.assertIs(ctx.exception.transient, transient)

    def test_post_changed_while_drawing_is_left_alone(self):
        self.assertFalse(self.call(bot.save_image, 7, None, reply=response({}, 409)))
        with self.assertRaises(bot.KufferError):
            self.call(bot.save_image, 7, None, reply=response({}, 500))

    def test_images_go_to_upcoming_posts_that_need_one(self):
        now = datetime.now(timezone.utc)
        posts = [
            kuffer_post(id=i, due=now + timedelta(minutes=minutes), **changes)
            for i, (minutes, changes) in enumerate(
                [
                    (300, {"status": "scheduled"}),
                    (200, {}),
                    (10, {}),
                    (300, {"imageStatus": "done"}),
                    (300, {"imageStatus": "none"}),
                    (300, {"status": "posted"}),
                ]
            )
        ]
        with mock.patch.object(bot, "draw_image", return_value=True) as draw:
            self.assertEqual(bot.add_missing_images(posts), 2)
        self.assertEqual([c.args[0]["id"] for c in draw.call_args_list], [1, 0])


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

    def test_images_are_shrunk_to_the_limit(self):
        noise = Image.effect_noise((1376, 768), 100)
        png = io.BytesIO()
        noise.save(png, "PNG")
        with mock.patch.object(bot, "MAX_IMAGE_BYTES", 200_000):
            data, width, height = bot.to_jpeg(png.getvalue())
        self.assertLessEqual(len(data), 200_000)
        self.assertEqual(Image.open(io.BytesIO(data)).size, (width, height))
        self.assertAlmostEqual(width / height, 1376 / 768, places=1)


if __name__ == "__main__":
    unittest.main()
