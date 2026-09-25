"""Litecoin escrow adapter.

Deposit addresses are P2PKH at m/44'/2'/<LTC_ACCOUNT>'/0/<n> (coin type 1 on
testnet) - unchanged from the single-coin release, so every existing deal's
address and key are exactly where they were.

A payout is one transaction sweeping every *confirmed* UTXO at the deal
address: the fee and any returned overpayment as fixed outputs, the rest to
the recipient minus the network fee. A signed Litecoin transaction spending
coins only we can sign cannot fail on chain, so the payout counts as sent once
a node has accepted it.
"""
from __future__ import annotations

from ...domain.fees import PayoutPlanError, plan_payout, without_fee
from ..base import (AddressCheck, Balance, ChainAdapter, ChainError, Deposit, DepositState,
                    PayoutJobView, PayoutTxView, PreparedTx, TxStatus)
from ..hd import ExtendedKey
from .keys import NETWORKS, node_address, node_wif, to_xpub
from .tx import DUST_LITOSHI, TxError, create_sweep_transaction, estimate_fee, validate_address


class LitecoinAdapter(ChainAdapter):
    family = "litecoin"

    def __init__(self, asset, seed: bytes, account: int, provider, fee_rate: int, mode: str):
        super().__init__(asset)
        self.net = NETWORKS[mode]
        self.provider = provider
        self.fee_rate = fee_rate
        self.account_path = f"m/44'/{self.net.coin_type}'/{account}'"
        self._account = ExtendedKey.from_seed(seed).derive_path(self.account_path)
        self._nodes: dict[int, ExtendedKey] = {}

    # -- keys ------------------------------------------------------------------
    def _node(self, index: int) -> ExtendedKey:
        index = int(index)
        if not 0 <= index < 0x80000000:
            raise ChainError("derivation index out of range", retryable=False)
        node = self._nodes.get(index)
        if node is None:
            if len(self._nodes) > 2048:
                self._nodes.clear()
            node = self._nodes[index] = self._account.derive_path(f"0/{index}")
        return node

    def derive_address(self, index: int) -> str:
        return node_address(self._node(index), self.net)

    def derivation_path(self, index: int) -> str:
        return f"{self.account_path}/0/{int(index)}"

    def xpub(self) -> str:
        return to_xpub(self._account, self.net)

    def private_key_hex(self, index: int) -> str:
        return self._node(index).key.hex()

    def export_key(self, index: int) -> str:
        return node_wif(self._node(index), self.net)

    def validate_address(self, address: str) -> AddressCheck:
        try:
            info = validate_address(str(address or ""), self.net)
        except TxError as exc:
            return AddressCheck(False, message=f"{exc} Make sure it is a Litecoin "
                                               f"{self.net.name} address (L…, M… or ltc1…).")
        return AddressCheck(True, info["address"], info["type"])

    # -- deposits --------------------------------------------------------------
    def _utxos(self, address: str) -> list:
        return self.provider.get_address(address)["utxos"]

    def check_deposits(self, address: str, target: int, cursor: dict,
                       since: float | None = None) -> DepositState:
        utxos = self._utxos(address)
        required = self.required_confirmations
        # Confirmations of the funds that make up the invoice, deepest first:
        # dust sent later cannot drag the count back down (audit B2).
        depth, total = None, 0
        for utxo in sorted(utxos, key=lambda u: -u.confirmations):
            total += utxo.value
            if total >= target > 0:
                depth = utxo.confirmations
                break
        if depth is None:
            depth = min((u.confirmations for u in utxos), default=0)
        return DepositState(
            received=sum(u.value for u in utxos),
            confirmed=sum(u.value for u in utxos if u.confirmations >= required),
            confirmations=depth, required=required,
            deposits=[Deposit(ref=u.key, txid=u.txid, amount=u.value,
                              confirmations=u.confirmations) for u in utxos],
            cursor=cursor)

    def get_balance(self, address: str) -> Balance:
        utxos = self._utxos(address)
        required = max(self.required_confirmations, 1)
        return Balance(total=sum(u.value for u in utxos),
                       confirmed=sum(u.value for u in utxos if u.confirmations >= required))

    def confirmations(self, txid: str) -> int:
        return self.provider.tx_confirmations(txid) or 0

    # -- payouts ----------------------------------------------------------------
    def estimate_fee(self, outputs: int = 1) -> int:
        return estimate_fee(1, outputs + 1, self.fee_rate)

    def dust_units(self) -> int:
        return DUST_LITOSHI

    def settle_confirmations(self) -> int:
        return 0

    def next_payout_txs(self, job: PayoutJobView) -> list[PreparedTx] | None:
        if job.confirmed("payout"):
            return None
        utxos = self._utxos(job.from_address)
        # Only coins with the full confirmation depth are ever paid out
        # (audit B8): an unconfirmed deposit can still vanish.
        required = max(self.required_confirmations, 1)
        spendable = [u for u in utxos if u.confirmations >= required]
        if not spendable:
            if utxos:
                return []                    # funds are there but still confirming
            raise ChainError("no funds at the escrow address", retryable=False,
                             public="There are no funds at the escrow address.")
        balance = sum(u.value for u in spendable)
        try:
            lines = plan_payout(job.spec, balance)
        except PayoutPlanError as exc:
            raise ChainError(str(exc), public=str(exc), retryable=False) from None
        signed = None
        for attempt in (lines, without_fee(lines)):
            fixed = [(line.address, line.amount) for line in attempt if line.amount is not None]
            try:
                signed = create_sweep_transaction(
                    utxos=spendable, privkey_hex=self.private_key_hex(job.from_index),
                    destination=job.spec.recipient, network=self.net,
                    fee_rate=self.fee_rate, extra_outputs=fixed)
                lines = attempt
                break
            except TxError as exc:
                error = exc
                if attempt is not lines or not any(line.label == "fee" for line in lines):
                    break
        if signed is None:
            raise ChainError(str(error), public="The balance is too small to cover the "
                                                "network fee.", retryable=False)
        amounts = {line.label: line.amount for line in lines if line.amount is not None}
        amounts["recipient"] = signed["sent"]
        return [PreparedTx(purpose="payout", txid=signed["txid"], raw=signed["raw_hex"],
                           from_address=job.from_address,
                           meta={"amounts": {k: str(v) for k, v in amounts.items()},
                                 "network_fee": str(signed["fee"]),
                                 "inputs": signed["inputs"], "balance": str(balance)})]

    def broadcast(self, tx: PayoutTxView) -> str:
        return self.provider.broadcast(tx.raw)

    def tx_status(self, tx: PayoutTxView) -> TxStatus:
        confs = self.provider.tx_confirmations(tx.txid)
        if confs is None:
            return TxStatus("unknown")
        return TxStatus("confirmed" if confs >= 1 else "pending", confs)

    # -- dev -----------------------------------------------------------------------
    def simulate_deposit(self, address: str, amount: int) -> str:
        if not hasattr(self.provider, "credit"):
            return super().simulate_deposit(address, amount)
        return self.provider.credit(address, amount)
