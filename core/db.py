"""
content_desk.core.db
======================
Tiny SQLite persistence layer for generated/published posts, so the post
ledger survives restarts of the Flask or Tkinter app. No ORM — a handful
of plain functions is all this project needs.
"""

import sqlite3
import os
import json
from contextlib import contextmanager

DB_PATH = os.environ.get(
    "DB_PATH",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "content_desk.db"),
)


def _ensure_writable_db_path():
    """Falls back to a temp-dir database if the default location isn't
    writable (some hosting environments lock down the app directory).
    Without this, a single permission issue crashes every request that
    touches the database instead of just degrading gracefully."""
    global DB_PATH
    try:
        test_path = DB_PATH + ".writetest"
        with open(test_path, "w") as f:
            f.write("ok")
        os.remove(test_path)
    except OSError:
        import tempfile
        DB_PATH = os.path.join(tempfile.gettempdir(), "content_desk.db")


_ensure_writable_db_path()

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic TEXT,
    source_url TEXT,
    title TEXT,
    meta_description TEXT,
    slug TEXT,
    content_markdown TEXT,
    word_count INTEGER,
    seo_score INTEGER,
    seo_notes TEXT,
    status TEXT DEFAULT 'draft',
    published_url TEXT DEFAULT '',
    social_results TEXT DEFAULT '',
    created_at TEXT
);
"""


@contextmanager
def _connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with _connect() as conn:
        conn.execute(SCHEMA)


def _row_to_post(row):
    post = dict(row)
    post["seo_notes"] = json.loads(post["seo_notes"]) if post.get("seo_notes") else []
    post["social_results"] = json.loads(post["social_results"]) if post.get("social_results") else {}
    return post


def insert_post(post):
    """Inserts a post dict and returns the assigned integer id."""
    with _connect() as conn:
        cur = conn.execute(
            """INSERT INTO posts
               (topic, source_url, title, meta_description, slug, content_markdown,
                word_count, seo_score, seo_notes, status, published_url, social_results, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                post.get("topic", ""), post.get("source_url", ""), post.get("title", ""),
                post.get("meta_description", ""), post.get("slug", ""), post.get("content_markdown", ""),
                post.get("word_count", 0), post.get("seo_score", 0),
                json.dumps(post.get("seo_notes", [])), post.get("status", "draft"),
                post.get("published_url", ""), json.dumps(post.get("social_results", {})),
                post.get("created_at", ""),
            ),
        )
        return cur.lastrowid


def update_post(post_id, **fields):
    """Updates arbitrary columns on an existing post row."""
    if not fields:
        return
    if "seo_notes" in fields:
        fields["seo_notes"] = json.dumps(fields["seo_notes"])
    if "social_results" in fields:
        fields["social_results"] = json.dumps(fields["social_results"])
    set_clause = ", ".join(f"{k} = ?" for k in fields)
    values = list(fields.values()) + [post_id]
    with _connect() as conn:
        conn.execute(f"UPDATE posts SET {set_clause} WHERE id = ?", values)


def get_all_posts():
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM posts ORDER BY id ASC").fetchall()
        return [_row_to_post(r) for r in rows]


def get_post(post_id):
    with _connect() as conn:
        row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
        return _row_to_post(row) if row else None


def max_post_id():
    with _connect() as conn:
        row = conn.execute("SELECT MAX(id) AS m FROM posts").fetchone()
        return row["m"] or 0
