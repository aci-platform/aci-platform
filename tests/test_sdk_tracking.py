import httpx
import pytest

from aci_sdk import ACI, ACIError


def make_aci(handler):
    aci = ACI(api_key="aci_test_x", base_url="http://aci.test")
    aci._client = httpx.Client(base_url="http://aci.test", transport=httpx.MockTransport(handler),
                               headers={"Authorization": "Bearer aci_test_x"})
    return aci


def test_contract_carries_track_url():
    def handler(req):
        return httpx.Response(201, json={"contract_id": "con_1", "status": "PROPOSED", "message": "m",
                                         "track_url": "http://aci.test/track/con_1?k=abc"})
    c = make_aci(handler).propose_contract("Buy toner on Amazon under £15")
    assert c.track_url == "http://aci.test/track/con_1?k=abc"


def test_report_posts_a_note():
    seen = []
    def handler(req):
        seen.append((req.method, req.url.path))
        return httpx.Response(201, json={"ok": True})
    make_aci(handler).report("con_1", "Searching Amazon")
    assert seen == [("POST", "/v1/contracts/con_1/events")]


def test_report_on_closed_contract_raises():
    def handler(req):
        return httpx.Response(409, json={"detail": {"reason": "CONTRACT_CLOSED"}})
    with pytest.raises(ACIError):
        make_aci(handler).report("con_1", "x")
