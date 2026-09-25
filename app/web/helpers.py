"""Small request helpers shared by the route modules: typed access to JSON
bodies and query strings, and the deal lookup + visibility rule."""
from __future__ import annotations

from flask import request

from .. import models
from ..errors import Forbidden, ValidationError


def body() -> dict:
    """The JSON body as a dict; anything else (no body, bad JSON, a list)
    reads as empty so a handler can always .get()."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def text(data: dict, key: str, default: str = "", max_len: int = 5000) -> str:
    value = data.get(key)
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        raise ValidationError(f"{key} must be text.")
    value = str(value)
    if len(value) > max_len:
        raise ValidationError(f"{key} is too long.")
    return value


def flag(data: dict, key: str, default: bool = False) -> bool:
    value = data.get(key, default)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def arg_int(name: str, default: int = 0, low: int | None = None, high: int | None = None) -> int:
    """A query string is user input like any other: page=abc means page 1."""
    try:
        value = int(request.args.get(name, default) or default)
    except (TypeError, ValueError):
        value = default
    if low is not None:
        value = max(value, low)
    if high is not None:
        value = min(value, high)
    return value


def arg_str(name: str, max_len: int = 120) -> str:
    return (request.args.get(name) or "").strip()[:max_len]


def is_member(deal: dict, user) -> bool:
    return user["id"] in models.participants(deal) or bool(user["is_admin"])


def viewable_deal(code: str, user) -> tuple[dict, bool]:
    """(deal, full_access). Members and moderators see everything. Anyone
    else may only see the invitation preview of an open, unreserved deal (or
    one reserved for them)."""
    deal = models.deal_by_code(code)
    if deal.get("deleted_at") and not user["is_admin"]:
        raise Forbidden("This deal is no longer available.")
    if is_member(deal, user):
        return deal, True
    from ..services.deals import can_join
    if deal["status"] == "awaiting_partner" and can_join(deal, user) is None:
        return deal, False
    raise Forbidden("You are not part of this deal.")
