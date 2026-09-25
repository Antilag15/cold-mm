"""EVM escrow adapter: ETH on Ethereum; USDT/USDC on Polygon and BSC; any
native coin or ERC-20 token on any EVM chain described in assets.toml.

Deposits
    native  The confirmed balance is read at block (tip - confirmations + 1),
            so a deposit counts only once it is that deep - a reorg that
            removes it simply makes it disappear from the reading. The
            confirmation counter comes from the first block where the balance
            reached the target (found by binary search, then cached).
    token   ERC-20 Transfer logs to the deposit address from the watched
            contracts (every coin configured on the network plus look-alikes).
            Logs from the deal's contract are the payment; the others are a
            wrong token (USDC.e sent to a USDC deal, USDT sent on
            the wrong contract...) and are flagged, never counted. A cursor
            re-reads a margin of recent blocks on every check, so a reorged
            log drops out.

Payouts
    native  One transaction per output from the deposit address; the gas for
            all of them comes out of the recipient's line.
    token   The deposit address holds no gas. The gas wallet
            (m/44'/60'/1'/0/0) first sends it exactly enough native coin for
            the token transfers (plus 10%), that top-up is confirmed, and only
            then are the transfers signed - with fresh fee prices - and sent.
            The flat token network fee charged to the payout repays the gas
            wallet on average. Leftover gas dust stays at the deposit address.
"""
from __future__ import annotations

import threading
import time

from eth_account import Account
from eth_utils import is_checksum_address, to_checksum_address

from ...domain.fees import PayoutPlanError, plan_payout, without_fee
from ...net import JsonRpcClient, NetError, RpcError
from ..base import (AddressCheck, Balance, ChainAdapter, ChainError, Deposit, DepositState,
                    PayoutJobView, PayoutTxView, PreparedTx, TxStatus)
from . import abi
from .keys import EvmKeys

VALUE_PURPOSES = ("payout", "fee", "excess")
NATIVE_GAS = 21_000
MAX_TOPUPS = 3
ZERO = "0x0000000000000000000000000000000000000000"
_TIPS: dict[str, tuple[int, float]] = {}        # network id -> (block, when fetched)
_TIP_LOCK = threading.Lock()


def _int(value) -> int:
    if value is None:
        return 0
    if isinstance(value, int):
        return value
    return int(str(value), 16) if str(value).startswith("0x") else int(value)


class EvmAdapter(ChainAdapter):
    family = "evm"

    def __init__(self, asset, keys: EvmKeys, rpc, fake=None):
        super().__init__(asset)
        self.keys = keys
        self.rpc = rpc
        self.fake = fake
        self._symbols: dict[str, str] = {}

    # -- plumbing ----------------------------------------------------------------------
    def _q(self, method: str, *params):
        try:
            return self.rpc.call(method, list(params))
        except RpcError as exc:
            raise ChainError(str(exc), public=f"The {self.network.name} node refused the request.",
                             retryable=False) from exc
        except NetError as exc:
            raise ChainError(str(exc), public=f"{self.network.name} could not be reached. "
                                              f"It will be retried.") from exc

    def _tip(self) -> int:
        """The latest block, shared by every deal on this network for a moment:
        ten deals checked in the same second need one eth_blockNumber, not ten.
        Never cached against the fake node, whose blocks tests mine by hand."""
        if self.fake is not None:
            return _int(self._q("eth_blockNumber"))
        ttl = min(max(self.network.block_seconds, 1.0), 3.0)
        now = time.time()
        with _TIP_LOCK:
            cached = _TIPS.get(self.network.id)
            if cached and now - cached[1] < ttl:
                return cached[0]
        tip = _int(self._q("eth_blockNumber"))
        with _TIP_LOCK:
            _TIPS[self.network.id] = (tip, now)
        return tip

    def quick_received(self, address: str) -> int:
        if self.asset.is_token:
            return self._token_balance(address, "latest")
        return self._native(address, "latest")

    def _native(self, address: str, tag="latest") -> int:
        return _int(self._q("eth_getBalance", address, tag))

    def _token_balance(self, address: str, tag="latest", contract: str | None = None) -> int:
        result = self._q("eth_call", {"to": contract or self.asset.contract,
                                      "data": abi.balance_of_data(address)}, tag)
        return abi.decode_uint(result)

    def _safe_tag(self, tip: int) -> str:
        required = self.required_confirmations
        return hex(max(tip - required + 1, 0)) if required > 1 else "latest"

    def _symbol(self, contract: str) -> str:
        if contract not in self._symbols:
            try:
                self._symbols[contract] = abi.decode_string(
                    self._q("eth_call", {"to": contract, "data": "0x" + abi.SEL_SYMBOL}, "latest"))[:16]
            except ChainError:
                self._symbols[contract] = ""
        return self._symbols[contract] or "unknown token"

    # -- identity ----------------------------------------------------------------------
    def derive_address(self, index: int) -> str:
        return self.keys.address(index)

    def derivation_path(self, index: int) -> str:
        return self.keys.path(index)

    def export_key(self, index: int) -> str:
        return "0x" + self.keys.private_key(index).hex()

    @property
    def gas_wallet(self) -> str:
        return self.keys.gas_address

    def native_balance(self, address: str) -> int:
        """Native coin (ETH/POL/BNB) at `address`, e.g. the gas wallet."""
        return self._native(address)

    def validate_address(self, address: str) -> AddressCheck:
        text = str(address or "").strip()
        hint = (f"Use a {self.network.name} (EVM) address that starts with 0x - "
                f"the same format as Ethereum.")
        if len(text) != 42 or not text.startswith("0x"):
            return AddressCheck(False, message=f"That is not an EVM address. {hint}")
        try:
            int(text[2:], 16)
        except ValueError:
            return AddressCheck(False, message=f"That address has characters it cannot contain. {hint}")
        body = text[2:]
        if body != body.lower() and body != body.upper() and not is_checksum_address(text):
            return AddressCheck(False, message="The address checksum does not match - a character "
                                               "is probably mistyped. Copy it again from your wallet.")
        if text.lower() == ZERO:
            return AddressCheck(False, message="That is the zero address; funds sent there are burned.")
        return AddressCheck(True, to_checksum_address(text), f"{self.network.name} address")

    # -- deposits ------------------------------------------------------------------------
    def watched_contracts(self) -> list[str]:
        """Every token contract whose transfers to a deal address are looked
        for: the coins configured on this network plus its look-alikes
        (network.watch_tokens). Public RPC endpoints refuse log queries that
        do not name the contracts, so "any token" cannot be asked for."""
        from ... import runtime
        contracts = set(self.network.watch_tokens)
        assets = runtime.config.ASSETS.values() if runtime.config else [self.asset]
        for asset in assets:
            if asset.network.id == self.network.id and asset.contract:
                contracts.add(asset.contract.lower())
        return sorted(contracts)

    def _get_logs(self, address: str, start: int, end: int) -> list[dict]:
        """Transfer logs to `address` from the watched contracts, in chunks
        the node accepts."""
        out: list[dict] = []
        contracts = self.watched_contracts()
        if not contracts:
            return out
        chunk = max(self.network.log_range, 1)
        block = start
        while block <= end:
            upper = min(block + chunk - 1, end)
            try:
                logs = self.rpc.call("eth_getLogs", [{
                    "fromBlock": hex(block), "toBlock": hex(upper), "address": contracts,
                    "topics": [abi.TRANSFER_TOPIC, None, abi.topic_address(address)]}])
            except RpcError as exc:
                if chunk > 50 and any(w in str(exc).lower() for w in ("range", "limit", "too many",
                                                                       "exceed", "10000")):
                    chunk //= 2
                    continue
                raise ChainError(str(exc), public=f"{self.network.name} refused a log query.",
                                 retryable=True) from exc
            except NetError as exc:
                raise ChainError(str(exc)) from exc
            for entry in logs or []:
                if entry.get("removed") or len(entry.get("topics") or []) < 3:
                    continue
                out.append({"ref": f"{entry['transactionHash'].lower()}:{_int(entry['logIndex'])}",
                            "txid": entry["transactionHash"].lower(),
                            "contract": entry["address"].lower(),
                            "amount": abi.decode_uint(entry.get("data")),
                            "block": _int(entry["blockNumber"])})
            block = upper + 1
        return out

    def _scan(self, address: str, tip: int, cursor: dict, since: float | None) -> tuple[list, dict]:
        margin = max(self.required_confirmations * 2, 32)
        start = cursor.get("from")
        if start is None:
            # First look at this address: reach back to before the invoice was
            # issued. Blocks can come faster than the configured average (BSC
            # has halved its block time twice), so over-estimate generously -
            # a deposit before the scan window would never be seen.
            age = (time.time() - since) if since else 3600
            blocks = int(age / max(self.network.block_seconds, 0.2))
            start = max(tip - blocks * 3 - 500, 0)
        scanned = cursor.get("scanned", start - 1)
        scan_from = max(start, scanned - margin + 1)
        kept = [entry for entry in cursor.get("logs", []) if entry["block"] < scan_from]
        fresh = self._get_logs(address, scan_from, tip) if scan_from <= tip else []
        logs = kept + fresh
        return logs, {**cursor, "from": start, "scanned": tip, "logs": logs[-300:]}

    def check_deposits(self, address: str, target: int, cursor: dict,
                       since: float | None = None) -> DepositState:
        tip = self._tip()
        required = self.required_confirmations
        logs, cursor = self._scan(address, tip, dict(cursor or {}), since)
        wrong: list[Deposit] = []
        if self.asset.is_token:
            contract = self.asset.contract.lower()
            ours = [entry for entry in logs if entry["contract"] == contract]
            others = [entry for entry in logs if entry["contract"] != contract]
            deposits = [Deposit(ref=e["ref"], txid=e["txid"], amount=e["amount"], block=e["block"],
                                confirmations=max(tip - e["block"] + 1, 0)) for e in ours]
            received = sum(d.amount for d in deposits)
            if received:
                # A frozen/blacklisted balance or double-counted logs: the
                # contract's own balance is the truth when it is lower.
                received = min(received, self._token_balance(address, "latest"))
            confirmed = min(sum(d.amount for d in deposits if d.confirmations >= required), received)
            depth, total = 0, 0
            for dep in sorted(deposits, key=lambda d: d.block or 0):
                total += dep.amount
                depth = dep.confirmations
                if total >= target > 0:
                    break
            native = self._native(address, "latest")
            if native > 0:
                wrong.append(Deposit(ref=f"native:{native}", txid="", amount=native, confirmations=0,
                                     wrong_asset=True, symbol=self.network.native_symbol))
        else:
            others = logs
            received, confirmed, depth, deposits, cursor = self._native_deposit(
                address, target, tip, cursor)
        for entry in others:
            wrong.append(Deposit(ref=entry["ref"], txid=entry["txid"], amount=entry["amount"],
                                 block=entry["block"], confirmations=max(tip - entry["block"] + 1, 0),
                                 wrong_asset=True, token=entry["contract"],
                                 symbol=self._symbol(entry["contract"])))
        return DepositState(received=received, confirmed=confirmed, confirmations=depth,
                            required=required, deposits=deposits, wrong=wrong, cursor=cursor, tip=tip)

    def _native_deposit(self, address: str, target: int, tip: int, cursor: dict):
        required = self.required_confirmations
        latest = self._native(address, "latest")
        if latest <= 0:
            cursor.pop("reach_block", None)
            cursor.pop("reach_txid", None)
            return 0, 0, 0, [], cursor
        safe_block = max(tip - required + 1, 0)
        try:
            confirmed = self._native(address, hex(safe_block)) if required > 1 else latest
        except ChainError:
            # Historical state pruned: only possible when the deposit is old.
            seen = cursor.get("reach_block")
            confirmed = latest if seen is not None and seen <= safe_block else 0
        want = min(target, latest) if target > 0 else latest
        reach = cursor.get("reach_block")
        if reach is None or reach > tip or self._native(address, hex(reach)) < want:
            reach = self._first_block_with(address, want, tip, required)
            cursor["reach_txid"] = self._find_native_tx(address, reach)
        cursor["reach_block"] = reach
        depth = max(tip - reach + 1, 0)
        txid = cursor.get("reach_txid") or ""
        deposit = Deposit(ref=f"native:{txid or reach}", txid=txid, amount=latest,
                          confirmations=depth, block=reach)
        return latest, min(confirmed, latest), depth, [deposit], cursor

    def _first_block_with(self, address: str, want: int, tip: int, required: int) -> int:
        """Lowest block in a recent window whose balance already covers `want`."""
        window = max(required * 4, 64)
        low = max(tip - window, 0)
        try:
            if self._native(address, hex(low)) >= want:
                return low
        except ChainError:
            return low
        high = tip
        while low + 1 < high:
            mid = (low + high) // 2
            if self._native(address, hex(mid)) >= want:
                high = mid
            else:
                low = mid
        return high

    def _find_native_tx(self, address: str, block: int) -> str:
        try:
            data = self._q("eth_getBlockByNumber", hex(block), True) or {}
        except ChainError:
            return ""
        for tx in data.get("transactions") or []:
            if isinstance(tx, dict) and (tx.get("to") or "").lower() == address.lower():
                return tx["hash"].lower()
        return ""

    def get_balance(self, address: str) -> Balance:
        tip = self._tip()
        tag = self._safe_tag(tip)
        if self.asset.is_token:
            return Balance(self._token_balance(address), self._token_balance(address, tag))
        return Balance(self._native(address), self._native(address, tag))

    def confirmations(self, txid: str) -> int:
        receipt = self._q("eth_getTransactionReceipt", txid)
        if not receipt:
            return 0
        return max(self._tip() - _int(receipt["blockNumber"]) + 1, 0)

    # -- payouts --------------------------------------------------------------------------
    def estimate_fee(self, outputs: int = 1) -> int:
        if self.asset.is_token:
            return 0
        _, max_fee = self._fee_params()
        return NATIVE_GAS * outputs * max_fee

    def settle_confirmations(self) -> int:
        return 1

    def _fee_params(self) -> tuple[dict, int]:
        if self.network.tx_type == "legacy":
            price = _int(self._q("eth_gasPrice"))
            price = price * 12 // 10 + 1
            return {"gasPrice": price}, price
        block = self._q("eth_getBlockByNumber", "latest", False) or {}
        base = _int(block.get("baseFeePerGas"))
        try:
            tip = _int(self._q("eth_maxPriorityFeePerGas"))
        except ChainError:
            tip = 2 * 10 ** 9
        tip = max(tip, int(self.network.min_priority_gwei * 10 ** 9))
        max_fee = base * 2 + tip
        return {"maxFeePerGas": max_fee, "maxPriorityFeePerGas": tip, "type": 2}, max_fee

    def _sign(self, key: bytes, to: str, value: int, data: str, gas: int, nonce: int,
              fee_params: dict) -> tuple[str, str]:
        tx = {"chainId": self.network.chain_id, "nonce": nonce, "to": to_checksum_address(to),
              "value": int(value), "gas": int(gas), "data": data or "0x", **fee_params}
        signed = Account.sign_transaction(tx, key)
        raw = signed.raw_transaction.hex()
        txid = signed.hash.hex()
        return ("0x" + raw.removeprefix("0x")), ("0x" + txid.removeprefix("0x")).lower()

    def _nonce(self, address: str) -> int:
        return _int(self._q("eth_getTransactionCount", address, "pending"))

    def _gas_for(self, sender: str, to: str, value: int = 0, data: str = "0x") -> int:
        code = self._q("eth_getCode", to, "latest")
        if not data or data == "0x":
            if code in (None, "0x", "0x0"):
                return NATIVE_GAS
        try:
            estimate = _int(self._q("eth_estimateGas", {"from": sender, "to": to,
                                                        "value": hex(value), "data": data}))
        except ChainError as exc:
            raise ChainError(f"gas estimate failed for {to}: {exc}",
                             public="That address cannot receive this payment (the network "
                                    "refused a test transfer). Use a different address.",
                             retryable=False) from exc
        return max(estimate * 13 // 10 + 5_000, NATIVE_GAS)

    def next_payout_txs(self, job: PayoutJobView) -> list[PreparedTx] | None:
        if any(t.purpose in VALUE_PURPOSES and t.status == "confirmed" for t in job.live()):
            return None
        if self.asset.is_token or job.spec.token_contract:
            return self._token_step(job)
        return self._native_step(job)

    def _native_step(self, job: PayoutJobView) -> list[PreparedTx]:
        sender = job.from_address
        tip = self._tip()
        spendable = min(self._native(sender, "latest"), self._native(sender, self._safe_tag(tip)))
        if spendable <= 0:
            if self._native(sender, "latest") > 0:
                return []                                # still confirming
            raise ChainError("no funds at the escrow address", retryable=False,
                             public="There are no funds at the escrow address.")
        try:
            lines = plan_payout(job.spec, spendable)
        except PayoutPlanError as exc:
            raise ChainError(str(exc), public=str(exc), retryable=False) from None
        fee_params, max_fee = self._fee_params()
        for attempt in (lines, without_fee(lines)):
            fixed = [line for line in attempt if line.amount is not None]
            recipient = next(line for line in attempt if line.label == "recipient")
            gas = {line.label: self._gas_for(sender, line.address) for line in fixed}
            gas["recipient"] = self._gas_for(sender, recipient.address)
            cost = sum(gas.values()) * max_fee
            remainder = spendable - sum(line.amount for line in fixed) - cost
            if remainder > job.spec.dust_units:
                break
        else:
            raise ChainError("balance too small for the network fee", retryable=False,
                             public="The balance is too small to cover the network fee.")
        nonce = self._nonce(sender)
        key = self.keys.private_key(job.from_index)
        out = []
        for offset, (label, address, amount) in enumerate(
                [(line.label, line.address, line.amount) for line in fixed]
                + [("recipient", recipient.address, remainder)]):
            raw, txid = self._sign(key, address, amount, "0x", gas[label], nonce + offset, fee_params)
            out.append(PreparedTx(purpose="payout" if label == "recipient" else label, txid=txid,
                                  raw=raw, from_address=sender, nonce=nonce + offset,
                                  meta={"amounts": {label: str(amount)},
                                        "network_fee": str(gas[label] * max_fee),
                                        "gas_limit": gas[label]}))
        return out

    def _token_step(self, job: PayoutJobView) -> list[PreparedTx]:
        sender = job.from_address
        contract = job.spec.token_contract or self.asset.contract
        tip = self._tip()
        balance = min(self._token_balance(sender, "latest", contract),
                      self._token_balance(sender, self._safe_tag(tip), contract))
        if balance <= 0:
            if self._token_balance(sender, "latest", contract) > 0:
                return []
            raise ChainError("no tokens at the escrow address", retryable=False,
                             public="There are no funds at the escrow address.")
        try:
            lines = plan_payout(job.spec, balance)
        except PayoutPlanError as exc:
            raise ChainError(str(exc), public=str(exc), retryable=False) from None
        transfers = [(line.label, line.address, line.amount) for line in lines if line.amount]
        fee_params, max_fee = self._fee_params()
        gas = [self._gas_for(sender, contract, 0, abi.transfer_data(to, amount))
               for _, to, amount in transfers]
        need = sum(gas) * max_fee
        have = self._native(sender, "latest")
        if have < need:
            return [self._top_up(job, need - have + need // 10, fee_params, max_fee)]
        nonce = self._nonce(sender)
        key = self.keys.private_key(job.from_index)
        out = []
        for offset, ((label, to, amount), limit) in enumerate(zip(transfers, gas)):
            raw, txid = self._sign(key, contract, 0, abi.transfer_data(to, amount), limit,
                                   nonce + offset, fee_params)
            out.append(PreparedTx(purpose="payout" if label == "recipient" else label, txid=txid,
                                  raw=raw, from_address=sender, nonce=nonce + offset,
                                  meta={"amounts": {label: str(amount)}, "to": to,
                                        "gas_limit": limit, "gas_cost_max": str(limit * max_fee)}))
        return out

    def _top_up(self, job: PayoutJobView, amount: int, fee_params: dict, max_fee: int) -> PreparedTx:
        if len(job.confirmed("topup")) >= MAX_TOPUPS:
            raise ChainError("gas top-ups keep falling short", retryable=False,
                             public="The payout could not get enough gas; a moderator will look.")
        wallet = self.keys.gas_address
        available = self._native(wallet, "latest")
        cost = NATIVE_GAS * max_fee
        if available < amount + cost:
            from ...domain.amounts import format_units
            short = format_units(amount + cost - available, self.network.native_decimals)
            raise ChainError(
                f"gas wallet {wallet} on {self.network.name} needs at least {short} more "
                f"{self.network.native_symbol}",
                public="The payout is queued and will go out as soon as the escrow's gas "
                       "wallet is topped up. Your funds are safe.",
                retryable=True, alert=True)
        raw, txid = self._sign(self.keys.gas_private_key(), job.from_address, amount, "0x",
                               NATIVE_GAS, self._nonce(wallet), fee_params)
        return PreparedTx(purpose="topup", txid=txid, raw=raw, from_address=wallet,
                          meta={"gas_topup": str(amount), "network_fee": str(cost)})

    def broadcast(self, tx: PayoutTxView) -> str:
        try:
            return str(self.rpc.call("eth_sendRawTransaction", [tx.raw])).lower()
        except RpcError as exc:
            text = str(exc).lower()
            if "already known" in text or "known transaction" in text:
                return tx.txid
            raise ChainError(str(exc), public="The network refused the payout transaction.",
                             retryable=False) from exc
        except NetError as exc:
            raise ChainError(str(exc)) from exc

    def tx_status(self, tx: PayoutTxView) -> TxStatus:
        receipt = self._q("eth_getTransactionReceipt", tx.txid)
        if receipt:
            ok = _int(receipt.get("status")) == 1
            confs = max(self._tip() - _int(receipt.get("blockNumber")) + 1, 0)
            fee = _int(receipt.get("gasUsed")) * _int(receipt.get("effectiveGasPrice"))
            return TxStatus("confirmed" if ok else "failed", confs,
                            error="" if ok else "the transaction reverted",
                            meta={"network_fee_paid": str(fee)})
        if self._q("eth_getTransactionByHash", tx.txid):
            return TxStatus("pending")
        return TxStatus("unknown")

    # -- readiness / dev -------------------------------------------------------------------
    def check_ready(self) -> list[str]:
        problems = []
        try:
            chain_id = _int(self._q("eth_chainId"))
            if self.network.chain_id and chain_id != self.network.chain_id:
                problems.append(f"{self.network.name} RPC reports chain id {chain_id}, "
                                f"expected {self.network.chain_id}")
            # A contract's decimals never change: verified once per process.
            if self.asset.is_token and not getattr(self, "_decimals_ok", False):
                decimals = abi.decode_uint(self._q("eth_call", {
                    "to": self.asset.contract, "data": "0x" + abi.SEL_DECIMALS}, "latest"))
                if decimals != self.asset.decimals:
                    problems.append(f"{self.asset.id}: contract reports {decimals} decimals, "
                                    f"config says {self.asset.decimals} - refusing to use it")
                else:
                    self._decimals_ok = True
        except ChainError as exc:
            problems.append(f"{self.asset.id}: cannot verify on chain yet ({exc})")
        return problems

    def simulate_deposit(self, address: str, amount: int) -> str:
        if self.fake is None:
            return super().simulate_deposit(address, amount)
        if self.asset.is_token:
            return self.fake.credit_token(self.asset.contract, address, amount)
        return self.fake.credit_native(address, amount)


def build(asset, chains) -> EvmAdapter:
    config = chains.config
    keys = chains.shared("evm-keys", lambda: EvmKeys(chains.vault.seed("evm")))
    fake = None
    if config.MOCK_CHAINS:
        from .fake import FakeEvmNode

        def make_fake():
            node = FakeEvmNode(chains.mock_store, asset.network.id, asset.network.chain_id or 1337,
                               block_seconds=min(asset.network.block_seconds, 1.0))
            # The gas wallet starts funded so token payouts work out of the box.
            if node.balance(keys.gas_address) == 0:
                node.credit_native(keys.gas_address, 1_000 * 10 ** asset.network.native_decimals)
            return node
        fake = rpc = chains.shared(f"evm-rpc:{asset.network.id}", make_fake)
        if asset.is_token:
            fake.register_token(asset.contract, asset.decimals, asset.symbol)
    else:
        rpc = chains.shared(f"evm-rpc:{asset.network.id}",
                            lambda: JsonRpcClient(asset.network.id, asset.network.rpc_urls))
    return EvmAdapter(asset, keys, rpc, fake)
