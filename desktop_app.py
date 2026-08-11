"""
Content Desk — Tkinter desktop app
====================================
Run with:  python desktop_app.py

Three tabs, mirroring the Flask web app, built on the SAME core.engine
module — no logic is duplicated, only the UI differs:
  1. Audit & Prune  - crawl a site, get Keep/Refresh/Consolidate/Remove
  2. Generate Blog  - write an SEO-optimized post with a Hugging Face model
  3. Publish        - publish the last generated draft locally or to WordPress
"""

import threading
import tkinter as tk
from datetime import datetime
from tkinter import ttk, messagebox, scrolledtext

from core import engine

engine.load_posts()  # restore any posts saved in a previous session


class ContentDeskApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Content Desk")
        self.geometry("1000x700")

        self.last_audit_results = []
        self.current_post = None

        notebook = ttk.Notebook(self)
        notebook.pack(fill="both", expand=True, padx=8, pady=8)

        self.audit_tab = ttk.Frame(notebook)
        self.generate_tab = ttk.Frame(notebook)
        self.publish_tab = ttk.Frame(notebook)

        notebook.add(self.audit_tab, text="🔍 Audit & Prune")
        notebook.add(self.generate_tab, text="✍️ Generate Blog")
        notebook.add(self.publish_tab, text="🚀 Publish")

        self._build_audit_tab()
        self._build_generate_tab()
        self._build_publish_tab()

    # ------------------------------------------------------------------
    # Tab 1: Audit & Prune
    # ------------------------------------------------------------------
    def _build_audit_tab(self):
        frame = self.audit_tab

        form = ttk.Frame(frame)
        form.pack(fill="x", padx=10, pady=10)

        ttk.Label(form, text="Website URL:").grid(row=0, column=0, sticky="w")
        self.audit_url_var = tk.StringVar()
        ttk.Entry(form, textvariable=self.audit_url_var, width=50).grid(row=0, column=1, padx=5)

        ttk.Label(form, text="Max pages:").grid(row=0, column=2, sticky="w")
        self.audit_maxpages_var = tk.IntVar(value=15)
        ttk.Entry(form, textvariable=self.audit_maxpages_var, width=6).grid(row=0, column=3, padx=5)

        self.audit_btn = ttk.Button(form, text="Run Audit", command=self._run_audit_threaded)
        self.audit_btn.grid(row=0, column=4, padx=10)

        self.audit_status_var = tk.StringVar(value="Enter a URL and click Run Audit.")
        ttk.Label(frame, textvariable=self.audit_status_var, foreground="blue").pack(anchor="w", padx=10)

        columns = ("url", "title", "words", "score", "action", "confidence", "reasoning")
        self.audit_tree = ttk.Treeview(frame, columns=columns, show="headings", height=20)
        headings = {
            "url": "URL", "title": "Title", "words": "Words", "score": "SEO Score",
            "action": "Action", "confidence": "Confidence", "reasoning": "Reasoning",
        }
        widths = {"url": 220, "title": 150, "words": 60, "score": 70, "action": 90, "confidence": 80, "reasoning": 260}
        for col in columns:
            self.audit_tree.heading(col, text=headings[col])
            self.audit_tree.column(col, width=widths[col], anchor="w")
        self.audit_tree.pack(fill="both", expand=True, padx=10, pady=10)

    def _run_audit_threaded(self):
        url = self.audit_url_var.get().strip()
        if not url.startswith("http"):
            messagebox.showerror("Content Desk", "Enter a full URL starting with http:// or https://")
            return
        self.audit_btn.config(state="disabled")
        self.audit_status_var.set("Crawling and scoring — this can take a bit for larger sites…")
        threading.Thread(target=self._run_audit, args=(url,), daemon=True).start()

    def _run_audit(self, url):
        try:
            max_pages = int(self.audit_maxpages_var.get() or 15)
            results = engine.audit_site(url, max_pages=max_pages)
        except Exception as e:
            self.after(0, lambda: self._audit_failed(str(e)))
            return
        self.after(0, lambda: self._audit_done(url, results))

    def _audit_failed(self, error_msg):
        self.audit_status_var.set(f"⚠️ Crawl failed: {error_msg}")
        self.audit_btn.config(state="normal")

    def _audit_done(self, url, results):
        self.last_audit_results = results
        for row in self.audit_tree.get_children():
            self.audit_tree.delete(row)
        for r in results:
            self.audit_tree.insert("", "end", values=(
                r["url"], r["title"][:40], r["word_count"], f"{r['seo_score']}/100",
                r["action"], f"{r['confidence']}%", r["reasoning"],
            ))
        counts = {}
        for r in results:
            counts[r["action"]] = counts.get(r["action"], 0) + 1
        summary = " · ".join(f"{k}: {v}" for k, v in counts.items())
        self.audit_status_var.set(f"✅ Audited {len(results)} page(s) on {url} — {summary}")
        self.audit_btn.config(state="normal")

    # ------------------------------------------------------------------
    # Tab 2: Generate Blog
    # ------------------------------------------------------------------
    def _build_generate_tab(self):
        frame = self.generate_tab

        form = ttk.Frame(frame)
        form.pack(fill="x", padx=10, pady=10)

        ttk.Label(form, text="Hugging Face token:").grid(row=0, column=0, sticky="w")
        self.hf_token_var = tk.StringVar()
        ttk.Entry(form, textvariable=self.hf_token_var, width=40, show="*").grid(row=0, column=1, padx=5, sticky="w")

        ttk.Label(form, text="Model:").grid(row=0, column=2, sticky="w")
        self.model_var = tk.StringVar(value="google/gemma-2-9b-it")
        ttk.Entry(form, textvariable=self.model_var, width=25).grid(row=0, column=3, padx=5, sticky="w")

        ttk.Label(form, text="Topic:").grid(row=1, column=0, sticky="w", pady=6)
        self.topic_var = tk.StringVar()
        ttk.Entry(form, textvariable=self.topic_var, width=60).grid(row=1, column=1, columnspan=3, padx=5, sticky="w", pady=6)

        ttk.Label(form, text="Keywords (comma sep):").grid(row=2, column=0, sticky="w")
        self.keywords_var = tk.StringVar()
        ttk.Entry(form, textvariable=self.keywords_var, width=40).grid(row=2, column=1, padx=5, sticky="w")

        ttk.Label(form, text="Tone:").grid(row=2, column=2, sticky="w")
        self.tone_var = tk.StringVar(value="informative")
        ttk.Combobox(form, textvariable=self.tone_var, width=15,
                     values=["informative", "conversational", "professional", "playful"]).grid(row=2, column=3, padx=5, sticky="w")

        ttk.Label(form, text="Length (words):").grid(row=3, column=0, sticky="w", pady=6)
        self.length_var = tk.IntVar(value=800)
        ttk.Entry(form, textvariable=self.length_var, width=10).grid(row=3, column=1, sticky="w", padx=5, pady=6)

        self.generate_btn = ttk.Button(form, text="Generate Draft", command=self._run_generate_threaded)
        self.generate_btn.grid(row=3, column=3, sticky="e", padx=5)

        self.generate_status_var = tk.StringVar(value="Fill in the form and click Generate Draft.")
        ttk.Label(frame, textvariable=self.generate_status_var, foreground="blue").pack(anchor="w", padx=10)

        self.generate_output = scrolledtext.ScrolledText(frame, wrap="word", height=28)
        self.generate_output.pack(fill="both", expand=True, padx=10, pady=10)

    def _run_generate_threaded(self):
        topic = self.topic_var.get().strip()
        if not topic:
            messagebox.showerror("Content Desk", "Enter a topic to write about.")
            return
        self.generate_btn.config(state="disabled")
        self.generate_status_var.set("Generating with Gemma — this can take 10-30 seconds…")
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
            self.after(0, lambda: self._generate_failed(str(e)))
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
            "status": "draft",
            "published_url": "",
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        engine.save_new_post(post)
        self.after(0, lambda: self._generate_done(post, notes))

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
    # Tab 3: Publish
    # ------------------------------------------------------------------
    def _build_publish_tab(self):
        frame = self.publish_tab

        self.publish_post_label_var = tk.StringVar(value="No draft yet — generate one in the 'Generate Blog' tab first.")
        ttk.Label(frame, textvariable=self.publish_post_label_var, font=("", 11, "bold")).pack(anchor="w", padx=10, pady=10)

        target_frame = ttk.LabelFrame(frame, text="Publish target")
        target_frame.pack(fill="x", padx=10, pady=5)

        self.publish_target_var = tk.StringVar(value="local")
        ttk.Radiobutton(target_frame, text="Local file (HTML/Markdown)", variable=self.publish_target_var,
                        value="local", command=self._toggle_wp_fields).pack(anchor="w", padx=10, pady=2)
        ttk.Radiobutton(target_frame, text="WordPress", variable=self.publish_target_var,
                        value="wordpress", command=self._toggle_wp_fields).pack(anchor="w", padx=10, pady=2)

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
        self.wp_frame.pack_forget()  # hidden until "wordpress" is selected

        social_frame = ttk.LabelFrame(frame, text="Auto-post to social media (optional)")
        social_frame.pack(fill="x", padx=10, pady=10)

        self.x_enabled_var = tk.BooleanVar()
        ttk.Checkbutton(social_frame, text="Post to X (Twitter)", variable=self.x_enabled_var).grid(row=0, column=0, sticky="w", padx=10)
        self.x_api_key_var, self.x_api_secret_var = tk.StringVar(), tk.StringVar()
        self.x_access_token_var, self.x_access_secret_var = tk.StringVar(), tk.StringVar()
        ttk.Entry(social_frame, textvariable=self.x_api_key_var, width=16, show="*").grid(row=0, column=1)
        ttk.Entry(social_frame, textvariable=self.x_api_secret_var, width=16, show="*").grid(row=0, column=2)
        ttk.Entry(social_frame, textvariable=self.x_access_token_var, width=16, show="*").grid(row=0, column=3)
        ttk.Entry(social_frame, textvariable=self.x_access_secret_var, width=16, show="*").grid(row=0, column=4)

        self.linkedin_enabled_var = tk.BooleanVar()
        ttk.Checkbutton(social_frame, text="Post to LinkedIn", variable=self.linkedin_enabled_var).grid(row=1, column=0, sticky="w", padx=10, pady=6)
        self.linkedin_token_var = tk.StringVar()
        ttk.Entry(social_frame, textvariable=self.linkedin_token_var, width=34, show="*").grid(row=1, column=1, columnspan=2)

        self.fb_enabled_var = tk.BooleanVar()
        ttk.Checkbutton(social_frame, text="Post to Facebook Page", variable=self.fb_enabled_var).grid(row=2, column=0, sticky="w", padx=10, pady=6)
        self.fb_page_id_var, self.fb_token_var = tk.StringVar(), tk.StringVar()
        ttk.Entry(social_frame, textvariable=self.fb_page_id_var, width=16).grid(row=2, column=1)
        ttk.Entry(social_frame, textvariable=self.fb_token_var, width=16, show="*").grid(row=2, column=2)

        self.publish_btn = ttk.Button(frame, text="🚀 Publish Now", command=self._run_publish_threaded)
        self.publish_btn.pack(anchor="w", padx=10, pady=10)

        self.publish_status_var = tk.StringVar(value="")
        ttk.Label(frame, textvariable=self.publish_status_var, foreground="blue", wraplength=900, justify="left").pack(anchor="w", padx=10)

    def _toggle_wp_fields(self):
        if self.publish_target_var.get() == "wordpress":
            self.wp_frame.pack(fill="x", padx=10, pady=5)
        else:
            self.wp_frame.pack_forget()

    def _run_publish_threaded(self):
        if not self.current_post:
            messagebox.showerror("Content Desk", "Generate a draft first in the 'Generate Blog' tab.")
            return
        self.publish_btn.config(state="disabled")
        self.publish_status_var.set("Publishing…")
        threading.Thread(target=self._run_publish, daemon=True).start()

    def _run_publish(self):
        post = self.current_post
        try:
            if self.publish_target_var.get() == "wordpress":
                url = engine.publish_wordpress(post, self.wp_url_var.get().strip(),
                                                self.wp_user_var.get().strip(), self.wp_pass_var.get().strip())
            else:
                url = engine.publish_local(post)
        except Exception as e:
            self.after(0, lambda: self._publish_failed(str(e)))
            return

        post["status"] = "published"
        post["published_url"] = url
        engine.save_post_update(post)

        social_config = {
            "x": {
                "enabled": self.x_enabled_var.get(),
                "api_key": self.x_api_key_var.get(), "api_secret": self.x_api_secret_var.get(),
                "access_token": self.x_access_token_var.get(), "access_token_secret": self.x_access_secret_var.get(),
            },
            "linkedin": {"enabled": self.linkedin_enabled_var.get(), "access_token": self.linkedin_token_var.get()},
            "facebook": {"enabled": self.fb_enabled_var.get(), "page_id": self.fb_page_id_var.get(),
                         "page_access_token": self.fb_token_var.get()},
        }
        social_results = {}
        if any(c.get("enabled") for c in social_config.values()):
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
