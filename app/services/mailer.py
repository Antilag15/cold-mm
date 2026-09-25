"""Email delivery. Falls back to the console when SMTP is not configured.

Sign-in codes are sent synchronously so a failure can be reported to the
person waiting for the email (audit B13); everything else goes through a small
bounded thread pool so a slow SMTP server never holds a request.
"""
from __future__ import annotations

import smtplib
import ssl
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from html import escape

from .. import log

SMTP_TIMEOUT = 20
_logger = log.get("mail")


class Mailer:
    def __init__(self, config):
        self.config = config
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mailer")

    @property
    def enabled(self) -> bool:
        return bool(self.config.MAIL_CONFIGURED)

    def send(self, to: str, subject: str, text: str, html: str = "") -> bool:
        """Queue one message. True means handed to the queue, not delivered."""
        if not self.enabled:
            log.event("warn", f"mail not sent (no SMTP): {subject}", f"to {_mask(to)}")
            return False
        self._pool.submit(self.send_now, to, subject, text, html)
        return True

    def _connect(self) -> smtplib.SMTP:
        cfg = self.config
        context = ssl.create_default_context()
        if cfg.SMTP_SSL:
            return smtplib.SMTP_SSL(cfg.SMTP_HOST, cfg.SMTP_PORT, timeout=SMTP_TIMEOUT,
                                    context=context)
        server = smtplib.SMTP(cfg.SMTP_HOST, cfg.SMTP_PORT, timeout=SMTP_TIMEOUT)
        try:
            if cfg.SMTP_TLS:
                server.starttls(context=context)
        except Exception:
            server.close()
            raise
        return server

    def send_now(self, to: str, subject: str, text: str, html: str = "") -> bool:
        """Deliver now; True only when the SMTP server accepted it."""
        if not self.enabled:
            return False
        cfg = self.config
        message = EmailMessage()
        name, addr = parseaddr(cfg.MAIL_FROM)
        message["From"] = formataddr((name or cfg.SITE_NAME, addr or cfg.SMTP_USER))
        message["To"] = to
        message["Subject"] = subject
        message.set_content(text)
        if html:
            message.add_alternative(html, subtype="html")
        try:
            with self._connect() as server:
                if cfg.SMTP_USER:
                    server.login(cfg.SMTP_USER, cfg.SMTP_PASS)
                server.send_message(message)
            return True
        except smtplib.SMTPAuthenticationError:
            _logger.error("SMTP rejected the login for %s - Gmail and Outlook need an App "
                          "Password; tools/mailtest.py shows the whole exchange", cfg.SMTP_USER)
        except smtplib.SMTPRecipientsRefused:
            _logger.error("%s was refused by the mail server - check MAIL_FROM is an "
                          "account this server may send as", _mask(to))
        except (smtplib.SMTPException, ssl.SSLError, OSError) as exc:
            _logger.error("mail to %s failed: %s", _mask(to), exc)
        except Exception:
            _logger.exception("mail to %s failed unexpectedly", _mask(to))
        return False


def _mask(email: str) -> str:
    name, _, domain = (email or "").partition("@")
    return (name[:2] + "***@" + domain) if domain else "***"


# ---------------------------------------------------------------------------
# templates. Every value that reaches the HTML goes through escape().
# ---------------------------------------------------------------------------
_SHELL = """
    <div style="font-family:Segoe UI,Roboto,Arial,sans-serif;background:#0b0f17;
                padding:32px;color:#e6e9ef">
      <div style="max-width:{width}px;margin:auto;background:#121826;border-radius:14px;
                  padding:28px;border:1px solid {border}">{body}
      </div>
    </div>"""

_BUTTON = """
        <a href="{url}" style="display:inline-block;background:#6d8cff;color:#fff;
           text-decoration:none;padding:11px 20px;border-radius:8px;font-weight:600">
           {label}</a>"""


def _shell(body: str, width: int = 460, border: str = "#243049") -> str:
    return _SHELL.format(width=width, border=border, body=body)


def _button(url: str, label: str) -> str:
    return _BUTTON.format(url=escape(url), label=escape(label))


def login_code_email(site: str, code: str, minutes: int) -> tuple[str, str, str]:
    subject = f"{code} is your {site} sign-in code"
    text = (f"Your {site} sign-in code is {code}\n\n"
            f"It expires in {minutes} minutes. If you did not request it, "
            f"ignore this email - nobody can access your account without it.\n")
    html = _shell(f"""
        <h2 style="margin:0 0 6px;font-size:19px">{escape(site)} sign-in</h2>
        <p style="color:#9aa3b5;margin:0 0 22px;font-size:14px">
          Enter this code to finish signing in.</p>
        <div style="font-size:34px;letter-spacing:9px;font-weight:700;
                    background:#0b0f17;border:1px solid #2a3552;border-radius:10px;
                    padding:16px;text-align:center">{escape(code)}</div>
        <p style="color:#7b8497;font-size:12.5px;margin-top:20px">
          Expires in {int(minutes)} minutes. If this was not you, ignore this email.</p>""")
    return subject, text, html


def dispute_alert_email(site: str, code: str, opener: str, reason: str,
                        url: str) -> tuple[str, str, str]:
    subject = f"[{site}] Dispute on {code}"
    text = (f"{opener} opened a dispute on deal {code}.\n\n"
            f"Reason: {reason or '(none given)'}\n\n"
            f"Review it here: {url}\n\n"
            f"The funds are frozen until a moderator resolves this.\n")
    html = _shell(f"""
        <h2 style="margin:0 0 6px;font-size:19px;color:#ff9aa2">Dispute opened</h2>
        <p style="color:#9aa3b5;margin:0 0 18px;font-size:14px">
          Funds are frozen on <code style="color:#8ea1ff">{escape(code)}</code> until a
          moderator decides. Opened by <b>{escape(opener)}</b>.</p>
        <p style="font-size:14px;color:#d3d7e0;margin:16px 0 20px;white-space:pre-wrap">
          <b>Reason:</b> {escape(reason or "(none given)")}</p>
        {_button(url, "Open the case")}""", width=500, border="#6b2c35")
    return subject, text, html


def admin_alert_email(site: str, title: str, body: str, url: str) -> tuple[str, str, str]:
    subject = f"[{site}] {title}"
    text = f"{title}\n\n{body}\n\n{url}\n"
    html = _shell(f"""
        <h2 style="margin:0 0 10px;font-size:18px;color:#ffcf7a">{escape(title)}</h2>
        <p style="font-size:14px;color:#d3d7e0;white-space:pre-wrap">{escape(body)}</p>
        {_button(url, "Open the admin panel")}""", width=500, border="#6b5a2c")
    return subject, text, html


def deal_invite_email(site: str, inviter: str, code: str, url: str) -> tuple[str, str, str]:
    subject = f"{inviter} invited you to escrow deal {code}"
    text = (f"{inviter} started an escrow deal on {site}.\n\n"
            f"Deal ID: {code}\nOpen it here: {url}\n\n"
            f"Never send funds anywhere except the address shown inside the deal room.\n")
    html = _shell(f"""
        <h2 style="margin:0 0 10px;font-size:19px">You have a new escrow deal</h2>
        <p style="color:#9aa3b5;font-size:14px;margin:0 0 18px">
          <b style="color:#e6e9ef">{escape(inviter)}</b> invited you to deal
          <code style="color:#8ea1ff">{escape(code)}</code>.</p>
        {_button(url, "Open deal room")}
        <p style="color:#7b8497;font-size:12.5px;margin-top:20px">
          Only ever pay the address shown inside the deal room.</p>""")
    return subject, text, html
