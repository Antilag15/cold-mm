"""Live updates for open deal rooms.

A deal event is a row in `events`. Deal rooms hold a server-sent-events
connection that waits on a queue here; `publish()` wakes them. Two sources
feed it:

  * the process that wrote the event publishes right after its commit, and
  * a tail thread follows the `events` table and publishes anything written
    by *another* process - the watcher runs separately in production, and its
    "payment detected" must reach a browser connected to the web process.

The payload only says "deal N changed"; the browser then asks for the events
it has not seen, so a duplicate wake-up costs one small request.
"""
from __future__ import annotations

import queue
import threading
import time

from .. import db, log

_lock = threading.Lock()
_subscribers: dict[int, set[queue.Queue]] = {}
_streams_by_user: dict[int, int] = {}
_tail_started = False
_logger = log.get("bus")
TAIL_SECONDS = 1.0


class TooManyStreams(Exception):
    pass


def subscribe(deal_id: int, user_id: int, max_total: int, max_per_user: int) -> queue.Queue:
    """A queue that receives this deal's changes. Bounded: every stream pins a
    server thread, so a user cannot open enough of them to starve the site."""
    with _lock:
        total = sum(len(s) for s in _subscribers.values())
        if total >= max_total or _streams_by_user.get(user_id, 0) >= max_per_user:
            raise TooManyStreams()
        channel: queue.Queue = queue.Queue(maxsize=64)
        _subscribers.setdefault(int(deal_id), set()).add(channel)
        _streams_by_user[user_id] = _streams_by_user.get(user_id, 0) + 1
    _ensure_tail()
    return channel


def unsubscribe(deal_id: int, user_id: int, channel: queue.Queue) -> None:
    with _lock:
        listeners = _subscribers.get(int(deal_id))
        if listeners is not None:
            listeners.discard(channel)
            if not listeners:
                _subscribers.pop(int(deal_id), None)
        count = _streams_by_user.get(user_id, 0) - 1
        if count > 0:
            _streams_by_user[user_id] = count
        else:
            _streams_by_user.pop(user_id, None)


def publish(deal_id: int, payload) -> None:
    """Never raises, never blocks - a stuck listener must not stall a deal."""
    with _lock:
        listeners = list(_subscribers.get(int(deal_id), ()))
    for channel in listeners:
        try:
            channel.put_nowait(payload)
        except queue.Full:
            pass


def stream_count() -> int:
    with _lock:
        return sum(len(s) for s in _subscribers.values())


def _ensure_tail() -> None:
    global _tail_started
    with _lock:
        if _tail_started:
            return
        _tail_started = True
    threading.Thread(target=_tail, name="event-tail", daemon=True).start()


def _tail() -> None:
    last = None
    while True:
        try:
            if last is None:
                last = db.scalar("SELECT MAX(id) FROM events", default=0)
            with _lock:
                watching = set(_subscribers)
            if watching:
                rows = db.query("SELECT id, deal_id, kind FROM events WHERE id > ? "
                                "ORDER BY id LIMIT 500", (last,))
                for row in rows:
                    last = row["id"]
                    if row["deal_id"] in watching:
                        publish(row["deal_id"], {"event_id": row["id"], "kind": row["kind"]})
            else:
                last = db.scalar("SELECT MAX(id) FROM events", default=last)
        except Exception:
            _logger.exception("event tail failed; retrying")
            time.sleep(5)
        time.sleep(TAIL_SECONDS)
