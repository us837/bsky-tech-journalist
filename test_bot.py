"""Offline tests: no database, Telegram or Gemini access. Run: python -m unittest -v"""

import unittest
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


class TelegramTests(unittest.TestCase):
    def test_callback_format(self):
        with mock.patch.object(bot.requests, "post") as post:
            bot.send_telegram_draft(42, "text")
        (row,) = post.call_args.kwargs["json"]["reply_markup"]["inline_keyboard"]
        self.assertEqual([b["callback_data"] for b in row], ["approve:42", "reject:42"])

    def test_errors_do_not_leak_token(self):
        error = bot.requests.ConnectionError("https://api.telegram.org/botSECRET/x")
        with mock.patch.object(bot.requests, "post", side_effect=error):
            with self.assertRaises(bot.TelegramError) as ctx:
                bot.send_telegram_draft(1, "text")
        self.assertNotIn("SECRET", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
