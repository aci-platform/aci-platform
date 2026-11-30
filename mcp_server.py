import os
import httpx
from mcp.server import MCPServer

# Initialize FastMCP server
mcp = MCPServer("ACI Spend Guardrails")

# Your live Render URL
ACI_BASE_URL = "https://aci-platform-9c2b.onrender.com"
# The API key for the sandbox agent you created on the dashboard
ACI_API_KEY = os.getenv("ACI_API_KEY", "aci_test_K_QUrAwqgf6-9JRcas3reuWWz3gSSl-q")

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
                return f"APPROVED. Use this card: {card['number']} | CVC: {card['cvc']} | Exp: {card['exp_month']}/{card['exp_year']} | Limit: ${card['spending_limit_cents']/100}"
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
                # In a full build, you'd claim the card here via /v1/reviews/{id}/claim
                return "HUMAN APPROVED. You can now proceed with the purchase."
            elif data["review_status"] == "REJECTED":
                return "HUMAN REJECTED. Do not make the purchase."
            else:
                return "STILL PENDING. The human has not approved it yet."
                
        except Exception as e:
            return f"ERROR: {str(e)}"

if __name__ == "__main__":
    mcp.run()
