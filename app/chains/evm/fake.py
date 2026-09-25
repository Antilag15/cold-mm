"""A small in-process EVM node for MOCK_CHAINS and the test suite.

It answers the JSON-RPC methods the adapter uses and really *executes* the
signed transactions it is sent: the signature is recovered, the chain id,
nonce and upfront gas cost are checked like a real node, and native
transfers and ERC-20 `transfer` calls move balances and emit Transfer logs.
So the EVM adapter is exercised end to end - signing, nonces, gas top-ups,
token transfers, log scanning - without a network.

Blocks are mined by wall clock; `mine(n)` ages everything by n blocks. State
lives in the shared MockStore so a web process and a worker process agree.
"""
from __future__ import annotations

import os
import time

import rlp
from eth_account import Account
from eth_utils import keccak, to_checksum_address

from ...net import RpcError
from ..mockstore import MockStore
from . import abi

GWEI = 10 ** 9
BASE_FEE = 10 * GWEI
PRIORITY_FEE = 2 * GWEI
LEGACY_GAS_PRICE = 3 * GWEI
FAUCET = "0x000000000000000000000000000000000000fa11"
NATIVE_GAS, TOKEN_GAS = 21_000, 52_000


def _int(value: bytes) -> int:
    return int.from_bytes(bytes(value), "big") if value else 0


def _hex(value: int) -> str:
    return hex(int(value))


class FakeEvmNode:
    def __init__(self, store: MockStore, network_id: str, chain_id: int, block_seconds: float = 1.0,
                 clock=time.time):
        self.store = store
        self.ns = f"evm:{network_id}"
        self.chain_id = int(chain_id)
        self.block_seconds = max(float(block_seconds), 0.05)
        self.clock = clock
        self.urls = ["mock://" + network_id]

    # -- state ----------------------------------------------------------------------
    def _read(self) -> dict:
        state = self.store.read(self.ns)
        if not state:
            state = self.store.update(self.ns, self._init)
        return state

    def _init(self, state):
        if not state:
            state.update({"t0": self.clock(), "native": {}, "tokens": {}, "logs": [], "txs": {},
                          "nonces": {}})
        return state

    def _update(self, apply):
        def wrapped(state):
            self._init(state)
            return apply(state)
        return self.store.update(self.ns, wrapped)

    def _height(self, state) -> int:
        return 1000 + int((self.clock() - state["t0"]) / self.block_seconds)

    def _block(self, state, tag) -> int:
        height = self._height(state)
        if tag in (None, "latest", "pending", "safe", "finalized"):
            return height
        if tag == "earliest":
            return 0
        return int(tag, 16)

    @staticmethod
    def _sum(history, block: int) -> int:
        return sum(entry[1] for entry in (history or []) if entry[0] <= block)

    def _native(self, state, address: str, block: int) -> int:
        return self._sum(state["native"].get(address.lower()), block)

    def _token(self, state, contract: str, address: str, block: int) -> int:
        token = state["tokens"].get(contract.lower()) or {}
        return self._sum((token.get("balances") or {}).get(address.lower()), block)

    # -- dispatch ---------------------------------------------------------------------
    def call(self, method: str, params=None):
        handler = getattr(self, "rpc_" + method, None)
        if handler is None:
            raise RpcError(f"fake node: {method} not supported", code=-32601)
        return handler(*(params or []))

    # -- read methods ---------------------------------------------------------------------
    def rpc_eth_chainId(self):
        return _hex(self.chain_id)

    def rpc_eth_blockNumber(self):
        return _hex(self._height(self._read()))

    def rpc_eth_getBalance(self, address, tag="latest"):
        state = self._read()
        return _hex(self._native(state, address, self._block(state, tag)))

    def rpc_eth_getCode(self, address, tag="latest"):
        state = self._read()
        return "0x60" if address.lower() in state["tokens"] else "0x"

    def rpc_eth_gasPrice(self):
        return _hex(LEGACY_GAS_PRICE)

    def rpc_eth_maxPriorityFeePerGas(self):
        return _hex(PRIORITY_FEE)

    def rpc_eth_getTransactionCount(self, address, tag="latest"):
        return _hex(self._read()["nonces"].get(address.lower(), 0))

    def rpc_eth_getBlockByNumber(self, tag, full=False):
        state = self._read()
        number = self._block(state, tag)
        txs = [tx for tx in state["txs"].values() if tx["block"] == number]
        return {"number": _hex(number), "baseFeePerGas": _hex(BASE_FEE),
                "transactions": [{"hash": t["hash"], "from": t["from"], "to": t["to"],
                                  "value": _hex(t["value"])} for t in txs] if full
                else [t["hash"] for t in txs]}

    def rpc_eth_call(self, call, tag="latest"):
        state = self._read()
        block = self._block(state, tag)
        to = (call.get("to") or "").lower()
        data = (call.get("data") or call.get("input") or "0x").removeprefix("0x")
        token = state["tokens"].get(to)
        if token is None:
            raise RpcError("execution reverted", code=3)
        if data.startswith(abi.SEL_BALANCE_OF):
            owner = "0x" + data[8 + 24:8 + 64]
            return "0x" + abi.encode_uint(self._token(state, to, owner, block))
        if data.startswith(abi.SEL_DECIMALS):
            return "0x" + abi.encode_uint(token["decimals"])
        if data.startswith(abi.SEL_SYMBOL):
            raw = token["symbol"].encode()
            return ("0x" + abi.encode_uint(32) + abi.encode_uint(len(raw))
                    + raw.hex().ljust(64, "0"))
        raise RpcError("execution reverted", code=3)

    def rpc_eth_estimateGas(self, call, tag="latest"):
        state = self._read()
        decoded = abi.decode_transfer_data(call.get("data") or "")
        to = (call.get("to") or "").lower()
        if decoded and to in state["tokens"]:
            if self._token(state, to, call.get("from", ""), self._height(state)) < decoded[1]:
                raise RpcError("execution reverted: transfer amount exceeds balance", code=3)
            return _hex(TOKEN_GAS)
        return _hex(NATIVE_GAS)

    def rpc_eth_getLogs(self, flt):
        state = self._read()
        height = self._height(state)
        start = self._block(state, flt.get("fromBlock", "latest"))
        end = min(self._block(state, flt.get("toBlock", "latest")), height)
        addresses = flt.get("address")
        if isinstance(addresses, str):
            addresses = [addresses]
        addresses = {a.lower() for a in addresses} if addresses else None
        topics = flt.get("topics") or []
        out = []
        for entry in state["logs"]:
            if not start <= entry["block"] <= end:
                continue
            if addresses and entry["address"] not in addresses:
                continue
            if any(t is not None and (i >= len(entry["topics"]) or entry["topics"][i] != t.lower())
                   for i, t in enumerate(topics)):
                continue
            out.append({"address": entry["address"], "topics": entry["topics"],
                        "data": entry["data"], "blockNumber": _hex(entry["block"]),
                        "transactionHash": entry["tx"], "logIndex": _hex(entry["index"]),
                        "removed": False})
        return out

    def rpc_eth_getTransactionReceipt(self, tx_hash):
        state = self._read()
        tx = state["txs"].get(tx_hash.lower())
        if tx is None or tx["block"] > self._height(state):
            return None
        return {"transactionHash": tx["hash"], "status": _hex(tx["status"]),
                "blockNumber": _hex(tx["block"]), "gasUsed": _hex(tx["gas_used"]),
                "effectiveGasPrice": _hex(tx["price"])}

    def rpc_eth_getTransactionByHash(self, tx_hash):
        state = self._read()
        tx = state["txs"].get(tx_hash.lower())
        if tx is None:
            return None
        mined = tx["block"] <= self._height(state)
        return {"hash": tx["hash"], "blockNumber": _hex(tx["block"]) if mined else None,
                "from": tx["from"], "to": tx["to"], "nonce": _hex(tx["nonce"])}

    # -- the one write method ---------------------------------------------------------------
    def rpc_eth_sendRawTransaction(self, raw_hex):
        raw = bytes.fromhex(raw_hex.removeprefix("0x"))
        tx_hash = "0x" + keccak(raw).hex()
        sender = Account.recover_transaction(raw).lower()
        if raw[0] == 2:
            fields = rlp.decode(raw[1:])
            chain_id, nonce = _int(fields[0]), _int(fields[1])
            priority, max_fee, gas = _int(fields[2]), _int(fields[3]), _int(fields[4])
            to, value, data = bytes(fields[5]), _int(fields[6]), bytes(fields[7])
            price = min(max_fee, BASE_FEE + priority)
            upfront = gas * max_fee
            if max_fee < BASE_FEE:
                raise RpcError("max fee per gas less than block base fee", code=-32000)
        elif raw[0] >= 0xC0:
            fields = rlp.decode(raw)
            nonce, price, gas = _int(fields[0]), _int(fields[1]), _int(fields[2])
            to, value, data = bytes(fields[3]), _int(fields[4]), bytes(fields[5])
            v = _int(fields[6])
            chain_id = (v - 35) // 2 if v >= 35 else self.chain_id
            upfront = gas * price
        else:
            raise RpcError("unsupported transaction type", code=-32000)
        to_address = "0x" + to.hex()

        def apply(state):
            if tx_hash in state["txs"]:
                raise RpcError("already known", code=-32000)
            if chain_id != self.chain_id:
                raise RpcError("invalid chain id for signer", code=-32000)
            expected = state["nonces"].get(sender, 0)
            if nonce < expected:
                raise RpcError("nonce too low", code=-32000)
            if nonce > expected:
                raise RpcError("nonce too high", code=-32000)
            height = self._height(state)
            if self._native(state, sender, height) < upfront + value:
                raise RpcError("insufficient funds for gas * price + value", code=-32000)
            block = height + 1
            status, gas_used = 1, NATIVE_GAS
            token = state["tokens"].get(to_address)
            decoded = abi.decode_transfer_data("0x" + data.hex()) if data else None
            if token is not None and decoded:
                gas_used = TOKEN_GAS
                if gas < TOKEN_GAS or self._token(state, to_address, sender, height) < decoded[1]:
                    status, gas_used = 0, min(gas, 30_000)
            elif gas < NATIVE_GAS:
                status, gas_used = 0, gas
            native = state["native"]
            native.setdefault(sender, []).append([block, -(gas_used * price), tx_hash])
            if status == 1:
                if value:
                    native[sender].append([block, -value, tx_hash])
                    native.setdefault(to_address, []).append([block, value, tx_hash])
                if token is not None and decoded:
                    recipient, amount = decoded
                    balances = token.setdefault("balances", {})
                    balances.setdefault(sender, []).append([block, -amount, tx_hash])
                    balances.setdefault(recipient.lower(), []).append([block, amount, tx_hash])
                    self._log(state, to_address, sender, recipient.lower(), amount, block, tx_hash)
            state["nonces"][sender] = expected + 1
            state["txs"][tx_hash] = {"hash": tx_hash, "from": sender, "to": to_address,
                                     "value": value, "block": block, "status": status,
                                     "gas_used": gas_used, "price": price, "nonce": nonce}
            return tx_hash
        return self._update(apply)

    @staticmethod
    def _log(state, contract, sender, recipient, amount, block, tx_hash):
        index = sum(1 for entry in state["logs"] if entry["block"] == block)
        state["logs"].append({"address": contract, "block": block, "tx": tx_hash, "index": index,
                              "topics": [abi.TRANSFER_TOPIC, abi.topic_address(sender),
                                         abi.topic_address(recipient)],
                              "data": "0x" + abi.encode_uint(amount)})

    # -- dev / test helpers ---------------------------------------------------------------
    def register_token(self, contract: str, decimals: int, symbol: str) -> None:
        def apply(state):
            state["tokens"].setdefault(contract.lower(), {"decimals": decimals, "symbol": symbol,
                                                          "balances": {}})
        self._update(apply)

    def credit_native(self, address: str, amount: int) -> str:
        tx_hash = "0x" + os.urandom(32).hex()

        def apply(state):
            block = self._height(state) + 1
            state["native"].setdefault(address.lower(), []).append([block, int(amount), tx_hash])
            state["txs"][tx_hash] = {"hash": tx_hash, "from": FAUCET, "to": address.lower(),
                                     "value": int(amount), "block": block, "status": 1,
                                     "gas_used": NATIVE_GAS, "price": BASE_FEE, "nonce": 0}
            return tx_hash
        return self._update(apply)

    def credit_token(self, contract: str, address: str, amount: int) -> str:
        tx_hash = "0x" + os.urandom(32).hex()

        def apply(state):
            token = state["tokens"][contract.lower()]
            block = self._height(state) + 1
            token.setdefault("balances", {}).setdefault(address.lower(), []).append(
                [block, int(amount), tx_hash])
            self._log(state, contract.lower(), FAUCET, address.lower(), int(amount), block, tx_hash)
            state["txs"][tx_hash] = {"hash": tx_hash, "from": FAUCET, "to": contract.lower(),
                                     "value": 0, "block": block, "status": 1,
                                     "gas_used": TOKEN_GAS, "price": BASE_FEE, "nonce": 0}
            return tx_hash
        return self._update(apply)

    def drop(self, tx_hash: str) -> None:
        """Simulate a reorg that removes a deposit transaction."""
        def apply(state):
            key = tx_hash.lower()
            if state["txs"].pop(key, None) is None:
                return
            state["logs"] = [e for e in state["logs"] if e["tx"] != key]
            for history in state["native"].values():
                history[:] = [h for h in history if h[2:] != [key]]
            for token in state["tokens"].values():
                for history in token.get("balances", {}).values():
                    history[:] = [h for h in history if h[2:] != [key]]
        self._update(apply)

    def mine(self, blocks: int = 1) -> None:
        def apply(state):
            state["t0"] -= blocks * self.block_seconds
        self._update(apply)

    def balance(self, address: str) -> int:
        state = self._read()
        return self._native(state, address, self._height(state))

    def token_balance(self, contract: str, address: str) -> int:
        state = self._read()
        return self._token(state, contract, address, self._height(state))


def checksum(address: str) -> str:
    return to_checksum_address(address)
