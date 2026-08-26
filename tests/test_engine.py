"""
Unit tests for core.engine — pure-logic functions only (no live network
calls, no Hugging Face token needed). Run with:

    pytest tests/ -v

or, without pytest installed:

    python -m unittest discover tests
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import engine


class TestSlugify(unittest.TestCase):
    def test_basic_slug(self):
        self.assertEqual(engine._slugify("Hello World!"), "hello-world")

    def test_strips_special_characters(self):
        self.assertEqual(engine._slugify("SEO: The Complete Guide (2026)"), "seo-the-complete-guide-2026")

    def test_empty_falls_back(self):
        self.assertEqual(engine._slugify(""), "post")

    def test_truncates_long_titles(self):
        long_title = "word " * 40
        self.assertLessEqual(len(engine._slugify(long_title)), 80)


class TestScoreSignals(unittest.TestCase):
    def _healthy_signals(self):
        return {
            "title": "A" * 45,
            "meta_description": "B" * 140,
            "h1_count": 1,
            "word_count": 900,
            "images_missing_alt": 0,
            "internal_links": 5,
            "canonical_count": 1,
        }

    def test_healthy_page_scores_high(self):
        score, notes = engine.score_signals(self._healthy_signals())
        self.assertGreaterEqual(score, 90)
        self.assertEqual(notes, [])

    def test_thin_content_penalized(self):
        signals = self._healthy_signals()
        signals["word_count"] = 120
        score, notes = engine.score_signals(signals)
        self.assertLess(score, 90)
        self.assertTrue(any("Thin content" in n for n in notes))

    def test_missing_title_penalized(self):
        signals = self._healthy_signals()
        signals["title"] = ""
        score, notes = engine.score_signals(signals)
        self.assertTrue(any("Missing <title>" in n for n in notes))

    def test_missing_meta_description_penalized(self):
        signals = self._healthy_signals()
        signals["meta_description"] = ""
        score, notes = engine.score_signals(signals)
        self.assertTrue(any("Missing meta description" in n for n in notes))

    def test_no_h1_penalized(self):
        signals = self._healthy_signals()
        signals["h1_count"] = 0
        score, notes = engine.score_signals(signals)
        self.assertTrue(any("No H1" in n for n in notes))

    def test_score_never_negative(self):
        signals = {
            "title": "", "meta_description": "", "h1_count": 0, "word_count": 0,
            "images_missing_alt": 10, "internal_links": 0, "canonical_count": 0,
        }
        score, _ = engine.score_signals(signals)
        self.assertGreaterEqual(score, 0)

    def test_target_keyword_missing_penalized(self):
        signals = self._healthy_signals()
        signals["body_text"] = "this page has nothing to do with the keyword"
        score_with_kw, notes = engine.score_signals(signals, target_keywords=["zzz-not-present"])
        score_without_kw, _ = engine.score_signals(signals)
        self.assertLess(score_with_kw, score_without_kw)


class TestClassifyPage(unittest.TestCase):
    def test_healthy_page_is_kept(self):
        signals = {"word_count": 900, "seo_score": 95}
        action, confidence, reasoning = engine.classify_page(signals, None)
        self.assertEqual(action, "KEEP")

    def test_thin_underperforming_page_is_refreshed(self):
        signals = {"word_count": 250, "seo_score": 40}
        action, confidence, reasoning = engine.classify_page(signals, None)
        self.assertEqual(action, "REFRESH")

    def test_very_thin_page_is_removed(self):
        signals = {"word_count": 50, "seo_score": 20}
        action, confidence, reasoning = engine.classify_page(signals, None)
        self.assertEqual(action, "REMOVE")

    def test_duplicate_page_is_consolidated(self):
        signals = {"word_count": 900, "seo_score": 90}
        action, confidence, reasoning = engine.classify_page(signals, ("https://example.com/other", 0.85))
        self.assertEqual(action, "CONSOLIDATE")
        self.assertIn("example.com/other", reasoning)


class TestNearDuplicates(unittest.TestCase):
    def test_identical_pages_flagged_as_duplicates(self):
        # With 5 pages, the boilerplate cutoff is int(5*0.6)=3 documents, so
        # terms shared by only 2 of the 5 pages (the actual near-duplicate
        # pair) are NOT treated as site-wide boilerplate and stay part of
        # the similarity comparison.
        shared_text = " ".join(["widget quality craftsmanship durable premium"] * 30)
        pages = [
            {"url": "https://a.com/1", "body_text": shared_text},
            {"url": "https://a.com/2", "body_text": shared_text},
            {"url": "https://a.com/3", "body_text": "completely unrelated topic about cooking recipes and food"},
            {"url": "https://a.com/4", "body_text": "another unrelated topic about car engines and mechanics"},
            {"url": "https://a.com/5", "body_text": "yet another unrelated topic about gardening and plants"},
        ]
        duplicates = engine.find_near_duplicates(pages, threshold=0.5)
        self.assertIn("https://a.com/1", duplicates)

    def test_too_few_pages_skips_comparison(self):
        pages = [{"url": "https://a.com/1", "body_text": "text"}, {"url": "https://a.com/2", "body_text": "text"}]
        self.assertEqual(engine.find_near_duplicates(pages), {})


class TestAnalyzeText(unittest.TestCase):
    def test_word_count_matches_markdown_content(self):
        markdown = "# Title\n\n" + " ".join(["word"] * 500)
        score, notes, word_count = engine.analyze_text("A Good Title Under Sixty Characters Long", "B" * 140, markdown)
        self.assertGreaterEqual(word_count, 500)
        self.assertIsInstance(score, int)


class TestExtractJson(unittest.TestCase):
    def test_parses_clean_json(self):
        raw = '{"title": "Hello", "slug": "hello"}'
        data = engine._extract_json(raw)
        self.assertEqual(data["title"], "Hello")

    def test_strips_markdown_fences(self):
        raw = '```json\n{"title": "Hello"}\n```'
        data = engine._extract_json(raw)
        self.assertEqual(data["title"], "Hello")

    def test_raises_on_non_json(self):
        with self.assertRaises(ValueError):
            engine._extract_json("this is not json at all")


class TestCrawlDiagnostics(unittest.TestCase):
    """Covers the fix for the real bug reported by the employer: a blocked
    or unreachable site used to silently return 0 pages with no explanation.
    These tests patch requests.get so no real network call is made."""

    def setUp(self):
        self._real_get = engine.requests.get

    def tearDown(self):
        engine.requests.get = self._real_get

    def test_robots_disallow_raises_clear_error(self):
        def fake_get(url, headers=None, timeout=None):
            class R:
                status_code = 200
                text = "User-agent: *\nDisallow: /\n"
                headers = {"Content-Type": "text/plain"}
                def raise_for_status(self): pass
            return R()
        engine.requests.get = fake_get

        with self.assertRaises(RuntimeError) as ctx:
            engine.audit_site("https://fake-blocked-site.test/")
        self.assertIn("robots.txt", str(ctx.exception))

    def test_unreachable_site_raises_clear_error(self):
        def fake_get(url, headers=None, timeout=None):
            import requests
            raise requests.exceptions.ConnectionError("simulated DNS failure")
        engine.requests.get = fake_get

        with self.assertRaises(RuntimeError) as ctx:
            engine.audit_site("https://fake-unreachable-site.test/")
        self.assertIn("crawl", str(ctx.exception).lower())

    def test_successful_crawl_populates_diagnostics(self):
        call_count = {"n": 0}

        def fake_get(url, headers=None, timeout=None):
            call_count["n"] += 1
            class R:
                status_code = 200
                headers = {"Content-Type": "text/html"}
                def raise_for_status(self): pass
            r = R()
            if url.endswith("/robots.txt"):
                r.status_code = 404
                r.text = ""
            else:
                r.text = "<html><head><title>T</title></head><body>hello world</body></html>"
            return r
        engine.requests.get = fake_get

        pages = engine.crawl_site("https://fake-ok-site.test/", max_pages=3, polite_delay=0)
        self.assertEqual(len(pages), 1)
        self.assertEqual(engine.LAST_CRAWL_DIAGNOSTICS["succeeded"], 1)
        self.assertEqual(engine.LAST_CRAWL_DIAGNOSTICS["errors"], [])


class TestParagraphLengthValidator(unittest.TestCase):
    def test_short_paragraph_flagged(self):
        content = "# Title\n\nToo short. Only two sentences here."
        warnings = engine.validate_paragraph_length(content)
        self.assertTrue(any("2 line" in w for w in warnings))

    def test_long_enough_paragraph_passes(self):
        content = ("# Title\n\nFirst sentence here. Second sentence adds detail. "
                   "Third sentence continues the thought. Fourth sentence wraps it up.")
        warnings = engine.validate_paragraph_length(content)
        self.assertEqual(warnings, [])

    def test_headings_and_bullets_not_flagged(self):
        content = "# Title\n\n## Subheading\n\n- one\n- two\n- three"
        warnings = engine.validate_paragraph_length(content)
        self.assertEqual(warnings, [])


class TestProblemWordsAndSocial(unittest.TestCase):
    def test_extract_problem_words_detects_missing_keywords(self):
        body = "This is a basic text about artificial intelligence and machines."
        result = engine.extract_problem_words(body, target_keywords=["deep learning", "intelligence"])
        self.assertIn("deep learning", result["missing_keywords"])
        self.assertNotIn("intelligence", result["missing_keywords"])

    def test_extract_problem_words_detects_overused(self):
        body = "python " * 50 + " programming code testing software development"
        result = engine.extract_problem_words(body)
        overused_words = [w for w, count in result["overused"]]
        self.assertIn("python", overused_words)

    def test_bonsai_generation_returns_valid_structure(self):
        post = engine.generate_blog_post_bonsai("SEO Automation Strategy", "seo, automation")
        self.assertTrue(bool(post.get("title")))
        self.assertTrue(bool(post.get("meta_description")))
        self.assertTrue(bool(post.get("content_markdown")))
        warnings = engine.validate_paragraph_length(post["content_markdown"])
        self.assertEqual(warnings, [])

    def test_social_simulate_mode(self):
        config = {
            "simulate": True,
            "x": {"enabled": True},
            "linkedin": {"enabled": True},
            "facebook": {"enabled": True}
        }
        results = engine.autopost_to_social("Test Title", "https://example.com/test", config)
        self.assertIn("x", results)
        self.assertIn("linkedin", results)
        self.assertIn("facebook", results)
        self.assertTrue(results["x"].startswith("https://x.com"))
        self.assertTrue("simulated=true" in results["linkedin"])


if __name__ == "__main__":
    unittest.main()

