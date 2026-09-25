"""Sign-in, sign-out and the current user's own profile."""
from __future__ import annotations

from flask import Blueprint, jsonify, request, session

from .. import runtime
from ..security import client_ip, csrf_token, limit
from ..services import auth, notify, users
from ..services.auth import current_user, login_required
from .. import uploads
from .helpers import body, text

bp = Blueprint("api_auth", __name__)


@bp.post("/api/auth/request")
@limit("auth_request")
def request_code():
    return jsonify(auth.request_code(text(body(), "email", max_len=200), client_ip()))


@bp.post("/api/auth/verify")
@limit("auth_verify")
def verify():
    data = body()
    return jsonify(auth.verify_code(text(data, "email", max_len=200), text(data, "code", max_len=20)))


@bp.post("/api/auth/logout")
def logout():
    session.clear()
    return jsonify({"ok": True, "csrf": csrf_token()})


@bp.get("/api/me")
def me():
    user = current_user()
    return jsonify({"user": users.public_user(user, private=True) if user else None,
                    "csrf": csrf_token(),
                    "unread": notify.unread_count(user["id"]) if user else 0})


@bp.post("/api/me")
@login_required
def update_me():
    return jsonify({"user": users.update_profile(current_user(), body())})


@bp.get("/api/me/stats")
@login_required
@limit("read")
def my_stats():
    return jsonify(users.stats(current_user()["id"]))


@bp.post("/api/me/avatar")
@login_required
@limit("upload")
def my_avatar():
    file = request.files.get("photo")
    if file is None or not file.filename:
        return jsonify({"error": "Choose an image first.", "code": "invalid"}), 400
    user = current_user()
    stored = uploads.store_avatar(file, user["id"], runtime.config)
    return jsonify(users.set_avatar(user, stored))


@bp.get("/api/notifications")
@login_required
@limit("read")
def notifications():
    user = current_user()
    return jsonify({"items": notify.recent(user["id"]), "unread": notify.unread_count(user["id"])})


@bp.post("/api/notifications/read")
@login_required
def notifications_read():
    ids = body().get("ids")
    notify.mark_read(current_user()["id"], ids if isinstance(ids, list) else None)
    return jsonify({"ok": True, "unread": notify.unread_count(current_user()["id"])})
