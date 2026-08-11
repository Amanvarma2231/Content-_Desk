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
        # Point the module at a fresh temp file for each test so tests
        # never interfere with each other or with a real running app.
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
            "seo_score": 88, "seo_notes": ["note one"], "status": "draft",
            "published_url": "", "social_results": {}, "created_at": "2026-08-11 10:00",
        }

    def test_insert_and_get_post(self):
        post_id = db_module.insert_post(self._sample_post())
        self.assertIsInstance(post_id, int)
        stored = db_module.get_post(post_id)
        self.assertEqual(stored["title"], "Test Title")
        self.assertEqual(stored["seo_notes"], ["note one"])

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


if __name__ == "__main__":
    unittest.main()
