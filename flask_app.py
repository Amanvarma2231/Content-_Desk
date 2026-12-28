"""
Content Desk — Flask web app
=============================
Run with:  python flask_app.py
Then open: http://127.0.0.1:5000

Routes:
  /                              - Audit a site (Crawl or WordPress REST API) & Prune/Optimize
  /audit/page/<id>               - Content Optimization & Pruning Studio (Before/After diff, WP sync, 301 redirects)
  /audit/optimize-all            - Batch-optimize all underperforming pages in the current audit
  /generate                      - Generate an SEO-optimized blog post
  /posts                         - Manage drafts & published posts
  /posts/<id>                    - Inspect, edit, auto-optimize, publish, and social-post
"""

import csv
import difflib
import io
import json
import logging
import os
from datetime import datetime
from urllib.parse import urlparse
from flask import Flask, Response, flash, jsonify, redirect, render_template, request, url_for

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from core import engine

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-secret-change-me")

if not app.debug:
    logging.basicConfig(level=logging.INFO)
    app.logger.setLevel(logging.INFO)

os.makedirs("posts", exist_ok=True)

engine.load_posts()

LAST_AUDIT = {"run_id": None, "root_url": "", "source_type": "crawl", "results": []}


def _sync_audit_cache():
    """Reloads latest audit run from SQLite if memory cache is empty or stale."""
    run, pages = engine.load_latest_audit()
    if run:
        LAST_AUDIT["run_id"] = run["id"]
        LAST_AUDIT["root_url"] = run["root_url"]
        LAST_AUDIT["source_type"] = run.get("source_type", "crawl")
        LAST_AUDIT["results"] = pages
    return LAST_AUDIT


def _wp_env_defaults():
    return {
        "wp_url": os.environ.get("WP_URL", ""),
        "wp_user": os.environ.get("WP_USER", ""),
        "wp_pass": os.environ.get("WP_PASS", ""),
    }


@app.route("/", methods=["GET", "POST"])
def audit():
    if request.method == "POST":
        audit_mode = request.form.get("audit_mode", "crawl")
        root_url = request.form.get("root_url", "").strip()
        wp_user = request.form.get("wp_user", "").strip()
        wp_pass = request.form.get("wp_pass", "").strip()
        wp_token = request.form.get("wp_token", "").strip()
        try:
            max_pages = max(1, min(60, int(request.form.get("max_pages", 15) or 15)))
        except ValueError:
            max_pages = 15

        if not root_url.startswith("http"):
            flash("Enter a full URL starting with http:// or https://", "error")
            return redirect(url_for("audit"))

        try:
            if audit_mode == "wordpress":
                results = engine.audit_wordpress_site(
                    root_url, wp_user=wp_user, wp_pass=wp_pass, wp_token=wp_token, max_pages=max_pages
                )
            else:
                results = engine.audit_site(root_url, max_pages=max_pages)
        except Exception as e:
            flash(f"Audit failed: {e}", "error")
            return redirect(url_for("audit"))

        run_id, saved_pages = engine.save_audit_results(root_url, results, source_type=audit_mode)
        LAST_AUDIT["run_id"] = run_id
        LAST_AUDIT["root_url"] = root_url
        LAST_AUDIT["source_type"] = audit_mode
        LAST_AUDIT["results"] = saved_pages
        flash(f"Audited {len(saved_pages)} page(s) on {root_url}. Use the action buttons below to optimize or prune.", "success")
        return redirect(url_for("audit"))

    _sync_audit_cache()
    results = LAST_AUDIT["results"]
    root_url = LAST_AUDIT["root_url"]
    source_type = LAST_AUDIT.get("source_type", "crawl")

    counts = {"KEEP": 0, "REFRESH": 0, "CONSOLIDATE": 0, "REMOVE": 0, "OPTIMIZED": 0}
    for r in results:
        counts[r["action"]] = counts.get(r["action"], 0) + 1
        if r.get("pruning_status") in ("optimized", "applied_wp", "consolidated", "removed"):
            counts["OPTIMIZED"] += 1
        r["suggestions"] = engine.build_issue_suggestions(r)

    has_redirects = any(bool(r.get("redirect_rule")) for r in results)

    return render_template(
        "audit.html",
        root_url=root_url,
        source_type=source_type,
        results=results,
        counts=counts,
        has_redirects=has_redirects,
        wp_defaults=_wp_env_defaults(),
    )


@app.route("/audit/optimize-all", methods=["POST"])
def audit_optimize_all():
    _sync_audit_cache()
    results = LAST_AUDIT["results"]
    if not results:
        flash("Run an audit first before batch optimizing.", "error")
        return redirect(url_for("audit"))

    hf_token = request.form.get("hf_token", "").strip() or os.environ.get("HF_TOKEN", "")
    site_links = [r["url"] for r in results if r.get("action") == "KEEP"] or [r["url"] for r in results[:3]]
    by_url = {r["url"]: r for r in results}
    optimized_count = 0

    for page in results:
        if page["action"] in ("REFRESH", "CONSOLIDATE") and page.get("pruning_status") == "pending":
            if page["action"] == "CONSOLIDATE" and page.get("duplicate_of_url") in by_url:
                target_page = by_url[page["duplicate_of_url"]]
                opt_data, _b, new_score, new_notes, new_wc, _diff, _chg, redirect_rule = engine.consolidate_pages(
                    target_page, page, hf_token=hf_token
                )
                engine.update_audit_page(
                    target_page["id"],
                    optimized_title=opt_data["title"],
                    optimized_meta=opt_data["meta_description"],
                    optimized_slug=opt_data["slug"],
                    optimized_markdown=opt_data["content_markdown"],
                    optimized_word_count=new_wc,
                    optimized_score=new_score,
                    optimized_notes=new_notes,
                    pruning_status="optimized",
                )
                engine.update_audit_page(
                    page["id"],
                    redirect_rule=json.dumps(redirect_rule),
                    pruning_status="consolidated",
                )
            else:
                opt_data, _b, new_score, new_notes, new_wc, _diff, _chg = engine.optimize_existing_content(
                    title=page.get("title", ""),
                    meta_description=page.get("meta_description", ""),
                    content_markdown=page.get("original_markdown", ""),
                    hf_token=hf_token,
                    site_links=site_links,
                    trending_keywords=page.get("trending_keywords"),
                    use_trends=True,
                )
                engine.update_audit_page(
                    page["id"],
                    optimized_title=opt_data["title"],
                    optimized_meta=opt_data["meta_description"],
                    optimized_slug=opt_data["slug"],
                    optimized_markdown=opt_data["content_markdown"],
                    optimized_word_count=new_wc,
                    optimized_score=new_score,
                    optimized_notes=new_notes,
                    trending_keywords=opt_data.get("trending_keywords", []),
                    pruning_status="optimized",
                )
            optimized_count += 1
        elif page["action"] == "REMOVE" and page.get("pruning_status") == "pending":
            redirect_rule = engine.generate_redirect_rule(page["url"], LAST_AUDIT.get("root_url") or "/")
            engine.update_audit_page(
                page["id"],
                redirect_rule=json.dumps(redirect_rule),
                pruning_status="removed",
            )
            optimized_count += 1

    _sync_audit_cache()
    flash(f"Processed {optimized_count} page(s): content optimized, consolidated, and pruning redirects generated.", "success")
    return redirect(url_for("audit"))


@app.route("/audit/page/<int:page_id>")
def audit_page_detail(page_id):
    page = engine.get_audit_page(page_id)
    if not page:
        flash("Audited page not found.", "error")
        return redirect(url_for("audit"))

    _sync_audit_cache()
    run_pages = LAST_AUDIT.get("results", [])

    redirect_data = None
    if page.get("redirect_rule"):
        try:
            redirect_data = json.loads(page["redirect_rule"])
        except ValueError:
            redirect_data = None

    opt_title = page.get("optimized_title") or page.get("title", "")
    opt_meta = page.get("optimized_meta") or page.get("meta_description", "")
    opt_md = page.get("optimized_markdown") or page.get("original_markdown", "")
    opt_html = engine._markdown_to_html(opt_md) if opt_md else ""

    diff_lines = []
    if page.get("optimized_markdown"):
        diff_lines = list(
            difflib.unified_diff(
                (page.get("original_markdown") or "").splitlines(),
                page["optimized_markdown"].splitlines(),
                fromfile="before.md",
                tofile="after_optimized.md",
                lineterm="",
                n=2,
            )
        )

    kw_list = engine.extract_top_keywords(opt_md, opt_title, limit=3)
    after_problem_words = engine.extract_problem_words(opt_md, target_keywords=kw_list, title=opt_title)
    trending_keywords = page.get("trending_keywords") or engine.fetch_seo_trends(
        opt_title or page.get("url", ""), seed_keywords=kw_list, limit=6, timeout=2
    ).get("keywords", [])

    suggestion_input = {
        "title": opt_title,
        "meta_description": opt_meta,
        "word_count": page.get("optimized_word_count") or page.get("word_count", 0),
        "seo_notes": page.get("optimized_notes") if page.get("optimized_markdown") else page.get("seo_notes", []),
        "problem_words": after_problem_words if page.get("optimized_markdown") else page.get("problem_words", {}),
        "trending_keywords": [] if page.get("optimized_markdown") else trending_keywords,
    }
    issue_suggestions = engine.build_issue_suggestions(suggestion_input)
    corrected_full_html = engine.build_corrected_full_html(
        page.get("url", ""), opt_title, opt_meta, opt_md, slug=page.get("optimized_slug", "")
    )

    wp_defaults = _wp_env_defaults()
    if not wp_defaults["wp_url"]:
        parsed_page = urlparse(page.get("url", ""))
        if parsed_page.scheme and parsed_page.netloc:
            wp_defaults["wp_url"] = f"{parsed_page.scheme}://{parsed_page.netloc}"

    return render_template(
        "audit_page.html",
        page=page,
        opt_title=opt_title,
        opt_meta=opt_meta,
        opt_md=opt_md,
        opt_html=opt_html,
        corrected_full_html=corrected_full_html,
        diff_lines=diff_lines,
        redirect_data=redirect_data,
        after_problem_words=after_problem_words,
        trending_keywords=trending_keywords,
        issue_suggestions=issue_suggestions,
        run_pages=run_pages,
        wp_defaults=wp_defaults,
        hf_token_default=os.environ.get("HF_TOKEN", ""),
    )


@app.route("/audit/page/<int:page_id>/optimize", methods=["POST"])
def audit_page_optimize(page_id):
    page = engine.get_audit_page(page_id)
    if not page:
        flash("Audited page not found.", "error")
        return redirect(url_for("audit"))

    _sync_audit_cache()
    keywords = request.form.get("keywords", "").strip()
    tone = request.form.get("tone", "informative").strip()
    hf_token = request.form.get("hf_token", "").strip() or os.environ.get("HF_TOKEN", "")
    model_name = request.form.get("model_name", "deepgrove/Bonsai").strip()
    operation = request.form.get("operation", "optimize")

    site_links = [r["url"] for r in LAST_AUDIT.get("results", []) if r["url"] != page["url"]][:3]

    if operation == "remove":
        target_redirect = request.form.get("redirect_target", "").strip() or LAST_AUDIT.get("root_url") or "/"
        redirect_rule = engine.generate_redirect_rule(page["url"], target_redirect)
        engine.update_audit_page(
            page_id,
            redirect_rule=json.dumps(redirect_rule),
            pruning_status="removed",
        )
        flash("Page marked for removal/pruning and 301 redirect rules generated (Wix / WordPress / .htaccess).", "success")
        return redirect(url_for("audit_page_detail", page_id=page_id))

    if operation == "consolidate":
        dup_url = request.form.get("target_url", "").strip() or page.get("duplicate_of_url", "")
        target_page = next((r for r in LAST_AUDIT.get("results", []) if r["url"] == dup_url), None)
        if target_page and target_page["id"] != page_id:
            opt_data, before_s, new_score, new_notes, new_wc, _diff, changes, redirect_rule = engine.consolidate_pages(
                target_page, page, hf_token=hf_token, model_name=model_name
            )
            engine.update_audit_page(
                target_page["id"],
                optimized_title=opt_data["title"],
                optimized_meta=opt_data["meta_description"],
                optimized_slug=opt_data["slug"],
                optimized_markdown=opt_data["content_markdown"],
                optimized_word_count=new_wc,
                optimized_score=new_score,
                optimized_notes=new_notes,
                pruning_status="optimized",
            )
            engine.update_audit_page(
                page_id,
                redirect_rule=json.dumps(redirect_rule),
                pruning_status="consolidated",
            )
            flash(
                f"Consolidated unique content into {target_page['url']} ({before_s} -> {new_score}/100) "
                f"and generated 301 redirect rule.",
                "success",
            )
            return redirect(url_for("audit_page_detail", page_id=target_page["id"]))

    # Default: Optimize & prune this page's content (with SEO Trends if enabled)
    source_md = page.get("optimized_markdown") or page.get("original_markdown") or ""
    source_title = page.get("optimized_title") or page.get("title", "")
    source_meta = page.get("optimized_meta") or page.get("meta_description", "")
    use_trends = request.form.get("use_trends", "1") != "0"
    custom_trends_raw = request.form.get("trending_keywords", "").strip()
    custom_trends = [t.strip() for t in custom_trends_raw.split(",") if t.strip()] if custom_trends_raw else page.get("trending_keywords")

    opt_data, before_s, new_score, new_notes, new_wc, _diff, changes = engine.optimize_existing_content(
        title=source_title,
        meta_description=source_meta,
        content_markdown=source_md,
        keywords=keywords,
        tone=tone,
        hf_token=hf_token,
        model_name=model_name,
        site_links=site_links,
        trending_keywords=custom_trends,
        use_trends=use_trends,
    )

    engine.update_audit_page(
        page_id,
        optimized_title=opt_data["title"],
        optimized_meta=opt_data["meta_description"],
        optimized_slug=opt_data["slug"],
        optimized_markdown=opt_data["content_markdown"],
        optimized_word_count=new_wc,
        optimized_score=new_score,
        optimized_notes=new_notes,
        trending_keywords=opt_data.get("trending_keywords", []),
        pruning_status="optimized",
    )

    summary = "; ".join(changes[:4])
    flash(f"Content optimized! SEO Score: {page['seo_score']} -> {new_score}/100. ({summary})", "success")
    return redirect(url_for("audit_page_detail", page_id=page_id))


@app.route("/audit/page/<int:page_id>/refresh-trends", methods=["POST"])
def audit_page_refresh_trends(page_id):
    page = engine.get_audit_page(page_id)
    if not page:
        flash("Audited page not found.", "error")
        return redirect(url_for("audit"))

    seed_topic = request.form.get("trend_topic", "").strip() or page.get("optimized_title") or page.get("title") or page.get("url", "")
    trend_res = engine.fetch_seo_trends(seed_topic, limit=6, timeout=3)
    kws = trend_res.get("keywords", [])
    engine.update_audit_page(page_id, trending_keywords=kws)
    flash(f"Fetched {len(kws)} SEO trend query(s) ({trend_res.get('source')}): {', '.join(kws[:4])}", "success")
    return redirect(url_for("audit_page_detail", page_id=page_id))


@app.route("/audit/page/<int:page_id>/download.html")
def audit_page_download_html(page_id):
    page = engine.get_audit_page(page_id)
    if not page:
        flash("Audited page not found.", "error")
        return redirect(url_for("audit"))

    title = page.get("optimized_title") or page.get("title", "Optimized Page")
    meta = page.get("optimized_meta") or page.get("meta_description", "")
    slug = page.get("optimized_slug") or engine._slugify(title)
    md = page.get("optimized_markdown") or page.get("original_markdown", "")
    full_html = engine.build_corrected_full_html(page.get("url", ""), title, meta, md, slug=slug)
    return Response(
        full_html,
        mimetype="text/html",
        headers={"Content-Disposition": f"attachment; filename={slug or 'corrected-page'}.html"},
    )


@app.route("/audit/page/<int:page_id>/push-webhook", methods=["POST"])
def audit_page_push_webhook(page_id):
    page = engine.get_audit_page(page_id)
    if not page:
        flash("Audited page not found.", "error")
        return redirect(url_for("audit"))

    webhook_url = request.form.get("webhook_url", "").strip()
    auth_header = request.form.get("auth_header", "").strip()
    simulate = bool(request.form.get("simulate_webhook"))

    title = page.get("optimized_title") or page.get("title", "")
    meta = page.get("optimized_meta") or page.get("meta_description", "")
    slug = page.get("optimized_slug") or engine._slugify(title)
    md = page.get("optimized_markdown") or page.get("original_markdown", "")
    body_html = engine._markdown_to_html(md)
    full_html = engine.build_corrected_full_html(page.get("url", ""), title, meta, md, slug=slug)

    payload = {
        "source": "content_desk",
        "page_url": page.get("url", ""),
        "action": page.get("action", "REFRESH"),
        "seo_score_before": page.get("seo_score", 0),
        "seo_score_after": page.get("optimized_score") or page.get("seo_score", 0),
        "title": title,
        "meta_description": meta,
        "slug": slug,
        "content_markdown": md,
        "content_html": body_html,
        "corrected_full_html": full_html,
        "trending_keywords": page.get("trending_keywords", []),
        "redirect_rule": json.loads(page["redirect_rule"]) if page.get("redirect_rule") else None,
    }

    try:
        res = engine.push_to_universal_webhook(webhook_url, payload, auth_header=auth_header, simulate=simulate)
        if not page.get("pruning_status") or page.get("pruning_status") == "pending":
            engine.update_audit_page(page_id, pruning_status="synced")
        flash(
            f"Universal CMS Sync ({res['status']} · HTTP {res['http_status']}) sent to {res['webhook_url']}!",
            "success",
        )
    except Exception as e:
        flash(f"Webhook sync failed: {e}", "error")

    return redirect(url_for("audit_page_detail", page_id=page_id))


@app.route("/audit/page/<int:page_id>/save", methods=["POST"])
def audit_page_save(page_id):
    page = engine.get_audit_page(page_id)
    if not page:
        flash("Audited page not found.", "error")
        return redirect(url_for("audit"))

    title = request.form.get("optimized_title", "").strip()
    meta = request.form.get("optimized_meta", "").strip()
    slug = engine._slugify(request.form.get("optimized_slug", "").strip() or title)
    content_md = request.form.get("optimized_markdown", "").strip()
    keywords = request.form.get("keywords", "").strip()
    kw_list = [k.strip() for k in keywords.split(",") if k.strip()] if keywords else engine.extract_top_keywords(content_md, title, 3)

    new_score, new_notes, new_wc = engine.analyze_text(title, meta, content_md, kw_list)
    engine.update_audit_page(
        page_id,
        optimized_title=title,
        optimized_meta=meta,
        optimized_slug=slug,
        optimized_markdown=content_md,
        optimized_word_count=new_wc,
        optimized_score=new_score,
        optimized_notes=new_notes,
        pruning_status="optimized",
    )
    flash(f"Saved manual edits — updated SEO Score: {new_score}/100 ({new_wc} words).", "success")
    return redirect(url_for("audit_page_detail", page_id=page_id))


@app.route("/audit/page/<int:page_id>/apply-wp", methods=["POST"])
def audit_page_apply_wp(page_id):
    page = engine.get_audit_page(page_id)
    if not page:
        flash("Audited page not found.", "error")
        return redirect(url_for("audit"))

    wp_url = request.form.get("wp_url", "").strip()
    wp_user = request.form.get("wp_user", "").strip()
    wp_pass = request.form.get("wp_pass", "").strip()
    wp_token = request.form.get("wp_token", "").strip()
    wp_action = request.form.get("wp_action", "update")  # update | draft | trash

    item_id = page.get("wp_item_id") or 0
    item_type = page.get("wp_item_type") or "posts"

    try:
        if not item_id and wp_url:
            found_id, found_type = engine._find_wp_item_by_url(
                wp_url, page["url"], wp_user=wp_user, wp_pass=wp_pass, wp_token=wp_token
            )
            if found_id:
                item_id, item_type = found_id, found_type
                engine.update_audit_page(page_id, wp_item_id=item_id, wp_item_type=item_type)

        if wp_action in ("draft", "trash"):
            new_status = engine.prune_wordpress_item(
                wp_url, wp_user, wp_pass, item_id, item_type=item_type, mode=wp_action, wp_token=wp_token
            )
            engine.update_audit_page(page_id, pruning_status="removed" if wp_action == "trash" else "applied_wp")
            flash(f"WordPress item #{item_id} pruned ({new_status}) on {wp_url}.", "success")
        else:
            title = page.get("optimized_title") or page.get("title", "")
            meta = page.get("optimized_meta") or page.get("meta_description", "")
            slug = page.get("optimized_slug") or engine._slugify(title)
            md = page.get("optimized_markdown") or page.get("original_markdown", "")

            if item_id:
                live_link = engine.update_wordpress_item(
                    wp_url, wp_user, wp_pass, item_id, item_type=item_type,
                    title=title, content_markdown=md, meta_description=meta, slug=slug, wp_token=wp_token
                )
            else:
                live_link = engine.publish_wordpress(
                    {"title": title, "content_markdown": md, "meta_description": meta, "slug": slug},
                    wp_url, wp_user, wp_pass, wp_token=wp_token
                )
            engine.update_audit_page(page_id, pruning_status="applied_wp")
            flash(f"Live WordPress content updated successfully! Link: {live_link}", "success")
    except Exception as e:
        flash(f"WordPress sync failed: {e}", "error")

    return redirect(url_for("audit_page_detail", page_id=page_id))


@app.route("/audit/page/<int:page_id>/to-post", methods=["POST"])
def audit_page_to_post(page_id):
    page = engine.get_audit_page(page_id)
    if not page:
        flash("Audited page not found.", "error")
        return redirect(url_for("audit"))

    title = page.get("optimized_title") or page.get("title", "Refreshed Page")
    meta = page.get("optimized_meta") or page.get("meta_description", "")
    slug = page.get("optimized_slug") or engine._slugify(title)
    md = page.get("optimized_markdown") or page.get("original_markdown", "")
    kw_list = engine.extract_top_keywords(md, title, 3)
    score, notes, wc = engine.analyze_text(title, meta, md, kw_list)

    post = {
        "id": engine.get_next_post_id(),
        "topic": title,
        "source_url": page["url"],
        "title": title,
        "meta_description": meta,
        "slug": slug,
        "content_markdown": md,
        "word_count": wc,
        "seo_score": score,
        "seo_notes": notes,
        "keywords": ", ".join(kw_list),
        "tone": "informative",
        "provider": "optimizer",
        "problem_words": engine.extract_problem_words(md, target_keywords=kw_list, title=title),
        "wp_item_id": page.get("wp_item_id", 0),
        "wp_item_type": page.get("wp_item_type", ""),
        "status": "draft",
        "published_url": "",
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    engine.save_new_post(post)
    engine.update_audit_page(page_id, linked_post_id=post["id"])
    flash(f"Added to Posts Ledger (#{post['id']:04d}) — SEO Score: {score}/100.", "success")
    return redirect(url_for("post_detail", post_id=post["id"]))


@app.route("/generate", methods=["GET", "POST"])
def generate():
    if request.method == "POST":
        provider = request.form.get("provider", "bonsai")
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

    kw_list = [k.strip() for k in post.get("keywords", "").split(",") if k.strip()]
    if "problem_words" not in post or not post["problem_words"]:
        post["problem_words"] = engine.extract_problem_words(
            post.get("content_markdown", ""),
            target_keywords=kw_list or engine.extract_top_keywords(post.get("content_markdown", ""), post.get("title", ""), 3),
            title=post.get("title", ""),
        )

    rendered_html = engine._markdown_to_html(post.get("content_markdown", ""))
    return render_template(
        "post_detail.html",
        post=post,
        rendered_html=rendered_html,
        wp_defaults=_wp_env_defaults(),
        hf_token_default=os.environ.get("HF_TOKEN", ""),
    )


@app.route("/posts/<int:post_id>/edit", methods=["POST"])
def edit_post(post_id):
    post = next((p for p in engine.POSTS if p["id"] == post_id), None)
    if not post:
        flash("Post not found.", "error")
        return redirect(url_for("posts"))

    title = request.form.get("title", "").strip() or post["title"]
    meta = request.form.get("meta_description", "").strip()
    slug = engine._slugify(request.form.get("slug", "").strip() or title)
    content_md = request.form.get("content_markdown", "").strip()
    keywords = request.form.get("keywords", post.get("keywords", "")).strip()

    kw_list = [k.strip() for k in keywords.split(",") if k.strip()]
    new_score, new_notes, new_wc = engine.analyze_text(title, meta, content_md, kw_list)
    para_warnings = engine.validate_paragraph_length(content_md)
    problem_words = engine.extract_problem_words(content_md, target_keywords=kw_list, title=title)

    post["title"] = title
    post["meta_description"] = meta
    post["slug"] = slug
    post["content_markdown"] = content_md
    post["keywords"] = keywords
    post["word_count"] = new_wc
    post["seo_score"] = new_score
    post["seo_notes"] = new_notes + para_warnings
    post["problem_words"] = problem_words

    try:
        engine.save_post_update(post)
    except Exception:
        app.logger.exception("Failed to save edited post")

    flash(f"Post updated and re-scored: {new_score}/100 ({new_wc} words).", "success")
    return redirect(url_for("post_detail", post_id=post_id))


@app.route("/posts/<int:post_id>/optimize", methods=["POST"])
def optimize(post_id):
    """SEO auto-optimize: optimizes and prunes the existing draft and re-scores."""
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

    changes = "; ".join(data.get("changes_made", [])[:4])
    flash(f"Auto-optimized! SEO Score: {before_score} -> {new_score}/100. ({changes})", "success")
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
            wp_token = request.form.get("wp_token", "").strip()
            published_url = engine.publish_wordpress(post, wp_url, wp_user, wp_pass, wp_token=wp_token)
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
    _sync_audit_cache()
    if not LAST_AUDIT["results"]:
        flash("Run an audit first — nothing to export yet.", "error")
        return redirect(url_for("audit"))

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "URL", "Title", "Original Words", "Original SEO Score",
        "Action", "Confidence", "Pruning Status", "Optimized Title",
        "Optimized Words", "Optimized SEO Score", "Reasoning",
    ])
    for r in LAST_AUDIT["results"]:
        writer.writerow([
            r["url"], r["title"], r["word_count"], r["seo_score"],
            r["action"], r["confidence"], r.get("pruning_status", "pending"),
            r.get("optimized_title", ""), r.get("optimized_word_count", 0),
            r.get("optimized_score", 0), r["reasoning"],
        ])

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=content_desk_audit.csv"},
    )


@app.route("/export-redirects.csv")
def export_redirects_csv():
    _sync_audit_cache()
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["Old Path (Source)", "New Path (Target)", "HTTP Status", "htaccess Rule"])
    count = 0
    for r in LAST_AUDIT["results"]:
        if r.get("redirect_rule"):
            try:
                rule = json.loads(r["redirect_rule"])
                writer.writerow([rule["source_path"], rule["target_path"], "301", rule["htaccess"]])
                count += 1
            except ValueError:
                continue
    if count == 0:
        flash("No 301 redirects generated yet — consolidate or prune a page first.", "info")
        return redirect(url_for("audit"))
    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=content_desk_redirects.csv"},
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
        "latest_audit_pages": len(LAST_AUDIT.get("results", [])),
    }


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    debug_mode = os.environ.get("FLASK_DEBUG", "true").lower() == "true"
    app.run(debug=debug_mode, host="0.0.0.0", port=port)
