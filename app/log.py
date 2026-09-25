"""Structured logging.

    from . import log
    log.event("money", f"deal {code} funded", "1.96 LTC held", deal=code)
    log.get("worker").warning("rpc failed", extra={"deal": code})

Two output formats, one set of records:

  pretty  (development)  the aligned, coloured console the operator reads:
          18:45:09  ✓       deal CMM-2-TFCJIY0LN679 funded       1.96 LTC held
  json    (production)   one JSON object per line for a log shipper, with
          ts, level, logger, msg, deal, request_id and any extra fields.

Every record passes through the redaction step at the end of formatting, so
a secret cannot reach the log by any path - not in a message, an argument, an
exception or a traceback. The configured secrets (seeds, passphrases, SMTP
password, API tokens, SECRET_KEY) are replaced by exact match, and anything
shaped like an extended private key or a WIF key by pattern.
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import sys
import time
from contextlib import contextmanager

ROOT = "automm"
_context: contextvars.ContextVar[dict] = contextvars.ContextVar("log_context", default={})
_secrets: list[str] = []
_COLOUR = False

PRIVATE_KEY_PATTERNS = [
    re.compile(r"\b[xtyzuv]prv[1-9A-HJ-NP-Za-km-z]{100,112}\b"),   # BIP32 private keys
    re.compile(r"\b[5KLTc6][1-9A-HJ-NP-Za-km-z]{50,51}\b"),          # WIF (btc/ltc main+test)
]

TONES = {           # tone: (level, glyph)
    "ok": (logging.INFO, "✓"), "info": (logging.INFO, "•"),
    "money": (logging.INFO, "◆"), "warn": (logging.WARNING, "▲"),
    "error": (logging.ERROR, "✕"), "user": (logging.INFO, "@"),
    "scan": (logging.INFO, "◇"), "http": (logging.INFO, ""),
}
_RESERVED = set(vars(logging.LogRecord("", 0, "", 0, "", (), None))) | {"message", "asctime"}


def get(name: str = "app") -> logging.Logger:
    return logging.getLogger(f"{ROOT}.{name}")


@contextmanager
def context(**fields):
    """Attach fields (deal=..., request_id=...) to every record inside."""
    token = _context.set({**_context.get(), **{k: v for k, v in fields.items() if v is not None}})
    try:
        yield
    finally:
        _context.reset(token)


def bind(**fields) -> None:
    """Like context(), for the rest of the current request/thread task."""
    _context.set({**_context.get(), **{k: v for k, v in fields.items() if v is not None}})


def event(tone: str, message: str, detail: str = "", **fields) -> None:
    """A domain event worth a line of its own (the interesting half of the log)."""
    level = TONES.get(tone, TONES["info"])[0]
    get("event").log(level, message, extra={"tone": tone, "detail": detail, **fields})


def register_secrets(values) -> None:
    """Exact strings to scrub from every log line."""
    for value in values:
        value = str(value or "")
        if len(value) >= 4 and value not in _secrets:
            _secrets.append(value)
            # A mnemonic may be logged with different spacing.
            squashed = " ".join(value.split())
            if squashed != value and squashed not in _secrets:
                _secrets.append(squashed)
    _secrets.sort(key=len, reverse=True)


def redact(text: str) -> str:
    for value in _secrets:
        if value in text:
            text = text.replace(value, "[redacted]")
    for pattern in PRIVATE_KEY_PATTERNS:
        text = pattern.sub("[redacted-key]", text)
    return text


def _fields(record: logging.LogRecord) -> dict:
    extra = {k: v for k, v in vars(record).items()
             if k not in _RESERVED and not k.startswith("_")}
    return {**_context.get(), **extra}


# ------------------------------------------------------------- formatters --
class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        fields = _fields(record)
        fields.pop("tone", None)
        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
                  + f".{int(record.msecs):03d}Z",
            "level": record.levelname.lower(),
            "logger": record.name.removeprefix(f"{ROOT}."),
            "msg": record.getMessage(),
            **{k: v if isinstance(v, (str, int, float, bool, type(None))) else str(v)
               for k, v in fields.items()},
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return redact(json.dumps(payload, ensure_ascii=False, default=str))


def _rgb(rgb, fallback: int) -> str:
    truecolor = (os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit")
                 or "WT_SESSION" in os.environ
                 or os.environ.get("TERM_PROGRAM") in ("vscode", "iTerm.app", "WezTerm"))
    return "\033[38;2;{};{};{}m".format(*rgb) if truecolor else f"\033[38;5;{fallback}m"


class C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    ICE = _rgb((124, 196, 255), 117)
    TEXT = _rgb((232, 237, 244), 255)
    DIM = _rgb((167, 179, 195), 250)
    MUTE = _rgb((122, 135, 153), 245)
    RULE = _rgb((52, 62, 78), 238)
    GREEN = _rgb((63, 217, 154), 79)
    AMBER = _rgb((243, 183, 79), 215)
    RED = _rgb((255, 115, 130), 204)


TONE_COLOUR = {"ok": C.GREEN, "info": C.MUTE, "money": C.ICE, "warn": C.AMBER,
               "error": C.RED, "user": C.ICE, "scan": C.ICE}
INDENT, WHAT_W, SUBJECT_W, WIDTH = "  ", 8, 44, 68


def paint(text: str, *codes: str) -> str:
    if not _COLOUR or not codes:
        return text
    return "".join(c for c in codes if c) + text + C.RESET


class PrettyFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        fields = _fields(record)
        clock = paint(time.strftime("%H:%M:%S", time.localtime(record.created)), C.MUTE)
        message = record.getMessage()
        tone = fields.pop("tone", None)
        detail = str(fields.pop("detail", "") or "")
        if tone == "http":
            line = f"{INDENT}{clock}  {message}"
        else:
            if tone is None:
                tone = {logging.WARNING: "warn", logging.ERROR: "error",
                        logging.CRITICAL: "error"}.get(record.levelno, "info")
            glyph = TONES.get(tone, TONES["info"])[1]
            colour = TONE_COLOUR.get(tone, C.MUTE)
            text_colour = {"warn": C.AMBER, "error": C.RED, "info": C.DIM,
                           "user": C.DIM, "scan": C.DIM}.get(tone, C.TEXT)
            subject = paint(message, text_colour, C.BOLD if tone in ("ok", "money", "error") else "")
            pad = " " * max(SUBJECT_W - len(message), 2)
            tail = f"{pad}{paint(detail, C.MUTE)}" if detail else ""
            line = f"{INDENT}{clock}  {paint(glyph.ljust(WHAT_W), colour)}{subject}{tail}"
        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        return redact(line)


# ------------------------------------------------------------------ setup --
def _enable_windows_ansi() -> bool:
    if os.name != "nt":
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x4))
    except Exception:
        return False


def _utf8_streams() -> None:
    """Redirected to a file, Python would fall back to the ANSI code page and
    every glyph would become '?'. Write UTF-8 there instead."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if not stream.isatty() and (stream.encoding or "").lower().replace("-", "") != "utf8":
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def setup(fmt: str = "pretty", level: str = "INFO", colour: str = "auto") -> None:
    global _COLOUR
    _utf8_streams()
    if fmt == "pretty":
        if colour == "never" or os.environ.get("NO_COLOR"):
            _COLOUR = False
        elif colour == "always":
            _enable_windows_ansi()
            _COLOUR = True
        else:
            _COLOUR = bool(getattr(sys.stdout, "isatty", lambda: False)()) and _enable_windows_ansi()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if fmt == "json" else PrettyFormatter())
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(getattr(logging, level, logging.INFO))
    for noisy in ("werkzeug", "urllib3", "waitress.queue"):
        logging.getLogger(noisy).setLevel(logging.ERROR)


def plain(line: str = "") -> None:
    """Banner output: pretty mode only (JSON logs get a startup record)."""
    try:
        print(redact(line), flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "ascii"
        print(redact(line).encode(encoding, "replace").decode(encoding), flush=True)


def span(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, rest = divmod(seconds, 60)
    return f"{minutes} min" + (f" {rest}s" if rest else "")
