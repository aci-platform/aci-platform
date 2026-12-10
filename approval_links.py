"""approval_links.py: signed, expiring links that let a human approve ONE contract.

The link goes to a human (Slack), never to the agent, so the agent still cannot approve
its own contract. Pure functions: no database, no web framework.
"""
import hashlib
import hmac
import re
from typing import Optional

_TOKEN_RE = re.compile(r"^\d{1,12}\.[0-9a-f]{64}$")


def derive_secret(admin_token: str) -> str:
    """Default signing secret, derived from ADMIN_TOKEN so no new setting is required.
    Set APPROVAL_SECRET in the environment to use an independent one."""
    return hmac.new(admin_token.strip().encode("utf-8"), b"aci-approval-link-v1",
                    hashlib.sha256).hexdigest()


def _sign(secret: str, contract_id: str, expires_ts: int) -> str:
    msg = f"approve:{contract_id}:{expires_ts}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def make_token(contract_id: str, expires_ts: int, secret: str) -> str:
    return f"{int(expires_ts)}.{_sign(secret, contract_id, int(expires_ts))}"


def verify_token(token: Optional[str], contract_id: str, secret: str, now: float) -> bool:
    """True only for an untampered token minted for this contract that has not expired."""
    if not token or not secret or not _TOKEN_RE.match(token):
        return False
    expires_str, sig = token.split(".", 1)
    expires_ts = int(expires_str)
    if now >= expires_ts:
        return False
    return hmac.compare_digest(sig, _sign(secret, contract_id, expires_ts))


# ----- read-only tracking links -------------------------------------------------
def make_track_key(contract_id: str, secret: str) -> str:
    """Key for a contract's public tracking page. Read-only: it cannot approve anything."""
    msg = f"track:{contract_id}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:40]


def verify_track_key(key: Optional[str], contract_id: str, secret: str) -> bool:
    if not key or not secret or not re.fullmatch(r"[0-9a-f]{40}", key):
        return False
    return hmac.compare_digest(key, make_track_key(contract_id, secret))
