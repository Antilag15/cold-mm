"""Email sign-in: one-time codes, sessions, the current user.

A code is 6 random digits, stored only as an HMAC under SECRET_KEY, valid for
LOGIN_CODE_TTL_MINUTES, good for 5 guesses, and every outstanding code for the
address is burnt on success. Requests are limited per address here and per IP
at the route (app/security.py).

Without SMTP the code is printed to the server console. It is shown on the
sign-in page only with the mock chains in development (DEV_SHOW_CODES) -
never where real coins move (audit S1).
"""
from __future__ import annotations

import hashlib
import hmac
import math
import re
import secrets
import sqlite3
import time
from functools import wraps
from urllib.parse import quote

from flask import g, jsonify, redirect, request, session

from .. import db, log, runtime
from ..errors import AppError, Forbidden, RateLimited, Unavailable, ValidationError

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)*\.[^@\s.]{2,}$")
MAX_EMAIL_LENGTH = 190
MAX_ATTEMPTS = 5
RESEND_SECONDS = 10
MAX_CODES_PER_HOUR = 6
LAST_SEEN_EVERY = 300


def _clean_email(email) -> str:
    return str(email or "").strip().lower()


def valid_email(email: str) -> bool:
    email = str(email or "").strip()
    return len(email) <= MAX_EMAIL_LENGTH and bool(EMAIL_RE.match(email))


def _hash_code(email: str, code: str) -> str:
    key = runtime.config.SECRET_KEY.encode()
    return hmac.new(key, f"{email}:{code}".encode(), hashlib.sha256).hexdigest()


def _make_username(email: str) -> str:
    base = re.sub(r"[^a-z0-9_.]", "", email.split("@")[0].lower())[:16] or "user"
    if len(base) < 3:
        base = f"{base}user"
    candidate = base
    while db.query("SELECT id FROM users WHERE lower(username) = ?", (candidate,), one=True):
        candidate = f"{base}{secrets.randbelow(9000) + 1000}"
    return candidate


def request_code(email: str, ip: str = "") -> dict:
    cfg = runtime.config
    email = _clean_email(email)
    if not valid_email(email):
        raise ValidationError("Enter a valid email address.")

    now = time.time()
    recent = db.query("SELECT COUNT(*) AS n, MAX(created_at) AS last FROM login_codes "
                      "WHERE email = ? AND created_at > ?", (email, now - 3600), one=True)
    if recent["n"] >= MAX_CODES_PER_HOUR:
        raise RateLimited("Too many codes requested for this address. Try again later.",
                          retry_after=900)
    if recent["last"] and now - recent["last"] < RESEND_SECONDS:
        wait = max(1, math.ceil(RESEND_SECONDS - (now - recent["last"])))
        raise RateLimited(f"Please wait {wait}s before requesting another code.", retry_after=wait)

    code = f"{secrets.randbelow(1000000):06d}"
    ttl = cfg.LOGIN_CODE_TTL_MINUTES
    db.execute("INSERT INTO login_codes(email, code_hash, created_at, expires_at, ip) "
               "VALUES (?,?,?,?,?)", (email, _hash_code(email, code), now, now + ttl * 60, ip))

    result = {"ok": True, "expires_in": ttl * 60, "resend_in": RESEND_SECONDS}
    if runtime.mailer.enabled:
        from .mailer import login_code_email
        subject, text, html = login_code_email(cfg.SITE_NAME, code, ttl)
        if not runtime.mailer.send_now(email, subject, text, html):
            raise Unavailable("We could not send the email just now. Check the address and "
                              "try again in a minute.")
        log.event("user", "sign-in code emailed", _mask(email))
        result["delivered"] = True
        return result

    result["delivered"] = False
    if not cfg.IS_PRODUCTION:
        _print_code(email, code, ttl)
    if cfg.DEV_SHOW_CODES:
        result["dev_code"] = code
        result["notice"] = "Mock mode without SMTP - the code is shown for local testing."
    return result


def _print_code(email: str, code: str, minutes: int) -> None:
    """Development without SMTP: make the code impossible to miss."""
    spaced = f"{code[:3]} {code[3:]}"
    log.plain("")
    log.plain("  ┌ sign-in code ─────────────────────────────────────")
    log.plain(f"  │  {email}")
    log.plain(f"  │  {spaced}      expires in {minutes} min")
    log.plain("  └──────────────────────────────────────────────────")
    log.plain("")


def verify_code(email: str, code: str) -> dict:
    cfg = runtime.config
    email = _clean_email(email)
    code = re.sub(r"\D", "", str(code or ""))
    if not valid_email(email) or len(code) != 6:
        raise ValidationError("Enter the 6-digit code from the email.")
    row = db.query("SELECT * FROM login_codes WHERE email = ? AND used = 0 "
                   "ORDER BY id DESC LIMIT 1", (email,), one=True)
    if row is None:
        raise ValidationError("Request a new code.")
    if row["expires_at"] < time.time():
        raise ValidationError("That code expired. Request a new one.")
    if row["attempts"] >= MAX_ATTEMPTS:
        raise RateLimited("Too many wrong attempts. Request a new code.")
    if not hmac.compare_digest(row["code_hash"], _hash_code(email, code)):
        db.execute("UPDATE login_codes SET attempts = attempts + 1 WHERE id = ?", (row["id"],))
        raise ValidationError("That code is not correct.")
    # Burn every outstanding code for this address, not just the one used.
    db.execute("UPDATE login_codes SET used = 1 WHERE email = ? AND used = 0", (email,))

    user = _find_or_create_user(email, cfg.is_admin(email))
    if user["banned"]:
        raise Forbidden("This account is suspended.")
    # ADMIN_EMAILS grants moderator rights; it never removes them.
    db.execute("UPDATE users SET last_login = ?, last_seen_at = ?, is_admin = ? WHERE id = ?",
               (time.time(), time.time(), 1 if (cfg.is_admin(email) or user["is_admin"]) else 0,
                user["id"]))
    user = load_user(user["id"])
    log.event("user", f"{user['username']} signed in", _mask(email))
    session.clear()                   # no fixation: a fresh session on sign-in
    session.permanent = True
    session["uid"] = user["id"]
    session["at"] = time.time()
    session["csrf"] = secrets.token_urlsafe(32)
    from .users import public_user
    return {"ok": True, "user": public_user(user), "csrf": session["csrf"]}


def _mask(email: str) -> str:
    name, _, domain = email.partition("@")
    return (name[:2] + "***@" + domain) if domain else "***"


def _find_or_create_user(email: str, is_admin: bool):
    user = db.query("SELECT * FROM users WHERE lower(email) = ?", (email,), one=True)
    if user is None:
        now = time.time()
        try:
            db.execute("INSERT INTO users(email, username, is_admin, created_at, last_login) "
                       "VALUES (?,?,?,?,?)",
                       (email, _make_username(email), 1 if is_admin else 0, now, now))
        except sqlite3.IntegrityError:
            pass                      # a racing first sign-in created it
        user = db.query("SELECT * FROM users WHERE lower(email) = ?", (email,), one=True)
        if user is None:
            raise AppError("Could not create your account. Try again.", 409)
    return user


def load_user(user_id: int):
    return db.query("SELECT * FROM users WHERE id = ?", (user_id,), one=True)


def current_user():
    if "user" in g:
        return g.user
    uid = session.get("uid")
    user = load_user(uid) if uid else None
    if user is not None and user["banned"]:
        session.clear()
        user = None
    if user is not None and time.time() - (user["last_seen_at"] or 0) > LAST_SEEN_EVERY:
        db.execute("UPDATE users SET last_seen_at = ? WHERE id = ?", (time.time(), user["id"]))
    g.user = user
    return user


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if current_user() is None:
            if request.path.startswith("/api/"):
                return jsonify({"error": "Sign in to continue.", "code": "auth_required"}), 401
            return redirect("/?next=" + quote(request.path))
        return view(*args, **kwargs)
    return wrapper


def admin_required(view):
    """Server-side role check - hiding a link is not access control."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        user = current_user()
        if user is None:
            if request.path.startswith("/api/"):
                return jsonify({"error": "Sign in to continue.", "code": "auth_required"}), 401
            return redirect("/?next=" + quote(request.path))
        if not user["is_admin"]:
            if request.path.startswith("/api/"):
                return jsonify({"error": "Moderators only.", "code": "forbidden"}), 403
            return redirect("/dashboard")
        return view(*args, **kwargs)
    return wrapper
