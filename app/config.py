"""Configuration loaded from the environment / .env file."""
from __future__ import annotations

import os
import re
import secrets

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def parse_env_file(path: str) -> dict:
    """KEY=value lines, with the quoting and comment rules documented in
    .env.example. Shared with tools/refactor_env.py so both read a file the
    same way."""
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
    for key, value in parse_env_file(path or os.path.join(BASE_DIR, ".env")).items():
        os.environ.setdefault(key, value)


def _bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int, low: int | None = None) -> int:
    try:
        value = int(os.environ.get(name) or default)
    except (TypeError, ValueError):
        value = default
    return value if low is None else max(value, low)


def _float(name: str, default: float, low: float | None = None,
           high: float | None = None) -> float:
    try:
        value = float(os.environ.get(name) or default)
    except (TypeError, ValueError):
        value = default
    if low is not None:
        value = max(value, low)
    if high is not None:
        value = min(value, high)
    return value


def _list(name: str, default: str = "") -> list[str]:
    return [item.strip().lower() for item in
            os.environ.get(name, default).split(",") if item.strip()]


class Config:
    def __init__(self):
        load_dotenv()

        self.BASE_DIR = BASE_DIR
        self.DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
        os.makedirs(self.DATA_DIR, exist_ok=True)

        self.SITE_NAME = os.environ.get("SITE_NAME", "Cold MM")
        self.SITE_TAGLINE = os.environ.get("SITE_TAGLINE", "Automated Litecoin Escrow")
        # Chat-style slug used for deal room channel names: "Cold MM" -> "cold-mm".
        self.SITE_SLUG = re.sub(r"[^a-z0-9]+", "-",
                                self.SITE_NAME.lower()).strip("-") or "escrow"
        self.BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:5000").rstrip("/")
        self.HOST = os.environ.get("HOST", "127.0.0.1")
        self.PORT = _int("PORT", 5000, low=1)
        self.SECRET_KEY = os.environ.get("SECRET_KEY") or self._persistent_secret()
        self.SESSION_DAYS = _int("SESSION_DAYS", 14, low=1)

        # --- wallet / chain -------------------------------------------------
        self.NETWORK = os.environ.get("NETWORK", "mainnet").lower()
        self.CHAIN_PROVIDER = os.environ.get("CHAIN_PROVIDER", "mock").lower()
        # Second opinion when the primary API is throttled or down. Reads and
        # broadcasts fall through in order.
        self.CHAIN_FALLBACK = _list("CHAIN_FALLBACK", "blockchair")
        self.BLOCKCYPHER_TOKEN = os.environ.get("BLOCKCYPHER_TOKEN", "")
        self.BLOCKCHAIR_KEY = os.environ.get("BLOCKCHAIR_KEY", "")
        self.WALLET_MNEMONIC = os.environ.get("WALLET_MNEMONIC", "").strip()
        self.WALLET_PASSPHRASE = os.environ.get("WALLET_PASSPHRASE", "")
        self.WALLET_SEED_HEX = os.environ.get("WALLET_SEED_HEX", "").strip()
        self.DERIVATION_ACCOUNT = _int("DERIVATION_ACCOUNT", 0, low=0)
        # Showing a spendable key in a browser is far riskier than printing one
        # in a terminal, so the capability does not exist unless switched on.
        self.WALLET_EXPOSE_KEYS = _bool("WALLET_EXPOSE_KEYS", False)

        self.REQUIRED_CONFIRMATIONS = _int("REQUIRED_CONFIRMATIONS", 1, low=0)
        self.FEE_RATE = _int("FEE_RATE_LITOSHI_PER_VBYTE", 15, low=1)
        self.PLATFORM_FEE_PERCENT = _float("PLATFORM_FEE_PERCENT", 0.0,
                                           low=0.0, high=100.0)
        self.PLATFORM_FEE_ADDRESS = os.environ.get("PLATFORM_FEE_ADDRESS", "").strip()
        self.MIN_DEAL_USD = _float("MIN_DEAL_USD", 1.0, low=0.01)
        self.MAX_DEAL_USD = _float("MAX_DEAL_USD", 10000.0, low=self.MIN_DEAL_USD)
        self.PAYMENT_WINDOW_MINUTES = _int("PAYMENT_WINDOW_MINUTES", 30, low=1)
        # Chain lookups cost API budget, so nothing reads the chain on a timer.
        # Pressing "Check for payments" opens a scan window: for the next
        # SCAN_WINDOW_SECONDS the server looks at the deposit address every
        # SCAN_POLL_SECONDS, then stops until somebody presses it again.
        # The defaults are 8 lookups per press, which fits a 100/hour API token
        # about 12 times over - hence the cap below.
        self.SCAN_WINDOW_SECONDS = _int("SCAN_WINDOW_SECONDS", 120, low=1)
        # The mock chain is free; a hosted API is rate limited, so be lazier.
        self.SCAN_POLL_SECONDS = _int(
            "SCAN_POLL_SECONDS", 3 if self.CHAIN_PROVIDER == "mock" else 15, low=1)
        # Scans allowed per deal per hour before the button refuses. 0 = no cap.
        self.SCAN_MAX_PER_HOUR = _int("SCAN_MAX_PER_HOUR", 12, low=0)
        self.LTC_PRICE_FALLBACK = _float("LTC_PRICE_FALLBACK", 0.0, low=0.0)
        self.MOCK_BLOCK_SECONDS = _int("MOCK_BLOCK_SECONDS", 15, low=1)

        # --- mail -----------------------------------------------------------
        self.SMTP_HOST = os.environ.get("SMTP_HOST", "")
        self.SMTP_PORT = _int("SMTP_PORT", 587, low=1)
        self.SMTP_USER = os.environ.get("SMTP_USER", "")
        self.SMTP_PASS = os.environ.get("SMTP_PASS", "")
        self.SMTP_TLS = _bool("SMTP_TLS", True)
        self.SMTP_SSL = _bool("SMTP_SSL", False)
        self.MAIL_FROM = os.environ.get("MAIL_FROM", "Cold MM <no-reply@localhost>")
        # Without SMTP the site prints sign-in codes to the console instead.
        self.MAIL_CONFIGURED = bool(self.SMTP_HOST)
        self.DEV_SHOW_CODES = _bool("DEV_SHOW_CODES", not self.MAIL_CONFIGURED)
        self.LOGIN_CODE_TTL_MINUTES = _int("LOGIN_CODE_TTL_MINUTES", 15, low=1)

        # --- chat / uploads -------------------------------------------------
        self.UPLOAD_MAX_MB = _float("UPLOAD_MAX_MB", 8.0, low=0.1)
        self.UPLOAD_MAX_FILES = _int("UPLOAD_MAX_FILES", 4, low=1)
        self.UPLOAD_ALLOWED = [e.lstrip(".") for e in _list(
            "UPLOAD_ALLOWED", "png,jpg,jpeg,webp,gif,pdf,txt,log")]
        self.UPLOADS_DIR = os.environ.get(
            "UPLOADS_DIR") or os.path.join(self.DATA_DIR, "uploads")
        self.SSE_ENABLED = _bool("SSE_ENABLED", True)
        self.SSE_TIMEOUT_SECONDS = _int("SSE_TIMEOUT_SECONDS", 900, low=30)

        # --- misc -----------------------------------------------------------
        self.DEAL_PREFIX = os.environ.get("DEAL_PREFIX", "CMM")
        self.ADMIN_EMAILS = _list("ADMIN_EMAILS")
        self.MOD_ALERT_EMAILS = _list("MOD_ALERT_EMAILS") or self.ADMIN_EMAILS
        # Console output: quiet (errors only) | normal | verbose (incl. assets)
        self.LOG_REQUESTS = os.environ.get("LOG_REQUESTS", "normal").lower()
        self.LOG_COLOUR = os.environ.get("LOG_COLOR", "auto").lower()
        self.DEV_MODE = _bool("DEV_MODE", self.CHAIN_PROVIDER == "mock")

    def _persistent_secret(self) -> str:
        """Keep sessions alive across restarts without forcing configuration."""
        path = os.path.join(self.DATA_DIR, "secret_key")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as handle:
                value = handle.read().strip()
            if value:
                return value
        value = secrets.token_hex(32)
        # Owner-only where the OS honours it: this signs every session cookie.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(value)
        return value

    def client_config(self) -> dict:
        """The handful of settings the browser needs. Never include a secret:
        this dict is serialised into every page."""
        return {
            "site_name": self.SITE_NAME,
            "site_slug": self.SITE_SLUG,
            "deal_prefix": self.DEAL_PREFIX,
            "network": self.NETWORK,
            "upload_max_files": self.UPLOAD_MAX_FILES,
            "upload_max_mb": self.UPLOAD_MAX_MB,
            "required_confirmations": self.REQUIRED_CONFIRMATIONS,
            "scan_window_seconds": self.SCAN_WINDOW_SECONDS,
            "dev_mode": self.DEV_MODE,
        }

    @property
    def db_path(self) -> str:
        return os.path.join(self.DATA_DIR, "automm.sqlite3")

    def is_admin(self, email: str) -> bool:
        return (email or "").lower() in self.ADMIN_EMAILS
