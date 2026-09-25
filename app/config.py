"""Configuration, loaded from the environment / .env file.

Every setting is documented in .env.example. Settings that existed before the
multi-coin release keep working under their old names (WALLET_MNEMONIC,
CHAIN_PROVIDER, REQUIRED_CONFIRMATIONS, PLATFORM_FEE_ADDRESS, ...), so an
existing .env needs no edits.

Secrets never live on this object as plain attributes a template could reach:
they are held in `_secrets` and read through `secret()`. Templates get
`public()` instead.
"""
from __future__ import annotations

import os
import re
import secrets
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from . import assets as asset_config
from . import seedcrypt

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SECRET_NAMES = ("SECRET_KEY", "LTC_MNEMONIC", "LTC_PASSPHRASE", "LTC_SEED_HEX",
                "EVM_MNEMONIC", "EVM_PASSPHRASE", "SOLANA_MNEMONIC",
                "SOLANA_PASSPHRASE", "SMTP_PASS", "BLOCKCYPHER_TOKEN",
                "BLOCKCHAIR_KEY", "SEED_ENCRYPTION_KEY")
# Old name -> new name. The old one is read when the new one is unset.
LEGACY = {"LTC_MNEMONIC": "WALLET_MNEMONIC", "LTC_PASSPHRASE": "WALLET_PASSPHRASE",
          "LTC_SEED_HEX": "WALLET_SEED_HEX"}
# Settings that no longer do anything, and what replaced them.
OBSOLETE = {
    "SCAN_WINDOW_SECONDS": "open invoices are watched continuously (PAYMENT_WINDOW_MINUTES)",
    "SCAN_POLL_SECONDS": "POLL_SECONDS_<NETWORK> or poll_seconds in config/assets.toml",
    "SCAN_MAX_PER_HOUR": "the watcher's own per-network pacing",
}


class ConfigError(Exception):
    pass


def parse_env_file(path: str) -> dict:
    """KEY=value lines, with the quoting and comment rules documented in
    .env.example."""
    values: dict[str, str] = {}
    if not os.path.exists(path):
        return values
    # utf-8-sig: Notepad saves with a byte-order mark, which would otherwise
    # glue itself to the first key and silently drop that setting.
    with open(path, "r", encoding="utf-8-sig") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if key.startswith("export "):
                key = key[7:].strip()
            value = value.strip()
            if value[:1] in ("'", '"') and value[-1:] == value[:1] and len(value) > 1:
                value = value[1:-1]                 # quoted: keep it verbatim
            elif value.startswith("#"):
                value = ""                          # the value is only a comment
            else:
                # Unquoted: drop a trailing ` # comment` (but not a bare '#'
                # inside a password, which has no space before it).
                value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
            values[key] = value
    return values


def load_dotenv(path: str | None = None) -> None:
    """Real environment variables win over the file."""
    path = path or os.environ.get("ENV_FILE") or os.path.join(BASE_DIR, ".env")
    for key, value in parse_env_file(path).items():
        os.environ.setdefault(key, value)


def data_dir() -> str:
    """DATA_DIR without building a whole Config (no assets, no seeds) - for
    tools and health checks that only need the database's location."""
    load_dotenv()
    return (os.environ.get("DATA_DIR") or "").strip() or os.path.join(BASE_DIR, "data")


def _raw(name: str) -> str | None:
    value = os.environ.get(name)
    return value if value is not None and value.strip() != "" else None


def _str(name: str, default: str = "") -> str:
    value = _raw(name)
    return value.strip() if value is not None else default


def _bool(name: str, default: bool = False) -> bool:
    raw = _raw(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int, low: int | None = None, high: int | None = None) -> int:
    try:
        value = int(_raw(name) or default)
    except (TypeError, ValueError):
        value = default
    if low is not None:
        value = max(value, low)
    if high is not None:
        value = min(value, high)
    return value


def _dec(name: str, default: str, low: str | None = None, high: str | None = None) -> Decimal:
    try:
        value = Decimal(_raw(name) or default)
        if not value.is_finite():
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        value = Decimal(default)
    if low is not None:
        value = max(value, Decimal(low))
    if high is not None:
        value = min(value, Decimal(high))
    return value


def _list(name: str, default: str = "") -> list[str]:
    return [item.strip().lower() for item in
            (_raw(name) or default).split(",") if item.strip()]


class Config:
    def __init__(self, env_file: str | None = None):
        load_dotenv(env_file)
        self._secrets: dict[str, str] = {}
        self.warnings: list[str] = [f"{name} is no longer used - {instead}; remove it from .env"
                                    for name, instead in OBSOLETE.items() if _raw(name)]

        self.BASE_DIR = BASE_DIR
        self.APP_ENV = _str("APP_ENV", "development").lower()
        if self.APP_ENV not in ("development", "production", "test"):
            raise ConfigError("APP_ENV must be development, production or test")
        self.IS_PRODUCTION = self.APP_ENV == "production"
        self.DATA_DIR = _str("DATA_DIR", os.path.join(BASE_DIR, "data"))
        os.makedirs(self.DATA_DIR, exist_ok=True)

        # --- site -----------------------------------------------------------
        self.SITE_NAME = _str("SITE_NAME", "Cold MM")
        self.SITE_TAGLINE = _str("SITE_TAGLINE", "Automated crypto escrow")
        self.SITE_SLUG = re.sub(r"[^a-z0-9]+", "-", self.SITE_NAME.lower()).strip("-") or "escrow"
        self.HOST = _str("HOST", "127.0.0.1")
        self.PORT = _int("PORT", 5000, low=1)
        self.BASE_URL = _str("BASE_URL", f"http://127.0.0.1:{self.PORT}").rstrip("/")
        self.WEB_THREADS = _int("WEB_THREADS", 48, low=4)
        self.SESSION_DAYS = _int("SESSION_DAYS", 14, low=1)
        # How many reverse proxies sit in front of the app. 0 = trust nothing
        # the client says about its own IP; 1 behind Caddy/nginx.
        self.TRUSTED_PROXIES = _int("TRUSTED_PROXIES", 0, low=0, high=5)
        self.SECURE_COOKIES = self.BASE_URL.startswith("https://")

        # --- chains ---------------------------------------------------------
        self.NETWORK = _str("NETWORK", "mainnet").lower()
        legacy_provider = _str("CHAIN_PROVIDER", "").lower()
        self.MOCK_CHAINS = _bool("MOCK_CHAINS", legacy_provider in ("", "mock"))
        # "Simulate payment" and friends: only ever with the mock chains.
        self.DEV_MODE = self.MOCK_CHAINS and not self.IS_PRODUCTION
        self.MOCK_BLOCK_SECONDS = _int("MOCK_BLOCK_SECONDS", 15, low=1)
        providers = _list("LTC_PROVIDERS")
        if not providers:
            # Old .env files named one provider (CHAIN_PROVIDER) and a fallback.
            # litecoinspace.org's esplora is free with no quota, so it always
            # leads; the named ones become fallbacks, used only if it fails.
            legacy = [p for p in [legacy_provider, *_list("CHAIN_FALLBACK", "blockcypher,blockchair")]
                      if p and p not in ("mock", "esplora")]
            providers = ["esplora", *dict.fromkeys(legacy)]
        self.LTC_PROVIDERS = providers
        self.LTC_FEE_RATE = _int("LTC_FEE_RATE", _int("FEE_RATE_LITOSHI_PER_VBYTE", 15), low=1)
        self.LTC_ACCOUNT = _int("LTC_ACCOUNT", _int("DERIVATION_ACCOUNT", 0, low=0), low=0)
        self.WALLET_EXPOSE_KEYS = _bool("WALLET_EXPOSE_KEYS", False)
        ltc_confs = _raw("REQUIRED_CONFIRMATIONS")
        self.ASSETS_FILE = _str("ASSETS_FILE", os.path.join(BASE_DIR, "config", "assets.toml"))

        # --- fees and limits --------------------------------------------------
        self.DEFAULT_FEE_PERCENT = _dec("PLATFORM_FEE_PERCENT", "0", low="0", high="50")
        self.FEE_ADDRESSES = {
            "litecoin": _str("LTC_FEE_ADDRESS", _str("PLATFORM_FEE_ADDRESS")),
            "evm": _str("EVM_FEE_ADDRESS"),
            "solana": _str("SOLANA_FEE_ADDRESS"),
        }
        self.UNDERPAY_TOLERANCE_PERCENT = _dec("UNDERPAY_TOLERANCE_PERCENT", "0", "0", "10")
        self.OVERPAY_TOLERANCE_PERCENT = _dec("OVERPAY_TOLERANCE_PERCENT", "0.5", "0", "10")
        self.MIN_DEAL_USD = _dec("MIN_DEAL_USD", "1", low="0.01")
        self.MAX_DEAL_USD = _dec("MAX_DEAL_USD", "10000", low=str(self.MIN_DEAL_USD))
        self.MAX_OPEN_DEALS = _int("MAX_OPEN_DEALS", 10, low=1)
        # An invoice's quote is good for this long; after it, an unpaid deal
        # expires (its address stays watched for late payments).
        self.PAYMENT_WINDOW_MINUTES = _int("PAYMENT_WINDOW_MINUTES", 30, low=5)
        # A ticket still being set up expires after this much inactivity.
        self.TICKET_IDLE_MINUTES = _int("TICKET_IDLE_MINUTES", 60, low=5)
        self.LATE_PAYMENT_WATCH_HOURS = _int("LATE_PAYMENT_WATCH_HOURS", 72, low=1)
        self.PRICE_MAX_AGE_SECONDS = _int("PRICE_MAX_AGE_SECONDS", 900, low=60)
        self.PRICE_FALLBACKS = {}
        for symbol in ("LTC", "ETH", "SOL", "USDT", "USDC", "POL", "BNB"):
            value = _dec(f"PRICE_FALLBACK_{symbol}",
                         _str("LTC_PRICE_FALLBACK", "0") if symbol == "LTC" else "0", low="0")
            if value > 0:
                self.PRICE_FALLBACKS[symbol] = value

        # --- mail -----------------------------------------------------------
        self.SMTP_HOST = _str("SMTP_HOST")
        self.SMTP_PORT = _int("SMTP_PORT", 587, low=1)
        self.SMTP_USER = _str("SMTP_USER")
        self.SMTP_TLS = _bool("SMTP_TLS", True)
        self.SMTP_SSL = _bool("SMTP_SSL", False)
        self.MAIL_FROM = _str("MAIL_FROM", f"{self.SITE_NAME} <no-reply@localhost>")
        self.MAIL_CONFIGURED = bool(self.SMTP_HOST)
        # Showing a sign-in code on the page is how you test locally without
        # SMTP. It is impossible anywhere real coins move (audit finding S1).
        self.DEV_SHOW_CODES = self.DEV_MODE and _bool("DEV_SHOW_CODES", not self.MAIL_CONFIGURED)
        self.LOGIN_CODE_TTL_MINUTES = _int("LOGIN_CODE_TTL_MINUTES", 15, low=1, high=60)

        # --- chat / uploads / live updates ------------------------------------
        self.UPLOAD_MAX_MB = float(_dec("UPLOAD_MAX_MB", "8", low="0.1", high="50"))
        self.UPLOAD_MAX_FILES = _int("UPLOAD_MAX_FILES", 4, low=1, high=10)
        self.UPLOAD_ALLOWED = [e.lstrip(".") for e in _list(
            "UPLOAD_ALLOWED", "png,jpg,jpeg,webp,gif,pdf,txt,log")]
        self.UPLOADS_DIR = _str("UPLOADS_DIR", os.path.join(self.DATA_DIR, "uploads"))
        self.SSE_ENABLED = _bool("SSE_ENABLED", True)
        self.SSE_TIMEOUT_SECONDS = _int("SSE_TIMEOUT_SECONDS", 300, low=30)
        self.SSE_MAX_STREAMS = _int("SSE_MAX_STREAMS", max(self.WEB_THREADS // 2, 4), low=1)
        self.SSE_MAX_PER_USER = _int("SSE_MAX_PER_USER", 4, low=1)

        # --- worker ---------------------------------------------------------
        self.RUN_WORKER_IN_PROCESS = _bool("RUN_WORKER_IN_PROCESS", not self.IS_PRODUCTION)
        self.WORKER_THREADS = _int("WORKER_THREADS", 6, low=1, high=32)

        # --- people / logging -------------------------------------------------
        self.DEAL_PREFIX = re.sub(r"[^A-Za-z0-9]", "", _str("DEAL_PREFIX", "CMM"))[:8] or "CMM"
        self.ADMIN_EMAILS = _list("ADMIN_EMAILS")
        self.MOD_ALERT_EMAILS = _list("MOD_ALERT_EMAILS") or self.ADMIN_EMAILS
        self.LOG_FORMAT = _str("LOG_FORMAT", "json" if self.IS_PRODUCTION else "pretty").lower()
        self.LOG_LEVEL = _str("LOG_LEVEL", "INFO").upper()
        self.LOG_REQUESTS = _str("LOG_REQUESTS", "normal").lower()
        self.LOG_COLOUR = _str("LOG_COLOR", "auto").lower()
        self.RATE_LIMITS = _bool("RATE_LIMITS", self.APP_ENV != "test")

        # --- secrets --------------------------------------------------------
        for name in SECRET_NAMES:
            value = self._read_secret(name)
            if value:
                self._secrets[name] = value
        if not self._secrets.get("SECRET_KEY"):
            if self.IS_PRODUCTION:
                raise ConfigError("SECRET_KEY must be set in production "
                                  "(python -c \"import secrets; print(secrets.token_hex(32))\")")
            self._secrets["SECRET_KEY"] = self._persistent_secret()

        # --- assets ---------------------------------------------------------
        try:
            self.ASSETS = asset_config.load(
                self.ASSETS_FILE, self.NETWORK, default_fee_percent=self.DEFAULT_FEE_PERCENT,
                ltc_confirmations=int(ltc_confs) if ltc_confs and ltc_confs.isdigit() else None)
        except asset_config.AssetConfigError as exc:
            raise ConfigError(str(exc)) from None
        self._disable_assets_without_wallets()
        if self.MOCK_CHAINS:
            self._mock_explorers()

    def _mock_explorers(self) -> None:
        """Mock transactions exist nowhere else: point explorer links at the
        local /dev pages instead of a real block explorer."""
        from dataclasses import replace
        networks = {}
        for asset_id, asset in list(self.ASSETS.items()):
            net = networks.get(asset.network.id)
            if net is None:
                net = networks[asset.network.id] = replace(
                    asset.network, explorer_tx="/dev/tx/{txid}",
                    explorer_address="/dev/address/{address}",
                    # mock blocks are free and fast: no need to wait a minute
                    poll_seconds=min(asset.network.poll_seconds, 5))
            self.ASSETS[asset_id] = replace(asset, network=net)

    # -- secrets -----------------------------------------------------------
    def _read_secret(self, name: str) -> str:
        """NAME_ENCRYPTED, then NAME_FILE, then NAME (and the legacy name)."""
        encrypted = _raw(f"{name}_ENCRYPTED")
        if encrypted:
            key = self._read_plain("SEED_ENCRYPTION_KEY")
            if not key:
                raise ConfigError(f"{name}_ENCRYPTED is set but SEED_ENCRYPTION_KEY "
                                  f"(or SEED_ENCRYPTION_KEY_FILE) is not")
            try:
                return seedcrypt.decrypt(encrypted, key).strip()
            except seedcrypt.SeedCryptError as exc:
                raise ConfigError(f"{name}_ENCRYPTED: {exc}") from None
        return self._read_plain(name)

    @staticmethod
    def _read_plain(name: str) -> str:
        path = _raw(f"{name}_FILE")
        if path:
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    return handle.read().strip()
            except OSError as exc:
                raise ConfigError(f"{name}_FILE: cannot read {path}: {exc.strerror}") from None
        value = _raw(name)
        if value is None and name in LEGACY:
            value = _raw(LEGACY[name])
        return (value or "").strip() if name not in ("LTC_PASSPHRASE", "EVM_PASSPHRASE",
                                                    "SOLANA_PASSPHRASE", "SMTP_PASS") \
            else (value or "")

    def secret(self, name: str) -> str:
        return self._secrets.get(name, "")

    def secret_values(self) -> list[str]:
        """For the log redaction filter. Short values (a 4-char passphrase)
        are included too - a false redaction costs nothing."""
        return [v for v in self._secrets.values() if v and len(v) >= 4]

    @property
    def SECRET_KEY(self) -> str:
        return self._secrets["SECRET_KEY"]

    @property
    def SMTP_PASS(self) -> str:
        return self.secret("SMTP_PASS")

    def _persistent_secret(self) -> str:
        """Development only: keep sessions alive across restarts."""
        path = os.path.join(self.DATA_DIR, "secret_key")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as handle:
                value = handle.read().strip()
            if value:
                return value
        value = secrets.token_hex(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(value)
        return value

    def has_wallet(self, family: str) -> bool:
        if self.MOCK_CHAINS:
            return True
        if family == "litecoin":
            return bool(self.secret("LTC_MNEMONIC") or self.secret("LTC_SEED_HEX"))
        return bool(self.secret(f"{family.upper()}_MNEMONIC"))

    def _disable_assets_without_wallets(self) -> None:
        """An asset whose chain family has no seed configured is switched off
        (and listed in the admin) rather than failing at the first invoice."""
        from dataclasses import replace
        for asset_id, asset in list(self.ASSETS.items()):
            if asset.enabled and not self.has_wallet(asset.family):
                name = "LTC_MNEMONIC" if asset.family == "litecoin" else f"{asset.family.upper()}_MNEMONIC"
                self.ASSETS[asset_id] = replace(asset, enabled=False,
                                                disabled_reason=f"{name} is not set")

    # -- views -------------------------------------------------------------
    def enabled_assets(self) -> list:
        return [a for a in self.ASSETS.values() if a.enabled]

    def asset(self, asset_id: str):
        return self.ASSETS.get(str(asset_id or "").upper())

    def fee_address(self, family: str) -> str:
        return self.FEE_ADDRESSES.get(family, "")

    def public(self) -> SimpleNamespace:
        """The only view of the configuration templates receive."""
        return SimpleNamespace(SITE_NAME=self.SITE_NAME, SITE_TAGLINE=self.SITE_TAGLINE,
                               SITE_SLUG=self.SITE_SLUG, NETWORK=self.NETWORK,
                               BASE_URL=self.BASE_URL, DEV_MODE=self.DEV_MODE)

    def client_config(self) -> dict:
        """The handful of settings the browser needs. Never a secret: this
        dict is serialised into every page."""
        return {
            "site_name": self.SITE_NAME,
            "site_slug": self.SITE_SLUG,
            "deal_prefix": self.DEAL_PREFIX,
            "network": self.NETWORK,
            "upload_max_files": self.UPLOAD_MAX_FILES,
            "upload_max_mb": self.UPLOAD_MAX_MB,
            "dev_mode": self.DEV_MODE,
            "min_deal_usd": str(self.MIN_DEAL_USD),
            "max_deal_usd": str(self.MAX_DEAL_USD),
            "payment_window_minutes": self.PAYMENT_WINDOW_MINUTES,
            "assets": [a.public() for a in self.enabled_assets()],
        }

    @property
    def db_path(self) -> str:
        return os.path.join(self.DATA_DIR, "automm.sqlite3")

    def is_admin(self, email: str) -> bool:
        return (email or "").lower() in self.ADMIN_EMAILS

    # -- startup checks ------------------------------------------------------
    def problems(self) -> tuple[list[str], list[str]]:
        """(errors, warnings). Errors stop a production start."""
        errors, warnings = [], []
        live = not self.MOCK_CHAINS
        if self.IS_PRODUCTION:
            if not self.BASE_URL.startswith("https://"):
                errors.append("BASE_URL must be https:// in production")
            if self.MOCK_CHAINS:
                errors.append("MOCK_CHAINS must be false in production")
            if not self.MAIL_CONFIGURED:
                errors.append("SMTP_HOST must be set in production - sign-in codes "
                              "are only ever delivered by email there")
            if len(self.SECRET_KEY) < 32:
                errors.append("SECRET_KEY must be at least 32 characters")
            if not self.enabled_assets():
                errors.append("no asset is enabled - set at least one wallet seed")
            if not self.TRUSTED_PROXIES:
                warnings.append("TRUSTED_PROXIES is 0 - behind a reverse proxy every sign-in "
                                "and audit entry records the proxy's IP (set it to 1 for Caddy)")
        if live and not self.MAIL_CONFIGURED:
            warnings.append("no SMTP_HOST - sign-in codes print to this console only")
        if self.WALLET_EXPOSE_KEYS:
            warnings.append("WALLET_EXPOSE_KEYS is on - moderators can reveal private keys")
        if live and self.LTC_PROVIDERS and self.LTC_PROVIDERS[0] in ("blockcypher", "blockchair"):
            warnings.append(f"LTC_PROVIDERS starts with {self.LTC_PROVIDERS[0]} - every Litecoin "
                            f"deposit check spends its API quota. Put the free esplora first: "
                            f"LTC_PROVIDERS=esplora,blockcypher,blockchair")
        if live and not self.SECURE_COOKIES:
            warnings.append("live chains without https - cookies are not marked Secure")
        if not self.ADMIN_EMAILS:
            warnings.append("ADMIN_EMAILS is empty - nobody can moderate disputes")
        for asset in self.ASSETS.values():
            if not asset.enabled and asset.disabled_reason:
                warnings.append(f"{asset.id} disabled: {asset.disabled_reason}")
        for family in ("litecoin", "evm", "solana"):
            used = any(a.enabled and a.family == family and
                       (a.is_token or self.DEFAULT_FEE_PERCENT > 0 or a.fee_percent_default > 0)
                       for a in self.ASSETS.values())
            if used and not self.fee_address(family) and live:
                env = {"litecoin": "LTC_FEE_ADDRESS", "evm": "EVM_FEE_ADDRESS",
                       "solana": "SOLANA_FEE_ADDRESS"}[family]
                warnings.append(f"{env} is empty - fees on {family} deals are not collected")
        return errors, warnings + self.warnings
