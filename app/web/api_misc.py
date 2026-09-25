"""Public odds and ends: prices, platform stats, QR codes, avatars, health."""
from __future__ import annotations

import functools
import io
import os
import time
from html import escape

import qrcode
from flask import Blueprint, Response, jsonify, request, send_file

from .. import db, runtime
from ..security import limit
from ..services import pricing
from .. import uploads
from ..services.auth import login_required
from ..services.users import completed_counts

bp = Blueprint("api_misc", __name__)


@bp.get("/api/assets")
def assets():
    from ..services.health import blocked_reason
    return jsonify({"assets": [a.public() for a in runtime.config.enabled_assets()
                               if not blocked_reason(a.id)],
                    "network": runtime.config.NETWORK})


@bp.get("/api/price")
@limit("read")
def price():
    """All enabled assets' USD quotes. `?symbol=LTC` for one (the old shape)."""
    symbol = (request.args.get("symbol") or "").upper()
    if symbol:
        quote = pricing.quote(symbol)
        return jsonify({"usd": str(quote.price) if quote.price else None, "source": quote.source,
                        "stale": quote.stale})
    quotes = pricing.all_quotes()
    ltc = quotes.get("LTC") or {}
    return jsonify({"prices": quotes, "usd": ltc.get("usd"), "stale": ltc.get("stale", True)})


@bp.get("/api/stats")
@limit("read")
def stats():
    row = db.query("SELECT COUNT(*) AS deals, COALESCE(SUM(amount_usd_cents), 0) AS cents "
                   "FROM deals WHERE status = 'completed' AND deleted_at IS NULL", one=True)
    users = db.scalar("SELECT COUNT(*) FROM users", default=0)
    return jsonify({"deals": row["deals"], "volume_usd": f"{row['cents'] / 100:.2f}",
                    "users": users, "network": runtime.config.NETWORK,
                    "assets": len(runtime.config.enabled_assets())})


@functools.lru_cache(maxsize=512)
def _qr_png(data: str) -> bytes:
    buffer = io.BytesIO()
    qrcode.make(data, border=2).save(buffer, format="PNG")
    return buffer.getvalue()


@bp.get("/api/qr")
@login_required
@limit("qr")
def qr():
    data = request.args.get("data", "")[:400]
    if not data:
        return jsonify({"error": "Nothing to encode.", "code": "invalid"}), 400
    response = send_file(io.BytesIO(_qr_png(data)), mimetype="image/png")
    response.headers["Cache-Control"] = "private, max-age=86400"
    return response


@bp.get("/api/users/<username>/avatar")
@limit("read")
def avatar(username):
    """Public avatar by username; a generated initial tile otherwise."""
    handle = (username or "").strip().lstrip("@").lower()[:40]
    row = db.query("SELECT avatar, username FROM users WHERE lower(username) = ?", (handle,),
                   one=True)
    if row and row["avatar"]:
        path = uploads.avatar_path(row["avatar"], runtime.config)
        if os.path.exists(path):
            response = send_file(path, mimetype="image/jpeg", conditional=True)
            response.headers["Cache-Control"] = "public, max-age=300"
            return response
    name = row["username"] if row else (handle or "?")
    return Response(_initial_tile(name), mimetype="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=600"})


@functools.lru_cache(maxsize=1024)
def _initial_tile(name: str) -> str:
    letter = escape((name or "?")[:1].upper())
    hue = (sum(ord(c) for c in name.lower()) * 37) % 360
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128">'
            f'<rect width="128" height="128" rx="64" fill="hsl({hue} 60% 42%)"/>'
            f'<text x="50%" y="50%" dy=".35em" text-anchor="middle" fill="#fff" '
            f'font-family="Segoe UI,Arial" font-size="58" font-weight="700">'
            f'{letter}</text></svg>')


@bp.get("/api/users/lookup")
@login_required
@limit("read")
def user_lookup():
    from .. import models
    row = models.find_user(request.args.get("q", ""))
    if row is None or row["banned"]:
        return jsonify({"found": False})
    done = completed_counts([row["id"]]).get(row["id"], 0)
    return jsonify({"found": True, "username": row["username"], "deals_done": done,
                    "rating": round(row["rating_sum"] / row["rating_count"], 2)
                    if row["rating_count"] else None})


@bp.get("/healthz")
def healthz():
    """Readiness: the database answers and the watcher has reported in
    recently; 503 when either is wrong, for uptime monitors. `?live=1` checks
    only this web process (the container healthcheck), so a stopped worker
    does not make the web container look broken."""
    from .. import worker
    problems = []
    try:
        db.scalar("SELECT 1")
    except Exception:
        problems.append("database")
    heartbeat = worker.heartbeat()
    stale = heartbeat is None or time.time() - heartbeat.get("at", 0) > 90
    if stale and request.args.get("live") != "1":
        problems.append("worker")
    body = {"ok": not problems, "time": time.time(), "network": runtime.config.NETWORK,
            "mock": runtime.config.MOCK_CHAINS, "problems": problems,
            "worker": {"alive": not stale,
                       "last_seen": heartbeat.get("at") if heartbeat else None}}
    return jsonify(body), (200 if not problems else 503)
