# Content Desk

Content pruning & SEO optimization tool: crawls a website, audits every page's
on-page SEO, recommends **Keep / Refresh / Consolidate / Remove**, generates
SEO-friendly blog posts with a Hugging Face hosted LLM, publishes them
locally or to WordPress, and can auto-post to X (Twitter), LinkedIn, and
Facebook.

Built with **one shared core** (`core/engine.py`) and **two interfaces** on
top of it, as requested:

- **Flask** — a browser-based dashboard (`flask_app.py`)
- **Tkinter** — a native desktop app (`desktop_app.py`)

Both call the exact same functions, so there's a single implementation of
the actual logic and no duplicated business rules between the two UIs.

## Project structure

```
content_desk/
├── core/
│   ├── __init__.py
│   └── engine.py          # crawling, SEO scoring, pruning, blog generation, publishing, social posting
├── templates/              # Flask HTML templates (Bootstrap)
│   ├── base.html
│   ├── audit.html
│   ├── generate.html
│   ├── posts.html
│   └── post_detail.html
├── flask_app.py             # Flask web app entry point
├── desktop_app.py           # Tkinter desktop app entry point
├── requirements.txt
└── README.md
```

## Setup

```bash
# 1. Create and activate a virtual environment (recommended)
python3 -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate

# 2. Install dependencies
pip install -r requirements.txt

# Tkinter ships with the standard Python installer on Windows/macOS.
# On Debian/Ubuntu Linux you may need it separately:
sudo apt-get install python3-tk
```

## Running

**Flask (web app):**
```bash
python flask_app.py
```
Then open **http://127.0.0.1:5000** in a browser.

**Tkinter (desktop app):**
```bash
python desktop_app.py
```
A native window opens with three tabs: Audit & Prune, Generate Blog, Publish.

## What each feature needs

| Feature | Requirement |
|---|---|
| Site audit / content pruning | Nothing extra — just a public URL |
| Blog generation | A free Hugging Face token → https://huggingface.co/settings/tokens (accept the model's license once on its model page) |
| Publish to WordPress | A WordPress **Application Password** (Users → Profile → Application Passwords) — not your login password |
| Auto-post to X | API Key/Secret + Access Token/Secret from the X Developer Portal |
| Auto-post to LinkedIn | An access token from LinkedIn's OAuth flow |
| Auto-post to Facebook | A Page ID + Page Access Token from Meta's Graph API Explorer |

Nothing is auto-posted unless you explicitly enable that platform's checkbox
and fill in its credentials — everything defaults to off.

## How it maps to the original request

- **Content pruning & optimization** → `core/engine.py: audit_site()` crawls
  the site, scores every page's SEO (`score_signals`), finds near-duplicate
  pages (`find_near_duplicates`), and classifies each page
  (`classify_page`) into Keep / Refresh / Consolidate / Remove.
- **SEO-friendly blogs** → `generate_blog_post()` calls a Hugging Face model
  with a prompt that enforces title length, meta description length,
  keyword placement, and structured Markdown, then `analyze_text()` scores
  the result the same way a live page is scored.
- **Auto-post on social media** → `autopost_to_social()` posts to X,
  LinkedIn, and Facebook once a post is published.
- **Flask + Tkinter** → both front-ends are thin — all the logic above lives
  once, in `core/engine.py`.

## Notes for whoever reviews this

- This was built and code-compiled/tested locally (`python -m py_compile`,
  Flask test client hitting every route) in an environment without outbound
  internet access, so live crawling / Hugging Face generation / WordPress
  publishing could not be exercised end-to-end here — please test those
  against a real site + token before final submission.
- The in-memory `POSTS` list resets when either app restarts. Swap it for a
  real database (SQLite is a one-line change with `sqlite3`) if persistence
  across restarts is needed.

## Running the tests

```bash
python -m unittest discover tests -v
```

26 unit tests cover the pure-logic pieces (no network needed): slug
generation, SEO scoring, page classification (Keep/Refresh/Consolidate/
Remove), near-duplicate detection, JSON extraction from the LLM response,
and the SQLite persistence layer.

## Persistence (SQLite)

Both apps now save every generated/published post to `content_desk.db`
(created automatically on first run) instead of only holding it in memory.
Close the app, reopen it, and the Post Ledger / Posts tab still shows
everything from before.
