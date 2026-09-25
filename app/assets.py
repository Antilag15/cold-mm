"""The networks and assets this instance can hold, loaded from config/assets.toml.

Frozen dataclasses: nothing mutates an asset at runtime. The two values an
admin may tune while the site runs - an asset's escrow fee and a network's
confirmation depth - are read through `fee_percent()` / `confirmations()`,
which consult the runtime overrides in app/services/settings.py first.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from .domain.amounts import to_units

FAMILIES = ("litecoin", "evm", "solana")


class AssetConfigError(Exception):
    pass


@dataclass(frozen=True)
class Network:
    id: str
    family: str
    name: str
    native_symbol: str
    native_decimals: int
    block_seconds: float
    poll_seconds: int
    confirmations: int
    explorer_tx: str
    explorer_address: str
    rpc_urls: tuple[str, ...] = ()
    chain_id: int | None = None
    tx_type: str = "eip1559"
    log_range: int = 2000
    min_priority_gwei: float = 0.0
    esplora_url: str = ""
    watch_tokens: tuple[str, ...] = ()
    gas_wallet_min_units: int = 0   # EVM: warn when the gas wallet holds less
    explorer_token: str = ""        # token contract page, "{contract}" placeholder

    def tx_url(self, txid: str) -> str:
        return self.explorer_tx.format(txid=txid) if txid else ""

    def address_url(self, address: str) -> str:
        return self.explorer_address.format(address=address) if address else ""

    def token_url(self, contract: str) -> str:
        return self.explorer_token.format(contract=contract) if contract and self.explorer_token else ""


@dataclass(frozen=True)
class Asset:
    id: str
    network: Network
    symbol: str
    name: str
    kind: str                       # native | token
    decimals: int
    invoice_decimals: int
    coingecko: str = ""
    stable: bool = False
    peg_usd: Decimal | None = None
    network_fee_units: int = 0      # tokens: flat fee per payout, in base units
    min_usd: Decimal | None = None
    contract: str = ""
    enabled: bool = True
    disabled_reason: str = ""
    fee_percent_default: Decimal = Decimal("0")
    order: int = 99
    extra: dict = field(default_factory=dict, compare=False, hash=False)

    @property
    def family(self) -> str:
        return self.network.family

    @property
    def is_token(self) -> bool:
        return self.kind == "token"

    def fmt(self, units: int) -> str:
        """Base units as a display amount: exact, trailing zeros trimmed,
        but stablecoins keep their cents ('250.00')."""
        return _fmt(units, self.decimals, self.invoice_decimals if self.stable else 0)

    @property
    def label(self) -> str:
        """'USDT on Polygon', 'Litecoin' - what a person reads in a picker."""
        if self.is_token:
            return f"{self.symbol} on {self.network.name}"
        return self.name

    def public(self) -> dict:
        """What the browser may know about an asset. No RPC URLs (they can
        carry API keys). Fees are shown as zero when no fee address is set
        for the family, because the escrow then charges none."""
        charged = fees_collected(self.family)
        return {
            "id": self.id, "symbol": self.symbol, "name": self.name,
            "label": self.label, "kind": self.kind, "decimals": self.decimals,
            "network": self.network.id, "network_name": self.network.name,
            "family": self.family, "stable": self.stable,
            "contract": self.contract, "native_symbol": self.network.native_symbol,
            "token_url": self.network.token_url(self.contract) if self.is_token else "",
            "confirmations": confirmations(self.network),
            "fee_percent": str(fee_percent(self)) if charged else "0",
            "network_fee": self.fmt(self.network_fee_units)
                           if self.network_fee_units and charged else "0",
            "min_usd": str(self.min_usd) if self.min_usd else None,
            "block_seconds": self.network.block_seconds,
            "order": self.order,
        }


def _fmt(units: int, decimals: int, min_dp: int = 0) -> str:
    from .domain.amounts import format_units
    return format_units(units, decimals, min_dp)


# ---------------------------------------------------------------- loading --
def _env_key(value: str) -> str:
    return value.upper().replace("-", "_").replace(".", "_")


def _dec(value, what: str) -> Decimal:
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise AssetConfigError(f"{what}: {value!r} is not a number") from None
    if not out.is_finite():
        raise AssetConfigError(f"{what}: {value!r} is not a finite number")
    return out


def _merge(base: dict, mode: str) -> dict:
    """A network/asset table with its mainnet/testnet sub-table applied."""
    merged = {k: v for k, v in base.items() if k not in ("mainnet", "testnet")}
    merged.update(base.get(mode) or {})
    return merged


def load(path: str, mode: str, env=os.environ,
         default_fee_percent: Decimal = Decimal("0"),
         ltc_confirmations: int | None = None) -> dict[str, Asset]:
    """Parse the TOML file for `mode` (mainnet|testnet), apply environment
    overrides, and return {asset_id: Asset} for every asset - disabled ones
    included, so the admin can see why an asset is off."""
    if mode not in ("mainnet", "testnet"):
        raise AssetConfigError(f"NETWORK must be mainnet or testnet, not {mode!r}")
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        raise AssetConfigError(f"asset config not found: {path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise AssetConfigError(f"{path}: {exc}") from None

    networks: dict[str, Network] = {}
    for net_id, raw in (data.get("network") or {}).items():
        spec = _merge(raw, mode)
        family = spec.get("family", "")
        if family not in FAMILIES:
            raise AssetConfigError(f"network {net_id}: unknown family {family!r}")
        key = _env_key(net_id)
        urls = env.get(f"RPC_URLS_{key}")
        rpc_urls = tuple(u.strip() for u in urls.split(",") if u.strip()) if urls \
            else tuple(spec.get("rpc_urls") or ())
        confs = spec.get("confirmations", 1)
        if env.get(f"CONFIRMATIONS_{key}"):
            confs = env[f"CONFIRMATIONS_{key}"]
        elif family == "litecoin" and ltc_confirmations is not None:
            confs = ltc_confirmations
        try:
            confs = max(int(confs), 0)
        except (TypeError, ValueError):
            raise AssetConfigError(f"network {net_id}: confirmations must be a whole number") from None
        esplora = env.get(f"ESPLORA_URL_{key}") or spec.get("esplora_url", "")
        networks[net_id] = Network(
            id=net_id, family=family, name=spec.get("name", net_id.title()),
            native_symbol=spec["native_symbol"],
            native_decimals=int(spec["native_decimals"]),
            block_seconds=float(spec.get("block_seconds", 10)),
            poll_seconds=int(env.get(f"POLL_SECONDS_{key}") or spec.get("poll_seconds", 30)),
            confirmations=confs,
            explorer_tx=spec.get("explorer_tx", ""),
            explorer_address=spec.get("explorer_address", ""),
            explorer_token=spec.get("explorer_token", ""),
            rpc_urls=rpc_urls,
            chain_id=spec.get("chain_id"),
            tx_type=spec.get("tx_type", "eip1559"),
            log_range=int(spec.get("log_range", 2000)),
            min_priority_gwei=float(spec.get("min_priority_gwei", 0)),
            esplora_url=esplora.rstrip("/"),
            watch_tokens=tuple(str(c).lower() for c in spec.get("watch_tokens") or ()),
            gas_wallet_min_units=to_units(_dec(env.get(f"GAS_WALLET_MIN_{key}")
                                               or spec.get("gas_wallet_min") or "0",
                                               f"{net_id} gas_wallet_min"),
                                          int(spec["native_decimals"])),
        )

    assets: dict[str, Asset] = {}
    for asset_id, raw in (data.get("asset") or {}).items():
        spec = _merge(raw, mode)
        net_id = spec.get("network")
        if net_id not in networks:
            raise AssetConfigError(f"asset {asset_id}: unknown network {net_id!r}")
        network = networks[net_id]
        kind = spec.get("kind", "native")
        decimals = int(spec["decimals"])
        if kind == "native" and decimals != network.native_decimals:
            raise AssetConfigError(f"asset {asset_id}: native decimals must be "
                                   f"{network.native_decimals}")
        key = _env_key(asset_id)
        enabled, reason = True, ""
        contract = (env.get(f"CONTRACT_{key}") or spec.get("contract") or "").strip()
        if kind == "token" and not contract:
            enabled, reason = False, f"no {mode} contract configured"
        if network.family == "evm" and not network.rpc_urls:
            enabled, reason = False, "no RPC URL configured"
        flag = env.get(f"ASSET_{key}_ENABLED")
        if flag is not None and flag.strip():
            if flag.strip().lower() in ("0", "false", "no", "off"):
                enabled, reason = False, f"ASSET_{key}_ENABLED=false"

        fee = env.get(f"FEE_PERCENT_{key}") or spec.get("fee_percent")
        fee = _dec(fee, f"{asset_id} fee_percent") if fee not in (None, "") \
            else default_fee_percent
        if not Decimal(0) <= fee <= Decimal(50):
            raise AssetConfigError(f"asset {asset_id}: fee_percent must be 0-50")

        net_fee = env.get(f"NETWORK_FEE_{key}") or spec.get("network_fee") or "0"
        network_fee_units = to_units(_dec(net_fee, f"{asset_id} network_fee"), decimals)

        assets[asset_id] = Asset(
            id=asset_id, network=network, symbol=spec.get("symbol", asset_id),
            name=spec.get("name", asset_id), kind=kind, decimals=decimals,
            invoice_decimals=min(int(spec.get("invoice_decimals", decimals)), decimals),
            coingecko=spec.get("coingecko", ""),
            stable=bool(spec.get("stable", False)),
            peg_usd=_dec(spec["peg_usd"], f"{asset_id} peg_usd") if spec.get("peg_usd") else None,
            network_fee_units=network_fee_units if kind == "token" else 0,
            min_usd=_dec(spec["min_usd"], f"{asset_id} min_usd") if spec.get("min_usd") else None,
            contract=contract, enabled=enabled, disabled_reason=reason,
            fee_percent_default=fee, order=int(spec.get("order", 99)),
        )
    return dict(sorted(assets.items(), key=lambda kv: (kv[1].order, kv[0])))


# ------------------------------------------------------ runtime overrides --
def fee_percent(asset: Asset) -> Decimal:
    from .services import settings
    value = settings.get(f"fee_percent.{asset.id}")
    if value is not None:
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError):
            pass
    return asset.fee_percent_default


def fees_collected(family: str) -> bool:
    """Fees are charged only when there is somewhere to send them."""
    from . import runtime
    config = runtime.config
    return config is None or bool(config.fee_address(family))


def confirmations(network: Network) -> int:
    from .services import settings
    value = settings.get(f"confirmations.{network.id}")
    if value is not None:
        try:
            return max(int(value), 0)
        except (TypeError, ValueError):
            pass
    return network.confirmations
