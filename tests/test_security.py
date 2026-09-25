"""The audit's security findings, each pinned by a test."""
from __future__ import annotations

from app import db
from tests.conftest import open_deal


def test_csrf_token_required_for_writes(app, trader):
    alice = trader("alice@example.com")
    no_token = alice.client.post("/api/deals", json={"details": "x" * 10})
    assert no_token.status_code == 403 and no_token.get_json()["code"] == "csrf"
    wrong = alice.client.post("/api/deals", json={"details": "x" * 10},
                              headers={"X-CSRF-Token": "nope"})
    assert wrong.status_code == 403
    ok = alice.post("/api/deals", details="x" * 10)
    assert ok.status_code == 201


def test_cross_origin_post_refused(app, trader):
    alice = trader("alice2@example.com")
    response = alice.client.post("/api/deals", json={"details": "hello"},
                                 headers={"X-CSRF-Token": alice.csrf,
                                          "Origin": "https://evil.example"})
    assert response.status_code == 403 and response.get_json()["code"] == "bad_origin"


def test_multipart_upload_needs_csrf(app, trader):
    buyer = trader("b@example.com")
    code = buyer.post("/api/deals", details="Test").get_json()["deal"]["code"]
    import io
    response = buyer.client.post(f"/api/deals/{code}/message",
                                 data={"text": "hi", "files": (io.BytesIO(b"x"), "a.txt")},
                                 content_type="multipart/form-data")
    assert response.status_code == 403


def test_deals_are_not_addressable_by_numeric_id(app, trader):
    """Audit S4."""
    alice, mallory = trader("a3@example.com"), trader("m3@example.com")
    alice.post("/api/deals", details="secret deal details")
    assert mallory.get("/api/deals/1").status_code == 404
    assert mallory.post("/api/deals/1/action", action="deal.join").status_code == 404


def test_reserved_deal_is_private(app, trader):
    alice, bob, mallory = trader("a4@example.com"), trader("b4@example.com"), trader("m4@example.com")
    code = alice.post("/api/deals", details="for bob only", invite=bob.user["username"]).get_json()["deal"]["code"]
    assert mallory.get(f"/api/deals/{code}").status_code == 403
    assert mallory.post(f"/api/deals/{code}/action", action="deal.join").status_code == 403
    preview = bob.get(f"/api/deals/{code}").get_json()
    assert preview["preview"] is True and preview["can_join"] is True
    assert "events" in preview and preview["events"] == []           # no transcript


def test_open_invite_preview_hides_transcript(app, trader):
    alice, bob = trader("a5@example.com"), trader("b5@example.com")
    code = alice.post("/api/deals", details="open deal").get_json()["deal"]["code"]
    preview = bob.get(f"/api/deals/{code}").get_json()
    assert preview["preview"] is True and preview["events"] == []
    joined = bob.act(code, "deal.join")
    assert joined["status"] == "roles" and joined["events"]


def test_nan_amount_rejected(app, trader):
    """Audit B1."""
    buyer, seller = trader("b6@example.com"), trader("s6@example.com")
    code = buyer.post("/api/deals", details="Test").get_json()["deal"]["code"]
    seller.act(code, "deal.join")
    buyer.act(code, "role.sending")
    seller.act(code, "role.receiving")
    buyer.act(code, "roles.correct")
    seller.act(code, "roles.correct")
    seller.act(code, "tos.skip")
    buyer.act(code, "tos.accept")
    response = buyer.client.post(f"/api/deals/{code}/action",
                                 data='{"action":"amount.propose","amount":NaN}',
                                 content_type="application/json",
                                 headers={"X-CSRF-Token": buyer.csrf})
    assert response.status_code == 400
    assert "NaN" not in buyer.client.get(f"/api/deals/{code}").get_data(as_text=True)


def test_login_code_never_returned_on_live_chains(make_app, tmp_path):
    """Audit S1: without SMTP, codes are only shown with the mock chains."""
    app = make_app(MOCK_CHAINS="false", LTC_MNEMONIC=" ".join(["abandon"] * 11 + ["about"]))
    client = app.test_client()
    csrf = client.get("/api/me").get_json()["csrf"]
    response = client.post("/api/auth/request", json={"email": "victim@example.com"},
                           headers={"X-CSRF-Token": csrf})
    assert response.status_code == 200
    assert "dev_code" not in response.get_json()


def test_moderator_cannot_rate(app, trader):
    """Audit S11."""
    from tests.test_flow_ltc import LTC_RECEIVER, mine, pay
    from tests.conftest import run_worker
    buyer, seller, admin = trader("b7@example.com"), trader("s7@example.com"), trader("admin@example.com")
    code = open_deal(buyer, seller, usd="10")
    pay(buyer.deal(code))
    mine(2)
    run_worker()
    buyer.act(code, "release.request")
    buyer.act(code, "release.final")
    seller.act(code, "payout.address", address=LTC_RECEIVER)
    seller.act(code, "payout.confirm")
    run_worker()
    admin.act(code, "rate", expect=403, stars=1)
    buyer.act(code, "rate", stars=5)


def test_admin_routes_need_the_role(app, trader):
    alice = trader("a8@example.com")
    for url in ("/api/admin/deals", "/api/admin/users", "/api/admin/audit", "/api/admin/wallet",
                "/api/admin/settings", "/api/admin/db/deals"):
        assert alice.get(url).status_code == 403, url
    assert alice.post("/api/admin/settings", changes={}).status_code == 403
    anon = app.test_client()
    assert anon.get("/api/admin/deals").status_code == 401
    assert anon.get("/admin").status_code == 302


def test_security_headers(app):
    response = app.test_client().get("/")
    headers = response.headers
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert headers["Referrer-Policy"] == "same-origin"
    api = app.test_client().get("/api/me")
    assert api.headers["Cache-Control"] == "no-store"


def test_rate_limit_on_sign_in(make_app):
    app = make_app(RATE_LIMITS="true")
    client = app.test_client()
    csrf = client.get("/api/me").get_json()["csrf"]
    codes = [client.post("/api/auth/request", json={"email": f"x{i}@example.com"},
                         headers={"X-CSRF-Token": csrf}).status_code for i in range(8)]
    assert codes[:5] == [200] * 5 and 429 in codes[5:]


def test_template_context_has_no_secrets(app):
    from app import runtime
    public = vars(runtime.config.public())
    assert not any("MNEMONIC" in k or "SECRET" in k or "PASS" in k for k in public)


def test_secrets_are_redacted_from_logs(make_app):
    from app import log
    make_app(SMTP_PASS="hunter2-smtp-password")
    assert "hunter2" not in log.redact("login failed with hunter2-smtp-password")
    xprv = ("xprv9s21ZrQH143K3QTDL4LXw2F7HEK3wJUD2nW2nRk4stbPy6cq3jPPqjiChkVvvNKmPGJxWUtg6LnF5kej"
            "MRNNU3TGtRBeJgk33yuGBxrMPHi")
    assert xprv not in log.redact(f"key {xprv}")


def test_transcript_escapes_are_left_to_the_client_but_stored_verbatim(app, trader):
    buyer, seller = trader("b9@example.com"), trader("s9@example.com")
    code = buyer.post("/api/deals", details="<img src=x onerror=alert(1)>").get_json()["deal"]["code"]
    seller.act(code, "deal.join")
    body = buyer.deal(code)
    assert body["details"] == "<img src=x onerror=alert(1)>"     # JSON, never HTML
    assert db.scalar("SELECT COUNT(*) FROM deals") == 1


def test_stale_version_is_a_conflict(app, trader):
    from app import models
    from app.errors import Conflict
    import pytest
    buyer = trader("b10@example.com")
    code = buyer.post("/api/deals", details="Test").get_json()["deal"]["code"]
    deal = models.deal_by_code(code)
    with db.transaction():
        models.update(deal, details="first")
    with pytest.raises(Conflict):
        with db.transaction():
            models.update(deal, details="stale write")


def test_csp_allows_no_inline_script(app):
    """Scripts run only from our files or the nonce'd config block."""
    response = app.test_client().get("/")
    csp = response.headers["Content-Security-Policy"]
    script = next(part for part in csp.split("; ") if part.startswith("script-src"))
    assert "'unsafe-inline'" not in script and "'nonce-" in script
    nonce = script.split("'nonce-")[1].split("'")[0]
    assert f'nonce="{nonce}"' in response.get_data(as_text=True)


def test_no_inline_event_handlers_in_frontend():
    """An onclick= in a template or generated markup would be blocked by the
    CSP above - and is exactly what a strict CSP exists to forbid."""
    import pathlib
    import re
    root = pathlib.Path(__file__).resolve().parent.parent / "web"
    pattern = re.compile(r"\son[a-z]+\s*=\s*[\"'{$]", re.I)
    offenders = [f"{path.relative_to(root)}:{n}" for path in root.rglob("*")
                 if path.suffix in (".html", ".js")
                 for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
                 if pattern.search(line)]
    assert not offenders, offenders
