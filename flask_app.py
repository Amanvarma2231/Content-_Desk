"""
Content Desk — Flask web app
=============================
Run with:  python flask_app.py
Then open: http://127.0.0.1:5000

Tabs:
  /            - Audit a website (content pruning: Keep/Refresh/Consolidate/Remove)
  /generate    - Generate an SEO-optimized blog post (Bonsai LLM / Hugging Face)
  /posts       - Manage drafts, view SEO analysis & problem words, auto-optimize, and auto-post to social media
"""

import os
import logging
from datetime import datetime
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify

try:
    from dotenv import load_dotenv
    load_dotenv()  # picks up a local .env file if present (HF_TOKEN, WP_URL, etc.)
except ImportError:
    pass

from core import engine

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-secret-change-me")

if not app.debug:
    logging.basicConfig(level=logging.INFO)
    app.logger.setLevel(logging.INFO)

os.makedirs("posts", exist_ok=True)

# Load existing SQLite posts into memory
engine.load_posts()

# Last audit cache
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
    if request.method == "POST":
        provider = request.form.get("provider", "bonsai")  # bonsai | huggingface | local
        hf_token = request.form.get("hf_token", "").strip() or os.environ.get("HF_TOKEN", "")
        model_name = request.form.get("model_name", "deepgrove/Bonsai").strip()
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
            if provider == "local":
                data = engine.generate_blog_post_local(topic, keywords, tone, length)
            elif provider == "huggingface":
                data = engine.generate_blog_post(hf_token, model_name, topic, keywords, tone, length)
            else:
                # Default: Bonsai Token-Free LLM with Mistral-7B fallback
                data = engine.generate_blog_post_bonsai(topic, keywords, tone, length, hf_token=hf_token)
        except Exception as e:
            flash(f"Generation failed: {e}", "error")
            return redirect(url_for("generate"))

        kw_list = [k.strip() for k in keywords.split(",") if k.strip()]
        score, notes, word_count = engine.analyze_text(
            data["title"], data["meta_description"], data["content_markdown"], kw_list
        )
        paragraph_warnings = engine.validate_paragraph_length(data["content_markdown"])
        problem_words = engine.extract_problem_words(
            data["content_markdown"], target_keywords=kw_list, title=data["title"]
        )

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
            "problem_words": problem_words,
            "keywords": keywords,
            "tone": tone,
            "provider": provider,
            "status": "draft",
            "published_url": "",
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        try:
            engine.save_new_post(post)
        except Exception as e:
            post["id"] = engine.get_next_post_id()
            engine.POSTS.append(post)
            app.logger.exception("Failed to persist new post to database")
            flash(f"Draft ready, saved in memory: {e}", "info")
        else:
            flash(f"Draft ready — SEO Score: {score}/100.", "success")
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
    
    # Compute problem words if not already on the post
    if "problem_words" not in post or not post["problem_words"]:
        kw_list = [k.strip() for k in post.get("keywords", "").split(",") if k.strip()]
        post["problem_words"] = engine.extract_problem_words(
            post.get("content_markdown", ""),
            target_keywords=kw_list,
            title=post.get("title", "")
        )

    return render_template("post_detail.html", post=post, hf_token_default=os.environ.get("HF_TOKEN", ""))


@app.route("/posts/<int:post_id>/optimize", methods=["POST"])
def optimize(post_id):
    """SEO auto-optimize: rewrites the draft to fix identified issues and re-scores."""
    post = next((p for p in engine.POSTS if p["id"] == post_id), None)
    if not post:
        flash("Post not found.", "error")
        return redirect(url_for("posts"))

    provider = post.get("provider", "bonsai")
    use_local = (provider == "local")
    hf_token = request.form.get("hf_token", "").strip() or os.environ.get("HF_TOKEN", "")
    model_name = request.form.get("model_name", "deepgrove/Bonsai").strip()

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

    kw_list = [k.strip() for k in post.get("keywords", "").split(",") if k.strip()]
    paragraph_warnings = engine.validate_paragraph_length(data["content_markdown"])
    problem_words = engine.extract_problem_words(
        data["content_markdown"], target_keywords=kw_list, title=data["title"]
    )

    post["title"] = data["title"]
    post["meta_description"] = data["meta_description"]
    post["slug"] = data["slug"]
    post["content_markdown"] = data["content_markdown"]
    post["word_count"] = new_word_count
    post["seo_score"] = new_score
    post["seo_notes"] = new_notes + paragraph_warnings
    post["problem_words"] = problem_words

    try:
        engine.save_post_update(post)
    except Exception:
        app.logger.exception("Failed to persist auto-optimize result")

    flash(f"Auto-optimized successfully! SEO Score improved: {before_score} → {new_score}/100.", "success")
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
        app.logger.exception("Failed to persist publish status")
    flash(f"Published successfully! URL: {published_url}", "success")
    return redirect(url_for("post_detail", post_id=post_id))


@app.route("/posts/<int:post_id>/social-post", methods=["POST"])
def social_post(post_id):
    """Auto-posts or simulates auto-posting to multiple social media channels."""
    post = next((p for p in engine.POSTS if p["id"] == post_id), None)
    if not post:
        flash("Post not found.", "error")
        return redirect(url_for("posts"))

    is_simulate = bool(request.form.get("simulate_mode"))
    url_to_share = post.get("published_url") or "https://content-desk.onrender.com"

    social_config = {
        "simulate": is_simulate,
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

    if not any(c.get("enabled") for c in [social_config["x"], social_config["linkedin"], social_config["facebook"]]):
        flash("Please select at least one social media platform to post.", "error")
        return redirect(url_for("post_detail", post_id=post_id))

    caption = f"{post['title']} — {post['meta_description']}"
    try:
        results = engine.autopost_to_social(caption, url_to_share, social_config)
        post["social_results"] = results
        engine.save_post_update(post)
        mode_text = "Simulated Social Post" if is_simulate else "Live Social Post"
        flash(f"{mode_text} Complete! Check results below.", "success")
    except Exception as e:
        app.logger.exception("Social posting error")
        flash(f"Social posting failed: {e}", "error")

    return redirect(url_for("post_detail", post_id=post_id))


@app.route("/export-audit.csv")
def export_audit_csv():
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
    port = int(os.environ.get("PORT", 5000))
    debug_mode = os.environ.get("FLASK_DEBUG", "true").lower() == "true"
    app.run(debug=debug_mode, host="0.0.0.0", port=port)

