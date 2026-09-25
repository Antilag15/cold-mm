"""Litecoin chain access: UTXOs, confirmations, broadcast.

Providers (LTC_PROVIDERS, tried in order, each one a fallback for the last):
  esplora      litecoinspace.org (mempool.space's Litecoin fork) - no key,
               mainnet and testnet. The default for new installs.
  blockcypher  mainnet only; BLOCKCYPHER_TOKEN raises its rate limit
  blockchair   mainnet only; BLOCKCHAIR_KEY optional
  mock         a local simulator (MOCK_CHAINS=true)

Every provider returns the same shapes, and every failure is a ChainError.
"""
from __future__ import annotations

import os
import re
import threading
import time

from ... import log
from ...net import HttpClient, NetError
from ..base import ChainError
from ..mockstore import MockStore
from .keys import double_sha256
from .tx import Utxo

# What nodes say when handed a transaction they already have. A broadcast that
# timed out after the node accepted it gets exactly this on the retry.
ALREADY_KNOWN = re.compile(
    r"already (exists|known|in (the )?(mempool|block ?chain))|txn-already|"
    r"transaction already in block chain|missing inputs.*already", re.IGNORECASE)


def txid_of(raw_hex: str) -> str:
    return double_sha256(bytes.fromhex(raw_hex))[::-1].hex()


def address_info(utxos) -> dict:
    """The one shape every provider returns. `balance` counts confirmed and
    unconfirmed outputs alike, each once: a deposit is seen as soon as it hits
    the mempool, and confirmations gate funding, not the balance."""
    unique: dict[str, Utxo] = {}
    for utxo in utxos:
        unique.setdefault(utxo.key, utxo)
    utxos = list(unique.values())
    return {"balance": sum(u.value for u in utxos),
            "unconfirmed": sum(u.value for u in utxos if u.confirmations <= 0),
            "utxos": utxos}


class BaseProvider:
    name = "base"

    def __init__(self):
        # 6 s to connect, 12 s to answer, one retry: a provider that is not
        # answering hands over to the next one in LTC_PROVIDERS quickly.
        self.http = HttpClient(f"ltc.{self.name}", timeout=(6, 12), retries=1)

    def get_address(self, address: str) -> dict:
        raise NotImplementedError

    def broadcast(self, raw_hex: str) -> str:
        raise NotImplementedError

    def tx_confirmations(self, txid: str) -> int | None:
        """Confirmations of a transaction, or None when the provider does
        not know it (not yet propagated, or dropped)."""
        raise NotImplementedError

    def _call(self, method: str, url: str, **kwargs):
        try:
            return self.http.request(method, url, **kwargs)
        except NetError as exc:
            raise ChainError(str(exc)) from exc

    def _json(self, response) -> dict | list:
        try:
            return response.json()
        except ValueError:
            raise ChainError(f"{self.name} returned something other than JSON") from None

    def _push(self, raw_hex: str, method: str, url: str, read_txid, **kwargs) -> str:
        """POST a raw transaction; a node that already has it counts as
        success. Only a real rejection raises."""
        try:
            resp = self.http.request(method, url, ok_statuses=range(400, 500), retries=1, **kwargs)
        except NetError as exc:
            raise ChainError(f"{self.name}: broadcast failed: {exc}") from exc
        if resp.status_code >= 400:
            if ALREADY_KNOWN.search(resp.text or ""):
                return txid_of(raw_hex)
            raise ChainError(f"{self.name}: broadcast rejected: {(resp.text or '')[:300]}",
                             public="The network rejected the payout transaction.",
                             retryable=False)
        try:
            return read_txid(resp) or txid_of(raw_hex)
        except (ValueError, AttributeError, TypeError, KeyError):
            return txid_of(raw_hex)


# ---------------------------------------------------------------------------
class EsploraProvider(BaseProvider):
    name = "esplora"

    def __init__(self, base_url: str):
        super().__init__()
        if not base_url:
            raise ChainError("esplora: no URL configured for this network", retryable=False)
        self.base = base_url.rstrip("/")
        self._tip = (0, 0.0)

    def tip(self) -> int:
        height, at = self._tip
        if height and time.time() - at < 30:
            return height
        resp = self._call("GET", f"{self.base}/blocks/tip/height")
        try:
            height = int(resp.text.strip())
        except ValueError:
            raise ChainError("esplora: bad tip height") from None
        self._tip = (height, time.time())
        return height

    def _confs(self, status: dict, tip: int) -> int:
        if not status or not status.get("confirmed"):
            return 0
        return max(tip - int(status.get("block_height") or tip) + 1, 0)

    def get_address(self, address: str) -> dict:
        entries = self._json(self._call("GET", f"{self.base}/address/{address}/utxo"))
        if not isinstance(entries, list):
            raise ChainError("esplora: unexpected utxo payload")
        tip = self.tip() if any((e.get("status") or {}).get("confirmed") for e in entries) else 0
        try:
            utxos = [Utxo(txid=e["txid"], vout=int(e["vout"]), value=int(e["value"]),
                          address=address, confirmations=self._confs(e.get("status"), tip))
                     for e in entries]
        except (KeyError, TypeError, ValueError) as exc:
            raise ChainError(f"esplora: unexpected utxo entry: {exc}") from exc
        return address_info(utxos)

    def tx_confirmations(self, txid: str) -> int | None:
        try:
            resp = self.http.request("GET", f"{self.base}/tx/{txid}/status",
                                     ok_statuses=(404, 400))
        except NetError as exc:
            raise ChainError(str(exc)) from exc
        if resp.status_code in (400, 404):
            return None
        status = self._json(resp)
        return self._confs(status, self.tip()) if status.get("confirmed") else 0

    def broadcast(self, raw_hex: str) -> str:
        return self._push(raw_hex, "POST", f"{self.base}/tx",
                          lambda r: r.text.strip() if re.fullmatch(r"[0-9a-f]{64}", r.text.strip()) else "",
                          data=raw_hex, headers={"Content-Type": "text/plain"})


# ---------------------------------------------------------------------------
class BlockCypherProvider(BaseProvider):
    name = "blockcypher"

    def __init__(self, token: str = ""):
        super().__init__()
        self.token = token or ""
        self.base = "https://api.blockcypher.com/v1/ltc/main"

    def _params(self, extra: dict | None = None) -> dict:
        params = dict(extra or {})
        if self.token:
            params["token"] = self.token
        return params

    def get_address(self, address: str) -> dict:
        data = self._json(self._call("GET", f"{self.base}/addrs/{address}", params=self._params(
            {"unspentOnly": "true", "includeScript": "true", "limit": 200, "confirmations": 0})))
        utxos = []
        try:
            for ref in (data.get("txrefs") or []) + (data.get("unconfirmed_txrefs") or []):
                # An unconfirmed spend from this address shows up as an input
                # ref with tx_output_n = -1; it is not a coin.
                if ref.get("spent") or int(ref.get("tx_output_n", -1)) < 0:
                    continue
                utxos.append(Utxo(txid=ref["tx_hash"], vout=int(ref["tx_output_n"]),
                                  value=int(ref["value"]), address=address,
                                  confirmations=int(ref.get("confirmations") or 0)))
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ChainError(f"blockcypher sent an unexpected output: {exc}") from exc
        return address_info(utxos)

    def tx_confirmations(self, txid: str) -> int | None:
        try:
            resp = self.http.request("GET", f"{self.base}/txs/{txid}", params=self._params(),
                                     ok_statuses=(404,))
        except NetError as exc:
            raise ChainError(str(exc)) from exc
        if resp.status_code == 404:
            return None
        return int(self._json(resp).get("confirmations") or 0)

    def broadcast(self, raw_hex: str) -> str:
        return self._push(raw_hex, "POST", f"{self.base}/txs/push",
                          lambda r: (r.json().get("tx") or {}).get("hash", ""),
                          params=self._params(), json={"tx": raw_hex})


# ---------------------------------------------------------------------------
class BlockchairProvider(BaseProvider):
    name = "blockchair"

    def __init__(self, key: str = ""):
        super().__init__()
        self.key = key or ""
        self.base = "https://api.blockchair.com/litecoin"
        self._tip = (0, 0.0)

    def _params(self, extra: dict | None = None) -> dict:
        params = dict(extra or {})
        if self.key:
            params["key"] = self.key
        return params

    def tip(self) -> int:
        height, at = self._tip
        if height and time.time() - at < 60:
            return height
        data = self._json(self._call("GET", f"{self.base}/stats", params=self._params()))
        try:
            height = int(data["data"]["blocks"])
        except (KeyError, TypeError, ValueError):
            raise ChainError("blockchair did not report a block height") from None
        self._tip = (height, time.time())
        return height

    def get_address(self, address: str) -> dict:
        data = self._json(self._call("GET", f"{self.base}/dashboards/address/{address}",
                                     params=self._params({"limit": 100})))
        payload = (data.get("data") or {}).get(address)
        if not payload:
            return address_info([])
        entries = payload.get("utxo") or []
        tip = self.tip() if entries else 0
        utxos = []
        try:
            for entry in entries:
                block_id = int(entry.get("block_id") or -1)
                utxos.append(Utxo(txid=entry["transaction_hash"], vout=int(entry["index"]),
                                  value=int(entry["value"]), address=address,
                                  confirmations=0 if block_id <= 0 else max(tip - block_id + 1, 0)))
        except (KeyError, TypeError, ValueError) as exc:
            raise ChainError(f"blockchair sent an unexpected output: {exc}") from exc
        return address_info(utxos)

    def tx_confirmations(self, txid: str) -> int | None:
        data = self._json(self._call("GET", f"{self.base}/dashboards/transaction/{txid}",
                                     params=self._params()))
        payload = (data.get("data") or {}).get(txid)
        if not payload:
            return None
        block_id = int((payload.get("transaction") or {}).get("block_id") or -1)
        return 0 if block_id <= 0 else max(self.tip() - block_id + 1, 0)

    def broadcast(self, raw_hex: str) -> str:
        return self._push(raw_hex, "POST", f"{self.base}/push/transaction",
                          lambda r: (r.json().get("data") or {}).get("transaction_hash", ""),
                          params=self._params(), data={"data": raw_hex})


# ---------------------------------------------------------------------------
class MockProvider(BaseProvider):
    """Local simulator. Deposits are injected by the dev "Simulate payment"
    button; blocks are mined by wall clock. State lives in a small SQLite file
    so the web process and a separate worker process see the same chain."""

    name = "mock"

    def __init__(self, store: MockStore, block_seconds: int = 15, clock=time.time):
        super().__init__()
        self.store = store
        self.block_seconds = max(int(block_seconds), 1)
        self.clock = clock

    def _confs(self, created: float) -> int:
        return int((self.clock() - created) // self.block_seconds)

    def credit(self, address: str, value: int) -> str:
        txid = os.urandom(32).hex()

        def apply(state):
            state.setdefault("utxos", {}).setdefault(address, []).append(
                {"txid": txid, "vout": 0, "value": int(value), "created": self.clock(),
                 "spent": False})
            state.setdefault("txs", {})[txid] = {"time": self.clock()}
        self.store.update("litecoin", apply)
        return txid

    def get_address(self, address: str) -> dict:
        state = self.store.read("litecoin")
        entries = [e for e in state.get("utxos", {}).get(address, []) if not e["spent"]]
        return address_info([Utxo(txid=e["txid"], vout=e["vout"], value=e["value"],
                                  address=address, confirmations=self._confs(e["created"]))
                             for e in entries])

    def tx_confirmations(self, txid: str) -> int | None:
        tx = self.store.read("litecoin").get("txs", {}).get(txid)
        return None if tx is None else self._confs(tx["time"])

    def mine(self, blocks: int = 1) -> None:
        """Tests and dev: age everything on the mock chain by `blocks`."""
        shift = blocks * self.block_seconds

        def apply(state):
            for entries in state.get("utxos", {}).values():
                for entry in entries:
                    entry["created"] -= shift
            for tx in state.get("txs", {}).values():
                tx["time"] -= shift
        self.store.update("litecoin", apply)

    def broadcast(self, raw_hex: str) -> str:
        from .tx import parse_outpoints
        txid = txid_of(raw_hex)
        spends = set(parse_outpoints(raw_hex))

        def apply(state):
            for entries in state.setdefault("utxos", {}).values():
                for entry in entries:
                    if (entry["txid"], entry["vout"]) in spends:
                        entry["spent"] = True
            state.setdefault("txs", {}).setdefault(txid, {"time": self.clock(), "raw": raw_hex})
        self.store.update("litecoin", apply)
        return txid


# ---------------------------------------------------------------------------
class FallbackProvider(BaseProvider):
    """Try each provider in turn. One hosted API is a single point of failure
    for noticing payments and for broadcasting payouts.

    A provider that just failed is moved to the back of the line for a
    cool-down (2 min, doubling while it keeps failing, at most 10 min), so
    while the main one (litecoinspace.org) is down, checks go straight to the
    fallback instead of waiting out a timeout every time; after the
    cool-down it is tried first again."""

    COOLDOWN = 120
    MAX_COOLDOWN = 600

    def __init__(self, providers):
        self.providers = [p for p in providers if p is not None]
        if not self.providers:
            raise ChainError("no Litecoin providers configured", retryable=False)
        self.name = "+".join(p.name for p in self.providers)
        self._down_until: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self._lock = threading.Lock()

    def _order(self) -> list:
        now = time.time()
        with self._lock:
            healthy = [p for p in self.providers if self._down_until.get(p.name, 0) <= now]
        return healthy + [p for p in self.providers if p not in healthy]

    def _mark(self, provider, ok: bool) -> None:
        if len(self.providers) < 2:
            return
        with self._lock:
            was_down = provider.name in self._down_until
            if ok:
                self._down_until.pop(provider.name, None)
                self._failures.pop(provider.name, None)
                pause = 0
            else:
                failures = self._failures[provider.name] = self._failures.get(provider.name, 0) + 1
                pause = min(self.COOLDOWN * 2 ** (failures - 1), self.MAX_COOLDOWN)
                self._down_until[provider.name] = time.time() + pause
        if ok and was_down:
            log.event("ok", f"litecoin: {provider.name} answering again")
        elif not ok:
            log.event("warn", f"litecoin: {provider.name} not answering",
                      f"using the next provider for {pause // 60} min")

    def _each(self, method: str, *args):
        errors = []
        for provider in self._order():
            try:
                result = getattr(provider, method)(*args)
            except ChainError as exc:
                errors.append(f"{provider.name}: {exc}")
                if not exc.retryable and method == "broadcast":
                    raise
                if exc.retryable:
                    self._mark(provider, False)
                continue
            self._mark(provider, True)
            return result
        raise ChainError("; ".join(errors)[:600])

    def get_address(self, address: str) -> dict:
        return self._each("get_address", address)

    def tx_confirmations(self, txid: str) -> int | None:
        return self._each("tx_confirmations", txid)

    def broadcast(self, raw_hex: str) -> str:
        return self._each("broadcast", raw_hex)

    def credit(self, address: str, value: int) -> str:
        return self.providers[0].credit(address, value)


def build(names, network_name: str, esplora_url: str, config, mock_store=None):
    """The provider chain for LTC_PROVIDERS. Hosted APIs that do not serve
    testnet are skipped there."""
    if config.MOCK_CHAINS:
        return MockProvider(mock_store, block_seconds=config.MOCK_BLOCK_SECONDS)
    built = []
    for name in names:
        if name == "esplora":
            built.append(EsploraProvider(esplora_url))
        elif name == "blockcypher" and network_name == "mainnet":
            built.append(BlockCypherProvider(config.secret("BLOCKCYPHER_TOKEN")))
        elif name == "blockchair" and network_name == "mainnet":
            built.append(BlockchairProvider(config.secret("BLOCKCHAIR_KEY")))
        elif name not in ("blockcypher", "blockchair", "esplora"):
            raise ChainError(f"unknown Litecoin provider {name!r}", retryable=False)
    if not built:
        built.append(EsploraProvider(esplora_url))
    return built[0] if len(built) == 1 else FallbackProvider(built)
