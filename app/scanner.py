"""Background worker: services open scan windows, expires stale tickets.

Nothing here reads the chain on a timer. A deal is looked at only while it has
an open scan window, and a window only ever opens because somebody pressed
"Check for payments" in the deal room (see escrow.start_scan). With no window
open this loop runs one indexed SELECT every few seconds and goes back to sleep.

Running it here rather than in the browser is what lets a scan carry on after
the tab is closed, show the same countdown to both sides, and survive a restart.
"""
from __future__ import annotations

import threading
import time

from . import console, db, escrow

TICK_SECONDS = 5           # how often open windows are serviced
SWEEP_SECONDS = 60         # how often expired tickets are tidied up

# Deals the sweep must never touch: closed already, holding coins, or an
# unpaid invoice (which expire_stale deliberately keeps open, since nothing
# watches its address on a timer). Derived from the state machine itself so a
# new status cannot be forgotten here.
KEEP_ALIVE_STATUSES = tuple(sorted(set(escrow.CLOSED_STATUSES)
                                   | set(escrow.FUNDED_STATUSES)
                                   | {"awaiting_payment"}))

_started = False
_lock = threading.Lock()
_last_sweep = 0.0


def start(app) -> None:
    global _started
    with _lock:
        if _started:
            return
        _started = True
    thread = threading.Thread(target=_loop, args=(app,), daemon=True,
                              name="scan-worker")
    thread.start()
    # The banner above it already spells out the scan budget.
    console.event("ok", "scan worker running", "idle until a scan is requested")


def _loop(app) -> None:
    while True:
        try:
            with app.app_context():
                _tick(app)
        except Exception:
            # The worker outlives every error it meets: a dead thread would
            # silently strand every open scan window on the site.
            app.logger.exception("scan worker tick failed")
        time.sleep(TICK_SECONDS)


def _complain(app, what: str, exc: Exception) -> None:
    app.logger.warning("%s: %s: %s", what, type(exc).__name__, exc)
    console.event("warn", what, f"{type(exc).__name__}: {exc}"[:90])


def _tick(app) -> None:
    global _last_sweep

    open_windows = db.query(
        "SELECT id, code FROM deals WHERE scan_until IS NOT NULL "
        "AND deleted_at IS NULL")
    for row in open_windows:
        try:
            # Under the deal's lock, and from a fresh read taken inside it, so
            # the worker never acts on a row a button press has just changed.
            with escrow.deal_lock(row["id"]):
                escrow.scan_tick(escrow.load(row["id"]))
        except Exception as exc:
            # One unhappy deal must not stop the others - but a scan that
            # quietly does nothing for two minutes is worth a line in the log.
            _complain(app, f"scan tick failed for {row['code']}", exc)

    # Tickets that never reached an invoice still time out. That has nothing to
    # do with the chain and is cheap, but there is no reason to run it as often
    # as the scan tick.
    if time.time() - _last_sweep < SWEEP_SECONDS:
        return
    _last_sweep = time.time()
    stale = db.query(
        f"SELECT * FROM deals WHERE expires_at IS NOT NULL AND expires_at < ? "
        f"AND status NOT IN ({db.placeholders(KEEP_ALIVE_STATUSES)})",
        (time.time(), *KEEP_ALIVE_STATUSES))
    for row in stale:
        try:
            escrow.expire_stale(dict(row))
        except Exception as exc:
            _complain(app, f"could not expire {row['code']}", exc)
