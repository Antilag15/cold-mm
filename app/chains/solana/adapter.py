"""Solana escrow adapter (native SOL).

Keys      m/44'/501'/<n>'/0' via SLIP-10 ed25519 - the path Phantom and
          Solflare use, so a deal's key imports into any wallet.
Deposits  Received = balance at "confirmed" commitment; funded = balance at
          "finalized" (rooted: cannot be rolled back). The counter shows a
          deposit's confirmations up to 32 (finalized). SPL tokens sent to a
          deal address are flagged as a wrong asset.
Payouts   One transaction with a system transfer per output, paid for by the
          deposit account itself (5000 lamports per signature), sweeping the
          finalized balance to zero - which Solana allows. A destination that
          is a brand-new account must receive at least the rent-exempt
          minimum; smaller payouts are refused up front with a clear reason.
          A signed transaction is only valid until its blockhash expires; if
          it never landed by then it is reported "dropped" and re-planned from
          the balance - it provably can no longer execute.
"""
from __future__ import annotations

import base64

from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.system_program import TransferParams, transfer
from solders.transaction import Transaction

from ...domain.amounts import format_units
from ...domain.fees import PayoutPlanError, plan_payout, without_fee
from ...net import JsonRpcClient, NetError, RpcError
from ..base import (AddressCheck, Balance, ChainAdapter, ChainError, Deposit, DepositState,
                    PayoutJobView, PayoutTxView, PreparedTx, TxStatus)
from ..hd import slip10_ed25519

FINALIZED_DEPTH = 32
SIGNATURE_FEE = 5000
TOKEN_PROGRAMS = ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
                  "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")
PROGRAM_IDS = {"11111111111111111111111111111111", *TOKEN_PROGRAMS,
               "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL",
               "ComputeBudget111111111111111111111111111111",
               "SysvarRent111111111111111111111111111111111",
               "SysvarC1ock11111111111111111111111111111111",
               "Vote111111111111111111111111111111111111111",
               "Stake11111111111111111111111111111111111111"}
VALUE_PURPOSES = ("payout", "fee", "excess")


class SolanaKeys:
    def __init__(self, seed: bytes):
        self.seed = seed
        self._cache: dict[int, Keypair] = {}

    def keypair(self, index: int) -> Keypair:
        index = int(index)
        if not 0 <= index < 0x80000000:
            raise ValueError("derivation index out of range")
        pair = self._cache.get(index)
        if pair is None:
            pair = Keypair.from_seed(slip10_ed25519(self.seed, self.path(index)))
            if len(self._cache) > 4096:
                self._cache.clear()
            self._cache[index] = pair
        return pair

    def address(self, index: int) -> str:
        return str(self.keypair(index).pubkey())

    @staticmethod
    def path(index: int) -> str:
        return f"m/44'/501'/{int(index)}'/0'"


class SolanaAdapter(ChainAdapter):
    family = "solana"

    def __init__(self, asset, keys: SolanaKeys, rpc, fake=None):
        super().__init__(asset)
        self.keys = keys
        self.rpc = rpc
        self.fake = fake

    def _q(self, method: str, *params):
        try:
            return self.rpc.call(method, list(params))
        except RpcError as exc:
            raise ChainError(str(exc), public="The Solana node refused the request.",
                             retryable=False) from exc
        except NetError as exc:
            raise ChainError(str(exc), public="Solana could not be reached. It will be retried.") from exc

    def _balance(self, address: str, commitment: str) -> int:
        result = self._q("getBalance", address, {"commitment": commitment})
        return int((result or {}).get("value", 0) if isinstance(result, dict) else result or 0)

    @property
    def required_confirmations(self) -> int:
        return FINALIZED_DEPTH

    def quick_received(self, address: str) -> int:
        return self._balance(address, "confirmed")

    # -- identity ----------------------------------------------------------------------
    def derive_address(self, index: int) -> str:
        return self.keys.address(index)

    def derivation_path(self, index: int) -> str:
        return self.keys.path(index)

    def export_key(self, index: int) -> str:
        """base58 of the 64-byte secret, the format Phantom imports."""
        return str(self.keys.keypair(index))

    def validate_address(self, address: str) -> AddressCheck:
        text = str(address or "").strip()
        hint = "Use a Solana wallet address (base58, 32-44 characters)."
        if not 32 <= len(text) <= 44:
            return AddressCheck(False, message=f"That is not a Solana address. {hint}")
        try:
            key = Pubkey.from_string(text)
        except (ValueError, TypeError):
            return AddressCheck(False, message=f"That is not a valid Solana address. {hint}")
        if text in PROGRAM_IDS:
            return AddressCheck(False, message="That is a Solana program id, not a wallet.")
        if not key.is_on_curve():
            return AddressCheck(False, message="That address is a program-derived account, which "
                                               "cannot hold SOL for you. Use your wallet address.")
        return AddressCheck(True, str(key), "Solana address")

    # -- deposits --------------------------------------------------------------------------
    def check_deposits(self, address: str, target: int, cursor: dict,
                       since: float | None = None) -> DepositState:
        cursor = dict(cursor or {})
        received = self._balance(address, "confirmed")
        finalized = self._balance(address, "finalized")
        known: dict = dict(cursor.get("txs") or {})
        sigs = self._q("getSignaturesForAddress", address,
                       {"limit": 25, "commitment": "confirmed"}) or []
        for entry in sigs:
            sig = entry.get("signature")
            if not sig or sig in known or entry.get("err"):
                continue
            known[sig] = {"amount": self._incoming(sig, address), "slot": entry.get("slot")}
        incoming = [sig for sig, info in known.items() if info.get("amount", 0) > 0]
        depths = self._depths(incoming)
        deposits = [Deposit(ref=sig, txid=sig, amount=known[sig]["amount"], block=known[sig]["slot"],
                            confirmations=depths.get(sig, 0)) for sig in incoming
                    if depths.get(sig) is not None]
        depth, total = 0, 0
        for dep in sorted(deposits, key=lambda d: -d.confirmations):
            total += dep.amount
            depth = dep.confirmations
            if total >= target > 0:
                break
        if finalized >= target > 0:
            depth = FINALIZED_DEPTH
        cursor["txs"] = dict(list(known.items())[-60:])
        return DepositState(received=received, confirmed=finalized, confirmations=depth,
                            required=FINALIZED_DEPTH, deposits=deposits,
                            wrong=self._wrong_tokens(address), cursor=cursor)

    def _incoming(self, sig: str, address: str) -> int:
        tx = self._q("getTransaction", sig, {"encoding": "json", "commitment": "confirmed",
                                             "maxSupportedTransactionVersion": 0})
        if not tx or (tx.get("meta") or {}).get("err"):
            return 0
        keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
        keys = [k if isinstance(k, str) else k.get("pubkey") for k in keys]
        if address not in keys:
            return 0
        i = keys.index(address)
        meta = tx["meta"]
        return int(meta["postBalances"][i]) - int(meta["preBalances"][i])

    def _depths(self, sigs: list[str]) -> dict:
        if not sigs:
            return {}
        result = self._q("getSignatureStatuses", sigs, {"searchTransactionHistory": True}) or {}
        out = {}
        for sig, status in zip(sigs, result.get("value") or []):
            if status is None or status.get("err"):
                out[sig] = None if status is None else 0
                continue
            if status.get("confirmationStatus") == "finalized" or status.get("confirmations") is None:
                out[sig] = FINALIZED_DEPTH
            else:
                out[sig] = min(int(status["confirmations"]) + 1, FINALIZED_DEPTH - 1)
        return out

    def _wrong_tokens(self, address: str) -> list[Deposit]:
        wrong = []
        for program in TOKEN_PROGRAMS:
            try:
                result = self._q("getTokenAccountsByOwner", address, {"programId": program},
                                 {"encoding": "jsonParsed", "commitment": "confirmed"}) or {}
            except ChainError:
                continue
            for account in result.get("value") or []:
                info = (((account.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
                amount = int(((info.get("tokenAmount") or {}).get("amount")) or 0)
                if amount > 0:
                    mint = info.get("mint", "")
                    wrong.append(Deposit(ref=f"spl:{mint}", txid="", amount=amount, confirmations=0,
                                         wrong_asset=True, token=mint, symbol=f"SPL {mint[:4]}…"))
        return wrong

    def get_balance(self, address: str) -> Balance:
        return Balance(self._balance(address, "confirmed"), self._balance(address, "finalized"))

    def confirmations(self, txid: str) -> int:
        return self._depths([txid]).get(txid) or 0

    # -- payouts --------------------------------------------------------------------------
    def estimate_fee(self, outputs: int = 1) -> int:
        return SIGNATURE_FEE

    def settle_confirmations(self) -> int:
        return 1

    def _rent_minimum(self) -> int:
        try:
            return int(self._q("getMinimumBalanceForRentExemption", 0))
        except (ChainError, TypeError, ValueError):
            return 890_880

    def _message(self, payer: Pubkey, outputs, blockhash: Hash) -> Message:
        instructions = [transfer(TransferParams(from_pubkey=payer, to_pubkey=Pubkey.from_string(to),
                                                lamports=int(amount)))
                        for _, to, amount in outputs]
        return Message.new_with_blockhash(instructions, payer, blockhash)

    def next_payout_txs(self, job: PayoutJobView) -> list[PreparedTx] | None:
        if any(t.purpose in VALUE_PURPOSES and t.status == "confirmed" for t in job.live()):
            return None
        sender = job.from_address
        spendable = min(self._balance(sender, "finalized"), self._balance(sender, "confirmed"))
        if spendable <= 0:
            if self._balance(sender, "confirmed") > 0:
                return []
            raise ChainError("no funds at the escrow address", retryable=False,
                             public="There are no funds at the escrow address.")
        try:
            lines = plan_payout(job.spec, spendable)
        except PayoutPlanError as exc:
            raise ChainError(str(exc), public=str(exc), retryable=False) from None
        rent = self._rent_minimum()
        payer = self.keys.keypair(job.from_index)
        latest = self._q("getLatestBlockhash", {"commitment": "confirmed"}) or {}
        value = latest.get("value", latest)
        blockhash = Hash.from_string(value["blockhash"])
        last_valid = int(value["lastValidBlockHeight"])
        for attempt in (lines, without_fee(lines)):
            fixed = [(line.label, line.address, line.amount) for line in attempt if line.amount is not None]
            recipient = next(line for line in attempt if line.label == "recipient")
            fee = SIGNATURE_FEE
            remainder = spendable - sum(amount for _, _, amount in fixed) - fee
            outputs = fixed + [("recipient", recipient.address, remainder)]
            problem = self._rent_problem(outputs, rent)
            if remainder > job.spec.dust_units and not problem:
                break
            if problem and problem[0] != "fee":
                raise ChainError(problem[1], public=problem[1], retryable=False)
        else:
            raise ChainError("balance too small", retryable=False,
                             public="The balance is too small to cover the network fee.")
        message = self._message(payer.pubkey(), outputs, blockhash)
        try:
            quoted = self._q("getFeeForMessage", base64.b64encode(bytes(message)).decode(),
                             {"commitment": "confirmed"}) or {}
            fee_now = int((quoted.get("value") if isinstance(quoted, dict) else quoted) or fee)
        except ChainError:
            fee_now = fee
        if fee_now != fee:
            remainder = spendable - sum(amount for _, _, amount in fixed) - fee_now
            outputs = fixed + [("recipient", recipient.address, remainder)]
            message = self._message(payer.pubkey(), outputs, blockhash)
        tx = Transaction([payer], message, blockhash)
        return [PreparedTx(purpose="payout", txid=str(tx.signatures[0]),
                           raw=base64.b64encode(bytes(tx)).decode(), from_address=sender,
                           meta={"amounts": {label: str(amount) for label, _, amount in outputs},
                                 "network_fee": str(fee_now), "last_valid": last_valid})]

    def _rent_problem(self, outputs, rent: int):
        """Solana refuses to create an account below the rent-exempt minimum."""
        for label, address, amount in outputs:
            if amount >= rent:
                continue
            if self._balance(address, "confirmed") == 0:
                need = format_units(rent, 9)
                return label, (f"This address is a new Solana account, and Solana requires at "
                               f"least {need} SOL to open one - the payout is smaller. Use an "
                               f"address that already holds some SOL.")
        return None

    def broadcast(self, tx: PayoutTxView) -> str:
        try:
            return str(self.rpc.call("sendTransaction", [tx.raw, {
                "encoding": "base64", "preflightCommitment": "confirmed", "maxRetries": 5}]))
        except RpcError as exc:
            text = str(exc).lower()
            if "already processed" in text or "already been processed" in text:
                return tx.txid
            if "blockhash not found" in text:
                # Retry later: once the blockhash has expired the executor sees
                # the transaction as dropped and plans a fresh one.
                raise ChainError(str(exc), public="Solana was busy; the payout will be retried.",
                                 retryable=True) from exc
            raise ChainError(str(exc), public="The network refused the payout transaction.",
                             retryable=False) from exc
        except NetError as exc:
            raise ChainError(str(exc)) from exc

    def tx_status(self, tx: PayoutTxView) -> TxStatus:
        result = self._q("getSignatureStatuses", [tx.txid], {"searchTransactionHistory": True}) or {}
        status = (result.get("value") or [None])[0]
        if status is None:
            height = int(self._q("getBlockHeight", {"commitment": "confirmed"}) or 0)
            if height > int(tx.meta.get("last_valid") or 0) > 0:
                return TxStatus("dropped")
            return TxStatus("unknown")
        if status.get("err"):
            return TxStatus("failed", error=str(status["err"])[:200])
        level = status.get("confirmationStatus")
        if level in ("confirmed", "finalized"):
            depth = FINALIZED_DEPTH if level == "finalized" else int(status.get("confirmations") or 1)
            return TxStatus("confirmed", depth, meta={"network_fee_paid": tx.meta.get("network_fee", "0")})
        return TxStatus("pending")

    # -- readiness / dev ----------------------------------------------------------------------
    def check_ready(self) -> list[str]:
        try:
            self._q("getLatestBlockhash", {"commitment": "confirmed"})
        except ChainError as exc:
            return [f"{self.asset.id}: Solana RPC not reachable ({exc})"]
        return []

    def simulate_deposit(self, address: str, amount: int) -> str:
        if self.fake is None:
            return super().simulate_deposit(address, amount)
        return self.fake.credit(address, amount)


def build(asset, chains) -> SolanaAdapter:
    keys = chains.shared("solana-keys", lambda: SolanaKeys(chains.vault.seed("solana")))
    fake = None
    if chains.config.MOCK_CHAINS:
        from .fake import FakeSolanaNode
        fake = rpc = chains.shared("solana-rpc", lambda: FakeSolanaNode(chains.mock_store))
    else:
        rpc = chains.shared("solana-rpc", lambda: JsonRpcClient("solana", asset.network.rpc_urls))
    return SolanaAdapter(asset, keys, rpc, fake)
