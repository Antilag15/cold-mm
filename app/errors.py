"""One place where every failure becomes a response.

Routes raise; nothing has to remember to translate. The rules are:

  * a domain error (AuthError, EscrowError, UploadError) carries its own
    message and status - it was written for the person reading it,
  * an HTTP error under /api/ answers in JSON, because that is what the
    browser's fetch() can actually read; elsewhere it renders a page,
  * anything unexpected is logged with its traceback and answered with a
    generic message, so an internal detail never reaches a stranger.
"""
from __future__ import annotations

import uuid

from flask import current_app, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from . import console
from .auth import AuthError
from .escrow import EscrowError
from .uploads import UploadError
from .wallet import WalletError

PAGES = {                                    # (icon, message) - icons from the sprite
    404: ("compass", "That page or deal does not exist."),
    403: ("lock", "You do not have access to that."),
    500: ("alert", "Something went wrong on our side."),
}


def wants_json() -> bool:
    """API clients get JSON; a browser asking for a page gets a page."""
    return (request.path.startswith("/api/")
            or request.accept_mimetypes.best == "application/json")


def _page(code: int, message: str = ""):
    icon, default = PAGES.get(code, ("alert", "That request could not be completed."))
    return render_template("error.html", code=code, icon_name=icon,
                           message=message or default), code


def install(app) -> None:
    @app.errorhandler(AuthError)
    @app.errorhandler(EscrowError)
    def _domain_error(exc):
        if wants_json():
            body = {"error": exc.message}
            retry = getattr(exc, "retry_after", None)
            if retry:
                body["retry_after"] = retry          # drives the page's countdown
            response = jsonify(body)
            response.status_code = exc.status
            if retry:
                response.headers["Retry-After"] = str(retry)
            return response
        # A page route raising one (a mistyped deal link) gets a page, in the
        # error's own words - not a bare JSON body in the browser.
        return _page(exc.status, exc.message)

    @app.errorhandler(UploadError)
    @app.errorhandler(WalletError)
    def _plain_error(exc):
        return jsonify({"error": str(exc)}), 400

    @app.errorhandler(HTTPException)
    def _http_error(exc):
        code = exc.code or 500
        # 413 is the one status the framework raises on our behalf, and its
        # default text ("Request Entity Too Large") explains nothing.
        if code == 413:
            limit = current_app.config["APP_CONFIG"].UPLOAD_MAX_MB
            message = f"That upload is too large. The limit is {limit:g}MB per file."
        elif code == 404:
            message = "Not found."
        elif code == 405:
            message = "That address does not accept this kind of request."
        else:
            message = exc.description or exc.name
        if wants_json():
            return jsonify({"error": message}), code
        # A page says it in its own words; only the upload limit needs the
        # specific number carried across.
        return _page(code, message if code == 413 else "")

    @app.errorhandler(Exception)
    def _unexpected(exc):
        # A reference the operator can grep for in the log, so a user can
        # report "error 4f3a9c" instead of pasting a stack trace.
        ref = uuid.uuid4().hex[:6]
        app.logger.exception("unhandled error [%s] on %s %s",
                             ref, request.method, request.path)
        console.event("error",
                      f"unhandled error on {request.method} {request.path}",
                      f"{type(exc).__name__}: {exc} · ref {ref}")
        message = f"Something went wrong on our side (reference {ref})."
        if wants_json():
            return jsonify({"error": message, "ref": ref}), 500
        return _page(500, message)
