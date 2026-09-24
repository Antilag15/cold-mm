"""Readable console output, in the site's own colours.

Werkzeug's default access log tells you a request happened, not what the escrow
did. This replaces it with one aligned line per request and adds plain
sentences for the things an operator actually cares about - a deal funded, a
payout broadcast, a dispute opened. Requests and events share one grid:

    time      what    subject                                     result
    18:45:02  GET     /dashboard                                  200   12 ms
    18:45:03  POST    CMM-2-TFCJIY0LN679 › amount.correct         200   31 ms
    18:45:09  ✓       deal CMM-2-TFCJIY0LN679 funded              1.96 LTC held

The palette is the website's "Cold storage" one: an ice-blue accent on
graphite greys, green / amber / red only where something needs a look.
"""
from __future__ import annotations

import logging
import os
import re
import sys
import time

from flask import g, request


# --------------------------------------------------------------------------
# colour
# --------------------------------------------------------------------------
def _truecolor() -> bool:
    """24-bit colour where the terminal says it can; 256 colours otherwise."""
    return (os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit")
            or "WT_SESSION" in os.environ                      # Windows Terminal
            or os.environ.get("TERM_PROGRAM") in ("vscode", "iTerm.app", "WezTerm"))


def _fg(rgb: tuple[int, int, int], fallback: int) -> str:
    if _truecolor():
        return "\033[38;2;{};{};{}m".format(*rgb)
    return f"\033[38;5;{fallback}m"


class C:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    ICE = _fg((124, 196, 255), 117)       # the accent: links, the brand, money
    TEXT = _fg((232, 237, 244), 255)
    DIM = _fg((167, 179, 195), 250)       # secondary text
    MUTE = _fg((122, 135, 153), 245)      # labels, timestamps, details
    RULE = _fg((52, 62, 78), 238)         # hairlines
    GREEN = _fg((63, 217, 154), 79)
    AMBER = _fg((243, 183, 79), 215)
    RED = _fg((255, 115, 130), 204)


_COLOUR = True
INDENT = "  "
WIDTH = 68                                # visible width of rules and the banner
_ANSI = re.compile(r"\033\[[0-9;]*m")


def _enable_windows_ansi() -> bool:
    """Windows consoles need virtual-terminal processing switched on."""
    if os.name != "nt":
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        # -11 = STD_OUTPUT_HANDLE, 0x4 = ENABLE_VIRTUAL_TERMINAL_PROCESSING
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x4))
    except Exception:
        return False


def _utf8_when_redirected() -> None:
    """A console gets Unicode natively. Redirected to a file (restart.ps1
    writes data/server.log) Python would fall back to the ANSI code page and
    every rule and glyph would turn into '?', so write UTF-8 there instead."""
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream.isatty():
                continue
            if (stream.encoding or "").lower().replace("-", "") != "utf8":
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def init_colour(setting: str = "auto") -> bool:
    global _COLOUR
    _utf8_when_redirected()
    setting = (setting or "auto").lower()
    if setting == "never" or os.environ.get("NO_COLOR"):
        _COLOUR = False
    elif setting == "always":
        _enable_windows_ansi()
        _COLOUR = True
    else:
        _COLOUR = bool(getattr(sys.stdout, "isatty", lambda: False)()) \
                  and _enable_windows_ansi()
    return _COLOUR


def paint(text: str, *codes: str) -> str:
    if not _COLOUR or not codes:
        return text
    return "".join(codes) + text + C.RESET


def _visible(text: str) -> int:
    return len(_ANSI.sub("", text))


def _write(line: str) -> None:
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        # A stream that cannot be reconfigured may still be cp1252. Losing a
        # glyph is fine; crashing the server over one is not.
        encoding = getattr(sys.stdout, "encoding", None) or "ascii"
        print(line.encode(encoding, "replace").decode(encoding), flush=True)


def _rule(title: str = "") -> str:
    if not title:
        return INDENT + paint("─" * WIDTH, C.RULE)
    head = f"─ {title} "
    return INDENT + paint("─ ", C.RULE) + paint(title, C.MUTE) + " " \
        + paint("─" * max(WIDTH - len(head), 4), C.RULE)


def _clock() -> str:
    return paint(time.strftime("%H:%M:%S"), C.MUTE)


def span(seconds: int) -> str:
    """Durations the way a person says them: 20s, 2 min, 1 min 30s."""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, rest = divmod(seconds, 60)
    return f"{minutes} min" + (f" {rest}s" if rest else "")


# --------------------------------------------------------------------------
# domain events - the interesting half of the log
# --------------------------------------------------------------------------
TONES = {                 # tone: (glyph colour, glyph, message colour)
    "ok":    (C.GREEN, "✓", C.TEXT),
    "info":  (C.MUTE,  "•", C.DIM),
    "money": (C.ICE,   "◆", C.TEXT),
    "warn":  (C.AMBER, "▲", C.AMBER),
    "error": (C.RED,   "✕", C.RED),
    "user":  (C.ICE,   "@", C.DIM),
    "scan":  (C.ICE,   "◇", C.DIM),
}
WHAT_W = 8                # "POST    " / "✓       "
SUBJECT_W = 44


def event(tone: str, message: str, detail: str = "") -> None:
    colour, glyph, text = TONES.get(tone, TONES["info"])
    subject = paint(message, text, C.BOLD if tone in ("ok", "money", "error") else "")
    pad = " " * max(SUBJECT_W - len(message), 2)
    tail = f"{pad}{paint(detail, C.MUTE)}" if detail else ""
    _write(f"{INDENT}{_clock()}  {paint(glyph.ljust(WHAT_W), colour)}{subject}{tail}")


# --------------------------------------------------------------------------
# request log
# --------------------------------------------------------------------------
# /favicon.ico is asked for by the browser on every page even though the pages
# declare their own icon, and a 404 for it says nothing.
QUIET_PREFIXES = ("/static/", "/api/qr", "/favicon.ico")
QUIET_SUFFIXES = ("/avatar",)
METHOD_COLOUR = {"GET": C.MUTE, "HEAD": C.MUTE, "POST": C.ICE,
                 "PUT": C.ICE, "PATCH": C.ICE, "DELETE": C.RED}


def _status_colour(status: int) -> str:
    if status >= 500:
        return C.RED
    if status >= 400:
        return C.AMBER
    if status >= 300:
        return C.MUTE
    return C.GREEN


def _is_noise(path: str) -> bool:
    return path.startswith(QUIET_PREFIXES) or path.endswith(QUIET_SUFFIXES)


DEAL_PATH = re.compile(r"^/api/deals/([A-Za-z0-9-]+)/(\w+)$")


def _readable_path(path: str) -> str:
    """A row of identical /api/deals/<code>/action lines says nothing. Show the
    deal and what was actually asked for instead."""
    match = DEAL_PATH.match(path)
    if not match:
        return path
    code, endpoint = match.group(1), match.group(2)
    if endpoint == "action":
        body = request.get_json(silent=True)
        name = body.get("action") if isinstance(body, dict) else None
        return f"{code} › {name or 'action'}"
    return f"{code} › {endpoint}"


def install(app, level: str = "normal") -> None:
    """Silence Werkzeug's access log and print our own line per request."""
    level = (level or "normal").lower()
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    if level == "off":
        return

    @app.before_request
    def _start_timer():
        g._t0 = time.perf_counter()

    @app.after_request
    def _log_request(response):
        try:
            path = request.path
            if level != "verbose" and _is_noise(path):
                return response
            status = response.status_code
            if level == "quiet" and status < 400:
                return response
            ms = (time.perf_counter() - getattr(g, "_t0", time.perf_counter())) * 1000

            method = request.method
            shown = _readable_path(path)
            if len(shown) > SUBJECT_W - 2:
                shown = shown[:SUBJECT_W - 3] + "…"
            what = paint(method.ljust(WHAT_W), METHOD_COLOUR.get(method, C.MUTE))
            subject = paint(shown.ljust(SUBJECT_W), C.TEXT if status < 400 else C.AMBER)
            code = paint(str(status), _status_colour(status), C.BOLD)
            timing = paint(f"{ms:5.0f} ms", C.MUTE if ms < 400 else C.AMBER)
            note = ""
            if status >= 400 and response.is_json:
                data = response.get_json(silent=True)
                if isinstance(data, dict) and data.get("error"):
                    note = "  " + paint(str(data["error"])[:72], C.MUTE)
            _write(f"{INDENT}{_clock()}  {what}{subject}{code} {timing}{note}")
        except Exception:
            pass                      # logging must never break a response
        return response


# --------------------------------------------------------------------------
# startup banner
# --------------------------------------------------------------------------
def _chip(text: str, colour: str, glyph: str = "●") -> tuple[str, str]:
    return f"{glyph} {text}", colour


def _row(label: str, value: str, chip: tuple[str, str] | None = None,
         tone: str = C.TEXT) -> None:
    left = f"{INDENT}{paint(label.ljust(11), C.MUTE)}{paint(value, tone)}"
    if chip:
        text, colour = chip
        gap = max(WIDTH + len(INDENT) - _visible(left) - len(text), 2)
        left += " " * gap + paint(text, colour)
    _write(left)


def _more(value: str, tone: str = C.DIM) -> None:
    """A continuation line under the row above."""
    _write(f"{INDENT}{' ' * 11}{paint(value, tone)}")


def banner(config, wallet, chain) -> None:
    live = config.CHAIN_PROVIDER != "mock"
    looks = max(config.SCAN_WINDOW_SECONDS // max(config.SCAN_POLL_SECONDS, 1), 1)
    confs = config.REQUIRED_CONFIRMATIONS

    _write("")
    brand = paint("❄  ", C.ICE, C.BOLD) + paint(config.SITE_NAME, C.TEXT, C.BOLD)
    tag = paint(config.SITE_TAGLINE, C.MUTE)
    _write(f"{INDENT}{brand}{' ' * max(WIDTH - len(config.SITE_NAME) - len(config.SITE_TAGLINE) - 3, 3)}{tag}")
    _write(_rule())

    network = f"{config.NETWORK} · {chain.name.replace('+', ' → ')}"
    _row("chain", network, _chip("live", C.GREEN) if live else _chip("mock", C.AMBER, "▲"))

    if config.WALLET_MNEMONIC or config.WALLET_SEED_HEX:
        source = "WALLET_MNEMONIC" if config.WALLET_MNEMONIC else "WALLET_SEED_HEX"
        _row("wallet", source, _chip("set", C.GREEN))
    else:
        _row("wallet", "throwaway dev seed", _chip("dev", C.AMBER, "▲"))
    _more(f"first address  {wallet.address(0)}", C.MUTE)

    _row("payments", f"{confs} confirmation{'' if confs == 1 else 's'} · "
                     f"chain read only when someone asks")
    cap = (f" · max {config.SCAN_MAX_PER_HOUR}/hour per deal"
           if config.SCAN_MAX_PER_HOUR else " · no hourly cap")
    _more(f"{span(config.SCAN_WINDOW_SECONDS)} scans · {looks} looks each{cap}", C.MUTE)

    if config.MAIL_CONFIGURED:
        _row("mail", f"SMTP · {config.SMTP_HOST}:{config.SMTP_PORT}", _chip("on", C.GREEN))
    else:
        _row("mail", "console only · codes print here", _chip("off", C.AMBER, "▲"))
    _row("staff", ", ".join(config.ADMIN_EMAILS) or "none set",
         None if config.ADMIN_EMAILS else _chip("none", C.AMBER, "▲"), C.DIM)
    _row("site", config.BASE_URL, None, C.ICE)

    warnings = []
    if not live:
        warnings.append("mock chain — no real Litecoin moves, 'Simulate payment' is on")
    if not config.MAIL_CONFIGURED:
        warnings.append("no SMTP_HOST — sign-in codes print here, only you can sign in")
    if config.WALLET_EXPOSE_KEYS:
        warnings.append("WALLET_EXPOSE_KEYS is on — moderators can reveal private keys")
    if live and not config.BASE_URL.startswith("https://"):
        warnings.append("live chain without https — session cookies are not marked Secure")

    _write("")
    if warnings:
        _write(_rule(f"{len(warnings)} to check before going live"))
        for text in warnings:
            _write(f"{INDENT}{paint('▲', C.AMBER)}  {paint(text, C.DIM)}")
    else:
        _write(f"{INDENT}{paint('✓', C.GREEN)}  {paint('nothing to check — ready for real money', C.DIM)}")
    _write(_rule())


def ready(url: str) -> None:
    """The last line before the request log starts."""
    left = f"{INDENT}{paint('●', C.GREEN)}  {paint('ready', C.TEXT, C.BOLD)}  {paint(url, C.ICE)}"
    hint = "Ctrl+C to stop"
    _write(left + " " * max(WIDTH + len(INDENT) - _visible(left) - len(hint), 2)
           + paint(hint, C.MUTE))
    _write("")


def login_code(email: str, code: str, minutes: int) -> None:
    """Dev fallback when SMTP is unconfigured - make it impossible to miss."""
    spaced = f"{code[:3]} {code[3:]}" if len(code) == 6 else code
    bar = paint("│", C.ICE)
    _write("")
    _write(INDENT + paint("┌ ", C.ICE) + paint("sign-in code", C.ICE, C.BOLD) + " "
           + paint("─" * (WIDTH - 15), C.RULE))
    _write(f"{INDENT}{bar}  {paint(email, C.DIM)}")
    _write(f"{INDENT}{bar}  {paint(spaced, C.TEXT, C.BOLD)}"
           f"{' ' * 6}{paint(f'expires in {minutes} min', C.MUTE)}")
    _write(INDENT + paint("└" + "─" * (WIDTH - 1), C.RULE))
    _write("")
