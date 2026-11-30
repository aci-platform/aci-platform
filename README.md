
[Watch the 35-second demo here](https://www.loom.com/share/1a594289757a4b63a75396c72450c1fc)

# ACI: Agentic Control Interface

ACI is a provider-independent spending-authority layer for AI agents. It gives developers and finance teams deterministic spend controls, atomic budget locks, and single-use virtual cards for autonomous agents.

## The Problem
AI agents hallucinate. If you give an agent a raw credit card or API key, a prompt injection attack or a simple mistake can drain a bank account.

## The Solution
Before an agent makes a purchase, it asks ACI for permission. ACI evaluates the request against a strict policy (max transaction, monthly budget, merchant allowlist). If approved, ACI issues a single-use virtual card capped at the exact amount.

- **Atomic Locks:** Prevents concurrent requests from overspending a budget.
- **Slack Approvals:** Human-in-the-loop for suspicious purchases.
- **MCP Ready:** Plug directly into Claude Desktop or Cursor.

## Try it right now (No signup required)
I generated a public sandbox key for you. Copy and paste this `curl` command into your terminal to see an ALLOW decision and a virtual card generate instantly:

```bash
curl -X POST https://aci-platform-9c2b.onrender.com/v1/authorize \
-H "Content-Type: application/json" \
-H "Authorization: Bearer aci_test_FYUwplXfje3AlJPcFpf25n0F9aS2LKbH" \
-d '{"amount": 85.00, "merchant": "amazon.co.uk", "category": "toner"}'