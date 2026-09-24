"""Application factory."""
from __future__ import annotations

import datetime
import logging
import os
import time

from flask import Flask
from markupsafe import Markup, escape

from . import console, db, errors, scanner
from .config import Config
from .ltc.chain import build_provider
from .mailer import Mailer
from .wallet import Wallet

# How long a static file's mtime is trusted before it is looked up again. Long
# enough that a page render costs no stat calls, short enough that an edit
# shows up on the next reload.
ASSET_STAMP_TTL = 2.0


def create_app(start_worker: bool = True) -> Flask:
    config = Config()

    app = Flask(
        __name__,
        template_folder=os.path.join(config.BASE_DIR, "web"),
        static_folder=os.path.join(config.BASE_DIR, "web", "static"),
        static_url_path="/static",
    )
    app.secret_key = config.SECRET_KEY
    app.config.update(
        APP_CONFIG=config,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=config.BASE_URL.startswith("https://"),
        PERMANENT_SESSION_LIFETIME=datetime.timedelta(days=config.SESSION_DAYS),
        # Headroom for chat attachments; uploads.py enforces the real per-file
        # limit and the allowlist.
        MAX_CONTENT_LENGTH=int(config.UPLOAD_MAX_MB * 1024 * 1024) + 1024 * 512,
        # Without this Jinja caches compiled templates for the life of the
        # process, so an edited page keeps serving the old HTML until restart.
        TEMPLATES_AUTO_RELOAD=True,
    )
    # Keep payloads in the order they were built. (Flask 2.3 dropped the
    # JSON_SORT_KEYS setting; this is its replacement.)
    app.json.sort_keys = False
    # Tracebacks belong in the log, not only on a dead terminal.
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    os.makedirs(config.UPLOADS_DIR, exist_ok=True)
    db.init(config.db_path)
    app.config["MAILER"] = Mailer(config)
    app.config["WALLET"] = Wallet(config)
    app.config["CHAIN"] = build_provider(config)

    console.init_colour(config.LOG_COLOUR)
    console.install(app, config.LOG_REQUESTS)

    from .routes import bp
    app.register_blueprint(bp)
    errors.install(app)

    stamps: dict[str, tuple[float, int]] = {}

    def asset(path: str) -> str:
        """A static URL stamped with the file's mtime. Without it a browser
        happily serves yesterday's CSS from cache after a deploy, and the
        change looks like it simply did not land."""
        relative = path.lstrip("/")
        cached = stamps.get(relative)
        now = time.time()
        if cached and now - cached[0] < ASSET_STAMP_TTL:
            return f"/{relative}?v={cached[1]}"
        try:
            stamp = int(os.path.getmtime(
                os.path.join(config.BASE_DIR, "web", relative)))
        except OSError:
            stamp = 0
        stamps[relative] = (now, stamp)
        return f"/{relative}?v={stamp}"

    app.jinja_env.globals["asset"] = asset

    def icon(name: str, cls: str = "") -> Markup:
        """An icon from the sprite in web/partials/icons.html. The name is
        always ours, never user input, but it is escaped all the same."""
        extra = f" {escape(cls)}" if cls else ""
        return Markup(f'<svg class="i{extra}" aria-hidden="true">'
                      f'<use href="#i-{escape(name)}"></use></svg>')

    app.jinja_env.globals["icon"] = icon

    # Built once: it is the same dict on every page for the life of the process.
    client_config = config.client_config()

    @app.context_processor
    def template_globals():
        """Every page needs the config and the client-side subset of it, so
        no route has to remember to pass them."""
        return {"cfg": config, "client_config": client_config}

    @app.after_request
    def security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    console.banner(config, app.config["WALLET"], app.config["CHAIN"])
    if start_worker:
        scanner.start(app)
    return app
