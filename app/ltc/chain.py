"""Blockchain access: UTXOs, confirmations and transaction broadcast.

Three providers:
  blockcypher - default, gives confirmations directly
  blockchair  - fallback / alternative
  mock        - local simulator so the whole escrow flow can be exercised
                end to end without touching real money
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

import requests

from .keys import double_sha256
from .tx import Utxo

TIMEOUT = 20

# What nodes say when they are handed a transaction they already have. A
# broadcast that timed out after the node accepted it gets exactly this on the
# retry, and treating it as a failure would leave a sent payout looking unsent.
ALREADY_KNOWN = re.compile(
    r"already (exists|known|in (the )?(mempool|block ?chain))|txn-already",
    re.IGNORECASE)


class ChainError(Exception):
    """Every failure of a chain provider, so callers need catch only this."""


def address_info(utxos, total_received: int = 0) -> dict:
    """The one shape every provider returns.

    `balance` is what the address can spend right now: confirmed and
    unconfirmed outputs alike, each counted once. That way a deposit is seen
    as soon as it reaches the mempool (the confirmation count gates funding,
    not the balance), and a balance check always agrees with what a sweep of
    the same UTXOs would move.
    """
    unique: dict[str, Utxo] = {}
    for utxo in utxos:
        unique.setdefault(utxo.key, utxo)
    utxos = list(unique.values())
    balance = sum(u.value for u in utxos)
    return {
        "balance": balance,
        "unconfirmed": sum(u.value for u in utxos if u.confirmations <= 0),
        "total_received": max(int(total_received or 0), balance),
        "utxos": utxos,
    }


class BaseProvider:
    name = "base"

    def __init__(self):
        # One session per provider: keeping the TLS connection alive turns a
        # repeated lookup during a scan window from a full handshake into a
        # single round trip.
        self.http = requests.Session()
        self.http.headers["User-Agent"] = "cold-mm/1.0"

    def get_address(self, address: str) -> dict:
        """Return {balance, unconfirmed, total_received, utxos:[Utxo]}"""
        raise NotImplementedError

    def broadcast(self, raw_hex: str) -> str:
        raise NotImplementedError

    def tx_url(self, txid: str) -> str:
        return f"https://blockchair.com/litecoin/transaction/{txid}"

    def address_url(self, address: str) -> str:
        return f"https://blockchair.com/litecoin/address/{address}"

    # -- HTTP plumbing ------------------------------------------------------
    def request(self, method: str, url: str, **kwargs):
        """Every call goes through here, so a socket error, a timeout or a
        page of HTML where JSON was promised all arrive as ChainError."""
        kwargs.setdefault("timeout", TIMEOUT)
        try:
            return self.http.request(method, url, **kwargs)
        except requests.RequestException as exc:
            raise ChainError(f"{self.name} unreachable: {exc}") from exc

    def json(self, response) -> dict:
        try:
            data = response.json()
        except ValueError as exc:
            raise ChainError(
                f"{self.name} returned something other than JSON "
                f"({response.status_code})") from exc
        if not isinstance(data, dict):
            raise ChainError(f"{self.name} returned an unexpected payload")
        return data

    def push(self, raw_hex: str, url: str, read_txid, **kwargs) -> str:
        """POST a raw transaction and return its txid.

        A node that already holds the transaction counts as success, and so
        does a 2xx whose body cannot be read: either way the transaction is
        out, and its id is a hash of the bytes we sent. Only a real rejection
        raises."""
        resp = self.request("POST", url, **kwargs)
        if resp.status_code >= 400:
            if ALREADY_KNOWN.search(resp.text or ""):
                return txid_of(raw_hex)
            raise ChainError(f"broadcast rejected: {resp.text[:300]}")
        try:
            return read_txid(resp.json()) or txid_of(raw_hex)
        except (ValueError, AttributeError, TypeError):
            return txid_of(raw_hex)


def txid_of(raw_hex: str) -> str:
    return double_sha256(bytes.fromhex(raw_hex))[::-1].hex()


# ---------------------------------------------------------------------------
class BlockCypherProvider(BaseProvider):
    name = "blockcypher"

    def __init__(self, token: str = "", network: str = "mainnet"):
        super().__init__()
        self.token = token or ""
        # BlockCypher only serves litecoin mainnet
        self.base = "https://api.blockcypher.com/v1/ltc/main"

    def _params(self, extra: dict | None = None) -> dict:
        params = dict(extra or {})
        if self.token:
            params["token"] = self.token
        return params

    def get_address(self, address: str) -> dict:
        url = f"{self.base}/addrs/{address}"
        params = self._params({"unspentOnly": "true", "includeScript": "true",
                               "limit": 200, "confirmations": 0})
        resp = self.request("GET", url, params=params)
        if resp.status_code == 429:
            # One retry: 429 here is usually the 3/second burst cap, not the
            # hourly quota, and a short pause clears it.
            time.sleep(1.5)
            resp = self.request("GET", url, params=params)
            if resp.status_code == 429:
                raise ChainError(
                    "blockcypher rate limit reached - wait a minute, or add "
                    "BLOCKCYPHER_TOKEN for a higher quota")
        if resp.status_code >= 400:
            raise ChainError(f"blockcypher error {resp.status_code}: {resp.text[:200]}")
        data = self.json(resp)
        utxos = []
        try:
            for ref in ((data.get("txrefs") or [])
                        + (data.get("unconfirmed_txrefs") or [])):
                # Only unspent *outputs* are spendable. An unconfirmed spend
                # from this address shows up here too, as an input ref with
                # tx_output_n of -1, and must not be mistaken for a coin.
                if ref.get("spent") or int(ref.get("tx_output_n", -1)) < 0:
                    continue
                utxos.append(Utxo(
                    txid=ref["tx_hash"],
                    vout=int(ref["tx_output_n"]),
                    value=int(ref["value"]),
                    address=address,
                    confirmations=int(ref.get("confirmations") or 0),
                ))
        except (KeyError, TypeError, ValueError) as exc:
            raise ChainError(f"blockcypher sent an unexpected output: {exc}") from exc
        # Not data["balance"]: BlockCypher's balance is confirmed coins only,
        # so a deposit sitting in the mempool would read as nothing at all.
        return address_info(utxos, data.get("total_received") or 0)

    def broadcast(self, raw_hex: str) -> str:
        return self.push(raw_hex, f"{self.base}/txs/push",
                         lambda body: (body.get("tx") or {}).get("hash", ""),
                         params=self._params(), json={"tx": raw_hex})


# ---------------------------------------------------------------------------
class BlockchairProvider(BaseProvider):
    name = "blockchair"

    def __init__(self, key: str = "", network: str = "mainnet"):
        super().__init__()
        self.key = key or ""
        self.base = "https://api.blockchair.com/litecoin"
        self._height = 0
        self._height_at = 0.0

    def _params(self, extra: dict | None = None) -> dict:
        params = dict(extra or {})
        if self.key:
            params["key"] = self.key
        return params

    def height(self) -> int:
        """Blockchair reports the block a UTXO landed in, not how deep it is,
        so the tip is needed to count confirmations. Cached for a minute -
        litecoin blocks are 2.5 apart."""
        if time.time() - self._height_at < 60 and self._height:
            return self._height
        resp = self.request("GET", f"{self.base}/stats", params=self._params())
        if resp.status_code >= 400:
            raise ChainError(f"blockchair stats error {resp.status_code}")
        try:
            self._height = int(self.json(resp)["data"]["blocks"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ChainError("blockchair did not report a block height") from exc
        self._height_at = time.time()
        return self._height

    def get_address(self, address: str) -> dict:
        url = f"{self.base}/dashboards/address/{address}"
        resp = self.request("GET", url, params=self._params({"limit": 100}))
        if resp.status_code >= 400:
            raise ChainError(f"blockchair error {resp.status_code}: {resp.text[:200]}")
        payload = (self.json(resp).get("data") or {}).get(address)
        if not payload:
            return address_info([])
        entries = payload.get("utxo") or []
        # The tip is only needed to count confirmations, so an empty address
        # costs one request instead of two.
        tip = self.height() if entries else 0
        utxos = []
        try:
            for entry in entries:
                block_id = int(entry.get("block_id") or -1)
                confirmations = 0 if block_id <= 0 else max(tip - block_id + 1, 0)
                utxos.append(Utxo(
                    txid=entry["transaction_hash"],
                    vout=int(entry["index"]),
                    value=int(entry["value"]),
                    address=address,
                    confirmations=confirmations,
                ))
        except (KeyError, TypeError, ValueError) as exc:
            raise ChainError(f"blockchair sent an unexpected output: {exc}") from exc
        info = payload.get("address") or {}
        return address_info(utxos, info.get("received") or 0)

    def broadcast(self, raw_hex: str) -> str:
        return self.push(raw_hex, f"{self.base}/push/transaction",
                         lambda body: (body.get("data") or {}).get("transaction_hash", ""),
                         params=self._params(), data={"data": raw_hex})


# ---------------------------------------------------------------------------
class MockProvider(BaseProvider):
    """Local simulator. Deposits are injected through the dev API and blocks
    are mined by wall clock, so the full escrow lifecycle can be tested."""

    name = "mock"

    def __init__(self, state_path: str = "data/mock_chain.json",
                 block_seconds: int = 15, **_):
        super().__init__()
        self.BLOCK_SECONDS = max(int(block_seconds), 1)
        self.path = state_path
        self.lock = threading.Lock()
        self.state = {"utxos": {}, "txs": {}}
        self._load()

    def _load(self):
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                state = json.load(handle)
            self.state = {"utxos": state.get("utxos") or {},
                          "txs": state.get("txs") or {}}
        except (json.JSONDecodeError, OSError, AttributeError):
            pass                       # a corrupt simulator starts over

    def _save(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(self.state, handle)
            os.replace(tmp, self.path)
        except OSError as exc:
            raise ChainError(f"could not write the mock chain state: {exc}") from exc

    def credit(self, address: str, value: int) -> str:
        """Simulate an inbound payment. Returns the fake txid."""
        with self.lock:
            txid = os.urandom(32).hex()
            self.state["utxos"].setdefault(address, []).append({
                "txid": txid, "vout": 0, "value": int(value),
                "created": time.time(), "spent": False,
            })
            self._save()
        return txid

    def get_address(self, address: str) -> dict:
        with self.lock:
            entries = [dict(e) for e in self.state["utxos"].get(address, [])
                       if not e["spent"]]
        now = time.time()
        utxos = [Utxo(txid=entry["txid"], vout=entry["vout"],
                      value=entry["value"], address=address,
                      confirmations=int((now - entry["created"]) // self.BLOCK_SECONDS))
                 for entry in entries]
        return address_info(utxos)

    def broadcast(self, raw_hex: str) -> str:
        txid = txid_of(raw_hex)
        with self.lock:
            # mark spent every utxo whose (little-endian) txid appears in the tx
            raw = raw_hex
            for entries in self.state["utxos"].values():
                for entry in entries:
                    reversed_txid = bytes.fromhex(entry["txid"])[::-1].hex()
                    if reversed_txid in raw:
                        entry["spent"] = True
            self.state["txs"][txid] = {"raw": raw_hex, "time": time.time()}
            self._save()
        return txid

    def tx_url(self, txid: str) -> str:
        return f"/dev/tx/{txid}"

    def address_url(self, address: str) -> str:
        return f"/dev/address/{address}"


# ---------------------------------------------------------------------------
class FallbackProvider(BaseProvider):
    """Try each provider in turn.

    A single hosted API is a single point of failure: if it is throttled or
    down, deposits stop being noticed and payouts cannot be broadcast. Reads
    fall through to the next provider; a broadcast is retried too, since a
    transaction rejected by one node may simply not have reached it.
    """

    def __init__(self, providers):
        super().__init__()
        self.providers = [p for p in providers if p is not None]
        if not self.providers:
            raise ChainError("no chain providers configured")
        self.name = "+".join(p.name for p in self.providers)

    def get_address(self, address: str) -> dict:
        errors = []
        for provider in self.providers:
            try:
                return provider.get_address(address)
            except ChainError as exc:
                errors.append(f"{provider.name}: {exc}")
        raise ChainError("; ".join(errors))

    def broadcast(self, raw_hex: str) -> str:
        errors = []
        for provider in self.providers:
            try:
                return provider.broadcast(raw_hex)
            except ChainError as exc:
                errors.append(f"{provider.name}: {exc}")
        raise ChainError("; ".join(errors))

    def tx_url(self, txid: str) -> str:
        return self.providers[0].tx_url(txid)

    def address_url(self, address: str) -> str:
        return self.providers[0].address_url(address)


def _single_provider(kind: str, config):
    kind = (kind or "").lower()
    if kind == "blockcypher":
        return BlockCypherProvider(config.BLOCKCYPHER_TOKEN, config.NETWORK)
    if kind == "blockchair":
        return BlockchairProvider(config.BLOCKCHAIR_KEY, config.NETWORK)
    if kind == "mock":
        return MockProvider(os.path.join(config.DATA_DIR, "mock_chain.json"),
                            block_seconds=config.MOCK_BLOCK_SECONDS)
    raise ChainError(f"unknown chain provider {kind!r}")


def build_provider(config) -> BaseProvider:
    kind = (config.CHAIN_PROVIDER or "mock").lower()
    primary = _single_provider(kind, config)
    if kind == "mock":
        return primary

    fallbacks = [f for f in config.CHAIN_FALLBACK if f and f != kind]
    if not fallbacks:
        return primary
    return FallbackProvider([primary] + [_single_provider(f, config)
                                         for f in fallbacks])
