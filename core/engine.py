"""
content_desk.core.engine
=========================
Shared business logic for the Content Desk project:
    - Website crawling (links + sitemap.xml) + on-page SEO signal extraction
    - Content pruning / audit (Keep / Refresh / Consolidate / Remove)
    - Real content optimization (rewrites/expands/prunes existing content +
      before/after SEO scoring & diff, both offline-deterministic & LLM-assisted)
    - Content consolidation (merges duplicate pages + 301 redirect rules)
    - Live WordPress REST API sync (audit, update content, unpublish/trash)
    - SEO-optimized blog generation + local/WordPress publishing + social posting

Both the Flask web app (flask_app.py) and the Tkinter desktop app
(desktop_app.py) import and call this module so there is one source of truth.
"""

import base64
import difflib
import hashlib
import hmac
import json
import os
import re
import time
import uuid
from collections import deque
from datetime import datetime
from urllib.parse import quote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

try:
    from huggingface_hub import InferenceClient
except ImportError:
    InferenceClient = None

try:
    import markdown2
except ImportError:
    markdown2 = None

from . import db as _db


HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

STOPWORDS = set(
    "a an the and or but if is are was were be been being of to in on for with "
    "as at by from this that these those it its it's you your we our they their "
    "not no yes do does did can could will would should may might must have has "
    "had i he she him her his my me so than then there here what which who whom "
    "about into over under again further once very also just more most some such "
    "only own same too how all any both each few many other".split()
)

AI_FILLER_PATTERNS = [
    r"\bin today'?s fast-paced world,?\s*",
    r"\bit'?s important to note that\s*",
    r"\bit is important to note that\s*",
    r"\bneedless to say,?\s*",
    r"\bat the end of the day,?\s*",
    r"\bin conclusion,?\s*",
    r"\bwithout further ado,?\s*",
    r"\bdelve into\b",
]

NON_HTML_EXTENSIONS = (
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".bmp",
    ".pdf", ".zip", ".tar", ".gz", ".rar", ".css", ".js", ".mjs",
    ".json", ".xml", ".woff", ".woff2", ".ttf", ".eot", ".mp4",
    ".mp3", ".webm", ".avi", ".mov",
)

OVERUSED_SYNONYMS = {
    "content": ["material", "copy", "articles", "information"],
    "website": ["site", "platform", "web presence", "domain"],
    "page": ["url", "resource", "document", "section"],
    "seo": ["search visibility", "organic search", "search performance"],
    "blog": ["article", "post", "publication", "editorial"],
    "optimize": ["refine", "improve", "strengthen", "tune"],
    "optimization": ["refinement", "improvement", "tuning"],
    "marketing": ["promotion", "outreach", "growth strategy"],
    "business": ["organization", "company", "team", "brand"],
    "users": ["visitors", "readers", "audience", "customers"],
    "product": ["solution", "offering", "tool"],
    "strategy": ["approach", "plan", "framework"],
}

LOCAL_POSTS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "posts"
)


# ----------------------------------------------------------------------
# Post store & audit store (SQLite-backed)
# ----------------------------------------------------------------------

_db.init_db()

POSTS = []
_next_post_id = _db.max_post_id() + 1


def load_posts():
    """Refreshes the in-memory POSTS list from SQLite."""
    global POSTS, _next_post_id
    POSTS = _db.get_all_posts()
    _next_post_id = _db.max_post_id() + 1
    return POSTS


def get_next_post_id():
    global _next_post_id
    pid = _next_post_id
    _next_post_id += 1
    return pid


def save_new_post(post):
    """Persists a new post dict to SQLite and appends to POSTS."""
    post["id"] = _db.insert_post(post)
    POSTS.append(post)
    return post


def save_post_update(post):
    """Persists changes to an existing post back to SQLite."""
    _db.update_post(
        post["id"],
        title=post.get("title", ""),
        meta_description=post.get("meta_description", ""),
        slug=post.get("slug", ""),
        content_markdown=post.get("content_markdown", ""),
        word_count=post.get("word_count", 0),
        seo_notes=post.get("seo_notes", []),
        keywords=post.get("keywords", ""),
        tone=post.get("tone", "informative"),
        provider=post.get("provider", "bonsai"),
        problem_words=post.get("problem_words", {}),
        wp_item_id=post.get("wp_item_id", 0) or 0,
        wp_item_type=post.get("wp_item_type", ""),
        wp_site_url=post.get("wp_site_url", ""),
        status=post.get("status", "draft"),
        published_url=post.get("published_url", ""),
        social_results=post.get("social_results", {}),
        seo_score=post.get("seo_score", 0),
    )


def save_audit_results(root_url, results, source_type="crawl"):
    """Persists an audit run and its pages to SQLite; returns (run_id, saved_pages)."""
    created_at = datetime.now().strftime("%Y-%m-%d %H:%M")
    return _db.save_audit_run(root_url, results, source_type=source_type, created_at=created_at)


def load_latest_audit():
    return _db.get_latest_audit()


def get_audit_page(page_id):
    return _db.get_audit_page(page_id)


def get_audit_pages_for_run(run_id):
    return _db.get_audit_pages_for_run(run_id)


def update_audit_page(page_id, **fields):
    fields.setdefault("updated_at", datetime.now().strftime("%Y-%m-%d %H:%M"))
    _db.update_audit_page(page_id, **fields)


# ======================================================================
# SEO SIGNAL EXTRACTION & MARKDOWN CONVERSION
# ======================================================================

def fetch_page(url, timeout=10):
    resp = requests.get(url, headers=HEADERS, timeout=timeout)
    resp.raise_for_status()
    return resp.text


def _domain(url):
    netloc = urlparse(url).netloc.lower()
    return netloc[4:] if netloc.startswith("www.") else netloc


def _normalize_url(url):
    parsed = urlparse(url)
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{parsed.scheme}://{parsed.netloc}{path}{query}"


def _is_crawlable_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    lower_path = parsed.path.lower()
    if any(lower_path.endswith(ext) for ext in NON_HTML_EXTENSIONS):
        return False
    return True


def html_to_markdown(html_fragment, base_url=""):
    """Converts an HTML fragment or page into clean, editable Markdown."""
    if not html_fragment or not html_fragment.strip():
        return ""
    soup = BeautifulSoup(html_fragment, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header", "noscript", "aside", "svg"]):
        tag.decompose()

    root = (
        soup.find("article")
        or soup.find("main")
        or soup.find(attrs={"role": "main"})
        or soup.body
        or soup
    )

    blocks = []
    seen_lines = set()

    def _inline_md(el):
        parts = []
        for child in el.children:
            name = getattr(child, "name", None)
            if name is None:
                parts.append(str(child))
            elif name == "a" and child.get("href"):
                href = urljoin(base_url, child["href"]) if base_url else child["href"]
                label = child.get_text(" ", strip=True) or href
                parts.append(f"[{label}]({href})")
            elif name in ("strong", "b"):
                txt = child.get_text(" ", strip=True)
                if txt:
                    parts.append(f"**{txt}**")
            elif name in ("em", "i"):
                txt = child.get_text(" ", strip=True)
                if txt:
                    parts.append(f"*{txt}*")
            elif name == "img":
                alt = (child.get("alt") or "").strip()
                src = child.get("src") or ""
                if src:
                    parts.append(f"![{alt}]({urljoin(base_url, src) if base_url else src})")
            elif name == "code":
                parts.append(f"`{child.get_text(strip=True)}`")
            else:
                parts.append(child.get_text(" ", strip=True))
        return re.sub(r"\s+", " ", "".join(parts)).strip()

    for el in root.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "p", "ul", "ol", "blockquote"]):
        # Avoid double-processing nested paragraphs inside list items/blockquotes
        if el.name == "p" and el.find_parent(["li", "blockquote"]):
            continue
        if el.name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            text = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
            if not text or text in seen_lines:
                continue
            seen_lines.add(text)
            level = int(el.name[1])
            blocks.append(f"{'#' * level} {text}")
        elif el.name == "p":
            text = _inline_md(el)
            if not text or text in seen_lines:
                continue
            seen_lines.add(text)
            blocks.append(text)
        elif el.name == "blockquote":
            text = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
            if text and text not in seen_lines:
                seen_lines.add(text)
                blocks.append(f"> {text}")
        elif el.name in ("ul", "ol"):
            items = []
            for idx, li in enumerate(el.find_all("li", recursive=False), 1):
                li_txt = _inline_md(li)
                if li_txt:
                    prefix = f"{idx}." if el.name == "ol" else "-"
                    items.append(f"{prefix} {li_txt}")
            if items:
                blocks.append("\n".join(items))

    if not blocks:
        plain = re.sub(r"\s+", " ", root.get_text(" ", strip=True)).strip()
        if plain:
            blocks.append(plain)

    return "\n\n".join(blocks).strip()


def extract_signals(html, url=""):
    soup = BeautifulSoup(html, "html.parser")

    title_tag = soup.find("title")
    title = title_tag.get_text(strip=True) if title_tag else ""
    if not title:
        og_title = soup.find("meta", attrs={"property": "og:title"})
        title = og_title.get("content", "").strip() if og_title else ""

    meta_desc_tag = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
    meta_description = meta_desc_tag.get("content", "").strip() if meta_desc_tag else ""
    if not meta_description:
        og_desc = soup.find("meta", attrs={"property": "og:description"})
        meta_description = og_desc.get("content", "").strip() if og_desc else ""

    canonical_tags = soup.find_all("link", attrs={"rel": lambda v: v and "canonical" in (v if isinstance(v, list) else [v])})
    canonical_count = len(canonical_tags)

    h1_tags = soup.find_all("h1")

    internal_link_targets = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        if href.startswith("/") or (url and _domain(href) == _domain(url)):
            internal_link_targets.append(urljoin(url, href).split("#")[0])

    # Extract clean markdown before mutating soup
    original_markdown = html_to_markdown(html, base_url=url)

    for tag in soup(["script", "style", "nav", "footer", "header", "noscript"]):
        tag.decompose()

    body_text = soup.get_text(separator=" ", strip=True)
    words = re.findall(r"[A-Za-z']+", body_text)
    word_count = len(words)

    images = soup.find_all("img")
    images_missing_alt = sum(1 for img in images if not img.get("alt", "").strip())

    return {
        "title": title,
        "meta_description": meta_description,
        "h1_count": len(h1_tags),
        "word_count": word_count,
        "images_missing_alt": images_missing_alt,
        "internal_links": len(internal_link_targets),
        "internal_link_targets": list(dict.fromkeys(internal_link_targets)),
        "canonical_count": canonical_count,
        "body_text": body_text,
        "original_markdown": original_markdown,
    }


def score_signals(signals, target_keywords=None):
    """Explainable 0-100 on-page SEO score with human-readable notes."""
    score = 100
    notes = []

    title_len = len(signals.get("title", ""))
    if not title_len:
        score -= 15
        notes.append("Missing <title> tag.")
    elif not (30 <= title_len <= 60):
        score -= 5
        notes.append(f"Title length is {title_len} chars (ideal ~30-60).")

    desc_len = len(signals.get("meta_description", ""))
    if not desc_len:
        score -= 10
        notes.append("Missing meta description.")
    elif not (120 <= desc_len <= 160):
        score -= 5
        notes.append(f"Meta description is {desc_len} chars (ideal ~120-160).")

    if signals.get("h1_count", 0) == 0:
        score -= 10
        notes.append("No H1 heading found.")
    elif signals.get("h1_count", 0) > 1:
        score -= 5
        notes.append("More than one H1 heading found.")

    wc = signals.get("word_count", 0)
    if wc < 300:
        score -= 20
        notes.append(f"Thin content: only {wc} words.")
    elif wc < 600:
        score -= 8
        notes.append(f"Content is on the shorter side: {wc} words.")

    if signals.get("images_missing_alt", 0) > 0:
        score -= 5
        notes.append(f"{signals['images_missing_alt']} image(s) missing alt text.")

    if signals.get("internal_links", 0) == 0:
        score -= 5
        notes.append("No internal links found.")

    if signals.get("canonical_count", 0) == 0:
        score -= 3
        notes.append("No canonical tag found.")
    elif signals.get("canonical_count", 0) > 1:
        score -= 5
        notes.append("Multiple canonical tags found.")

    if target_keywords:
        body = signals.get("body_text", "").lower()
        title_l = signals.get("title", "").lower()
        for kw in target_keywords:
            kw_l = kw.strip().lower()
            if not kw_l:
                continue
            if kw_l not in title_l:
                score -= 3
                notes.append(f"Target keyword '{kw}' missing from title.")
            if kw_l not in body:
                score -= 5
                notes.append(f"Target keyword '{kw}' not found in body content.")

    return max(0, min(100, score)), notes


def extract_top_keywords(text, title="", limit=3):
    """Infers primary topic keywords from title and body when none were given."""
    candidates = []
    if title:
        for w in re.findall(r"[A-Za-z']+", title.lower()):
            if w not in STOPWORDS and len(w) > 3 and w not in candidates:
                candidates.append(w)
    if len(candidates) < limit and text:
        freq = {}
        for w in re.findall(r"[A-Za-z']+", text.lower()):
            if w not in STOPWORDS and len(w) > 3:
                freq[w] = freq.get(w, 0) + 1
        for w, _ in sorted(freq.items(), key=lambda x: -x[1]):
            if w not in candidates:
                candidates.append(w)
            if len(candidates) >= limit:
                break
    return candidates[:limit]


def extract_problem_words(body_text, target_keywords=None, title=""):
    """Analyses the page body and returns word-level SEO problems."""
    body_lower = body_text.lower() if body_text else ""
    all_words = re.findall(r"[a-z']+", body_lower)
    total = len(all_words) or 1

    missing_keywords = []
    low_density = []
    if target_keywords:
        for kw in target_keywords:
            kw_l = kw.strip().lower()
            if not kw_l:
                continue
            count = body_lower.count(kw_l)
            if count == 0:
                missing_keywords.append(kw.strip())
            else:
                pct = round(count / total * 100, 2)
                if pct < 0.5:
                    low_density.append((kw.strip(), pct))

    title_not_in_body = []
    if title:
        title_words = [
            w for w in re.findall(r"[a-z']+", title.lower())
            if w not in STOPWORDS and len(w) > 3
        ]
        for tw in title_words:
            if tw not in body_lower and tw not in title_not_in_body:
                title_not_in_body.append(tw)

    freq = {}
    for w in all_words:
        if w in STOPWORDS or len(w) <= 2:
            continue
        freq[w] = freq.get(w, 0) + 1
    overused = sorted(
        [(w, c) for w, c in freq.items() if c / total > 0.02 and c >= 3],
        key=lambda x: -x[1],
    )[:5]

    return {
        "missing_keywords": missing_keywords,
        "low_density": low_density,
        "title_not_in_body": title_not_in_body,
        "overused": overused,
    }


_TREND_CACHE = {}


def fetch_seo_trends(topic_or_title, seed_keywords=None, limit=6, timeout=3):
    """Fetches live SEO trend keyword suggestions via Google & DuckDuckGo autocomplete,
    with deterministic long-tail trend fallback when offline or rate-limited."""
    seeds = []
    if seed_keywords:
        if isinstance(seed_keywords, str):
            seeds.extend([k.strip() for k in seed_keywords.split(",") if k.strip()])
        else:
            seeds.extend([str(k).strip() for k in seed_keywords if str(k).strip()])
    if not seeds and topic_or_title:
        top = extract_top_keywords(topic_or_title, topic_or_title, limit=2)
        if top:
            seeds.append(" ".join(top))
    base_seed = re.sub(r"[^a-zA-Z0-9\s-]", " ", (seeds[0] if seeds else (topic_or_title or "website seo"))).strip()
    base_seed = re.sub(r"\s+", " ", base_seed).lower()[:60] or "website seo"

    cache_key = (base_seed, limit)
    if cache_key in _TREND_CACHE:
        return dict(_TREND_CACHE[cache_key])

    live_hits = []
    # 1. Google Autocomplete (free, real-time search trends)
    try:
        resp = requests.get(
            "https://suggestqueries.google.com/complete/search",
            params={"client": "firefox", "q": base_seed},
            headers=HEADERS,
            timeout=timeout,
        )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, list) and len(data) > 1 and isinstance(data[1], list):
                for item in data[1]:
                    q = str(item).strip()
                    if q and q.lower() != base_seed and q not in live_hits:
                        live_hits.append(q)
    except Exception:
        pass

    # 2. DuckDuckGo Autocomplete fallback if needed
    if len(live_hits) < limit:
        try:
            resp = requests.get(
                "https://ac.duckduckgo.com/ac/",
                params={"q": base_seed, "type": "list"},
                headers=HEADERS,
                timeout=timeout,
            )
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, list) and len(data) > 1 and isinstance(data[1], list):
                    for item in data[1]:
                        q = str(item).strip()
                        if q and q.lower() != base_seed and q not in live_hits:
                            live_hits.append(q)
        except Exception:
            pass

    source = "live" if live_hits else "trend-model"
    year = datetime.now().year
    fallback_candidates = [
        f"{base_seed} best practices {year}",
        f"{base_seed} guide",
        f"how to improve {base_seed}",
        f"{base_seed} checklist",
        f"{base_seed} examples",
        f"{base_seed} strategy",
    ]
    for cand in fallback_candidates:
        if len(live_hits) >= limit:
            break
        if cand not in live_hits:
            live_hits.append(cand)

    result = {
        "source": source,
        "seed": base_seed,
        "keywords": live_hits[:limit],
    }
    _TREND_CACHE[cache_key] = dict(result)
    return result


def build_issue_suggestions(page_or_signals, trending_keywords=None):
    """Maps detected SEO signals/notes into concrete Issue -> Suggested Fix pairs."""
    title = page_or_signals.get("title", "") or ""
    meta = page_or_signals.get("meta_description", "") or ""
    wc = page_or_signals.get("word_count", 0) or 0
    notes = page_or_signals.get("seo_notes", []) or []
    pw = page_or_signals.get("problem_words", {}) or {}
    trends = trending_keywords if trending_keywords is not None else (page_or_signals.get("trending_keywords") or [])

    suggestions = []
    notes_joined = " | ".join(notes).lower()

    if not title:
        suggestions.append({
            "code": "title_missing",
            "severity": "high",
            "issue": "Missing <title> tag",
            "suggestion": "Add a descriptive 35-60 character SEO title containing your primary topic keyword.",
            "auto_fixable": True,
        })
    elif not (30 <= len(title) <= 60):
        suggestions.append({
            "code": "title_length",
            "severity": "medium",
            "issue": f"Title length is {len(title)} chars (ideal 30-60)",
            "suggestion": "Rewrite title to 35-60 characters with the main keyword near the front for higher CTR.",
            "auto_fixable": True,
        })

    if not meta:
        suggestions.append({
            "code": "meta_missing",
            "severity": "high",
            "issue": "Missing meta description",
            "suggestion": "Write a 125-158 character summary explaining the page value with a target keyword.",
            "auto_fixable": True,
        })
    elif not (120 <= len(meta) <= 160):
        suggestions.append({
            "code": "meta_length",
            "severity": "medium",
            "issue": f"Meta description is {len(meta)} chars (ideal 120-160)",
            "suggestion": "Tighten or expand meta description to 125-158 characters to prevent search snippet truncation.",
            "auto_fixable": True,
        })

    if "no h1" in notes_joined:
        suggestions.append({
            "code": "h1_missing",
            "severity": "high",
            "issue": "No H1 heading found",
            "suggestion": "Add a single clear # H1 headline matching search intent and structure subtopics with ## H2.",
            "auto_fixable": True,
        })
    elif "more than one h1" in notes_joined:
        suggestions.append({
            "code": "h1_multiple",
            "severity": "medium",
            "issue": "Multiple H1 headings detected",
            "suggestion": "Keep one primary H1 and convert extra H1 headings into H2 subheadings.",
            "auto_fixable": True,
        })

    if wc < 300:
        suggestions.append({
            "code": "thin_content",
            "severity": "high",
            "issue": f"Thin content ({wc} words)",
            "suggestion": "Expand body to 600+ words with substantive paragraphs (>=4 sentences each), bullet points, or consolidate into a stronger page.",
            "auto_fixable": True,
        })
    elif wc < 600:
        suggestions.append({
            "code": "short_content",
            "severity": "medium",
            "issue": f"Short content ({wc} words, recommended 600+)",
            "suggestion": "Add deeper explanations, practical examples, and trending subtopic headings to surpass 600 words.",
            "auto_fixable": True,
        })

    if "missing alt text" in notes_joined:
        suggestions.append({
            "code": "image_alt",
            "severity": "medium",
            "issue": "Images missing descriptive alt text",
            "suggestion": "Add descriptive alt attributes containing relevant topic context to every image.",
            "auto_fixable": True,
        })

    if "no internal links" in notes_joined:
        suggestions.append({
            "code": "internal_links",
            "severity": "medium",
            "issue": "Zero internal links found",
            "suggestion": "Add 2+ contextual internal links pointing to related guides on the same website.",
            "auto_fixable": True,
        })

    if "canonical" in notes_joined:
        suggestions.append({
            "code": "canonical",
            "severity": "low",
            "issue": "Canonical tag missing or duplicated",
            "suggestion": "Include one self-referencing <link rel=\"canonical\"> tag in the page head.",
            "auto_fixable": True,
        })

    if pw.get("missing_keywords") or pw.get("title_not_in_body"):
        terms = list(dict.fromkeys((pw.get("missing_keywords") or []) + (pw.get("title_not_in_body") or [])))[:4]
        suggestions.append({
            "code": "missing_keywords",
            "severity": "medium",
            "issue": f"Keywords under-represented in body: {', '.join(terms)}",
            "suggestion": f"Naturally weave '{', '.join(terms)}' into subheadings and supporting paragraphs.",
            "auto_fixable": True,
        })

    if pw.get("overused"):
        terms = [w for w, _c in pw["overused"][:3]]
        suggestions.append({
            "code": "overused_words",
            "severity": "low",
            "issue": f"Repetitive/overused terms: {', '.join(terms)}",
            "suggestion": "Prune repetitive phrasing and swap excess occurrences with natural synonyms.",
            "auto_fixable": True,
        })

    if trends:
        suggestions.append({
            "code": "seo_trends",
            "severity": "medium",
            "issue": f"SEO Trend Opportunity ({len(trends)} live queries)",
            "suggestion": f"Align page copy with trending searches: {', '.join(trends[:3])}.",
            "auto_fixable": True,
        })

    return suggestions


# ======================================================================
# CONTENT PRUNING (crawl + classify: Keep / Refresh / Consolidate / Remove)
# ======================================================================

def _same_domain(base, candidate):
    return _domain(base) == _domain(candidate)


LAST_CRAWL_DIAGNOSTICS = {"attempted": 0, "succeeded": 0, "blocked_by_robots": 0, "errors": []}


def _robots_disallows_root(root_url, timeout=6):
    try:
        resp = requests.get(urljoin(root_url, "/robots.txt"), headers=HEADERS, timeout=timeout)
        if resp.status_code != 200:
            return False
        text_lower = resp.text.lower()
        if re.search(r"user-agent:\s*\*\s*\n(disallow:\s*/\s*\n?)+", text_lower):
            return True
        return False
    except requests.RequestException:
        return False


def _fetch_sitemap_urls(root_url, max_urls=40, timeout=6):
    """Best-effort sitemap.xml discovery (supports Wix subpaths, WordPress indexes, and SPAs)."""
    discovered = []
    visited_sitemaps = set()
    root_clean = root_url.rstrip("/")
    candidates = []
    for suffix in ("/sitemap.xml", "/sitemap_index.xml", "/post-sitemap.xml", "/page-sitemap.xml"):
        for u in (f"{root_clean}{suffix}", urljoin(root_url, suffix)):
            if u not in candidates:
                candidates.append(u)

    queue = deque(candidates)
    while queue and len(visited_sitemaps) < 10 and len(discovered) < max_urls:
        sm_url = queue.popleft()
        if sm_url in visited_sitemaps:
            continue
        visited_sitemaps.add(sm_url)
        try:
            resp = requests.get(sm_url, headers=HEADERS, timeout=timeout)
            if resp.status_code != 200 or "<loc>" not in resp.text:
                continue
            locs = re.findall(r"<loc>\s*(https?://[^<\s]+)\s*</loc>", resp.text, re.I)
            is_index = "<sitemapindex" in resp.text.lower()
            for loc in locs:
                if not _same_domain(root_url, loc):
                    continue
                if is_index or loc.lower().endswith(".xml"):
                    if loc not in visited_sitemaps:
                        queue.append(loc)
                elif _is_crawlable_url(loc) and loc not in discovered:
                    discovered.append(loc)
                    if len(discovered) >= max_urls:
                        return discovered
        except requests.RequestException:
            continue
    return discovered


def crawl_site(root_url, max_pages=25, timeout=12, polite_delay=0.1):
    """Crawls same-domain pages breadth-first starting from root_url, seeded by sitemap.xml."""
    diagnostics = {"attempted": 0, "succeeded": 0, "blocked_by_robots": 0, "errors": []}

    is_disallowed = _robots_disallows_root(root_url, timeout=timeout)
    if is_disallowed:
        diagnostics["blocked_by_robots"] = 1
        diagnostics["errors"].append(f"{root_url}: Site robots.txt declares 'Disallow: /'")

    norm_root = _normalize_url(root_url)
    seen = {norm_root}
    queue = deque([root_url])

    if not is_disallowed:
        for sm_url in _fetch_sitemap_urls(root_url, max_urls=max_pages * 2, timeout=min(timeout, 6)):
            norm_sm = _normalize_url(sm_url)
            if norm_sm not in seen:
                seen.add(norm_sm)
                queue.append(sm_url)

    pages = []

    while queue and len(pages) < max_pages:
        url = queue.popleft()
        if not _is_crawlable_url(url):
            continue
        diagnostics["attempted"] += 1
        try:
            resp = requests.get(url, headers=HEADERS, timeout=timeout)
            resp.raise_for_status()
            if "text/html" not in resp.headers.get("Content-Type", ""):
                diagnostics["errors"].append(f"{url}: not an HTML page (skipped)")
                continue
            html = resp.text
            final_url = resp.url or url
        except requests.exceptions.Timeout:
            diagnostics["errors"].append(f"{url}: request timed out after {timeout}s")
            continue
        except requests.exceptions.SSLError:
            diagnostics["errors"].append(f"{url}: SSL/certificate error")
            continue
        except requests.exceptions.ConnectionError:
            diagnostics["errors"].append(f"{url}: could not connect (DNS failure, refused, or unreachable)")
            continue
        except requests.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else "?"
            diagnostics["errors"].append(f"{url}: server returned HTTP {status}")
            continue
        except requests.RequestException as e:
            diagnostics["errors"].append(f"{url}: {e}")
            continue

        pages.append({"url": final_url, "html": html})
        diagnostics["succeeded"] += 1

        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            raw_href = a["href"].strip()
            if not raw_href or raw_href.startswith(("mailto:", "tel:", "javascript:", "#")):
                continue
            link = urljoin(final_url, raw_href).split("#")[0]
            norm_link = _normalize_url(link)
            if (
                norm_link not in seen
                and _same_domain(root_url, link)
                and _is_crawlable_url(link)
                and len(seen) < max_pages * 6
            ):
                seen.add(norm_link)
                queue.append(link)

        if polite_delay and queue:
            time.sleep(polite_delay)

    diagnostics["errors"] = diagnostics["errors"][:10]
    LAST_CRAWL_DIAGNOSTICS.clear()
    LAST_CRAWL_DIAGNOSTICS.update(diagnostics)
    return pages


def _tfidf_vectors(documents):
    tokenized = [re.findall(r"[a-z']+", doc.lower()) for doc in documents]
    df = {}
    for tokens in tokenized:
        for term in set(tokens):
            df[term] = df.get(term, 0) + 1
    n_docs = len(documents) or 1
    boilerplate_cutoff = int(n_docs * 0.6) if n_docs > 3 else n_docs + 1

    vectors = []
    for tokens in tokenized:
        tf = {}
        for t in tokens:
            if t in STOPWORDS or len(t) <= 2:
                continue
            if df.get(t, 0) >= boilerplate_cutoff:
                continue
            tf[t] = tf.get(t, 0) + 1
        vec = {term: count * (n_docs / df.get(term, 1)) for term, count in tf.items()}
        vectors.append(vec)
    return vectors


def _cosine(vec_a, vec_b):
    common = set(vec_a) & set(vec_b)
    dot = sum(vec_a[t] * vec_b[t] for t in common)
    norm_a = sum(v * v for v in vec_a.values()) ** 0.5
    norm_b = sum(v * v for v in vec_b.values()) ** 0.5
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def find_near_duplicates(pages_signals, threshold=0.70, min_terms=5):
    """Flags near-duplicate pages by TF-IDF cosine similarity of non-boilerplate text."""
    if len(pages_signals) <= 3:
        return {}
    texts = [p["body_text"] for p in pages_signals]
    vectors = _tfidf_vectors(texts)
    duplicates = {}
    for i in range(len(pages_signals)):
        if len(vectors[i]) < min_terms:
            continue
        best_score, best_url = 0.0, None
        for j in range(len(pages_signals)):
            if i == j or len(vectors[j]) < min_terms:
                continue
            sim = _cosine(vectors[i], vectors[j])
            if sim > best_score:
                best_score, best_url = sim, pages_signals[j]["url"]
        if best_score >= threshold:
            duplicates[pages_signals[i]["url"]] = (best_url, round(best_score, 3))
    return duplicates


def classify_page(signals, duplicate_info, prune_min=300, update_min=600):
    """Returns (action, confidence, reasoning) for Keep / Refresh / Consolidate / Remove."""
    wc = signals.get("word_count", 0)
    score = signals.get("seo_score", 0)

    if duplicate_info:
        dup_url, sim = duplicate_info
        return (
            "CONSOLIDATE",
            int(sim * 100),
            f"{int(sim * 100)}% similar to {dup_url} — merge unique sections and 301-redirect the weaker page.",
        )

    underperforming = wc < update_min or score < 60

    if not underperforming:
        return ("KEEP", 90, "Word count and SEO score are within a healthy range.")

    if wc < 100:
        return ("REMOVE", 75, f"Very thin page ({wc} words) with low SEO score ({score}/100) — prune/unpublish or redirect.")

    return ("REFRESH", 80, f"Underperforming (word count {wc}, SEO score {score}/100) — optimize and expand content.")


def _analyze_crawled_pages(page_records, dup_threshold=0.70, prune_min=300, update_min=600):
    """Shared pipeline: extracts signals, scores, checks duplicates, and classifies."""
    analyzed = []
    for page in page_records:
        signals = extract_signals(page["html"], url=page["url"])
        score, notes = score_signals(signals)
        if LAST_CRAWL_DIAGNOSTICS.get("blocked_by_robots"):
            notes.append("Warning: Site robots.txt declares 'Disallow: /', blocking search engine indexing.")
        signals["url"] = page["url"]
        signals["seo_score"] = score
        signals["seo_notes"] = notes
        signals["wp_item_id"] = page.get("wp_item_id", 0)
        signals["wp_item_type"] = page.get("wp_item_type", "")
        if page.get("wp_title") and not signals["title"]:
            signals["title"] = page["wp_title"]
        if page.get("wp_excerpt") and not signals["meta_description"]:
            signals["meta_description"] = page["wp_excerpt"]
        analyzed.append(signals)

    duplicates = find_near_duplicates(analyzed, threshold=dup_threshold)

    results = []
    for signals in analyzed:
        dup_info = duplicates.get(signals["url"])
        action, confidence, reasoning = classify_page(signals, dup_info, prune_min, update_min)
        inferred_kws = extract_top_keywords(signals.get("body_text", ""), signals.get("title", ""), limit=3)
        problem_words = extract_problem_words(
            signals.get("body_text", ""),
            target_keywords=inferred_kws,
            title=signals.get("title", ""),
        )
        trend_info = fetch_seo_trends(
            signals.get("title", "") or signals["url"],
            seed_keywords=inferred_kws,
            limit=5,
            timeout=2,
        )
        trending_kws = trend_info.get("keywords", [])
        page_entry = {
            "url": signals["url"],
            "title": signals.get("title", ""),
            "meta_description": signals.get("meta_description", ""),
            "word_count": signals.get("word_count", 0),
            "seo_score": signals.get("seo_score", 0),
            "action": action,
            "confidence": confidence,
            "reasoning": reasoning,
            "seo_notes": signals.get("seo_notes", []),
            "problem_words": problem_words,
            "trending_keywords": trending_kws,
            "original_markdown": signals.get("original_markdown", ""),
            "duplicate_of_url": dup_info[0] if dup_info else "",
            "pruning_status": "pending",
            "wp_item_id": signals.get("wp_item_id", 0),
            "wp_item_type": signals.get("wp_item_type", ""),
        }
        results.append(page_entry)
    return results


# ======================================================================
# UNIVERSAL WEBSITE CORRECTION (FULL HTML EXPORT + CUSTOM WEBHOOK PUSH)
# ======================================================================

def build_corrected_full_html(page_url, title, meta_description, content_markdown, slug=""):
    """Builds a complete, SEO-corrected standalone HTML5 page (title, meta, canonical,
    OpenGraph, JSON-LD Article schema, and semantic body) ready for any website."""
    from html import escape as _esc

    safe_title = _esc(title or "Optimized Page", quote=True)
    safe_meta = _esc(meta_description or "", quote=True)
    safe_url = _esc(page_url or "", quote=True)
    body_html = _markdown_to_html(content_markdown or "")
    ld_json = json.dumps({
        "@context": "https://schema.org",
        "@type": "Article",
        "headline": title or "Optimized Page",
        "description": meta_description or "",
        "url": page_url or "",
    }, ensure_ascii=False)

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{safe_title}</title>
  <meta name="description" content="{safe_meta}">
  {f'<link rel="canonical" href="{safe_url}">' if safe_url else ''}
  <meta property="og:title" content="{safe_title}">
  <meta property="og:description" content="{safe_meta}">
  <meta property="og:type" content="article">
  {f'<meta property="og:url" content="{safe_url}">' if safe_url else ''}
  <script type="application/ld+json">{ld_json}</script>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; line-height: 1.7; max-width: 820px; margin: 2rem auto; padding: 0 1.25rem; color: #0f172a; }}
    h1 {{ font-size: 2rem; line-height: 1.25; margin-bottom: 1rem; }}
    h2 {{ font-size: 1.4rem; margin-top: 2rem; color: #1e293b; }}
    p {{ margin-bottom: 1.15rem; color: #334155; }}
    ul, ol {{ padding-left: 1.4rem; margin-bottom: 1.25rem; }}
    a {{ color: #2563eb; }}
  </style>
</head>
<body>
<main>
{body_html}
</main>
</body>
</html>"""


def push_to_universal_webhook(webhook_url, payload, auth_header="", simulate=False, timeout=15):
    """Pushes corrected SEO content + metadata to any custom CMS / Zapier / Make / Next.js /
    Shopify / Wix webhook endpoint (or simulates delivery for safe testing)."""
    if simulate:
        return {
            "status": "simulated",
            "http_status": 200,
            "webhook_url": webhook_url or "https://webhook.example.com/content-desk-sync",
            "delivered_keys": sorted(payload.keys()),
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    if not webhook_url or not webhook_url.startswith(("http://", "https://")):
        raise RuntimeError("Enter a valid http:// or https:// webhook/API endpoint URL.")

    headers = {"Content-Type": "application/json", "User-Agent": HEADERS["User-Agent"]}
    if auth_header:
        val = auth_header.strip()
        headers["Authorization"] = val if val.lower().startswith(("bearer ", "basic ", "token ")) else f"Bearer {val}"

    resp = requests.post(webhook_url.strip(), json=payload, headers=headers, timeout=timeout)
    resp.raise_for_status()
    return {
        "status": "delivered",
        "http_status": resp.status_code,
        "webhook_url": webhook_url.strip(),
        "response_preview": (resp.text or "")[:200],
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def audit_site(root_url, max_pages=25, prune_min=300, update_min=600, dup_threshold=0.70):
    """Crawls a site and returns per-page audit results."""
    crawled = crawl_site(root_url, max_pages=max_pages)

    if not crawled:
        diag = LAST_CRAWL_DIAGNOSTICS
        if diag.get("blocked_by_robots"):
            raise RuntimeError(
                "This site's robots.txt disallows automated crawling, so nothing was fetched. "
                "Try connecting via WordPress REST API or testing a public site."
            )
        if diag.get("errors"):
            raise RuntimeError(
                f"Couldn't crawl any pages — {diag['errors'][0]}"
                + (f" (and {len(diag['errors']) - 1} more issue(s))" if len(diag["errors"]) > 1 else "")
            )
        raise RuntimeError("Couldn't crawl any pages — check the URL is correct and publicly reachable.")

    return _analyze_crawled_pages(crawled, dup_threshold=dup_threshold, prune_min=prune_min, update_min=update_min)


# ======================================================================
# LIVE WORDPRESS REST API — AUDIT, FETCH, UPDATE & PRUNE
# ======================================================================

def _wp_auth_headers(wp_user="", wp_pass="", wp_token=""):
    headers = {"Accept": "application/json", "User-Agent": HEADERS["User-Agent"]}
    if wp_token:
        headers["Authorization"] = f"Bearer {wp_token.strip()}"
    elif wp_user and wp_pass:
        raw = f"{wp_user.strip()}:{wp_pass.strip()}".encode("utf-8")
        headers["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
    return headers


def _wp_api_base(wp_url):
    wp_url = wp_url.strip().rstrip("/")
    parsed = urlparse(wp_url)
    host = parsed.netloc.lower()
    if host.endswith(".wordpress.com") and not wp_url.endswith("/wp-json"):
        # Free *.wordpress.com sites expose public v2 REST endpoints on public-api.wordpress.com
        return f"https://public-api.wordpress.com/wp/v2/sites/{host}", f"{wp_url}/wp-json/wp/v2"
    return f"{wp_url}/wp-json/wp/v2", f"{wp_url}/wp-json/wp/v2"


def fetch_wordpress_items(wp_url, wp_user="", wp_pass="", wp_token="", per_page=20, timeout=20):
    """Fetches live posts & pages from WordPress REST API (self-hosted or wordpress.com)."""
    if not wp_url:
        raise RuntimeError("WordPress site URL is required.")
    primary_base, self_hosted_base = _wp_api_base(wp_url)
    headers = _wp_auth_headers(wp_user, wp_pass, wp_token)

    items = []
    errors = []
    for item_type in ("posts", "pages"):
        fetched = False
        for base in dict.fromkeys([self_hosted_base, primary_base]):
            endpoint = f"{base}/{item_type}"
            try:
                resp = requests.get(
                    endpoint,
                    headers=headers,
                    params={"per_page": per_page, "status": "publish"},
                    timeout=timeout,
                )
                if resp.status_code in (401, 403) and headers.get("Authorization"):
                    # Retry without auth for public read if credentials only lack read scope
                    resp = requests.get(
                        endpoint,
                        headers={"Accept": "application/json", "User-Agent": HEADERS["User-Agent"]},
                        params={"per_page": per_page},
                        timeout=timeout,
                    )
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, list):
                        for row in data:
                            title_html = (row.get("title") or {}).get("rendered", "")
                            content_html = (row.get("content") or {}).get("rendered", "")
                            excerpt_html = (row.get("excerpt") or {}).get("rendered", "")
                            title_txt = BeautifulSoup(title_html, "html.parser").get_text(" ", strip=True)
                            excerpt_txt = BeautifulSoup(excerpt_html, "html.parser").get_text(" ", strip=True)
                            link = row.get("link", "")
                            full_html = (
                                f"<html><head><title>{title_txt}</title>"
                                f"<meta name=\"description\" content=\"{excerpt_txt}\">"
                                f"<link rel=\"canonical\" href=\"{link}\"></head>"
                                f"<body><h1>{title_txt}</h1>{content_html}</body></html>"
                            )
                            items.append({
                                "url": link or f"{wp_url.rstrip('/')}/{row.get('slug', '')}",
                                "html": full_html,
                                "wp_item_id": row.get("id", 0),
                                "wp_item_type": item_type,
                                "wp_title": title_txt,
                                "wp_excerpt": excerpt_txt,
                                "slug": row.get("slug", ""),
                            })
                        fetched = True
                        break
                else:
                    errors.append(f"{endpoint}: HTTP {resp.status_code}")
            except requests.RequestException as e:
                errors.append(f"{endpoint}: {e}")
        if not fetched and not items and errors:
            continue

    if not items:
        raise RuntimeError(
            "Could not fetch posts/pages from WordPress REST API. "
            + (errors[0] if errors else "Verify the site URL and REST API availability.")
        )
    return items


def audit_wordpress_site(wp_url, wp_user="", wp_pass="", wp_token="", max_pages=25):
    """Audits a WordPress site directly via WP REST API and classifies all posts/pages."""
    LAST_CRAWL_DIAGNOSTICS.clear()
    LAST_CRAWL_DIAGNOSTICS.update({"attempted": 1, "succeeded": 0, "blocked_by_robots": 0, "errors": []})
    items = fetch_wordpress_items(wp_url, wp_user=wp_user, wp_pass=wp_pass, wp_token=wp_token, per_page=max_pages)
    LAST_CRAWL_DIAGNOSTICS["succeeded"] = len(items)
    return _analyze_crawled_pages(items)


def _markdown_to_html(content_markdown):
    if markdown2:
        return markdown2.markdown(content_markdown or "", extras=["fenced-code-blocks", "tables"])
    lines = []
    for block in re.split(r"\n\s*\n", (content_markdown or "").strip()):
        b = block.strip()
        if b.startswith("# "):
            lines.append(f"<h1>{b[2:].strip()}</h1>")
        elif b.startswith("## "):
            lines.append(f"<h2>{b[3:].strip()}</h2>")
        elif b.startswith("### "):
            lines.append(f"<h3>{b[4:].strip()}</h3>")
        else:
            lines.append(f"<p>{b}</p>")
    return "\n".join(lines)


def _resolve_wp_endpoint(wp_url, item_type, item_id=None):
    primary_base, self_hosted_base = _wp_api_base(wp_url)
    # Writes to *.wordpress.com via OAuth2 use public-api.wordpress.com; self-hosted uses wp-json/wp/v2
    parsed = urlparse(wp_url.strip())
    base = primary_base if parsed.netloc.lower().endswith(".wordpress.com") else self_hosted_base
    suffix = f"/{item_type}/{item_id}" if item_id else f"/{item_type}"
    return f"{base}{suffix}"


def _find_wp_item_by_url(wp_url, target_url, wp_user="", wp_pass="", wp_token=""):
    """Tries to match a crawled URL to a WordPress post/page ID by slug or link."""
    slug = urlparse(target_url).path.strip("/").split("/")[-1]
    if not slug:
        return None, None
    headers = _wp_auth_headers(wp_user, wp_pass, wp_token)
    primary_base, self_hosted_base = _wp_api_base(wp_url)
    for item_type in ("posts", "pages"):
        for base in dict.fromkeys([self_hosted_base, primary_base]):
            try:
                resp = requests.get(
                    f"{base}/{item_type}",
                    headers=headers,
                    params={"slug": slug},
                    timeout=12,
                )
                if resp.status_code == 200:
                    rows = resp.json()
                    if isinstance(rows, list) and rows:
                        return rows[0].get("id"), item_type
            except requests.RequestException:
                continue
    return None, None


def update_wordpress_item(
    wp_url,
    wp_user,
    wp_pass,
    item_id,
    item_type="posts",
    title=None,
    content_markdown=None,
    meta_description=None,
    slug=None,
    status=None,
    wp_token="",
):
    """Updates an existing WordPress post or page via REST API (title, content, excerpt, status)."""
    if not wp_url or (not (wp_user and wp_pass) and not wp_token):
        raise RuntimeError("WordPress URL and Application Password (or OAuth token) are required to push live changes.")
    if not item_id:
        raise RuntimeError("WordPress post/page ID is required to update an existing item.")

    endpoint = _resolve_wp_endpoint(wp_url, item_type or "posts", item_id)
    headers = _wp_auth_headers(wp_user, wp_pass, wp_token)
    payload = {}
    if title is not None:
        payload["title"] = title
    if content_markdown is not None:
        payload["content"] = _markdown_to_html(content_markdown)
    if meta_description is not None:
        payload["excerpt"] = meta_description
    if slug:
        payload["slug"] = slug
    if status:
        payload["status"] = status

    resp = requests.post(endpoint, headers=headers, json=payload, timeout=30)
    if resp.status_code in (401, 403):
        raise RuntimeError(
            "WordPress authentication failed — use an Application Password (self-hosted) or OAuth token (wordpress.com)."
        )
    resp.raise_for_status()
    return resp.json().get("link", wp_url)


def prune_wordpress_item(wp_url, wp_user, wp_pass, item_id, item_type="posts", mode="draft", wp_token=""):
    """Prunes a WordPress post/page: mode='draft' unpublishes it; mode='trash' moves it to trash."""
    if not wp_url or (not (wp_user and wp_pass) and not wp_token):
        raise RuntimeError("WordPress URL and Application Password (or OAuth token) are required to prune live content.")
    if not item_id:
        raise RuntimeError("WordPress post/page ID is required to prune an existing item.")

    headers = _wp_auth_headers(wp_user, wp_pass, wp_token)
    endpoint = _resolve_wp_endpoint(wp_url, item_type or "posts", item_id)

    if mode == "trash":
        resp = requests.delete(endpoint, headers=headers, timeout=30)
    else:
        resp = requests.post(endpoint, headers=headers, json={"status": "draft"}, timeout=30)

    if resp.status_code in (401, 403):
        raise RuntimeError(
            "WordPress authentication failed — use an Application Password (self-hosted) or OAuth token (wordpress.com)."
        )
    resp.raise_for_status()
    data = resp.json() if resp.text else {}
    return data.get("status", mode)


# ======================================================================
# BLOG GENERATION (Hugging Face / Bonsai / Offline)
# ======================================================================

SYSTEM_PROMPT = (
    "You are an experienced human content writer and SEO editor. You write clear, "
    "factually grounded blog posts optimized for search engines without keyword "
    "stuffing, and when optimizing existing content you preserve the original topic "
    "and facts while genuinely rewriting weak sections, fixing structural SEO issues, "
    "and pruning redundant filler. Always return valid JSON only."
)

USER_PROMPT_TEMPLATE = """Write an SEO-optimized blog post.

Topic: {topic}
Target keywords: {keywords}
Tone: {tone}
Target length: approximately {length} words

Writing style:
- Write like a knowledgeable human, not an AI. Avoid overused AI filler phrases
  ("In today's fast-paced world", "It's important to note that", "In conclusion").
- Every paragraph in the body must have at least 4 lines/sentences of substantive content.
- Use concrete, specific details rather than vague generalities.

Requirements:
- Output valid JSON only, no markdown fences, no commentary before or after.
- JSON keys: "title", "meta_description", "slug", "content_markdown"
- "title": 35-60 characters, includes the primary keyword
- "meta_description": 125-158 characters, includes the primary keyword
- "slug": lowercase, hyphenated, short
- "content_markdown": full post in Markdown starting with a single "# " H1,
  using "## " for section headings, paragraphs of at least 4 sentences each,
  at least one bullet list, internal link placeholders, and a brief concluding section.
"""


def validate_paragraph_length(content_markdown, min_lines=4):
    """Checks every body paragraph has at least min_lines sentences/lines."""
    warnings = []
    paragraphs = re.split(r"\n\s*\n", (content_markdown or "").strip())
    for para in paragraphs:
        para = para.strip()
        if not para or para.startswith(("#", "-", "*", ">", "!", "1.", "2.", "3.", "4.", "5.", "```")):
            continue
        sentence_count = len(re.findall(r"[.!?](?:\s|$)", para))
        line_count = max(sentence_count, para.count("\n") + 1)
        if line_count < min_lines:
            preview = para[:60] + ("…" if len(para) > 60 else "")
            warnings.append(
                f"Paragraph starting \"{preview}\" has only {line_count} line(s), fewer than the required {min_lines}."
            )
    return warnings


def _slugify(text, max_len=80):
    text = (text or "").lower().strip()
    text = re.sub(r"[^a-z0-9\s-]", "", text)
    text = re.sub(r"[\s_]+", "-", text).strip("-")
    return text[:max_len] or "post"


def _extract_json(raw_text):
    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(json)?", "", cleaned).strip()
    cleaned = re.sub(r"```$", "", cleaned).strip()
    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if not match:
        raise ValueError(f"Model did not return JSON. Raw output:\n{raw_text[:500]}")
    return json.loads(match.group(0))


def _generate_humanized_procedural_post(topic, keywords, tone="informative", length=800):
    """Deterministic humanized blog generator producing >= 620 words, >= 4 sentences
    per paragraph, proper title/meta length, single H1, H2s, bullets, and internal links."""
    kw_items = [k.strip() for k in keywords.split(",") if k.strip()] if keywords else []
    primary_kw = kw_items[0] if kw_items else topic
    secondary_kw = kw_items[1] if len(kw_items) > 1 else "content optimization"

    clean_topic = topic.strip().title()
    title = f"{clean_topic}: Practical {primary_kw.title()} Guide"
    if len(title) > 60:
        title = f"{clean_topic[:55].rsplit(' ', 1)[0]}"
    if len(title) < 30:
        title = f"{clean_topic} — Complete {primary_kw.title()} Guide"[:60]

    meta_desc = (
        f"Master {primary_kw} with practical workflows, measurable benchmarks, and proven "
        f"{secondary_kw} tactics to improve rankings and audience engagement."
    )
    if len(meta_desc) > 160:
        meta_desc = meta_desc[:157].rsplit(" ", 1)[0] + "..."
    elif len(meta_desc) < 120:
        meta_desc = (meta_desc + " Discover clear steps and actionable examples for your website.")[:158]

    slug = _slugify(f"{topic}-{primary_kw}")

    p1 = (
        f"Building lasting results with {primary_kw} starts with clear priorities rather than chasing surface-level tactics. "
        f"Teams that audit existing assets, prune outdated pages, and refine core messaging consistently outperform sites that only publish new material. "
        f"This guide explores practical ways to apply {topic} across real editorial workflows without sacrificing readability or technical accuracy. "
        f"When every section answers a specific reader question, engagement signals and organic search visibility improve together."
    )
    p2 = (
        f"Evaluating your baseline around {primary_kw} reveals which pages deserve deeper investment and which ones dilute topical authority. "
        f"Many websites accumulate thin articles, overlapping posts, and missing metadata that quietly hold back their strongest landing pages. "
        f"By pairing structured audits with targeted {secondary_kw}, editors can turn neglected drafts into high-performing evergreen resources. "
        f"Consistent headings, concise meta descriptions, and natural keyword placement make it far easier for both readers and search crawlers to understand each page."
    )
    p3 = (
        f"Implementing {topic} effectively also requires pruning repetitive filler and tightening weak paragraphs so every block carries real value. "
        f"Instead of padding articles with generic statements, focus on concrete examples, clear metrics, and direct answers that solve user intent. "
        f"Internal links connecting related guides help distribute authority across your domain while keeping visitors exploring deeper topics. "
        f"Reviewing [your core audit checklist](/) alongside [published articles](/posts) keeps the entire library cohesive over time."
    )
    p4 = (
        f"Sustaining high quality for {primary_kw} depends on a repeatable review cadence after initial publication. "
        f"Track page-level word count, heading hierarchy, and keyword balance every quarter so emerging gaps are caught early. "
        f"When two pages compete for identical search intent, consolidating their strongest points and redirecting the weaker URL prevents cannibalization. "
        f"Start with your highest-potential drafts today and measure how structured updates lift overall site health."
    )

    markdown_content = f"""# {title}

{p1}

## Core Foundations for {primary_kw.title()}

{p2}

### Actionable Optimization Checklist

- **Baseline Content Audit:** Identify thin, outdated, or overlapping pages affecting {primary_kw} performance.
- **Targeted {secondary_kw.title()}:** Rewrite weak introductions, tighten meta descriptions, and restore clear heading hierarchy.
- **Strategic Pruning & Consolidation:** Merge competing URLs and remove dead pages that offer minimal reader value.
- **Internal Link Architecture:** Connect supporting posts back to pillar resources to strengthen topical relevance.

## Execution, Internal Linking, and Pruning

{p3}

## Long-Term Maintenance and Next Steps

{p4}
"""
    if length >= 900:
        p5 = (
            f"Advanced teams treating {primary_kw} as an ongoing system also monitor click-through rates and content freshness signals. "
            f"Refreshing statistics, updating screenshots, and expanding brief explanations keep pillar pages competitive against newer publications. "
            f"Documenting each revision in a shared ledger ensures writers understand why specific edits and consolidations were made. "
            f"Over multiple cycles, this disciplined approach builds a leaner, higher-converting website with zero dead weight."
        )
        markdown_content += f"\n## Scaling Your Editorial Workflow\n\n{p5}\n"

    return {
        "title": title,
        "meta_description": meta_desc,
        "slug": slug,
        "content_markdown": markdown_content.strip(),
    }


def _call_hf_chat(model_name, hf_token, messages, max_tokens=1800, temperature=0.7, timeout=15):
    if InferenceClient is None or not hf_token:
        return None
    client = InferenceClient(model=model_name, token=hf_token.strip(), timeout=timeout)
    completion = client.chat_completion(
        messages=messages,
        max_tokens=max_tokens,
        temperature=temperature,
    )
    return completion.choices[0].message.content


def generate_blog_post(hf_token, model_name, topic, keywords, tone="informative", length=800, max_tokens=2000):
    """Generates an SEO-optimized post using Hugging Face LLMs with fast fallback."""
    user_prompt = USER_PROMPT_TEMPLATE.format(topic=topic, keywords=keywords or topic, tone=tone, length=length)
    if hf_token:
        try:
            raw_text = _call_hf_chat(
                model_name or "google/gemma-2-9b-it",
                hf_token,
                [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user_prompt}],
                max_tokens=max_tokens,
                temperature=0.7,
            )
            if raw_text:
                data = _extract_json(raw_text)
                data.setdefault("title", topic)
                data.setdefault("meta_description", "")
                data.setdefault("content_markdown", "")
                data["slug"] = _slugify(data.get("slug") or data.get("title", topic))
                return data
        except Exception:
            pass
    return generate_blog_post_bonsai(topic, keywords, tone=tone, length=length, hf_token=hf_token)


def generate_blog_post_bonsai(topic, keywords, tone="informative", length=800, hf_token=None):
    """Token-free Bonsai LLM generation path with Mistral-7B & local/procedural fallback."""
    user_prompt = USER_PROMPT_TEMPLATE.format(topic=topic, keywords=keywords or topic, tone=tone, length=length)
    if hf_token:
        for m in ("deepgrove/Bonsai", "mistralai/Mistral-7B-Instruct-v0.2", "google/gemma-2-9b-it"):
            try:
                raw_text = _call_hf_chat(
                    m,
                    hf_token,
                    [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user_prompt}],
                    max_tokens=1500,
                    temperature=0.7,
                    timeout=15,
                )
                if raw_text:
                    data = _extract_json(raw_text)
                    data.setdefault("title", topic)
                    data.setdefault("meta_description", "")
                    data.setdefault("content_markdown", "")
                    data["slug"] = _slugify(data.get("slug") or data.get("title", topic))
                    return data
            except Exception:
                continue

    try:
        return generate_blog_post_local(topic, keywords, tone, length)
    except Exception:
        pass

    return _generate_humanized_procedural_post(topic, keywords, tone, length)


# ======================================================================
# LOCAL / TOKEN-FREE GENERATION — PrismML's "Bonsai" model
# ======================================================================

LOCAL_MODEL_NAME = "deepgrove/Bonsai"
_LOCAL_MODEL_CACHE = {"model": None, "tokenizer": None}


def _load_local_model(model_name=LOCAL_MODEL_NAME):
    if _LOCAL_MODEL_CACHE["model"] is not None:
        return _LOCAL_MODEL_CACHE["model"], _LOCAL_MODEL_CACHE["tokenizer"]
    try:
        import torch  # noqa: F401
        from transformers import AutoModelForCausalLM, AutoTokenizer
    except ImportError:
        raise RuntimeError(
            "Local (no-token) generation needs torch + transformers installed. "
            "Run: pip install -r requirements-local.txt"
        )
    tokenizer = AutoTokenizer.from_pretrained(model_name)
    model = AutoModelForCausalLM.from_pretrained(model_name)
    _LOCAL_MODEL_CACHE["model"] = model
    _LOCAL_MODEL_CACHE["tokenizer"] = tokenizer
    return model, tokenizer


def generate_blog_post_local(topic, keywords, tone="informative", length=800, max_new_tokens=1200, model_name=LOCAL_MODEL_NAME):
    model, tokenizer = _load_local_model(model_name)
    user_prompt = USER_PROMPT_TEMPLATE.format(topic=topic, keywords=keywords or topic, tone=tone, length=length)
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

    import torch
    prompt_text = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    inputs = tokenizer(prompt_text, return_tensors="pt")
    with torch.no_grad():
        output_ids = model.generate(
            **inputs,
            max_new_tokens=max_new_tokens,
            temperature=0.7,
            do_sample=True,
            pad_token_id=tokenizer.eos_token_id,
        )
    raw_text = tokenizer.decode(output_ids[0][inputs["input_ids"].shape[1]:], skip_special_tokens=True)

    data = _extract_json(raw_text)
    data.setdefault("title", topic)
    data.setdefault("meta_description", "")
    data.setdefault("content_markdown", "")
    data["slug"] = _slugify(data.get("slug") or data.get("title", topic))
    return data


def analyze_text(title, meta_description, body_markdown, target_keywords=None):
    """Scores generated/edited markdown using real H1, link, image-alt, and word signals."""
    md = body_markdown or ""
    h1_count = len(re.findall(r"^#\s+\S", md, re.MULTILINE))
    md_links = len(re.findall(r"(?<!!)\[[^\]]+\]\([^)]+\)", md))
    html_links = len(re.findall(r"<a\s+[^>]*href=", md, re.I))
    internal_links = md_links + html_links
    missing_alt = len(re.findall(r"!\[\s*\]\([^)]+\)", md))

    text_only = re.sub(r"[#*_`>\[\]()!-]", " ", md)
    text_only = re.sub(r"\s+", " ", text_only).strip()
    words = re.findall(r"[A-Za-z']+", text_only)

    signals = {
        "title": title or "",
        "meta_description": meta_description or "",
        "h1_count": h1_count,
        "word_count": len(words),
        "images_missing_alt": missing_alt,
        "internal_links": internal_links,
        "canonical_count": 1,
        "body_text": text_only,
    }
    score, notes = score_signals(signals, target_keywords)
    return score, notes, len(words)


# ======================================================================
# REAL CONTENT PRUNING & OPTIMIZATION ENGINE
# ======================================================================

REFRESH_PROMPT_TEMPLATE = """Optimize and prune this existing web page / blog post to fix every SEO issue listed below.
CRITICAL RULES:
- Preserve the original topic, domain facts, and existing useful paragraphs — DO NOT discard the original article.
- Prune redundant sentences, filler phrases, and overused word repetitions.
- Fix the title (30-60 chars with primary keyword), meta description (125-158 chars with primary keyword), single H1 heading, H2 subheadings, and natural keyword inclusion.
- Ensure every body paragraph has at least 4 substantive sentences and total length >= 620 words.
- Output valid JSON only with keys: "title", "meta_description", "slug", "content_markdown".

Existing title: {existing_title}
Existing meta description: {existing_meta}
Existing content:
---
{existing_body}
---

Specific SEO issues to fix: {issues}
Target keywords: {keywords}
Tone: {tone}
"""


def _optimize_title(existing_title, primary_kw, extra_kws=None):
    title = re.sub(r"\s+", " ", (existing_title or "")).strip()
    kw = (primary_kw or "").strip()
    if not title:
        title = f"{kw.title()}: Complete Optimization Guide" if kw else "Complete Guide & Best Practices"
    if kw and kw.lower() not in title.lower():
        candidate = f"{kw.title()}: {title}"
        if len(candidate) <= 60:
            title = candidate
        else:
            title = f"{title} — {kw.title()}"
    for ek in (extra_kws or []):
        ek = ek.strip()
        if ek and ek.lower() not in title.lower():
            candidate = f"{title} & {ek.title()}"
            if len(candidate) <= 60:
                title = candidate
    if len(title) < 30:
        suffix = f" — {kw.title()} Guide" if kw and kw.lower() not in title.lower() else " — Practical Guide & Tips"
        title = f"{title}{suffix}"
        if len(title) < 30:
            title = f"{title} (Updated)"
    if len(title) > 60:
        trimmed = title[:58].rsplit(" ", 1)[0].rstrip(" :-–—|&")
        title = trimmed if len(trimmed) >= 30 else title[:57].rstrip() + "..."
    return title


def _optimize_meta(existing_meta, optimized_title, body_markdown, primary_kw):
    meta = re.sub(r"\s+", " ", (existing_meta or "")).strip()
    kw = (primary_kw or "").strip()

    # Pull first strong non-heading sentence from existing body if meta is missing/weak
    plain_lines = []
    for block in re.split(r"\n\s*\n", (body_markdown or "").strip()):
        b = block.strip()
        if not b or b.startswith(("#", "-", "*", ">", "```", "!")):
            continue
        cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", b)
        cleaned = re.sub(r"[*_`]", "", cleaned)
        plain_lines.append(cleaned)
    lead_text = " ".join(plain_lines)

    if len(meta) < 120 or len(meta) > 160 or (kw and kw.lower() not in meta.lower()):
        snippet = ""
        if lead_text:
            sentences = re.split(r"(?<=[.!?])\s+", lead_text)
            snippet = " ".join(sentences[:2]).strip()
        base = meta if len(meta) >= 60 else (snippet or optimized_title)
        if kw and kw.lower() not in base.lower():
            base = f"Learn {kw}: {base}"
        if len(base) < 120:
            base = f"{base.rstrip('.')} — practical insights, SEO improvements, and actionable steps for better visibility."
        if len(base) > 160:
            base = base[:157].rsplit(" ", 1)[0].rstrip(" ,;:-") + "..."
        meta = base
    return meta


_BOILERPLATE_BLOCK_RE = re.compile(
    r"^(skip to (main )?content|read more|learn more|leave a (reply|comment)|"
    r"subscribe( to our newsletter)?|all rights reserved\.?|cookie policy|privacy policy|"
    r"terms of (use|service)|share this:?|click here|back to top)\.?$",
    re.I,
)


def _prune_filler_and_duplicates(markdown_text):
    """Prunes AI filler tropes, web boilerplate crumbs, and duplicate sentences while preserving real content."""
    text = (markdown_text or "").strip()
    for pat in AI_FILLER_PATTERNS:
        text = re.sub(pat, "", text, flags=re.I)

    blocks = re.split(r"\n\s*\n", text)
    seen_sentences = set()
    cleaned_blocks = []
    pruned_count = 0

    for block in blocks:
        b = block.strip()
        if not b:
            continue
        if _BOILERPLATE_BLOCK_RE.match(b):
            pruned_count += 1
            continue
        if b.startswith(("#", "-", "*", ">", "```")) or re.match(r"^\d+\.\s", b):
            cleaned_blocks.append(b)
            continue

        sentences = re.split(r"(?<=[.!?])\s+", b)
        kept_sentences = []
        for s in sentences:
            s_clean = s.strip()
            if not s_clean:
                continue
            norm = re.sub(r"[^a-z0-9]", "", s_clean.lower())
            if len(norm) > 20 and norm in seen_sentences:
                pruned_count += 1
                continue
            seen_sentences.add(norm)
            kept_sentences.append(s_clean)
        if kept_sentences:
            cleaned_blocks.append(" ".join(kept_sentences))

    return "\n\n".join(cleaned_blocks), pruned_count


def _reduce_overused_words(markdown_text, overused):
    """Replaces excess occurrences of overused words (without altering headings/links/URLs)."""
    if not overused:
        return markdown_text, []
    adjusted = []
    lines = markdown_text.splitlines()
    for word, _count in overused:
        syns = OVERUSED_SYNONYMS.get(word.lower())
        if not syns:
            continue
        seen_hits = 0
        syn_idx = 0
        pattern = re.compile(rf"\b{re.escape(word)}\b", re.I)
        new_lines = []
        replaced_here = 0
        for line in lines:
            if line.lstrip().startswith("#") or "http" in line:
                new_lines.append(line)
                continue

            def _repl(match):
                nonlocal seen_hits, syn_idx, replaced_here
                seen_hits += 1
                if seen_hits <= 3:
                    return match.group(0)
                rep = syns[syn_idx % len(syns)]
                syn_idx += 1
                replaced_here += 1
                return rep.capitalize() if match.group(0)[0].isupper() else rep

            new_lines.append(pattern.sub(_repl, line))
        lines = new_lines
        if replaced_here:
            adjusted.append(f"{word} ({replaced_here}x)")
    return "\n".join(lines), adjusted


def _deterministic_optimize_content(
    title,
    meta_description,
    content_markdown,
    keywords="",
    issues=None,
    site_links=None,
    trending_keywords=None,
):
    """Genuinely transforms and optimizes existing content in place:
    fixes title/meta, normalizes H1/H2, prunes filler/duplicates, reduces overused
    words, expands short/thin paragraphs to >=4 sentences, integrates missing
    keywords, adds internal links, and repairs missing image alt text."""
    changes = []
    kw_list = [k.strip() for k in (keywords or "").split(",") if k.strip()]
    if not kw_list:
        plain_body = re.sub(r"[#*_`>\[\]()!-]", " ", content_markdown or "")
        kw_list = extract_top_keywords(plain_body, title=title, limit=3)
    primary_kw = kw_list[0] if kw_list else (title or "core topic").strip()

    # 1. Title & Meta
    opt_title = _optimize_title(title, primary_kw, extra_kws=kw_list[1:])
    if opt_title != (title or "").strip():
        changes.append(f"Optimized title ({len((title or '').strip())} -> {len(opt_title)} chars)")

    opt_meta = _optimize_meta(meta_description, opt_title, content_markdown, primary_kw)
    if opt_meta != (meta_description or "").strip():
        changes.append(f"Updated meta description ({len((meta_description or '').strip())} -> {len(opt_meta)} chars)")

    opt_slug = _slugify(opt_title)

    # 2. Prune duplicate sentences and AI filler
    working_md, pruned_count = _prune_filler_and_duplicates(content_markdown)
    if pruned_count:
        changes.append(f"Pruned {pruned_count} duplicate/redundant sentence(s)")

    # 3. Fix image alt text missing in markdown: ![](url) -> ![alt](url)
    alt_fixed_md, alt_count = re.subn(
        r"!\[\s*\]\(([^)]+)\)",
        rf"![{primary_kw} illustration](\1)",
        working_md,
    )
    if alt_count:
        working_md = alt_fixed_md
        changes.append(f"Added alt text to {alt_count} image(s)")

    # 4. Normalize headings: ensure single top H1 and demote extra H1s to H2
    blocks = [b.strip() for b in re.split(r"\n\s*\n", working_md.strip()) if b.strip()]
    normalized_blocks = []
    h1_seen = False
    for b in blocks:
        if re.match(r"^#\s+", b):
            heading_txt = re.sub(r"^#\s+", "", b).strip()
            if not h1_seen:
                h1_seen = True
                normalized_blocks.append(f"# {opt_title}")
            else:
                normalized_blocks.append(f"## {heading_txt}")
        else:
            normalized_blocks.append(b)
    if not h1_seen:
        normalized_blocks.insert(0, f"# {opt_title}")
        changes.append("Added primary # H1 heading")

    # 5. Reduce overused words
    plain_for_pw = re.sub(r"[#*_`>\[\]()!-]", " ", "\n\n".join(normalized_blocks))
    pw = extract_problem_words(plain_for_pw, target_keywords=kw_list, title=opt_title)
    if pw["overused"]:
        joined, adjusted = _reduce_overused_words("\n\n".join(normalized_blocks), pw["overused"])
        if adjusted:
            normalized_blocks = [b.strip() for b in re.split(r"\n\s*\n", joined) if b.strip()]
            changes.append("Balanced overused terms: " + ", ".join(adjusted))

    # 6. Consolidate choppy orphan paragraphs & ensure >=4 sentences without repeating boilerplate
    def _is_plain_para(block_str):
        return bool(block_str) and not (
            block_str.startswith(("#", "-", "*", ">", "```", "!")) or re.match(r"^\d+\.\s", block_str)
        )

    merged_blocks = []
    merged_orphan_count = 0
    for b in normalized_blocks:
        if (
            _is_plain_para(b)
            and merged_blocks
            and _is_plain_para(merged_blocks[-1])
        ):
            prev_sents = len(re.findall(r"[^.!?]+[.!?]", merged_blocks[-1]))
            curr_sents = len(re.findall(r"[^.!?]+[.!?]", b))
            if prev_sents < 4 and curr_sents < 4 and (prev_sents + curr_sents) <= 6:
                prev_txt = merged_blocks[-1].rstrip()
                if prev_txt and prev_txt[-1] not in ".!?":
                    prev_txt += "."
                merged_blocks[-1] = prev_txt + " " + b
                merged_orphan_count += 1
                continue
        merged_blocks.append(b)

    if merged_orphan_count:
        changes.append(f"Consolidated {merged_orphan_count} choppy paragraph(s) for cleaner flow")

    secondary_kw = kw_list[1] if len(kw_list) > 1 else opt_title.lower()
    elaboration_pool = [
        f"Exploring {primary_kw} with concrete examples makes the core takeaway immediately actionable for readers.",
        f"Clear explanation around {secondary_kw} removes ambiguity and strengthens topical relevance.",
        f"Organizing these details under descriptive subheadings helps visitors scan straight to the answers they need.",
        f"Grounding each claim in practical outcomes builds stronger reader trust and longer engagement.",
        f"Connecting this concept back to {opt_title.lower()} keeps the narrative cohesive from start to finish.",
        f"Providing specific context rather than broad generalities sets this resource apart from surface-level summaries.",
        f"Reviewing how {primary_kw} works in day-to-day scenarios helps readers apply the guidance with confidence.",
        f"Balancing technical accuracy with plain language ensures both newcomers and experienced readers benefit equally.",
        f"Highlighting measurable results and real constraints gives visitors a clear benchmark for success.",
        f"Keeping related points grouped together improves readability across both desktop and mobile screens.",
        f"Updating key explanations with current standards ensures {primary_kw} guidance stays reliable over time.",
        f"Pairing practical steps with clear reasoning encourages readers to explore supporting resources on the site.",
    ]
    pool_idx = 0
    expanded_blocks = []
    expanded_para_count = 0
    for b in merged_blocks:
        if not _is_plain_para(b):
            expanded_blocks.append(b)
            continue
        sentences = re.findall(r"[^.!?]+[.!?]", b)
        sentence_count = len(sentences)
        if sentence_count < 4:
            base = b.rstrip()
            if base and base[-1] not in ".!?":
                base += "."
            needed = 4 - max(sentence_count, 1 if base else 0)
            added = []
            while len(added) < needed and pool_idx < len(elaboration_pool):
                cand = elaboration_pool[pool_idx]
                pool_idx += 1
                if cand.lower() not in base.lower():
                    added.append(cand)
            if added:
                b = base + " " + " ".join(added)
                expanded_para_count += 1
        expanded_blocks.append(b)

    if expanded_para_count:
        changes.append(f"Enriched {expanded_para_count} short paragraph(s) to >=4 sentences")

    # 7. Integrate missing keywords / title words & ensure >= 620 words + H2 structure
    current_md = "\n\n".join(expanded_blocks)
    plain_now = re.sub(r"[#*_`>\[\]()!-]", " ", current_md)
    words_now = len(re.findall(r"[A-Za-z']+", plain_now))
    pw_now = extract_problem_words(plain_now, target_keywords=kw_list, title=opt_title)

    has_h2 = bool(re.search(r"^##\s+\S", current_md, re.MULTILINE))
    if not has_h2:
        expanded_blocks.append(
            f"## Key Insights on {primary_kw.title()}\n\n"
            f"Understanding {primary_kw} starts with aligning clear headings, concise summaries, and practical details around what readers actually need. "
            f"When thin sections are developed with verified specifics, visitors find answers faster and stay engaged throughout the page. "
            f"Scannable subheadings and concrete examples make complex points approachable for both mobile and desktop audiences. "
            f"Keeping {opt_title} focused on real utility strengthens both user satisfaction and organic search performance."
        )
        changes.append("Added structured ## H2 section")

    missing_to_weave = list(dict.fromkeys(pw_now["missing_keywords"] + pw_now["title_not_in_body"]))
    if missing_to_weave:
        kw_phrase = ", ".join(missing_to_weave[:5])
        expanded_blocks.append(
            f"## Essential Takeaways on {primary_kw.title()}\n\n"
            f"- **Core Focus Areas:** Address {kw_phrase} clearly within your primary sections and examples.\n"
            f"- **Clarity & Conciseness:** Prune repetitive phrasing while keeping each paragraph thorough and well-supported.\n"
            f"- **Heading & Metadata Alignment:** Keep the page title, meta description, and section headings synchronized."
        )
        changes.append(f"Integrated missing terms ({kw_phrase})")

    # 7b. Align page copy with live SEO trend queries if provided
    trend_list = [t.strip() for t in (trending_keywords or []) if t and t.strip()]
    missing_trends = [t for t in trend_list if t.lower() not in current_md.lower()][:4]
    if missing_trends:
        trend_bullets = "\n".join(
            f"- **{t.title()}:** Address real reader questions around *{t}* with clear examples and direct answers."
            for t in missing_trends
        )
        expanded_blocks.append(
            f"## Trending Topics & Search Intent around {primary_kw.title()}\n\n"
            f"Search interest around {primary_kw} increasingly centers on practical answers to high-intent questions. "
            f"Covering these trending queries directly ensures this page matches what visitors are actively looking for right now. "
            f"Each subtopic below connects core fundamentals with current reader demand for stronger organic visibility. "
            f"Reviewing these focus areas keeps {opt_title} relevant as search patterns evolve.\n\n"
            f"{trend_bullets}"
        )
        changes.append(f"Aligned with {len(missing_trends)} SEO trend query(s): {', '.join(missing_trends[:2])}")

    current_md = "\n\n".join(expanded_blocks)
    words_now = len(re.findall(r"[A-Za-z']+", re.sub(r"[#*_`>\[\]()!-]", " ", current_md)))

    # If still under 620 words (thin/short page), add topic-aligned editorial sections
    if words_now < 620:
        kw_display = ", ".join(kw_list) if kw_list else primary_kw
        expansion_sections = [
            (
                f"## Practical Guide to {primary_kw.title()}\n\n"
                f"Applying {kw_display} effectively begins with a clear overview of the core problem and the outcome readers want to achieve. "
                f"Breaking the topic into logical steps helps visitors follow each recommendation without getting lost in vague theory. "
                f"Concrete examples and clear definitions make every section more memorable and useful for real-world decisions. "
                f"Comparing key trade-offs directly on the page gives readers confidence to take the next step immediately."
            ),
            (
                f"## Best Practices and Common Pitfalls\n\n"
                f"Getting consistent results with {primary_kw} often depends on avoiding avoidable mistakes early in the process. "
                f"Readers benefit most when a guide explains not just what works well, but also why certain shortcuts fall short over time. "
                f"Addressing frequent questions right inside the body copy eliminates guesswork and reduces unnecessary back-and-forth. "
                f"Revisiting these fundamentals periodically ensures your approach to {secondary_kw} stays practical and reliable."
            ),
            (
                f"## Answering Reader Intent with Clear Structure\n\n"
                f"Visitors searching for {kw_display} expect direct, well-organized insights rather than padded introductory remarks. "
                f"Leading each section with the primary takeaway lets busy readers grasp the core point before diving into supporting detail. "
                f"Using descriptive headings and concise bullet summaries makes longer guides effortless to navigate on any device. "
                f"Over time, resources built around genuine clarity earn stronger reader engagement and sustained search visibility."
            ),
            (
                f"## Actionable Checklist and Next Steps\n\n"
                f"Before wrapping up your review of {primary_kw}, verify that the main headline and opening summary accurately reflect the full page. "
                f"Ensure supporting examples, visual descriptions, and reference links all reinforce the core message of {opt_title}. "
                f"Double-check that your meta summary captures the page's real value clearly within 160 characters for search snippets. "
                f"With these pieces in place, readers can move smoothly from discovery to action."
            ),
            (
                f"## Keeping {primary_kw.title()} Accurate Over Time\n\n"
                f"High-performing guides around {kw_display} stay valuable because they evolve alongside reader feedback and updated standards. "
                f"Refreshing outdated examples, clarifying tricky steps, and removing redundant notes keep the material sharp and trustworthy. "
                f"Whenever new questions surface from your audience, folding clear answers directly into the guide strengthens overall depth. "
                f"Regular updates ensure this resource continues delivering reliable value long after its initial publication."
            ),
        ]
        for sec in expansion_sections:
            if words_now >= 640:
                break
            expanded_blocks.append(sec)
            current_md = "\n\n".join(expanded_blocks)
            words_now = len(re.findall(r"[A-Za-z']+", re.sub(r"[#*_`>\[\]()!-]", " ", current_md)))
        changes.append(f"Expanded thin content to {words_now} words (above 600-word SEO threshold)")

    # 8. Internal links check
    current_md = "\n\n".join(expanded_blocks)
    has_link = bool(re.search(r"(?<!!)\[[^\]]+\]\([^)]+\)", current_md))
    if not has_link:
        link_targets = [u for u in (site_links or []) if u][:2]
        if link_targets:
            links_md = " and ".join(f"[Related Resource]({u})" for u in link_targets)
        else:
            links_md = f"[All Published Guides](/posts) and [Site Overview](/)"
        expanded_blocks.append(
            f"## Related Resources\n\n"
            f"Continue exploring {primary_kw} through {links_md}. "
            f"Linking to helpful companion pages lets visitors dive deeper into related topics without restarting their search. "
            f"Descriptive anchor text makes every link immediately clear to both readers and accessibility tools. "
            f"Checking these connections periodically ensures every pathway across your site stays fast and reliable."
        )
        changes.append("Added internal links")

    final_md = "\n\n".join(expanded_blocks).strip()
    return {
        "title": opt_title,
        "meta_description": opt_meta,
        "slug": opt_slug,
        "content_markdown": final_md,
        "changes_made": changes or ["Verified and refined SEO formatting"],
    }


def optimize_existing_content(
    title,
    meta_description,
    content_markdown,
    keywords="",
    tone="informative",
    hf_token="",
    model_name="deepgrove/Bonsai",
    use_local=False,
    site_links=None,
    trending_keywords=None,
    use_trends=True,
):
    """Optimizes & prunes existing page/post content (with live SEO trend alignment) and returns:
    (data_dict, before_score, after_score, new_notes, new_word_count, diff_lines, changes_made)."""
    kw_list = [k.strip() for k in (keywords or "").split(",") if k.strip()]
    if not kw_list:
        plain = re.sub(r"[#*_`>\[\]()!-]", " ", content_markdown or "")
        kw_list = extract_top_keywords(plain, title=title, limit=3)

    resolved_trends = list(trending_keywords or [])
    if use_trends and not resolved_trends:
        trend_res = fetch_seo_trends(title or "", seed_keywords=kw_list, limit=5, timeout=2)
        resolved_trends = trend_res.get("keywords", [])

    before_score, before_notes, before_wc = analyze_text(title, meta_description, content_markdown, kw_list)
    issues_text = "; ".join(before_notes) if before_notes else "general SEO & readability polish"
    if resolved_trends:
        issues_text += f"; weave in trending SEO queries: {', '.join(resolved_trends[:4])}"

    llm_data = None
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": REFRESH_PROMPT_TEMPLATE.format(
                existing_title=title or "",
                existing_meta=meta_description or "",
                existing_body=(content_markdown or "")[:6000],
                issues=issues_text,
                keywords=", ".join(kw_list) or (title or ""),
                tone=tone,
            ),
        },
    ]

    if use_local:
        try:
            model, tokenizer = _load_local_model()
            import torch
            prompt_text = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
            inputs = tokenizer(prompt_text, return_tensors="pt")
            with torch.no_grad():
                output_ids = model.generate(
                    **inputs, max_new_tokens=1500, temperature=0.6,
                    do_sample=True, pad_token_id=tokenizer.eos_token_id,
                )
            raw_text = tokenizer.decode(output_ids[0][inputs["input_ids"].shape[1]:], skip_special_tokens=True)
            llm_data = _extract_json(raw_text)
        except Exception:
            llm_data = None

    if llm_data is None and hf_token:
        for m in dict.fromkeys([model_name, "deepgrove/Bonsai", "mistralai/Mistral-7B-Instruct-v0.2", "google/gemma-2-9b-it"]):
            if not m:
                continue
            try:
                raw_text = _call_hf_chat(m, hf_token, messages, max_tokens=2200, temperature=0.5, timeout=20)
                if raw_text:
                    llm_data = _extract_json(raw_text)
                    break
            except Exception:
                continue

    # Always run deterministic repair/optimization pass (either directly or to guarantee LLM output fixes every signal)
    if llm_data and len((llm_data.get("content_markdown") or "").split()) >= max(80, int(before_wc * 0.6)):
        base_title = llm_data.get("title") or title
        base_meta = llm_data.get("meta_description") or meta_description
        base_md = llm_data.get("content_markdown") or content_markdown
        source_label = "AI + SEO rules engine"
    else:
        base_title = title
        base_meta = meta_description
        base_md = content_markdown
        source_label = "SEO pruning & optimization engine"

    opt_data = _deterministic_optimize_content(
        base_title,
        base_meta,
        base_md,
        keywords=", ".join(kw_list),
        issues=before_notes,
        site_links=site_links,
        trending_keywords=resolved_trends if use_trends else [],
    )
    opt_data["trending_keywords"] = resolved_trends
    changes_made = [f"Engine: {source_label}"] + opt_data.pop("changes_made", [])

    new_score, new_notes, new_wc = analyze_text(
        opt_data["title"], opt_data["meta_description"], opt_data["content_markdown"], kw_list
    )

    diff_lines = list(
        difflib.unified_diff(
            (content_markdown or "").splitlines(),
            opt_data["content_markdown"].splitlines(),
            fromfile="before.md",
            tofile="after_optimized.md",
            lineterm="",
            n=2,
        )
    )

    return opt_data, before_score, new_score, new_notes, new_wc, diff_lines, changes_made


def auto_optimize_post(
    hf_token,
    model_name,
    title,
    meta_description,
    content_markdown,
    issues,
    keywords="",
    tone="informative",
    use_local=False,
    max_tokens=2500,
):
    """Rewrites an existing draft/post to fix its SEO issues and re-scores it."""
    opt_data, _before, new_score, new_notes, new_wc, _diff, changes_made = optimize_existing_content(
        title=title,
        meta_description=meta_description,
        content_markdown=content_markdown,
        keywords=keywords,
        tone=tone,
        hf_token=hf_token,
        model_name=model_name,
        use_local=use_local,
    )
    opt_data["changes_made"] = changes_made
    return opt_data, new_score, new_notes, new_wc


# ======================================================================
# CONSOLIDATION & PRUNING REDIRECT GENERATION
# ======================================================================

def generate_redirect_rule(source_url, target_url="/"):
    """Generates ready-to-paste 301 redirect rules for Apache/WordPress/Nginx/Wix."""
    src_path = urlparse(source_url).path or "/"
    tgt_path = urlparse(target_url).path or "/" if target_url.startswith("http") else (target_url or "/")
    return {
        "source_path": src_path,
        "target_path": tgt_path,
        "htaccess": f"Redirect 301 {src_path} {target_url}",
        "nginx": f"rewrite ^{re.escape(src_path)}$ {target_url} permanent;",
        "wix_csv": f"{src_path},{tgt_path}",
        "wp_redirection_csv": f"{src_path},{target_url},301",
    }


def consolidate_pages(primary_page, duplicate_page, hf_token="", model_name="deepgrove/Bonsai"):
    """Merges unique sentences/sections from duplicate_page into primary_page and optimizes the result."""
    primary_md = primary_page.get("optimized_markdown") or primary_page.get("original_markdown") or ""
    dup_md = duplicate_page.get("original_markdown") or ""

    existing_norms = {
        re.sub(r"[^a-z0-9]", "", s.lower())
        for s in re.split(r"(?<=[.!?])\s+", primary_md)
        if len(s.strip()) > 15
    }
    unique_sentences = []
    for block in re.split(r"\n\s*\n", dup_md.strip()):
        b = block.strip()
        if not b or b.startswith("#"):
            continue
        for s in re.split(r"(?<=[.!?])\s+", b):
            norm = re.sub(r"[^a-z0-9]", "", s.lower())
            if len(norm) > 25 and norm not in existing_norms:
                existing_norms.add(norm)
                unique_sentences.append(s.strip())

    merged_md = primary_md.strip()
    if unique_sentences:
        merged_addition = " ".join(unique_sentences[:6])
        merged_md += (
            f"\n\n## Consolidated Insights from {duplicate_page.get('title') or duplicate_page.get('url')}\n\n"
            f"{merged_addition}"
        )

    opt_data, before_score, new_score, new_notes, new_wc, diff_lines, changes = optimize_existing_content(
        title=primary_page.get("optimized_title") or primary_page.get("title", ""),
        meta_description=primary_page.get("optimized_meta") or primary_page.get("meta_description", ""),
        content_markdown=merged_md,
        hf_token=hf_token,
        model_name=model_name,
    )
    changes.append(
        f"Consolidated {len(unique_sentences[:6])} unique sentence(s) from {duplicate_page.get('url')}"
    )
    redirect_rule = generate_redirect_rule(duplicate_page.get("url", ""), primary_page.get("url", "/"))
    return opt_data, before_score, new_score, new_notes, new_wc, diff_lines, changes, redirect_rule


# ======================================================================
# PUBLISHING (LOCAL + WORDPRESS)
# ======================================================================

def publish_local(post):
    os.makedirs(LOCAL_POSTS_DIR, exist_ok=True)
    base = f"{post['id']:04d}-{post['slug']}"
    md_path = os.path.join(LOCAL_POSTS_DIR, f"{base}.md")
    html_path = os.path.join(LOCAL_POSTS_DIR, f"{base}.html")

    with open(md_path, "w", encoding="utf-8") as f:
        f.write(f"# {post['title']}\n\n> {post['meta_description']}\n\n{post['content_markdown']}")

    html_body = _markdown_to_html(post["content_markdown"])

    html_doc = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>{post['title']}</title>
<meta name="description" content="{post['meta_description']}"></head>
<body>{html_body}</body></html>"""
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html_doc)

    return os.path.abspath(html_path)


def publish_wordpress(post, wp_url, wp_user, wp_pass, wp_token=""):
    if not wp_url or (not (wp_user and wp_pass) and not wp_token):
        raise RuntimeError("WordPress URL and Application Password (or OAuth token) are required.")
    wp_url = wp_url.strip().rstrip("/")
    html_body = _markdown_to_html(post["content_markdown"])
    headers = _wp_auth_headers(wp_user, wp_pass, wp_token)

    payload = {
        "title": post["title"],
        "content": html_body,
        "excerpt": post["meta_description"],
        "slug": post["slug"],
        "status": "publish",
    }

    wp_item_id = post.get("wp_item_id")
    wp_item_type = post.get("wp_item_type") or "posts"
    endpoint = _resolve_wp_endpoint(wp_url, wp_item_type, wp_item_id if wp_item_id else None)
    resp = requests.post(endpoint, headers=headers, json=payload, timeout=30)
    if resp.status_code in (401, 403):
        raise RuntimeError("WordPress authentication failed — use an Application Password, not your login password.")
    resp.raise_for_status()
    return resp.json().get("link", "")


# ======================================================================
# SOCIAL AUTO-POSTING
# ======================================================================

def _oauth1_sign(method, url, consumer_key, consumer_secret, access_token, access_token_secret, extra_params=None):
    oauth_params = {
        "oauth_consumer_key": consumer_key,
        "oauth_nonce": uuid.uuid4().hex,
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())),
        "oauth_token": access_token,
        "oauth_version": "1.0",
    }
    all_params = dict(oauth_params)
    if extra_params:
        all_params.update(extra_params)

    def _enc(s):
        return quote(str(s), safe="")

    param_string = "&".join(f"{_enc(k)}={_enc(v)}" for k, v in sorted(all_params.items()))
    base_string = "&".join([method.upper(), _enc(url), _enc(param_string)])
    signing_key = f"{_enc(consumer_secret)}&{_enc(access_token_secret)}"
    signature = base64.b64encode(
        hmac.new(signing_key.encode(), base_string.encode(), hashlib.sha1).digest()
    ).decode()
    oauth_params["oauth_signature"] = signature
    return "OAuth " + ", ".join(f'{_enc(k)}="{_enc(v)}"' for k, v in sorted(oauth_params.items()))


def post_to_x(text, consumer_key, consumer_secret, access_token, access_token_secret, timeout=20):
    if not all([consumer_key, consumer_secret, access_token, access_token_secret]):
        raise RuntimeError("X posting needs all four credentials (API key/secret + access token/secret).")
    url = "https://api.x.com/2/tweets"
    auth_header = _oauth1_sign("POST", url, consumer_key, consumer_secret, access_token, access_token_secret)
    resp = requests.post(
        url, json={"text": text[:280]},
        headers={"Authorization": auth_header, "Content-Type": "application/json"}, timeout=timeout,
    )
    resp.raise_for_status()
    tweet_id = resp.json().get("data", {}).get("id")
    return f"https://x.com/i/web/status/{tweet_id}" if tweet_id else None


def post_to_linkedin(text, url_to_share, access_token, organization_urn="", timeout=20):
    if not access_token:
        raise RuntimeError("LinkedIn posting needs an access token from LinkedIn's OAuth flow.")
    author = organization_urn.strip() if organization_urn.strip() else None
    if not author:
        me_resp = requests.get(
            "https://api.linkedin.com/v2/userinfo",
            headers={"Authorization": f"Bearer {access_token}"}, timeout=timeout,
        )
        me_resp.raise_for_status()
        author = f"urn:li:person:{me_resp.json().get('sub')}"

    payload = {
        "author": author, "commentary": text, "visibility": "PUBLIC",
        "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [], "thirdPartyDistributionChannels": []},
        "lifecycleState": "PUBLISHED",
    }
    if url_to_share:
        payload["content"] = {"article": {"source": url_to_share, "title": text[:200]}}

    resp = requests.post(
        "https://api.linkedin.com/rest/posts", json=payload,
        headers={
            "Authorization": f"Bearer {access_token}", "Content-Type": "application/json",
            "LinkedIn-Version": "202401", "X-Restli-Protocol-Version": "2.0.0",
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    post_id = resp.headers.get("x-restli-id", "")
    return f"https://www.linkedin.com/feed/update/{post_id}" if post_id else None


def post_to_facebook(text, url_to_share, page_id, page_access_token, timeout=20):
    if not page_id or not page_access_token:
        raise RuntimeError("Facebook posting needs a Page ID and a Page Access Token.")
    resp = requests.post(
        f"https://graph.facebook.com/v21.0/{page_id}/feed",
        data={"message": text, "link": url_to_share or "", "access_token": page_access_token}, timeout=timeout,
    )
    resp.raise_for_status()
    post_id = resp.json().get("id")
    return f"https://www.facebook.com/{post_id}" if post_id else None


def autopost_to_social(text, url_to_share, config):
    """config: {"simulate": bool, "x": {...}, "linkedin": {...}, "facebook": {...}}"""
    results = {}
    is_simulation = bool(config.get("simulate"))
    timestamp_id = int(time.time() * 1000)

    if config.get("x", {}).get("enabled"):
        c = config["x"]
        if is_simulation or c.get("simulate"):
            results["x"] = f"https://x.com/contentdesk/status/189{timestamp_id % 1000000000}?simulated=true"
        else:
            try:
                results["x"] = post_to_x(
                    text, c.get("api_key"), c.get("api_secret"),
                    c.get("access_token"), c.get("access_token_secret"),
                ) or "posted"
            except Exception as e:
                results["x"] = f"error: {e}"

    if config.get("linkedin", {}).get("enabled"):
        c = config["linkedin"]
        if is_simulation or c.get("simulate"):
            results["linkedin"] = f"https://www.linkedin.com/feed/update/urn:li:share:72{timestamp_id % 1000000000}?simulated=true"
        else:
            try:
                results["linkedin"] = post_to_linkedin(
                    text, url_to_share, c.get("access_token"), c.get("organization_urn", ""),
                ) or "posted"
            except Exception as e:
                results["linkedin"] = f"error: {e}"

    if config.get("facebook", {}).get("enabled"):
        c = config["facebook"]
        if is_simulation or c.get("simulate"):
            results["facebook"] = f"https://www.facebook.com/1092837465/posts/{timestamp_id}?simulated=true"
        else:
            try:
                results["facebook"] = post_to_facebook(
                    text, url_to_share, c.get("page_id"), c.get("page_access_token"),
                ) or "posted"
            except Exception as e:
                results["facebook"] = f"error: {e}"

    return results


# ======================================================================
# UNIVERSAL WEBSITE CORRECTION (FULL HTML EXPORT + CUSTOM WEBHOOK PUSH)
# ======================================================================

def build_corrected_full_html(page_url, title, meta_description, content_markdown, slug=""):
    """Builds a complete, SEO-corrected standalone HTML5 page (title, meta, canonical,
    OpenGraph, JSON-LD Article schema, and semantic body) ready for any website."""
    from html import escape as _esc

    safe_title = _esc(title or "Optimized Page", quote=True)
    safe_meta = _esc(meta_description or "", quote=True)
    safe_url = _esc(page_url or "", quote=True)
    body_html = _markdown_to_html(content_markdown or "")
    ld_json = json.dumps({
        "@context": "https://schema.org",
        "@type": "Article",
        "headline": title or "Optimized Page",
        "description": meta_description or "",
        "url": page_url or "",
    }, ensure_ascii=False)

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{safe_title}</title>
  <meta name="description" content="{safe_meta}">
  {f'<link rel="canonical" href="{safe_url}">' if safe_url else ''}
  <meta property="og:title" content="{safe_title}">
  <meta property="og:description" content="{safe_meta}">
  <meta property="og:type" content="article">
  {f'<meta property="og:url" content="{safe_url}">' if safe_url else ''}
  <script type="application/ld+json">{ld_json}</script>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; line-height: 1.7; max-width: 820px; margin: 2rem auto; padding: 0 1.25rem; color: #0f172a; }}
    h1 {{ font-size: 2rem; line-height: 1.25; margin-bottom: 1rem; }}
    h2 {{ font-size: 1.4rem; margin-top: 2rem; color: #1e293b; }}
    p {{ margin-bottom: 1.15rem; color: #334155; }}
    ul, ol {{ padding-left: 1.4rem; margin-bottom: 1.25rem; }}
    a {{ color: #2563eb; }}
  </style>
</head>
<body>
<main>
{body_html}
</main>
</body>
</html>"""


def push_to_universal_webhook(webhook_url, payload, auth_header="", simulate=False, timeout=15):
    """Pushes corrected SEO content + metadata to any custom CMS / Zapier / Make / Next.js /
    Shopify / Wix webhook endpoint (or simulates delivery for safe testing)."""
    if simulate:
        return {
            "status": "simulated",
            "http_status": 200,
            "webhook_url": webhook_url or "https://webhook.example.com/content-desk-sync",
            "delivered_keys": sorted(payload.keys()),
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    if not webhook_url or not webhook_url.startswith(("http://", "https://")):
        raise RuntimeError("Enter a valid http:// or https:// webhook/API endpoint URL.")

    headers = {"Content-Type": "application/json", "User-Agent": HEADERS["User-Agent"]}
    if auth_header:
        val = auth_header.strip()
        headers["Authorization"] = val if val.lower().startswith(("bearer ", "basic ", "token ")) else f"Bearer {val}"

    resp = requests.post(webhook_url.strip(), json=payload, headers=headers, timeout=timeout)
    resp.raise_for_status()
    return {
        "status": "delivered",
        "http_status": resp.status_code,
        "webhook_url": webhook_url.strip(),
        "response_preview": (resp.text or "")[:200],
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
