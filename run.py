"""Run the web app:  python run.py

Development (APP_ENV=development, the default) uses Werkzeug's threaded server
and runs the watcher inside the same process. Production (APP_ENV=production)
serves through waitress; run the watcher separately with `python -m app.worker`
(docker-compose and deploy/ do both for you).

`waitress-serve --call run:create_app` also works; this file just picks
sensible defaults and shuts the in-process worker down cleanly on exit.
"""
from __future__ import annotations

import atexit
import signal

from app import create_app, log, worker

app = create_app()


def main() -> None:
    config = app.config["APP_CONFIG"]
    atexit.register(worker.stop_in_process)
    url = f"http://{config.HOST}:{config.PORT}"
    if config.IS_PRODUCTION:
        from waitress import serve

        def terminate(signum, _frame):
            # PID 1 in a container ignores SIGTERM without a handler; exiting
            # through SystemExit also runs the atexit worker shutdown.
            log.event("info", f"received signal {signum}, stopping")
            raise SystemExit(0)

        signal.signal(signal.SIGTERM, terminate)
        log.event("ok", "serving with waitress", f"{url} · {config.WEB_THREADS} threads")
        serve(app, host=config.HOST, port=config.PORT, threads=config.WEB_THREADS,
              ident=None, channel_timeout=config.SSE_TIMEOUT_SECONDS + 30)
        return
    from werkzeug.serving import run_simple

    def stop(signum, _frame):
        worker.stop_in_process()
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    log.event("ok", "ready", f"{url} · Ctrl+C to stop")
    try:
        run_simple(config.HOST, config.PORT, app, threaded=True, use_reloader=False,
                   use_debugger=False)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
