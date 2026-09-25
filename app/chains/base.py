"""The one interface every chain implements.

    derive_address(index)          generateAddress - the deal's deposit address
    validate_address(address)      validateAddress - payout addresses, per network
    check_deposits(address, ...)   watchDeposits   - what has arrived, how deep
    confirmations(txid)            getConfirmations
    get_balance(address)           getBalance
    estimate_fee(...)              estimateFee     - network fee in asset units
    next_payout_txs(job)           send, in steps  - sign the next transaction(s)
    broadcast(tx) / tx_status(tx)                  - push and follow them

Adding a coin on an existing chain family is a config entry. Adding a family
is one new adapter implementing this class plus a line in registry.py.

Payouts are deliberately step-wise. The payout executor (services/payouts.py)
asks the adapter for the next signed transaction(s), stores them, and only
then broadcasts. A crash anywhere resumes by re-broadcasting the stored bytes,
never by signing a second, different payment. Multi-transaction payouts - a
gas top-up followed by token transfers - are just several steps.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from ..assets import Asset, confirmations as required_confirmations
from ..domain.fees import PayoutSpec


class ChainError(Exception):
    """A chain could not be read or written. Safe to show `public` to users."""

    def __init__(self, message: str, public: str = "", retryable: bool = True,
                 alert: bool = False):
        super().__init__(message)
        self.public = public or "The blockchain could not be reached. It will be retried."
        self.retryable = retryable
        # Something a person must fix (fund the gas wallet...): tell the
        # moderators straight away instead of after the retries run out.
        self.alert = alert


@dataclass(frozen=True)
class AddressCheck:
    ok: bool
    address: str = ""               # normalised form to store and pay
    kind: str = ""                  # "SegWit", "EOA", ...
    message: str = ""               # why it was refused


@dataclass
class Deposit:
    ref: str                        # unique per address: txid:vout, txid:log, txid
    txid: str
    amount: int
    confirmations: int
    block: int | None = None
    wrong_asset: bool = False
    token: str = ""                 # contract / mint of a wrong asset
    symbol: str = ""
    asset: str = ""                 # the asset/network it was seen on, if not the deal's own


@dataclass
class DepositState:
    received: int                   # correct asset, confirmed or not
    confirmed: int                  # correct asset with >= required confirmations
    confirmations: int              # depth of the funds that make up the target
    required: int
    deposits: list[Deposit] = field(default_factory=list)
    wrong: list[Deposit] = field(default_factory=list)
    cursor: dict = field(default_factory=dict)      # adapter scan position, stored on the deal
    tip: int | None = None

    @property
    def txid(self) -> str:
        """The deposit to show first: the largest real one."""
        best = max(self.deposits, key=lambda d: (d.amount, d.confirmations), default=None)
        return best.txid if best else ""


@dataclass(frozen=True)
class Balance:
    total: int                      # including unconfirmed
    confirmed: int


@dataclass
class PreparedTx:
    """A signed transaction, stored before it is broadcast."""
    purpose: str                    # payout | topup | fee | excess
    txid: str
    raw: str                        # hex (LTC/EVM) or base64 (Solana)
    from_address: str
    nonce: int | None = None
    meta: dict = field(default_factory=dict)


@dataclass(frozen=True)
class TxStatus:
    state: str                      # pending | confirmed | failed | dropped | unknown
    confirmations: int = 0
    error: str = ""
    meta: dict = field(default_factory=dict)    # merged into the stored tx (actual fee...)


@dataclass
class PayoutTxView:
    seq: int
    purpose: str
    txid: str
    raw: str
    status: str                     # signed | broadcast | confirmed | failed | dropped | replaced
    confirmations: int
    nonce: int | None
    meta: dict
    created_at: float


@dataclass
class PayoutJobView:
    id: int
    kind: str
    from_index: int
    from_address: str
    spec: PayoutSpec
    txs: list[PayoutTxView]

    def live(self) -> list[PayoutTxView]:
        return [t for t in self.txs if t.status not in ("replaced", "dropped")]

    def confirmed(self, purpose: str | None = None) -> list[PayoutTxView]:
        return [t for t in self.live() if t.status == "confirmed"
                and (purpose is None or t.purpose == purpose)]


class ChainAdapter(ABC):
    family = "base"

    def __init__(self, asset: Asset):
        self.asset = asset
        self.network = asset.network

    # -- identity ------------------------------------------------------------
    @abstractmethod
    def derive_address(self, index: int) -> str: ...

    @abstractmethod
    def validate_address(self, address: str) -> AddressCheck: ...

    def derivation_path(self, index: int) -> str:
        return ""

    # -- deposits ------------------------------------------------------------
    @property
    def required_confirmations(self) -> int:
        return required_confirmations(self.network)

    @abstractmethod
    def check_deposits(self, address: str, target: int, cursor: dict,
                       since: float | None = None) -> DepositState:
        """What the correct asset has delivered to `address`, how deep the
        funds that reach `target` are, and any wrong-asset deposits."""

    def quick_received(self, address: str) -> int | None:
        """One cheap request: how much of this asset is at `address`, counting
        what is not yet confirmed where the chain shows it. The watcher uses it
        while an invoice is still empty, instead of the full scan. None means
        this chain has no cheaper call than check_deposits itself."""
        return None

    @abstractmethod
    def get_balance(self, address: str) -> Balance: ...

    @abstractmethod
    def confirmations(self, txid: str) -> int: ...

    # -- payouts ---------------------------------------------------------------
    @abstractmethod
    def estimate_fee(self, outputs: int = 1) -> int:
        """Network fee for a typical payout with `outputs` recipients, in the
        asset's base units (0 for tokens, whose gas the gas wallet pays)."""

    @abstractmethod
    def next_payout_txs(self, job: PayoutJobView) -> list[PreparedTx] | None:
        """Signed transaction(s) for the next step, [] to wait, None when the
        job is complete."""

    @abstractmethod
    def broadcast(self, tx: PayoutTxView) -> str: ...

    @abstractmethod
    def tx_status(self, tx: PayoutTxView) -> TxStatus: ...

    def settle_confirmations(self) -> int:
        """Confirmations a payout transaction needs before the step counts
        as done. 1 by default: an EVM or Solana transaction can still fail."""
        return 1

    def dust_units(self) -> int:
        return 0

    # -- explorer --------------------------------------------------------------
    def tx_url(self, txid: str) -> str:
        return self.network.tx_url(txid)

    def address_url(self, address: str) -> str:
        return self.network.address_url(address)

    # -- dev -------------------------------------------------------------------
    def simulate_deposit(self, address: str, amount: int) -> str:
        raise ChainError("simulation is only available on the mock chains", retryable=False)

    def check_ready(self) -> list[str]:
        """Startup self-check (token decimals on chain, RPC reachable...).
        Returns problems; an empty list means ready."""
        return []
