"""Check the SMTP settings in .env by sending yourself a real email.

    python tools/mailtest.py you@example.com

Prints the exact server conversation on failure, because "it didn't arrive" is
the least useful error in email. Sends the same sign-in template the site uses,
so if this lands in your inbox, real sign-in codes will too.
"""
from __future__ import annotations

import os
import smtplib
import ssl
import sys
import time
from email.message import EmailMessage
from email.utils import formataddr, parseaddr

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import Config                          # noqa: E402
from app.mailer import login_code_email                # noqa: E402


def fail(message: str, hint: str = "") -> None:
    print(f"\n  FAILED  {message}")
    if hint:
        print(f"          {hint}")
    sys.exit(1)


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit("usage: python tools/mailtest.py you@example.com")
    to = sys.argv[1].strip()
    cfg = Config()

    print("\nSMTP settings from .env")
    print(f"  host      : {cfg.SMTP_HOST or '(not set)'}")
    print(f"  port      : {cfg.SMTP_PORT}")
    print(f"  user      : {cfg.SMTP_USER or '(none)'}")
    print(f"  password  : {'set (' + str(len(cfg.SMTP_PASS)) + ' chars)' if cfg.SMTP_PASS else '(none)'}")
    print(f"  encryption: {'SSL' if cfg.SMTP_SSL else ('STARTTLS' if cfg.SMTP_TLS else 'none')}")
    print(f"  from      : {cfg.MAIL_FROM}")
    print(f"  sending to: {to}\n")

    if not cfg.SMTP_HOST:
        fail("SMTP_HOST is empty, so the site prints sign-in codes to the "
             "console instead of emailing them.",
             "Set SMTP_HOST / SMTP_USER / SMTP_PASS in .env and try again.")

    sender = parseaddr(cfg.MAIL_FROM)[1] or cfg.SMTP_USER
    if cfg.SMTP_USER and sender and "gmail.com" in cfg.SMTP_HOST.lower() \
            and sender.lower() != cfg.SMTP_USER.lower():
        print(f"  note: Gmail ignores a From address that is not the account "
              f"itself.\n        MAIL_FROM should use {cfg.SMTP_USER}\n")

    subject, text, html = login_code_email(cfg.SITE_NAME, "123456",
                                           cfg.LOGIN_CODE_TTL_MINUTES)
    subject = f"[test] {subject}"
    message = EmailMessage()
    message["From"] = formataddr((parseaddr(cfg.MAIL_FROM)[0] or cfg.SITE_NAME, sender))
    message["To"] = to
    message["Subject"] = subject
    message.set_content(text + "\n(This is a test from tools/mailtest.py.)")
    message.add_alternative(html, subtype="html")

    started = time.time()
    try:
        if cfg.SMTP_SSL:
            server = smtplib.SMTP_SSL(cfg.SMTP_HOST, cfg.SMTP_PORT, timeout=25,
                                      context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(cfg.SMTP_HOST, cfg.SMTP_PORT, timeout=25)
        with server:
            server.set_debuglevel(0)
            print("  connected")
            if not cfg.SMTP_SSL and cfg.SMTP_TLS:
                server.starttls(context=ssl.create_default_context())
                print("  STARTTLS negotiated")
            if cfg.SMTP_USER:
                server.login(cfg.SMTP_USER, cfg.SMTP_PASS)
                print("  authenticated")
            server.send_message(message)
            print("  message accepted by the server")
    except smtplib.SMTPAuthenticationError as exc:
        fail(f"the server rejected those credentials ({exc.smtp_code})",
             "Gmail needs an App Password, not your normal password: enable "
             "2-step verification, then create one at "
             "myaccount.google.com/apppasswords and paste it without spaces.")
    except smtplib.SMTPRecipientsRefused:
        fail(f"the server refused the recipient {to}")
    except smtplib.SMTPSenderRefused as exc:
        fail(f"the server refused the From address ({sender})",
             f"{exc.smtp_error}. Most providers only let you send as the "
             f"account you logged in with.")
    except (smtplib.SMTPConnectError, OSError, TimeoutError) as exc:
        fail(f"could not reach {cfg.SMTP_HOST}:{cfg.SMTP_PORT} ({exc})",
             "Check the host and port, and that your network or antivirus is "
             "not blocking outbound SMTP. Try port 465 with SMTP_SSL=true.")
    except smtplib.SMTPException as exc:
        fail(str(exc))

    print(f"\n  OK — sent in {time.time() - started:.1f}s. "
          f"Check {to} (including spam).")
    print("  If it landed in spam, that is deliverability, not configuration: "
          "use a\n  transactional provider with your own domain (SPF + DKIM) "
          "before launch.\n")


if __name__ == "__main__":
    main()
