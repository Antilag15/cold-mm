"""The deal lifecycle up to funding, plus cancel, dispute, chat and ratings.

    awaiting_partner -> roles -> role_confirm -> tos -> amount
      -> awaiting_payment -> confirming -> funded -> ... (services/payouts.py)

Every action runs in one `db.transaction()`: the deal is read after the write
lock is taken, checked, changed and its events written, all or nothing. Work
that needs the network (a price quote) happens before the transaction opens.
"""
from __future__ import annotations

import re
import secrets
import time
from decimal import Decimal

from .. import db, log, models, runtime
from ..assets import fee_percent
from ..domain import states
from ..domain.amounts import AmountError, format_usd, parse_usd
from ..domain.fees import preview as fee_preview
from ..errors import Conflict, Forbidden, RateLimited, Unavailable, ValidationError
from . import notify

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"      # no 0/O or 1/I to misread
MAX_TOS_EDITS = 3
MAX_DETAILS = 2000
MAX_TOS = 4000
MAX_MESSAGE_LENGTH = 1500
INVITES_PER_HOUR = 10


def cfg():
    return runtime.config


def _require_member(deal: dict, user) -> None:
    if user["is_admin"]:
        return
    if user["id"] not in models.participants(deal):
        raise Forbidden("You are not part of this deal.")


def _require_participant(deal: dict, user) -> None:
    """Stricter than _require_member: moderators do not count."""
    if user["id"] not in models.participants(deal):
        raise Forbidden("Only the two traders can do that.")


def _touch(deal: dict) -> dict:
    """Push the idle-ticket expiry out while a deal is still being set up."""
    if deal["status"] in states.SETUP:
        return models.update(deal, expires_at=time.time() + cfg().TICKET_IDLE_MINUTES * 60)
    return deal


def _code(ticket: int) -> str:
    body = "".join(secrets.choice(ALPHABET) for _ in range(12))
    return f"{cfg().DEAL_PREFIX}-{ticket % 100}-{body}"


def _asset(asset_id: str, require_enabled: bool = True):
    asset = cfg().asset(asset_id)
    if asset is None or (require_enabled and not asset.enabled):
        raise ValidationError("Pick one of the available coins.")
    if require_enabled:
        from .health import blocked_reason
        if blocked_reason(asset.id):
            raise Unavailable(f"{asset.label} is temporarily unavailable. Pick another coin "
                              f"or try again later.")
    return asset


def default_asset_id() -> str:
    enabled = cfg().enabled_assets()
    if not enabled:
        raise Unavailable("No coin is available for escrow right now.")
    return enabled[0].id


# ----------------------------------------------------------- create / join --
def create(user, details: str, invite: str = "", asset_id: str = "") -> dict:
    details = str(details or "").strip()
    if len(details) < 2:
        raise ValidationError("Describe what the deal is for.")
    if len(details) > MAX_DETAILS:
        raise ValidationError(f"Deal details are too long ({MAX_DETAILS} characters max).")
    asset = _asset(asset_id or default_asset_id())
    invite = str(invite or "").strip()
    # Resolved before the ticket exists: a typo must not leave an orphan deal.
    target = _resolve_invite(user, invite) if invite else None

    with db.transaction():
        open_count = db.scalar(
            f"SELECT COUNT(*) FROM deals WHERE creator_id = ? AND deleted_at IS NULL "
            f"AND status IN ({db.placeholders(states.OPEN)})", (user["id"], *states.OPEN), 0)
        if open_count >= cfg().MAX_OPEN_DEALS:
            raise Conflict(f"You already have {cfg().MAX_OPEN_DEALS} open deals. "
                           f"Finish or close one first.")
        ticket = db.next_counter("ticket", 13000)
        now = time.time()
        cur = db.execute(
            "INSERT INTO deals(code, ticket, status, details, creator_id, asset,"
            " created_at, updated_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (_code(ticket), ticket, "awaiting_partner", details, user["id"], asset.id,
             now, now, now + cfg().TICKET_IDLE_MINUTES * 60))
        deal = models.deal_by_id(cur.lastrowid)
        models.event(deal["id"], "deal.created", {
            "creator": user["username"], "details": details, "ticket": ticket,
            "asset": asset.id, "asset_label": asset.label})
        models.event(deal["id"], "guidelines", {})
        if invite:
            deal = _apply_invite(deal, user, target, invite)
    log.event("info", f"deal {deal['code']} opened by {user['username']}",
              f"{asset.id} · {details[:40]}", deal=deal["code"])
    return deal


def _resolve_invite(user, handle: str):
    """An account (returned) or a plain email address (None)."""
    handle = str(handle or "").strip()
    if not handle:
        raise ValidationError("Enter a username or an email address.")
    target = models.find_user(handle)
    if target is not None:
        if target["id"] == user["id"]:
            raise ValidationError("You cannot invite yourself.")
        if target["banned"]:
            raise ValidationError("That account is suspended.")
        return target
    if handle.startswith("@") or "@" not in handle:
        raise ValidationError(f"No trader called @{handle.lstrip('@')[:30]}. Check the "
                              f"spelling, or invite them by email instead.")
    from .auth import valid_email
    if not valid_email(handle):
        raise ValidationError("Enter a valid username or email address.")
    return None


def _invite_budget(user) -> None:
    """Invites send email to addresses a user types, so they are rationed -
    otherwise the site is a free spam relay (audit S8)."""
    sent = db.scalar("SELECT COUNT(*) FROM events WHERE user_id = ? AND kind = 'invite.sent' "
                     "AND created_at > ?", (user["id"], time.time() - 3600), 0)
    if sent >= INVITES_PER_HOUR:
        raise RateLimited("You have sent a lot of invites this hour. Try again later.",
                          retry_after=600)


def _apply_invite(deal: dict, user, target, handle: str) -> dict:
    _invite_budget(user)
    if target is not None:
        # Reserved for that account; nobody else can take the seat.
        deal = models.update(deal, invite_user_id=target["id"], invite_email=target["email"])
        models.event(deal["id"], "invite.sent", {"username": target["username"]}, user["id"])
        email = target["email"]
    else:
        email = handle.strip().lower()
        deal = models.update(deal, invite_email=email, invite_user_id=None)
        models.event(deal["id"], "invite.sent", {"email": _mask_email(email)}, user["id"])
    code = deal["code"]
    db.after_commit(lambda: notify.email_invite(code, user["username"], email))
    return deal


def invite(deal_id: int, user, handle: str) -> dict:
    target = _resolve_invite(user, handle)
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        _require_participant(deal, user)
        if deal["partner_id"] or deal["status"] != "awaiting_partner":
            raise Conflict("This deal already has two participants.")
        deal = _apply_invite(deal, user, target, str(handle or ""))
        return _touch(deal)


def _mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    return (name[:1] if len(name) <= 2 else name[:2]) + "***@" + domain


def can_join(deal: dict, user) -> str | None:
    """Why `user` may not take the open seat, or None if they may."""
    if user["id"] in models.participants(deal):
        return None
    if deal["partner_id"]:
        return "This deal already has two participants."
    if deal["status"] != "awaiting_partner":
        return "This deal is no longer open to join."
    if deal["invite_user_id"] and deal["invite_user_id"] != user["id"]:
        return "This deal is reserved for another trader."
    if (not deal["invite_user_id"] and deal["invite_email"]
            and deal["invite_email"].lower() != user["email"].lower()):
        return "This deal was invited to a different email address."
    return None


def join(deal_id: int, user) -> dict:
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        if user["id"] in models.participants(deal):
            return deal
        reason = can_join(deal, user)
        if reason:
            raise Forbidden(reason)
        deal = models.move(deal, "roles", partner_id=user["id"])
        deal = _touch(deal)
        models.event(deal["id"], "deal.joined", {"user": user["username"]}, user["id"])
        models.event(deal["id"], "roles.prompt", {})
        return deal


# ------------------------------------------------------------------- roles --
def pick_role(deal_id: int, user, choice: str) -> dict:
    choice = str(choice or "").lower()
    if choice not in ("sending", "receiving", "reset"):
        raise ValidationError("Pick Sending or Receiving.")
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        _require_participant(deal, user)
        if deal["status"] not in ("roles", "role_confirm"):
            raise Conflict("Roles are already locked for this deal.")
        picks = models.json_field(deal, "role_picks")
        key = str(user["id"])
        if choice == "reset":
            picks.pop(key, None)
            deal = models.move(deal, "roles", role_picks=picks, role_confirms={},
                               sender_id=None, receiver_id=None)
            models.event(deal["id"], "roles.picked", {"user": user["username"], "choice": "Reset"},
                         user["id"])
            return _touch(deal)
        partner = models.other_party(deal, user["id"])
        if partner and picks.get(str(partner)) == choice:
            raise Conflict(f"Your trading partner already selected {choice.title()}. "
                           f"One of you must take the other role.")
        picks[key] = choice
        fields = {"role_picks": picks, "role_confirms": {}}
        both = len(picks) == 2 and len(set(picks.values())) == 2
        if both:
            fields["sender_id"] = next(int(k) for k, v in picks.items() if v == "sending")
            fields["receiver_id"] = next(int(k) for k, v in picks.items() if v == "receiving")
        deal = models.move(deal, "role_confirm" if both else "roles", **fields)
        models.event(deal["id"], "roles.picked",
                     {"user": user["username"], "choice": choice.title()}, user["id"])
        if both:
            models.event(deal["id"], "roles.summary", {
                "sender": models.username(deal["sender_id"]),
                "receiver": models.username(deal["receiver_id"])})
        return _touch(deal)


def confirm_roles(deal_id: int, user, correct: bool) -> dict:
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        _require_participant(deal, user)
        if deal["status"] != "role_confirm":
            raise Conflict("Nothing to confirm right now.")
        if not correct:
            deal = models.move(deal, "roles", role_picks={}, role_confirms={},
                               sender_id=None, receiver_id=None)
            models.event(deal["id"], "roles.rejected", {"user": user["username"]}, user["id"])
            models.event(deal["id"], "roles.prompt", {})
            return _touch(deal)
        confirms = models.json_field(deal, "role_confirms")
        confirms[str(user["id"])] = True
        done = len(confirms) == 2
        deal = models.move(deal, "tos" if done else "role_confirm", role_confirms=confirms)
        models.event(deal["id"], "roles.confirmed", {"user": user["username"]}, user["id"])
        if done:
            models.event(deal["id"], "tos.prompt", {"receiver": models.username(deal["receiver_id"])})
        return _touch(deal)


# ------------------------------------------------------------------- terms --
def set_tos(deal_id: int, user, text: str) -> dict:
    text = str(text or "").strip()
    if len(text) < 3:
        raise ValidationError("Write the terms, or skip to use the default terms.")
    if len(text) > MAX_TOS:
        raise ValidationError(f"Terms are too long ({MAX_TOS} characters max).")
    if re.fullmatch(r"[\s\W]*no\s*refunds?[\s\W]*", text, re.I):
        raise ValidationError("'No refund' on its own is not valid terms - describe the "
                              "product, costs and requirements.")
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        _require_participant(deal, user)
        if deal["status"] != "tos":
            raise Conflict("The terms stage is already finished.")
        if user["id"] != deal["receiver_id"]:
            raise Forbidden("Only the receiver sets the terms of service.")
        if deal["tos_edits"] >= MAX_TOS_EDITS:
            raise Conflict(f"You have reached the limit of {MAX_TOS_EDITS} edits.")
        edits = deal["tos_edits"] + 1
        deal = models.update(deal, tos_text=text, tos_edits=edits, tos_accepts={})
        models.event(deal["id"], "tos.set", {"user": user["username"], "text": text,
                                             "edits_left": MAX_TOS_EDITS - edits}, user["id"])
        return _touch(deal)


def skip_tos(deal_id: int, user) -> dict:
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        _require_participant(deal, user)
        if deal["status"] != "tos":
            raise Conflict("The terms stage is already finished.")
        if user["id"] != deal["receiver_id"]:
            raise Forbidden("Only the receiver can skip custom terms.")
        deal = models.update(deal, tos_text="")
        models.event(deal["id"], "tos.skipped", {"user": user["username"]}, user["id"])
        return accept_tos(deal_id, user, True)


def accept_tos(deal_id: int, user, accepted: bool) -> dict:
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        _require_participant(deal, user)
        if deal["status"] != "tos":
            raise Conflict("The terms stage is already finished.")
        if not accepted:
            deal = models.update(deal, tos_accepts={})
            models.event(deal["id"], "tos.rejected", {"user": user["username"]}, user["id"])
            return _touch(deal)
        accepts = models.json_field(deal, "tos_accepts")
        accepts[str(user["id"])] = True
        done = len(accepts) == 2
        deal = models.move(deal, "amount" if done else "tos", tos_accepts=accepts)
        models.event(deal["id"], "tos.accepted", {"user": user["username"]}, user["id"])
        if done:
            models.event(deal["id"], "amount.prompt", {})
        return _touch(deal)


# ------------------------------------------------------------ coin + amount --
SET_ASSET_STATUSES = ("awaiting_partner", "roles", "role_confirm", "tos", "amount")


def set_asset(deal_id: int, user, asset_id: str) -> dict:
    """Either party may change the coin until the invoice exists. Changing it
    clears any amount confirmations: both confirm amount *and* coin together."""
    asset = _asset(asset_id)
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        _require_participant(deal, user)
        if deal["status"] not in SET_ASSET_STATUSES:
            raise Conflict("The coin is locked once the invoice has been issued.")
        if deal["asset"] == asset.id:
            return deal
        deal = models.update(deal, asset=asset.id, amount_confirms={})
        models.event(deal["id"], "asset.changed", {
            "user": user["username"], "asset": asset.id, "label": asset.label,
            "network": asset.network.name}, user["id"])
        return _touch(deal)


def _not_amount_stage(deal) -> str:
    if deal["status"] in ("awaiting_partner", "roles", "role_confirm", "tos"):
        return "Agree the roles and terms first; the amount comes next."
    return "The amount is already locked in."


def propose_amount(deal_id: int, user, usd) -> dict:
    """The sender states the USD amount; the receiver confirms it."""
    try:
        cents = parse_usd(usd)
    except AmountError as exc:
        raise ValidationError(str(exc)) from None
    config = cfg()
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        _require_participant(deal, user)
        if deal["status"] != "amount":
            raise Conflict(_not_amount_stage(deal))
        if user["id"] != deal["sender_id"]:
            raise Forbidden("Only the sender states the deal amount - you are asked to confirm it.")
        asset = _asset(deal["asset"])
        low = config.MIN_DEAL_USD
        if asset.min_usd and asset.min_usd > low:
            low = asset.min_usd
        if cents < int(low * 100):
            raise ValidationError(f"The minimum for {asset.label} is {format_usd(int(low * 100))}.")
        if cents > int(config.MAX_DEAL_USD * 100):
            raise ValidationError(f"The maximum deal size is {format_usd(int(config.MAX_DEAL_USD * 100))}.")
        deal = models.update(deal, amount_usd_cents=cents,
                             amount_proposals={str(user["id"]): cents}, amount_confirms={})
        models.event(deal["id"], "amount.proposed", {
            "user": user["username"], "usd": cents / 100, "usd_text": format_usd(cents), "cents": cents,
            "asset": asset.id, "label": asset.label}, user["id"])
        return _touch(deal)


def confirm_amount(deal_id: int, user, correct: bool) -> dict:
    # A quote is fetched before the write lock is taken; it is only used if
    # this confirmation turns out to be the second one.
    peek = models.deal_by_id(deal_id)
    quote = None
    if correct and peek["status"] == "amount" and peek["amount_usd_cents"]:
        from . import pricing
        asset = _asset(peek["asset"])
        confirms = models.json_field(peek, "amount_confirms")
        if len(confirms) >= 1 and str(user["id"]) not in confirms:
            quote = pricing.invoice_price(asset)          # may raise Unavailable
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        _require_participant(deal, user)
        if deal["status"] != "amount":
            raise Conflict(_not_amount_stage(deal))
        if not deal["amount_usd_cents"]:
            raise Conflict("The sender has not stated the amount yet.")
        if not correct:
            deal = models.update(deal, amount_usd_cents=None, amount_proposals={},
                                 amount_confirms={})
            models.event(deal["id"], "amount.rejected", {"user": user["username"]}, user["id"])
            models.event(deal["id"], "amount.prompt", {})
            return _touch(deal)
        confirms = models.json_field(deal, "amount_confirms")
        confirms[str(user["id"])] = True
        deal = models.update(deal, amount_confirms=confirms)
        asset = _asset(deal["asset"])
        models.event(deal["id"], "amount.confirmed", {
            "user": user["username"], "usd": deal["amount_usd_cents"] / 100,
            "asset": asset.id, "label": asset.label}, user["id"])
        if len(confirms) < 2:
            return _touch(deal)
        if quote is None:
            from . import pricing
            quote = pricing.invoice_price(asset)
        from .funding import issue_invoice
        return issue_invoice(deal, asset, *quote)


# ---------------------------------------------------------- cancel / refund --
def request_cancel(deal_id: int, user, reason: str = "") -> dict:
    reason = str(reason or "").strip()[:400]
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        _require_participant(deal, user)
        status = deal["status"]
        if status in states.SETUP or status == "awaiting_payment":
            # Nothing has been seen at the address. Its address stays watched
            # for LATE_PAYMENT_WATCH_HOURS, so a payment already in flight is
            # caught and frozen for a moderator rather than lost (audit B4, B6).
            fields = {"closed_at": time.time(), "action": "cancel", "expires_at": None}
            if deal["deposit_address"]:
                fields.update(watch_until=time.time() + cfg().LATE_PAYMENT_WATCH_HOURS * 3600,
                              next_check_at=time.time())
            else:
                fields["next_check_at"] = None
            deal = models.move(deal, "cancelled", **fields)
            models.event(deal["id"], "deal.cancelled", {"user": user["username"], "reason": reason},
                         user["id"])
            return deal
        if status not in ("funded", "confirming", "cancel_requested"):
            raise Conflict("This deal cannot be cancelled right now.")
        requests_map = models.json_field(deal, "cancel_requests")
        requests_map[str(user["id"])] = reason or True
        agreed = len(requests_map) == 2
        deal = models.move(deal, "payout_address" if agreed else "cancel_requested",
                           cancel_requests=requests_map, action="refund",
                           payout_address="", next_check_at=None if agreed else deal["next_check_at"])
        models.event(deal["id"], "cancel.requested", {"user": user["username"], "reason": reason},
                     user["id"])
        if agreed:
            models.event(deal["id"], "cancel.agreed", {})
            models.event(deal["id"], "payout.prompt", {
                "who": models.username(deal["sender_id"]), "action": "Refund"})
        return deal


def withdraw_cancel(deal_id: int, user) -> dict:
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        _require_participant(deal, user)
        if deal["status"] != "cancel_requested":
            raise Conflict("There is no pending cancellation.")
        requests_map = models.json_field(deal, "cancel_requests")
        requests_map.pop(str(user["id"]), None)
        if requests_map:
            target, action = "cancel_requested", "refund"
        else:
            # Back where the request interrupted: a payment that had not yet
            # confirmed goes back to confirming, never straight to funded.
            target, action = ("funded" if deal["funded_at"] else "confirming"), ""
        fields = {"cancel_requests": requests_map, "action": action}
        if target == "confirming":
            fields["next_check_at"] = time.time()
        deal = models.move(deal, target, **fields)
        models.event(deal["id"], "cancel.withdrawn", {"user": user["username"]}, user["id"])
        return deal


# ----------------------------------------------------------------- disputes --
def open_dispute(deal_id: int, user, reason: str) -> dict:
    reason = str(reason or "").strip()[:1000]
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        _require_participant(deal, user)
        status = deal["status"]
        if status in states.CLOSED:
            raise Conflict("This deal is already closed.")
        if status == "disputed":
            raise Conflict("A moderator is already reviewing this deal.")
        if status == "paying":
            raise Conflict("The payout is being sent right now - wait for it to finish.")
        if status not in states.DISPUTABLE:
            raise Conflict("There are no funds in escrow to dispute yet. Cancel the deal instead.")
        deal = models.move(deal, "disputed", dispute_reason=reason, next_check_at=None)
        models.event(deal["id"], "dispute.opened", {"user": user["username"], "reason": reason},
                     user["id"])
        notify.deal_event(deal, "disputed", actor=user["username"])
        code, opener = deal["code"], user["username"]
        db.after_commit(lambda: notify.alert_moderators(code, opener, reason))
    log.event("warn", f"dispute opened on {deal['code']} by {user['username']}", reason[:60],
              deal=deal["code"])
    return deal


# ----------------------------------------------------------- chat + ratings --
def check_message(text, has_attachments: bool) -> str:
    text = str(text or "").strip()
    if not text and not has_attachments:
        raise ValidationError("Write a message or attach a file first.")
    if len(text) > MAX_MESSAGE_LENGTH:
        raise ValidationError(f"Message too long ({MAX_MESSAGE_LENGTH} characters max).")
    return text


def post_message(deal_id: int, user, text: str, stored_files=()) -> dict:
    text = check_message(text, bool(stored_files))
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        _require_member(deal, user)
        is_staff = bool(user["is_admin"]) and user["id"] not in models.participants(deal)
        rows = []
        for stored in stored_files:
            cur = db.execute(
                "INSERT INTO attachments(deal_id, user_id, filename, stored_name, mime, kind,"
                " size, sha256, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (deal["id"], user["id"], stored["filename"], stored["stored_name"],
                 stored["mime"], stored["kind"], stored["size"], stored["sha256"], time.time()))
            rows.append({"id": cur.lastrowid, **stored})
        event_id = models.event(deal["id"], "chat", {
            "user": user["username"], "text": text, "staff": is_staff,
            "role": "staff" if is_staff else models.role_of(deal, user["id"]),
            "attachments": [{"id": r["id"], "filename": r["filename"], "kind": r["kind"],
                             "size": r["size"], "mime": r["mime"]} for r in rows],
        }, user["id"])
        if rows:
            ids = [r["id"] for r in rows]
            db.execute(f"UPDATE attachments SET event_id = ? WHERE id IN ({db.placeholders(ids)})",
                       (event_id, *ids))
        db.execute("UPDATE deals SET last_message_at = ? WHERE id = ?", (time.time(), deal["id"]))
    return {"ok": True, "event_id": event_id}


def rate(deal_id: int, user, stars, comment: str = "") -> dict:
    try:
        stars = int(stars)
    except (TypeError, ValueError):
        raise ValidationError("Pick between 1 and 5 stars.") from None
    if not 1 <= stars <= 5:
        raise ValidationError("Pick between 1 and 5 stars.")
    comment = str(comment or "").strip()[:500]
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        # Participants only: a moderator's rating would land on whichever
        # trader other_party() happened to return (audit S11).
        _require_participant(deal, user)
        if deal["status"] not in ("completed", "refunded"):
            raise Conflict("You can rate a deal once it is closed.")
        target = models.other_party(deal, user["id"])
        existing = db.query("SELECT * FROM ratings WHERE deal_id = ? AND user_id = ?",
                            (deal["id"], user["id"]), one=True)
        if existing:
            db.execute("UPDATE ratings SET stars = ?, comment = ?, created_at = ? WHERE id = ?",
                       (stars, comment, time.time(), existing["id"]))
            if target:
                db.execute("UPDATE users SET rating_sum = rating_sum - ? + ? WHERE id = ?",
                           (existing["stars"], stars, target))
        else:
            db.execute("INSERT INTO ratings(deal_id, user_id, target_id, stars, comment, created_at)"
                       " VALUES (?,?,?,?,?,?)",
                       (deal["id"], user["id"], target, stars, comment, time.time()))
            if target:
                db.execute("UPDATE users SET rating_sum = rating_sum + ?, "
                           "rating_count = rating_count + 1 WHERE id = ?", (stars, target))
        models.event(deal["id"], "rating", {"user": user["username"], "stars": stars,
                                            "comment": comment}, user["id"])
    return models.deal_by_id(deal_id)


# ------------------------------------------------------------ housekeeping --
def expire_idle(deal_id: int) -> bool:
    """Close a ticket that was never invoiced after TICKET_IDLE_MINUTES of
    inactivity. Returns True when it expired."""
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        if deal["status"] not in states.SETUP or not deal["expires_at"] \
                or deal["expires_at"] > time.time():
            return False
        deal = models.move(deal, "expired", closed_at=time.time(), expires_at=None)
        models.event(deal["id"], "deal.expired", {})
        return True


def fee_summary(deal: dict) -> dict | None:
    """What the escrow will charge, shown before anyone pays."""
    asset = cfg().asset(deal["asset"])
    if asset is None:
        return None
    percent = fee_percent(asset) if deal["fee_percent"] is None else Decimal(deal["fee_percent"])
    has_fee_address = bool(cfg().fee_address(asset.family))
    summary = {"fee_percent": str(percent) if has_fee_address else "0",
               "network_fee": asset.fmt(asset.network_fee_units)
               if asset.is_token and has_fee_address else "0",
               "fee_note": ("Network fee is deducted from the payout." if not asset.is_token
                            else "Gas is covered; a flat network fee is deducted instead.")}
    if deal.get("amount_units"):
        units = int(deal["amount_units"])
        numbers = fee_preview(units, percent, asset.network_fee_units, asset.is_token,
                              has_fee_address)
        summary.update({k.replace("_units", ""): asset.fmt(v) for k, v in numbers.items()})
    return summary
