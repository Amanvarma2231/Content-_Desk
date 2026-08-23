"""
content_desk.core.engine
=========================
Shared business logic for the Content Desk project:
    - Website crawling + on-page SEO signal extraction
    - Content pruning / audit (Keep / Refresh / Consolidate / Remove)
    - SEO-optimized blog generation via a Hugging Face hosted LLM
    - Social media auto-posting (X, LinkedIn, Facebook)
    - Local + WordPress publishing

This module has NO UI code in it on purpose. Both the Flask web app
(flask_app.py) and the Tkinter desktop app (desktop_app.py) import and
call the functions below, so there is exactly one implementation of the
actual logic and two thin interfaces on top of it.
"""

import os
import re
import json
import time
import hashlib
import hmac
import base64
import uuid
from collections import deque
from datetime import datetime
from urllib.parse import urljoin, urlparse, quote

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
        "(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"
    )
}

STOPWORDS = set(
    "a an the and or but if is are was were be been being of to in on for with "
    "as at by from this that these those it its it's you your we our they their "
    "not no yes do does did can could will would should may might must have has "
    "had i he she him her his my me so than then there here what which who whom "
    "about into over under again further once".split()
)

LOCAL_POSTS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "posts")


# ----------------------------------------------------------------------
# Post store — SQLite-backed (content_desk.db) so the ledger survives
# restarts. POSTS is kept as an in-memory list mirroring the DB, since the
# Flask templates and the Tkinter tree/list views both just iterate a
# plain list — load_posts() refreshes it from disk.
# ----------------------------------------------------------------------

_db.init_db()

POSTS = []          # list of generated/published post dicts, mirrors the DB
_next_post_id = _db.max_post_id() + 1


def load_posts():
    """Refreshes the in-memory POSTS list from the database — call once at
    app startup so posts from a previous session show up immediately."""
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
    """Persists a freshly-created post dict to SQLite and fills in its real
    DB id, then appends it to the in-memory POSTS list. Use this instead of
    POSTS.append(post) directly so nothing is lost on restart."""
    post["id"] = _db.insert_post(post)
    POSTS.append(post)
    return post


def save_post_update(post):
    """Persists changes to an existing post (e.g. after publishing or
    auto-optimizing) back to SQLite. Call after mutating a post dict in
    place. Includes content fields so auto-optimize's rewritten
    title/content actually survives a restart, not just publish status."""
    _db.update_post(
        post["id"],
        title=post.get("title", ""),
        meta_description=post.get("meta_description", ""),
        slug=post.get("slug", ""),
        content_markdown=post.get("content_markdown", ""),
        word_count=post.get("word_count", 0),
        seo_notes=post.get("seo_notes", []),
        status=post.get("status", "draft"),
        published_url=post.get("published_url", ""),
        social_results=post.get("social_results", {}),
        seo_score=post.get("seo_score", 0),
    )


# ======================================================================
# SEO SIGNAL EXTRACTION
# ======================================================================

def fetch_page(url, timeout=10):
    resp = requests.get(url, headers=HEADERS, timeout=timeout)
    resp.raise_for_status()
    return resp.text


def _domain(url):
    m = re.search(r"https?://([^/]+)", url)
    return m.group(1) if m else url


def extract_signals(html, url=""):
    soup = BeautifulSoup(html, "html.parser")

    title_tag = soup.find("title")
    title = title_tag.get_text(strip=True) if title_tag else ""

    meta_desc_tag = soup.find("meta", attrs={"name": "description"})
    meta_description = meta_desc_tag.get("content", "").strip() if meta_desc_tag else ""

    canonical_tags = soup.find_all("link", attrs={"rel": "canonical"})
    canonical_count = len(canonical_tags)

    h1_tags = soup.find_all("h1")

    internal_link_targets = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        if href.startswith("/") or (url and _domain(href) == _domain(url)):
            internal_link_targets.append(urljoin(url, href).split("#")[0])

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
    }


def score_signals(signals, target_keywords=None):
    """Simple, explainable 0-100 on-page SEO score with human-readable notes."""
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


# ======================================================================
# CONTENT PRUNING (crawl + classify: Keep / Refresh / Consolidate / Remove)
# ======================================================================

def _same_domain(base, candidate):
    return urlparse(base).netloc == urlparse(candidate).netloc


# Diagnostics from the most recent crawl_site()/audit_site() call — read by
# the Flask/Tkinter UIs right after calling audit_site() so a failed or
# partially-blocked crawl can show the person WHY, instead of a bare
# "0 pages" with no explanation.
LAST_CRAWL_DIAGNOSTICS = {"attempted": 0, "succeeded": 0, "blocked_by_robots": 0, "errors": []}


def _robots_disallows_root(root_url, timeout=6):
    """Best-effort robots.txt check for the root URL's own path. Sites like
    search engines, social platforms, and many news sites explicitly block
    automated crawlers this way — checking first means we can tell the user
    clearly ("this site's robots.txt disallows crawling") instead of just
    silently returning zero pages after every request gets refused/blocked."""
    try:
        resp = requests.get(urljoin(root_url, "/robots.txt"), headers=HEADERS, timeout=timeout)
        if resp.status_code != 200:
            return False  # no robots.txt found = nothing declared, proceed
        text_lower = resp.text.lower()
        path = urlparse(root_url).path or "/"
        # Wildcard "disallow everything" is the common, reliably-detectable case.
        if re.search(r"user-agent:\s*\*\s*\n(disallow:\s*/\s*\n?)+", text_lower):
            return True
        return False
    except requests.RequestException:
        return False  # can't check -> don't block on an uncertain signal


def crawl_site(root_url, max_pages=25, timeout=10, polite_delay=0.15):
    """Crawls same-domain pages breadth-first starting from root_url.
    Also updates LAST_CRAWL_DIAGNOSTICS so callers can explain a failed or
    partial crawl instead of just returning an empty list silently."""
    diagnostics = {"attempted": 0, "succeeded": 0, "blocked_by_robots": 0, "errors": []}

    if _robots_disallows_root(root_url, timeout=timeout):
        diagnostics["blocked_by_robots"] = 1
        diagnostics["errors"].append(f"{root_url}: disallowed by this site's robots.txt")
        LAST_CRAWL_DIAGNOSTICS.clear()
        LAST_CRAWL_DIAGNOSTICS.update(diagnostics)
        return []

    seen = {root_url}
    queue = deque([root_url])
    pages = []

    while queue and len(pages) < max_pages:
        url = queue.popleft()
        diagnostics["attempted"] += 1
        try:
            resp = requests.get(url, headers=HEADERS, timeout=timeout)
            resp.raise_for_status()
            if "text/html" not in resp.headers.get("Content-Type", ""):
                diagnostics["errors"].append(f"{url}: not an HTML page (skipped)")
                continue
            html = resp.text
        except requests.exceptions.Timeout:
            diagnostics["errors"].append(f"{url}: request timed out after {timeout}s")
            continue
        except requests.exceptions.SSLError as e:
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

        pages.append({"url": url, "html": html})
        diagnostics["succeeded"] += 1

        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            link = urljoin(url, a["href"]).split("#")[0]
            if link not in seen and _same_domain(root_url, link) and len(seen) < max_pages * 6:
                seen.add(link)
                queue.append(link)

        if polite_delay and queue:
            time.sleep(polite_delay)  # don't hammer the target site's server

    diagnostics["errors"] = diagnostics["errors"][:10]  # cap — UI only needs a representative sample
    LAST_CRAWL_DIAGNOSTICS.clear()
    LAST_CRAWL_DIAGNOSTICS.update(diagnostics)
    return pages


def _title_keywords(title):
    return {w for w in re.findall(r"[a-z']+", title.lower()) if w not in STOPWORDS and len(w) > 2}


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
    """Returns (action, confidence, reasoning) — mirrors the standard
    Refresh / Consolidate / Remove content-pruning framework."""
    wc = signals.get("word_count", 0)
    score = signals.get("seo_score", 0)

    if duplicate_info:
        dup_url, sim = duplicate_info
        return ("CONSOLIDATE", int(sim * 100),
                f"{int(sim*100)}% similar to {dup_url} — merge or 301-redirect the weaker page.")

    underperforming = wc < update_min or score < 60

    if not underperforming:
        return ("KEEP", 90, "Word count and SEO score are within a healthy range.")

    if wc < 100:
        return ("REMOVE", 70, f"Very thin page ({wc} words) with a low SEO score — a removal/redirect candidate.")

    return ("REFRESH", 75, f"Underperforming (word count {wc}, SEO score {score}/100) — needs a content refresh.")


def audit_site(root_url, max_pages=25, prune_min=300, update_min=600, dup_threshold=0.70):
    """Crawls a site and returns a list of per-page audit results.
    Raises a clear, human-readable RuntimeError if nothing could be crawled,
    instead of silently returning an empty list — callers (the Flask/Tkinter
    routes) already catch and display exceptions from this function."""
    crawled = crawl_site(root_url, max_pages=max_pages)

    if not crawled:
        diag = LAST_CRAWL_DIAGNOSTICS
        if diag.get("blocked_by_robots"):
            raise RuntimeError(
                "This site's robots.txt disallows automated crawling, so nothing was fetched. "
                "This is the site's own policy (common for search engines and some platforms) — "
                "try a different site, such as your own website or a blog."
            )
        if diag.get("errors"):
            raise RuntimeError(
                f"Couldn't crawl any pages — {diag['errors'][0]}"
                + (f" (and {len(diag['errors']) - 1} more issue(s))" if len(diag["errors"]) > 1 else "")
            )
        raise RuntimeError("Couldn't crawl any pages — check the URL is correct and publicly reachable.")

    analyzed = []
    for page in crawled:
        signals = extract_signals(page["html"], url=page["url"])
        score, notes = score_signals(signals)
        signals["url"] = page["url"]
        signals["seo_score"] = score
        signals["seo_notes"] = notes
        analyzed.append(signals)

    duplicates = find_near_duplicates(analyzed, threshold=dup_threshold)

    results = []
    for signals in analyzed:
        dup_info = duplicates.get(signals["url"])
        action, confidence, reasoning = classify_page(signals, dup_info, prune_min, update_min)
        results.append({
            "url": signals["url"],
            "title": signals.get("title", ""),
            "meta_description": signals.get("meta_description", ""),
            "word_count": signals.get("word_count", 0),
            "seo_score": signals.get("seo_score", 0),
            "action": action,
            "confidence": confidence,
            "reasoning": reasoning,
            "seo_notes": signals.get("seo_notes", []),
        })

    return results


# ======================================================================
# BLOG GENERATION (Hugging Face hosted LLM)
# ======================================================================

SYSTEM_PROMPT = (
    "You are an experienced human content writer, not an AI assistant narrating "
    "that it is writing. You write clear, factually careful blog posts optimized "
    "for search engines, without keyword stuffing. You write the way a real "
    "person with domain expertise writes — varied sentence length and rhythm, "
    "concrete specifics instead of vague generalities, no robotic filler phrases. "
    "Always follow the requested output format exactly."
)

USER_PROMPT_TEMPLATE = """Write an SEO-optimized blog post.

Topic: {topic}
Target keywords: {keywords}
Tone: {tone}
Target length: approximately {length} words

Writing style — this matters as much as SEO structure:
- Write like a knowledgeable human, not an AI. Avoid these overused AI-writing
  patterns: "In today's fast-paced world", "It's important to note that",
  "In conclusion", starting every paragraph the same way, excessive hedging,
  and generic filler sentences that could apply to any topic.
- Vary sentence length and structure naturally — mix short punchy sentences
  with longer ones, the way real writing reads.
- Every paragraph in the body must have at least 4 lines/sentences of
  substantive content. Do not write single-sentence or two-sentence
  paragraphs — develop each point properly before moving to the next.
- Use concrete, specific details rather than vague generalities.

Requirements:
- Output valid JSON only, no markdown fences, no commentary before or after.
- JSON keys: "title", "meta_description", "slug", "content_markdown"
- "title": under 60 characters, includes the primary keyword
- "meta_description": 120-160 characters, includes the primary keyword
- "slug": lowercase, hyphenated, short
- "content_markdown": the full post in Markdown, starting with a single "# " H1,
  using "## " for section headings, paragraphs of at least 4 lines each (per
  the style rules above), at least one bullet or numbered list, and a brief
  concluding section.
"""


def validate_paragraph_length(content_markdown, min_lines=4):
    """Checks every body paragraph has at least min_lines sentences/lines —
    the "each paragraph should be >=4 lines" requirement. Returns a list of
    short-paragraph warnings (empty list if everything passes). Headings,
    bullet points, and blank lines are not counted as paragraphs."""
    warnings = []
    paragraphs = re.split(r"\n\s*\n", content_markdown.strip())
    for para in paragraphs:
        para = para.strip()
        if not para or para.startswith(("#", "-", "*", "1.", "2.", "3.")):
            continue  # headings and list blocks aren't prose paragraphs
        # Count sentences as a proxy for "lines" of substantive content —
        # markdown paragraphs are usually a single wrapped block, so sentence
        # count is a more meaningful signal than literal newline count.
        sentence_count = len(re.findall(r"[.!?](?:\s|$)", para))
        line_count = max(sentence_count, para.count("\n") + 1)
        if line_count < min_lines:
            preview = para[:60] + ("…" if len(para) > 60 else "")
            warnings.append(f"Paragraph starting \"{preview}\" has only {line_count} line(s), fewer than the required {min_lines}.")
    return warnings


def _slugify(text, max_len=80):
    text = text.lower().strip()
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


def generate_blog_post(hf_token, model_name, topic, keywords, tone="informative", length=800, max_tokens=2000):
    if not hf_token:
        raise RuntimeError("A Hugging Face token is required. Get one at huggingface.co/settings/tokens.")
    if InferenceClient is None:
        raise RuntimeError("huggingface_hub is not installed. Run: pip install huggingface_hub")

    client = InferenceClient(model=model_name, token=hf_token, timeout=120)
    user_prompt = USER_PROMPT_TEMPLATE.format(topic=topic, keywords=keywords or topic, tone=tone, length=length)

    completion = client.chat_completion(
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        max_tokens=max_tokens,
        temperature=0.7,
    )
    raw_text = completion.choices[0].message.content
    data = _extract_json(raw_text)
    data.setdefault("title", topic)
    data.setdefault("meta_description", "")
    data.setdefault("content_markdown", "")
    data["slug"] = _slugify(data.get("slug") or data.get("title", topic))
    return data


# ======================================================================
# LOCAL / TOKEN-FREE GENERATION — PrismML's "Bonsai" model
# ======================================================================
# Bonsai (deepgrove/PrismML, released March 2026) is a small, efficient,
# openly-licensed (Apache 2.0) model designed to run on ordinary hardware —
# no gated-license approval and no API token required, unlike most
# Hugging Face Inference API models. This is the "no tokens" generation
# path: the model's weights download once (needs internet the first time)
# and then run locally via the `transformers` library, entirely offline
# and free after that.
#
# Trade-off to be upfront about: this needs `torch` + `transformers`
# installed (see requirements-local.txt) and enough RAM to hold the model
# in memory — practical on a laptop or a real server, but NOT on Render's
# free tier (512MB-1GB RAM limit), which is too small even for the
# smallest Bonsai variant. Use this mode locally; use the Hugging Face
# API mode (generate_blog_post above) for a hosted deployment.

LOCAL_MODEL_NAME = "deepgrove/Bonsai"
_LOCAL_MODEL_CACHE = {"model": None, "tokenizer": None}


def _load_local_model(model_name=LOCAL_MODEL_NAME):
    """Loads the model once and keeps it in memory for the process lifetime
    — reloading multi-hundred-MB weights on every request would make each
    generation call unusably slow."""
    if _LOCAL_MODEL_CACHE["model"] is not None:
        return _LOCAL_MODEL_CACHE["model"], _LOCAL_MODEL_CACHE["tokenizer"]
    try:
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer
    except ImportError:
        raise RuntimeError(
            "Local (no-token) generation needs torch + transformers installed. "
            "Run: pip install -r requirements-local.txt"
        )
    tokenizer = AutoTokenizer.from_pretrained(model_name)
    model = AutoModelForCausalLM.from_pretrained(model_name, torch_dtype=torch.float32)
    _LOCAL_MODEL_CACHE["model"] = model
    _LOCAL_MODEL_CACHE["tokenizer"] = tokenizer
    return model, tokenizer


def generate_blog_post_local(topic, keywords, tone="informative", length=800, max_new_tokens=1200, model_name=LOCAL_MODEL_NAME):
    """Same output contract as generate_blog_post() (title/meta_description/
    slug/content_markdown), but runs the Bonsai model locally — no Hugging
    Face token needed at all."""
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
    """Scores generated/pasted markdown the same way a live page is scored."""
    text_only = re.sub(r"[#*_`>\[\]()!-]", " ", body_markdown)
    words = re.findall(r"[A-Za-z']+", text_only)
    h1_count = 1 if re.search(r"^#\s", body_markdown, re.MULTILINE) else 1
    signals = {
        "title": title,
        "meta_description": meta_description,
        "h1_count": h1_count,
        "word_count": len(words),
        "images_missing_alt": 0,
        "internal_links": 1,
        "canonical_count": 1,
        "body_text": text_only,
    }
    score, notes = score_signals(signals, target_keywords)
    return score, notes, len(words)


# ======================================================================
# SEO AUTO-OPTIMIZE — rewrites a draft to fix its own flagged issues
# ======================================================================

REFRESH_PROMPT_TEMPLATE = """Improve this existing blog post to fix the specific SEO issues listed
below. Keep the core topic and any still-accurate information — this is a targeted fix, not a
rewrite from scratch.

Existing title: {existing_title}
Existing meta description: {existing_meta}
Existing content:
---
{existing_body}
---

Specific issues to fix: {issues}
Target keywords: {keywords}
Tone: {tone}

Writing style — this matters as much as SEO structure:
- Write like a knowledgeable human, not an AI. Avoid overused AI-writing
  patterns ("In today's fast-paced world", "It's important to note that",
  generic filler). Vary sentence length naturally.
- Every paragraph must have at least 4 lines/sentences of substantive content.

Requirements:
- Output valid JSON only, no markdown fences, no commentary before or after.
- JSON keys: "title", "meta_description", "slug", "content_markdown"
- "title": under 60 characters, includes the primary keyword
- "meta_description": 120-160 characters, includes the primary keyword
- "slug": lowercase, hyphenated, short (reuse the existing slug/topic if it's
  already good)
- "content_markdown": the full improved post in Markdown, fixing every issue
  listed above specifically — don't just paraphrase, actually address each one
  (e.g. if "thin content" is listed, meaningfully expand the content; if
  "missing target keyword" is listed, work it in naturally).
"""


def auto_optimize_post(hf_token, model_name, title, meta_description, content_markdown,
                        issues, keywords="", tone="informative", use_local=False, max_tokens=2500):
    """Rewrites a draft to address its own SEO issues (list of strings, e.g.
    from score_signals' notes), then re-scores the result. Returns
    (new_data, new_score, new_notes, new_word_count) so the caller can show
    a clear before/after. Works with either the Hugging Face API (hf_token)
    or the local no-token Bonsai model (use_local=True)."""
    issues_text = "; ".join(issues) if issues else "general SEO improvement pass"
    prompt = REFRESH_PROMPT_TEMPLATE.format(
        existing_title=title, existing_meta=meta_description, existing_body=content_markdown[:6000],
        issues=issues_text, keywords=keywords or title, tone=tone,
    )
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ]

    if use_local:
        model, tokenizer = _load_local_model()
        import torch
        prompt_text = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        inputs = tokenizer(prompt_text, return_tensors="pt")
        with torch.no_grad():
            output_ids = model.generate(**inputs, max_new_tokens=1500, temperature=0.6,
                                         do_sample=True, pad_token_id=tokenizer.eos_token_id)
        raw_text = tokenizer.decode(output_ids[0][inputs["input_ids"].shape[1]:], skip_special_tokens=True)
    else:
        if not hf_token:
            raise RuntimeError("A Hugging Face token is required. Get one at huggingface.co/settings/tokens.")
        if InferenceClient is None:
            raise RuntimeError("huggingface_hub is not installed. Run: pip install huggingface_hub")
        client = InferenceClient(model=model_name, token=hf_token, timeout=120)
        completion = client.chat_completion(messages=messages, max_tokens=max_tokens, temperature=0.6)
        raw_text = completion.choices[0].message.content

    data = _extract_json(raw_text)
    data.setdefault("title", title)
    data.setdefault("meta_description", meta_description)
    data.setdefault("content_markdown", content_markdown)
    data["slug"] = _slugify(data.get("slug") or data.get("title", title))

    kw_list = [k.strip() for k in keywords.split(",") if k.strip()] if keywords else None
    new_score, new_notes, new_word_count = analyze_text(
        data["title"], data["meta_description"], data["content_markdown"], kw_list
    )
    return data, new_score, new_notes, new_word_count


# ======================================================================
# PUBLISHING
# ======================================================================

def publish_local(post):
    os.makedirs(LOCAL_POSTS_DIR, exist_ok=True)
    base = f"{post['id']:04d}-{post['slug']}"
    md_path = os.path.join(LOCAL_POSTS_DIR, f"{base}.md")
    html_path = os.path.join(LOCAL_POSTS_DIR, f"{base}.html")

    with open(md_path, "w", encoding="utf-8") as f:
        f.write(f"# {post['title']}\n\n> {post['meta_description']}\n\n{post['content_markdown']}")

    if markdown2:
        html_body = markdown2.markdown(post["content_markdown"], extras=["fenced-code-blocks", "tables"])
    else:
        html_body = f"<pre>{post['content_markdown']}</pre>"

    html_doc = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>{post['title']}</title>
<meta name="description" content="{post['meta_description']}"></head>
<body>{html_body}</body></html>"""
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html_doc)

    return os.path.abspath(html_path)


def publish_wordpress(post, wp_url, wp_user, wp_pass):
    if not (wp_url and wp_user and wp_pass):
        raise RuntimeError("WordPress URL, username, and application password are required.")
    wp_url = wp_url.strip().rstrip("/")

    if markdown2:
        html_body = markdown2.markdown(post["content_markdown"], extras=["fenced-code-blocks", "tables"])
    else:
        html_body = post["content_markdown"]

    payload = {
        "title": post["title"],
        "content": html_body,
        "excerpt": post["meta_description"],
        "slug": post["slug"],
        "status": "publish",
    }
    resp = requests.post(f"{wp_url}/wp-json/wp/v2/posts", auth=(wp_user, wp_pass), json=payload, timeout=30)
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
        me_resp = requests.get("https://api.linkedin.com/v2/userinfo",
                                headers={"Authorization": f"Bearer {access_token}"}, timeout=timeout)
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
        headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json",
                 "LinkedIn-Version": "202401", "X-Restli-Protocol-Version": "2.0.0"},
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
    """config: {"x": {...}, "linkedin": {...}, "facebook": {...}} — each with
    "enabled": bool plus that platform's credentials. Returns dict platform -> result/error."""
    results = {}
    if config.get("x", {}).get("enabled"):
        c = config["x"]
        try:
            results["x"] = post_to_x(text, c.get("api_key"), c.get("api_secret"),
                                      c.get("access_token"), c.get("access_token_secret")) or "posted"
        except Exception as e:
            results["x"] = f"error: {e}"
    if config.get("linkedin", {}).get("enabled"):
        c = config["linkedin"]
        try:
            results["linkedin"] = post_to_linkedin(text, url_to_share, c.get("access_token"),
                                                     c.get("organization_urn", "")) or "posted"
        except Exception as e:
            results["linkedin"] = f"error: {e}"
    if config.get("facebook", {}).get("enabled"):
        c = config["facebook"]
        try:
            results["facebook"] = post_to_facebook(text, url_to_share, c.get("page_id"),
                                                     c.get("page_access_token")) or "posted"
        except Exception as e:
            results["facebook"] = f"error: {e}"
    return results
