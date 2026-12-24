"""Offline tests: no database or Telegram access. Run: python -m unittest -v"""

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


class FormatTests(unittest.TestCase):
    def check(self, item):
        post = bot.format_bluesky_post(item)
        self.assertLessEqual(len(post), 295)
        self.assertTrue(bot.is_markdown_safe(post), post)
        return post

    def test_template_and_html_cleanup(self):
        post = self.check(
            story(
                "Rust &amp; Linux",
                "<p>Rust &amp; Linux</p> <b>The U.S. team&#8217;s driver work landed today.</b> More text.",
            )
        )
        self.assertEqual(
            post,
            "[Ars Technica] Rust & Linux\n\n"
            "The U.S. team’s driver work landed today.\nhttps://example.com/story",
        )

    def test_length_limit_and_intact_url(self):
        for title_len in (10, 100, 180, 250, 1000):
            for summary_len in (0, 40, 200, 2000):
                for url_len in (30, 100, 200):
                    url = "https://example.com/".ljust(url_len, "x")
                    for unit in ("word ", "x", "é🚀"):
                        item = story(
                            (unit * title_len)[:title_len],
                            ("Lead " + "text " * summary_len)[:summary_len],
                            url=url,
                        )
                        self.assertTrue(self.check(item).endswith("\n" + url))

    def test_oversized_url_is_refused(self):
        with self.assertRaises(ValueError):
            bot.format_bluesky_post(story("Title", url="https://e.com/" + "x" * 290))

    def test_hn_metadata_never_becomes_the_lead(self):
        post = self.check(
            story(
                "A new compiler",
                "<p>Article URL: https://a.com</p><p>Comments URL: https://b.com</p>"
                "<p>Points: 65</p><p># Comments: 14</p>",
                source="Hacker News",
            )
        )
        self.assertEqual(post, "[Hacker News] A new compiler\nhttps://example.com/story")

    def test_bluesky_post_is_not_repeated(self):
        text = (
            "Researchers found a flaw in a widely used GPU driver. It affects millions of "
            "machines around the world and has no patch yet. www.wired.com/story/gpu..."
        )
        post = self.check(story(text[:120], text, source="Bluesky (@wired.com)"))
        self.assertEqual(
            post,
            "[WIRED] Researchers found a flaw in a widely used GPU driver.\n\n"
            "It affects millions of machines around the world and has no patch yet.\n"
            "https://example.com/story",
        )

    def test_unbalanced_markdown_stays_usable_in_worker(self):
        self.check(story("Fixing malloc_usable size [draft"))
        post = self.check(story("Rust news", url="https://example.com/a_b"))
        self.assertTrue(post.endswith("https://example.com/a%5Fb"))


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
