"""In-process pub/sub so deal rooms update the instant something happens.

Every escrow event publishes here; SSE connections wait on a queue. Deliberately
tiny: no broker, no external service. It only spans one process, which is why
the browser keeps polling as a fallback (see web/static/js/deal.js).
"""
from __future__ import annotations

import queue
import threading

_lock = threading.Lock()
_subscribers: dict[int, set[queue.Queue]] = {}


def subscribe(deal_id: int) -> queue.Queue:
    channel: queue.Queue = queue.Queue(maxsize=64)
    with _lock:
        _subscribers.setdefault(int(deal_id), set()).add(channel)
    return channel


def unsubscribe(deal_id: int, channel: queue.Queue) -> None:
    with _lock:
        listeners = _subscribers.get(int(deal_id))
        if not listeners:
            return
        listeners.discard(channel)
        if not listeners:
            _subscribers.pop(int(deal_id), None)


def publish(deal_id: int, payload) -> None:
    """Never raises and never blocks - a stuck listener must not stall a deal."""
    with _lock:
        listeners = list(_subscribers.get(int(deal_id), ()))
    for channel in listeners:
        try:
            channel.put_nowait(payload)
        except queue.Full:
            pass
