"""Email based sign-in: one-time codes, sessions, user records."""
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

from flask import current_app, g, jsonify, redirect, request, session

from . import console, db
from .mailer import login_code_email

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+\.[^@\s]{2,}$")
MAX_EMAIL_LENGTH = 190
CODE_TTL_ATTEMPTS = 5
# A short pause between codes for one address; the sign-in page counts it down.
RESEND_SECONDS = 10
# The cap is what bounds abuse. With five guesses per code it allows at most
# 30 guesses an hour at a 1-in-a-million code, and it stops anyone using the
# form to flood somebody's inbox.
MAX_CODES_PER_HOUR = 6


class AuthError(Exception):
    def __init__(self, message: str, status: int = 400,
                 retry_after: int | None = None):
        super().__init__(message)
        self.message = message
        self.status = status
        # Seconds until trying again makes sense; sent to the browser so a
        # countdown can show the real number instead of guessing.
        self.retry_after = retry_after


def _clean_email(email) -> str:
    return str(email or "").strip().lower()


def valid_email(email: str) -> bool:
    email = str(email or "").strip()
    return len(email) <= MAX_EMAIL_LENGTH and bool(EMAIL_RE.match(email))


def _hash_code(code: str) -> str:
    secret = current_app.config["APP_CONFIG"].SECRET_KEY
    return hmac.new(secret.encode(), code.encode(), hashlib.sha256).hexdigest()


def _make_username(email: str) -> str:
    base = re.sub(r"[^a-z0-9_.]", "", email.split("@")[0].lower())[:16] or "user"
    candidate = base
    while db.query("SELECT id FROM users WHERE lower(username) = ?",
                   (candidate,), one=True):
        candidate = f"{base}{secrets.randbelow(9000) + 1000}"
    return candidate


def request_code(email: str, ip: str = "") -> dict:
    cfg = current_app.config["APP_CONFIG"]
    email = _clean_email(email)
    if not valid_email(email):
        raise AuthError("Enter a valid email address.")

    now = time.time()
    recent = db.query(
        "SELECT COUNT(*) AS n, MAX(created_at) AS last FROM login_codes "
        "WHERE email = ? AND created_at > ?", (email, now - 3600), one=True)
    if recent["n"] >= MAX_CODES_PER_HOUR:
        raise AuthError("Too many codes requested. Try again later.", 429)
    if recent["last"] and now - recent["last"] < RESEND_SECONDS:
        wait = max(1, math.ceil(RESEND_SECONDS - (now - recent["last"])))
        raise AuthError(f"Please wait {wait}s before requesting another code.",
                        429, retry_after=wait)

    code = f"{secrets.randbelow(1000000):06d}"
    ttl = cfg.LOGIN_CODE_TTL_MINUTES
    db.execute(
        "INSERT INTO login_codes(email, code_hash, created_at, expires_at, ip) "
        "VALUES (?,?,?,?,?)",
        (email, _hash_code(code), now, now + ttl * 60, ip))

    subject, text, html = login_code_email(cfg.SITE_NAME, code, ttl)
    delivered = current_app.config["MAILER"].send(email, subject, text, html,
                                                  quiet=True)

    if delivered:
        console.event("user", f"sign-in code emailed to {email}")
    else:
        console.login_code(email, code, ttl)

    result = {"ok": True, "delivered": delivered, "expires_in": ttl * 60,
              "resend_in": RESEND_SECONDS}
    if not delivered and cfg.DEV_SHOW_CODES:
        result["dev_code"] = code
        result["notice"] = "SMTP is not configured - code shown for local testing."
    return result


def verify_code(email: str, code: str) -> dict:
    cfg = current_app.config["APP_CONFIG"]
    email = _clean_email(email)
    code = re.sub(r"\D", "", str(code or ""))
    if not valid_email(email) or len(code) != 6:
        raise AuthError("Invalid email or code.")

    row = db.query(
        "SELECT * FROM login_codes WHERE email = ? AND used = 0 "
        "ORDER BY id DESC LIMIT 1", (email,), one=True)
    if row is None:
        raise AuthError("Request a new code.")
    if row["expires_at"] < time.time():
        raise AuthError("That code expired. Request a new one.")
    if row["attempts"] >= CODE_TTL_ATTEMPTS:
        raise AuthError("Too many wrong attempts. Request a new code.", 429)
    if not hmac.compare_digest(row["code_hash"], _hash_code(code)):
        db.execute("UPDATE login_codes SET attempts = attempts + 1 WHERE id = ?",
                   (row["id"],))
        raise AuthError("That code is not correct.")

    # Burn every outstanding code for this address, not just the one used:
    # an older one still lying around is one more thing that can be guessed.
    db.execute("UPDATE login_codes SET used = 1 WHERE email = ? AND used = 0",
               (email,))

    user = _find_or_create_user(email, cfg.is_admin(email))
    if user["banned"]:
        raise AuthError("This account is suspended.", 403)
    # ADMIN_EMAILS grants moderator rights; it never takes them away, so a
    # moderator promoted another way keeps them.
    db.execute("UPDATE users SET last_login = ?, is_admin = ? WHERE id = ?",
               (time.time(), 1 if (cfg.is_admin(email) or user["is_admin"]) else 0,
                user["id"]))
    user = load_user(user["id"])

    console.event("user", f"{user['username']} signed in", email)
    session.clear()
    session.permanent = True
    session["uid"] = user["id"]
    session["at"] = time.time()
    return {"ok": True, "user": public_user(user)}


def _find_or_create_user(email: str, is_admin: bool):
    """The account for this address, created on first sign-in."""
    user = db.query("SELECT * FROM users WHERE lower(email) = ?", (email,), one=True)
    if user is None:
        now = time.time()
        try:
            db.execute(
                "INSERT INTO users(email, username, is_admin, created_at, last_login) "
                "VALUES (?,?,?,?,?)",
                (email, _make_username(email), 1 if is_admin else 0, now, now))
        except sqlite3.IntegrityError:
            # Two first sign-ins racing: the other request created the row
            # (or took the generated username) a moment earlier. Re-read it.
            pass
        user = db.query("SELECT * FROM users WHERE lower(email) = ?",
                        (email,), one=True)
        if user is None:
            raise AuthError("Could not create your account. Try again.", 409)
    return user


def load_user(user_id: int):
    return db.query("SELECT * FROM users WHERE id = ?", (user_id,), one=True)


def current_user():
    if "user" in g:
        return g.user
    uid = session.get("uid")
    g.user = load_user(uid) if uid else None
    if g.user is not None and g.user["banned"]:
        session.clear()
        g.user = None
    return g.user


def public_user(row, private: bool = False) -> dict | None:
    if row is None:
        return None
    keys = row.keys()
    data = {
        "id": row["id"],
        "username": row["username"],
        "avatar_url": f"/api/users/{row['username']}/avatar",
        "has_avatar": bool(row["avatar"]) if "avatar" in keys else False,
        "is_admin": bool(row["is_admin"]),
        "deals_done": row["deals_done"],
        "volume_usd": round(row["volume_usd"], 2),
        "rating": round(row["rating_sum"] / row["rating_count"], 2) if row["rating_count"] else None,
        "rating_count": row["rating_count"],
        "created_at": row["created_at"],
    }
    if private:
        data.update({
            "email": row["email"],
            "telegram": row["telegram"] or "",
            "discord": row["discord"] or "",
            "instagram": row["instagram"] or "",
        })
    return data


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if current_user() is None:
            if request.path.startswith("/api/"):
                return jsonify({"error": "Sign in to continue."}), 401
            return redirect("/?next=" + quote(request.path))
        return view(*args, **kwargs)
    return wrapper


def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        user = current_user()
        if user is None:
            return jsonify({"error": "Sign in to continue."}), 401
        if not user["is_admin"]:
            return jsonify({"error": "Moderators only."}), 403
        return view(*args, **kwargs)
    return wrapper
