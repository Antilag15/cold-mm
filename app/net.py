"""Outbound HTTP with retries, exponential backoff and endpoint failover.

Every call to a chain API, RPC node or price feed goes through here, so each
one gets the same behaviour: a timeout, retries on the failures that are
worth retrying (connection errors, timeouts, 429, 5xx) with exponential
backoff plus jitter, `Retry-After` honoured up to a cap, and one exception
type (`NetError`) for callers to catch. Error messages never include query
strings, which is where API keys travel.
"""
from __future__ import annotations

import itertools
import random
import threading
import time
from urllib.parse import urlsplit

import requests

from . import log

USER_AGENT = "automm/2.0"
RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 524}


class Usage:
    """Outbound requests per client ("rpc.polygon", "ltc.esplora", "prices"),
    counted in one-minute buckets. The worker reports it in its heartbeat so
    the admin dashboard shows what watching payments really costs against an
    API plan's quota. Every attempt counts, retries included - providers
    bill those too."""

    WINDOW_MINUTES = 60

    def __init__(self):
        self._lock = threading.Lock()
        self._minutes: dict[str, dict[int, int]] = {}
        self._totals: dict[str, int] = {}
        self._since = time.time()

    def add(self, name: str) -> None:
        minute = int(time.time() // 60)
        with self._lock:
            buckets = self._minutes.setdefault(name, {})
            buckets[minute] = buckets.get(minute, 0) + 1
            self._totals[name] = self._totals.get(name, 0) + 1
            if len(buckets) > self.WINDOW_MINUTES + 5:
                for old in [m for m in buckets if m <= minute - self.WINDOW_MINUTES]:
                    del buckets[old]

    def snapshot(self) -> dict:
        """{name: {"hour": requests in the last 60 minutes, "total": since start}}"""
        floor = int(time.time() // 60) - self.WINDOW_MINUTES
        with self._lock:
            return {"since": self._since,
                    "clients": {name: {"hour": sum(n for m, n in buckets.items() if m > floor),
                                       "total": self._totals.get(name, 0)}
                                for name, buckets in sorted(self._minutes.items())}}


usage = Usage()


class NetError(Exception):
    """A network call failed after its retries. `status` is the last HTTP
    status seen, if any."""

    def __init__(self, message: str, status: int | None = None, retryable: bool = True):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class RpcError(NetError):
    """The node answered, with a JSON-RPC error object."""

    def __init__(self, message: str, code: int | None = None, data=None):
        super().__init__(message, retryable=False)
        self.code = code
        self.data = data


def safe_url(url: str) -> str:
    """scheme://host/path - never the query string or credentials."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    return f"{parts.scheme}://{host}{parts.path}"


class HttpClient:
    def __init__(self, name: str, timeout: float | tuple[float, float] = 15, retries: int = 3,
                 backoff: float = 0.6, max_backoff: float = 8.0,
                 headers: dict | None = None):
        self.name = name
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self.max_backoff = max_backoff
        self._local = threading.local()
        self._headers = {"User-Agent": USER_AGENT, **(headers or {})}
        self.log = log.get(f"net.{name}")

    @property
    def session(self) -> requests.Session:
        # One keep-alive session per thread: requests.Session is not
        # guaranteed thread-safe, and the worker checks deals in parallel.
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers.update(self._headers)
            self._local.session = session
        return session

    def _sleep_for(self, attempt: int, response=None) -> float:
        if response is not None:
            retry_after = response.headers.get("Retry-After")
            if retry_after and retry_after.isdigit():
                return min(float(retry_after), self.max_backoff)
        delay = min(self.backoff * (2 ** attempt), self.max_backoff)
        return delay * (0.5 + random.random() / 2)

    def request(self, method: str, url: str, *, retries: int | None = None,
                ok_statuses=(), **kwargs) -> requests.Response:
        """Returns the response for any status < 400 (or listed in
        `ok_statuses`); raises NetError otherwise."""
        kwargs.setdefault("timeout", self.timeout)
        attempts = (self.retries if retries is None else retries) + 1
        last: NetError | None = None
        for attempt in range(attempts):
            response = None
            usage.add(self.name)
            try:
                response = self.session.request(method, url, **kwargs)
            except requests.Timeout:
                last = NetError(f"{self.name}: {safe_url(url)} timed out")
            except requests.RequestException as exc:
                last = NetError(f"{self.name}: {safe_url(url)} unreachable "
                                f"({type(exc).__name__})")
            else:
                if response.status_code < 400 or response.status_code in ok_statuses:
                    return response
                retryable = response.status_code in RETRY_STATUSES
                last = NetError(f"{self.name}: HTTP {response.status_code} from "
                                f"{safe_url(url)}", status=response.status_code,
                                retryable=retryable)
                last.body = (response.text or "")[:400]
                if not retryable:
                    raise last
            if attempt + 1 < attempts:
                delay = self._sleep_for(attempt, response)
                self.log.debug("retrying %s in %.1fs: %s", safe_url(url), delay, last)
                time.sleep(delay)
        raise last or NetError(f"{self.name}: request failed")

    def get_json(self, url: str, **kwargs):
        response = self.request("GET", url, **kwargs)
        try:
            return response.json()
        except ValueError:
            raise NetError(f"{self.name}: {safe_url(url)} did not return JSON") from None


class JsonRpcClient:
    """JSON-RPC 2.0 over several interchangeable endpoints. A call tries the
    preferred endpoint, retries it, then fails over to the next; the endpoint
    that last answered becomes the preferred one."""

    def __init__(self, name: str, urls, timeout: float = 15, retries: int = 2):
        self.name = name
        self.urls = [u for u in urls if u]
        if not self.urls:
            raise NetError(f"{name}: no RPC URLs configured", retryable=False)
        self.http = HttpClient(f"rpc.{name}", timeout=timeout, retries=retries)
        self._ids = itertools.count(1)
        self._preferred = 0
        self._lock = threading.Lock()

    def _order(self) -> list[str]:
        with self._lock:
            first = self._preferred
        return self.urls[first:] + self.urls[:first]

    def call(self, method: str, params=None):
        payload = {"jsonrpc": "2.0", "id": next(self._ids), "method": method,
                   "params": params if params is not None else []}
        errors = []
        for url in self._order():
            try:
                response = self.http.request("POST", url, json=payload)
                data = response.json()
            except NetError as exc:
                errors.append(str(exc))
                continue
            except ValueError:
                errors.append(f"{safe_url(url)} returned invalid JSON")
                continue
            if not isinstance(data, dict):
                errors.append(f"{safe_url(url)} returned an unexpected payload")
                continue
            if data.get("error"):
                err = data["error"] if isinstance(data["error"], dict) else {"message": str(data["error"])}
                message = str(err.get("message") or err)
                # Rate limits and overloaded nodes come back as JSON-RPC
                # errors too; those are worth another endpoint.
                if re_limited(message, err.get("code")):
                    errors.append(f"{safe_url(url)}: {message[:120]}")
                    continue
                raise RpcError(f"{self.name}: {method}: {message[:300]}",
                               code=err.get("code"), data=err.get("data"))
            with self._lock:
                self._preferred = self.urls.index(url)
            return data.get("result")
        raise NetError(f"{self.name}: {method} failed on every endpoint: " + "; ".join(errors)[:600])


def re_limited(message: str, code) -> bool:
    text = (message or "").lower()
    return (code in (-32005, -32429, 429, -32603) and ("limit" in text or "exceed" in text
                                                      or "busy" in text or "timeout" in text)) \
        or "rate limit" in text or "too many requests" in text or "capacity" in text
