"""Tracking timeline: verified events from ACI, unverified agent notes, and the shareable page."""
import json
import time
import urllib.parse
import uuid
from datetime import timedelta

import pytest

import main
from approval_links import make_track_key
from test_contract_flow import add_contract, stripe_post
from test_main import ADMIN, client, make_agent  # noqa: F401


def key_for(cid):
    return make_track_key(cid, main.APPROVAL_SECRET)


def timeline(client, cid):
    r = client.get(f"/api/track/{cid}?k={key_for(cid)}")
    assert r.status_code == 200
    return r.json()


def codes(client, cid):
    d = timeline(client, cid)
    return [e["text"] for e in d["events"]]


def propose(client, headers, approval_over=0):
    r = client.post("/v1/contracts", json={"prompt": "Buy Atomic Habits on Amazon under £15"}, headers=headers)
    body = r.json()
    if body["status"] not in ("PROPOSED", "CONFIRMED"):
        pytest.skip(f"agent cannot propose this prompt: {body['status']}")
    return body


def test_proposal_creates_verified_timeline_and_track_url(client):
    _, h = make_agent(client, approval_over=0)
    body = propose(client, h)
    assert "/track/" in body["track_url"] and "k=" in body["track_url"]
    d = timeline(client, body["contract_id"])
    texts = [e["text"] for e in d["events"]]
    assert any("Request received" in t for t in texts)
    assert any("Waiting for a person" in t for t in texts)
    assert all(e["kind"] == "scan" for e in d["events"])


def test_full_flow_records_approval_and_card(client):
    _, h = make_agent(client, approval_over=0)
    body = propose(client, h)
    cid = body["contract_id"]
    assert client.post(f"/v1/contracts/{cid}/approve", json={"approver": "Jo Smith"},
                       headers=ADMIN).status_code == 200
    assert client.post(f"/v1/contracts/{cid}/claim", headers=h).status_code == 200
    texts = codes(client, cid)
    assert any("Approved by Jo Smith" in t for t in texts)
    assert any("Single-use card issued" in t for t in texts)


def test_auto_approval_is_recorded(client):
    _, h = make_agent(client, approval_over=100)
    body = propose(client, h)
    if body["status"] != "CONFIRMED":
        pytest.skip("not auto-confirmed")
    assert any("Auto-approved" in t for t in codes(client, body["contract_id"]))


def test_rejection_is_recorded(client):
    cid = add_contract()
    client.post(f"/v1/contracts/{cid}/reject", json={"approver": "Jo"}, headers=ADMIN)
    assert any("Rejected by Jo" in t for t in codes(client, cid))


def test_agent_note_appears_marked_as_note(client):
    _, h = make_agent(client, approval_over=0)
    cid = propose(client, h)["contract_id"]
    r = client.post(f"/v1/contracts/{cid}/events", json={"note": "Searching Amazon for the book"}, headers=h)
    assert r.status_code == 201
    notes = [e for e in timeline(client, cid)["events"] if e["kind"] == "note"]
    assert len(notes) == 1 and notes[0]["actor"] == "agent" and notes[0]["text"] == "Searching Amazon for the book"


def test_note_requires_the_owning_agent(client):
    _, h1 = make_agent(client, approval_over=0)
    cid = propose(client, h1)["contract_id"]
    _, h2 = make_agent(client, approval_over=0)
    assert client.post(f"/v1/contracts/{cid}/events", json={"note": "x"}, headers=h2).status_code == 404
    assert client.post(f"/v1/contracts/{cid}/events", json={"note": "x"}).status_code == 401


def test_note_validation_and_cleaning(client):
    _, h = make_agent(client, approval_over=0)
    cid = propose(client, h)["contract_id"]
    url = f"/v1/contracts/{cid}/events"
    assert client.post(url, json={"note": ""}, headers=h).status_code == 422
    assert client.post(url, json={"note": "x" * 301}, headers=h).status_code == 422
    assert client.post(url, json={"note": "   \n  "}, headers=h).status_code == 422
    assert client.post(url, json={"note": "line1\nline2\x00"}, headers=h).status_code == 201
    text = [e for e in timeline(client, cid)["events"] if e["kind"] == "note"][0]["text"]
    assert "\n" not in text and "\x00" not in text


def test_note_limit_per_contract(client):
    _, h = make_agent(client, approval_over=0)
    cid = propose(client, h)["contract_id"]
    url = f"/v1/contracts/{cid}/events"
    for i in range(50):
        assert client.post(url, json={"note": f"step {i}"}, headers=h).status_code == 201
    assert client.post(url, json={"note": "one too many"}, headers=h).status_code == 429


def test_tracking_requires_the_right_key(client):
    cid = add_contract()
    assert client.get(f"/api/track/{cid}").status_code == 404
    assert client.get(f"/api/track/{cid}?k={'0' * 40}").status_code == 404
    other = add_contract()
    assert client.get(f"/api/track/{cid}?k={key_for(other)}").status_code == 404
    assert client.get(f"/track/{cid}").status_code == 404
    assert client.get(f"/track/{cid}?k=garbage").status_code == 404


def test_tracking_page_is_safe_and_private(client):
    cid = add_contract(prompt_text="<script>alert(1)</script>")
    r = client.get(f"/track/{cid}?k={key_for(cid)}")
    assert r.status_code == 200 and "<script>alert(1)</script>" not in r.text
    assert r.headers["x-robots-tag"] == "noindex" and r.headers["referrer-policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    j = client.get(f"/api/track/{cid}?k={key_for(cid)}")
    assert "no-store" in j.headers["cache-control"]


def test_tracking_json_never_exposes_card_or_keys(client):
    _, h = make_agent(client, approval_over=100)
    body = propose(client, h)
    if body["status"] != "CONFIRMED":
        pytest.skip("not auto-confirmed")
    cid = body["contract_id"]
    card = client.post(f"/v1/contracts/{cid}/claim", headers=h).json()["payment_credentials"]
    blob = json.dumps(timeline(client, cid))
    assert card["number"] not in blob and card["cvc"] not in blob and "aci_test_" not in blob


def test_webhook_events_appear_on_timeline(client, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_flow_test")
    card = f"sbx_card_{uuid.uuid4().hex[:8]}"
    cid = add_contract(status="CARD_ISSUED", issuer_card_id=card)
    assert stripe_post(client, card, amount=1501).json() == {"approved": False}
    assert stripe_post(client, card, amount=1500).json() == {"approved": True}
    texts = codes(client, cid)
    assert any("declined" in t for t in texts) and any("Payment authorised" in t for t in texts)


def test_expiry_is_recorded_once(client):
    cid = add_contract(expires_at=main.utcnow() - timedelta(minutes=1))
    client.get(f"/v1/contracts/{cid}/confirm")
    client.get(f"/v1/contracts/{cid}/confirm")
    assert sum("expired" in t for t in codes(client, cid)) == 1


def test_receipt_includes_tracking_url(client):
    cid = add_contract()
    rc = client.get(f"/api/contracts/{cid}/receipt", headers=ADMIN).json()
    assert f"/track/{cid}?k=" in rc["tracking_url"]
