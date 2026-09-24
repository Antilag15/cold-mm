"""The escrow state machine.

Lifecycle
    awaiting_partner -> roles -> role_confirm -> tos -> amount
    -> awaiting_payment -> confirming -> funded
    -> release_confirm -> payout_address -> completed
    (or) funded -> cancel_requested -> payout_address -> refunded
    (or) any funded state -> disputed -> moderator resolves
"""
from __future__ import annotations

import os
import re
import secrets
import threading
import time
from contextlib import contextmanager

from flask import current_app

from . import bus, console, db, uploads
from .ltc import rates
from .ltc.chain import ChainError
from .ltc.tx import (TxError, create_sweep_transaction, to_ltc,
                     validate_address)
from .wallet import WalletError

ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"

OPEN_STATUSES = ("awaiting_partner", "roles", "role_confirm", "tos", "amount",
                 "awaiting_payment", "confirming", "funded", "release_confirm",
                 "payout_address", "paying", "cancel_requested", "disputed")
CLOSED_STATUSES = ("completed", "refunded", "cancelled", "expired")
FUNDED_STATUSES = ("funded", "release_confirm", "payout_address", "paying",
                   "cancel_requested", "disputed")
PRE_FUNDING_STATUSES = ("awaiting_partner", "roles", "role_confirm", "tos",
                        "amount")
# Where a dispute makes sense: coins are (or may be) at the escrow address and
# nothing is already moving them. `confirming` is included because an
# underpaid deal stops there and is told to contact a moderator.
DISPUTABLE_STATUSES = ("confirming", "funded", "release_confirm",
                       "payout_address", "cancel_requested")
# An invoice must not be priced from a quote older than this. The cached price
# is kept for display while the feeds are down; money waits for a fresh one.
INVOICE_PRICE_MAX_AGE = 15 * 60
MAX_TOS_EDITS = 3


class EscrowError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


# ---------------------------------------------------------------------------
# one writer per deal
#
# A deal's confirmations live in JSON columns that are read, changed and
# written back, and several steps (joining, invoicing, funding) are
# check-then-act. Two requests on the same deal at the same instant - both
# sides pressing Confirm together, or a button press racing the scan worker -
# could otherwise lose a confirmation or issue two invoices. Every state change
# runs under that deal's lock; reads never take it. Re-entrant, because an
# action can call another (skip_tos -> accept_tos, start_scan -> poll_funding).
# The app is one process by design (see deploy/coldmm.service), so an
# in-process lock is enough.
# ---------------------------------------------------------------------------
_deal_locks: dict[int, threading.RLock] = {}
_deal_locks_guard = threading.Lock()


@contextmanager
def deal_lock(deal_id: int):
    with _deal_locks_guard:
        lock = _deal_locks.get(int(deal_id))
        if lock is None:
            lock = _deal_locks[int(deal_id)] = threading.RLock()
    with lock:
        yield


def cfg():
    return current_app.config["APP_CONFIG"]


def wallet():
    return current_app.config["WALLET"]


def chain():
    return current_app.config["CHAIN"]


def mailer():
    return current_app.config["MAILER"]


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _code(ticket: int) -> str:
    body = "".join(secrets.choice(ALPHABET) for _ in range(12))
    return f"{cfg().DEAL_PREFIX}-{ticket % 100}-{body}"


def load(code_or_id) -> dict:
    row = None
    if isinstance(code_or_id, int) or str(code_or_id).isdigit():
        row = db.query("SELECT * FROM deals WHERE id = ?", (int(code_or_id),), one=True)
    if row is None:
        # Case-insensitive: DEAL_PREFIX may be mixed case, and codes get typed
        # by hand and pasted from chat. Upper-casing the lookup instead would
        # make every deal with a lower-case letter in its code unreachable.
        row = db.query("SELECT * FROM deals WHERE code = ? COLLATE NOCASE",
                       (str(code_or_id).strip(),), one=True)
    if row is None:
        raise EscrowError("Deal not found.", 404)
    return dict(row)


def save(deal_id: int, **fields) -> None:
    if not fields:
        return
    fields["updated_at"] = time.time()
    assignments = ", ".join(f"{k} = ?" for k in fields)
    db.execute(f"UPDATE deals SET {assignments} WHERE id = ?",
               (*fields.values(), deal_id))


def event(deal_id: int, kind: str, body: dict | None = None,
          user_id: int | None = None) -> int:
    cur = db.execute(
        "INSERT INTO events(deal_id, user_id, kind, body, created_at) "
        "VALUES (?,?,?,?,?)",
        (deal_id, user_id, kind, db.dumps(body or {}), time.time()))
    # Wake every open deal room: state cards arrive as fast as chat does.
    bus.publish(deal_id, {"event_id": cur.lastrowid, "kind": kind})
    return cur.lastrowid


def participants(deal: dict) -> list[int]:
    return [i for i in (deal["creator_id"], deal["partner_id"]) if i]


def require_member(deal: dict, user) -> None:
    if user["is_admin"]:
        return
    if user["id"] not in participants(deal):
        raise EscrowError("You are not part of this deal.", 403)


def other_party(deal: dict, user_id: int):
    for pid in participants(deal):
        if pid != user_id:
            return pid
    return None


def role_of(deal: dict, user_id: int) -> str:
    if deal["sender_id"] == user_id:
        return "sender"
    if deal["receiver_id"] == user_id:
        return "receiver"
    return "member"


def user_row(user_id):
    if not user_id:
        return None
    return db.query("SELECT * FROM users WHERE id = ?", (user_id,), one=True)


def user_rows(user_ids) -> dict:
    """Several accounts in one query. A deal room draws a name for every event
    in the transcript, and one SELECT per line does not scale."""
    wanted = {int(i) for i in user_ids if i}
    if not wanted:
        return {}
    rows = db.query(
        f"SELECT * FROM users WHERE id IN ({db.placeholders(wanted)})",
        tuple(wanted))
    return {row["id"]: row for row in rows}


def username(user_id) -> str:
    row = user_row(user_id)
    return row["username"] if row else "unknown"


def _touch_expiry(deal_id: int, minutes: int | None = None) -> None:
    minutes = minutes or cfg().PAYMENT_WINDOW_MINUTES
    save(deal_id, expires_at=time.time() + minutes * 60)


# ---------------------------------------------------------------------------
# creation / joining
# ---------------------------------------------------------------------------
MAX_OPEN_DEALS = 10


def create_deal(user, details: str, invite: str = "") -> dict:
    details = str(details or "").strip()
    if len(details) < 2:
        raise EscrowError("Describe what the deal is for.")
    if len(details) > 2000:
        raise EscrowError("Deal details are too long (2000 characters max).")
    invite = str(invite or "").strip()
    # Checked before the ticket exists: a typo in the invite used to leave an
    # orphan deal behind the error, and every retry opened another one.
    target = _resolve_invite(user, invite) if invite else None

    open_count = db.query(
        "SELECT COUNT(*) AS n FROM deals WHERE creator_id = ? AND status IN "
        f"({db.placeholders(OPEN_STATUSES)})",
        (user["id"], *OPEN_STATUSES), one=True)["n"]
    if open_count >= MAX_OPEN_DEALS:
        raise EscrowError(f"You already have {MAX_OPEN_DEALS} open deals.")

    ticket = db.next_counter("ticket", 13000)
    now = time.time()
    cur = db.execute(
        "INSERT INTO deals(code, ticket, status, details, creator_id,"
        " created_at, updated_at, expires_at) VALUES (?,?,?,?,?,?,?,?)",
        (_code(ticket), ticket, "awaiting_partner", details, user["id"],
         now, now, now + cfg().PAYMENT_WINDOW_MINUTES * 60))
    deal = load(cur.lastrowid)

    console.event("info", f"deal {deal['code']} opened by {user['username']}",
                  details[:48])
    event(deal["id"], "deal.created", {
        "creator": user["username"], "details": details, "ticket": ticket})
    event(deal["id"], "guidelines", {})

    if invite:
        _apply_invite(deal, user, target, invite)
        deal = load(deal["id"])
    return deal


def find_user(handle: str):
    """Look a trader up by @username or by email. Usernames are unique and
    stored lower case, so the match is case-insensitive either way."""
    handle = str(handle or "").strip().lstrip("@").lower()
    if not handle:
        return None
    return db.query(
        "SELECT * FROM users WHERE lower(username) = ? OR lower(email) = ?",
        (handle, handle), one=True)


def _resolve_invite(user, handle: str):
    """Who an invite is for: an account (returned) or a plain email address
    (None). Raises if it is neither."""
    handle = str(handle or "").strip()
    if not handle:
        raise EscrowError("Enter a username or an email address.")

    target = find_user(handle)
    if target is not None:
        if target["id"] == user["id"]:
            raise EscrowError("You cannot invite yourself.")
        if target["banned"]:
            raise EscrowError("That account is suspended.")
        return target

    if handle.startswith("@") or "@" not in handle:
        raise EscrowError(f"No trader called @{handle.lstrip('@')}. Check the "
                          f"spelling, or invite them by email instead.")
    from .auth import valid_email
    if not valid_email(handle):
        raise EscrowError("Enter a valid username or email address.")
    return None


def _apply_invite(deal: dict, user, target, handle: str) -> None:
    if target is not None:
        # A username invite is reserved for that account; nobody else can
        # take the seat.
        save(deal["id"], invite_user_id=target["id"], invite_email=target["email"])
        event(deal["id"], "invite.sent", {"username": target["username"]}, user["id"])
        _email_invite(deal, user, target["email"])
        return
    email = handle.strip().lower()
    save(deal["id"], invite_email=email, invite_user_id=None)
    event(deal["id"], "invite.sent", {"email": _mask_email(email)}, user["id"])
    _email_invite(deal, user, email)


def invite_partner(deal: dict, user, handle: str) -> dict:
    """Invite by @username or email."""
    require_member(deal, user)
    if deal["partner_id"]:
        raise EscrowError("This deal already has two participants.")
    _apply_invite(deal, user, _resolve_invite(user, handle), str(handle or ""))
    return load(deal["id"])


def _email_invite(deal: dict, user, email: str) -> None:
    from .mailer import deal_invite_email
    url = f"{cfg().BASE_URL}/deal/{deal['code']}"
    subject, text, html = deal_invite_email(
        cfg().SITE_NAME, user["username"], deal["code"], url)
    mailer().send(email, subject, text, html)


def _mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    if len(name) <= 2:
        return name[:1] + "***@" + domain
    return name[:2] + "***@" + domain


def join_deal(user, code: str) -> dict:
    deal = load(code)
    if user["id"] in participants(deal):
        return deal
    if deal["partner_id"]:
        raise EscrowError("This deal already has two participants.", 403)
    if deal["status"] != "awaiting_partner":
        raise EscrowError("This deal is no longer open to join.", 403)
    if deal["invite_user_id"] and deal["invite_user_id"] != user["id"]:
        raise EscrowError(
            f"This deal is reserved for @{username(deal['invite_user_id'])}.", 403)
    if (not deal["invite_user_id"] and deal["invite_email"]
            and deal["invite_email"] != user["email"].lower()):
        raise EscrowError("This deal was invited to a different email address.", 403)

    # Claim the seat atomically so two people cannot join the same deal.
    claimed = db.execute(
        "UPDATE deals SET partner_id = ?, status = 'roles', updated_at = ? "
        "WHERE id = ? AND partner_id IS NULL AND status = 'awaiting_partner'",
        (user["id"], time.time(), deal["id"]))
    if claimed.rowcount == 0:
        raise EscrowError("This deal already has two participants.", 403)
    _touch_expiry(deal["id"])
    event(deal["id"], "deal.joined", {"user": user["username"]}, user["id"])
    event(deal["id"], "roles.prompt", {})
    return load(deal["id"])


# ---------------------------------------------------------------------------
# roles
# ---------------------------------------------------------------------------
def pick_role(deal: dict, user, choice: str) -> dict:
    require_member(deal, user)
    if deal["status"] not in ("roles", "role_confirm"):
        raise EscrowError("Roles are already locked for this deal.")
    choice = (choice or "").lower()
    if choice not in ("sending", "receiving", "reset"):
        raise EscrowError("Pick Sending or Receiving.")

    picks = db.loads(deal["role_picks"])
    key = str(user["id"])
    if choice == "reset":
        picks.pop(key, None)
        save(deal["id"], role_picks=db.dumps(picks), role_confirms="{}",
             sender_id=None, receiver_id=None, status="roles")
        event(deal["id"], "roles.picked", {"user": user["username"], "choice": "Reset"},
              user["id"])
        return load(deal["id"])

    partner = other_party(deal, user["id"])
    if partner and picks.get(str(partner)) == choice:
        raise EscrowError(
            f"Your trading partner already selected {choice.title()}. "
            "One of you must take the other role.")

    picks[key] = choice
    save(deal["id"], role_picks=db.dumps(picks), role_confirms="{}")
    event(deal["id"], "roles.picked",
          {"user": user["username"], "choice": choice.title()}, user["id"])

    deal = load(deal["id"])
    picks = db.loads(deal["role_picks"])
    if len(picks) == 2 and len(set(picks.values())) == 2:
        sender = next(int(k) for k, v in picks.items() if v == "sending")
        receiver = next(int(k) for k, v in picks.items() if v == "receiving")
        save(deal["id"], sender_id=sender, receiver_id=receiver,
             status="role_confirm")
        event(deal["id"], "roles.summary",
              {"sender": username(sender), "receiver": username(receiver)})
    return load(deal["id"])


def confirm_roles(deal: dict, user, correct: bool) -> dict:
    require_member(deal, user)
    if deal["status"] != "role_confirm":
        raise EscrowError("Nothing to confirm right now.")
    if not correct:
        save(deal["id"], status="roles", role_picks="{}", role_confirms="{}",
             sender_id=None, receiver_id=None)
        event(deal["id"], "roles.rejected", {"user": user["username"]}, user["id"])
        event(deal["id"], "roles.prompt", {})
        return load(deal["id"])

    confirms = db.loads(deal["role_confirms"])
    confirms[str(user["id"])] = True
    save(deal["id"], role_confirms=db.dumps(confirms))
    event(deal["id"], "roles.confirmed", {"user": user["username"]}, user["id"])

    if len(confirms) == 2:
        save(deal["id"], status="tos")
        event(deal["id"], "tos.prompt", {"receiver": username(deal["receiver_id"])})
        _touch_expiry(deal["id"])
    return load(deal["id"])


# ---------------------------------------------------------------------------
# terms of service
# ---------------------------------------------------------------------------
def set_tos(deal: dict, user, text: str) -> dict:
    require_member(deal, user)
    if deal["status"] != "tos":
        raise EscrowError("The terms stage is already finished.")
    if user["id"] != deal["receiver_id"]:
        raise EscrowError("Only the receiver sets the terms of service.", 403)
    text = str(text or "").strip()
    if len(text) < 3:
        raise EscrowError("Write the terms, or skip to use the default terms.")
    if len(text) > 4000:
        raise EscrowError("Terms are too long (4000 characters max).")
    if deal["tos_edits"] >= MAX_TOS_EDITS:
        raise EscrowError(f"You have reached the limit of {MAX_TOS_EDITS} edits.")
    if re.fullmatch(r"[\s\W]*no\s*refunds?[\s\W]*", text, re.I):
        raise EscrowError(
            "'No refund' on its own is not a valid TOS - disclose the product, "
            "costs and requirements.")

    edits = deal["tos_edits"] + 1
    save(deal["id"], tos_text=text, tos_edits=edits, tos_accepts="{}")
    event(deal["id"], "tos.set",
          {"user": user["username"], "text": text,
           "edits_left": MAX_TOS_EDITS - edits}, user["id"])
    return load(deal["id"])


def skip_tos(deal: dict, user) -> dict:
    require_member(deal, user)
    if deal["status"] != "tos":
        raise EscrowError("The terms stage is already finished.")
    if user["id"] != deal["receiver_id"]:
        raise EscrowError("Only the receiver can skip custom terms.", 403)
    save(deal["id"], tos_text="")
    event(deal["id"], "tos.skipped", {"user": user["username"]}, user["id"])
    return accept_tos(load(deal["id"]), user, True)


def accept_tos(deal: dict, user, accepted: bool) -> dict:
    require_member(deal, user)
    if deal["status"] != "tos":
        raise EscrowError("The terms stage is already finished.")
    if not accepted:
        event(deal["id"], "tos.rejected", {"user": user["username"]}, user["id"])
        save(deal["id"], tos_accepts="{}")
        return load(deal["id"])

    accepts = db.loads(deal["tos_accepts"])
    accepts[str(user["id"])] = True
    save(deal["id"], tos_accepts=db.dumps(accepts))
    event(deal["id"], "tos.accepted", {"user": user["username"]}, user["id"])

    if len(accepts) == 2:
        save(deal["id"], status="amount")
        event(deal["id"], "amount.prompt", {})
        _touch_expiry(deal["id"])
    return load(deal["id"])


# ---------------------------------------------------------------------------
# amount
# ---------------------------------------------------------------------------
def propose_amount(deal: dict, user, usd) -> dict:
    """The sender states the amount; the receiver only confirms it."""
    require_member(deal, user)
    if deal["status"] != "amount":
        raise EscrowError("The amount is already locked in.")
    if user["id"] != deal["sender_id"] and not user["is_admin"]:
        raise EscrowError("Only the sender states the deal amount - you are "
                          "asked to confirm it.", 403)
    try:
        usd = round(float(usd), 2)
    except (TypeError, ValueError):
        raise EscrowError("Enter the amount in USD, for example 100.59")
    if usd < cfg().MIN_DEAL_USD:
        raise EscrowError(f"Minimum deal size is ${cfg().MIN_DEAL_USD:.2f}.")
    if usd > cfg().MAX_DEAL_USD:
        raise EscrowError(f"Maximum deal size is ${cfg().MAX_DEAL_USD:,.2f}.")

    save(deal["id"], amount_usd=usd,
         amount_proposals=db.dumps({str(user["id"]): usd}),
         amount_confirms="{}")
    event(deal["id"], "amount.proposed",
          {"user": user["username"], "usd": usd}, user["id"])
    event(deal["id"], "amount.matched", {"usd": usd})
    return load(deal["id"])


def confirm_amount(deal: dict, user, correct: bool) -> dict:
    require_member(deal, user)
    if deal["status"] != "amount":
        raise EscrowError("The amount is already locked in.")
    if not deal["amount_usd"]:
        raise EscrowError("Both parties must state the same amount first.")
    if not correct:
        save(deal["id"], amount_usd=None, amount_proposals="{}", amount_confirms="{}")
        event(deal["id"], "amount.rejected", {"user": user["username"]}, user["id"])
        event(deal["id"], "amount.prompt", {})
        return load(deal["id"])

    confirms = db.loads(deal["amount_confirms"])
    confirms[str(user["id"])] = True
    save(deal["id"], amount_confirms=db.dumps(confirms))
    event(deal["id"], "amount.confirmed", {"user": user["username"]}, user["id"])

    if len(confirms) == 2:
        try:
            return issue_invoice(load(deal["id"]))
        except EscrowError:
            # No invoice, so take this confirmation back. Otherwise both sides
            # read as confirmed, the stage offers no buttons, and the deal is
            # stuck with nobody able to ask for the invoice again.
            confirms.pop(str(user["id"]), None)
            save(deal["id"], amount_confirms=db.dumps(confirms))
            raise
    return load(deal["id"])


# ---------------------------------------------------------------------------
# invoice + funding
# ---------------------------------------------------------------------------
def issue_invoice(deal: dict) -> dict:
    if deal["deposit_address"]:
        return deal
    fallback = cfg().LTC_PRICE_FALLBACK
    price = rates.get_price(fallback)
    if (price["source"] != "configured"
            and time.time() - price["at"] > INVOICE_PRICE_MAX_AGE):
        # The feeds have been down long enough that the cached quote is no
        # longer a price. Use the operator's configured one, or refuse.
        price = {"price": fallback, "source": "configured"}
    if not price["price"]:
        raise EscrowError("Live LTC pricing is unavailable, try again shortly.", 503)

    litoshi = rates.usd_to_litoshi(deal["amount_usd"], price["price"])
    index = db.next_counter("deposit_index", -1)
    address = wallet().address(index)

    save(deal["id"], status="awaiting_payment", deposit_index=index,
         deposit_address=address, amount_litoshi=litoshi,
         rate_usd=price["price"],
         expires_at=time.time() + cfg().PAYMENT_WINDOW_MINUTES * 60)
    console.event("money",
                  f"deal {deal['code']} invoiced ${deal['amount_usd']:.2f}",
                  f"{to_ltc(litoshi)} LTC to {address} (index {index})")
    event(deal["id"], "invoice", {
        "address": address,
        "amount_ltc": to_ltc(litoshi),
        "amount_usd": deal["amount_usd"],
        "rate": round(price["price"], 2),
        "sender": username(deal["sender_id"]),
        "expires_minutes": cfg().PAYMENT_WINDOW_MINUTES,
    })
    event(deal["id"], "invoice.reminder", {"sender": username(deal["sender_id"])})
    return load(deal["id"])


def poll_funding(deal: dict, force: bool = False) -> dict:
    """Check the chain for deposits. Safe to call often; cached per deal."""
    if deal["status"] not in ("awaiting_payment", "confirming"):
        return deal
    if not deal["deposit_address"]:
        return deal

    # This is the only place that decides how often one deal may be looked up.
    # An open scan window polls through here every SCAN_POLL_SECONDS; `force`
    # (a person pressing the button) shortens the gap to a couple of seconds
    # but never removes it, so a double click costs nothing.
    cache = current_app.config.setdefault("POLL_CACHE", {})
    now = time.time()
    last = cache.get(deal["id"], 0)
    gap = 2 if force else cfg().SCAN_POLL_SECONDS
    if now - last < gap:
        return deal
    if len(cache) > 512:                       # a long-lived process; keep it bounded
        for key in [k for k, t in cache.items() if now - t > 3600]:
            cache.pop(key, None)
    cache[deal["id"]] = now

    scanning = bool(deal.get("scan_until"))
    try:
        info = chain().get_address(deal["deposit_address"])
    except ChainError as exc:
        console.event("warn", f"chain lookup failed for {deal['code']}",
                      str(exc)[:70])
        if scanning:
            # Mid-scan this shows in the room and the window keeps retrying,
            # which is the right answer to an API having a bad minute.
            save(deal["id"], scan_error=str(exc)[:160])
        raise EscrowError(f"Could not reach the blockchain: {exc}", 502)

    checked_at = time.time()
    fields = {"last_checked_at": checked_at}
    if scanning:
        fields["scan_count"] = (deal.get("scan_count") or 0) + 1
        fields["scan_error"] = ""
    save(deal["id"], **fields)
    deal["last_checked_at"] = checked_at

    received = info["balance"]
    if received <= 0:
        return load(deal["id"])

    confirmations = min((u.confirmations for u in info["utxos"]), default=0)
    required = cfg().REQUIRED_CONFIRMATIONS
    txid = info["utxos"][0].txid if info["utxos"] else ""

    if deal["status"] == "awaiting_payment":
        save(deal["id"], status="confirming", funding_txid=txid,
             funded_litoshi=received, confirmations=confirmations, expires_at=None)
        console.event("money", f"payment seen for {deal['code']}",
                      f"{to_ltc(received)} LTC, {confirmations}/{required} conf, "
                      f"tx {txid[:16]}…")
        event(deal["id"], "payment.detected", {
            "amount_ltc": to_ltc(received), "txid": txid,
            "confirmations": confirmations, "required": required,
            "amount_usd": rates.litoshi_to_usd(received, deal["rate_usd"] or 0),
            "sender": username(deal["sender_id"]),
            "receiver": username(deal["receiver_id"]),
            "url": chain().tx_url(txid)})
        deal = load(deal["id"])
    else:
        save(deal["id"], funded_litoshi=received, confirmations=confirmations,
             funding_txid=txid or deal["funding_txid"])
        deal = load(deal["id"])

    expected = deal["amount_litoshi"] or 0
    if confirmations >= required and received >= int(expected * 0.98):
        save(deal["id"], status="funded", funded_at=time.time(),
             confirmations=confirmations)
        console.event("ok", f"deal {deal['code']} funded",
                      f"{to_ltc(received)} LTC held · "
                      f"{username(deal['receiver_id'])} may now deliver")
        event(deal["id"], "payment.received", {
            "amount_ltc": to_ltc(received),
            "amount_usd": rates.litoshi_to_usd(received, deal["rate_usd"] or 0),
            "confirmations": confirmations, "txid": deal["funding_txid"],
            "url": chain().tx_url(deal["funding_txid"]),
            "sender": username(deal["sender_id"]),
            "receiver": username(deal["receiver_id"])})
        event(deal["id"], "backup.reminder", {})
        deal = load(deal["id"])
    elif confirmations >= required and received < int(expected * 0.98):
        already = db.query(
            "SELECT id FROM events WHERE deal_id = ? AND kind = 'payment.underpaid'",
            (deal["id"],), one=True)
        if not already:
            console.event("warn", f"deal {deal['code']} underpaid",
                          f"got {to_ltc(received)} LTC, expected {to_ltc(expected)}")
            event(deal["id"], "payment.underpaid", {
                "received_ltc": to_ltc(received), "expected_ltc": to_ltc(expected)})
    return deal


# ---------------------------------------------------------------------------
# scan windows
#
# Nothing reads the chain on a timer. Pressing "Check for payments" opens a
# window: for the next SCAN_WINDOW_SECONDS the worker in scanner.py looks at
# the deposit address every SCAN_POLL_SECONDS, then the window closes and the
# site goes quiet until somebody presses it again. The window lives in the
# database, so both sides of the deal see the same countdown, it keeps running
# with every browser closed, and a restart picks it back up.
# ---------------------------------------------------------------------------
SCANNABLE_STATUSES = ("awaiting_payment", "confirming")


def _mmss(seconds: float) -> str:
    seconds = max(int(round(seconds)), 0)
    return f"{seconds // 60}:{seconds % 60:02d}"


def scan_looks(config=None) -> int:
    """How many chain lookups one press can cost, at most."""
    config = config or cfg()
    return max(int(config.SCAN_WINDOW_SECONDS
                   // max(config.SCAN_POLL_SECONDS, 1)), 1)


def scan_state(deal: dict) -> dict:
    """Everything the deal room needs to draw the button and the strip."""
    config = cfg()
    until = deal.get("scan_until") or 0
    active = bool(until > time.time() and deal["status"] in SCANNABLE_STATUSES)
    last = deal.get("last_checked_at") or 0
    return {
        "active": active,
        # The server clock, so the browser can count down against a clock skew
        # of its own without the timer running fast or slow.
        "now": time.time(),
        # An absolute timestamp: the browser counts down from it without
        # accumulating drift, and a reload resumes mid-window.
        "until": until if active else None,
        "started_at": deal.get("scan_started_at"),
        "checks": deal.get("scan_count") or 0,
        "window_seconds": config.SCAN_WINDOW_SECONDS,
        "poll_seconds": config.SCAN_POLL_SECONDS,
        "looks": scan_looks(config),
        "max_per_hour": config.SCAN_MAX_PER_HOUR,
        "next_at": (last + config.SCAN_POLL_SECONDS) if active and last else None,
        "last_checked_at": last or None,
        "error": deal.get("scan_error") or "",
    }


def _scan_history(deal_id: int) -> list:
    """Recent scan start times, in memory - a restart forgiving the count is
    fine, because the cap exists only to protect the chain API budget."""
    history = current_app.config.setdefault("SCAN_HISTORY", {})
    return history.setdefault(int(deal_id), [])


def _publish_scan(deal_id: int) -> None:
    """Wake open rooms without writing a card into the transcript: a scan that
    finds nothing is not history, it is just a spinner."""
    bus.publish(deal_id, {"event_id": 0, "kind": "scan"})


def start_scan(deal: dict, user) -> dict:
    """Open a scan window. The only thing on the site that reads the chain."""
    require_member(deal, user)
    if deal["status"] not in SCANNABLE_STATUSES:
        raise EscrowError("There is no payment to look for right now.")
    if not deal["deposit_address"]:
        raise EscrowError("This deal does not have a deposit address yet.")

    config = cfg()
    now = time.time()
    running = deal.get("scan_until") or 0
    if running > now:
        raise EscrowError(
            f"A scan is already running - {_mmss(running - now)} left.", 429)

    history = _scan_history(deal["id"])
    history[:] = [t for t in history if now - t < 3600]
    if config.SCAN_MAX_PER_HOUR and len(history) >= config.SCAN_MAX_PER_HOUR:
        wait = int((3600 - (now - history[0])) // 60) + 1
        plural = "s" if wait != 1 else ""
        raise EscrowError(
            f"This deal has been scanned {len(history)} times in the last "
            f"hour, which is the limit. Try again in {wait} minute{plural}.",
            429)
    history.append(now)

    save(deal["id"], scan_until=now + config.SCAN_WINDOW_SECONDS,
         scan_started_at=now, scan_started_by=user["id"], scan_count=0,
         scan_error="")
    console.event("scan", f"scanning the chain for {deal['code']}",
                  f"{console.span(config.SCAN_WINDOW_SECONDS)} · up to "
                  f"{scan_looks(config)} looks, one every "
                  f"{config.SCAN_POLL_SECONDS}s · started by "
                  f"{user['username']}")
    deal = load(deal["id"])

    # Look once straight away so the press answers with a real result instead
    # of only a countdown. A chain that is down must not cancel the window -
    # more tries is exactly what you want from an API having a bad minute.
    try:
        deal = poll_funding(deal, force=True)
    except EscrowError:
        deal = load(deal["id"])
    _publish_scan(deal["id"])
    return deal


def scan_tick(deal: dict) -> dict:
    """One worker visit to a deal with an open window."""
    until = deal.get("scan_until") or 0
    if not until:
        return deal
    if deal["status"] not in SCANNABLE_STATUSES:
        return finish_scan(deal, "the deal moved on")
    if time.time() >= until:
        return finish_scan(deal, "time is up")

    before = deal.get("last_checked_at") or 0
    try:
        deal = poll_funding(deal)
    except EscrowError:
        return load(deal["id"])       # recorded already; the window retries
    if (deal.get("last_checked_at") or 0) > before:
        _publish_scan(deal["id"])
    if deal["status"] not in SCANNABLE_STATUSES:
        return finish_scan(deal, "payment confirmed")
    return deal


def finish_scan(deal: dict, reason: str = "") -> dict:
    """Close the window. The update is conditional so a press landing in the
    same instant is not swallowed by the worker tidying the old window away."""
    until = deal.get("scan_until") or 0
    if not until:
        return deal
    changed = db.execute(
        "UPDATE deals SET scan_until = NULL, updated_at = ? "
        "WHERE id = ? AND scan_until = ?",
        (time.time(), deal["id"], until)).rowcount
    if not changed:
        return load(deal["id"])
    checks = deal.get("scan_count") or 0
    found = deal["status"] not in SCANNABLE_STATUSES
    console.event("ok" if found else "scan",
                  f"scan finished for {deal['code']}",
                  f"{checks} look{'' if checks == 1 else 's'} · {reason}")
    _publish_scan(deal["id"])
    return load(deal["id"])


# ---------------------------------------------------------------------------
# release
# ---------------------------------------------------------------------------
def request_release(deal: dict, user) -> dict:
    require_member(deal, user)
    if deal["status"] != "funded":
        raise EscrowError("Funds are not in the escrow release stage.")
    if user["id"] != deal["sender_id"] and not user["is_admin"]:
        raise EscrowError("Only the sender can release the funds.", 403)
    save(deal["id"], status="release_confirm", action="release")
    event(deal["id"], "release.requested",
          {"user": user["username"], "receiver": username(deal["receiver_id"])},
          user["id"])
    return load(deal["id"])


def cancel_release(deal: dict, user) -> dict:
    require_member(deal, user)
    if deal["status"] != "release_confirm":
        raise EscrowError("Nothing to go back from.")
    save(deal["id"], status="funded", action="")
    event(deal["id"], "release.aborted", {"user": user["username"]}, user["id"])
    return load(deal["id"])


def final_release(deal: dict, user) -> dict:
    require_member(deal, user)
    if deal["status"] != "release_confirm":
        raise EscrowError("Release is not pending confirmation.")
    if user["id"] != deal["sender_id"] and not user["is_admin"]:
        raise EscrowError("Only the sender can confirm the release.", 403)
    save(deal["id"], status="payout_address", release_confirmed=1, action="release")
    event(deal["id"], "release.confirmed",
          {"user": user["username"], "receiver": username(deal["receiver_id"])},
          user["id"])
    event(deal["id"], "payout.prompt",
          {"who": username(deal["receiver_id"]), "action": "Release"})
    return load(deal["id"])


# ---------------------------------------------------------------------------
# cancel / refund
# ---------------------------------------------------------------------------
def request_cancel(deal: dict, user, reason: str = "") -> dict:
    require_member(deal, user)
    reason = str(reason or "").strip()[:400]

    if deal["status"] == "awaiting_payment":
        # A payment may already be in flight - check the chain before closing.
        # If the chain cannot be reached, refuse: closing blind could abandon
        # an address that was paid.
        deal = poll_funding(deal, force=True)

    if deal["status"] in PRE_FUNDING_STATUSES or deal["status"] == "awaiting_payment":
        save(deal["id"], status="cancelled", closed_at=time.time(), action="cancel")
        event(deal["id"], "deal.cancelled",
              {"user": user["username"], "reason": reason}, user["id"])
        return load(deal["id"])

    if deal["status"] not in ("funded", "confirming", "cancel_requested"):
        raise EscrowError("This deal cannot be cancelled right now.")

    requests_map = db.loads(deal["cancel_requests"])
    requests_map[str(user["id"])] = reason or True
    save(deal["id"], cancel_requests=db.dumps(requests_map),
         status="cancel_requested", action="refund")
    event(deal["id"], "cancel.requested",
          {"user": user["username"], "reason": reason}, user["id"])

    if len(requests_map) == 2:
        save(deal["id"], status="payout_address", action="refund")
        event(deal["id"], "cancel.agreed", {})
        event(deal["id"], "payout.prompt",
              {"who": username(deal["sender_id"]), "action": "Refund"})
    return load(deal["id"])


def withdraw_cancel(deal: dict, user) -> dict:
    require_member(deal, user)
    if deal["status"] != "cancel_requested":
        raise EscrowError("There is no pending cancellation.")
    requests_map = db.loads(deal["cancel_requests"])
    requests_map.pop(str(user["id"]), None)
    if requests_map:
        status, action = "cancel_requested", "refund"
    else:
        # Back to where the request interrupted: a payment that had not yet
        # confirmed goes back to confirming, never straight to funded.
        status, action = ("funded" if deal["funded_at"] else "confirming"), ""
    save(deal["id"], cancel_requests=db.dumps(requests_map),
         status=status, action=action)
    event(deal["id"], "cancel.withdrawn", {"user": user["username"]}, user["id"])
    return load(deal["id"])


# ---------------------------------------------------------------------------
# payout
# ---------------------------------------------------------------------------
def payout_recipient(deal: dict):
    return deal["receiver_id"] if deal["action"] == "release" else deal["sender_id"]


def _validated_address(deal: dict, address) -> dict:
    try:
        info = validate_address(str(address or ""), wallet().network)
    except TxError as exc:
        raise EscrowError(str(exc)) from None
    if info["address"] == deal["deposit_address"]:
        raise EscrowError("That is the escrow deposit address, not your wallet.")
    return info


def check_payout_address(deal: dict, user, address: str) -> dict:
    require_member(deal, user)
    if deal["status"] != "payout_address":
        raise EscrowError("The deal is not waiting for a payout address.")
    if user["id"] != payout_recipient(deal) and not user["is_admin"]:
        raise EscrowError("Only the receiving party provides the payout address.", 403)
    info = _validated_address(deal, address)

    save(deal["id"], payout_address=info["address"])
    event(deal["id"], "payout.address", {
        "address": info["address"], "type": info["type"],
        "action": "Release" if deal["action"] == "release" else "Refund"},
        user["id"])
    return {"address": info["address"], "type": info["type"]}


def confirm_payout(deal: dict, user) -> dict:
    require_member(deal, user)
    if deal["status"] != "payout_address":
        raise EscrowError("The deal is not waiting for a payout.")
    if user["id"] != payout_recipient(deal) and not user["is_admin"]:
        raise EscrowError("Only the receiving party confirms the payout.", 403)
    if not deal["payout_address"]:
        raise EscrowError("Submit a payout address first.")
    return _broadcast_payout(deal, deal["payout_address"], user)


def _broadcast_payout(deal: dict, destination: str, user) -> dict:
    # One winner only: whoever flips payout_address -> paying owns the payout.
    claimed = db.execute(
        "UPDATE deals SET status = 'paying', updated_at = ? "
        "WHERE id = ? AND status = 'payout_address'", (time.time(), deal["id"]))
    if claimed.rowcount == 0:
        raise EscrowError("A payout is already in flight for this deal.", 409)
    event(deal["id"], "payout.processing", {"address": destination})

    try:
        info = chain().get_address(deal["deposit_address"])
        utxos = [u for u in info["utxos"]
                 if u.confirmations >= min(cfg().REQUIRED_CONFIRMATIONS, 1)]
        if not utxos:
            utxos = info["utxos"]
        if not utxos:
            raise EscrowError("No confirmed funds found at the escrow address.", 409)

        extra = []
        fee_pct = cfg().PLATFORM_FEE_PERCENT
        if (deal["action"] == "release" and fee_pct > 0
                and cfg().PLATFORM_FEE_ADDRESS):
            total = sum(u.value for u in utxos)
            extra.append((cfg().PLATFORM_FEE_ADDRESS,
                          int(total * fee_pct / 100.0)))

        signed = create_sweep_transaction(
            utxos=utxos,
            privkey_hex=wallet().private_key_hex(deal["deposit_index"]),
            destination=destination,
            network=wallet().network,
            fee_rate=cfg().FEE_RATE,
            extra_outputs=extra)
        txid = chain().broadcast(signed["raw_hex"]) or signed["txid"]
    except (TxError, ChainError) as exc:
        save(deal["id"], status="payout_address")
        console.event("error", f"payout failed for {deal['code']}", str(exc)[:80])
        event(deal["id"], "payout.failed", {"error": str(exc)})
        raise EscrowError(f"Payout failed: {exc}", 502)
    except EscrowError:
        save(deal["id"], status="payout_address")
        raise
    except Exception as exc:
        # Whatever went wrong, the deal must not be left in `paying`: that
        # status is the lock that stops a second payout, and nothing else ever
        # clears it. Put it back so the recipient can try again.
        save(deal["id"], status="payout_address")
        console.event("error", f"payout crashed for {deal['code']}",
                      f"{type(exc).__name__}: {exc}"[:90])
        event(deal["id"], "payout.failed",
              {"error": "An unexpected error stopped the payout. "
                        "Nothing was sent - try again."})
        raise

    final_status = "completed" if deal["action"] == "release" else "refunded"
    save(deal["id"], status=final_status, payout_txid=txid,
         payout_litoshi=signed["sent"], platform_fee=signed["platform_fee"],
         network_fee=signed["fee"], closed_at=time.time())
    console.event("ok" if deal["action"] == "release" else "info",
                  f"deal {deal['code']} {final_status}",
                  f"sent {to_ltc(signed['sent'])} LTC to {destination} · tx {txid[:16]}…")
    event(deal["id"], "payout.sent", {
        "txid": txid, "url": chain().tx_url(txid),
        "amount_ltc": to_ltc(signed["sent"]),
        "address": destination,
        "network_fee_ltc": to_ltc(signed["fee"]),
        "platform_fee_ltc": to_ltc(signed["platform_fee"]),
        "action": "Release" if deal["action"] == "release" else "Refund"})
    event(deal["id"], "deal.closed", {
        "status": final_status,
        "amount_ltc": to_ltc(signed["sent"]),
        "code": deal["code"]})

    if final_status == "completed":
        _credit_completion(deal)
    event(deal["id"], "rating.prompt", {})
    return load(deal["id"])


def _credit_completion(deal: dict) -> None:
    usd = deal["amount_usd"] or 0
    for uid in participants(deal):
        db.execute("UPDATE users SET deals_done = deals_done + 1, "
                   "volume_usd = volume_usd + ? WHERE id = ?", (usd, uid))


# ---------------------------------------------------------------------------
# disputes + moderation
# ---------------------------------------------------------------------------
def open_dispute(deal: dict, user, reason: str) -> dict:
    require_member(deal, user)
    if deal["status"] in CLOSED_STATUSES:
        raise EscrowError("This deal is already closed.")
    if deal["status"] == "disputed":
        raise EscrowError("A moderator is already reviewing this deal.")
    if deal["status"] == "paying":
        raise EscrowError("The payout is being broadcast right now - wait for "
                          "it to finish.", 409)
    if deal["status"] not in DISPUTABLE_STATUSES:
        # Nothing is held yet, so there is nothing for a moderator to move -
        # and a dispute here could never be resolved. Cancelling is the way out.
        raise EscrowError("There are no funds in escrow to dispute yet. "
                          "Cancel the deal instead.")
    reason = str(reason or "").strip()[:1000]
    save(deal["id"], status="disputed", dispute_reason=reason)
    console.event("warn", f"dispute opened on {deal['code']} by {user['username']}",
                  reason[:70])
    event(deal["id"], "dispute.opened",
          {"user": user["username"], "reason": reason}, user["id"])
    deal = load(deal["id"])
    _alert_moderators(deal, user, reason)
    return deal


def _alert_moderators(deal: dict, user, reason: str) -> None:
    """Tell staff the moment funds are frozen - nobody should have to poll."""
    recipients = cfg().MOD_ALERT_EMAILS
    if not recipients:
        return
    from .mailer import dispute_alert_email
    held = to_ltc(deal["funded_litoshi"]) if deal["funded_litoshi"] else "0"
    subject, text, html = dispute_alert_email(
        site=cfg().SITE_NAME, code=deal["code"], opener=user["username"],
        reason=reason[:600], amount_usd=deal["amount_usd"] or 0, held_ltc=held,
        url=f"{cfg().BASE_URL}/admin?deal={deal['code']}")
    for address in recipients:
        mailer().send(address, subject, text, html)


def set_banned(admin, target_id: int, banned: bool, reason: str = "") -> dict:
    if not admin["is_admin"]:
        raise EscrowError("Moderators only.", 403)
    target = user_row(target_id)
    if target is None:
        raise EscrowError("User not found.", 404)
    if target["id"] == admin["id"]:
        raise EscrowError("You cannot ban yourself.")
    reason = str(reason or "").strip()

    if banned:
        # Never strand coins: settle anything this user has money riding on.
        open_funded = db.query(
            "SELECT code FROM deals WHERE (sender_id = ? OR receiver_id = ?) "
            f"AND status IN ({db.placeholders(FUNDED_STATUSES)})",
            (target_id, target_id, *FUNDED_STATUSES))
        if open_funded:
            codes = ", ".join(r["code"] for r in open_funded)
            raise EscrowError(
                "Resolve their funded deals first, then ban: " + codes, 409)
        db.execute("UPDATE users SET banned = 1, banned_reason = ?, banned_at = ?,"
                   " banned_by = ? WHERE id = ?",
                   (reason[:500], time.time(), admin["id"], target_id))
    else:
        db.execute("UPDATE users SET banned = 0, banned_reason = '', "
                   "banned_at = NULL, banned_by = NULL WHERE id = ?", (target_id,))

    audit(admin, "user.ban" if banned else "user.unban", "user",
          target["username"], reason[:200])
    return {"ok": True, "banned": banned, "username": target["username"]}


def admin_resolve(deal: dict, admin, action: str, address: str = "") -> dict:
    if not admin["is_admin"]:
        raise EscrowError("Moderators only.", 403)
    if action not in ("release", "refund"):
        raise EscrowError("Action must be release or refund.")
    if deal["status"] in ("completed", "refunded"):
        raise EscrowError("This deal has already paid out.")
    if deal["status"] == "paying":
        # `paying` is the lock that stops a second payout; resolving now
        # would release it while the first broadcast is still in flight.
        raise EscrowError("A payout is already in flight for this deal.", 409)
    if not deal["deposit_address"]:
        raise EscrowError("This deal never issued an invoice, nothing to move.")
    address = str(address or "").strip()
    if address:
        _validated_address(deal, address)     # refuse before anything changes

    save(deal["id"], action=action, resolved_by=admin["id"], status="payout_address")
    deal = load(deal["id"])
    console.event("warn", f"moderator {admin['username']} forced a {action} "
                          f"on {deal['code']}")
    event(deal["id"], "dispute.resolved",
          {"moderator": admin["username"], "action": action}, admin["id"])
    audit(admin, f"deal.force_{action}", "deal", deal["code"],
          f"to {address}" if address else "awaiting address from recipient")

    if address:
        check_payout_address(deal, admin, address)
        deal = load(deal["id"])
        return confirm_payout(deal, admin)
    event(deal["id"], "payout.prompt",
          {"who": username(payout_recipient(deal)),
           "action": action.title()})
    return load(deal["id"])


def expire_stale(deal: dict) -> dict:
    if deal["status"] in CLOSED_STATUSES or not deal["expires_at"]:
        return deal
    if deal["expires_at"] > time.time():
        return deal
    if deal["status"] in FUNDED_STATUSES:
        return deal
    if deal["status"] == "awaiting_payment":
        # Nothing checks the chain on a timer, so expiring an invoice here
        # could abandon an address that was paid while nobody was looking. It
        # stays open until someone scans it or cancels the deal.
        return deal
    # Conditional: this runs on page loads from a snapshot that may already be
    # stale. If the deal moved on (someone joined, the expiry was pushed out)
    # between the read and now, it is not expired after all.
    now = time.time()
    changed = db.execute(
        "UPDATE deals SET status = 'expired', closed_at = ?, expires_at = NULL, "
        "updated_at = ? WHERE id = ? AND status = ? AND expires_at = ?",
        (now, now, deal["id"], deal["status"], deal["expires_at"])).rowcount
    if changed:
        event(deal["id"], "deal.expired", {})
    return load(deal["id"])


# ---------------------------------------------------------------------------
# chat + ratings
# ---------------------------------------------------------------------------
def post_message(deal: dict, user, text: str, attachments=None) -> dict:
    """Post a chat message, optionally carrying already-stored attachments."""
    require_member(deal, user)
    text = check_message(text, bool(attachments))
    attachments = list(attachments or [])

    is_staff = bool(user["is_admin"]) and user["id"] not in participants(deal)
    event_id = event(deal["id"], "chat", {
        "user": user["username"],
        "text": text,
        "staff": is_staff,
        "role": "staff" if is_staff else role_of(deal, user["id"]),
        "attachments": [
            {"id": a["id"], "filename": a["filename"], "kind": a["kind"],
             "size": a["size"], "mime": a["mime"]} for a in attachments],
    }, user["id"])

    if attachments:
        ids = [a["id"] for a in attachments]
        db.execute(f"UPDATE attachments SET event_id = ? "
                   f"WHERE id IN ({db.placeholders(ids)})", (event_id, *ids))
    save(deal["id"], last_message_at=time.time())
    return {"ok": True, "event_id": event_id}


MAX_MESSAGE_LENGTH = 1500


def check_message(text, has_attachments: bool) -> str:
    """The message text, cleaned, or an error. Run before any upload is
    stored, so a rejected message never leaves orphan files behind."""
    text = str(text or "").strip()
    if not text and not has_attachments:
        raise EscrowError("Write a message or attach a file first.")
    if len(text) > MAX_MESSAGE_LENGTH:
        raise EscrowError(f"Message too long ({MAX_MESSAGE_LENGTH} characters max).")
    return text


def attach_file(deal: dict, user, stored: dict) -> dict:
    """Record a stored upload against this deal. Returns the attachment row."""
    require_member(deal, user)
    cur = db.execute(
        "INSERT INTO attachments(deal_id, user_id, filename, stored_name, mime,"
        " kind, size, sha256, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (deal["id"], user["id"], stored["filename"], stored["stored_name"],
         stored["mime"], stored["kind"], stored["size"], stored["sha256"],
         time.time()))
    return dict(db.query("SELECT * FROM attachments WHERE id = ?",
                         (cur.lastrowid,), one=True))


def load_attachment(deal: dict, attachment_id: int):
    row = db.query("SELECT * FROM attachments WHERE id = ? AND deal_id = ?",
                   (int(attachment_id), deal["id"]), one=True)
    if row is None:
        raise EscrowError("File not found.", 404)
    return dict(row)


def deal_attachments(deal_id: int) -> list[dict]:
    return [dict(r) for r in db.query(
        "SELECT * FROM attachments WHERE deal_id = ? ORDER BY id", (deal_id,))]


# ---------------------------------------------------------------------------
# moderator notes + audit trail
# ---------------------------------------------------------------------------
def add_note(deal: dict, admin, note: str) -> dict:
    if not admin["is_admin"]:
        raise EscrowError("Moderators only.", 403)
    note = str(note or "").strip()
    if not note:
        raise EscrowError("Write the note first.")
    db.execute("INSERT INTO mod_notes(deal_id, admin_id, note, created_at) "
               "VALUES (?,?,?,?)", (deal["id"], admin["id"], note[:2000], time.time()))
    audit(admin, "note.added", "deal", deal["code"], note[:200])
    return {"ok": True}


def notes_for(deal_id: int) -> list[dict]:
    rows = db.query(
        "SELECT n.id, n.note, n.created_at, COALESCE(u.username, 'unknown') AS moderator "
        "FROM mod_notes n LEFT JOIN users u ON u.id = n.admin_id "
        "WHERE n.deal_id = ? ORDER BY n.id DESC", (deal_id,))
    return [dict(r) for r in rows]


def deletion_blocker(deal: dict, check_chain: bool = False,
                     force: bool = False) -> str | None:
    """Return why this deal must not be deleted, or None if it is safe.

    A deal row is the only map from a deal to its derivation index, so losing
    one that still holds coins would strand them. Status alone blocks a plain
    delete; `force` overrides that. The chain is only consulted when the caller
    asks for it (see check_balance) - hosted APIs are rate limited, so this
    never happens behind your back.
    """
    unsettled = deal["status"] in FUNDED_STATUSES
    if unsettled and not force:
        return (f"{deal['code']} is {deal['status']} and may hold funds - "
                f"release, refund or resolve it first, or force the delete.")
    if not deal["deposit_address"]:
        return None
    if deal["payout_txid"]:
        # The payout swept this address; its coins provably left in that tx.
        return None
    if not check_chain:
        return None
    try:
        info = chain().get_address(deal["deposit_address"])
    except ChainError as exc:
        return f"could not check {deal['code']} on-chain ({exc}); refusing to delete"
    if info["balance"] > 0:
        return (f"{deal['code']} still holds {to_ltc(info['balance'])} LTC at "
                f"{deal['deposit_address']} - move it before deleting.")
    return None


def check_balance(deal: dict, admin) -> dict:
    """On-demand chain lookup for one deal. Only ever called explicitly."""
    if not admin["is_admin"]:
        raise EscrowError("Moderators only.", 403)
    if not deal["deposit_address"]:
        raise EscrowError("This deal never issued a deposit address.")
    try:
        info = chain().get_address(deal["deposit_address"])
    except ChainError as exc:
        raise EscrowError(f"Could not reach the chain: {exc}", 502)
    return {
        "code": deal["code"],
        "address": deal["deposit_address"],
        "balance_litoshi": info["balance"],
        "balance_ltc": to_ltc(info["balance"]),
        "utxos": len(info["utxos"]),
        "empty": info["balance"] == 0,
        "belongs_to_wallet": wallet().address(deal["deposit_index"]) ==
                             deal["deposit_address"]
                             if deal["deposit_index"] is not None else False,
        "explorer": chain().address_url(deal["deposit_address"]),
    }


def delete_deal(deal: dict, admin, purge: bool = False, reason: str = "",
                check_chain: bool = False, force: bool = False,
                chain_checked: bool = False) -> dict:
    """Archive (reversible) or purge (permanent) a single deal.

    `chain_checked` means the caller has just run the on-chain check itself
    (bulk cleanup), so it is recorded in the audit note but not repeated."""
    if not admin["is_admin"]:
        raise EscrowError("Moderators only.", 403)
    blocker = deletion_blocker(deal, check_chain and not chain_checked, force)
    if blocker:
        raise EscrowError(blocker, 409)
    reason = str(reason or "").strip()

    if not purge:
        save(deal["id"], deleted_at=time.time(), deleted_by=admin["id"])
        audit(admin, "deal.archived", "deal", deal["code"],
              reason[:170] + _delete_note(deal, check_chain, force))
        return {"ok": True, "mode": "archived", "code": deal["code"]}

    files = [uploads.path_for(row, cfg()) for row in deal_attachments(deal["id"])]
    # All the rows or none of them: a purge that stopped halfway would leave
    # a transcript pointing at a deal that no longer exists.
    with db.transaction() as conn:
        for table in ("events", "attachments", "ratings", "mod_notes"):
            conn.execute(f"DELETE FROM {table} WHERE deal_id = ?", (deal["id"],))
        conn.execute("DELETE FROM deals WHERE id = ?", (deal["id"],))

    # Files only once the rows are gone, so a failed purge loses nothing.
    removed_files = sum(uploads.remove(path) for path in files)
    folder = os.path.join(cfg().UPLOADS_DIR, str(deal["id"]))
    if os.path.isdir(folder) and not os.listdir(folder):
        try:
            os.rmdir(folder)
        except OSError:
            pass
    audit(admin, "deal.purged", "deal", deal["code"],
          f"{reason[:130]}{_delete_note(deal, check_chain, force)} "
          f"({removed_files} file(s) removed)")
    return {"ok": True, "mode": "purged", "code": deal["code"],
            "files_removed": removed_files}


def wallet_addresses(admin) -> list[dict]:
    """Every derived escrow address with the deal it belongs to.

    Addresses only - never keys. A mismatch between the address the wallet
    derives and the one stored on the deal means the configured seed is not the
    one that issued that invoice, which is worth seeing at a glance.
    """
    if not admin["is_admin"]:
        raise EscrowError("Moderators only.", 403)
    rows = db.query(
        "SELECT * FROM deals WHERE deposit_index IS NOT NULL "
        "ORDER BY deposit_index")
    out = []
    for row in rows:
        deal = dict(row)
        index = deal["deposit_index"]
        derived = wallet().address(index)
        out.append({
            "index": index,
            "path": wallet().path(index),
            "address": deal["deposit_address"],
            "derived": derived,
            "matches_wallet": derived == deal["deposit_address"],
            "code": deal["code"],
            "status": deal["status"],
            "archived": bool(deal["deleted_at"]),
            "amount_usd": deal["amount_usd"],
            "funded_ltc": to_ltc(deal["funded_litoshi"]) if deal["funded_litoshi"] else None,
            "payout_txid": deal["payout_txid"],
            "explorer": chain().address_url(deal["deposit_address"] or ""),
        })

    # Addresses the counter has handed out but no deal claims (rare: a deal was
    # purged after its invoice was issued).
    counter = db.query("SELECT value FROM counters WHERE name = 'deposit_index'",
                       one=True)
    used = {r["index"] for r in out}
    for index in range(0, (counter["value"] + 1) if counter else 0):
        if index in used:
            continue
        address = wallet().address(index)
        out.append({
            "index": index, "path": wallet().path(index),
            "address": address, "derived": address,
            "matches_wallet": True, "code": None, "status": "orphaned",
            "archived": False, "amount_usd": None, "funded_ltc": None,
            "payout_txid": "", "explorer": chain().address_url(address),
        })
    return sorted(out, key=lambda r: r["index"])


def reveal_private_key(admin, index: int, ip: str = "") -> dict:
    """One key, one request, always audited. Never called in bulk."""
    if not admin["is_admin"]:
        raise EscrowError("Moderators only.", 403)
    if not cfg().WALLET_EXPOSE_KEYS:
        raise EscrowError(
            "Key export is switched off. Set WALLET_EXPOSE_KEYS=true in .env "
            "and restart to enable it, or use tools/wallet_tool.py instead.", 403)
    try:
        index = int(index)
    except (TypeError, ValueError):
        raise EscrowError("Which address? Give its derivation index.") from None
    if index < 0:
        raise EscrowError("Derivation index cannot be negative.")
    try:
        node = wallet().node(index)
    except WalletError as exc:
        raise EscrowError(str(exc)) from None

    address = node.address(wallet().network)
    deal = db.query("SELECT code FROM deals WHERE deposit_index = ?", (index,),
                    one=True)
    # The key itself is never written to the log - only that it was revealed.
    console.event("warn", f"private key revealed to {admin['username']}",
                  f"index {index} · {address}")
    audit(admin, "wallet.key_revealed", "address", address,
          f"index {index}" + (f", deal {deal['code']}" if deal else ""), ip)
    return {
        "index": index,
        "path": wallet().path(index),
        "address": address,
        "wif": node.wif(wallet().network),
        "code": deal["code"] if deal else None,
    }


def user_deletion_blocker(admin, target) -> str | None:
    """Why this account cannot be removed, or None if it is safe."""
    if target["id"] == admin["id"]:
        return "you cannot delete your own account"
    if target["is_admin"]:
        return (f"@{target['username']} is a moderator - remove them from "
                f"ADMIN_EMAILS and restart first")
    rows = db.query(
        "SELECT code, status FROM deals WHERE creator_id = ? OR partner_id = ?",
        (target["id"], target["id"]))
    if rows:
        codes = ", ".join(r["code"] for r in rows[:4])
        more = f" (+{len(rows) - 4} more)" if len(rows) > 4 else ""
        return (f"@{target['username']} still appears in {len(rows)} deal(s): "
                f"{codes}{more}. Delete those first, or suspend the account "
                f"instead so the record stays intact.")
    return None


def delete_user(admin, user_id: int, reason: str = "") -> dict:
    """Remove an account that is not part of any deal record."""
    if not admin["is_admin"]:
        raise EscrowError("Moderators only.", 403)
    target = user_row(user_id)
    if target is None:
        raise EscrowError("User not found.", 404)
    blocker = user_deletion_blocker(admin, target)
    if blocker:
        raise EscrowError(blocker, 409)

    with db.transaction() as conn:
        conn.execute("DELETE FROM login_codes WHERE email = ?", (target["email"],))
        conn.execute("DELETE FROM ratings WHERE user_id = ? OR target_id = ?",
                     (user_id, user_id))
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    audit(admin, "user.deleted", "user", target["username"],
          str(reason or "").strip()[:200])
    return {"ok": True, "deleted": target["username"]}


def cleanup_users(admin, dry_run: bool = True, pattern: str = "",
                  reason: str = "") -> dict:
    """Bulk-remove accounts that belong to no deal - typically test logins."""
    if not admin["is_admin"]:
        raise EscrowError("Moderators only.", 403)
    if pattern:
        rows = db.query(
            "SELECT * FROM users WHERE username LIKE ? OR email LIKE ?",
            (f"%{pattern}%", f"%{pattern}%"))
    else:
        rows = db.query("SELECT * FROM users")

    eligible, blocked = [], []
    for row in rows:
        target = dict(row)
        blocker = user_deletion_blocker(admin, target)
        entry = {"id": target["id"], "username": target["username"],
                 "email": target["email"], "reason": blocker}
        (blocked if blocker else eligible).append(entry)

    if dry_run:
        return {"dry_run": True, "would_delete": len(eligible),
                "eligible": eligible, "blocked": blocked}

    reason = str(reason or "").strip()
    done = 0
    for entry in eligible:
        try:
            delete_user(admin, entry["id"], reason)
            done += 1
        except EscrowError:
            continue
    audit(admin, "user.cleanup", "users", f"{done} account(s)", reason[:200])
    return {"dry_run": False, "deleted": done, "blocked": blocked}


def _delete_note(deal: dict, check_chain: bool, force: bool) -> str:
    """Record how much verification stood behind a deletion."""
    marks = []
    if force and deal["status"] in FUNDED_STATUSES:
        marks.append("forced")
    if deal["deposit_address"] and not deal["payout_txid"]:
        marks.append("chain-verified" if check_chain else "not chain-verified")
    return f" [{', '.join(marks)}]" if marks else ""


def restore_deal(deal: dict, admin) -> dict:
    if not admin["is_admin"]:
        raise EscrowError("Moderators only.", 403)
    save(deal["id"], deleted_at=None, deleted_by=None)
    audit(admin, "deal.restored", "deal", deal["code"])
    return {"ok": True, "code": deal["code"]}


def cleanup_deals(admin, statuses, purge: bool = False, dry_run: bool = True,
                  check_chain: bool = False, reason: str = "",
                  force: bool = False) -> dict:
    """Bulk archive/purge, with a dry run that shows exactly what would go."""
    if not admin["is_admin"]:
        raise EscrowError("Moderators only.", 403)
    allowed = set(CLOSED_STATUSES) | {"awaiting_partner", "roles", "role_confirm",
                                      "tos", "amount", "awaiting_payment"}
    if force:
        allowed |= set(FUNDED_STATUSES)
    if not isinstance(statuses, (list, tuple)):
        statuses = []
    statuses = [s for s in statuses if isinstance(s, str) and s in allowed]
    reason = str(reason or "").strip()
    if not statuses:
        raise EscrowError("Pick at least one status that is safe to delete. "
                          "Deals holding funds need the forced option, which "
                          "verifies each address on-chain first.")

    # Archiving only makes sense for deals that are not already archived;
    # purging deliberately includes them, since that is how you finish the job.
    visibility = "" if purge else " AND deleted_at IS NULL"
    rows = db.query(
        f"SELECT * FROM deals WHERE status IN ({db.placeholders(statuses)})"
        f"{visibility}", tuple(statuses))

    eligible, blocked = [], []
    checked = 0
    for row in rows:
        deal = dict(row)
        # Hosted chain APIs cap bursts (BlockCypher allows 3/second), so pace
        # the lookups instead of firing the whole list at once.
        if check_chain and deal["deposit_address"] and not deal["payout_txid"]:
            if checked:
                time.sleep(0.4)
            checked += 1
        blocker = deletion_blocker(deal, check_chain, force)
        (blocked if blocker else eligible).append(
            {"code": deal["code"], "status": deal["status"],
             "amount_usd": deal["amount_usd"], "reason": blocker})

    if dry_run:
        return {"dry_run": True, "would_delete": len(eligible),
                "eligible": eligible, "blocked": blocked, "purge": purge}

    done = 0
    for entry in eligible:
        try:
            deal = load(entry["code"])
            with deal_lock(deal["id"]):
                # Status is re-checked on the fresh row (it may have moved
                # since the list above); the chain is not asked twice.
                delete_deal(load(deal["id"]), admin, purge=purge, reason=reason,
                            check_chain=check_chain, force=force,
                            chain_checked=True)
            done += 1
        except EscrowError:
            continue

    freed = reset_index_counter()
    audit(admin, "deal.cleanup", "deals", f"{done} deal(s)",
          f"{'purged' if purge else 'archived'}: {reason[:160]}")
    return {"dry_run": False, "deleted": done, "blocked": blocked,
            "purge": purge, "index_reset": freed}


def reset_index_counter() -> bool:
    """If no deal holds a derived address any more, start addresses at 0 again
    so a freshly imported wallet shows them within its gap limit."""
    remaining = db.query(
        "SELECT COUNT(*) AS n FROM deals WHERE deposit_index IS NOT NULL",
        one=True)["n"]
    if remaining:
        return False
    db.execute("UPDATE counters SET value = -1 WHERE name = 'deposit_index'")
    return True


def audit(admin, action: str, target_type: str = "", target_id: str = "",
          detail: str = "", ip: str = "") -> None:
    """Moderator actions must themselves be reviewable."""
    db.execute(
        "INSERT INTO audit_log(admin_id, action, target_type, target_id, detail,"
        " ip, created_at) VALUES (?,?,?,?,?,?,?)",
        (admin["id"] if admin else None, action, target_type, str(target_id),
         detail[:1000], ip, time.time()))


def rate_deal(deal: dict, user, stars: int, comment: str = "") -> dict:
    require_member(deal, user)
    if deal["status"] not in ("completed", "refunded"):
        raise EscrowError("You can rate a deal once it is closed.")
    try:
        stars = int(stars)
    except (TypeError, ValueError):
        raise EscrowError("Pick between 1 and 5 stars.")
    if not 1 <= stars <= 5:
        raise EscrowError("Pick between 1 and 5 stars.")
    comment = str(comment or "").strip()

    target = other_party(deal, user["id"])
    existing = db.query("SELECT * FROM ratings WHERE deal_id = ? AND user_id = ?",
                        (deal["id"], user["id"]), one=True)
    if existing:
        db.execute("UPDATE ratings SET stars = ?, comment = ?, created_at = ? "
                   "WHERE id = ?",
                   (stars, comment[:500], time.time(), existing["id"]))
        if target:
            db.execute("UPDATE users SET rating_sum = rating_sum - ? + ? WHERE id = ?",
                       (existing["stars"], stars, target))
    else:
        db.execute("INSERT INTO ratings(deal_id, user_id, target_id, stars, comment,"
                   " created_at) VALUES (?,?,?,?,?,?)",
                   (deal["id"], user["id"], target, stars, comment[:500], time.time()))
        if target:
            db.execute("UPDATE users SET rating_sum = rating_sum + ?, "
                       "rating_count = rating_count + 1 WHERE id = ?", (stars, target))
    event(deal["id"], "rating",
          {"user": user["username"], "stars": stars, "comment": comment[:500]},
          user["id"])
    return {"ok": True, "stars": stars}


def profile_stats(user_id: int) -> dict:
    """Everything the profile card shows, counted from the deals themselves."""
    row = db.query(
        """SELECT
             COUNT(*)                                            AS total,
             SUM(status IN ('completed','refunded'))             AS closed,
             SUM(status = 'completed')                           AS completed,
             SUM(status IN ('cancelled','expired'))              AS cancelled,
             SUM(sender_id = :me)                                AS sent,
             SUM(receiver_id = :me)                              AS received,
             COALESCE(SUM(CASE WHEN status = 'completed'
                               THEN amount_usd END), 0)          AS volume,
             COALESCE(SUM(CASE WHEN status = 'completed' AND sender_id = :me
                               THEN amount_usd END), 0)          AS volume_sent,
             COALESCE(SUM(CASE WHEN status = 'completed' AND receiver_id = :me
                               THEN amount_usd END), 0)          AS volume_received,
             MAX(CASE WHEN status = 'completed' THEN amount_usd END) AS largest
           FROM deals
           WHERE (creator_id = :me OR partner_id = :me) AND deleted_at IS NULL""",
        {"me": user_id}, one=True)

    total = row["total"] or 0
    completed = row["completed"] or 0
    cancelled = row["cancelled"] or 0
    decided = completed + cancelled
    return {
        "total_deals": total,
        "completed": completed,
        "cancelled": cancelled,
        "open": total - (row["closed"] or 0) - cancelled,
        "deals_sent": row["sent"] or 0,
        "deals_received": row["received"] or 0,
        "volume_usd": round(row["volume"] or 0, 2),
        "volume_sent_usd": round(row["volume_sent"] or 0, 2),
        "volume_received_usd": round(row["volume_received"] or 0, 2),
        "largest_deal_usd": round(row["largest"], 2) if row["largest"] else None,
        "completion_rate": round(completed / decided * 100) if decided else 0,
    }


def set_avatar(user, stored: dict) -> dict:
    """Replace the user's avatar, deleting the file it displaces."""
    previous = user["avatar"] if "avatar" in user.keys() else ""
    db.execute("UPDATE users SET avatar = ? WHERE id = ?",
               (stored["stored_name"], user["id"]))
    if previous and previous != stored["stored_name"]:
        try:
            os.remove(os.path.join(cfg().UPLOADS_DIR, "avatars", previous))
        except OSError:
            pass
    return {"ok": True, "avatar": stored["stored_name"]}


BACKUP_FIELDS = ("telegram", "discord", "instagram")


def set_backup(user, field: str, value: str) -> dict:
    if field not in BACKUP_FIELDS:
        raise EscrowError("Unknown backup contact type.")
    value = str(value or "").strip()[:80]
    db.execute(f"UPDATE users SET {field} = ? WHERE id = ?", (value, user["id"]))
    return {"ok": True, field: value}


# ---------------------------------------------------------------------------
# serialisation for the API
# ---------------------------------------------------------------------------
def serialise(deal: dict, user, include_events: bool = True,
              after_id: int = 0) -> dict:
    from .auth import public_user

    events = db.query(
        "SELECT * FROM events WHERE deal_id = ? AND id > ? ORDER BY id",
        (deal["id"], after_id)) if include_events else []

    # Every name this payload needs - the five parties plus whoever wrote each
    # event - fetched once instead of once per lookup.
    people = user_rows({deal["creator_id"], deal["partner_id"],
                        deal["invite_user_id"], deal["sender_id"],
                        deal["receiver_id"]}
                       | {row["user_id"] for row in events})

    def named(user_id) -> str | None:
        row = people.get(user_id)
        return row["username"] if row else ("unknown" if user_id else None)

    creator = people.get(deal["creator_id"])
    partner = people.get(deal["partner_id"])
    viewer_role = role_of(deal, user["id"]) if user else "guest"
    scan = scan_state(deal)

    data = {
        "id": deal["id"],
        "code": deal["code"],
        "ticket": deal["ticket"],
        "status": deal["status"],
        "details": deal["details"],
        "action": deal["action"],
        "creator": public_user(creator),
        "partner": public_user(partner),
        "invited": public_user(people.get(deal["invite_user_id"]))
                   if deal["invite_user_id"] and not deal["partner_id"] else None,
        "sender": public_user(people.get(deal["sender_id"])),
        "receiver": public_user(people.get(deal["receiver_id"])),
        "role_picks": {str(k): v for k, v in db.loads(deal["role_picks"]).items()},
        "role_confirms": db.loads(deal["role_confirms"]),
        "tos_text": deal["tos_text"],
        "tos_edits": deal["tos_edits"],
        "tos_accepts": db.loads(deal["tos_accepts"]),
        "amount_usd": deal["amount_usd"],
        "amount_ltc": to_ltc(deal["amount_litoshi"]) if deal["amount_litoshi"] else None,
        "amount_proposals": db.loads(deal["amount_proposals"]),
        "amount_confirms": db.loads(deal["amount_confirms"]),
        "rate_usd": deal["rate_usd"],
        "deposit_address": deal["deposit_address"],
        "funding_txid": deal["funding_txid"],
        "funded_ltc": to_ltc(deal["funded_litoshi"]) if deal["funded_litoshi"] else None,
        "confirmations": deal["confirmations"],
        "required_confirmations": cfg().REQUIRED_CONFIRMATIONS,
        "payout_address": deal["payout_address"],
        "payout_txid": deal["payout_txid"],
        "payout_ltc": to_ltc(deal["payout_litoshi"]) if deal["payout_litoshi"] else None,
        "cancel_requests": db.loads(deal["cancel_requests"]),
        "dispute_reason": deal["dispute_reason"],
        "created_at": deal["created_at"],
        "updated_at": deal["updated_at"],
        "expires_at": deal["expires_at"],
        "closed_at": deal["closed_at"],
        "viewer": {
            "id": user["id"] if user else None,
            "username": user["username"] if user else None,
            "role": viewer_role,
            "is_admin": bool(user["is_admin"]) if user else False,
        },
        "last_checked_at": deal.get("last_checked_at"),
        "scan": scan,
        "network": wallet().network.name,
        "explorer_tx": chain().tx_url(deal["payout_txid"] or deal["funding_txid"] or ""),
        "dev_mode": cfg().DEV_MODE,
    }
    data["actions"] = available_actions(deal, user, people=people, scan=scan)
    if include_events:
        data["events"] = [{
            "id": r["id"], "kind": r["kind"], "body": db.loads(r["body"]),
            "user_id": r["user_id"], "created_at": r["created_at"],
            "username": named(r["user_id"]),
        } for r in events]
        # The room polls with ?after=<this>, so a quiet refresh carries no
        # transcript at all.
        data["last_event_id"] = events[-1]["id"] if events else after_id
    return data


def available_actions(deal: dict, user, people: dict | None = None,
                      scan: dict | None = None) -> list[dict]:
    """Buttons/inputs the viewer may use right now. `people` and `scan` are
    what serialise() already has in hand, passed on to save repeating it."""
    if user is None:
        return []
    uid = user["id"]
    status = deal["status"]
    is_member = uid in participants(deal)
    is_admin = bool(user["is_admin"])
    actions: list[dict] = []

    def name_of(user_id) -> str:
        row = (people or {}).get(user_id)
        return row["username"] if row else username(user_id)

    def add(aid, label, style="secondary", kind="button", **extra):
        actions.append({"id": aid, "label": label, "style": style,
                        "kind": kind, **extra})

    if not is_member:
        reserved = deal["invite_user_id"]
        if (status == "awaiting_partner" and not deal["partner_id"]
                and (not reserved or reserved == uid)):
            add("deal.join", "Join this deal", "primary")
        return actions

    if status == "awaiting_partner":
        add("deal.invite",
            "Change invite" if deal["invite_user_id"] or deal["invite_email"]
            else "Invite partner", "secondary", kind="handle",
            value=name_of(deal["invite_user_id"]) if deal["invite_user_id"] else "")
        add("deal.cancel", "Close ticket", "danger")

    elif status == "roles":
        picks = db.loads(deal["role_picks"])
        mine = picks.get(str(uid))
        add("role.sending", "Sending", "primary" if mine == "sending" else "secondary")
        add("role.receiving", "Receiving",
            "primary" if mine == "receiving" else "secondary")
        if mine:
            add("role.reset", "Reset")

    elif status == "role_confirm":
        if not db.loads(deal["role_confirms"]).get(str(uid)):
            add("roles.correct", "Correct", "primary")
            add("roles.incorrect", "Incorrect")

    elif status == "tos":
        accepted = db.loads(deal["tos_accepts"]).get(str(uid))
        if uid == deal["receiver_id"]:
            # Only the receiver writes the terms - they are the one delivering.
            if deal["tos_edits"] < 3:
                add("tos.set",
                    "Edit TOS" if deal["tos_text"] else "Set custom TOS", "primary",
                    kind="textarea",
                    placeholder="Describe exactly what you are delivering, "
                                "costs, requirements and timelines.",
                    value=deal["tos_text"],
                    hint=f"{3 - deal['tos_edits']} edits left")
            if not deal["tos_text"]:
                add("tos.skip", "Skip / use default")
            elif not accepted:
                add("tos.accept", "Confirm my TOS", "primary")
        elif not accepted:
            # The sender never writes terms, only accepts them - including the
            # site's default terms when the receiver skipped writing any.
            add("tos.accept",
                "Accept terms" if deal["tos_text"] else "Accept default terms",
                "primary")
            add("tos.reject", "Ask for different terms", "danger")
        add("deal.cancel", "Close ticket", "danger")

    elif status == "amount":
        confirmed = str(uid) in db.loads(deal["amount_confirms"])
        is_sender = uid == deal["sender_id"]
        if deal["amount_usd"] and not confirmed:
            add("amount.correct", f"Confirm ${deal['amount_usd']:.2f}", "primary")
            add("amount.incorrect",
                "Change amount" if is_sender else "Not correct")
        elif not deal["amount_usd"] and is_sender:
            # Only the sender states the figure - they are the one paying it.
            add("amount.propose", "State amount (USD)", "primary", kind="amount",
                value=db.loads(deal["amount_proposals"]).get(str(uid)))
        add("deal.cancel", "Close ticket", "danger")

    elif status in ("awaiting_payment", "confirming"):
        add("payment.scan",
            "Check for confirmations" if status == "confirming"
            else "Check for payments", "primary",
            # Kept in the list while a scan runs so the button can show the
            # countdown in place instead of vanishing and reflowing the panel.
            disabled=(scan or scan_state(deal))["active"])
        if cfg().DEV_MODE and uid == deal["sender_id"]:
            add("dev.fund", "Simulate payment (dev)", "secondary")
        add("deal.cancel", "Cancel deal", "danger")

    elif status == "funded":
        if uid == deal["sender_id"]:
            add("release.request", "Release", "primary")
        add("deal.cancel", "Cancel / request refund", "secondary")
        add("dispute.open", "Contact moderator", "danger", kind="reason")

    elif status == "release_confirm":
        if uid == deal["sender_id"]:
            add("release.back", "Go back")
            add("release.final", "Final confirm release", "success")

    elif status == "cancel_requested":
        requested = db.loads(deal["cancel_requests"])
        if str(uid) in requested:
            add("cancel.withdraw", "Withdraw my cancel request")
        else:
            add("cancel.approve", "Agree to cancel + refund", "primary")
            add("dispute.open", "Contact moderator", "danger", kind="reason")

    elif status == "payout_address":
        if uid == payout_recipient(deal) or is_admin:
            add("payout.address", "Your LTC address", "primary", kind="address",
                value=deal["payout_address"])
            if deal["payout_address"]:
                add("payout.confirm", "Confirm address + get paid", "success")

    elif status == "disputed":
        if is_admin:
            add("admin.release", "Force release to receiver", "success")
            add("admin.refund", "Force refund to sender", "primary")

    if status in ("completed", "refunded"):
        add("rate", "Rate this deal", "secondary", kind="rating")

    # Wherever open_dispute() would accept it - which includes `confirming`,
    # where an underpaid deal stops and is told to contact a moderator.
    if status in DISPUTABLE_STATUSES:
        if not any(a["id"] == "dispute.open" for a in actions):
            add("dispute.open", "Contact moderator", "danger", kind="reason")

    return actions
