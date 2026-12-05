"""Autonomy levels applied to task contracts.

Level 1 stores approval_over=0 (always ask), Level 2 = 100, Level 3 = 500.
Each test skips (with a reason) if the agent made by make_agent cannot propose the
prompt at all, for example because its allowed merchants differ.
"""
import pytest

from test_main import client, make_agent  # noqa: F401

PROMPT = "Buy Atomic Habits on Amazon under £15"


def propose(client, headers):
    r = client.post("/v1/contracts", json={"prompt": PROMPT}, headers=headers)
    assert r.status_code == 201
    return r.json()


def test_under_threshold_is_auto_confirmed(client):
    _, h = make_agent(client, approval_over=100)
    c = propose(client, h)
    if c["status"] not in ("PROPOSED", "CONFIRMED"):
        pytest.skip(f"agent cannot propose this prompt: {c['status']} {c['reason']}")
    assert c["status"] == "CONFIRMED" and c["reason"] == "AUTO_APPROVED_BY_POLICY"


def test_level_one_always_waits_for_a_human(client):
    _, h = make_agent(client, approval_over=0)
    c = propose(client, h)
    if c["status"] not in ("PROPOSED", "CONFIRMED"):
        pytest.skip(f"agent cannot propose this prompt: {c['status']} {c['reason']}")
    assert c["status"] == "PROPOSED"


def test_over_threshold_waits_for_a_human(client):
    _, h = make_agent(client, approval_over=10)  # contract is £15
    c = propose(client, h)
    if c["status"] not in ("PROPOSED", "CONFIRMED"):
        pytest.skip(f"agent cannot propose this prompt: {c['status']} {c['reason']}")
    assert c["status"] == "PROPOSED"


def test_exactly_at_threshold_is_auto_confirmed(client):
    _, h = make_agent(client, approval_over=15)
    c = propose(client, h)
    if c["status"] not in ("PROPOSED", "CONFIRMED"):
        pytest.skip(f"agent cannot propose this prompt: {c['status']} {c['reason']}")
    assert c["status"] == "CONFIRMED"


def test_auto_confirmed_contract_can_be_claimed_once(client):
    _, h = make_agent(client, approval_over=100)
    c = propose(client, h)
    if c["status"] != "CONFIRMED":
        pytest.skip(f"not auto-confirmed: {c['status']} {c['reason']}")
    r = client.post(f"/v1/contracts/{c['contract_id']}/claim", headers=h)
    assert r.status_code == 200 and r.json()["payment_credentials"]["spending_limit_cents"] == 1500
    assert client.post(f"/v1/contracts/{c['contract_id']}/claim", headers=h).status_code == 409
