"""
Production entry point for WSGI servers (gunicorn, uWSGI, etc).

Locally / for development, run `python flask_app.py` instead — that uses
Flask's built-in dev server with auto-reload. This file is what deployment
platforms (Render, Railway, PythonAnywhere, etc.) point at.

Example:
    gunicorn wsgi:app
"""

import os

from flask_app import app

if __name__ == "__main__":
    os.makedirs("posts", exist_ok=True)
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
