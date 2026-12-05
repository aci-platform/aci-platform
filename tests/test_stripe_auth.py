import hashlib, hmac, time
from datetime import datetime, timedelta, timezone

from stripe_auth import decide, verify_signature
from confirm_page import render_confirm_page

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
SECRET = "whsec_test"


def contract(**kw):
    base = dict(status="CARD_ISSUED", merchant_names=["amazon", "amzn"], amount_cents=1500,
                currency="GBP", expires_at=NOW + timedelta(minutes=30), used=False)
    base.update(kw)
    return base


def auth(amount=1500, currency="gbp", merchant="AMAZON.CO.UK"):
    return {"pending_request": {"amount": amount, "currency": currency},
            "merchant_data": {"name": merchant}, "card": {"id": "ic_1"}}


def sign(body, ts, secret=SECRET):
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


# signature
def test_signature_valid():
    body, ts = b'{"a":1}', int(time.time())
    assert verify_signature(body, sign(body, ts), SECRET)

def test_signature_tampered_body():
    ts = int(time.time())
    assert not verify_signature(b'{"a":2}', sign(b'{"a":1}', ts), SECRET)

def test_signature_wrong_secret():
    body, ts = b"x", int(time.time())
    assert not verify_signature(body, sign(body, ts, "other"), SECRET)

def test_signature_too_old():
    body = b"x"
    ts = int(time.time()) - 1000
    assert not verify_signature(body, sign(body, ts), SECRET)

def test_signature_missing_or_garbage():
    assert not verify_signature(b"x", None, SECRET)
    assert not verify_signature(b"x", "garbage", SECRET)
    assert not verify_signature(b"x", "t=1,v1=abc", "")


# decisions
def test_exact_amount_approved():
    assert decide(auth(1500), contract(), NOW).approved

def test_under_amount_approved():
    assert decide(auth(999), contract(), NOW).approved

def test_one_cent_over_declined():
    d = decide(auth(1501), contract(), NOW)
    assert not d.approved and d.reason == "EXCEEDS_CONTRACT_AMOUNT"

def test_wrong_merchant():
    assert decide(auth(merchant="SKETCHY SHOP"), contract(), NOW).reason == "MERCHANT_MISMATCH"

def test_missing_merchant_name():
    assert decide(auth(merchant=""), contract(), NOW).reason == "MERCHANT_MISMATCH"

def test_currency_mismatch():
    assert decide(auth(currency="usd"), contract(), NOW).reason == "CURRENCY_MISMATCH"

def test_expired():
    c = contract(expires_at=NOW - timedelta(seconds=1))
    assert decide(auth(), c, NOW).reason == "CONTRACT_EXPIRED"

def test_not_active_yet():
    for status in ("PROPOSED", "CONFIRMED", "USED", "EXPIRED", "DENIED", "REVOKED"):
        assert decide(auth(), contract(status=status), NOW).reason == "CONTRACT_NOT_ACTIVE"

def test_already_used():
    assert decide(auth(), contract(used=True), NOW).reason == "CONTRACT_ALREADY_USED"

def test_no_contract():
    assert decide(auth(), None, NOW).reason == "NO_CONTRACT"

def test_malformed_and_bad_amounts_fail_closed():
    assert not decide({}, contract(), NOW).approved
    assert not decide(auth(0), contract(), NOW).approved
    assert not decide(auth(-5), contract(), NOW).approved
    assert not decide(auth(True), contract(), NOW).approved
    assert not decide(auth("1500"), contract(), NOW).approved

def test_empty_merchant_list_declines():
    assert not decide(auth(), contract(merchant_names=[]), NOW).approved


# confirm page
def page_contract(prompt="Buy Atomic Habits on Amazon under £15"):
    return dict(id="con_abc", merchant_display="Amazon UK", amount_cents=1500, currency="GBP",
                expires_at=NOW + timedelta(minutes=30), prompt=prompt)

def test_page_shows_amount_and_merchant():
    html = render_confirm_page(page_contract())
    assert "Approve up to £15.00 at Amazon UK" in html and 'id="yes"' in html

def test_page_escapes_hostile_prompt():
    html = render_confirm_page(page_contract('<script>alert(1)</script>'))
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html

def test_page_has_no_buttons_when_not_open():
    for s in ("approved", "rejected", "expired"):
        assert 'id="yes"' not in render_confirm_page(page_contract(), s)
