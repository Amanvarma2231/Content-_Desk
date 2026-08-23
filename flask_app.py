"""
Content Desk — Flask web app
=============================
Run with:  python flask_app.py
Then open: http://127.0.0.1:5000

Tabs:
  /            - Audit a website (content pruning: Keep/Refresh/Consolidate/Remove)
  /generate    - Generate an SEO-optimized blog post (Hugging Face LLM)
  /publish     - Publish a generated post locally or to WordPress, and auto-post to social
  /posts       - See everything generated this session
"""

import os
import logging
from datetime import datetime
from flask import Flask, render_template, request, redirect, url_for, flash

try:
    from dotenv import load_dotenv
    load_dotenv()  # picks up a local .env file if present (HF_TOKEN, WP_URL, etc.)
except ImportError:
    pass

from core import engine

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-secret-change-me")

# Make sure exceptions actually show up in the hosting platform's log
# viewer (e.g. Render's Logs tab) — gunicorn's default handler is quiet
# about anything below WARNING otherwise.
if not app.debug:
    logging.basicConfig(level=logging.INFO)
    app.logger.setLevel(logging.INFO)

# Runs regardless of HOW the app is started (python flask_app.py locally,
# or gunicorn wsgi:app in production) — the __main__ block below only
# fires for the former, so anything the app needs at import time has to
# live here instead.
os.makedirs("posts", exist_ok=True)

# Load any posts from a previous session (SQLite-backed) so the ledger
# doesn't start empty every time the server restarts.
engine.load_posts()

# Simple in-memory "last audit" cache so /publish and /posts can reference it
LAST_AUDIT = {"root_url": "", "results": []}


@app.route("/", methods=["GET", "POST"])
def audit():
    results = LAST_AUDIT["results"]
    root_url = LAST_AUDIT["root_url"]

    if request.method == "POST":
        root_url = request.form.get("root_url", "").strip()
        try:
            max_pages = max(1, min(60, int(request.form.get("max_pages", 15) or 15)))
        except ValueError:
            max_pages = 15

        if not root_url.startswith("http"):
            flash("Enter a full URL starting with http:// or https://", "error")
            return redirect(url_for("audit"))

        try:
            results = engine.audit_site(root_url, max_pages=max_pages)
        except Exception as e:
            flash(f"Crawl failed: {e}", "error")
            return redirect(url_for("audit"))

        LAST_AUDIT["root_url"] = root_url
        LAST_AUDIT["results"] = results
        flash(f"Audited {len(results)} page(s) on {root_url}.", "success")

    counts = {"KEEP": 0, "REFRESH": 0, "CONSOLIDATE": 0, "REMOVE": 0}
    for r in results:
        counts[r["action"]] = counts.get(r["action"], 0) + 1

    return render_template("audit.html", root_url=root_url, results=results, counts=counts)


@app.route("/generate", methods=["GET", "POST"])
def generate():
    post = None
    if request.method == "POST":
        use_local = bool(request.form.get("use_local"))
        hf_token = request.form.get("hf_token", "").strip()
        model_name = request.form.get("model_name", "google/gemma-2-9b-it").strip()
        topic = request.form.get("topic", "").strip()
        keywords = request.form.get("keywords", "").strip()
        tone = request.form.get("tone", "informative")
        try:
            length = max(200, min(2000, int(request.form.get("length", 800) or 800)))
        except ValueError:
            length = 800

        if not topic:
            flash("Enter a topic to write about.", "error")
            return redirect(url_for("generate"))

        try:
            if use_local:
                data = engine.generate_blog_post_local(topic, keywords, tone, length)
            else:
                data = engine.generate_blog_post(hf_token, model_name, topic, keywords, tone, length)
        except Exception as e:
            flash(f"Generation failed: {e}", "error")
            return redirect(url_for("generate"))

        kw_list = [k.strip() for k in keywords.split(",") if k.strip()]
        score, notes, word_count = engine.analyze_text(
            data["title"], data["meta_description"], data["content_markdown"], kw_list
        )
        paragraph_warnings = engine.validate_paragraph_length(data["content_markdown"])

        post = {
            "id": engine.get_next_post_id(),
            "topic": topic,
            "title": data["title"],
            "meta_description": data["meta_description"],
            "slug": data["slug"],
            "content_markdown": data["content_markdown"],
            "word_count": word_count,
            "seo_score": score,
            "seo_notes": notes + paragraph_warnings,
            "keywords": keywords,
            "tone": tone,
            "use_local": use_local,
            "status": "draft",
            "published_url": "",
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        try:
            engine.save_new_post(post)
        except Exception as e:
            # Content was generated fine — a persistence hiccup shouldn't
            # throw the whole draft away. Keep it in memory and warn instead
            # of crashing the request.
            post["id"] = engine.get_next_post_id()
            engine.POSTS.append(post)
            app.logger.exception("Failed to persist new post to the database")
            flash(f"Draft ready, but it couldn't be saved permanently: {e}", "info")
        else:
            flash(f"Draft ready — SEO score {score}/100.", "success")
        return redirect(url_for("post_detail", post_id=post["id"]))

    return render_template("generate.html", hf_token_default=os.environ.get("HF_TOKEN", ""))


@app.route("/posts")
def posts():
    return render_template("posts.html", posts=list(reversed(engine.POSTS)))


@app.route("/posts/<int:post_id>")
def post_detail(post_id):
    post = next((p for p in engine.POSTS if p["id"] == post_id), None)
    if not post:
        flash("Post not found.", "error")
        return redirect(url_for("posts"))
    return render_template("post_detail.html", post=post, hf_token_default=os.environ.get("HF_TOKEN", ""))


@app.route("/posts/<int:post_id>/optimize", methods=["POST"])
def optimize(post_id):
    """SEO auto-optimize: rewrites the draft to address its own flagged
    issues (seo_notes), then re-scores. Replaces the post's content in
    place so the person sees a clear before/after in the ledger."""
    post = next((p for p in engine.POSTS if p["id"] == post_id), None)
    if not post:
        flash("Post not found.", "error")
        return redirect(url_for("posts"))

    use_local = post.get("use_local", False)
    hf_token = request.form.get("hf_token", "").strip()
    model_name = request.form.get("model_name", "google/gemma-2-9b-it").strip()

    before_score = post["seo_score"]
    try:
        data, new_score, new_notes, new_word_count = engine.auto_optimize_post(
            hf_token, model_name, post["title"], post["meta_description"], post["content_markdown"],
            issues=post.get("seo_notes", []), keywords=post.get("keywords", ""),
            tone=post.get("tone", "informative"), use_local=use_local,
        )
    except Exception as e:
        flash(f"Auto-optimize failed: {e}", "error")
        return redirect(url_for("post_detail", post_id=post_id))

    paragraph_warnings = engine.validate_paragraph_length(data["content_markdown"])
    post["title"] = data["title"]
    post["meta_description"] = data["meta_description"]
    post["slug"] = data["slug"]
    post["content_markdown"] = data["content_markdown"]
    post["word_count"] = new_word_count
    post["seo_score"] = new_score
    post["seo_notes"] = new_notes + paragraph_warnings

    try:
        engine.save_post_update(post)
    except Exception:
        app.logger.exception("Failed to persist auto-optimize result")

    flash(f"Auto-optimized: SEO score {before_score} → {new_score}/100.", "success")
    return redirect(url_for("post_detail", post_id=post_id))


@app.route("/posts/<int:post_id>/publish", methods=["POST"])
def publish(post_id):
    post = next((p for p in engine.POSTS if p["id"] == post_id), None)
    if not post:
        flash("Post not found.", "error")
        return redirect(url_for("posts"))

    target = request.form.get("target", "local")
    try:
        if target == "wordpress":
            wp_url = request.form.get("wp_url", "").strip()
            wp_user = request.form.get("wp_user", "").strip()
            wp_pass = request.form.get("wp_pass", "").strip()
            published_url = engine.publish_wordpress(post, wp_url, wp_user, wp_pass)
        else:
            published_url = engine.publish_local(post)
    except Exception as e:
        flash(f"Publishing failed: {e}", "error")
        return redirect(url_for("post_detail", post_id=post_id))

    post["status"] = "published"
    post["published_url"] = published_url
    try:
        engine.save_post_update(post)
    except Exception:
        app.logger.exception("Failed to persist publish status to the database")
    flash(f"Published: {published_url}", "success")

    # optional: auto-post to social right after publishing
    social_config = {
        "x": {
            "enabled": bool(request.form.get("x_enabled")),
            "api_key": request.form.get("x_api_key", ""),
            "api_secret": request.form.get("x_api_secret", ""),
            "access_token": request.form.get("x_access_token", ""),
            "access_token_secret": request.form.get("x_access_token_secret", ""),
        },
        "linkedin": {
            "enabled": bool(request.form.get("linkedin_enabled")),
            "access_token": request.form.get("linkedin_token", ""),
            "organization_urn": request.form.get("linkedin_org", ""),
        },
        "facebook": {
            "enabled": bool(request.form.get("fb_enabled")),
            "page_id": request.form.get("fb_page_id", ""),
            "page_access_token": request.form.get("fb_token", ""),
        },
    }
    if any(c.get("enabled") for c in social_config.values()):
        caption = f"{post['title']} — {post['meta_description']}"
        try:
            social_results = engine.autopost_to_social(caption, published_url, social_config)
            post["social_results"] = social_results
            engine.save_post_update(post)
            flash(f"Social posting results: {social_results}", "info")
        except Exception as e:
            app.logger.exception("Social auto-posting failed")
            flash(f"Published, but social posting failed: {e}", "error")

    return redirect(url_for("post_detail", post_id=post_id))


@app.route("/export-audit.csv")
def export_audit_csv():
    """Downloads the most recent audit as a CSV — handy for sharing results
    outside the app or importing into a spreadsheet."""
    import csv
    import io

    if not LAST_AUDIT["results"]:
        flash("Run an audit first — nothing to export yet.", "error")
        return redirect(url_for("audit"))

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["URL", "Title", "Words", "SEO Score", "Action", "Confidence", "Reasoning"])
    for r in LAST_AUDIT["results"]:
        writer.writerow([r["url"], r["title"], r["word_count"], r["seo_score"],
                          r["action"], r["confidence"], r["reasoning"]])

    from flask import Response
    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=content_desk_audit.csv"},
    )


@app.errorhandler(404)
def not_found(e):
    return render_template("404.html"), 404


@app.errorhandler(500)
def server_error(e):
    # Logs the real traceback to stdout/stderr — visible in Render's
    # Logs tab — instead of only showing the generic error page.
    app.logger.exception("Unhandled server error")
    return render_template("500.html"), 500


@app.route("/api/status")
def api_status():
    return {
        "status": "ok",
        "posts_total": len(engine.POSTS),
        "posts_published": sum(1 for p in engine.POSTS if p.get("status") == "published"),
    }


if __name__ == "__main__":
    os.makedirs("posts", exist_ok=True)
    port = int(os.environ.get("PORT", 5000))
    debug_mode = os.environ.get("FLASK_DEBUG", "true").lower() == "true"
    # host 0.0.0.0 so it's reachable when deployed (Render/Railway/etc. route
    # traffic to the container's public port); locally this still works fine
    # at http://127.0.0.1:<port>.
    app.run(debug=debug_mode, host="0.0.0.0", port=port)
