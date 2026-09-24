"""End-to-end walk through a whole escrow deal against a running server.

    python tools/e2e.py [--base http://127.0.0.1:5000] [--flow release|refund|dispute|scan]

Requires CHAIN_PROVIDER=mock so the deposit and payout are simulated.
"""
from __future__ import annotations

import argparse
import io
import json
import re
import sys
import time

import requests

PASS, FAIL = 0, 0


def check(label, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {detail}")


class Client:
    def __init__(self, base: str, email: str):
        self.base = base.rstrip("/")
        self.email = email
        self.session = requests.Session()

    def call(self, method: str, path: str, **body):
        url = self.base + path
        resp = self.session.request(method, url, json=body if body else {},
                                    timeout=30)
        try:
            data = resp.json()
        except ValueError:
            data = {"error": resp.text[:200]}
        if resp.status_code >= 400:
            raise RuntimeError(f"{path} -> {resp.status_code}: {data.get('error')}")
        return data

    def login(self):
        try:
            res = self.call("POST", "/api/auth/request", email=self.email)
        except RuntimeError as exc:
            # The short resend cooldown is real behaviour; signing the same
            # account in twice in a row trips it, so wait it out.
            wait = re.search(r"wait (\d+)s", str(exc))
            if "429" not in str(exc) or not wait:
                raise
            time.sleep(int(wait.group(1)) + 1)
            res = self.call("POST", "/api/auth/request", email=self.email)
        code = res.get("dev_code")
        if not code:
            raise RuntimeError("no dev code returned - set CHAIN_PROVIDER=mock "
                               "and leave SMTP_HOST empty")
        out = self.call("POST", "/api/auth/verify", email=self.email, code=code)
        self.user = out["user"]
        return self.user

    def act(self, code: str, action: str, **payload):
        return self.call("POST", f"/api/deals/{code}/action", action=action, **payload)

    def deal(self, code: str):
        return self.call("GET", f"/api/deals/{code}")

    def upload(self, code: str, files, text: str = ""):
        """POST a multipart chat message. `files` is [(name, bytes, mime)]."""
        payload = [("files", (name, blob, mime)) for name, blob, mime in files]
        resp = self.session.post(f"{self.base}/api/deals/{code}/message",
                                 data={"text": text}, files=payload, timeout=60)
        try:
            data = resp.json()
        except ValueError:
            data = {"error": resp.text[:200]}
        if resp.status_code >= 400:
            raise RuntimeError(f"upload -> {resp.status_code}: {data.get('error')}")
        return data

    def raw(self, path: str):
        return self.session.get(self.base + path, timeout=30)


def png_bytes(color=(90, 140, 255), size=(240, 160)) -> bytes:
    from PIL import Image
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def wait_for(client, code, statuses, timeout=45):
    """Nothing checks the chain on a timer. A press opens a scan window and the
    worker does the looking inside it, so this presses only when no window is
    open and otherwise just watches, exactly like a browser would."""
    deadline = time.time() + timeout
    deal = client.deal(code)
    while time.time() < deadline:
        if deal["status"] in statuses:
            return deal
        scan = deal.get("scan") or {}
        if not scan.get("active") and deal["status"] in ("awaiting_payment",
                                                         "confirming"):
            try:
                deal = client.act(code, "payment.scan")
                continue
            except RuntimeError:
                pass                  # capped or racing: fall through and watch
        time.sleep(1.5)
        deal = client.deal(code)
    raise RuntimeError(f"deal stayed in {deal['status']}, wanted {statuses}")


def chat_flow(args, buyer, seller, code):
    """Messages, evidence uploads, file permissions and staff identity."""
    print("\nmessages")
    buyer.call("POST", f"/api/deals/{code}/message", text="hey, sending the goods?")
    seller.call("POST", f"/api/deals/{code}/message", text="yes, one minute")
    events = [e for e in buyer.deal(code)["events"] if e["kind"] == "chat"]
    check("both messages stored", len(events) == 2, str(len(events)))
    check("message text preserved", events[0]["body"]["text"] == "hey, sending the goods?")
    check("plain messages are not marked staff", events[0]["body"].get("staff") is False)

    try:
        buyer.call("POST", f"/api/deals/{code}/message", text="   ")
        check("empty message rejected", False)
    except RuntimeError as exc:
        check("empty message rejected", "attach" in str(exc).lower())

    print("\nevidence uploads")
    seller.upload(code, [("proof.png", png_bytes(), "image/png"),
                         ("delivery.txt", b"account: demo\npassword: demo\n", "text/plain")],
                  text="proof of delivery")
    events = [e for e in seller.deal(code)["events"] if e["kind"] == "chat"]
    latest = events[-1]["body"]
    check("two attachments recorded", len(latest["attachments"]) == 2)
    kinds = sorted(a["kind"] for a in latest["attachments"])
    check("image and file classified", kinds == ["file", "image"], str(kinds))

    image = next(a for a in latest["attachments"] if a["kind"] == "image")
    resp = buyer.raw(f"/api/deals/{code}/files/{image['id']}")
    check("counterparty can open the evidence", resp.status_code == 200)
    check("image served as an image",
          resp.headers.get("Content-Type", "").startswith("image/"),
          resp.headers.get("Content-Type", ""))
    check("image was re-encoded by the server",
          resp.content[:8] == b"\x89PNG\r\n\x1a\n")

    document = next(a for a in latest["attachments"] if a["kind"] == "file")
    resp = buyer.raw(f"/api/deals/{code}/files/{document['id']}")
    check("non-image forced to download",
          "attachment" in resp.headers.get("Content-Disposition", ""),
          resp.headers.get("Content-Disposition", ""))

    outsider = Client(args.base, f"nosy{int(time.time())}@example.com")
    outsider.login()
    resp = outsider.raw(f"/api/deals/{code}/files/{image['id']}")
    check("outsider cannot read evidence", resp.status_code == 403, str(resp.status_code))

    print("\nupload rules")
    try:
        seller.upload(code, [("payload.exe", b"MZ\x90\x00", "application/octet-stream")])
        check("executable rejected", False)
    except RuntimeError as exc:
        check("executable rejected", "not allowed" in str(exc).lower())
    try:
        seller.upload(code, [("fake.png", b"this is not an image at all", "image/png")])
        check("file only pretending to be an image rejected", False)
    except RuntimeError as exc:
        check("file only pretending to be an image rejected",
              "readable image" in str(exc).lower())
    try:
        seller.upload(code, [("huge.png", b"x" * (9 * 1024 * 1024), "image/png")])
        check("oversized upload rejected", False)
    except RuntimeError as exc:
        check("oversized upload rejected",
              "limit" in str(exc).lower() or "413" in str(exc))
    try:
        seller.upload(code, [(f"f{i}.txt", b"data", "text/plain") for i in range(6)])
        check("too many files rejected", False)
    except RuntimeError as exc:
        check("too many files rejected", "at most" in str(exc).lower())

    if args.admin_email:
        print("\nstaff identity")
        mod = Client(args.base, args.admin_email)
        mod.login()
        mod.call("POST", f"/api/deals/{code}/message",
                 text="Moderator here, reviewing this deal.")
        events = [e for e in buyer.deal(code)["events"] if e["kind"] == "chat"]
        check("moderator message flagged as staff", events[-1]["body"]["staff"] is True)
        check("staff role recorded", events[-1]["body"]["role"] == "staff")

    print(f"\n{PASS} passed, {FAIL} failed\n")
    sys.exit(1 if FAIL else 0)


def invite_flow(args, buyer, seller, code):
    """Inviting by @username, uniqueness, and reserved seats."""
    print("\nusername lookup")
    found = buyer.call("GET", f"/api/users/lookup?q={seller.user['username']}")
    check("existing trader is found by username", found["found"] is True)
    check("lookup is case-insensitive",
          buyer.call("GET",
                     f"/api/users/lookup?q={seller.user['username'].upper()}")["found"])
    check("the @ prefix is accepted",
          buyer.call("GET", f"/api/users/lookup?q=@{seller.user['username']}")["found"])
    check("unknown names are reported as missing",
          buyer.call("GET", "/api/users/lookup?q=nobody_at_all_12345")["found"] is False)

    print("\nusernames are unique")
    try:
        seller.call("POST", "/api/me", username=buyer.user["username"])
        check("cannot take another trader's username", False)
    except RuntimeError as exc:
        check("cannot take another trader's username", "taken" in str(exc).lower())
    try:
        seller.call("POST", "/api/me", username=buyer.user["username"].upper())
        check("uniqueness ignores capitalisation", False)
    except RuntimeError as exc:
        check("uniqueness ignores capitalisation", "taken" in str(exc).lower())

    print("\ninviting by username")
    stamp = int(time.time())
    inviter = Client(args.base, f"host{stamp}@example.com"); inviter.login()
    guest = Client(args.base, f"guest{stamp}@example.com"); guest.login()
    stranger = Client(args.base, f"stranger{stamp}@example.com"); stranger.login()

    new_code = inviter.call("POST", "/api/deals", details="Selling an aged account",
                            invite_email="@" + guest.user["username"])["deal"]["code"]
    deal = inviter.deal(new_code)
    check("deal records who it is reserved for",
          deal["invited"] and deal["invited"]["username"] == guest.user["username"])
    check("the room says so",
          any(e["kind"] == "invite.sent" and e["body"].get("username")
              for e in deal["events"]))

    listed = [d for d in guest.call("GET", "/api/deals")["deals"] if d["code"] == new_code]
    check("invite shows on the guest's dashboard", bool(listed))
    check("and is marked as an invitation",
          listed and listed[0]["invited"] is True
          and listed[0]["invited_by"] == inviter.user["username"])

    check("a stranger is not offered the join button",
          not any(a["id"] == "deal.join"
                  for a in stranger.deal(new_code)["actions"]))
    try:
        stranger.act(new_code, "deal.join")
        check("a stranger cannot take the reserved seat", False)
    except RuntimeError as exc:
        check("a stranger cannot take the reserved seat",
              "reserved for" in str(exc).lower(), str(exc)[:80])

    deal = guest.act(new_code, "deal.join")
    check("the invited trader can join", deal["status"] == "roles")
    check("they are now the partner",
          deal["partner"]["username"] == guest.user["username"])

    try:
        inviter.act(new_code, "deal.invite", who="@nobody_at_all_12345")
        check("inviting an unknown username is rejected", False)
    except RuntimeError as exc:
        check("inviting an unknown username is rejected",
              "no trader called" in str(exc).lower()
              or "already has two" in str(exc).lower())

    print("\nprofile")
    stats = buyer.call("GET", "/api/me/stats")
    for key in ("total_deals", "completed", "cancelled", "deals_sent",
                "deals_received", "volume_usd", "largest_deal_usd",
                "completion_rate"):
        check(f"stats include {key}", key in stats)
    check("stats count this trader's deals", stats["total_deals"] >= 1,
          str(stats["total_deals"]))
    check("completion rate is a percentage",
          0 <= stats["completion_rate"] <= 100, str(stats["completion_rate"]))

    resp = buyer.raw(f"/api/users/{buyer.user['username']}/avatar")
    check("default avatar is generated",
          resp.status_code == 200 and "svg" in resp.headers.get("Content-Type", ""),
          resp.headers.get("Content-Type", ""))

    files = {"photo": ("me.png", png_bytes((200, 120, 60)), "image/png")}
    up = buyer.session.post(f"{args.base}/api/me/avatar", files=files, timeout=30)
    check("avatar upload accepted", up.status_code == 200, up.text[:80])
    resp = buyer.raw(f"/api/users/{buyer.user['username']}/avatar")
    check("uploaded avatar is served as a jpeg",
          resp.headers.get("Content-Type") == "image/jpeg",
          resp.headers.get("Content-Type", ""))
    check("avatar was re-encoded", resp.content[:2] == b"\xff\xd8")

    bad = buyer.session.post(f"{args.base}/api/me/avatar",
                             files={"photo": ("x.txt", b"nope", "text/plain")},
                             timeout=30)
    check("non-image avatar rejected", bad.status_code == 400, str(bad.status_code))

    if args.admin_email:
        print("\nmoderator visibility")
        mod = Client(args.base, args.admin_email); mod.login()
        buyer.call("POST", f"/api/deals/{code}/message", text="private note to my partner")
        case = mod.call("GET", f"/api/admin/deals/{code}/case")
        texts = [e["body"].get("text") for e in case["deal"]["events"]
                 if e["kind"] == "chat"]
        check("moderator sees the traders' chat",
              "private note to my partner" in texts, str(texts)[:90])
        check("moderator can open any deal room, not just disputes",
              mod.deal(code)["code"] == code)
        found_msg = mod.call("GET", "/api/admin/db/messages?q=private note")
        check("and can search chat across deals", found_msg["total"] >= 1)

    print(f"\n{PASS} passed, {FAIL} failed\n")
    sys.exit(1 if FAIL else 0)


def terms_flow(args, buyer, seller, code):
    """Who may write terms, who may state the amount, and the skip path."""
    print("\nwho writes the terms")
    sender_actions = [a["id"] for a in buyer.deal(code)["actions"]]
    receiver_actions = [a["id"] for a in seller.deal(code)["actions"]]
    check("sender gets no TOS editor",
          "tos.set" not in sender_actions and "tos.skip" not in sender_actions,
          str(sender_actions))
    check("receiver gets the TOS editor", "tos.set" in receiver_actions)
    check("receiver can skip", "tos.skip" in receiver_actions)

    print("\nskipping custom terms")
    deal = seller.act(code, "tos.skip")
    check("skipping does not finish the stage on its own", deal["status"] == "tos")
    offered = [a for a in buyer.deal(code)["actions"] if a["id"] == "tos.accept"]
    check("sender is offered the default terms", bool(offered),
          str([a["id"] for a in buyer.deal(code)["actions"]]))
    check("and the button says so", offered and offered[0]["label"] == "Accept default terms",
          offered[0]["label"] if offered else "")

    deal = buyer.act(code, "tos.accept")
    check("both accepted -> amount stage", deal["status"] == "amount", deal["status"])

    print("\nwho states the amount")
    check("receiver gets no amount input",
          not any(a["id"] == "amount.propose" for a in seller.deal(code)["actions"]))
    check("sender gets the amount input",
          any(a["id"] == "amount.propose" for a in buyer.deal(code)["actions"]))
    try:
        seller.act(code, "amount.propose", amount=42)
        check("receiver cannot state the amount", False)
    except RuntimeError as exc:
        check("receiver cannot state the amount", "only the sender" in str(exc).lower())

    deal = buyer.act(code, "amount.propose", amount=42)
    check("amount set by the sender alone", deal["amount_usd"] == 42)
    labels = [a["label"] for a in seller.deal(code)["actions"]]
    check("receiver is asked to confirm, not to retype",
          any("Confirm $42.00" in l for l in labels), str(labels))

    deal = seller.act(code, "amount.correct")
    check("one confirmation is not enough", deal["status"] == "amount")
    deal = buyer.act(code, "amount.correct")
    check("both confirmed -> invoice", deal["status"] == "awaiting_payment")

    print(f"\n{PASS} passed, {FAIL} failed\n")
    sys.exit(1 if FAIL else 0)


def cleanup_flow(args, buyer, seller, code):
    """Deleting deals: refuses while funds are held, archives, restores, purges."""
    if not args.admin_email:
        sys.exit("pass --admin-email <an address listed in ADMIN_EMAILS>")
    mod = Client(args.base, args.admin_email)
    mod.login()

    print("\nfunds are protected")
    seller.upload(code, [("evidence.png", png_bytes(), "image/png")], text="proof")
    try:
        mod.call("DELETE", f"/api/admin/deals/{code}")
        check("cannot delete a deal holding funds", False)
    except RuntimeError as exc:
        check("cannot delete a deal holding funds",
              "may hold funds" in str(exc).lower(), str(exc)[:90])

    balance = mod.call("GET", f"/api/admin/deals/{code}/balance")
    check("manual balance check reports the held coins",
          balance["balance_litoshi"] > 0 and balance["empty"] is False)
    check("manual check names the address",
          balance["address"] == mod.deal(code)["deposit_address"])

    try:
        mod.call("DELETE", f"/api/admin/deals/{code}", force=True, check_chain=True)
        check("delete refuses when a check finds real coins", False)
    except RuntimeError as exc:
        check("delete refuses when a check finds real coins",
              "still holds" in str(exc), str(exc)[:90])

    res = mod.call("DELETE", f"/api/admin/deals/{code}", force=True)
    check("forcing without a check goes through", res["mode"] == "archived")
    audit = mod.call("GET", "/api/admin/audit")["audit"][0]
    check("audit records that it was not chain-verified",
          "not chain-verified" in audit["detail"], audit["detail"])
    mod.call("POST", f"/api/admin/deals/{code}/restore")

    try:
        buyer.call("DELETE", f"/api/admin/deals/{code}")
        check("traders cannot delete deals", False)
    except RuntimeError as exc:
        check("traders cannot delete deals", "403" in str(exc))

    buyer.act(code, "release.request")
    buyer.act(code, "release.final")
    seller.act(code, "payout.address", address="LLdEL6LCXFKvkksUeoZFxLdvG7MtgmLQvT")
    deal = seller.act(code, "payout.confirm")
    check("deal settled, so it is now deletable", deal["status"] == "completed")

    print("\narchive and restore")
    res = mod.call("DELETE", f"/api/admin/deals/{code}")
    check("archived", res["mode"] == "archived")
    check("hidden from the trader's dashboard",
          not any(d["code"] == code for d in buyer.call("GET", "/api/deals")["deals"]))
    check("hidden from the admin deal list",
          not any(d["code"] == code
                  for d in mod.call("GET", "/api/admin/deals")["deals"]))
    check("visible when archived are requested",
          any(d["code"] == code
              for d in mod.call("GET", "/api/admin/deals?archived=1")["deals"]))
    check("transcript survives archiving", len(mod.deal(code)["events"]) > 5)

    mod.call("POST", f"/api/admin/deals/{code}/restore")
    check("restored to the dashboard",
          any(d["code"] == code for d in buyer.call("GET", "/api/deals")["deals"]))

    print("\npurge")
    res = mod.call("DELETE", f"/api/admin/deals/{code}", purge=True, reason="test data")
    check("purged", res["mode"] == "purged")
    check("evidence files deleted from disk", res["files_removed"] >= 1,
          str(res["files_removed"]))
    try:
        mod.deal(code)
        check("deal is really gone", False)
    except RuntimeError as exc:
        check("deal is really gone", "404" in str(exc))

    print("\nbulk cleanup")
    preview = mod.call("POST", "/api/admin/deals/cleanup",
                       statuses=["completed", "refunded", "cancelled", "expired"],
                       dry_run=True)
    check("dry run reports without deleting", preview["dry_run"] is True)
    check("dry run lists candidates", isinstance(preview["eligible"], list))
    try:
        mod.call("POST", "/api/admin/deals/cleanup", statuses=["funded"], dry_run=True)
        check("funded status refused for bulk delete", False)
    except RuntimeError as exc:
        check("funded status refused for bulk delete", "safe to delete" in str(exc))

    actions = [a["action"] for a in mod.call("GET", "/api/admin/audit")["audit"]]
    for expected in ("deal.archived", "deal.restored", "deal.purged"):
        check(f"audit recorded {expected}", expected in actions)

    print("\ndeleting accounts")
    try:
        mod.call("DELETE", f"/api/admin/users/{mod.user['id']}")
        check("cannot delete your own account", False)
    except RuntimeError as exc:
        check("cannot delete your own account", "your own account" in str(exc))

    try:
        buyer.call("DELETE", f"/api/admin/users/{seller.user['id']}")
        check("traders cannot delete accounts", False)
    except RuntimeError as exc:
        check("traders cannot delete accounts", "403" in str(exc))

    # The seller is still attached to a deal from the flows above.
    spare = Client(args.base, f"spare{int(time.time())}@example.com")
    spare.login()
    spare_code = spare.call("POST", "/api/deals", details="a deal to hold them")["deal"]["code"]
    try:
        mod.call("DELETE", f"/api/admin/users/{spare.user['id']}")
        check("cannot delete someone still in a deal", False)
    except RuntimeError as exc:
        check("cannot delete someone still in a deal",
              "still appears in" in str(exc), str(exc)[:90])

    mod.call("DELETE", f"/api/admin/deals/{spare_code}", purge=True, reason="test")
    res = mod.call("DELETE", f"/api/admin/users/{spare.user['id']}", reason="test account")
    check("account with no deals is deleted", res["deleted"] == spare.user["username"])
    check("their session stops working",
          _rejected(lambda: spare.call("GET", "/api/deals")))

    preview = mod.call("POST", "/api/admin/users/cleanup", dry_run=True,
                       pattern="example.com")
    check("bulk preview reports without deleting", preview["dry_run"] is True)
    check("moderator is never in the eligible list",
          all(u["username"] != mod.user["username"] for u in preview["eligible"]))

    actions = [a["action"] for a in mod.call("GET", "/api/admin/audit")["audit"]]
    check("audit recorded user.deleted", "user.deleted" in actions)

    print(f"\n{PASS} passed, {FAIL} failed\n")
    sys.exit(1 if FAIL else 0)


def _rejected(call) -> bool:
    try:
        call()
        return False
    except RuntimeError:
        return True


def scan_flow(args, buyer, seller, code):
    """The manual scan window: one press, a fixed burst of looks, then silence.

    Run the server with a short window to exercise the whole thing:
        SCAN_WINDOW_SECONDS=20 SCAN_POLL_SECONDS=3 SCAN_MAX_PER_HOUR=2
    """
    print("\nbefore any press")
    deal = buyer.deal(code)
    scan = deal["scan"]
    window, poll = scan["window_seconds"], scan["poll_seconds"]
    print(f"       window {window}s, one look every {poll}s, "
          f"cap {scan['max_per_hour'] or 'none'}/hour")
    check("nothing has read the chain yet",
          scan["last_checked_at"] is None and not scan["active"])
    check("the button is offered",
          any(a["id"] == "payment.scan" for a in deal["actions"]))
    check("the button says what it does",
          any(a["label"] == "Check for payments" for a in deal["actions"]),
          str([a["label"] for a in deal["actions"]]))

    print("\none press")
    started = buyer.act(code, "payment.scan")
    scan = started["scan"]
    check("a press opens a window", scan["active"])
    left = scan["until"] - scan["now"]
    check("the window is the configured length",
          abs(left - window) < 3, f"{left:.1f}s of {window}s")
    check("the press looks once straight away", scan["checks"] == 1,
          str(scan["checks"]))
    check("the button reports itself busy",
          any(a["id"] == "payment.scan" and a.get("disabled")
              for a in started["actions"]))
    check("the other side sees the same window",
          seller.deal(code)["scan"]["active"])

    try:
        buyer.act(code, "payment.scan")
        check("a second press is refused while one runs", False, "it was allowed")
    except RuntimeError as exc:
        check("a second press is refused while one runs",
              "already running" in str(exc), str(exc))

    if window > 45:
        print(f"       window is {window}s - skipping the timeout checks; "
              f"rerun the server with SCAN_WINDOW_SECONDS=20 to include them")
        return True

    print("\nleaving it alone")
    deadline = time.time() + window + 20
    deal = buyer.deal(code)
    while time.time() < deadline and deal["scan"]["active"]:
        time.sleep(2)
        deal = buyer.deal(code)
    check("the window closes on its own", not deal["scan"]["active"])
    looks = deal["scan"]["checks"]
    check("it looked repeatedly while open", looks > 1, f"{looks} looks")
    check("it looked no more than the window allows",
          looks <= deal["scan"]["looks"] + 1,
          f"{looks} looks, budget {deal['scan']['looks']}")
    check("the deal is still waiting, not expired",
          deal["status"] == "awaiting_payment", deal["status"])
    check("the button comes back",
          any(a["id"] == "payment.scan" and not a.get("disabled")
              for a in deal["actions"]))

    quiet = deal["scan"]["last_checked_at"]
    time.sleep(poll * 2 + 2)
    check("nothing looks at the chain once the window is closed",
          buyer.deal(code)["scan"]["last_checked_at"] == quiet)

    print("\nsecond press, then payment")
    buyer.act(code, "payment.scan")
    buyer.act(code, "dev.fund")
    deadline = time.time() + window + 20
    deal = buyer.deal(code)
    while time.time() < deadline and deal["status"] == "awaiting_payment":
        time.sleep(1.5)
        deal = buyer.deal(code)
    check("the worker finds the payment with no further press",
          deal["status"] in ("confirming", "funded"), deal["status"])

    cap = deal["scan"]["max_per_hour"]
    if cap and cap <= 3:
        print("\nhourly cap")
        deal = wait_for(buyer, code, ("funded",))
        check("funded without anyone pressing again", deal["status"] == "funded")
    return True


def moderation_flow(args, buyer, seller, code):
    """Dispute queue, private notes, bans and the audit trail."""
    if not args.admin_email:
        sys.exit("pass --admin-email <an address listed in ADMIN_EMAILS>")
    mod = Client(args.base, args.admin_email)
    check("moderator has staff rights", mod.login()["is_admin"] is True)

    print("\ndispute queue")
    seller.upload(code, [("evidence.png", png_bytes((200, 60, 60)), "image/png")],
                  text="screenshot of the handover")
    buyer.act(code, "dispute.open", reason="Seller never delivered the account")
    queue = mod.call("GET", "/api/admin/disputes")["disputes"]
    entry = next((d for d in queue if d["code"] == code), None)
    check("case appears in the queue", entry is not None)
    check("queue shows the amount held", entry and float(entry["held_ltc"]) > 0)
    check("queue counts the evidence", entry and entry["evidence"] == 1,
          str(entry and entry["evidence"]))

    case = mod.call("GET", f"/api/admin/deals/{code}/case")
    check("case view carries the full transcript", len(case["deal"]["events"]) > 8)
    check("case view lists the evidence", len(case["attachments"]) == 1)
    check("case view shows both traders",
          case["sender"]["username"] == buyer.user["username"]
          and case["receiver"]["username"] == seller.user["username"])

    print("\nprivate notes")
    mod.call("POST", f"/api/admin/deals/{code}/notes",
             note="Buyer's story checks out, screenshot is from the wrong account.")
    notes = mod.call("GET", f"/api/admin/deals/{code}/case")["notes"]
    check("note saved", len(notes) == 1)
    participant_view = json.dumps(buyer.deal(code))
    check("notes never reach a participant",
          "story checks out" not in participant_view and "notes" not in json.loads(participant_view))
    try:
        buyer.call("GET", f"/api/admin/deals/{code}/case")
        check("participants cannot open the case view", False)
    except RuntimeError as exc:
        check("participants cannot open the case view", "403" in str(exc))

    print("\nbans")
    try:
        mod.call("POST", f"/api/admin/users/{seller.user['id']}/ban",
                 banned=True, reason="under investigation")
        check("cannot ban while their deal holds coins", False)
    except RuntimeError as exc:
        check("cannot ban while their deal holds coins",
              "resolve their funded deals" in str(exc).lower())

    mod.act(code, "admin.release", address="LLdEL6LCXFKvkksUeoZFxLdvG7MtgmLQvT")
    deal = mod.deal(code)
    check("moderator resolved the case", deal["status"] == "completed", deal["status"])

    mod.call("POST", f"/api/admin/users/{seller.user['id']}/ban",
             banned=True, reason="confirmed scammer")
    try:
        seller.deal(code)
        check("banned user is locked out", False)
    except RuntimeError as exc:
        check("banned user is locked out", "401" in str(exc) or "Sign in" in str(exc))

    mod.call("POST", f"/api/admin/users/{seller.user['id']}/ban", banned=False)
    seller.login()
    check("unbanned user can sign in again", seller.deal(code)["code"] == code)

    print("\naudit trail")
    actions = [a["action"] for a in mod.call("GET", "/api/admin/audit")["audit"]]
    for expected in ("deal.force_release", "note.added", "user.ban", "user.unban"):
        check(f"audit recorded {expected}", expected in actions)

    print("\nwallet addresses")
    listing = mod.call("GET", "/api/admin/wallet/addresses")
    check("addresses are listed", len(listing["addresses"]) >= 1)
    entry = listing["addresses"][0]
    for key in ("index", "path", "address", "matches_wallet"):
        check(f"address row has {key}", key in entry)
    check("listing never carries a private key",
          "wif" not in json.dumps(listing).lower())
    check("derived address matches the stored one", entry["matches_wallet"] is True)

    try:
        buyer.call("GET", "/api/admin/wallet/addresses")
        check("traders cannot list escrow addresses", False)
    except RuntimeError as exc:
        check("traders cannot list escrow addresses", "403" in str(exc))

    if listing["keys_exposed"]:
        revealed = mod.call("POST", "/api/admin/wallet/key", index=entry["index"])
        check("key reveal returns a WIF", len(revealed["wif"]) > 40)
        check("reveal names the address it unlocks",
              revealed["address"] == entry["address"])
        actions = [a["action"] for a in mod.call("GET", "/api/admin/audit")["audit"]]
        check("reveal is written to the audit log",
              "wallet.key_revealed" in actions)
        detail = next(a["detail"] for a in mod.call("GET", "/api/admin/audit")["audit"]
                      if a["action"] == "wallet.key_revealed")
        check("audit log records the reveal without the key itself",
              revealed["wif"] not in detail, detail)
        try:
            buyer.call("POST", "/api/admin/wallet/key", index=entry["index"])
            check("traders cannot reveal keys", False)
        except RuntimeError as exc:
            check("traders cannot reveal keys", "403" in str(exc))
    else:
        try:
            mod.call("POST", "/api/admin/wallet/key", index=entry["index"])
            check("key export refused while switched off", False)
        except RuntimeError as exc:
            check("key export refused while switched off",
                  "switched off" in str(exc).lower(), str(exc)[:80])

    print("\ndatabase browser")
    rows = mod.call("GET", "/api/admin/db/messages?q=handover")
    check("chat is searchable for investigations", rows["total"] >= 1)
    audit_now = [a["action"] for a in mod.call("GET", "/api/admin/audit")["audit"]]
    check("searching chat is itself audited", "db.search_messages" in audit_now)
    resp = mod.raw("/api/admin/db/backup")
    check("database backup downloads", resp.status_code == 200
          and resp.content[:15] == b"SQLite format 3", str(resp.status_code))

    print(f"\n{PASS} passed, {FAIL} failed\n")
    sys.exit(1 if FAIL else 0)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:5000")
    parser.add_argument("--flow", default="release",
                        choices=["release", "refund", "dispute", "admin",
                                 "chat", "moderation", "cleanup", "terms",
                                 "invite", "scan"])
    parser.add_argument("--admin-email", default="",
                        help="an address listed in ADMIN_EMAILS, for --flow admin")
    args = parser.parse_args()
    stamp = int(time.time())

    print(f"\n=== {args.flow} flow ===")
    buyer = Client(args.base, f"buyer{stamp}@example.com")
    seller = Client(args.base, f"seller{stamp}@example.com")

    print("\nsign in")
    check("buyer signed in", buyer.login()["username"].startswith("buyer"))
    check("seller signed in", seller.login()["username"].startswith("seller"))

    print("\nticket")
    created = buyer.call("POST", "/api/deals",
                         details="Selling a 2019 aged account, email:pass:token, "
                                 "full access, cap.")
    code = created["deal"]["code"]
    check("deal created", bool(code), code)
    check("the deal opens by its exact code", buyer.deal(code)["code"] == code)
    check("and by a differently-cased code (prefixes may be mixed case)",
          buyer.deal(code.upper())["code"] == code
          and buyer.deal(code.lower())["code"] == code)
    deal = buyer.deal(code)
    check("starts awaiting a partner", deal["status"] == "awaiting_partner")
    check("guidelines posted",
          any(e["kind"] == "guidelines" for e in deal["events"]))

    seller.act(code, "deal.join")
    deal = seller.deal(code)
    check("partner joined -> roles", deal["status"] == "roles")

    if args.flow == "chat":
        return chat_flow(args, buyer, seller, code)

    if args.flow == "invite":
        return invite_flow(args, buyer, seller, code)

    print("\nroles")
    try:
        buyer.act(code, "role.sending")
        seller.act(code, "role.sending")
        check("duplicate role rejected", False, "both were allowed to send")
    except RuntimeError as exc:
        check("duplicate role rejected", "already selected" in str(exc))

    seller.act(code, "role.receiving")
    deal = buyer.deal(code)
    check("both roles set -> confirm", deal["status"] == "role_confirm")
    check("sender is the buyer", deal["sender"]["username"] == buyer.user["username"])

    buyer.act(code, "roles.correct")
    deal = seller.act(code, "roles.correct")
    check("roles confirmed -> tos", deal["status"] == "tos")

    if args.flow == "terms":
        return terms_flow(args, buyer, seller, code)

    print("\nterms")
    check("sender is not offered the TOS editor",
          not any(a["id"] in ("tos.set", "tos.skip")
                  for a in buyer.deal(code)["actions"]))
    check("receiver is offered the TOS editor",
          any(a["id"] == "tos.set" for a in seller.deal(code)["actions"]))
    try:
        buyer.act(code, "tos.set", text="I define the terms")
        check("only receiver may set TOS", False)
    except RuntimeError as exc:
        check("only receiver may set TOS", "receiver" in str(exc).lower())
    try:
        seller.act(code, "tos.set", text="no refunds")
        check("'no refund' TOS rejected", False)
    except RuntimeError as exc:
        check("'no refund' TOS rejected", "no refund" in str(exc).lower())

    seller.act(code, "tos.set",
               text="Aged 2019 account, full access, email:pass:token, no cap. "
                    "Delivered within 30 minutes of funding.")
    seller.act(code, "tos.accept")
    deal = buyer.act(code, "tos.accept")
    check("terms accepted -> amount", deal["status"] == "amount")

    print("\namount")
    deal = seller.deal(code)
    check("receiver is not offered the amount input",
          not any(a["id"] == "amount.propose" for a in deal["actions"]))
    check("sender is offered the amount input",
          any(a["id"] == "amount.propose" for a in buyer.deal(code)["actions"]))
    try:
        seller.act(code, "amount.propose", amount=95)
        check("only the sender can state the amount", False)
    except RuntimeError as exc:
        check("only the sender can state the amount",
              "only the sender" in str(exc).lower(), str(exc)[:80])

    deal = buyer.act(code, "amount.propose", amount=95)
    check("sender's figure is taken straight away", deal["amount_usd"] == 95)
    check("receiver is asked to confirm it",
          any(a["id"] == "amount.correct" for a in seller.deal(code)["actions"]))

    buyer.act(code, "amount.correct")
    deal = seller.act(code, "amount.correct")
    check("invoice issued", deal["status"] == "awaiting_payment")
    check("deposit address derived",
          bool(deal["deposit_address"]) and deal["deposit_address"][0] in "LM")
    check("LTC amount computed", float(deal["amount_ltc"]) > 0)
    print(f"       address {deal['deposit_address']}  "
          f"{deal['amount_ltc']} LTC @ ${deal['rate_usd']:.2f}")

    if args.flow == "scan":
        return scan_flow(args, buyer, seller, code)

    print("\nfunding")
    check("the room offers a scan button",
          any(a["id"] == "payment.scan" for a in deal["actions"]))
    check("the button is labelled for this stage",
          any(a["label"] == "Check for payments" for a in deal["actions"]),
          str([a["label"] for a in deal["actions"]]))
    before = buyer.deal(code)
    check("opening the room does not check the chain",
          before["scan"]["last_checked_at"] is None,
          str(before["scan"]["last_checked_at"]))

    scanned = buyer.act(code, "payment.scan")
    check("a press looks straight away",
          scanned["scan"]["last_checked_at"] is not None)
    check("nothing found before payment", scanned["status"] == "awaiting_payment")

    buyer.act(code, "dev.fund")
    deal = wait_for(buyer, code, ("confirming", "funded"))
    check("payment detected", deal["status"] in ("confirming", "funded"))
    deal = wait_for(buyer, code, ("funded",))
    check("confirmed -> funded", deal["status"] == "funded")
    check("held balance recorded", float(deal["funded_ltc"]) > 0)

    if args.flow == "moderation":
        return moderation_flow(args, buyer, seller, code)

    if args.flow == "cleanup":
        return cleanup_flow(args, buyer, seller, code)

    if args.flow in ("dispute", "admin"):
        print("\ndispute")
        deal = seller.act(code, "dispute.open", reason="Buyer will not respond")
        check("deal disputed", deal["status"] == "disputed")
        check("no payout actions for the parties",
              not any(a["id"].startswith("payout") for a in deal["actions"]))

    if args.flow == "dispute":
        print(f"\n{PASS} passed, {FAIL} failed\n")
        return sys.exit(1 if FAIL else 0)

    if args.flow == "admin":
        print("\nmoderator resolution")
        if not args.admin_email:
            sys.exit("pass --admin-email <an address listed in ADMIN_EMAILS>")
        mod = Client(args.base, args.admin_email)
        check("moderator has staff rights", mod.login()["is_admin"] is True)

        try:
            buyer.call("GET", "/api/admin/deals")
            check("normal users cannot read the mod queue", False)
        except RuntimeError as exc:
            check("normal users cannot read the mod queue", "403" in str(exc))

        queue = mod.call("GET", "/api/admin/deals")["deals"]
        check("disputed deal is in the mod queue",
              any(d["code"] == code for d in queue))

        try:
            buyer.act(code, "admin.release")
            check("normal users cannot force a release", False)
        except RuntimeError as exc:
            check("normal users cannot force a release",
                  "moderator" in str(exc).lower())

        deal = mod.act(code, "admin.release",
                       address="LLdEL6LCXFKvkksUeoZFxLdvG7MtgmLQvT")
        check("moderator released the funds", deal["status"] == "completed",
              deal["status"])
        check("payout broadcast", len(deal["payout_txid"]) == 64)
        check("resolution recorded in the transcript",
              any(e["kind"] == "dispute.resolved" for e in deal["events"]))
        print(f"       moderator sent {deal['payout_ltc']} LTC")
        print(f"\n{PASS} passed, {FAIL} failed\n")
        return sys.exit(1 if FAIL else 0)

    if args.flow == "refund":
        print("\ncancel + refund")
        seller.act(code, "deal.cancel", reason="Cannot deliver")
        deal = buyer.deal(code)
        check("cancellation pending", deal["status"] == "cancel_requested")
        deal = buyer.act(code, "cancel.approve")
        check("both agreed -> payout address", deal["status"] == "payout_address")
        payee, other = buyer, seller
    else:
        print("\nrelease")
        try:
            seller.act(code, "release.request")
            check("only the sender can release", False)
        except RuntimeError as exc:
            check("only the sender can release", "sender" in str(exc).lower())
        deal = buyer.act(code, "release.request")
        check("release pending confirmation", deal["status"] == "release_confirm")
        deal = buyer.act(code, "release.final")
        check("released -> payout address", deal["status"] == "payout_address")
        payee, other = seller, buyer

    print("\npayout")
    try:
        other.act(code, "payout.address", address="LLdEL6LCXFKvkksUeoZFxLdvG7MtgmLQvT")
        check("wrong party cannot set the payout address", False)
    except RuntimeError as exc:
        check("wrong party cannot set the payout address",
              "receiving party" in str(exc).lower())
    try:
        payee.act(code, "payout.address", address="not-a-real-address")
        check("invalid address rejected", False)
    except RuntimeError as exc:
        check("invalid address rejected", "invalid" in str(exc).lower())

    deal = payee.act(code, "payout.address",
                     address="LLdEL6LCXFKvkksUeoZFxLdvG7MtgmLQvT")
    check("address accepted", deal["payout_address"] ==
          "LLdEL6LCXFKvkksUeoZFxLdvG7MtgmLQvT")

    deal = payee.act(code, "payout.confirm")
    expected = "completed" if args.flow == "release" else "refunded"
    check(f"deal {expected}", deal["status"] == expected, deal["status"])
    check("payout txid recorded", len(deal["payout_txid"]) == 64)
    check("payout amount recorded", float(deal["payout_ltc"]) > 0)
    print(f"       sent {deal['payout_ltc']} LTC  tx {deal['payout_txid'][:20]}…")

    print("\nratings")
    buyer.act(code, "rate", stars=5, comment="Fast and smooth")
    seller.act(code, "rate", stars=4)
    profile = seller.call("GET", "/api/me")["user"]
    check("seller rating recorded", profile["rating"] == 5.0, str(profile["rating"]))

    deals = buyer.call("GET", "/api/deals")["deals"]
    check("deal listed on the dashboard",
          any(d["code"] == code and d["status"] == expected for d in deals))

    print(f"\n{PASS} passed, {FAIL} failed\n")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
