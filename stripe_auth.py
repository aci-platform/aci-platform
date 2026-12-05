"""stripe_auth.py: pure, deterministic helpers for Stripe real-time authorization.

No database, no network, no FastAPI imports, so it is easy to test.
main.py loads the contract, calls decide(), and does the atomic "mark used" step.
Everything fails closed: anything missing or odd means decline.
"""
import hashlib
import hmac
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

# Stripe requires a Stripe-Version header on the webhook response.
# Pin this to the API version your Stripe account/webhook uses.
STRIPE_API_VERSION = "2025-03-31.basil"
TOLERANCE_SECONDS = 300

ACTIVE_STATUS = "CARD_ISSUED"  # the human confirmed and the agent claimed the card


@dataclass(frozen=True)
class Decision:
    approved: bool
    reason: str


def verify_signature(payload: bytes, header: Optional[str], secret: Optional[str],
                     now: Optional[float] = None, tolerance: int = TOLERANCE_SECONDS) -> bool:
    """Check the Stripe-Signature header against the raw request body."""
    if not secret or not header:
        return False
    try:
        pairs = [part.split("=", 1) for part in header.split(",")]
        ts = next(v for k, v in pairs if k.strip() == "t")
        sigs = [v for k, v in pairs if k.strip() == "v1"]
        timestamp = int(ts)
    except Exception:
        return False
    if not sigs:
        return False
    current = time.time() if now is None else now
    if abs(current - timestamp) > tolerance:
        return False
    expected = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + payload,
                        hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, s) for s in sigs)


def decide(auth: dict, contract: Optional[dict], now: Optional[datetime] = None) -> Decision:
    """Decide on one issuing_authorization.request object.

    `auth` is event["data"]["object"]. `contract` is a plain dict (or None if no
    contract is linked to this card) with:
      status, merchant_names (list of strings), amount_cents (int),
      currency ("GBP"), expires_at (timezone-aware datetime), used (bool)
    """
    now = now or datetime.now(timezone.utc)
    if not isinstance(auth, dict) or contract is None:
        return Decision(False, "NO_CONTRACT")

    pending = auth.get("pending_request")
    if not isinstance(pending, dict):
        return Decision(False, "MALFORMED_REQUEST")
    amount = pending.get("amount")
    currency = pending.get("currency")
    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        return Decision(False, "INVALID_AMOUNT")

    if contract.get("status") != ACTIVE_STATUS:
        return Decision(False, "CONTRACT_NOT_ACTIVE")
    if contract.get("used"):
        return Decision(False, "CONTRACT_ALREADY_USED")
    expires_at = contract.get("expires_at")
    if expires_at is None or now >= expires_at:
        return Decision(False, "CONTRACT_EXPIRED")

    if str(currency or "").upper() != str(contract.get("currency", "")).upper():
        return Decision(False, "CURRENCY_MISMATCH")

    merchant = ((auth.get("merchant_data") or {}).get("name") or "").strip().lower()
    names = [n.strip().lower() for n in contract.get("merchant_names", []) if n and n.strip()]
    if not merchant or not any(n in merchant for n in names):
        return Decision(False, "MERCHANT_MISMATCH")

    if amount > int(contract["amount_cents"]):
        return Decision(False, "EXCEEDS_CONTRACT_AMOUNT")

    return Decision(True, "WITHIN_CONTRACT")
