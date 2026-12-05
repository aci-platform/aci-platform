"""Endpoint tests for confirm / approve / reject / webhook.

They insert Contract rows directly, so they do not depend on the mock LLM parser.
Reuses the `client` fixture and ADMIN headers from tests/test_main.py.
"""
import hashlib, hmac, json, time, uuid
from datetime import timedelta

import pytest

# test_main must be imported first: it sets ADMIN_TOKEN, which main.py requires at import time.
from test_main import ADMIN, client  # noqa: F401  (client is a pytest fixture)
from main import Contract, SessionLocal, utcnow  # noqa: E402

SECRET = "whsec_flow_test"


def add_contract(**kw):
    values = dict(
        id=f"con_{uuid.uuid4().hex[:10]}", agent_id="agent_flow_test",
        prompt_text="Buy a book on Amazon under £15", prompt_hash="x",
        merchant="amazon.co.uk", merchant_patterns=["amazon", "amzn"],
        amount_cents=1500, currency="GBP", status="PROPOSED", summary="s", warnings=[],
        issuer_card_id=None, expires_at=utcnow() + timedelta(minutes=10),
    )
    values.update(kw)
    db = SessionLocal()
    try:
        db.add(Contract(**values))
        db.commit()
    finally:
        db.close()
    return values["id"]


def status_of(cid):
    db = SessionLocal()
    try:
        return db.query(Contract).filter(Contract.id == cid).first().status
    finally:
        db.close()


def stripe_post(client, card_id, amount=1500, merchant="AMAZON.CO.UK", currency="gbp",
                secret=SECRET, sign=True):
    body = json.dumps({"type": "issuing_authorization.request", "data": {"object": {
        "card": {"id": card_id}, "merchant_data": {"name": merchant},
        "pending_request": {"amount": amount, "currency": currency}}}}).encode()
    headers = {"Content-Type": "application/json"}
    if sign:
        ts = int(time.time())
        sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        headers["Stripe-Signature"] = f"t={ts},v1={sig}"
    return client.post("/v1/webhooks/stripe-auth", content=body, headers=headers)


# ---- confirm page ----
def test_confirm_page_shows_contract(client):
    cid = add_contract()
    r = client.get(f"/v1/contracts/{cid}/confirm")
    assert r.status_code == 200
    assert "Approve up to £15.00 at amazon.co.uk" in r.text
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]

def test_confirm_page_escapes_prompt(client):
    cid = add_contract(prompt_text="<script>alert(1)</script>")
    assert "<script>alert(1)</script>" not in client.get(f"/v1/contracts/{cid}/confirm").text

def test_confirm_page_unknown_is_404(client):
    assert client.get("/v1/contracts/con_nope/confirm").status_code == 404


# ---- approve / reject ----
def test_approve_requires_admin(client):
    cid = add_contract()
    assert client.post(f"/v1/contracts/{cid}/approve").status_code in (401, 403)
    assert status_of(cid) == "PROPOSED"

def test_approve_then_cannot_approve_again(client):
    cid = add_contract()
    r = client.post(f"/v1/contracts/{cid}/approve", headers=ADMIN)
    assert r.status_code == 200 and r.json()["status"] == "CONFIRMED"
    assert client.post(f"/v1/contracts/{cid}/approve", headers=ADMIN).status_code == 409

def test_reject(client):
    cid = add_contract()
    r = client.post(f"/v1/contracts/{cid}/reject", headers=ADMIN)
    assert r.status_code == 200 and status_of(cid) == "DENIED"
    assert client.post(f"/v1/contracts/{cid}/approve", headers=ADMIN).status_code == 409

def test_expired_contract_cannot_be_approved(client):
    cid = add_contract(expires_at=utcnow() - timedelta(minutes=1))
    assert client.post(f"/v1/contracts/{cid}/approve", headers=ADMIN).status_code == 409
    assert status_of(cid) == "EXPIRED"

def test_agent_cannot_use_admin_routes_without_token(client):
    cid = add_contract()
    assert client.post(f"/v1/contracts/{cid}/reject",
                       headers={"Authorization": "Bearer aci_test_whatever"}).status_code in (401, 403)


# ---- webhook ----
@pytest.fixture(autouse=True)
def webhook_secret(monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", SECRET)


def test_webhook_rejects_bad_signature(client):
    assert stripe_post(client, "x", secret="wrong").status_code == 400
    assert stripe_post(client, "x", sign=False).status_code == 400

def test_webhook_approves_within_contract_then_blocks_second_use(client):
    card = f"sbx_card_{uuid.uuid4().hex[:8]}"
    cid = add_contract(status="CARD_ISSUED", issuer_card_id=card)
    r = stripe_post(client, card, amount=1500)
    assert r.status_code == 200 and r.json() == {"approved": True}
    assert r.headers.get("stripe-version")
    assert status_of(cid) == "USED"
    assert stripe_post(client, card, amount=100).json() == {"approved": False}

def test_webhook_declines_over_amount_and_keeps_contract_usable(client):
    card = f"sbx_card_{uuid.uuid4().hex[:8]}"
    cid = add_contract(status="CARD_ISSUED", issuer_card_id=card)
    assert stripe_post(client, card, amount=1501).json() == {"approved": False}
    assert status_of(cid) == "CARD_ISSUED"

def test_webhook_declines_wrong_merchant_unknown_card_and_unconfirmed(client):
    card = f"sbx_card_{uuid.uuid4().hex[:8]}"
    add_contract(status="CARD_ISSUED", issuer_card_id=card)
    assert stripe_post(client, card, merchant="SKETCHY LTD").json() == {"approved": False}
    assert stripe_post(client, "sbx_card_unknown").json() == {"approved": False}
    card2 = f"sbx_card_{uuid.uuid4().hex[:8]}"
    add_contract(status="CONFIRMED", issuer_card_id=card2)
    assert stripe_post(client, card2).json() == {"approved": False}

def test_webhook_ignores_other_event_types(client):
    body = json.dumps({"type": "issuing_authorization.created", "data": {"object": {}}}).encode()
    ts = int(time.time())
    sig = hmac.new(SECRET.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    r = client.post("/v1/webhooks/stripe-auth", content=body,
                    headers={"Stripe-Signature": f"t={ts},v1={sig}"})
    assert r.status_code == 200 and "approved" not in r.json()
