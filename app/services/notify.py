"""Notifications: in-app (the bell in the nav) and moderator email.

`deal_event()` runs inside the caller's transaction, so a notification exists
exactly when the state change it describes does. Emails are only sent after
the commit.
"""
from __future__ import annotations

import time

from .. import db, log, models, runtime

_logger = log.get("notify")

# kind: (title, body, who) - who: both | sender | receiver
DEAL_MESSAGES = {
    "invoiced": ("🧾 Invoice ready", "Send {amount} {symbol} to the escrow address.", "sender"),
    "payment_detected": ("⏳ Payment detected", "A payment reached the escrow address and is "
                         "confirming on the network.", "both"),
    "underpaid": ("⚠️ Payment is short", "Less than the invoice has arrived. The sender should "
                  "send the rest to the same address.", "both"),
    "funded": ("✅ Funds secured", "The escrow holds the funds. The receiver can deliver.", "both"),
    "released": ("💸 Funds released", "The payout has been sent to the receiver.", "both"),
    "refunded": ("↩️ Refund sent", "The funds were returned to the sender.", "both"),
    "disputed": ("⚠️ Dispute opened", "{actor} asked a moderator to step in. Funds are frozen.",
                 "both"),
    "late": ("⚠️ Late payment", "A payment arrived after the deal closed. A moderator will "
             "sort it out.", "both"),
    "expired": ("⌛ Invoice expired", "No payment arrived in time. The deal has expired.", "both"),
}


def deal_event(deal: dict, kind: str, actor: str = "") -> None:
    spec = DEAL_MESSAGES.get(kind)
    if spec is None:
        return
    title, body, who = spec
    asset = runtime.config.asset(deal["asset"]) if runtime.config else None
    amount = asset.fmt(int(deal.get("amount_units") or 0)) if asset else ""
    body = body.format(amount=amount, symbol=asset.symbol if asset else "", actor=actor or "A trader")
    recipients = {"both": models.participants(deal), "sender": [deal["sender_id"]],
                  "receiver": [deal["receiver_id"]]}[who]
    now = time.time()
    for user_id in {u for u in recipients if u}:
        db.execute("INSERT INTO notifications(user_id, deal_id, kind, title, body, created_at)"
                   " VALUES (?,?,?,?,?,?)",
                   (user_id, deal["id"], kind, f"{title} · {deal['code']}", body, now))


def admin_alert(title: str, body: str, deal_id: int | None = None) -> None:
    """In-app for every moderator, plus email to MOD_ALERT_EMAILS."""
    now = time.time()
    try:
        for row in db.query("SELECT id FROM users WHERE is_admin = 1 AND banned = 0"):
            db.execute("INSERT INTO notifications(user_id, deal_id, kind, title, body, created_at)"
                       " VALUES (?,?,?,?,?,?)", (row["id"], deal_id, "admin", title, body, now))
    except Exception:
        _logger.exception("could not store admin notification")
    config = runtime.config
    if not config or not config.MOD_ALERT_EMAILS:
        return
    from .mailer import admin_alert_email
    code = models.deal_by_id(deal_id)["code"] if deal_id else ""
    url = f"{config.BASE_URL}/admin" + (f"?deal={code}" if code else "")
    subject, text, html = admin_alert_email(config.SITE_NAME, title, body, url)

    def send():
        for address in config.MOD_ALERT_EMAILS:
            runtime.mailer.send(address, subject, text, html)
    db.after_commit(send)


def alert_moderators(code: str, opener: str, reason: str) -> None:
    config = runtime.config
    try:
        deal = models.deal_by_code(code)
        admin_alert(f"Dispute on {code}", f"Opened by {opener}: {reason[:500]}", deal["id"])
    except Exception:
        _logger.exception("could not alert moderators about %s", code)
    if not config or not config.MOD_ALERT_EMAILS:
        return
    from .mailer import dispute_alert_email
    subject, text, html = dispute_alert_email(config.SITE_NAME, code, opener, reason[:600],
                                              f"{config.BASE_URL}/admin?deal={code}")
    for address in config.MOD_ALERT_EMAILS:
        runtime.mailer.send(address, subject, text, html)


def email_invite(code: str, inviter: str, email: str) -> None:
    config = runtime.config
    from .mailer import deal_invite_email
    subject, text, html = deal_invite_email(config.SITE_NAME, inviter, code,
                                            f"{config.BASE_URL}/deal/{code}")
    runtime.mailer.send(email, subject, text, html)


# ------------------------------------------------------------------- reads --
def unread_count(user_id: int) -> int:
    return db.scalar("SELECT COUNT(*) FROM notifications WHERE user_id = ? AND read_at IS NULL",
                     (user_id,), 0)


def recent(user_id: int, limit: int = 30) -> list[dict]:
    rows = db.query(
        "SELECT n.*, d.code FROM notifications n LEFT JOIN deals d ON d.id = n.deal_id "
        "WHERE n.user_id = ? ORDER BY n.id DESC LIMIT ?", (user_id, limit))
    return [{"id": r["id"], "kind": r["kind"], "title": r["title"], "body": r["body"],
             "deal": r["code"], "created_at": r["created_at"], "read": r["read_at"] is not None}
            for r in rows]


def mark_read(user_id: int, ids=None) -> None:
    now = time.time()
    if ids:
        ids = [int(i) for i in ids][:200]
        db.execute(f"UPDATE notifications SET read_at = ? WHERE user_id = ? AND read_at IS NULL "
                   f"AND id IN ({db.placeholders(ids)})", (now, user_id, *ids))
    else:
        db.execute("UPDATE notifications SET read_at = ? WHERE user_id = ? AND read_at IS NULL",
                   (now, user_id))
