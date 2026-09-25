"""The background worker: deposit watcher, payout executor, housekeeping.

    python -m app.worker          run it as its own process (production)
    RUN_WORKER_IN_PROCESS=true    or inside the web process (development)

Three loops, each on its own thread:

  watcher      checks every deal whose `next_check_at` has come, several at a
               time but at most two per network, so one slow RPC cannot hold
               up the others. A failed lookup is recorded on that deal and
               retried with backoff; it never stops the loop.
  payouts      advances queued payout jobs (sign -> store -> broadcast ->
               confirm), one job at a time so a gas wallet's nonces never race.
  housekeeping expires idle tickets and writes the heartbeat /healthz reads.

Only one worker may run the loops at once. Each process takes a lease in the
database and renews it; a second worker started by mistake waits on standby
until the first stops, instead of watching and paying out twice.

SIGTERM/SIGINT stop the loops cleanly: the current check or payout step
finishes, nothing new is started, and the lease is released.
"""
from __future__ import annotations

import json
import os
import signal
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait

from . import db, log, runtime

LEASE_SECONDS = 45
HEALTH_SECONDS = 1800          # re-verify chain ids and token decimals
_wake = threading.Event()
_logger = log.get("worker")
_instance = None
_hb_cache = {"at": 0.0, "value": None}


def wake() -> None:
    """Something is due right now (a button press, a queued payout)."""
    _wake.set()


def heartbeat() -> dict | None:
    """The newest heartbeat any worker process wrote (cached briefly)."""
    if time.time() - _hb_cache["at"] < 2:
        return _hb_cache["value"]
    try:
        row = db.query("SELECT value FROM worker_state WHERE name = 'heartbeat'", one=True)
        value = json.loads(row["value"]) if row else None
    except Exception:
        value = None
    _hb_cache.update(at=time.time(), value=value)
    return value


class Worker:
    def __init__(self, threads: int = 6):
        self.stop_event = threading.Event()
        self.identity = f"{socket.gethostname()}:{os.getpid()}:{id(self):x}"
        self.pool = ThreadPoolExecutor(max_workers=threads, thread_name_prefix="watch")
        self.threads: list[threading.Thread] = []
        self.leader = False
        self.semaphores: dict[str, threading.Semaphore] = {}
        self.stats = {"checks": 0, "check_errors": 0, "payout_steps": 0, "started": time.time()}

    # -- lifecycle ---------------------------------------------------------------
    def start(self, daemon: bool = True) -> None:
        for name, target in (("watcher", self._watch_loop), ("payouts", self._payout_loop),
                             ("housekeeping", self._housekeeping_loop)):
            thread = threading.Thread(target=self._guard(name, target), name=f"worker-{name}",
                                      daemon=daemon)
            thread.start()
            self.threads.append(thread)
        log.event("ok", "worker running", f"{self.identity} · checks, payouts, housekeeping")

    def stop(self, timeout: float = 25) -> None:
        if self.stop_event.is_set():
            return
        log.event("info", "worker stopping", "finishing the current step")
        self.stop_event.set()
        wake()
        deadline = time.time() + timeout
        for thread in self.threads:
            thread.join(max(deadline - time.time(), 0.1))
        self.pool.shutdown(wait=True, cancel_futures=True)
        self._release_lease()
        log.event("ok", "worker stopped")

    def _guard(self, name, target):
        def run():
            while not self.stop_event.is_set():
                try:
                    target()
                    return
                except Exception:
                    # A loop must outlive every error it meets: a dead thread
                    # would silently strand every open invoice on the site.
                    _logger.exception("%s loop crashed; restarting in 5s", name)
                    self.stop_event.wait(5)
        return run

    def _sleep(self, seconds: float) -> None:
        _wake.wait(seconds)
        _wake.clear()

    # -- leadership -----------------------------------------------------------------
    def _renew_lease(self) -> bool:
        now = time.time()
        try:
            with db.transaction():
                row = db.query("SELECT value FROM worker_state WHERE name = 'leader'", one=True)
                current = json.loads(row["value"]) if row else {}
                if current.get("owner") not in (None, self.identity) and current.get("until", 0) > now:
                    self.leader = False
                    return False
                db.execute("INSERT INTO worker_state(name, value, updated_at) VALUES ('leader', ?, ?) "
                           "ON CONFLICT(name) DO UPDATE SET value = excluded.value, "
                           "updated_at = excluded.updated_at",
                           (json.dumps({"owner": self.identity, "until": now + LEASE_SECONDS}), now))
        except Exception:
            _logger.exception("could not renew the worker lease")
            return self.leader
        if not self.leader:
            log.event("ok", "worker is the active watcher", self.identity)
        self.leader = True
        return True

    def _release_lease(self) -> None:
        try:
            with db.transaction():
                row = db.query("SELECT value FROM worker_state WHERE name = 'leader'", one=True)
                if row and json.loads(row["value"]).get("owner") == self.identity:
                    db.execute("DELETE FROM worker_state WHERE name = 'leader'")
        except Exception:
            _logger.exception("could not release the worker lease")

    def _beat(self) -> None:
        from .net import usage
        payload = {"at": time.time(), "owner": self.identity, "leader": self.leader, **self.stats,
                   "calls": usage.snapshot()}
        db.execute("INSERT INTO worker_state(name, value, updated_at) VALUES ('heartbeat', ?, ?) "
                   "ON CONFLICT(name) DO UPDATE SET value = excluded.value, "
                   "updated_at = excluded.updated_at", (json.dumps(payload), time.time()))

    # -- loops ------------------------------------------------------------------------
    def _watch_loop(self) -> None:
        from .services import funding
        while not self.stop_event.is_set():
            if not self.leader:
                self._sleep(3)
                continue
            due = funding.due(limit=40)
            if due:
                futures = [self.pool.submit(self._check, deal_id) for deal_id in due]
                wait(futures)
            self._sleep(1.0 if due else 2.0)

    def _check(self, deal_id: int) -> None:
        from . import models
        from .services import funding
        if self.stop_event.is_set():
            return
        try:
            deal = models.deal_by_id(deal_id)
            asset = runtime.config.asset(deal["asset"])
            network = asset.network.id if asset else "unknown"
            semaphore = self.semaphores.setdefault(network, threading.Semaphore(2))
            with semaphore, log.context(deal=deal["code"]):
                funding.run_check(deal_id)
            self.stats["checks"] += 1
        except Exception:
            self.stats["check_errors"] += 1
            _logger.exception("deposit check crashed for deal %s", deal_id)
            try:
                # Push it back so one broken deal cannot spin the loop.
                db.execute("UPDATE deals SET next_check_at = ?, check_failures = check_failures + 1"
                           " WHERE id = ?", (time.time() + 120, deal_id))
            except Exception:
                pass

    def _payout_loop(self) -> None:
        from .services import payouts
        while not self.stop_event.is_set():
            if not self.leader:
                self._sleep(3)
                continue
            jobs = payouts.due_jobs(limit=10)
            for job_id in jobs:
                if self.stop_event.is_set():
                    break
                try:
                    payouts.advance(job_id)
                    self.stats["payout_steps"] += 1
                except Exception:
                    _logger.exception("payout job %s crashed; it will be retried", job_id)
                    db.execute("UPDATE payout_jobs SET next_attempt_at = ?, attempts = attempts + 1"
                               " WHERE id = ?", (time.time() + 60, job_id))
            self._sleep(1.0 if jobs else 2.0)

    def _housekeeping_loop(self) -> None:
        from .domain import states
        from .services import deals, health
        last_sweep = 0.0
        last_health = 0.0
        while not self.stop_event.is_set():
            self._renew_lease()
            try:
                self._beat()
            except Exception:
                _logger.exception("heartbeat failed")
            if self.leader and time.time() - last_health > HEALTH_SECONDS:
                last_health = time.time()
                # On the pool: RPC timeouts must not delay the heartbeat.
                self.pool.submit(health.run_checks)
            if self.leader and time.time() - last_sweep > 60:
                last_sweep = time.time()
                stale = db.query(
                    f"SELECT id FROM deals WHERE expires_at IS NOT NULL AND expires_at < ? "
                    f"AND status IN ({db.placeholders(states.SETUP)}) LIMIT 200",
                    (time.time(), *states.SETUP))
                for row in stale:
                    try:
                        deals.expire_idle(row["id"])
                    except Exception:
                        _logger.exception("could not expire deal %s", row["id"])
            self.stop_event.wait(10)


def start_in_process(threads: int) -> Worker:
    global _instance
    if _instance is None:
        _instance = Worker(threads)
        _instance.start(daemon=True)
    return _instance


def stop_in_process() -> None:
    global _instance
    if _instance is not None:
        _instance.stop()
        _instance = None


def healthcheck() -> int:
    """`python -m app.worker --healthcheck`: exit 0 when a worker wrote a
    heartbeat in the last 90 seconds. Reads the database read-only and loads
    no keys, so it is cheap enough for a container healthcheck."""
    import os
    import sqlite3
    from .config import data_dir
    path = os.path.join(data_dir(), "automm.sqlite3")
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("SELECT value FROM worker_state WHERE name = 'heartbeat'").fetchone()
        finally:
            conn.close()
        beat = json.loads(row[0]) if row else None
    except (sqlite3.Error, ValueError):
        return 1
    return 0 if beat and time.time() - beat.get("at", 0) < 90 else 1


def main() -> int:
    import sys
    if "--healthcheck" in sys.argv[1:]:
        return healthcheck()
    from . import create_app
    app = create_app(start_worker=False, role="worker")
    config = app.config["APP_CONFIG"]
    worker = Worker(config.WORKER_THREADS)
    done = threading.Event()

    def shutdown(signum, _frame):
        log.event("info", f"received signal {signum}")
        done.set()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    with app.app_context():
        worker.start(daemon=False)
        try:
            while not done.wait(1):
                pass
        finally:
            worker.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
