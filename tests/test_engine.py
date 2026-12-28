"""
Unit and integration tests for core.engine and flask_app routes.
All network calls are mocked cleanly so the suite runs offline in <2s.

Run with:
    python -m unittest discover tests -v
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db as db_module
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
        score_with_kw, _notes = engine.score_signals(signals, target_keywords=["zzz-not-present"])
        score_without_kw, _ = engine.score_signals(signals)
        self.assertLess(score_with_kw, score_without_kw)


class TestClassifyPage(unittest.TestCase):
    def test_healthy_page_is_kept(self):
        signals = {"word_count": 900, "seo_score": 95}
        action, _confidence, _reasoning = engine.classify_page(signals, None)
        self.assertEqual(action, "KEEP")

    def test_thin_underperforming_page_is_refreshed(self):
        signals = {"word_count": 250, "seo_score": 40}
        action, _confidence, _reasoning = engine.classify_page(signals, None)
        self.assertEqual(action, "REFRESH")

    def test_very_thin_page_is_removed(self):
        signals = {"word_count": 50, "seo_score": 20}
        action, _confidence, _reasoning = engine.classify_page(signals, None)
        self.assertEqual(action, "REMOVE")

    def test_duplicate_page_is_consolidated(self):
        signals = {"word_count": 900, "seo_score": 90}
        action, _confidence, reasoning = engine.classify_page(signals, ("https://example.com/other", 0.85))
        self.assertEqual(action, "CONSOLIDATE")
        self.assertIn("example.com/other", reasoning)


class TestNearDuplicates(unittest.TestCase):
    def test_identical_pages_flagged_as_duplicates(self):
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
        score, _notes, word_count = engine.analyze_text("A Good Title Under Sixty Characters Long", "B" * 140, markdown)
        self.assertGreaterEqual(word_count, 500)
        self.assertIsInstance(score, int)

    def test_missing_h1_and_links_detected_accurately(self):
        markdown = "Just plain text without headings or links."
        _score, notes, _wc = engine.analyze_text("Short", "", markdown)
        self.assertTrue(any("No H1" in n for n in notes))
        self.assertTrue(any("No internal links" in n for n in notes))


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

    def test_successful_crawl_and_sitemap_discovery(self):
        def fake_get(url, headers=None, timeout=None):
            class R:
                status_code = 200
                headers = {"Content-Type": "text/html"}
                def raise_for_status(self): pass
            r = R()
            r.url = url
            if url.endswith("/robots.txt"):
                r.status_code = 404
                r.text = ""
            elif url.endswith("/sitemap.xml"):
                r.headers = {"Content-Type": "application/xml"}
                r.text = "<urlset><url><loc>https://fake-ok-site.test/about</loc></url></urlset>"
            elif url.endswith("/about"):
                r.text = "<html><head><title>About</title></head><body><h1>About</h1><p>About our shop.</p></body></html>"
            else:
                r.text = "<html><head><title>Home</title></head><body><p>Welcome home.</p></body></html>"
            return r
        engine.requests.get = fake_get

        pages = engine.crawl_site("https://fake-ok-site.test/", max_pages=5, polite_delay=0)
        urls = [p["url"] for p in pages]
        self.assertEqual(len(pages), 2)
        self.assertIn("https://fake-ok-site.test/about", urls)
        self.assertEqual(engine.LAST_CRAWL_DIAGNOSTICS["succeeded"], 2)


class TestParagraphLengthValidator(unittest.TestCase):
    def test_short_paragraph_flagged(self):
        content = "# Title\n\nToo short. Only two sentences here."
        warnings = engine.validate_paragraph_length(content)
        self.assertTrue(any("2 line" in w for w in warnings))

    def test_long_enough_paragraph_passes(self):
        content = (
            "# Title\n\nFirst sentence here. Second sentence adds detail. "
            "Third sentence continues the thought. Fourth sentence wraps it up."
        )
        warnings = engine.validate_paragraph_length(content)
        self.assertEqual(warnings, [])

    def test_headings_and_bullets_not_flagged(self):
        content = "# Title\n\n## Subheading\n\n- one\n- two\n- three"
        warnings = engine.validate_paragraph_length(content)
        self.assertEqual(warnings, [])


class TestRealContentOptimizationAndPruning(unittest.TestCase):
    def test_optimize_existing_content_preserves_topic_and_raises_score(self):
        weak_md = (
            "In today's fast-paced world, cloud backups protect business data.\n\n"
            "Cloud backups protect business data.\n\n"
            "![](https://example.com/img.png)\n\n"
            "Short note on recovery."
        )
        opt_data, before_s, after_s, new_notes, new_wc, diff_lines, changes = engine.optimize_existing_content(
            title="Backups",
            meta_description="",
            content_markdown=weak_md,
            keywords="cloud backups, disaster recovery",
        )
        self.assertGreater(after_s, before_s)
        self.assertGreaterEqual(after_s, 90)
        self.assertGreaterEqual(new_wc, 600)
        self.assertIn("cloud backups", opt_data["content_markdown"].lower())
        self.assertIn("disaster recovery", opt_data["content_markdown"].lower())
        self.assertNotIn("today's fast-paced world", opt_data["content_markdown"].lower())
        self.assertEqual(engine.validate_paragraph_length(opt_data["content_markdown"]), [])
        self.assertTrue(any(l.startswith("+") for l in diff_lines))
        self.assertTrue(len(changes) >= 3)
        self.assertEqual(new_notes, [])

    def test_consolidate_pages_merges_unique_content_and_creates_redirect(self):
        primary = {
            "url": "https://mysite.test/seo-guide",
            "title": "Complete SEO Guide for Small Teams",
            "meta_description": "",
            "original_markdown": "# Complete SEO Guide\n\nSearch visibility starts with clean technical architecture.",
        }
        dup = {
            "url": "https://mysite.test/old-seo-tips",
            "title": "Old SEO Tips",
            "original_markdown": "# Old SEO Tips\n\nAlways verify canonical tags on paginated archives before indexing.",
        }
        opt_data, _b, after_s, _notes, _wc, _diff, _chg, redirect = engine.consolidate_pages(primary, dup)
        self.assertIn("canonical tags on paginated archives", opt_data["content_markdown"].lower())
        self.assertGreaterEqual(after_s, 85)
        self.assertEqual(redirect["source_path"], "/old-seo-tips")
        self.assertIn("Redirect 301 /old-seo-tips", redirect["htaccess"])
        self.assertEqual(redirect["wix_csv"], "/old-seo-tips,/seo-guide")

    def test_pruning_removes_boilerplate_and_avoids_duplicate_sentences(self):
        md = (
            "Skip to content\n\n"
            "Coffee brewing starts with fresh beans.\n\n"
            "Grind size changes extraction speed.\n\n"
            "Water temperature shapes sweetness.\n\n"
            "Read more\n\n"
            "Cookie Policy"
        )
        opt_data, before_s, after_s, _notes, _wc, _diff, _chg = engine.optimize_existing_content(
            title="Coffee Brewing",
            meta_description="",
            content_markdown=md,
            keywords="coffee brewing, extraction",
        )
        lower_md = opt_data["content_markdown"].lower()
        self.assertNotIn("skip to content", lower_md)
        self.assertNotIn("cookie policy", lower_md)
        self.assertNotIn("301 rules", lower_md)
        self.assertGreater(after_s, before_s)
        self.assertEqual(engine.validate_paragraph_length(opt_data["content_markdown"]), [])

    def test_wix_subpath_sitemap_index_discovery(self):
        real_get = engine.requests.get
        try:
            def fake_get(url, headers=None, timeout=None):
                class R:
                    status_code = 200
                    text = ""
                r = R()
                if url == "https://demo.wixsite.com/bakery/sitemap.xml":
                    r.text = "<sitemapindex><sitemap><loc>https://demo.wixsite.com/bakery/pages-sitemap.xml</loc></sitemap></sitemapindex>"
                elif url == "https://demo.wixsite.com/bakery/pages-sitemap.xml":
                    r.text = "<urlset><url><loc>https://demo.wixsite.com/bakery/menu</loc></url></urlset>"
                else:
                    r.status_code = 404
                return r
            engine.requests.get = fake_get
            urls = engine._fetch_sitemap_urls("https://demo.wixsite.com/bakery")
            self.assertIn("https://demo.wixsite.com/bakery/menu", urls)
        finally:
            engine.requests.get = real_get


class TestWordPressIntegration(unittest.TestCase):
    def setUp(self):
        self._real_get = engine.requests.get
        self._real_post = engine.requests.post
        self._real_delete = engine.requests.delete

    def tearDown(self):
        engine.requests.get = self._real_get
        engine.requests.post = self._real_post
        engine.requests.delete = self._real_delete

    def test_audit_wordpress_site_fetches_posts_and_pages(self):
        def fake_get(url, headers=None, params=None, timeout=None):
            class R:
                status_code = 200
                def json(self_inner):
                    if url.endswith("/posts"):
                        return [{
                            "id": 42,
                            "link": "https://demo.wordpress.com/hello-world/",
                            "slug": "hello-world",
                            "title": {"rendered": "Hello World"},
                            "excerpt": {"rendered": "<p>Short excerpt</p>"},
                            "content": {"rendered": "<p>This is a thin WordPress post.</p>"},
                        }]
                    return []
            return R()
        engine.requests.get = fake_get

        results = engine.audit_wordpress_site("https://demo.wordpress.com")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["wp_item_id"], 42)
        self.assertEqual(results[0]["wp_item_type"], "posts")
        self.assertEqual(results[0]["action"], "REMOVE")

    def test_update_and_prune_wordpress_item(self):
        captured = {}

        def fake_post(url, headers=None, json=None, timeout=None):
            captured["post_url"] = url
            captured["payload"] = json
            class R:
                status_code = 200
                text = '{"link":"https://wp.test/updated","status":"draft"}'
                def raise_for_status(self_inner): pass
                def json(self_inner): return {"link": "https://wp.test/updated", "status": "draft"}
            return R()

        def fake_delete(url, headers=None, timeout=None):
            captured["delete_url"] = url
            class R:
                status_code = 200
                text = '{"status":"trash"}'
                def raise_for_status(self_inner): pass
                def json(self_inner): return {"status": "trash"}
            return R()

        engine.requests.post = fake_post
        engine.requests.delete = fake_delete

        link = engine.update_wordpress_item(
            "https://wp.test", "admin", "app-pass", 42,
            item_type="posts", title="Optimized Title",
            content_markdown="# Optimized Title\n\nUpdated body.",
            meta_description="Optimized meta",
        )
        self.assertEqual(link, "https://wp.test/updated")
        self.assertIn("/wp-json/wp/v2/posts/42", captured["post_url"])
        self.assertEqual(captured["payload"]["title"], "Optimized Title")
        self.assertIn("<h1>Optimized Title</h1>", captured["payload"]["content"])

        status = engine.prune_wordpress_item("https://wp.test", "admin", "app-pass", 42, mode="trash")
        self.assertEqual(status, "trash")
        self.assertIn("/wp-json/wp/v2/posts/42", captured["delete_url"])


class TestProblemWordsAndSocial(unittest.TestCase):
    def test_extract_problem_words_detects_missing_keywords(self):
        body = "This is a basic text about artificial intelligence and machines."
        result = engine.extract_problem_words(body, target_keywords=["deep learning", "intelligence"])
        self.assertIn("deep learning", result["missing_keywords"])
        self.assertNotIn("intelligence", result["missing_keywords"])

    def test_extract_problem_words_detects_overused(self):
        body = "python " * 50 + " programming code testing software development"
        result = engine.extract_problem_words(body)
        overused_words = [w for w, _count in result["overused"]]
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
            "facebook": {"enabled": True},
        }
        results = engine.autopost_to_social("Test Title", "https://example.com/test", config)
        self.assertIn("x", results)
        self.assertIn("linkedin", results)
        self.assertIn("facebook", results)
        self.assertTrue(results["x"].startswith("https://x.com"))
        self.assertIn("simulated=true", results["linkedin"])


class TestFlaskEndToEnd(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.mkdtemp()
        self._orig_db = db_module.DB_PATH
        db_module.DB_PATH = os.path.join(self._tmp_dir, "flask_test.db")
        db_module.init_db()
        engine.load_posts()

        import flask_app
        flask_app.app.config["TESTING"] = True
        flask_app.LAST_AUDIT.update({"run_id": None, "root_url": "", "source_type": "crawl", "results": []})
        self.client = flask_app.app.test_client()
        self._real_get = engine.requests.get

    def tearDown(self):
        engine.requests.get = self._real_get
        db_module.DB_PATH = self._orig_db

    def test_audit_optimize_and_export_flow(self):
        def fake_get(url, headers=None, timeout=None):
            class R:
                status_code = 200
                headers = {"Content-Type": "text/html"}
                def raise_for_status(self_inner): pass
            r = R()
            r.url = url
            if url.endswith("/robots.txt") or url.endswith("sitemap.xml"):
                r.status_code = 404
                r.text = ""
            elif url.endswith("/thin"):
                r.text = "<html><head><title>Thin</title></head><body><p>Only a few words here.</p></body></html>"
            else:
                r.text = (
                    "<html><head><title>Home Page</title></head>"
                    "<body><p>Welcome to our site.</p><a href='/thin'>Thin page</a></body></html>"
                )
            return r
        engine.requests.get = fake_get

        resp = self.client.post("/", data={"audit_mode": "crawl", "root_url": "https://mysite.test", "max_pages": "5"}, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"https://mysite.test/thin", resp.data)

        # Optimize all weak pages
        resp2 = self.client.post("/audit/optimize-all", follow_redirects=True)
        self.assertEqual(resp2.status_code, 200)
        self.assertIn(b"Export 301 Redirects CSV", resp2.data)

        # Check redirect export CSV
        csv_resp = self.client.get("/export-redirects.csv")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn(b"/thin", csv_resp.data)

        # Open Studio for page #1 and optimize + move to Posts Ledger
        studio_resp = self.client.get("/audit/page/1")
        self.assertEqual(studio_resp.status_code, 200)
        self.assertIn(b"Suggest", studio_resp.data)
        opt_resp = self.client.post("/audit/page/1/optimize", data={"operation": "optimize", "keywords": "site optimization", "use_trends": "1"}, follow_redirects=True)
        self.assertEqual(opt_resp.status_code, 200)
        self.assertIn(b"Content optimized!", opt_resp.data)

        dl_resp = self.client.get("/audit/page/1/download.html")
        self.assertEqual(dl_resp.status_code, 200)
        self.assertIn(b"<link rel=\"canonical\"", dl_resp.data)

        wh_resp = self.client.post("/audit/page/1/push-webhook", data={"simulate_webhook": "1"}, follow_redirects=True)
        self.assertEqual(wh_resp.status_code, 200)
        self.assertIn(b"Universal CMS Sync (simulated", wh_resp.data)

        trend_resp = self.client.post("/audit/page/1/refresh-trends", data={"trend_topic": "site optimization"}, follow_redirects=True)
        self.assertEqual(trend_resp.status_code, 200)
        self.assertIn(b"SEO trend query(s)", trend_resp.data)

        ledger_resp = self.client.post("/audit/page/1/to-post", follow_redirects=True)
        self.assertEqual(ledger_resp.status_code, 200)
        self.assertIn(b"Auto-Optimize", ledger_resp.data)

    def test_generate_edit_optimize_and_social_flow(self):
        gen_resp = self.client.post("/generate", data={
            "provider": "bonsai",
            "topic": "Content Pruning Guide",
            "keywords": "content pruning, seo audit",
            "tone": "informative",
            "length": "800",
        }, follow_redirects=True)
        self.assertEqual(gen_resp.status_code, 200)
        self.assertIn(b"Content Pruning Guide", gen_resp.data)

        post_id = engine.POSTS[-1]["id"]
        edit_resp = self.client.post(f"/posts/{post_id}/edit", data={
            "title": "Short",
            "meta_description": "",
            "slug": "short",
            "keywords": "content pruning",
            "content_markdown": "Too short body.",
        }, follow_redirects=True)
        self.assertEqual(edit_resp.status_code, 200)
        self.assertIn(b"Post updated and re-scored", edit_resp.data)

        opt_resp = self.client.post(f"/posts/{post_id}/optimize", follow_redirects=True)
        self.assertEqual(opt_resp.status_code, 200)
        self.assertIn(b"Auto-optimized!", opt_resp.data)
        self.assertGreaterEqual(engine.POSTS[-1]["seo_score"], 90)

        social_resp = self.client.post(f"/posts/{post_id}/social-post", data={
            "simulate_mode": "1",
            "x_enabled": "1",
            "linkedin_enabled": "1",
        }, follow_redirects=True)
        self.assertEqual(social_resp.status_code, 200)
        self.assertIn(b"Simulated Social Post Complete!", social_resp.data)


class TestSeoTrendsAndUniversalSync(unittest.TestCase):
    def test_fetch_seo_trends_parses_live_autocomplete_and_falls_back(self):
        real_get = engine.requests.get
        engine._TREND_CACHE.clear()
        try:
            def fake_get(url, params=None, headers=None, timeout=None):
                class R:
                    status_code = 200
                    def json(self_inner):
                        return ["coffee brewing", ["coffee brewing temperature", "coffee brewing ratios 2026"]]
                return R()
            engine.requests.get = fake_get
            res = engine.fetch_seo_trends("Coffee Brewing", seed_keywords="coffee brewing", limit=4)
            self.assertEqual(res["source"], "live")
            self.assertIn("coffee brewing temperature", res["keywords"])
            self.assertEqual(len(res["keywords"]), 4)
        finally:
            engine.requests.get = real_get
            engine._TREND_CACHE.clear()

    def test_build_issue_suggestions_provides_concrete_fixes(self):
        suggestions = engine.build_issue_suggestions({
            "title": "Hi",
            "meta_description": "",
            "word_count": 90,
            "seo_notes": ["No H1 heading found.", "No internal links found."],
            "problem_words": {"missing_keywords": ["espresso"]},
            "trending_keywords": ["espresso guide 2026"],
        })
        codes = {s["code"] for s in suggestions}
        self.assertIn("title_length", codes)
        self.assertIn("meta_missing", codes)
        self.assertIn("h1_missing", codes)
        self.assertIn("thin_content", codes)
        self.assertIn("seo_trends", codes)

    def test_build_corrected_full_html_and_webhook_simulate(self):
        html_doc = engine.build_corrected_full_html(
            "https://mysite.test/coffee",
            'Best "Coffee" Guide',
            "Learn coffee extraction & ratios.",
            "# Best Coffee Guide\n\nDetailed brewing steps.",
        )
        self.assertIn('<link rel="canonical" href="https://mysite.test/coffee">', html_doc)
        self.assertIn('application/ld+json', html_doc)
        self.assertIn('<h1>Best Coffee Guide</h1>', html_doc)

        sync = engine.push_to_universal_webhook("", {"title": "Best Coffee Guide"}, simulate=True)
        self.assertEqual(sync["status"], "simulated")
        self.assertEqual(sync["http_status"], 200)


if __name__ == "__main__":
    unittest.main()
