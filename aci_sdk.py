"""ACI Python SDK: a thin client for the ACI authorization API (sandbox)."""
import os
import time
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import httpx

__all__ = ["ACI", "ACIError", "Card", "Contract", "Decision"]


class ACIError(Exception):
    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


@dataclass
class Card:
    number: str = field(repr=False)  # hidden from repr so it doesn't end up in logs
    cvc: str = field(repr=False)
    exp_month: int
    exp_year: int
    spending_limit_cents: int
    currency: str
    single_use: bool = True
    sandbox: bool = True

    @property
    def last4(self) -> str:
        return self.number[-4:]

    def __repr__(self) -> str:
        return (f"Card(****{self.last4}, limit={self.spending_limit_cents / 100:.2f} "
                f"{self.currency}, sandbox={self.sandbox})")


@dataclass
class Decision:
    decision: str                      # ALLOW | DECLINE | REVIEW
    reason: str
    evidence_id: str
    card: Optional[Card] = None
    review_status: Optional[str] = None
    replayed: bool = False

    @property
    def allowed(self) -> bool:
        return self.decision == "ALLOW"

    @property
    def needs_review(self) -> bool:
        return self.decision == "REVIEW"


# Contract statuses that can never lead to a card.
_CONTRACT_DEAD_ENDS = {"REJECTED", "DENIED", "EXPIRED", "REVOKED", "NEEDS_CLARIFICATION"}


@dataclass
class Contract:
    """A task contract: one merchant, one maximum amount, one purchase, short expiry."""
    contract_id: str
    status: str                        # PROPOSED | CONFIRMED | CARD_ISSUED | USED | ...
    message: str = ""
    reason: Optional[str] = None
    merchant: Optional[str] = None
    max_amount: Optional[float] = None
    currency: Optional[str] = None
    expires_at: Optional[str] = None
    warnings: List[str] = field(default_factory=list)
    confirm_url: Optional[str] = None  # where a human approves it
    track_url: Optional[str] = None    # read-only live tracking page you can share

    @property
    def needs_human(self) -> bool:
        return self.status == "PROPOSED"

    @property
    def is_confirmed(self) -> bool:
        return self.status == "CONFIRMED"

    @property
    def is_dead_end(self) -> bool:
        return self.status in _CONTRACT_DEAD_ENDS


def _parse(data: dict) -> Decision:
    cred = data.get("payment_credentials")
    card = _card(cred) if cred else None
    return Decision(
        decision=data["decision"], reason=data.get("reason", ""),
        evidence_id=data["evidence_id"], card=card,
        review_status=data.get("review_status"), replayed=bool(data.get("replayed")),
    )


def _card(cred: dict) -> Card:
    return Card(
        number=cred["number"], cvc=cred["cvc"],
        exp_month=cred["exp_month"], exp_year=cred["exp_year"],
        spending_limit_cents=cred["spending_limit_cents"], currency=cred["currency"],
        single_use=cred.get("single_use", True), sandbox=cred.get("sandbox", True),
    )


class ACI:
    def __init__(self, api_key: Optional[str] = None, base_url: Optional[str] = None,
                 timeout: float = 60.0):
        self.api_key = api_key or os.getenv("ACI_API_KEY")
        self.base_url = (base_url or os.getenv("ACI_BASE_URL") or "").rstrip("/")
        if not self.api_key:
            raise ACIError("Provide api_key or set ACI_API_KEY")
        if not self.base_url:
            raise ACIError("Provide base_url or set ACI_BASE_URL")
        # Generous timeout: free-tier hosts can take a while to wake up.
        self._client = httpx.Client(
            base_url=self.base_url, timeout=timeout,
            headers={"Authorization": f"Bearer {self.api_key}"},
        )

    def _request(self, method: str, path: str, **kwargs) -> dict:
        try:
            r = self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ACIError(f"Network error: {exc}") from exc
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", r.text)
            except ValueError:
                detail = r.text
            raise ACIError(f"{r.status_code}: {detail}", status_code=r.status_code)
        return r.json()

    def authorize(self, amount: float, merchant: str, category: str,
                  idempotency_key: Optional[str] = None) -> Decision:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        data = self._request("POST", "/v1/authorize", headers=headers,
                             json={"amount": amount, "merchant": merchant, "category": category})
        return _parse(data)

    def get_decision(self, evidence_id: str) -> Decision:
        return _parse(self._request("GET", f"/v1/decisions/{evidence_id}"))

    def claim(self, evidence_id: str) -> Decision:
        """After a human approves a REVIEW, claim the single-use card."""
        return _parse(self._request("POST", f"/v1/reviews/{evidence_id}/claim"))

    # ------------------------------------------------------------------
    # Task contracts
    # ------------------------------------------------------------------
    def _contract(self, data: dict) -> Contract:
        cid = data["contract_id"]
        return Contract(
            contract_id=cid, status=data["status"], message=data.get("message") or "",
            reason=data.get("reason"), merchant=data.get("merchant"),
            max_amount=data.get("max_amount"), currency=data.get("currency"),
            expires_at=data.get("expires_at"), warnings=data.get("warnings") or [],
            confirm_url=f"{self.base_url}/v1/contracts/{cid}/confirm",
            track_url=data.get("track_url"),
        )

    def propose_contract(self, task: str, ttl_minutes: Optional[int] = None) -> Contract:
        """Describe a purchase in words, e.g. "Buy Atomic Habits on Amazon under £15".

        The server turns it into a strict contract and checks it against this agent's
        mandate. The result is CONFIRMED (auto-approved by the agent's autonomy level),
        PROPOSED (a human must approve it at `contract.confirm_url`), or a dead end.
        """
        payload = {"prompt": task}
        if ttl_minutes is not None:
            payload["ttl_minutes"] = ttl_minutes
        return self._contract(self._request("POST", "/v1/contracts", json=payload))

    def get_contract(self, contract_id: str) -> Contract:
        return self._contract(self._request("GET", f"/v1/contracts/{contract_id}"))

    def report(self, contract_id: str, note: str) -> None:
        """Tell the tracking page what the agent is doing, e.g. "Searching Amazon for the book".
        Shown to viewers as the agent's own words, clearly marked as unverified."""
        self._request("POST", f"/v1/contracts/{contract_id}/events", json={"note": note})

    def wait_for_confirmation(self, contract_id: str, timeout: float = 300.0,
                              poll_interval: float = 3.0) -> Contract:
        """Poll until a human approves or rejects, the contract expires, or `timeout` passes.
        Returns the latest contract; check `.is_confirmed` before claiming."""
        deadline = time.monotonic() + timeout
        contract = self.get_contract(contract_id)
        while contract.needs_human and time.monotonic() < deadline:
            time.sleep(poll_interval)
            contract = self.get_contract(contract_id)
        return contract

    def claim_contract(self, contract_id: str) -> Card:
        """Collect the single-use card for a CONFIRMED contract. Works once only."""
        data = self._request("POST", f"/v1/contracts/{contract_id}/claim")
        return _card(data["payment_credentials"])

    def request_card(self, task: str, wait_for_human: float = 0.0,
                     poll_interval: float = 3.0) -> Tuple[Contract, Optional[Card]]:
        """Propose, optionally wait for a human, and claim the card if it is approved.

        Returns (contract, card). `card` is None when the contract is waiting for a
        human, was refused, or expired; read `contract.status` and `contract.confirm_url`.
        """
        contract = self.propose_contract(task)
        if contract.needs_human and wait_for_human > 0:
            contract = self.wait_for_confirmation(
                contract.contract_id, timeout=wait_for_human, poll_interval=poll_interval)
        if contract.is_confirmed:
            return contract, self.claim_contract(contract.contract_id)
        return contract, None
