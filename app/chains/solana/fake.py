"""A small in-process Solana node for MOCK_CHAINS and the test suite.

Transactions sent to it are decoded and their ed25519 signatures verified;
system transfers are applied with the real rules that matter to the escrow:
the fee payer pays 5000 lamports per signature, no account may go negative,
a new account must be left rent-exempt, and a blockhash is only valid for 150
slots. Commitment levels are modelled by slot depth: "confirmed" is anything
landed, "finalized" is 32 slots deep.
"""
from __future__ import annotations

import base64
import hashlib
import os
import time

from solders.pubkey import Pubkey
from solders.transaction import Transaction

from ...net import RpcError
from ..hd import b58encode
from ..mockstore import MockStore

SLOT_SECONDS = 0.4
FINAL_DEPTH = 32
RENT_MINIMUM = 890_880
FEE = 5000
SYSTEM = "11111111111111111111111111111111"
FAUCET = "Fauce7111111111111111111111111111111111111"


class FakeSolanaNode:
    urls = ["mock://solana"]

    def __init__(self, store: MockStore, clock=time.time):
        self.store = store
        self.ns = "solana"
        self.clock = clock

    # -- state --------------------------------------------------------------------------
    def _init(self, state):
        if not state:
            state.update({"t0": self.clock(), "bal": {}, "sigs": {}, "by_addr": {}, "hashes": {},
                          "spl": {}})
        return state

    def _read(self) -> dict:
        state = self.store.read(self.ns)
        return state if state else self.store.update(self.ns, self._init)

    def _update(self, apply):
        def wrapped(state):
            self._init(state)
            return apply(state)
        return self.store.update(self.ns, wrapped)

    def _slot(self, state) -> int:
        return 1000 + int((self.clock() - state["t0"]) / SLOT_SECONDS)

    def _depth_slot(self, state, commitment) -> int:
        slot = self._slot(state)
        return slot - FINAL_DEPTH if commitment == "finalized" else slot

    @staticmethod
    def _sum(history, slot: int) -> int:
        return sum(entry[1] for entry in (history or []) if entry[0] <= slot)

    def _bal(self, state, address, slot) -> int:
        return self._sum(state["bal"].get(address), slot)

    def call(self, method: str, params=None):
        handler = getattr(self, "rpc_" + method, None)
        if handler is None:
            raise RpcError(f"fake solana: {method} not supported", code=-32601)
        return handler(*(params or []))

    # -- reads ------------------------------------------------------------------------------
    def rpc_getBalance(self, address, cfg=None):
        state = self._read()
        commitment = (cfg or {}).get("commitment", "finalized")
        return {"context": {"slot": self._slot(state)},
                "value": self._bal(state, address, self._depth_slot(state, commitment))}

    def rpc_getBlockHeight(self, cfg=None):
        return self._slot(self._read())

    def rpc_getSlot(self, cfg=None):
        return self._slot(self._read())

    def rpc_getMinimumBalanceForRentExemption(self, size=0, cfg=None):
        return RENT_MINIMUM

    def rpc_getFeeForMessage(self, message_b64, cfg=None):
        return {"context": {}, "value": FEE}

    def rpc_getLatestBlockhash(self, cfg=None):
        def apply(state):
            slot = self._slot(state)
            blockhash = b58encode(hashlib.sha256(f"bh:{slot}:{state['t0']}".encode()).digest())
            state["hashes"][blockhash] = slot + 150
            return {"context": {"slot": slot},
                    "value": {"blockhash": blockhash, "lastValidBlockHeight": slot + 150}}
        return self._update(apply)

    def _status(self, state, sig):
        entry = state["sigs"].get(sig)
        slot = self._slot(state)
        if entry is None or entry["slot"] > slot:
            return None
        depth = slot - entry["slot"]
        final = depth >= FINAL_DEPTH
        return {"slot": entry["slot"], "confirmations": None if final else depth,
                "err": entry.get("err"),
                "confirmationStatus": "finalized" if final else "confirmed"}

    def rpc_getSignatureStatuses(self, sigs, cfg=None):
        state = self._read()
        return {"context": {"slot": self._slot(state)},
                "value": [self._status(state, sig) for sig in sigs]}

    def rpc_getSignaturesForAddress(self, address, cfg=None):
        state = self._read()
        limit = (cfg or {}).get("limit", 1000)
        out = []
        for sig in reversed(state["by_addr"].get(address, [])):
            status = self._status(state, sig)
            if status is None:
                continue
            out.append({"signature": sig, "slot": status["slot"], "err": status["err"],
                        "confirmationStatus": status["confirmationStatus"]})
            if len(out) >= limit:
                break
        return out

    def rpc_getTransaction(self, sig, cfg=None):
        state = self._read()
        entry = state["sigs"].get(sig)
        if entry is None or self._status(state, sig) is None:
            return None
        return {"slot": entry["slot"],
                "meta": {"err": entry.get("err"), "fee": entry["fee"],
                         "preBalances": entry["pre"], "postBalances": entry["post"]},
                "transaction": {"message": {"accountKeys": entry["keys"]}}}

    def rpc_getTokenAccountsByOwner(self, owner, flt=None, cfg=None):
        state = self._read()
        program = (flt or {}).get("programId", "")
        out = []
        for mint, amount in (state["spl"].get(owner) or {}).items():
            if program.startswith("Tokenkeg"):
                out.append({"account": {"data": {"parsed": {"info": {
                    "mint": mint, "tokenAmount": {"amount": str(amount), "decimals": 6}}}}}})
        return {"context": {}, "value": out}

    # -- the one write -----------------------------------------------------------------------
    def rpc_sendTransaction(self, raw_b64, cfg=None):
        try:
            tx = Transaction.from_bytes(base64.b64decode(raw_b64))
            tx.verify()
        except Exception as exc:
            raise RpcError(f"transaction signature verification failure ({exc})", code=-32003) from None
        sig = str(tx.signatures[0])
        message = tx.message
        keys = [str(k) for k in message.account_keys]
        blockhash = str(message.recent_blockhash)

        def apply(state):
            slot = self._slot(state)
            if sig in state["sigs"]:
                raise RpcError("This transaction has already been processed", code=-32002)
            valid = state["hashes"].get(blockhash)
            if valid is None or slot > valid:
                raise RpcError("Blockhash not found", code=-32002)
            deltas = {key: 0 for key in keys}
            deltas[keys[0]] -= FEE * len(tx.signatures)
            for ci in message.instructions:
                if keys[ci.program_id_index] != SYSTEM:
                    raise RpcError("only system transfers are simulated", code=-32002)
                data = bytes(ci.data)
                if int.from_bytes(data[:4], "little") != 2:
                    raise RpcError("only system transfers are simulated", code=-32002)
                lamports = int.from_bytes(data[4:12], "little")
                source, dest = keys[ci.accounts[0]], keys[ci.accounts[1]]
                deltas[source] -= lamports
                deltas[dest] += lamports
            pre = [self._bal(state, key, slot) for key in keys]
            post = [pre[i] + deltas[key] for i, key in enumerate(keys)]
            for i, key in enumerate(keys):
                if post[i] < 0:
                    raise RpcError("Transaction simulation failed: insufficient funds", code=-32002)
                if 0 < post[i] < RENT_MINIMUM and deltas[key] != 0 and key != SYSTEM:
                    raise RpcError(f"Transaction simulation failed: insufficient funds for rent "
                                   f"({key})", code=-32002)
            landed = slot + 1
            for key in keys:
                if deltas[key]:
                    state["bal"].setdefault(key, []).append([landed, deltas[key], sig])
                state["by_addr"].setdefault(key, []).append(sig)
            state["sigs"][sig] = {"slot": landed, "keys": keys, "pre": pre, "post": post,
                                  "fee": FEE * len(tx.signatures), "err": None}
            return sig
        return self._update(apply)

    # -- dev / test helpers -----------------------------------------------------------------
    def credit(self, address: str, lamports: int) -> str:
        sig = b58encode(os.urandom(64))
        Pubkey.from_string(address)

        def apply(state):
            landed = self._slot(state) + 1
            pre = self._bal(state, address, landed)
            state["bal"].setdefault(address, []).append([landed, int(lamports), sig])
            state["by_addr"].setdefault(address, []).append(sig)
            state["sigs"][sig] = {"slot": landed, "keys": [FAUCET, address, SYSTEM],
                                  "pre": [10 ** 15, pre, 1], "post": [10 ** 15, pre + int(lamports), 1],
                                  "fee": FEE, "err": None}
            return sig
        return self._update(apply)

    def credit_spl(self, owner: str, mint: str, amount: int) -> None:
        def apply(state):
            tokens = state["spl"].setdefault(owner, {})
            tokens[mint] = tokens.get(mint, 0) + int(amount)
        self._update(apply)

    def drop(self, sig: str) -> None:
        def apply(state):
            if state["sigs"].pop(sig, None) is None:
                return
            for history in state["bal"].values():
                history[:] = [h for h in history if h[2:] != [sig]]
            for sigs in state["by_addr"].values():
                if sig in sigs:
                    sigs.remove(sig)
        self._update(apply)

    def mine(self, slots: int = 1) -> None:
        def apply(state):
            state["t0"] -= slots * SLOT_SECONDS
        self._update(apply)

    def balance(self, address: str) -> int:
        state = self._read()
        return self._bal(state, address, self._slot(state))
