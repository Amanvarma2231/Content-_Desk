<p align="center">
  <img src="static/img/logo.svg" width="90" alt="Content Desk logo">
</p>

<h1 align="center">Content Desk</h1>
<p align="center">
  Content pruning, SEO auditing, AI blog generation, and multi-channel publishing — in one tool with two interfaces.
</p>

<p align="center">
  <img alt="Tests" src="https://github.com/Amanvarma2231/Content-_Desk/actions/workflows/tests.yml/badge.svg">
  <img alt="Python" src="https://img.shields.io/badge/python-3.10%2B-blue">
  <img alt="License" src="https://img.shields.io/badge/license-MIT-green">
  <img alt="Interfaces" src="https://img.shields.io/badge/interfaces-Flask%20%7C%20Tkinter-informational">
</p>

---

## What it does

Content Desk crawls a website, scores every page's on-page SEO, and tells you
exactly what to do with it — **Keep, Refresh, Consolidate, or Remove** —
following the standard content-pruning framework used by SEO teams. It can
then write a new, SEO-structured blog post with an AI model, publish it
locally or straight to WordPress, and share it to X, LinkedIn, or Facebook.

Everything above is available through **two independent interfaces built on
one shared engine** — a browser dashboard (Flask) and a native desktop app
(Tkinter) — so there is exactly one implementation of the actual logic and
zero duplicated business rules between the two.

## Features

| | |
|---|---|
| 🔍 **Site audit & content pruning** | Crawls a site, scores each page (title/meta length, H1s, word count, internal links, canonical tags), flags near-duplicate pages by TF-IDF similarity, and recommends Keep / Refresh / Consolidate / Remove with a confidence score and plain-English reasoning — each score's specific issues are listed out individually, not just a bare number |
| ✍️ **AI blog generation** | Writes an SEO-structured post (title, meta description, slug, Markdown body) from a topic and target keywords — humanized writing style (no AI filler phrases), with every paragraph enforced at 4+ lines of real content |
| 🌱 **Token-free generation option** | Optionally use PrismML's open **Bonsai** model locally — no Hugging Face token needed at all, runs fully offline after the first download |
| 🛠️ **SEO auto-optimize** | One click rewrites a draft to specifically fix its own flagged SEO issues, then re-scores it so you see the before/after |
| 📊 **SEO scoring** | The same scoring engine grades both live pages and freshly generated drafts, so you can compare apples to apples |
| 🚀 **Publishing** | Publish to a local HTML/Markdown file, or straight to WordPress via the REST API (Application Password auth) |
| 📣 **Social auto-posting** | Optionally share a published post to X (Twitter), LinkedIn, or Facebook Pages |
| 💾 **Persistence** | Every draft, edit, and publish is saved to a local SQLite database — nothing is lost on restart |
| 📤 **CSV export** | Download any audit as a CSV for sharing or further analysis |
| 🧪 **Tested** | 32 unit tests covering scoring, classification, duplicate detection, paragraph validation, and persistence — run automatically on every push via GitHub Actions |
| 🖥️ **Two interfaces, one engine** | Flask web dashboard and a Tkinter desktop app, both calling the same `core/engine.py` |

## Architecture

```
                     ┌────────────────────┐
                     │   core/engine.py    │   crawling · SEO scoring · pruning
                     │   core/db.py        │   blog generation · publishing
                     └─────────┬──────────┘   social posting · SQLite
                    ┌──────────┴──────────┐
                    │                     │
            ┌───────▼───────┐    ┌────────▼────────┐
            │  flask_app.py  │    │  desktop_app.py  │
            │  (browser UI)  │    │  (Tkinter UI)     │
            └────────────────┘    └───────────────────┘
```

Both interfaces are intentionally thin — they collect input, call into
`core/engine.py`, and render the result. All the actual logic (what makes a
page "thin," what counts as a near-duplicate, how a post gets scored) lives
in one place and is unit-tested independently of either UI.

## Project structure

```
content_desk/
├── core/
│   ├── engine.py            # crawling, SEO scoring, pruning, blog generation, publishing, social posting
│   └── db.py                 # SQLite persistence layer
├── templates/                 # Flask HTML templates (custom design system, no framework CSS)
├── static/
│   ├── css/style.css          # design tokens + components
│   └── img/logo.svg           # project logo
├── tests/                     # 26 unit tests (core logic + persistence)
├── .github/workflows/tests.yml # CI — runs the test suite on every push
├── flask_app.py                # Flask web app entry point
├── desktop_app.py              # Tkinter desktop app entry point
├── .env.example                 # environment variable template
├── requirements.txt
├── LICENSE
└── README.md
```

## Setup

```bash
git clone https://github.com/Amanvarma2231/Content-_Desk.git
cd Content-_Desk

python3 -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate

pip install -r requirements.txt

# Tkinter ships with the standard Python installer on Windows/macOS.
# On Debian/Ubuntu Linux you may need it separately:
sudo apt-get install python3-tk

# Optional: copy the env template and fill in your own tokens
cp .env.example .env
```

## Running

**Flask (web app):**
```bash
python flask_app.py
```
Open **http://127.0.0.1:5000**.

**Tkinter (desktop app):**
```bash
python desktop_app.py
```
Opens a native window with three tabs: Audit & Prune, Generate Blog, Publish.

## Running the tests

```bash
python -m unittest discover tests -v
```

26 tests, no network required — covers SEO scoring rules, page classification,
near-duplicate detection, slug generation, LLM response parsing, and the
SQLite layer. These also run automatically on every push via GitHub Actions
(see the badge above).

## What each feature needs

| Feature | Requirement |
|---|---|
| Site audit / content pruning | Nothing extra — just a public URL |
| Blog generation | A free Hugging Face token → [huggingface.co/settings/tokens](https://huggingface.co/settings/tokens) |
| Publish to WordPress | A WordPress **Application Password** (Users → Profile → Application Passwords) — not your login password |
| Auto-post to X | API Key/Secret + Access Token/Secret from the X Developer Portal |
| Auto-post to LinkedIn | An access token from LinkedIn's OAuth flow |
| Auto-post to Facebook | A Page ID + Page Access Token from Meta's Graph API Explorer |

Nothing is auto-posted unless you explicitly enable that platform and fill in
its credentials — everything defaults to off.

## Deployment

Content Desk is a Flask app, so it deploys anywhere Python/WSGI apps run.
`wsgi.py`, `Procfile`, `render.yaml`, and `runtime.txt` are already set up —
pick whichever platform you prefer:

### Render.com (recommended — free tier, easiest)

1. Push this repo to GitHub (already done if you're reading this there).
2. Go to [render.com](https://render.com) → **New** → **Blueprint** → connect this repo.
   Render reads `render.yaml` automatically and configures everything.
3. In the Render dashboard, add your secrets under **Environment**:
   `HF_TOKEN`, and optionally `WP_URL` / `WP_USER` / `WP_PASS`.
4. Deploy. You'll get a live URL like `https://content-desk.onrender.com`.

*(No Blueprint support on your plan? Manually: New → Web Service → connect
repo → Build command `pip install -r requirements.txt` → Start command
`gunicorn wsgi:app`.)*

### Railway.app

1. [railway.app](https://railway.app) → **New Project** → **Deploy from GitHub repo**.
2. Railway auto-detects `Procfile` and `requirements.txt` — no config needed.
3. Add environment variables (`HF_TOKEN`, etc.) under **Variables**.
4. Generate a public domain under **Settings → Networking**.

### PythonAnywhere (good for a permanently-free option)

1. Upload/clone the repo in a PythonAnywhere Bash console.
2. **Web** tab → **Add a new web app** → **Flask** → point it at `flask_app.py`
   (or set the WSGI file to import `app` from `wsgi.py`).
3. Set environment variables in the **Web** tab's WSGI config file.
4. Reload the app — live at `https://<your-username>.pythonanywhere.com`.

### Quick temporary link (to show someone right now, no deployment needed)

```bash
python flask_app.py            # runs locally on port 5000
ngrok http 5000                 # in a second terminal — free public link, ~2 hours
```

### Environment variables any platform needs

| Variable | Required | Purpose |
|---|---|---|
| `FLASK_SECRET_KEY` | Recommended | Session/flash-message signing — set to any random string |
| `FLASK_DEBUG` | No (defaults to `true`) | Set to `false` in production — disables the debugger/reloader |
| `PORT` | Usually set automatically by the platform | Which port the app listens on |
| `HF_TOKEN` | Only if using Generate Blog | Hugging Face token |
| `WP_URL` / `WP_USER` / `WP_PASS` | Only if publishing to WordPress | WordPress site + Application Password |

Note: the SQLite database (`content_desk.db`) lives on the container's local
disk. On platforms with ephemeral storage (most free tiers), it resets on
redeploy — fine for a demo, but swap in a hosted Postgres/MySQL database if
you need it to persist long-term.

## Troubleshooting

**"Audited 0 pages" / crawl seems to do nothing**
The tool now explains why instead of failing silently. Common causes:
- The target site's `robots.txt` disallows automated crawling — this is the
  site's own policy, not a bug (search engines and some platforms do this
  deliberately). Try a regular website instead, e.g. `https://example.com`.
- The URL is unreachable (typo, DNS failure, or the site is down) — the
  error message will say so specifically (timeout, connection error, HTTP
  status code, etc).

**"Internal Server Error" on a hosted deployment**
Check the platform's log viewer (e.g. Render's **Logs** tab) — every
unhandled error is logged there with a full traceback as of this version.
Two things that commonly cause this on a fresh deploy, both already handled:
- The app directory isn't writable → the SQLite database automatically
  falls back to the system temp directory.
- The `posts/` folder wasn't created yet under a WSGI server like gunicorn →
  now created at import time regardless of how the app is started.

**Blog generation fails**
Almost always a Hugging Face issue, not this app: an invalid/expired token,
the model's license not yet accepted on its Hugging Face page, or the
account's free inference credits being used up. The error message returned
by `generate_blog_post()` is Hugging Face's own error, passed through as-is.

**WordPress publish fails with 401/403**
You're using your normal login password instead of a WordPress
**Application Password** (Users → Profile → Application Passwords → create
one specifically for this). The regular login password will not work
against the REST API.

## Design

The UI follows an "editorial desk" concept — SEO scores render as circular
stamp badges (like a grading mark), verdicts as proof-sheet tags, and results
as a proof table, rather than a generic dashboard look. Full token system
(colors, type, layout) in `static/css/style.css`.

## License

MIT — see [LICENSE](LICENSE).

## Contact

**Aman Varma**

Python Developer · Software Engineer

- GitHub: [github.com/Amanvarma2231](https://github.com/Amanvarma2231)
- LinkedIn: [linkedin.com/in/aman-v-697771345](http://www.linkedin.com/in/aman-v-697771345)

Open to feedback, issues, and pull requests.
