"""What the browser receives for a deal, and which buttons it may show.

The server decides the actions; the browser only draws them. Every action
listed here is re-checked by the service that performs it - this list is a
convenience for the UI, not the access control.
"""
from __future__ import annotations

import time

from .. import db, models, runtime
from ..domain import states
from ..domain.amounts import parse_units
from ..domain.fees import shortfall_units
from . import deals as deal_service
from . import funding, payouts
from .users import completed_counts, public_user


def _estimate(asset, cents):
    """What the invoice would ask for at today's rate - the same exact
    maths issue_invoice uses, so the preview never disagrees with it."""
    from ..domain.amounts import usd_to_units
    from .pricing import Unavailable, invoice_price
    if asset is None:
        return None
    try:
        price, _source = invoice_price(asset)
        units = usd_to_units(cents, price, asset.decimals, asset.invoice_decimals)
    except (Unavailable, ValueError, ArithmeticError):
        return None
    return asset.fmt(units)


def _missing(deal, amount_units: int) -> int:
    """While a payment is still confirming, how much it falls short of the
    invoice (after the tolerance), so the buyer can top up straight away.
    Once confirmed, funding.apply records the authoritative figure in flags."""
    if deal["status"] not in ("awaiting_payment", "confirming") or not amount_units:
        return 0
    received = parse_units(deal["received_units"])
    if not received:
        return 0
    return shortfall_units(received, amount_units, runtime.config.UNDERPAY_TOLERANCE_PERCENT)


def _asset(deal):
    return runtime.config.asset(deal["asset"])


def _fmt(asset, units) -> str | None:
    units = parse_units(units)
    return asset.fmt(units) if asset and units else None


def preview(deal: dict, user) -> dict:
    """A non-member looking at an invite link sees what the deal is and who
    opened it - not the transcript."""
    asset = _asset(deal)
    creator = models.user_by_id(deal["creator_id"])
    reason = deal_service.can_join(deal, user)
    return {"code": deal["code"], "status": deal["status"], "preview": True,
            "details": deal["details"], "asset": asset.public() if asset else None,
            "creator": public_user(creator), "created_at": deal["created_at"],
            "can_join": reason is None, "join_blocked": reason,
            "viewer": {"id": user["id"], "username": user["username"], "role": "guest",
                       "is_admin": bool(user["is_admin"])},
            "actions": [{"id": "deal.join", "label": "Join this deal", "style": "primary",
                         "kind": "button"}] if reason is None else [],
            "events": [], "last_event_id": 0}


def deal_payload(deal: dict, user, after_id: int = 0, include_events: bool = True) -> dict:
    config = runtime.config
    asset = _asset(deal)
    events = db.query("SELECT * FROM events WHERE deal_id = ? AND id > ? ORDER BY id",
                      (deal["id"], after_id)) if include_events else []
    ids = {deal["creator_id"], deal["partner_id"], deal["invite_user_id"], deal["sender_id"],
           deal["receiver_id"]} | {row["user_id"] for row in events}
    people = models.users_by_ids(ids)
    done = completed_counts(ids)

    def person(user_id):
        row = people.get(user_id)
        return public_user(row, completed=done.get(user_id, 0)) if row else None

    flags = models.json_field(deal, "flags")
    adapter = runtime.chains.adapter(deal["asset"], allow_disabled=True) if asset else None
    amount_units = parse_units(deal["amount_units"])
    short_units = parse_units(flags.get("shortfall")) or _missing(deal, amount_units)
    now = time.time()
    watching = funding.watching(deal, now)
    job = db.query("SELECT * FROM payout_jobs WHERE deal_id = ? ORDER BY id DESC LIMIT 1",
                   (deal["id"],), one=True) if deal["status"] in ("paying", "completed",
                                                                    "refunded") else None
    is_ltc = bool(asset and asset.family == "litecoin")
    cents = deal["amount_usd_cents"]

    data = {
        "code": deal["code"],
        "ticket": deal["ticket"],
        "status": deal["status"],
        "phase": states.phase(deal["status"]),
        "details": deal["details"],
        "action": deal["action"],
        "asset": asset.public() if asset else None,
        "creator": person(deal["creator_id"]),
        "partner": person(deal["partner_id"]),
        "invited": person(deal["invite_user_id"])
        if deal["invite_user_id"] and not deal["partner_id"] else None,
        "invited_email": bool(deal["invite_email"] and not deal["invite_user_id"]),
        "sender": person(deal["sender_id"]),
        "receiver": person(deal["receiver_id"]),
        "role_picks": models.json_field(deal, "role_picks"),
        "role_confirms": models.json_field(deal, "role_confirms"),
        "tos_text": deal["tos_text"],
        "tos_edits": deal["tos_edits"],
        "tos_accepts": models.json_field(deal, "tos_accepts"),
        "amount_proposals": models.json_field(deal, "amount_proposals"),
        "amount_confirms": models.json_field(deal, "amount_confirms"),
        "amount_usd": cents / 100 if cents is not None else None,
        "amount_usd_cents": cents,
        "amount": _fmt(asset, amount_units),
        "amount_units": str(amount_units) if amount_units else None,
        "price_usd": deal["price_usd"],
        "amount_estimate": _estimate(asset, cents)
        if deal["status"] == "amount" and cents and not amount_units else None,
        "fees": deal_service.fee_summary(deal),
        "deposit_address": deal["deposit_address"],
        "payment_uri": funding.payment_uri(asset, deal["deposit_address"],
                                           short_units or amount_units)
        if asset and deal["deposit_address"] and amount_units else None,
        "address_url": adapter.address_url(deal["deposit_address"])
        if adapter and deal["deposit_address"] else "",
        "received": _fmt(asset, deal["received_units"]),
        "funded": _fmt(asset, deal["funded_units"]),
        "confirmations": deal["confirmations"],
        "required_confirmations": adapter.required_confirmations if adapter else 1,
        "shortfall": _fmt(asset, short_units),
        "overpaid": _fmt(asset, flags.get("overpaid")),
        "late_payment": bool(flags.get("late")),
        "wrong_asset": bool(flags.get("wrong_asset")),
        "invoice_expires_at": deal["invoice_expires_at"],
        "expires_at": deal["expires_at"],
        "now": now,
        "watch": {"active": watching, "last_checked_at": deal["last_checked_at"],
                  "next_check_at": deal["next_check_at"] if watching else None,
                  "error": deal["check_error"] or "",
                  "poll_seconds": asset.network.poll_seconds if asset else None},
        "funding_txid": deal["funding_txid"],
        "funding_url": adapter.tx_url(deal["funding_txid"]) if adapter and deal["funding_txid"] else "",
        "payout_address": deal["payout_address"],
        "payout_txid": deal["payout_txid"],
        "payout_url": adapter.tx_url(deal["payout_txid"]) if adapter and deal["payout_txid"] else "",
        "payout": _fmt(asset, deal["payout_units"]),
        "fee_paid": _fmt(asset, deal["fee_units"]),
        "network_fee_paid": _fmt(asset, deal["network_fee_units"]),
        "payout_job": {"state": job["state"], "kind": job["kind"]} if job else None,
        "excess_choice": deal["excess_choice"],
        "cancel_requests": models.json_field(deal, "cancel_requests"),
        "dispute_reason": deal["dispute_reason"],
        "created_at": deal["created_at"],
        "updated_at": deal["updated_at"],
        "closed_at": deal["closed_at"],
        "viewer": {"id": user["id"], "username": user["username"],
                   "role": models.role_of(deal, user["id"]),
                   "is_admin": bool(user["is_admin"])},
        "network": config.NETWORK,
        "network_name": asset.network.name if asset else "",
        "explorer_tx": adapter.tx_url(deal["payout_txid"] or deal["funding_txid"] or "")
        if adapter else "",
        "dev_mode": config.DEV_MODE,
    }
    if is_ltc:                                   # read by the pre-multi-coin deal room
        data.update(amount_ltc=data["amount"], funded_ltc=data["funded"],
                    payout_ltc=data["payout"])
    data["scan"] = {"active": False, "checks": 0, "now": now, "until": None,
                    "last_checked_at": deal["last_checked_at"], "error": deal["check_error"] or "",
                    "poll_seconds": data["watch"]["poll_seconds"], "watching": watching}
    data["actions"] = actions(deal, user, people)
    if include_events:
        def name(uid):
            row = people.get(uid)
            return row["username"] if row else ("unknown" if uid else None)
        data["events"] = [{"id": r["id"], "kind": r["kind"], "body": db.loads(r["body"]),
                           "user_id": r["user_id"], "created_at": r["created_at"],
                           "username": name(r["user_id"])} for r in events]
        data["last_event_id"] = events[-1]["id"] if events else after_id
    return data


def actions(deal: dict, user, people: dict | None = None) -> list[dict]:
    uid = user["id"]
    status = deal["status"]
    is_member = uid in models.participants(deal)
    is_admin = bool(user["is_admin"])
    asset = _asset(deal)
    out: list[dict] = []

    def name_of(user_id) -> str:
        row = (people or {}).get(user_id)
        return row["username"] if row else models.username(user_id)

    def add(aid, label, style="secondary", kind="button", **extra):
        out.append({"id": aid, "label": label, "style": style, "kind": kind, **extra})

    if not is_member:
        if is_admin and status == "disputed":
            add("admin.release", "Force release to receiver", "success", kind="admin_address")
            add("admin.refund", "Force refund to sender", "primary", kind="admin_address")
            add("admin.dismiss", "Dismiss dispute", "secondary", kind="reason")
        elif is_admin and status in ("payout_address",):
            add("payout.address", f"{asset.symbol if asset else ''} payout address",
                "primary", kind="address", value=deal["payout_address"],
                network=asset.network.name if asset else "")
            if deal["payout_address"]:
                add("payout.confirm", "Confirm address and pay out", "success", confirm=True)
        return out

    label = asset.label if asset else deal["asset"]
    if status in deal_service.SET_ASSET_STATUSES:
        add("asset.set", f"Coin: {label}", "secondary", kind="asset", value=deal["asset"])

    if status == "awaiting_partner":
        add("deal.invite", "Change invite" if deal["invite_user_id"] or deal["invite_email"]
            else "Invite partner", "secondary", kind="handle",
            value=name_of(deal["invite_user_id"]) if deal["invite_user_id"] else "")
        add("deal.cancel", "Close ticket", "danger", confirm=True)

    elif status == "roles":
        mine = models.json_field(deal, "role_picks").get(str(uid))
        add("role.sending", "Sending (buyer)", "primary" if mine == "sending" else "secondary")
        add("role.receiving", "Receiving (seller)", "primary" if mine == "receiving" else "secondary")
        if mine:
            add("role.reset", "Reset")

    elif status == "role_confirm":
        if not models.json_field(deal, "role_confirms").get(str(uid)):
            add("roles.correct", "Correct", "primary")
            add("roles.incorrect", "Incorrect")

    elif status == "tos":
        accepted = models.json_field(deal, "tos_accepts").get(str(uid))
        if uid == deal["receiver_id"]:
            if deal["tos_edits"] < deal_service.MAX_TOS_EDITS:
                add("tos.set", "Edit terms" if deal["tos_text"] else "Write custom terms",
                    "primary", kind="textarea", value=deal["tos_text"],
                    placeholder="Describe exactly what you are delivering, costs, requirements "
                                "and timelines.",
                    hint=f"{deal_service.MAX_TOS_EDITS - deal['tos_edits']} edits left")
            if not deal["tos_text"] and not accepted:
                add("tos.skip", "Use the default terms")
            elif deal["tos_text"] and not accepted:
                add("tos.accept", "Confirm my terms", "primary")
        elif not accepted:
            add("tos.accept", "Accept terms" if deal["tos_text"] else "Accept default terms",
                "primary")
            add("tos.reject", "Ask for different terms", "danger")
        add("deal.cancel", "Close ticket", "danger", confirm=True)

    elif status == "amount":
        confirmed = str(uid) in models.json_field(deal, "amount_confirms")
        is_sender = uid == deal["sender_id"]
        cents = deal["amount_usd_cents"]
        if cents and not confirmed:
            add("amount.correct", f"Confirm ${cents / 100:,.2f} in {label}", "primary")
            add("amount.incorrect", "Change amount" if is_sender else "Not correct")
        elif not cents and is_sender:
            add("amount.propose", "State amount (USD)", "primary", kind="amount",
                value=None, min=str(runtime.config.MIN_DEAL_USD),
                max=str(runtime.config.MAX_DEAL_USD))
        add("deal.cancel", "Close ticket", "danger", confirm=True)

    elif status in ("awaiting_payment", "confirming"):
        add("payment.scan", "Check now", "secondary")
        if runtime.config.DEV_MODE and uid == deal["sender_id"]:
            add("dev.fund", "Simulate payment (dev)", "secondary")
        add("deal.cancel", "Cancel deal" if status == "awaiting_payment"
            else "Request cancel + refund", "danger", confirm=True)

    elif status == "funded":
        if uid == deal["sender_id"]:
            add("release.request", "Release funds", "primary", confirm=True)
        add("deal.cancel", "Request refund", "secondary", confirm=True)

    elif status == "release_confirm":
        if uid == deal["sender_id"]:
            add("release.back", "Go back")
            excess = payouts.preview_excess(deal)
            if excess:
                add("release.final", "Final confirm release", "success", kind="excess",
                    excess=excess, symbol=asset.symbol if asset else "",
                    network=asset.network.name if asset else "", confirm=True)
            else:
                add("release.final", "Final confirm release", "success", confirm=True)

    elif status == "cancel_requested":
        if str(uid) in models.json_field(deal, "cancel_requests"):
            add("cancel.withdraw", "Withdraw my cancel request")
        else:
            add("cancel.approve", "Agree to cancel + refund", "primary", confirm=True)

    elif status == "payout_address":
        if uid == payouts.recipient_of(deal) or is_admin:
            add("payout.address", f"Your {asset.symbol if asset else ''} address on "
                                  f"{asset.network.name if asset else ''}", "primary",
                kind="address", value=deal["payout_address"],
                network=asset.network.name if asset else "")
            if deal["payout_address"]:
                add("payout.confirm", "Confirm address and get paid", "success", confirm=True)

    elif status == "disputed" and is_admin:
        add("admin.release", "Force release to receiver", "success", kind="admin_address")
        add("admin.refund", "Force refund to sender", "primary", kind="admin_address")
        add("admin.dismiss", "Dismiss dispute", "secondary", kind="reason")

    if status in ("completed", "refunded"):
        mine = db.scalar("SELECT stars FROM ratings WHERE deal_id = ? AND user_id = ?",
                         (deal["id"], uid))
        add("rate", f"Change your rating ({mine}★)" if mine else "Rate this deal", "secondary",
            kind="rating", value=mine or 5)

    if status in states.DISPUTABLE and not any(a["id"] == "dispute.open" for a in out):
        add("dispute.open", "Contact a moderator", "danger", kind="reason")
    return out


def list_item(record: dict, user, names: dict) -> dict:
    asset = runtime.config.asset(record["asset"])
    partner_id = models.other_party(record, user["id"])
    invited = (user["id"] not in models.participants(record)
               and record["invite_user_id"] == user["id"])
    cents = record["amount_usd_cents"]
    return {"code": record["code"], "ticket": record["ticket"], "status": record["status"],
            "phase": states.phase(record["status"]), "details": record["details"][:140],
            "asset": record["asset"], "asset_label": asset.label if asset else record["asset"],
            "symbol": asset.symbol if asset else "",
            "amount": _fmt(asset, record["amount_units"]),
            "amount_usd": cents / 100 if cents is not None else None,
            "role": models.role_of(record, user["id"]),
            "partner": names.get(partner_id), "invited": invited,
            "invited_by": names.get(record["creator_id"]) if invited else None,
            "updated_at": record["updated_at"], "created_at": record["created_at"]}
