"""HTTP layer: blueprints plus the per-request hooks (request id, CSRF,
security headers, request log)."""
from __future__ import annotations

import time
import uuid

from flask import g, request

from .. import log, security

QUIET_PREFIXES = ("/static/", "/api/qr", "/favicon.ico", "/healthz")
QUIET_SUFFIXES = ("/avatar",)


def register(app, config) -> None:
    from . import api_admin, api_auth, api_deals, api_misc, pages
    for module in (pages, api_auth, api_deals, api_admin, api_misc):
        app.register_blueprint(module.bp)

    @app.before_request
    def _start():
        g.t0 = time.perf_counter()
        g.request_id = request.headers.get("X-Request-Id", "")[:36] or uuid.uuid4().hex[:12]
        log.bind(request_id=g.request_id)
        security.check_csrf()

    @app.after_request
    def _finish(response):
        security.apply_headers(response)
        response.headers["X-Request-Id"] = g.get("request_id", "")
        _log_request(response, config.LOG_REQUESTS)
        return response


def _log_request(response, level: str) -> None:
    try:
        path = request.path
        if level == "off":
            return
        status = response.status_code
        if level != "verbose" and (path.startswith(QUIET_PREFIXES) or path.endswith(QUIET_SUFFIXES)):
            if status < 400:
                return
        if level == "quiet" and status < 400:
            return
        ms = (time.perf_counter() - g.get("t0", time.perf_counter())) * 1000
        shown = path
        if path.endswith("/action"):
            data = request.get_json(silent=True)
            name = data.get("action") if isinstance(data, dict) else None
            shown = f"{path.rsplit('/', 2)[-2]} › {name or 'action'}"
        note = ""
        if status >= 400 and response.is_json:
            data = response.get_json(silent=True)
            if isinstance(data, dict) and data.get("error"):
                note = f"  {str(data['error'])[:70]}"
        colour = (log.C.RED if status >= 500 else log.C.AMBER if status >= 400 else log.C.GREEN)
        line = (f"{log.paint(request.method.ljust(8), log.C.ICE if request.method != 'GET' else log.C.MUTE)}"
                f"{log.paint(shown[:43].ljust(44), log.C.TEXT if status < 400 else log.C.AMBER)}"
                f"{log.paint(str(status), colour, log.C.BOLD)} "
                f"{log.paint(f'{ms:5.0f} ms', log.C.MUTE)}{log.paint(note, log.C.MUTE)}")
        level_no = 30 if status >= 400 else 20
        log.get("http").log(level_no, line, extra={
            "tone": "http", "method": request.method, "path": path, "status": status,
            "ms": round(ms, 1)})
    except Exception:
        pass                          # logging must never break a response
