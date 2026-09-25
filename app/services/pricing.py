"""USD prices for every asset, with a short cache and fallbacks.

One CoinGecko request refreshes every symbol at once; a symbol it misses falls
back to Coinbase, then Kraken. After a round where every feed fails, feeds are
left alone for RETRY_AFTER_FAILURE seconds so an outage does not make every
page load sit through the timeouts.

Two different questions are answered here:
  * quote()          "what is it worth now" - display, USD equivalents. May be stale.
  * invoice_price()  "what may we charge at" - refuses a quote older than
                     PRICE_MAX_AGE_SECONDS. Stablecoins are invoiced at their
                     peg, so a $100 deal asks for exactly 100.00 USDT.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from .. import log, runtime
from ..errors import Unavailable
from ..net import HttpClient, NetError

CACHE_SECONDS = 60
RETRY_AFTER_FAILURE = 30
EXTRA_IDS = {"POL": "polygon-ecosystem-token", "BNB": "binancecoin"}
KRAKEN_PAIRS = {"LTC": "LTCUSD", "ETH": "ETHUSD", "SOL": "SOLUSD", "USDT": "USDTUSD",
                "USDC": "USDCUSD", "POL": "POLUSD"}

_http = HttpClient("prices", timeout=8, retries=1)
_lock = threading.Lock()
_fetch_lock = threading.Lock()
_cache: dict[str, tuple[Decimal, str, float]] = {}
_last_failure = 0.0
_logger = log.get("pricing")


@dataclass(frozen=True)
class Quote:
    symbol: str
    price: Decimal | None
    source: str
    at: float
    stale: bool

    def public(self) -> dict:
        return {"symbol": self.symbol, "usd": str(self.price) if self.price else None,
                "source": self.source, "stale": self.stale, "at": self.at}


def _ids() -> dict[str, str]:
    """symbol -> coingecko id for every configured asset plus gas coins."""
    ids = dict(EXTRA_IDS)
    for asset in (runtime.config.ASSETS.values() if runtime.config else ()):
        if asset.coingecko:
            ids[asset.symbol] = asset.coingecko
    return ids


def _dec(value) -> Decimal | None:
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return out if out.is_finite() and out > 0 else None


def _store(symbol: str, price: Decimal, source: str) -> None:
    with _lock:
        _cache[symbol] = (price, source, time.time())


def _coingecko(ids: dict[str, str]) -> set[str]:
    got = set()
    try:
        data = _http.get_json("https://api.coingecko.com/api/v3/simple/price",
                              params={"ids": ",".join(sorted(set(ids.values()))),
                                      "vs_currencies": "usd"})
    except NetError as exc:
        _logger.info("coingecko unavailable: %s", exc)
        return got
    for symbol, gid in ids.items():
        price = _dec(((data or {}).get(gid) or {}).get("usd"))
        if price:
            _store(symbol, price, "coingecko")
            got.add(symbol)
    return got


def _single(symbol: str) -> bool:
    try:
        data = _http.get_json(f"https://api.coinbase.com/v2/prices/{symbol}-USD/spot")
        price = _dec(((data or {}).get("data") or {}).get("amount"))
        if price:
            _store(symbol, price, "coinbase")
            return True
    except NetError:
        pass
    pair = KRAKEN_PAIRS.get(symbol)
    if pair:
        try:
            data = _http.get_json("https://api.kraken.com/0/public/Ticker", params={"pair": pair})
            result = (data or {}).get("result") or {}
            first = next(iter(result.values()), {})
            price = _dec((first.get("c") or [None])[0])
            if price:
                _store(symbol, price, "kraken")
                return True
        except (NetError, AttributeError, StopIteration):
            pass
    return False


def _refresh() -> None:
    global _last_failure
    ids = _ids()
    got = _coingecko(ids)
    for symbol in ids:
        if symbol not in got and _single(symbol):
            got.add(symbol)
    if not got:
        _last_failure = time.time()


def _fresh(symbol: str, max_age: float):
    with _lock:
        entry = _cache.get(symbol)
    if entry and time.time() - entry[2] < max_age:
        return entry
    return None


def quote(symbol: str) -> Quote:
    """Never raises. `price` is None only when nothing is known at all."""
    symbol = symbol.upper()
    entry = _fresh(symbol, CACHE_SECONDS)
    if entry is None and time.time() - _last_failure >= RETRY_AFTER_FAILURE:
        with _fetch_lock:
            entry = _fresh(symbol, CACHE_SECONDS)
            if entry is None:
                try:
                    _refresh()
                except Exception:
                    _logger.exception("price refresh failed")
                entry = _fresh(symbol, CACHE_SECONDS)
    if entry:
        return Quote(symbol, entry[0], entry[1], entry[2], False)
    with _lock:
        cached = _cache.get(symbol)
    if cached:
        return Quote(symbol, cached[0], cached[1], cached[2], True)
    fallback = (runtime.config.PRICE_FALLBACKS.get(symbol) if runtime.config else None)
    if fallback:
        return Quote(symbol, fallback, "configured", time.time(), True)
    return Quote(symbol, None, "unavailable", 0.0, True)


def invoice_price(asset) -> tuple[Decimal, str]:
    """(price, source) to invoice `asset` at, or Unavailable."""
    if asset.stable and asset.peg_usd:
        return asset.peg_usd, "peg"
    q = quote(asset.symbol)
    max_age = runtime.config.PRICE_MAX_AGE_SECONDS if runtime.config else 900
    if q.price and q.source != "configured" and time.time() - q.at <= max_age:
        return q.price, q.source
    fallback = runtime.config.PRICE_FALLBACKS.get(asset.symbol) if runtime.config else None
    if fallback:
        return fallback, "configured"
    raise Unavailable(f"Live {asset.symbol} pricing is unavailable right now. "
                      f"Try again in a minute.")


def all_quotes() -> dict[str, dict]:
    symbols = sorted({a.symbol for a in runtime.config.enabled_assets()}) if runtime.config else []
    return {s: quote(s).public() for s in symbols}


def reset_cache() -> None:
    """Tests."""
    global _last_failure
    with _lock:
        _cache.clear()
    _last_failure = 0.0


def seed(symbol: str, price, source: str = "test") -> None:
    """Tests and the mock chains: put a known price in the cache."""
    _store(symbol.upper(), Decimal(str(price)), source)
