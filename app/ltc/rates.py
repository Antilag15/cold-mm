"""USD <-> LTC pricing with a short cache and graceful fallbacks."""
from __future__ import annotations

import threading
import time

import requests

_lock = threading.Lock()
# Held while one thread is out asking the feeds, so a burst of page loads on a
# cold cache makes one round of requests, not one round each.
_fetch_lock = threading.Lock()
_cache = {"price": 0.0, "at": 0.0, "source": ""}
_http = requests.Session()
_http.headers["User-Agent"] = "cold-mm/1.0"

CACHE_SECONDS = 60
FEED_TIMEOUT = 8
# After every feed has failed, wait this long before asking them again. Each
# round can take FEED_TIMEOUT per feed, and without a pause every page load
# during an outage would sit through all of them.
RETRY_AFTER_FAILURE = 30
_last_failure = 0.0

SOURCES = [
    ("coingecko",
     "https://api.coingecko.com/api/v3/simple/price?ids=litecoin&vs_currencies=usd",
     lambda d: float(d["litecoin"]["usd"])),
    ("coinbase",
     "https://api.coinbase.com/v2/prices/LTC-USD/spot",
     lambda d: float(d["data"]["amount"])),
    ("kraken",
     "https://api.kraken.com/0/public/Ticker?pair=LTCUSD",
     lambda d: float(next(iter(d["result"].values()))["c"][0])),
]


def _snapshot(stale: bool) -> dict:
    return {**_cache, "stale": stale}


def _cached(max_age: float) -> dict | None:
    with _lock:
        if _cache["price"] and time.time() - _cache["at"] < max_age:
            return _snapshot(False)
    return None


def _fetch() -> bool:
    """Ask each feed in turn until one answers. True if the cache was refreshed."""
    for name, url, extract in SOURCES:
        try:
            resp = _http.get(url, timeout=FEED_TIMEOUT)
            if resp.status_code >= 400:
                continue
            price = extract(resp.json())
        except (requests.RequestException, ValueError, KeyError,
                IndexError, TypeError, StopIteration):
            continue                      # this feed is out; try the next
        if price > 0:
            with _lock:
                _cache.update({"price": price, "at": time.time(), "source": name})
            return True
    return False


def get_price(fallback: float = 0.0) -> dict:
    """Return {price, source, at, stale}. Never raises.

    `at` is when the price was fetched, so a caller that moves money can
    decide for itself how old is too old."""
    global _last_failure

    fresh = _cached(CACHE_SECONDS)
    if fresh:
        return fresh

    if time.time() - _last_failure >= RETRY_AFTER_FAILURE:
        with _fetch_lock:
            # Somebody may have refreshed it while this thread waited.
            fresh = _cached(CACHE_SECONDS)
            if fresh:
                return fresh
            if _fetch():
                return _snapshot(False)
            _last_failure = time.time()

    with _lock:
        if _cache["price"]:
            return _snapshot(True)
    if fallback:
        return {"price": fallback, "at": time.time(), "source": "configured",
                "stale": True}
    return {"price": 0.0, "at": 0.0, "source": "unavailable", "stale": True}


def usd_to_litoshi(usd: float, price: float) -> int:
    if price <= 0:
        raise ValueError("no LTC price available")
    return int(round((float(usd) / price) * 100_000_000))


def litoshi_to_usd(litoshi: int, price: float) -> float:
    return round((litoshi / 100_000_000) * price, 2)
