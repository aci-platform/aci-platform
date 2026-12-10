import os
import httpx
from mcp.server import MCPServer

# Initialize FastMCP server
mcp = MCPServer("ACI Spend Guardrails")

# Your live Render URL
ACI_BASE_URL = "https://aci-platform-9c2b.onrender.com"
# The API key for the sandbox agent you created on the dashboard
ACI_API_KEY = os.getenv("ACI_API_KEY", "aci_test_xx")

@mcp.tool()
async def check_budget_and_request_card(amount: float, merchant: str, category: str, task_reason: str) -> str:
    """
    Request a single-use virtual card for an AI agent purchase.
    Use this tool before making any purchase. 
    It will return ALLOW with card details, DECLINE, or REVIEW (requires human approval).
    """
    async with httpx.AsyncClient() as client:
        headers = {"Authorization": f"Bearer {ACI_API_KEY}"}
        payload = {
            "amount": amount,
            "merchant": merchant,
            "category": category
        }
        
        try:
            response = await client.post(
                f"{ACI_BASE_URL}/v1/authorize",
                json=payload,
                headers=headers,
                timeout=30.0 # Render free tier can take up to 50s to wake up
            )
            response.raise_for_status()
            data = response.json()
            
            if data["decision"] == "ALLOW":
                card = data["payment_credentials"]
                return "APPROVED. " + _card_text(card)
            elif data["decision"] == "REVIEW":
                return f"REQUIRES HUMAN APPROVAL. Decision ID: {data['evidence_id']}. Do not make the purchase yet. Tell the user to check their dashboard."
            else:
                return f"DECLINED. Reason: {data['reason']}. Do not make this purchase."
                
        except Exception as e:
            return f"ERROR: Could not connect to ACI API. {str(e)}"

@mcp.tool()
async def check_approval_status(decision_id: str) -> str:
    """
    If a previous purchase returned REVIEW, use this to check if a human has approved it yet.
    If APPROVED, it will return the virtual card details.
    """
    async with httpx.AsyncClient() as client:
        headers = {"Authorization": f"Bearer {ACI_API_KEY}"}
        
        try:
            response = await client.get(
                f"{ACI_BASE_URL}/v1/decisions/{decision_id}",
                headers=headers,
                timeout=30.0
            )
            response.raise_for_status()
            data = response.json()
            
            if data["review_status"] == "APPROVED":
                claim = await client.post(
                    f"{ACI_BASE_URL}/v1/reviews/{decision_id}/claim", headers=headers, timeout=30.0)
                if claim.status_code == 409:
                    return ("The card for this approval was already collected, so it cannot be "
                            "issued again. Do not request another one for the same purchase.")
                claim.raise_for_status()
                return "HUMAN APPROVED. " + _card_text(claim.json()["payment_credentials"])
            elif data["review_status"] == "REJECTED":
                return "HUMAN REJECTED. Do not make the purchase."
            else:
                return "STILL PENDING. The human has not approved it yet."
                
        except Exception as e:
            return f"ERROR: {str(e)}"


# ---------------------------------------------------------------------------
# Task contracts: describe the purchase in words, get a single-use card for it
# ---------------------------------------------------------------------------
_SYMBOL = {"GBP": "£", "USD": "$", "EUR": "€"}


def _card_text(card: dict) -> str:
    symbol = _SYMBOL.get(card.get("currency", ""), "")
    limit = card["spending_limit_cents"] / 100
    return (f"Use this card: {card['number']} | CVC: {card['cvc']} | "
            f"Exp: {card['exp_month']}/{card['exp_year']} | "
            f"Limit: {symbol}{limit:.2f} | Single use. These details are shown once, so keep them.")


def _confirm_url(contract_id: str) -> str:
    return f"{ACI_BASE_URL}/v1/contracts/{contract_id}/confirm"


async def _claim_card(client: httpx.AsyncClient, contract_id: str) -> str:
    headers = {"Authorization": f"Bearer {ACI_API_KEY}"}
    response = await client.post(
        f"{ACI_BASE_URL}/v1/contracts/{contract_id}/claim", headers=headers, timeout=30.0)
    if response.status_code == 409:
        return ("The card for this contract was already collected, so it cannot be issued again. "
                "Do not request another one for the same task.")
    response.raise_for_status()
    return "APPROVED. " + _card_text(response.json()["payment_credentials"])


def _track_text(data: dict) -> str:
    url = data.get("track_url")
    return f" Live tracking page (share it with the person): {url}" if url else ""


def _contract_outcome(data: dict) -> str:
    """Plain-language text for contracts that did not lead to a card."""
    status = data["status"]
    if status == "PROPOSED":
        return (f"WAITING FOR HUMAN APPROVAL. Contract ID: {data['contract_id']}. "
                f"{data.get('message', '')} The user has been sent an approval request (if their alerts "
                f"are on); otherwise they can approve it at {_confirm_url(data['contract_id'])}. "
                "When they say it is approved, call check_contract with this ID. "
                "Do not make the purchase yet." + _track_text(data))
    if status == "NEEDS_CLARIFICATION":
        return (f"NEEDS CLARIFICATION ({data.get('reason')}). {data.get('message', '')} "
                "Ask the user for the missing detail and call request_task_contract again.")
    if status == "REJECTED":
        return (f"NOT ALLOWED ({data.get('reason')}). {data.get('message', '')} "
                "Do not make this purchase.")
    if status == "DENIED":
        return "HUMAN REJECTED this purchase. Do not make it."
    if status == "EXPIRED":
        return "EXPIRED. The approval window passed. Call request_task_contract again if still needed."
    if status in ("CARD_ISSUED", "USED"):
        return "The card for this contract was already collected. Do not request another one."
    return f"Contract status: {status}. Do not make the purchase."


@mcp.tool()
async def request_task_contract(task: str) -> str:
    """
    Ask for permission to buy one specific thing, described in plain words,
    for example: "Buy Atomic Habits on Amazon under £15".
    Include the merchant and the maximum price. Use this before making any purchase.
    If it is approved straight away you get a single-use card capped at that price.
    Otherwise a human must approve it first: you will get a contract ID, and should
    call check_contract with it after the user has approved.
    """
    async with httpx.AsyncClient() as client:
        headers = {"Authorization": f"Bearer {ACI_API_KEY}"}
        try:
            response = await client.post(
                f"{ACI_BASE_URL}/v1/contracts", json={"prompt": task},
                headers=headers, timeout=60.0)  # free-tier hosts can be slow to wake
            response.raise_for_status()
            data = response.json()
            if data["status"] == "CONFIRMED":
                return await _claim_card(client, data["contract_id"]) + _track_text(data)
            return _contract_outcome(data)
        except Exception as e:
            return f"ERROR: Could not reach ACI. {str(e)}"


@mcp.tool()
async def check_contract(contract_id: str) -> str:
    """
    Check a contract from request_task_contract that was waiting for human approval.
    If the human has approved it, this returns the single-use card (once only).
    """
    async with httpx.AsyncClient() as client:
        headers = {"Authorization": f"Bearer {ACI_API_KEY}"}
        try:
            response = await client.get(
                f"{ACI_BASE_URL}/v1/contracts/{contract_id}", headers=headers, timeout=60.0)
            response.raise_for_status()
            data = response.json()
            if data["status"] == "CONFIRMED":
                return await _claim_card(client, data["contract_id"])
            return _contract_outcome(data)
        except Exception as e:
            return f"ERROR: {str(e)}"


@mcp.tool()
async def report_progress(contract_id: str, note: str) -> str:
    """
    Add a line to the purchase log, in one short plain sentence. Write it like a log entry,
    for example: "Looking for Atomic Habits on Amazon", "Found it at £11.99", "Bought it",
    "Next: finding the printer toner". Call it at each main step, including what you will do next.
    The log is shown to the person as your own words, marked as unverified.
    """
    async with httpx.AsyncClient() as client:
        headers = {"Authorization": f"Bearer {ACI_API_KEY}"}
        try:
            response = await client.post(
                f"{ACI_BASE_URL}/v1/contracts/{contract_id}/events", json={"note": note[:300]},
                headers=headers, timeout=30.0)
            if response.status_code == 409:
                return "This contract is closed, so the note was not recorded."
            response.raise_for_status()
            return "Progress recorded."
        except Exception as e:
            return f"ERROR: {str(e)}"


if __name__ == "__main__":
    mcp.run()
