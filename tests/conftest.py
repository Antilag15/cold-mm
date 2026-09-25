"""Test harness.

Every test gets a fresh app on a temporary data directory, with the mock
chains, no SMTP, and an explicit environment - the developer's real .env (and
any wallet seed in it) is never read.
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TEST_ENV = {
    "APP_ENV": "test",
    "MOCK_CHAINS": "true",
    "NETWORK": "mainnet",
    "SECRET_KEY": "test-secret-key-that-is-long-enough-0123456789",
    "ADMIN_EMAILS": "admin@example.com",
    "RUN_WORKER_IN_PROCESS": "false",
    "LOG_FORMAT": "pretty",
    "LOG_LEVEL": "WARNING",
    "LOG_REQUESTS": "off",
    "LOG_COLOR": "never",
    "MOCK_BLOCK_SECONDS": "10",
    "REQUIRED_CONFIRMATIONS": "2",
    "MIN_DEAL_USD": "1",
    "SSE_ENABLED": "false",
}
# Anything that could leak in from the developer's shell or .env.
SCRUB = ("WALLET_MNEMONIC", "LTC_MNEMONIC", "EVM_MNEMONIC", "SOLANA_MNEMONIC", "WALLET_SEED_HEX",
         "LTC_SEED_HEX", "CHAIN_PROVIDER", "SMTP_HOST", "PLATFORM_FEE_PERCENT",
         "PLATFORM_FEE_ADDRESS", "LTC_FEE_ADDRESS", "EVM_FEE_ADDRESS", "SOLANA_FEE_ADDRESS",
         "WALLET_EXPOSE_KEYS", "DEAL_PREFIX", "BASE_URL", "DATA_DIR")


@pytest.fixture
def make_app(tmp_path, monkeypatch):
    """make_app(**env) -> a Flask app with those settings on top of TEST_ENV."""
    created = []

    def factory(**overrides):
        for key in SCRUB:
            monkeypatch.delenv(key, raising=False)
        env = {**TEST_ENV, "DATA_DIR": str(tmp_path / "data"),
               "ENV_FILE": str(tmp_path / "no.env"), **{k: str(v) for k, v in overrides.items()}}
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        from app import create_app
        from app.security import limiter
        from app.services import pricing, settings
        limiter.reset()
        pricing.reset_cache()
        settings.invalidate()
        app = create_app(start_worker=False)
        for symbol, price in (("LTC", "50"), ("ETH", "2500"), ("SOL", "150"), ("USDT", "1"),
                              ("USDC", "1"), ("POL", "0.5"), ("BNB", "600")):
            pricing.seed(symbol, price)
        created.append(app)
        return app

    yield factory
    from app import db
    db.close_thread_connection()


@pytest.fixture
def app(make_app):
    return make_app()


class Trader:
    """A signed-in test client that knows its CSRF token."""

    def __init__(self, app, email: str):
        self.client = app.test_client()
        self.email = email
        response = self.client.post("/api/auth/request", json={"email": email},
                                    headers={"X-CSRF-Token": self._csrf()})
        assert response.status_code == 200, response.get_json()
        code = response.get_json()["dev_code"]
        response = self.client.post("/api/auth/verify", json={"email": email, "code": code},
                                    headers={"X-CSRF-Token": self._csrf()})
        assert response.status_code == 200, response.get_json()
        self.csrf = response.get_json()["csrf"]
        self.user = response.get_json()["user"]

    def _csrf(self) -> str:
        return self.client.get("/api/me").get_json()["csrf"]

    def post(self, url, **json):
        return self.client.post(url, json=json, headers={"X-CSRF-Token": self.csrf})

    def get(self, url):
        return self.client.get(url)

    def act(self, code: str, action: str, expect: int = 200, **data):
        response = self.post(f"/api/deals/{code}/action", action=action, **data)
        assert response.status_code == expect, (action, response.status_code, response.get_json())
        return response.get_json()

    def deal(self, code: str) -> dict:
        response = self.get(f"/api/deals/{code}")
        assert response.status_code == 200, response.get_json()
        return response.get_json()


@pytest.fixture
def trader(app):
    return lambda email: Trader(app, email)


def run_worker(max_rounds: int = 20) -> None:
    """Drive the watcher and payout executor until nothing is due."""
    import time as _time
    from app import db
    from app.services import funding, payouts
    for _ in range(max_rounds):
        did = False
        # everything scheduled in the future is due now in a test
        db.execute("UPDATE deals SET next_check_at = ? WHERE next_check_at IS NOT NULL",
                   (_time.time() - 1,))
        db.execute("UPDATE payout_jobs SET next_attempt_at = 0 WHERE state IN ('queued','running')")
        for deal_id in funding.due():
            funding.run_check(deal_id)
            did = True
        for job_id in payouts.due_jobs():
            payouts.advance(job_id)
            did = True
        if not did:
            return


def open_deal(buyer: Trader, seller: Trader, usd="100", asset="LTC") -> str:
    """Create a deal and walk it through setup to an issued invoice."""
    created = buyer.post("/api/deals", details="Test goods", asset=asset)
    assert created.status_code == 201, created.get_json()
    code = created.get_json()["deal"]["code"]
    seller.act(code, "deal.join")
    buyer.act(code, "role.sending")
    seller.act(code, "role.receiving")
    buyer.act(code, "roles.correct")
    seller.act(code, "roles.correct")
    seller.act(code, "tos.skip")
    buyer.act(code, "tos.accept")
    buyer.act(code, "amount.propose", amount=usd)
    buyer.act(code, "amount.correct")
    deal = seller.act(code, "amount.correct")
    assert deal["status"] == "awaiting_payment", deal["status"]
    return code
