"""Named approver and per-contract receipt."""
import time

import pytest

import main
from approval_links import make_token
from test_contract_flow import add_contract
from test_main import ADMIN, client, make_agent  # noqa: F401


def receipt(client, cid):
    r = client.get(f"/api/contracts/{cid}/receipt", headers=ADMIN)
    assert r.status_code == 200
    return r.json()


def test_admin_approval_records_the_name(client):
    cid = add_contract()
    r = client.post(f"/v1/contracts/{cid}/approve", json={"approver": "Jo Smith"}, headers=ADMIN)
    assert r.status_code == 200
    d = receipt(client, cid)["decision"]
    assert d["by"] == "Jo Smith" and d["method"] == "admin_token" and d["at"]
    assert d["approver_identity"] == "self-declared"


def test_link_approval_records_name_and_method(client):
    cid = add_contract()
    tok = make_token(cid, int(time.time()) + 600, main.APPROVAL_SECRET)
    r = client.post(f"/v1/contracts/{cid}/approve", json={"approver": "fin@example.com"},
                    headers={"X-Approval-Token": tok})
    assert r.status_code == 200
    d = receipt(client, cid)["decision"]
    assert d["by"] == "fin@example.com" and d["method"] == "signed_link"


def test_missing_name_is_recorded_as_unnamed(client):
    cid = add_contract()
    client.post(f"/v1/contracts/{cid}/approve", headers=ADMIN)
    assert receipt(client, cid)["decision"]["by"] == "unnamed"


def test_rejection_is_recorded_with_name(client):
    cid = add_contract()
    client.post(f"/v1/contracts/{cid}/reject", json={"approver": "Jo"}, headers=ADMIN)
    rc = receipt(client, cid)
    assert rc["status"] == "DENIED" and rc["decision"]["by"] == "Jo" and rc["decision"]["at"]


def test_name_is_cleaned_and_capped(client):
    cid = add_contract()
    client.post(f"/v1/contracts/{cid}/approve",
                json={"approver": "A\x00B\n" + "x" * 150}, headers=ADMIN)
    by = receipt(client, cid)["decision"]["by"]
    assert len(by) <= 120 and "\x00" not in by and "\n" not in by and by.startswith("AB")


def test_overlong_name_is_rejected_by_validation(client):
    cid = add_contract()
    r = client.post(f"/v1/contracts/{cid}/approve", json={"approver": "x" * 300}, headers=ADMIN)
    assert r.status_code == 422


def test_receipt_contains_the_task_and_timeline(client):
    cid = add_contract()
    rc = receipt(client, cid)
    assert rc["request"] == "Buy a book on Amazon under £15" and rc["merchant"] == "amazon.co.uk"
    assert rc["max_amount"] == 15.0 and rc["timeline"]["created_at"] and rc["timeline"]["expires_at"]


def test_receipt_requires_admin(client):
    cid = add_contract()
    assert client.get(f"/api/contracts/{cid}/receipt").status_code in (401, 403)
    assert client.get(f"/api/contracts/{cid}/receipt",
                      headers={"Authorization": "Bearer aci_test_x"}).status_code in (401, 403)


def test_receipt_unknown_contract_is_404(client):
    assert client.get("/api/contracts/con_nope/receipt", headers=ADMIN).status_code == 404


def test_auto_approved_contract_records_the_policy(client):
    _, h = make_agent(client, approval_over=100)
    c = client.post("/v1/contracts", json={"prompt": "Buy Atomic Habits on Amazon under £15"},
                    headers=h).json()
    if c["status"] != "CONFIRMED":
        pytest.skip(f"not auto-confirmed: {c['status']}")
    d = receipt(client, c["contract_id"])["decision"]
    assert d["method"] == "policy" and d["by"] == "policy" and "100.00" in d["note"]


def test_page_asks_for_a_name(client):
    cid = add_contract()
    assert 'id="who"' in client.get(f"/v1/contracts/{cid}/confirm").text
