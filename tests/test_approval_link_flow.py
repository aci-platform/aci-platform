"""Signed approval links and Slack contract alerts, end to end through the API."""
import time

import test_contract_flow as flow  # sets up ADMIN_TOKEN via test_main, provides helpers
from test_contract_flow import add_contract, status_of
from test_main import ADMIN, client, make_agent  # noqa: F401

import main
from approval_links import make_token


def link_token(cid, ttl=600, secret=None):
    return make_token(cid, int(time.time()) + ttl, secret or main.APPROVAL_SECRET)


def test_valid_link_approves_without_admin_token(client):
    cid = add_contract()
    r = client.post(f"/v1/contracts/{cid}/approve",
                    headers={"X-Approval-Token": link_token(cid)})
    assert r.status_code == 200 and status_of(cid) == "CONFIRMED"

def test_valid_link_can_reject(client):
    cid = add_contract()
    r = client.post(f"/v1/contracts/{cid}/reject",
                    headers={"X-Approval-Token": link_token(cid)})
    assert r.status_code == 200 and status_of(cid) == "DENIED"

def test_link_for_another_contract_is_refused(client):
    a, b = add_contract(), add_contract()
    r = client.post(f"/v1/contracts/{b}/approve", headers={"X-Approval-Token": link_token(a)})
    assert r.status_code == 401 and status_of(b) == "PROPOSED"

def test_expired_link_is_refused(client):
    cid = add_contract()
    r = client.post(f"/v1/contracts/{cid}/approve",
                    headers={"X-Approval-Token": link_token(cid, ttl=-5)})
    assert r.status_code == 401 and status_of(cid) == "PROPOSED"

def test_link_signed_with_wrong_secret_is_refused(client):
    cid = add_contract()
    r = client.post(f"/v1/contracts/{cid}/approve",
                    headers={"X-Approval-Token": link_token(cid, secret="not-the-secret")})
    assert r.status_code == 401

def test_link_cannot_be_replayed(client):
    cid = add_contract()
    h = {"X-Approval-Token": link_token(cid)}
    assert client.post(f"/v1/contracts/{cid}/approve", headers=h).status_code == 200
    assert client.post(f"/v1/contracts/{cid}/approve", headers=h).status_code == 409

def test_admin_token_still_works(client):
    cid = add_contract()
    assert client.post(f"/v1/contracts/{cid}/approve", headers=ADMIN).status_code == 200

def test_page_with_valid_link_hides_admin_box_and_sets_no_referrer(client):
    cid = add_contract()
    tok = link_token(cid)
    r = client.get(f"/v1/contracts/{cid}/confirm?t={tok}")
    assert 'id="tok"' not in r.text and tok in r.text
    assert r.headers["referrer-policy"] == "no-referrer"

def test_page_without_or_with_bad_link_asks_for_admin_token(client):
    cid = add_contract()
    for q in ("", "?t=garbage", f"?t={link_token(cid, ttl=-5)}"):
        r = client.get(f"/v1/contracts/{cid}/confirm{q}")
        assert 'id="tok"' in r.text and "garbage" not in r.text.replace("t=garbage", "")


def test_proposed_contract_sends_slack_link_and_agent_never_sees_it(client, monkeypatch):
    calls = []
    monkeypatch.setattr(main, "send_slack_contract_alert",
                        lambda *a, **k: calls.append(a))
    _, h = make_agent(client, approval_over=0)  # Level 1: always needs a human
    r = client.post("/v1/contracts", json={"prompt": "Buy Atomic Habits on Amazon under £15"},
                    headers=h)
    body = r.json()
    if body["status"] != "PROPOSED":
        import pytest
        pytest.skip(f"agent cannot propose this prompt: {body['status']}")
    assert len(calls) == 1
    agent_name, summary, status, link = calls[0]
    assert status == "PROPOSED" and "/confirm?t=" in link and body["contract_id"] in link
    assert "?t=" not in r.text and "t=" not in str(body.get("message", ""))


def test_auto_approved_contract_alert_has_no_link(client, monkeypatch):
    calls = []
    monkeypatch.setattr(main, "send_slack_contract_alert", lambda *a, **k: calls.append(a))
    _, h = make_agent(client, approval_over=100)
    r = client.post("/v1/contracts", json={"prompt": "Buy Atomic Habits on Amazon under £15"},
                    headers=h)
    if r.json()["status"] != "CONFIRMED":
        import pytest
        pytest.skip("not auto-confirmed")
    assert len(calls) == 1 and calls[0][2] == "CONFIRMED" and calls[0][3] is None
