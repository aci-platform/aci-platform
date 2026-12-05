"""SDK contract methods, tested against a fake server (no network needed)."""
import httpx
import pytest

from aci_sdk import ACI, ACIError

CARD = {"number": "9999990000000001", "cvc": "123", "exp_month": 12, "exp_year": 2027,
        "spending_limit_cents": 1500, "currency": "GBP", "single_use": True, "sandbox": True}


def contract(status, reason=None):
    return {"contract_id": "con_1", "status": status, "reason": reason, "message": "m",
            "merchant": "amazon.co.uk", "max_amount": 15.0, "currency": "GBP",
            "expires_at": "2026-12-05T18:00:00Z", "warnings": []}


def make_aci(handler):
    aci = ACI(api_key="aci_test_x", base_url="http://aci.test")
    aci._client = httpx.Client(base_url="http://aci.test", transport=httpx.MockTransport(handler),
                               headers={"Authorization": "Bearer aci_test_x"})
    return aci


def test_auto_confirmed_returns_card_in_one_call():
    def handler(req):
        if req.method == "POST" and req.url.path == "/v1/contracts":
            return httpx.Response(201, json=contract("CONFIRMED", "AUTO_APPROVED_BY_POLICY"))
        if req.url.path == "/v1/contracts/con_1/claim":
            return httpx.Response(200, json={"contract_id": "con_1", "status": "CARD_ISSUED",
                                             "payment_credentials": CARD})
        return httpx.Response(404)
    c, card = make_aci(handler).request_card("Buy a book on Amazon under £15")
    assert c.is_confirmed and card.spending_limit_cents == 1500
    assert "9999990000000001" not in repr(card)


def test_waits_for_human_then_claims():
    polls = {"n": 0}
    def handler(req):
        if req.method == "POST" and req.url.path == "/v1/contracts":
            return httpx.Response(201, json=contract("PROPOSED"))
        if req.method == "GET":
            polls["n"] += 1
            return httpx.Response(200, json=contract("CONFIRMED" if polls["n"] >= 3 else "PROPOSED"))
        return httpx.Response(200, json={"payment_credentials": CARD})
    c, card = make_aci(handler).request_card("x", wait_for_human=10, poll_interval=0)
    assert c.is_confirmed and card is not None and polls["n"] == 3


def test_no_wait_returns_confirm_url_and_no_card():
    def handler(req):
        return httpx.Response(201, json=contract("PROPOSED"))
    c, card = make_aci(handler).request_card("x")
    assert card is None and c.needs_human
    assert c.confirm_url == "http://aci.test/v1/contracts/con_1/confirm"


def test_wait_times_out_without_card():
    def handler(req):
        return httpx.Response(201 if req.method == "POST" else 200, json=contract("PROPOSED"))
    c, card = make_aci(handler).request_card("x", wait_for_human=0.05, poll_interval=0.01)
    assert card is None and c.needs_human


def test_dead_ends_give_no_card():
    for status in ("REJECTED", "DENIED", "EXPIRED", "NEEDS_CLARIFICATION"):
        def handler(req, status=status):
            return httpx.Response(201, json=contract(status, "R"))
        c, card = make_aci(handler).request_card("x")
        assert card is None and c.is_dead_end


def test_second_claim_raises():
    def handler(req):
        return httpx.Response(409, json={"detail": {"reason": "NOT_CONFIRMED"}})
    with pytest.raises(ACIError) as e:
        make_aci(handler).claim_contract("con_1")
    assert e.value.status_code == 409
