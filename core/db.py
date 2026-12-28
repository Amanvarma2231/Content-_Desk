"""
content_desk.core.db
======================
Tiny SQLite persistence layer for generated/published posts and website
content-pruning audits, so both the post ledger and audit/optimization state
survive restarts of the Flask or Tkinter app.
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
    writable (some hosting environments lock down the app directory)."""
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
    keywords TEXT DEFAULT '',
    tone TEXT DEFAULT 'informative',
    provider TEXT DEFAULT 'bonsai',
    problem_words TEXT DEFAULT '{}',
    wp_item_id INTEGER DEFAULT 0,
    wp_item_type TEXT DEFAULT '',
    wp_site_url TEXT DEFAULT '',
    status TEXT DEFAULT 'draft',
    published_url TEXT DEFAULT '',
    social_results TEXT DEFAULT '',
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS audit_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    root_url TEXT,
    source_type TEXT DEFAULT 'crawl',
    total_pages INTEGER DEFAULT 0,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS audit_pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER,
    url TEXT,
    title TEXT,
    meta_description TEXT,
    word_count INTEGER DEFAULT 0,
    seo_score INTEGER DEFAULT 0,
    action TEXT DEFAULT 'KEEP',
    confidence INTEGER DEFAULT 0,
    reasoning TEXT DEFAULT '',
    seo_notes TEXT DEFAULT '[]',
    problem_words TEXT DEFAULT '{}',
    original_markdown TEXT DEFAULT '',
    optimized_title TEXT DEFAULT '',
    optimized_meta TEXT DEFAULT '',
    optimized_slug TEXT DEFAULT '',
    optimized_markdown TEXT DEFAULT '',
    optimized_word_count INTEGER DEFAULT 0,
    optimized_score INTEGER DEFAULT 0,
    optimized_notes TEXT DEFAULT '[]',
    duplicate_of_url TEXT DEFAULT '',
    redirect_rule TEXT DEFAULT '',
    pruning_status TEXT DEFAULT 'pending',
    wp_item_id INTEGER DEFAULT 0,
    wp_item_type TEXT DEFAULT '',
    linked_post_id INTEGER DEFAULT 0,
    trending_keywords TEXT DEFAULT '[]',
    updated_at TEXT DEFAULT ''
);
"""

_AUDIT_EXTRA_COLUMNS = {
    "trending_keywords": "TEXT DEFAULT '[]'",
}

_POST_EXTRA_COLUMNS = {
    "keywords": "TEXT DEFAULT ''",
    "tone": "TEXT DEFAULT 'informative'",
    "provider": "TEXT DEFAULT 'bonsai'",
    "problem_words": "TEXT DEFAULT '{}'",
    "wp_item_id": "INTEGER DEFAULT 0",
    "wp_item_type": "TEXT DEFAULT ''",
    "wp_site_url": "TEXT DEFAULT ''",
}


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
        conn.executescript(SCHEMA)
        existing_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(posts)").fetchall()
        }
        for col, col_def in _POST_EXTRA_COLUMNS.items():
            if col not in existing_cols:
                conn.execute(f"ALTER TABLE posts ADD COLUMN {col} {col_def}")
        existing_audit_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(audit_pages)").fetchall()
        }
        for col, col_def in _AUDIT_EXTRA_COLUMNS.items():
            if col not in existing_audit_cols:
                conn.execute(f"ALTER TABLE audit_pages ADD COLUMN {col} {col_def}")


def _safe_json_loads(val, default):
    if not val:
        return default
    if isinstance(val, (dict, list)):
        return val
    try:
        return json.loads(val)
    except (TypeError, ValueError):
        return default


def _row_to_post(row):
    post = dict(row)
    post["seo_notes"] = _safe_json_loads(post.get("seo_notes"), [])
    post["social_results"] = _safe_json_loads(post.get("social_results"), {})
    post["problem_words"] = _safe_json_loads(post.get("problem_words"), {})
    return post


def _row_to_audit_page(row):
    item = dict(row)
    item["seo_notes"] = _safe_json_loads(item.get("seo_notes"), [])
    item["optimized_notes"] = _safe_json_loads(item.get("optimized_notes"), [])
    item["problem_words"] = _safe_json_loads(item.get("problem_words"), {})
    item["trending_keywords"] = _safe_json_loads(item.get("trending_keywords"), [])
    return item


def insert_post(post):
    """Inserts a post dict and returns the assigned integer id."""
    with _connect() as conn:
        cur = conn.execute(
            """INSERT INTO posts
               (topic, source_url, title, meta_description, slug, content_markdown,
                word_count, seo_score, seo_notes, keywords, tone, provider,
                problem_words, wp_item_id, wp_item_type, wp_site_url,
                status, published_url, social_results, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                post.get("topic", ""), post.get("source_url", ""), post.get("title", ""),
                post.get("meta_description", ""), post.get("slug", ""), post.get("content_markdown", ""),
                post.get("word_count", 0), post.get("seo_score", 0),
                json.dumps(post.get("seo_notes", [])),
                post.get("keywords", ""), post.get("tone", "informative"),
                post.get("provider", "bonsai"),
                json.dumps(post.get("problem_words", {})),
                post.get("wp_item_id", 0) or 0,
                post.get("wp_item_type", ""),
                post.get("wp_site_url", ""),
                post.get("status", "draft"),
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
    if "problem_words" in fields:
        fields["problem_words"] = json.dumps(fields["problem_words"])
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


# ----------------------------------------------------------------------
# Audit runs & audited page pruning persistence
# ----------------------------------------------------------------------

def save_audit_run(root_url, pages, source_type="crawl", created_at=""):
    """Persists an audit run and all its page records; returns (run_id, saved_pages)."""
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO audit_runs (root_url, source_type, total_pages, created_at) VALUES (?,?,?,?)",
            (root_url, source_type, len(pages), created_at),
        )
        run_id = cur.lastrowid
        saved = []
        for p in pages:
            pcur = conn.execute(
                """INSERT INTO audit_pages
                   (run_id, url, title, meta_description, word_count, seo_score,
                    action, confidence, reasoning, seo_notes, problem_words,
                    original_markdown, duplicate_of_url, pruning_status,
                    wp_item_id, wp_item_type, trending_keywords, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    run_id, p.get("url", ""), p.get("title", ""),
                    p.get("meta_description", ""), p.get("word_count", 0),
                    p.get("seo_score", 0), p.get("action", "KEEP"),
                    p.get("confidence", 0), p.get("reasoning", ""),
                    json.dumps(p.get("seo_notes", [])),
                    json.dumps(p.get("problem_words", {})),
                    p.get("original_markdown", ""),
                    p.get("duplicate_of_url", ""),
                    p.get("pruning_status", "pending"),
                    p.get("wp_item_id", 0) or 0,
                    p.get("wp_item_type", ""),
                    json.dumps(p.get("trending_keywords", [])),
                    created_at,
                ),
            )
            p_copy = dict(p)
            p_copy["id"] = pcur.lastrowid
            p_copy["run_id"] = run_id
            saved.append(p_copy)
        return run_id, saved


def get_latest_audit():
    """Returns (run_dict, [page_dicts]) for the latest audit run, or (None, [])."""
    with _connect() as conn:
        run_row = conn.execute("SELECT * FROM audit_runs ORDER BY id DESC LIMIT 1").fetchone()
        if not run_row:
            return None, []
        page_rows = conn.execute(
            "SELECT * FROM audit_pages WHERE run_id = ? ORDER BY id ASC",
            (run_row["id"],),
        ).fetchall()
        return dict(run_row), [_row_to_audit_page(r) for r in page_rows]


def get_audit_page(page_id):
    with _connect() as conn:
        row = conn.execute("SELECT * FROM audit_pages WHERE id = ?", (page_id,)).fetchone()
        return _row_to_audit_page(row) if row else None


def get_audit_pages_for_run(run_id):
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM audit_pages WHERE run_id = ? ORDER BY id ASC",
            (run_id,),
        ).fetchall()
        return [_row_to_audit_page(r) for r in rows]


def update_audit_page(page_id, **fields):
    if not fields:
        return
    for key in ("seo_notes", "optimized_notes", "problem_words", "trending_keywords"):
        if key in fields:
            fields[key] = json.dumps(fields[key])
    set_clause = ", ".join(f"{k} = ?" for k in fields)
    values = list(fields.values()) + [page_id]
    with _connect() as conn:
        conn.execute(f"UPDATE audit_pages SET {set_clause} WHERE id = ?", values)
