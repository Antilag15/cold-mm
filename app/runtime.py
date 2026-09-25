"""The process-wide objects services need: configuration, chain adapters,
mailer. Set once by create_app() (web) or the worker; read everywhere else.

Kept outside Flask's `current_app` so worker threads and command-line tools
use exactly the same service code without an application context.
"""
from __future__ import annotations

config = None
chains = None
mailer = None


def init(app_config, app_chains, app_mailer) -> None:
    global config, chains, mailer
    config, chains, mailer = app_config, app_chains, app_mailer
