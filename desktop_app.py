"""
Content Desk — Tkinter desktop app
====================================
Run with:  python desktop_app.py

Three tabs, mirroring the Flask web app, built on the SAME core.engine
module — no logic is duplicated, only the UI differs:
  1. Audit & Prune  - crawl a site or connect WordPress REST API, optimize weak pages,
                      consolidate/prune & generate 301 redirects, push live updates
  2. Generate Blog  - write & auto-optimize an SEO post
  3. Publish        - publish locally or to WordPress + social media (live or simulated)
"""

import threading
import tkinter as tk
from datetime import datetime
from tkinter import ttk, messagebox, scrolledtext

from core import engine

engine.load_posts()


class ContentDeskApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Content Desk — Pruning, Optimization & Publishing")
        self.geometry("1100x760")

        self.last_audit_results = []
        self.current_post = None

        notebook = ttk.Notebook(self)
        notebook.pack(fill="both", expand=True, padx=8, pady=8)

        self.audit_tab = ttk.Frame(notebook)
        self.generate_tab = ttk.Frame(notebook)
        self.publish_tab = ttk.Frame(notebook)

        notebook.add(self.audit_tab, text="🔍 Audit & Prune")
        notebook.add(self.generate_tab, text="✍️ Generate & Optimize")
        notebook.add(self.publish_tab, text="🚀 Publish & Social")

        self._build_audit_tab()
        self._build_generate_tab()
        self._build_publish_tab()

    # ------------------------------------------------------------------
    # Tab 1: Audit, Optimize & Prune
    # ------------------------------------------------------------------
    def _build_audit_tab(self):
        frame = self.audit_tab

        form = ttk.Frame(frame)
        form.pack(fill="x", padx=10, pady=8)

        ttk.Label(form, text="Website URL:").grid(row=0, column=0, sticky="w")
        self.audit_url_var = tk.StringVar()
        ttk.Entry(form, textvariable=self.audit_url_var, width=44).grid(row=0, column=1, padx=5)

        ttk.Label(form, text="Mode:").grid(row=0, column=2, sticky="w")
        self.audit_mode_var = tk.StringVar(value="crawl")
        ttk.Combobox(
            form, textvariable=self.audit_mode_var, width=12,
            values=["crawl", "wordpress"], state="readonly",
        ).grid(row=0, column=3, padx=5)

        ttk.Label(form, text="Max pages:").grid(row=0, column=4, sticky="w")
        self.audit_maxpages_var = tk.IntVar(value=15)
        ttk.Entry(form, textvariable=self.audit_maxpages_var, width=6).grid(row=0, column=5, padx=5)

        self.audit_btn = ttk.Button(form, text="Run Audit", command=self._run_audit_threaded)
        self.audit_btn.grid(row=0, column=6, padx=6)

        self.audit_status_var = tk.StringVar(value="Enter a Wix/WordPress/public URL and click Run Audit.")
        ttk.Label(frame, textvariable=self.audit_status_var, foreground="blue").pack(anchor="w", padx=10)

        columns = ("url", "title", "words", "score", "action", "status", "reasoning")
        self.audit_tree = ttk.Treeview(frame, columns=columns, show="headings", height=12)
        headings = {
            "url": "URL", "title": "Title", "words": "Words", "score": "Score",
            "action": "Action", "status": "State", "reasoning": "Reasoning",
        }
        widths = {"url": 210, "title": 150, "words": 60, "score": 80, "action": 95, "status": 85, "reasoning": 290}
        for col in columns:
            self.audit_tree.heading(col, text=headings[col])
            self.audit_tree.column(col, width=widths[col], anchor="w")
        self.audit_tree.pack(fill="both", expand=True, padx=10, pady=6)

        action_bar = ttk.Frame(frame)
        action_bar.pack(fill="x", padx=10, pady=4)
        self.optimize_page_btn = ttk.Button(
            action_bar, text="✨ Optimize Selected Page", command=self._optimize_selected_page
        )
        self.optimize_page_btn.pack(side="left", padx=4)
        self.prune_page_btn = ttk.Button(
            action_bar, text="✂️ Generate 301 Redirect (Prune)", command=self._prune_selected_page
        )
        self.prune_page_btn.pack(side="left", padx=4)
        self.load_to_editor_btn = ttk.Button(
            action_bar, text="➡️ Send Optimized Draft to Publish Tab", command=self._send_audit_page_to_publish
        )
        self.load_to_editor_btn.pack(side="left", padx=4)

        self.audit_preview = scrolledtext.ScrolledText(frame, wrap="word", height=11)
        self.audit_preview.pack(fill="both", expand=True, padx=10, pady=6)

    def _run_audit_threaded(self):
        url = self.audit_url_var.get().strip()
        if not url.startswith("http"):
            messagebox.showerror("Content Desk", "Enter a full URL starting with http:// or https://")
            return
        self.audit_btn.config(state="disabled")
        self.audit_status_var.set("Crawling and scoring — please wait…")
        threading.Thread(target=self._run_audit, args=(url,), daemon=True).start()

    def _run_audit(self, url):
        try:
            max_pages = int(self.audit_maxpages_var.get() or 15)
            mode = self.audit_mode_var.get()
            if mode == "wordpress":
                results = engine.audit_wordpress_site(url, max_pages=max_pages)
            else:
                results = engine.audit_site(url, max_pages=max_pages)
            _run_id, saved_results = engine.save_audit_results(url, results, source_type=mode)
        except Exception as e:
            self.after(0, lambda err=str(e): self._audit_failed(err))
            return
        self.after(0, lambda: self._audit_done(url, saved_results))

    def _audit_failed(self, error_msg):
        self.audit_status_var.set(f"⚠️ Audit failed: {error_msg}")
        self.audit_btn.config(state="normal")

    def _audit_done(self, url, results):
        self.last_audit_results = results
        self._refresh_audit_tree()
        counts = {}
        for r in results:
            counts[r["action"]] = counts.get(r["action"], 0) + 1
        summary = " · ".join(f"{k}: {v}" for k, v in counts.items())
        self.audit_status_var.set(f"✅ Audited {len(results)} page(s) on {url} — {summary}")
        self.audit_btn.config(state="normal")

    def _refresh_audit_tree(self):
        for row in self.audit_tree.get_children():
            self.audit_tree.delete(row)
        for idx, r in enumerate(self.last_audit_results):
            score_str = f"{r['seo_score']}"
            if r.get("optimized_score"):
                score_str = f"{r['seo_score']}→{r['optimized_score']}"
            self.audit_tree.insert("", "end", iid=str(idx), values=(
                r["url"], r["title"][:35], r.get("optimized_word_count") or r["word_count"],
                score_str, r["action"], r.get("pruning_status", "pending"), r["reasoning"],
            ))

    def _selected_audit_index(self):
        sel = self.audit_tree.selection()
        if not sel:
            messagebox.showinfo("Content Desk", "Select a page row in the audit table first.")
            return None
        return int(sel[0])

    def _optimize_selected_page(self):
        idx = self._selected_audit_index()
        if idx is None:
            return
        page = self.last_audit_results[idx]
        site_links = [r["url"] for r in self.last_audit_results if r["url"] != page["url"]][:3]
        opt_data, before_s, new_score, new_notes, new_wc, diff_lines, changes = engine.optimize_existing_content(
            title=page.get("optimized_title") or page.get("title", ""),
            meta_description=page.get("optimized_meta") or page.get("meta_description", ""),
            content_markdown=page.get("optimized_markdown") or page.get("original_markdown", ""),
            hf_token=self.hf_token_var.get().strip(),
            site_links=site_links,
            trending_keywords=page.get("trending_keywords"),
            use_trends=True,
        )
        page["optimized_title"] = opt_data["title"]
        page["optimized_meta"] = opt_data["meta_description"]
        page["optimized_slug"] = opt_data["slug"]
        page["optimized_markdown"] = opt_data["content_markdown"]
        page["optimized_word_count"] = new_wc
        page["optimized_score"] = new_score
        page["trending_keywords"] = opt_data.get("trending_keywords", [])
        page["pruning_status"] = "optimized"
        if page.get("id"):
            engine.update_audit_page(
                page["id"],
                optimized_title=opt_data["title"],
                optimized_meta=opt_data["meta_description"],
                optimized_slug=opt_data["slug"],
                optimized_markdown=opt_data["content_markdown"],
                optimized_word_count=new_wc,
                optimized_score=new_score,
                optimized_notes=new_notes,
                trending_keywords=page["trending_keywords"],
                pruning_status="optimized",
            )
        self._refresh_audit_tree()
        self.audit_status_var.set(f"✨ Optimized {page['url']} — Score: {before_s} → {new_score}/100 ({new_wc} words)")
        self.audit_preview.delete("1.0", tk.END)
        self.audit_preview.insert(tk.END, f"OPTIMIZED TITLE: {opt_data['title']}\n")
        self.audit_preview.insert(tk.END, f"OPTIMIZED META:  {opt_data['meta_description']}\n")
        self.audit_preview.insert(tk.END, f"SEO TRENDS USED: {', '.join(page['trending_keywords'])}\n")
        self.audit_preview.insert(tk.END, "CHANGES: " + "; ".join(changes) + "\n\n")
        self.audit_preview.insert(tk.END, opt_data["content_markdown"])

    def _prune_selected_page(self):
        idx = self._selected_audit_index()
        if idx is None:
            return
        page = self.last_audit_results[idx]
        target = page.get("duplicate_of_url") or self.audit_url_var.get().strip() or "/"
        rule = engine.generate_redirect_rule(page["url"], target)
        page["pruning_status"] = "removed"
        if page.get("id"):
            import json
            engine.update_audit_page(page["id"], redirect_rule=json.dumps(rule), pruning_status="removed")
        self._refresh_audit_tree()
        self.audit_preview.delete("1.0", tk.END)
        self.audit_preview.insert(tk.END, f"301 REDIRECT GENERATED FOR: {page['url']}\n\n")
        self.audit_preview.insert(tk.END, f".htaccess:  {rule['htaccess']}\n")
        self.audit_preview.insert(tk.END, f"Wix CSV:    {rule['wix_csv']}\n")
        self.audit_preview.insert(tk.END, f"WP CSV:     {rule['wp_redirection_csv']}\n")

    def _send_audit_page_to_publish(self):
        idx = self._selected_audit_index()
        if idx is None:
            return
        page = self.last_audit_results[idx]
        title = page.get("optimized_title") or page.get("title", "Refreshed Page")
        meta = page.get("optimized_meta") or page.get("meta_description", "")
        md = page.get("optimized_markdown") or page.get("original_markdown", "")
        slug = page.get("optimized_slug") or engine._slugify(title)
        score, notes, wc = engine.analyze_text(title, meta, md)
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
            "wp_item_id": page.get("wp_item_id", 0),
            "wp_item_type": page.get("wp_item_type", ""),
            "status": "draft",
            "published_url": "",
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        engine.save_new_post(post)
        self.current_post = post
        self.publish_post_label_var.set(f"Ready to Publish/Update: \"{post['title']}\" (SEO {post['seo_score']}/100)")
        messagebox.showinfo("Content Desk", "Saved to Posts Ledger and loaded into Publish tab!")

    # ------------------------------------------------------------------
    # Tab 2: Generate & Auto-Optimize Blog
    # ------------------------------------------------------------------
    def _build_generate_tab(self):
        frame = self.generate_tab

        form = ttk.Frame(frame)
        form.pack(fill="x", padx=10, pady=10)

        ttk.Label(form, text="Hugging Face token (optional):").grid(row=0, column=0, sticky="w")
        self.hf_token_var = tk.StringVar()
        ttk.Entry(form, textvariable=self.hf_token_var, width=36, show="*").grid(row=0, column=1, padx=5, sticky="w")

        ttk.Label(form, text="Model:").grid(row=0, column=2, sticky="w")
        self.model_var = tk.StringVar(value="deepgrove/Bonsai")
        ttk.Entry(form, textvariable=self.model_var, width=25).grid(row=0, column=3, padx=5, sticky="w")

        ttk.Label(form, text="Topic:").grid(row=1, column=0, sticky="w", pady=6)
        self.topic_var = tk.StringVar()
        ttk.Entry(form, textvariable=self.topic_var, width=60).grid(row=1, column=1, columnspan=3, padx=5, sticky="w", pady=6)

        ttk.Label(form, text="Keywords (comma sep):").grid(row=2, column=0, sticky="w")
        self.keywords_var = tk.StringVar()
        ttk.Entry(form, textvariable=self.keywords_var, width=40).grid(row=2, column=1, padx=5, sticky="w")

        ttk.Label(form, text="Tone:").grid(row=2, column=2, sticky="w")
        self.tone_var = tk.StringVar(value="informative")
        ttk.Combobox(
            form, textvariable=self.tone_var, width=15,
            values=["informative", "conversational", "professional", "playful"],
        ).grid(row=2, column=3, padx=5, sticky="w")

        ttk.Label(form, text="Length (words):").grid(row=3, column=0, sticky="w", pady=6)
        self.length_var = tk.IntVar(value=800)
        ttk.Entry(form, textvariable=self.length_var, width=10).grid(row=3, column=1, sticky="w", padx=5, pady=6)

        btn_row = ttk.Frame(form)
        btn_row.grid(row=3, column=3, sticky="e", padx=5)
        self.generate_btn = ttk.Button(btn_row, text="Generate Draft", command=self._run_generate_threaded)
        self.generate_btn.pack(side="left", padx=3)
        self.optimize_draft_btn = ttk.Button(btn_row, text="Auto-Optimize Draft", command=self._optimize_current_draft)
        self.optimize_draft_btn.pack(side="left", padx=3)

        self.generate_status_var = tk.StringVar(value="Fill in the form and click Generate Draft.")
        ttk.Label(frame, textvariable=self.generate_status_var, foreground="blue").pack(anchor="w", padx=10)

        self.generate_output = scrolledtext.ScrolledText(frame, wrap="word", height=26)
        self.generate_output.pack(fill="both", expand=True, padx=10, pady=10)

    def _run_generate_threaded(self):
        topic = self.topic_var.get().strip()
        if not topic:
            messagebox.showerror("Content Desk", "Enter a topic to write about.")
            return
        self.generate_btn.config(state="disabled")
        self.generate_status_var.set("Generating humanized SEO draft…")
        threading.Thread(target=self._run_generate, daemon=True).start()

    def _run_generate(self):
        try:
            data = engine.generate_blog_post(
                self.hf_token_var.get().strip(),
                self.model_var.get().strip(),
                self.topic_var.get().strip(),
                self.keywords_var.get().strip(),
                self.tone_var.get(),
                int(self.length_var.get() or 800),
            )
        except Exception as e:
            self.after(0, lambda err=str(e): self._generate_failed(err))
            return

        kw_list = [k.strip() for k in self.keywords_var.get().split(",") if k.strip()]
        score, notes, word_count = engine.analyze_text(
            data["title"], data["meta_description"], data["content_markdown"], kw_list
        )
        post = {
            "id": engine.get_next_post_id(),
            "topic": self.topic_var.get().strip(),
            "title": data["title"],
            "meta_description": data["meta_description"],
            "slug": data["slug"],
            "content_markdown": data["content_markdown"],
            "word_count": word_count,
            "seo_score": score,
            "seo_notes": notes,
            "keywords": self.keywords_var.get().strip(),
            "tone": self.tone_var.get(),
            "status": "draft",
            "published_url": "",
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        engine.save_new_post(post)
        self.after(0, lambda: self._generate_done(post, notes))

    def _optimize_current_draft(self):
        if not self.current_post:
            messagebox.showinfo("Content Desk", "Generate or load a draft first.")
            return
        post = self.current_post
        before_s = post["seo_score"]
        data, new_score, new_notes, new_wc = engine.auto_optimize_post(
            self.hf_token_var.get().strip(),
            self.model_var.get().strip(),
            post["title"],
            post["meta_description"],
            post["content_markdown"],
            issues=post.get("seo_notes", []),
            keywords=post.get("keywords", ""),
            tone=post.get("tone", "informative"),
        )
        post["title"] = data["title"]
        post["meta_description"] = data["meta_description"]
        post["slug"] = data["slug"]
        post["content_markdown"] = data["content_markdown"]
        post["word_count"] = new_wc
        post["seo_score"] = new_score
        post["seo_notes"] = new_notes
        engine.save_post_update(post)
        self._generate_done(post, new_notes)
        self.generate_status_var.set(f"✅ Auto-optimized: SEO {before_s} → {new_score}/100 ({new_wc} words)")

    def _generate_failed(self, error_msg):
        self.generate_status_var.set(f"⚠️ Generation failed: {error_msg}")
        self.generate_btn.config(state="normal")

    def _generate_done(self, post, notes):
        self.current_post = post
        self.generate_status_var.set(f"✅ Draft ready — SEO score {post['seo_score']}/100 ({post['word_count']} words).")
        self.generate_btn.config(state="normal")

        self.generate_output.delete("1.0", tk.END)
        self.generate_output.insert(tk.END, f"TITLE: {post['title']}\n")
        self.generate_output.insert(tk.END, f"META: {post['meta_description']}\n")
        self.generate_output.insert(tk.END, f"SLUG: {post['slug']}\n\n")
        if notes:
            self.generate_output.insert(tk.END, "SEO NOTES:\n" + "\n".join(f"- {n}" for n in notes) + "\n\n")
        self.generate_output.insert(tk.END, "-" * 70 + "\n\n")
        self.generate_output.insert(tk.END, post["content_markdown"])

        self.publish_post_label_var.set(f"Publishing: \"{post['title']}\" (SEO score {post['seo_score']}/100)")

    # ------------------------------------------------------------------
    # Tab 3: Publish & Social
    # ------------------------------------------------------------------
    def _build_publish_tab(self):
        frame = self.publish_tab

        self.publish_post_label_var = tk.StringVar(value="No draft yet — generate or optimize one first.")
        ttk.Label(frame, textvariable=self.publish_post_label_var, font=("", 11, "bold")).pack(anchor="w", padx=10, pady=10)

        target_frame = ttk.LabelFrame(frame, text="Publish target")
        target_frame.pack(fill="x", padx=10, pady=5)

        self.publish_target_var = tk.StringVar(value="local")
        ttk.Radiobutton(
            target_frame, text="Local file (HTML/Markdown)", variable=self.publish_target_var,
            value="local", command=self._toggle_wp_fields,
        ).pack(anchor="w", padx=10, pady=2)
        ttk.Radiobutton(
            target_frame, text="WordPress (Create New or Update Existing Page)", variable=self.publish_target_var,
            value="wordpress", command=self._toggle_wp_fields,
        ).pack(anchor="w", padx=10, pady=2)

        self.wp_frame = ttk.Frame(target_frame)
        ttk.Label(self.wp_frame, text="Site URL:").grid(row=0, column=0, sticky="w")
        self.wp_url_var = tk.StringVar()
        ttk.Entry(self.wp_frame, textvariable=self.wp_url_var, width=30).grid(row=0, column=1, padx=5)
        ttk.Label(self.wp_frame, text="Username:").grid(row=0, column=2, sticky="w")
        self.wp_user_var = tk.StringVar()
        ttk.Entry(self.wp_frame, textvariable=self.wp_user_var, width=20).grid(row=0, column=3, padx=5)
        ttk.Label(self.wp_frame, text="App password:").grid(row=0, column=4, sticky="w")
        self.wp_pass_var = tk.StringVar()
        ttk.Entry(self.wp_frame, textvariable=self.wp_pass_var, width=20, show="*").grid(row=0, column=5, padx=5)
        self.wp_frame.pack(fill="x", padx=10, pady=5)
        self.wp_frame.pack_forget()

        social_frame = ttk.LabelFrame(frame, text="Auto-post to social media (optional)")
        social_frame.pack(fill="x", padx=10, pady=10)

        self.simulate_social_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            social_frame, text="Simulation Mode (safe demo without API keys)", variable=self.simulate_social_var
        ).grid(row=0, column=0, columnspan=3, sticky="w", padx=10, pady=4)

        self.x_enabled_var = tk.BooleanVar()
        ttk.Checkbutton(social_frame, text="Post to X (Twitter)", variable=self.x_enabled_var).grid(row=1, column=0, sticky="w", padx=10)
        self.x_api_key_var, self.x_api_secret_var = tk.StringVar(), tk.StringVar()
        self.x_access_token_var, self.x_access_secret_var = tk.StringVar(), tk.StringVar()
        ttk.Entry(social_frame, textvariable=self.x_api_key_var, width=16, show="*").grid(row=1, column=1)
        ttk.Entry(social_frame, textvariable=self.x_api_secret_var, width=16, show="*").grid(row=1, column=2)
        ttk.Entry(social_frame, textvariable=self.x_access_token_var, width=16, show="*").grid(row=1, column=3)
        ttk.Entry(social_frame, textvariable=self.x_access_secret_var, width=16, show="*").grid(row=1, column=4)

        self.linkedin_enabled_var = tk.BooleanVar()
        ttk.Checkbutton(social_frame, text="Post to LinkedIn", variable=self.linkedin_enabled_var).grid(row=2, column=0, sticky="w", padx=10, pady=6)
        self.linkedin_token_var = tk.StringVar()
        ttk.Entry(social_frame, textvariable=self.linkedin_token_var, width=34, show="*").grid(row=2, column=1, columnspan=2)

        self.fb_enabled_var = tk.BooleanVar()
        ttk.Checkbutton(social_frame, text="Post to Facebook Page", variable=self.fb_enabled_var).grid(row=3, column=0, sticky="w", padx=10, pady=6)
        self.fb_page_id_var, self.fb_token_var = tk.StringVar(), tk.StringVar()
        ttk.Entry(social_frame, textvariable=self.fb_page_id_var, width=16).grid(row=3, column=1)
        ttk.Entry(social_frame, textvariable=self.fb_token_var, width=16, show="*").grid(row=3, column=2)

        self.publish_btn = ttk.Button(frame, text="🚀 Publish Now", command=self._run_publish_threaded)
        self.publish_btn.pack(anchor="w", padx=10, pady=10)

        self.publish_status_var = tk.StringVar(value="")
        ttk.Label(frame, textvariable=self.publish_status_var, foreground="blue", wraplength=960, justify="left").pack(anchor="w", padx=10)

    def _toggle_wp_fields(self):
        if self.publish_target_var.get() == "wordpress":
            self.wp_frame.pack(fill="x", padx=10, pady=5)
        else:
            self.wp_frame.pack_forget()

    def _run_publish_threaded(self):
        if not self.current_post:
            messagebox.showerror("Content Desk", "Generate or load a draft first.")
            return
        self.publish_btn.config(state="disabled")
        self.publish_status_var.set("Publishing…")
        threading.Thread(target=self._run_publish, daemon=True).start()

    def _run_publish(self):
        post = self.current_post
        try:
            if self.publish_target_var.get() == "wordpress":
                url = engine.publish_wordpress(
                    post, self.wp_url_var.get().strip(),
                    self.wp_user_var.get().strip(), self.wp_pass_var.get().strip(),
                )
            else:
                url = engine.publish_local(post)
        except Exception as e:
            self.after(0, lambda err=str(e): self._publish_failed(err))
            return

        post["status"] = "published"
        post["published_url"] = url
        engine.save_post_update(post)

        social_config = {
            "simulate": self.simulate_social_var.get(),
            "x": {
                "enabled": self.x_enabled_var.get(),
                "api_key": self.x_api_key_var.get(), "api_secret": self.x_api_secret_var.get(),
                "access_token": self.x_access_token_var.get(), "access_token_secret": self.x_access_secret_var.get(),
            },
            "linkedin": {"enabled": self.linkedin_enabled_var.get(), "access_token": self.linkedin_token_var.get()},
            "facebook": {
                "enabled": self.fb_enabled_var.get(),
                "page_id": self.fb_page_id_var.get(),
                "page_access_token": self.fb_token_var.get(),
            },
        }
        social_results = {}
        if any(c.get("enabled") for k, c in social_config.items() if isinstance(c, dict)):
            caption = f"{post['title']} — {post['meta_description']}"
            social_results = engine.autopost_to_social(caption, url, social_config)
            post["social_results"] = social_results
            engine.save_post_update(post)

        self.after(0, lambda: self._publish_done(url, social_results))

    def _publish_failed(self, error_msg):
        self.publish_status_var.set(f"⚠️ Publishing failed: {error_msg}")
        self.publish_btn.config(state="normal")

    def _publish_done(self, url, social_results):
        msg = f"✅ Published: {url}"
        if social_results:
            msg += f"\nSocial posting results: {social_results}"
        self.publish_status_var.set(msg)
        self.publish_btn.config(state="normal")


if __name__ == "__main__":
    app = ContentDeskApp()
    app.mainloop()
