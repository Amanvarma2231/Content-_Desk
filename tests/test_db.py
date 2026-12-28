"""
Unit tests for core.db — uses a temporary SQLite file so it never touches
the real content_desk.db used by the running apps.
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db as db_module


class TestDb(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.mkdtemp()
        self._original_path = db_module.DB_PATH
        db_module.DB_PATH = os.path.join(self._tmp_dir, "test.db")
        db_module.init_db()

    def tearDown(self):
        db_module.DB_PATH = self._original_path

    def _sample_post(self):
        return {
            "topic": "Test topic", "source_url": "", "title": "Test Title",
            "meta_description": "A short description.", "slug": "test-title",
            "content_markdown": "# Test Title\n\nSome content.", "word_count": 42,
            "seo_score": 88, "seo_notes": ["note one"],
            "keywords": "seo, pruning", "tone": "informative", "provider": "bonsai",
            "problem_words": {"missing_keywords": []},
            "status": "draft", "published_url": "", "social_results": {},
            "created_at": "2026-08-11 10:00",
        }

    def test_insert_and_get_post(self):
        post_id = db_module.insert_post(self._sample_post())
        self.assertIsInstance(post_id, int)
        stored = db_module.get_post(post_id)
        self.assertEqual(stored["title"], "Test Title")
        self.assertEqual(stored["seo_notes"], ["note one"])
        self.assertEqual(stored["keywords"], "seo, pruning")

    def test_get_all_posts_returns_in_order(self):
        db_module.insert_post(self._sample_post())
        db_module.insert_post(self._sample_post())
        posts = db_module.get_all_posts()
        self.assertEqual(len(posts), 2)
        self.assertLess(posts[0]["id"], posts[1]["id"])

    def test_update_post_persists_changes(self):
        post_id = db_module.insert_post(self._sample_post())
        db_module.update_post(post_id, status="published", published_url="https://example.com/test-title")
        updated = db_module.get_post(post_id)
        self.assertEqual(updated["status"], "published")
        self.assertEqual(updated["published_url"], "https://example.com/test-title")

    def test_max_post_id_on_empty_db(self):
        self.assertEqual(db_module.max_post_id(), 0)

    def test_get_missing_post_returns_none(self):
        self.assertIsNone(db_module.get_post(9999))

    def test_save_and_update_audit_run(self):
        pages = [{
            "url": "https://mysite.test/blog",
            "title": "Blog",
            "meta_description": "",
            "word_count": 120,
            "seo_score": 45,
            "action": "REFRESH",
            "confidence": 80,
            "reasoning": "Thin content",
            "seo_notes": ["Thin content: only 120 words."],
            "problem_words": {},
            "original_markdown": "Short post.",
        }]
        run_id, saved = db_module.save_audit_run("https://mysite.test", pages, source_type="crawl", created_at="2026-12-28")
        self.assertEqual(len(saved), 1)
        page_id = saved[0]["id"]

        db_module.update_audit_page(page_id, optimized_score=94, pruning_status="optimized")
        latest_run, latest_pages = db_module.get_latest_audit()
        self.assertEqual(latest_run["id"], run_id)
        self.assertEqual(latest_pages[0]["optimized_score"], 94)
        self.assertEqual(latest_pages[0]["pruning_status"], "optimized")


if __name__ == "__main__":
    unittest.main()
