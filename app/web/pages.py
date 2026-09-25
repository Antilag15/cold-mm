"""Server-rendered pages. Each is a shell; its data comes from the JSON API."""
from __future__ import annotations

from flask import Blueprint, abort, current_app, redirect, render_template, send_from_directory

from .. import runtime
from ..services.auth import admin_required, current_user, login_required
from ..services.users import public_user
from .helpers import viewable_deal

bp = Blueprint("pages", __name__)


@bp.get("/")
def index():
    if current_user():
        return redirect("/dashboard")
    return render_template("index.html")


@bp.get("/dashboard")
@login_required
def dashboard():
    return render_template("dashboard.html", user=public_user(current_user(), private=True))


@bp.get("/deal/<code>")
@login_required
def deal_page(code):
    deal, _ = viewable_deal(code, current_user())
    return render_template("deal.html", deal_code=deal["code"],
                           user=public_user(current_user(), private=True))


@bp.get("/admin")
@admin_required
def admin_page():
    return render_template("admin.html", user=public_user(current_user(), private=True))


@bp.get("/favicon.ico")
def favicon():
    """Browsers probe this path even when the page names an icon."""
    return send_from_directory(current_app.static_folder, "favicon.svg",
                               mimetype="image/svg+xml", max_age=86400)


@bp.get("/tos")
def tos_page():
    return render_template("tos.html")


@bp.get("/dev/tx/<txid>")
@bp.get("/dev/address/<txid>")
def dev_explorer(txid):
    """Where explorer links point on the mock chains."""
    if not runtime.config.MOCK_CHAINS:
        abort(404)
    return render_template("error.html", code="Mock chain", icon_name="info",
                           message=f"This is a simulated transaction or address on the mock "
                                   f"chain: {txid[:80]}"), 200
