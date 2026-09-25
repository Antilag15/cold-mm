"""Application factory.

    create_app()                    the web app (and, in development, the worker)
    create_app(role="worker")       configuration + services for app/worker.py
"""
from __future__ import annotations

import datetime
import os
import time

from flask import Flask
from markupsafe import Markup, escape

from . import db, errors, log, runtime, security
from .config import Config, ConfigError

ASSET_STAMP_TTL = 2.0


def create_app(start_worker: bool = True, role: str = "web", config: Config | None = None) -> Flask:
    config = config or Config()
    log.setup(config.LOG_FORMAT, config.LOG_LEVEL, config.LOG_COLOUR)
    log.register_secrets(config.secret_values())

    problems, warnings = config.problems()
    if problems:
        for problem in problems:
            log.event("error", "configuration", problem)
        if config.IS_PRODUCTION:
            raise ConfigError("refusing to start: " + "; ".join(problems))

    app = Flask(__name__, template_folder=os.path.join(config.BASE_DIR, "web"),
                static_folder=os.path.join(config.BASE_DIR, "web", "static"),
                static_url_path="/static")
    app.secret_key = config.SECRET_KEY
    app.config.update(
        APP_CONFIG=config,
        SESSION_COOKIE_NAME="__Host-automm" if config.SECURE_COOKIES else "automm",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=config.SECURE_COOKIES,
        PERMANENT_SESSION_LIFETIME=datetime.timedelta(days=config.SESSION_DAYS),
        MAX_CONTENT_LENGTH=int(config.UPLOAD_MAX_MB * config.UPLOAD_MAX_FILES * 1024 * 1024)
        + 512 * 1024,
        TEMPLATES_AUTO_RELOAD=not config.IS_PRODUCTION,
        # Static URLs carry ?v=<mtime>, so a long cache is safe: a changed
        # file gets a new URL.
        SEND_FILE_MAX_AGE_DEFAULT=31536000 if config.IS_PRODUCTION else 0,
        DEBUG=False,
        PROPAGATE_EXCEPTIONS=False,
    )
    app.json.sort_keys = False

    os.makedirs(config.UPLOADS_DIR, exist_ok=True)
    db.init(config.db_path)

    from .chains.registry import Chains
    from .services.mailer import Mailer
    chains = Chains(config)
    runtime.init(config, chains, Mailer(config))

    _template_helpers(app, config)
    errors.install(app)
    from . import web
    web.register(app, config)

    _banner(config, chains, warnings, role)
    if start_worker:
        chains.warm()
    if start_worker and role == "web" and config.RUN_WORKER_IN_PROCESS:
        from . import worker
        worker.start_in_process(config.WORKER_THREADS)
    return app


def _template_helpers(app: Flask, config: Config) -> None:
    stamps: dict[str, tuple[float, int]] = {}

    def asset(path: str) -> str:
        """A static URL stamped with the file's mtime."""
        relative = path.lstrip("/")
        cached = stamps.get(relative)
        now = time.time()
        if cached and now - cached[0] < ASSET_STAMP_TTL:
            return f"/{relative}?v={cached[1]}"
        try:
            stamp = int(os.path.getmtime(os.path.join(config.BASE_DIR, "web", relative)))
        except OSError:
            stamp = 0
        stamps[relative] = (now, stamp)
        return f"/{relative}?v={stamp}"

    def icon(name: str, cls: str = "") -> Markup:
        extra = f" {escape(cls)}" if cls else ""
        return Markup(f'<svg class="i{extra}" aria-hidden="true">'
                      f'<use href="#i-{escape(name)}"></use></svg>')

    app.jinja_env.globals.update(asset=asset, icon=icon)
    public = config.public()

    @app.context_processor
    def template_globals():
        from .services.health import blocked_reason
        client = config.client_config()
        # A coin the worker found unsafe (wrong decimals/chain) is not offered.
        client["assets"] = [a for a in client["assets"] if not blocked_reason(a["id"])]
        # `cfg` is a public view: no secret is reachable from a template (S6).
        return {"cfg": public, "client_config": client,
                "csrf_token": security.csrf_token(), "csp_nonce": security.nonce()}


def _banner(config: Config, chains, warnings: list[str], role: str) -> None:
    enabled = [a.id for a in config.enabled_assets()]
    if config.LOG_FORMAT != "pretty":
        log.get("startup").info("starting", extra={
            "role": role, "network": config.NETWORK, "mock": config.MOCK_CHAINS,
            "assets": ",".join(enabled), "warnings": len(warnings)})
        for warning in warnings:
            log.get("startup").warning(warning)
        return
    C, paint = log.C, log.paint
    rule = "  " + paint("─" * 68, C.RULE)
    title = paint("❄  ", C.ICE, C.BOLD) + paint(config.SITE_NAME, C.TEXT, C.BOLD)
    log.plain("")
    log.plain(f"  {title}   {paint(config.SITE_TAGLINE, C.MUTE)}   {paint(role, C.MUTE)}")
    log.plain(rule)

    def row(label, value, tone=C.TEXT):
        log.plain(f"  {paint(label.ljust(11), C.MUTE)}{paint(value, tone)}")

    row("chains", ("mock chains · nothing real moves" if config.MOCK_CHAINS
                   else f"{config.NETWORK} · live"), C.AMBER if config.MOCK_CHAINS else C.GREEN)
    row("assets", ", ".join(enabled) or "none enabled", C.TEXT if enabled else C.RED)
    for family in ("litecoin", "evm", "solana"):
        state = "set" if config.has_wallet(family) and not config.MOCK_CHAINS else \
            ("dev seed" if config.MOCK_CHAINS else "not set")
        row(f"  {family}", f"wallet {state}", C.DIM)
    row("mail", f"SMTP · {config.SMTP_HOST}" if config.MAIL_CONFIGURED else "console only", C.DIM)
    row("staff", ", ".join(config.ADMIN_EMAILS) or "none set", C.DIM)
    row("worker", "in this process" if config.RUN_WORKER_IN_PROCESS and role == "web"
        else ("this process" if role == "worker" else "separate process (python -m app.worker)"),
        C.DIM)
    row("site", config.BASE_URL, C.ICE)
    log.plain("")
    if warnings:
        log.plain("  " + paint(f"─ {len(warnings)} to check before going live ", C.MUTE)
                  + paint("─" * 30, C.RULE))
        for warning in warnings:
            log.plain(f"  {paint('▲', C.AMBER)}  {paint(warning, C.DIM)}")
    else:
        log.plain(f"  {paint('✓', C.GREEN)}  {paint('nothing to check', C.DIM)}")
    log.plain(rule)
