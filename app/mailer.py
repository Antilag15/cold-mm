"""Email delivery. Falls back to console logging when SMTP is unconfigured."""
from __future__ import annotations

import smtplib
import ssl
import threading
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from html import escape

from . import console

SMTP_TIMEOUT = 20


def _complain(message: str, detail: str = "") -> None:
    """Mail runs on a background thread, so its failures have to announce
    themselves - nobody is waiting on a return value."""
    console.event("error", message, detail)


class Mailer:
    def __init__(self, config):
        self.config = config

    @property
    def enabled(self) -> bool:
        return bool(self.config.MAIL_CONFIGURED)

    def send(self, to: str, subject: str, text: str, html: str = "",
             quiet: bool = False) -> bool:
        """Queue one message. True means handed to SMTP, not delivered."""
        if not self.enabled:
            if quiet:
                return False          # the caller prints something better
            # No SMTP: report what would have been sent in one line. Sign-in
            # codes get their own box from console.login_code, so the message
            # body is not dumped here.
            console.event("warn", f"mail not sent (no SMTP): {subject}", f"to {to}")
            return False
        thread = threading.Thread(target=self._send_now,
                                  args=(to, subject, text, html), daemon=True,
                                  name="mailer")
        thread.start()
        return True

    def _connect(self) -> smtplib.SMTP:
        cfg = self.config
        context = ssl.create_default_context()
        if cfg.SMTP_SSL:
            return smtplib.SMTP_SSL(cfg.SMTP_HOST, cfg.SMTP_PORT,
                                    timeout=SMTP_TIMEOUT, context=context)
        server = smtplib.SMTP(cfg.SMTP_HOST, cfg.SMTP_PORT, timeout=SMTP_TIMEOUT)
        try:
            if cfg.SMTP_TLS:
                server.starttls(context=context)
        except Exception:
            server.close()            # do not leak the socket on a failed upgrade
            raise
        return server

    def _send_now(self, to: str, subject: str, text: str, html: str) -> bool:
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
            _complain(f"SMTP rejected the login for {cfg.SMTP_USER}",
                      "Gmail and Outlook want an App Password here, not the "
                      "account password. tools/mailtest.py shows the full "
                      "conversation.")
        except smtplib.SMTPRecipientsRefused:
            _complain(f"{to} was refused by the mail server",
                      "check the address, and that MAIL_FROM is an account "
                      "this server is allowed to send as")
        except (smtplib.SMTPException, ssl.SSLError, OSError) as exc:
            _complain(f"mail to {to} failed", str(exc)[:90])
        except Exception as exc:       # a background thread must not die here
            _complain(f"mail to {to} failed unexpectedly",
                      f"{type(exc).__name__}: {exc}"[:90])
        return False


# ---------------------------------------------------------------------------
# templates. Every value that reaches the HTML goes through escape(): a
# dispute reason or a username is user input, and a mail client renders it.
# ---------------------------------------------------------------------------
_SHELL = """
    <div style="font-family:Segoe UI,Roboto,Arial,sans-serif;background:#1a1b1e;
                padding:32px;color:#e6e7ea">
      <div style="max-width:{width}px;margin:auto;background:#232428;border-radius:14px;
                  padding:28px;border:1px solid {border}">{body}
      </div>
    </div>"""

_BUTTON = """
        <a href="{url}" style="display:inline-block;background:#5865f2;color:#fff;
           text-decoration:none;padding:11px 20px;border-radius:8px;font-weight:600">
           {label}</a>"""


def _shell(body: str, width: int = 460, border: str = "#34363c") -> str:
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
        <p style="color:#9aa0a8;margin:0 0 22px;font-size:14px">
          Enter this code to finish signing in.</p>
        <div style="font-size:34px;letter-spacing:9px;font-weight:700;
                    background:#1a1b1e;border:1px solid #3a3d44;border-radius:10px;
                    padding:16px;text-align:center">{escape(code)}</div>
        <p style="color:#7b818a;font-size:12.5px;margin-top:20px">
          Expires in {int(minutes)} minutes. If this was not you, ignore this email.</p>""")
    return subject, text, html


def dispute_alert_email(site: str, code: str, opener: str, reason: str,
                        amount_usd: float, held_ltc: str,
                        url: str) -> tuple[str, str, str]:
    subject = f"[{site}] Dispute opened on {code} (${amount_usd:,.2f})"
    text = (f"{opener} opened a dispute on deal {code}.\n\n"
            f"Amount: ${amount_usd:,.2f}\nHeld in escrow: {held_ltc} LTC\n"
            f"Reason: {reason or '(none given)'}\n\n"
            f"Review it here: {url}\n\n"
            f"The funds are frozen until a moderator resolves this.\n")
    html = _shell(f"""
        <h2 style="margin:0 0 6px;font-size:19px;color:#ff9a9c">Dispute opened</h2>
        <p style="color:#9aa0a8;margin:0 0 18px;font-size:14px">
          Funds are frozen on <code style="color:#8ea1ff">{escape(code)}</code> until a
          moderator decides.</p>
        <table style="width:100%;font-size:14px;color:#d3d5d9;border-collapse:collapse">
          <tr><td style="padding:5px 0;color:#7b818a">Opened by</td>
              <td style="text-align:right">{escape(opener)}</td></tr>
          <tr><td style="padding:5px 0;color:#7b818a">Deal amount</td>
              <td style="text-align:right">${amount_usd:,.2f}</td></tr>
          <tr><td style="padding:5px 0;color:#7b818a">Held in escrow</td>
              <td style="text-align:right">{escape(held_ltc)} LTC</td></tr>
        </table>
        <p style="font-size:14px;color:#d3d5d9;margin:16px 0 20px;white-space:pre-wrap">
          <b>Reason:</b> {escape(reason or "(none given)")}</p>
        {_button(url, "Open the case")}""", width=500, border="#6b2c2e")
    return subject, text, html


def deal_invite_email(site: str, inviter: str, code: str, url: str) -> tuple[str, str, str]:
    subject = f"{inviter} invited you to escrow deal {code}"
    text = (f"{inviter} started an escrow deal on {site}.\n\n"
            f"Deal ID: {code}\nOpen it here: {url}\n\n"
            f"Never send funds anywhere except the address shown inside the deal room.\n")
    html = _shell(f"""
        <h2 style="margin:0 0 10px;font-size:19px">You have a new escrow deal</h2>
        <p style="color:#9aa0a8;font-size:14px;margin:0 0 18px">
          <b style="color:#e6e7ea">{escape(inviter)}</b> invited you to deal
          <code style="color:#8ea1ff">{escape(code)}</code>.</p>
        {_button(url, "Open deal room")}
        <p style="color:#7b818a;font-size:12.5px;margin-top:20px">
          Only ever pay the address shown inside the deal room.</p>""")
    return subject, text, html
