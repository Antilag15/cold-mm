"""One place where every failure becomes a response.

Services raise `AppError` subclasses whose message was written for the person
reading it. Everything else is a bug or an outage: it is logged with a
traceback and a short reference, and the user sees only a generic sentence
plus that reference - never a stack trace, an SQL error, a URL or a key.

JSON errors always have the same shape:

    {"error": "Human readable message.", "code": "machine_code", "ref": "4f3a9c"}

(`ref` only for unexpected errors; `retry_after` on rate limits.)
"""
from __future__ import annotations

import uuid

from flask import current_app, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from . import log

_logger = log.get("errors")


class AppError(Exception):
    status = 400
    code = "bad_request"

    def __init__(self, message: str, status: int | None = None, code: str | None = None,
                 retry_after: int | None = None):
        super().__init__(message)
        self.message = message
        if status is not None:
            self.status = status
        if code is not None:
            self.code = code
        self.retry_after = retry_after


class ValidationError(AppError):
    status, code = 400, "invalid"


class AuthRequired(AppError):
    status, code = 401, "auth_required"


class Forbidden(AppError):
    status, code = 403, "forbidden"


class NotFound(AppError):
    status, code = 404, "not_found"


class Conflict(AppError):
    status, code = 409, "conflict"


class RateLimited(AppError):
    status, code = 429, "rate_limited"


class Unavailable(AppError):
    status, code = 503, "unavailable"


PAGES = {                                    # (icon, message) - icons from the sprite
    401: ("lock", "Sign in to continue."),
    403: ("lock", "You do not have access to that."),
    404: ("compass", "That page or deal does not exist."),
    429: ("clock", "Too many requests. Wait a moment and try again."),
    500: ("alert", "Something went wrong on our side."),
}


def wants_json() -> bool:
    return (request.path.startswith("/api/")
            or request.accept_mimetypes.best == "application/json")


def _page(status: int, message: str = ""):
    icon, default = PAGES.get(status, ("alert", "That request could not be completed."))
    return render_template("error.html", code=status, icon_name=icon,
                           message=message or default), status


def respond(message: str, status: int, code: str, **extra):
    if wants_json():
        response = jsonify({"error": message, "code": code, **extra})
        response.status_code = status
        if extra.get("retry_after"):
            response.headers["Retry-After"] = str(extra["retry_after"])
        return response
    return _page(status, message)


def install(app) -> None:
    from .chains.base import ChainError
    from .domain.amounts import AmountError
    from .domain.states import TransitionError
    from .uploads import UploadError

    @app.errorhandler(AppError)
    def _app_error(exc: AppError):
        extra = {"retry_after": exc.retry_after} if exc.retry_after else {}
        return respond(exc.message, exc.status, exc.code, **extra)

    @app.errorhandler(AmountError)
    def _amount_error(exc):
        return respond(str(exc), 400, "invalid_amount")

    @app.errorhandler(UploadError)
    def _upload_error(exc):
        return respond(str(exc), 400, "invalid_upload")

    @app.errorhandler(ChainError)
    def _chain_error(exc: ChainError):
        _logger.warning("chain error on %s %s: %s", request.method, request.path, exc)
        return respond(exc.public, 502 if exc.retryable else 400, "chain_error")

    @app.errorhandler(TransitionError)
    def _transition(exc):
        # A race between two actions on the same deal; the client refreshes.
        _logger.warning("%s on %s", exc, request.path)
        return respond("This deal changed while you were acting on it. "
                       "It has been refreshed - check it and try again.", 409, "stale")

    @app.errorhandler(HTTPException)
    def _http_error(exc: HTTPException):
        status = exc.code or 500
        if status == 413:
            limit = current_app.config["APP_CONFIG"].UPLOAD_MAX_MB
            message = f"That upload is too large. The limit is {limit:g}MB per file."
        elif status == 404:
            message = "Not found."
        elif status == 405:
            message = "That address does not accept this kind of request."
        elif status == 400:
            message = "The request could not be read."
        else:
            message = PAGES.get(status, ("", exc.name))[1]
        return respond(message, status, {404: "not_found", 405: "method_not_allowed",
                                         413: "too_large"}.get(status, "http_error"))

    @app.errorhandler(Exception)
    def _unexpected(exc):
        ref = uuid.uuid4().hex[:8]
        _logger.exception("unhandled error [%s] on %s %s", ref, request.method, request.path,
                          extra={"ref": ref})
        return respond(f"Something went wrong on our side (reference {ref}).", 500,
                       "internal", ref=ref)
