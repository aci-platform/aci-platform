"""Task contracts: turn a request like "Buy toner on Amazon under £15" into a small,
enforceable spending contract.

This module is pure logic (no database, no web framework), so it is easy to test.

Design rules:
  * Deterministic. Code decides, nothing here calls an LLM. (An LLM compiler can later
    sit in front of `propose_contract`, but its output must still pass these checks.)
  * Fail closed. Anything unclear becomes NEEDS_CLARIFICATION or REJECTED, never a guess.
  * One contract = one merchant, one maximum amount, one purchase, short expiry.
"""
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Dict, List, Optional

DEFAULT_TTL_MINUTES = 10
MAX_TTL_MINUTES = 60
MAX_AMOUNT_CENTS = 10_000_000  # £100,000 hard ceiling for a single task

# ---------------------------------------------------------------------------
# Statuses and the allowed state changes
# ---------------------------------------------------------------------------
PROPOSED = "PROPOSED"
NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"
REJECTED = "REJECTED"
DENIED = "DENIED"
CONFIRMED = "CONFIRMED"
CARD_ISSUED = "CARD_ISSUED"
USED = "USED"
EXPIRED = "EXPIRED"
REVOKED = "REVOKED"

CONTRACT_STATUSES = {
    PROPOSED, NEEDS_CLARIFICATION, REJECTED, DENIED, CONFIRMED,
    CARD_ISSUED, USED, EXPIRED, REVOKED,
}

_TRANSITIONS = {
    PROPOSED: {CONFIRMED, DENIED, EXPIRED, REVOKED},
    CONFIRMED: {CARD_ISSUED, EXPIRED, REVOKED},
    CARD_ISSUED: {USED, EXPIRED, REVOKED},
}
OPEN_STATUSES = {PROPOSED, CONFIRMED, CARD_ISSUED}  # can still expire


def can_transition(current: str, new: str) -> bool:
    return new in _TRANSITIONS.get(current, set())


def new_contract_id() -> str:
    return f"con_{uuid.uuid4().hex[:12]}"


def as_utc(dt: datetime) -> datetime:
    """Databases may hand back naive datetimes; treat those as UTC."""
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def is_expired(expires_at: datetime, now: Optional[datetime] = None) -> bool:
    return as_utc(expires_at) <= as_utc(now or datetime.now(timezone.utc))


# ---------------------------------------------------------------------------
# Merchants. "network_names" are what card networks tend to show; they are used
# later, when matching real card authorizations to a contract.
# ---------------------------------------------------------------------------
DEFAULT_MERCHANT_ALIASES: Dict[str, dict] = {
    "amazon.co.uk": {
        "display": "Amazon UK",
        "aliases": ["amazon.co.uk", "amazon uk", "amazon"],
        "network_names": ["AMAZON", "AMZN"],
    },
    "aws.amazon.com": {
        "display": "Amazon Web Services",
        "aliases": ["amazon web services", "aws"],
        "network_names": ["AWS", "AMAZON WEB SERVICES"],
    },
    "viking-direct.co.uk": {
        "display": "Viking",
        "aliases": ["viking-direct.co.uk", "viking direct", "viking"],
        "network_names": ["VIKING"],
    },
    "staples.co.uk": {
        "display": "Staples",
        "aliases": ["staples.co.uk", "staples"],
        "network_names": ["STAPLES"],
    },
    "github.com": {
        "display": "GitHub",
        "aliases": ["github.com", "github"],
        "network_names": ["GITHUB"],
    },
    "openai.com": {
        "display": "OpenAI",
        "aliases": ["openai.com", "openai"],
        "network_names": ["OPENAI"],
    },
    "ads.google.com": {
        "display": "Google Ads",
        "aliases": ["google ads", "google adwords"],
        "network_names": ["GOOGLE ADS", "GOOGLE*ADS"],
    },
    "aliexpress.com": {
        "display": "AliExpress",
        "aliases": ["aliexpress", "ali express"],
        "network_names": ["ALIEXPRESS"],
    },
}


def find_merchants(text: str, aliases: Optional[Dict[str, dict]] = None) -> List[str]:
    """Return the canonical merchants named in `text`, in order of first match.

    Longest alias first, and matched text is blanked out, so "Amazon Web Services"
    never also counts as "Amazon". "amazon.com" (the US store) matches nothing.
    """
    aliases = aliases or DEFAULT_MERCHANT_ALIASES
    remaining = text.lower()
    candidates = [(a.lower(), canonical) for canonical, info in aliases.items() for a in info["aliases"]]
    candidates.sort(key=lambda c: len(c[0]), reverse=True)
    found: List[str] = []
    for alias, canonical in candidates:
        pattern = re.compile(r"(?<![\w.-])" + re.escape(alias) + r"(?![\w-]|\.[a-z0-9])")
        match = pattern.search(remaining)
        while match:
            if canonical not in found:
                found.append(canonical)
            remaining = remaining[:match.start()] + " " * (match.end() - match.start()) + remaining[match.end():]
            match = pattern.search(remaining)
    return found


# ---------------------------------------------------------------------------
# Amounts
# ---------------------------------------------------------------------------
_NUM = r"\d[\d,]*(?:\.\d{1,2})?"
_CUR_WORD = r"(?:gbp|usd|eur|pounds?|dollars?|euros?|quid)"
_NOT_A_MONEY_UNIT = r"(?!\s?(?:minutes?|mins?|hours?|days?|weeks?|items?|pcs|pieces|books?|units?|%|x\b))"
_AMOUNT_PATTERNS = [
    re.compile(rf"(?P<cur>[£$€])\s?(?P<amt>{_NUM})"),
    re.compile(rf"\b(?P<cur>gbp|usd|eur)\s?(?P<amt>{_NUM})", re.I),
    re.compile(rf"(?P<amt>{_NUM})\s?(?P<cur>{_CUR_WORD})\b", re.I),
    re.compile(
        rf"\b(?:under|below|max(?:imum)?|up to|at most|no more than|less than|within)\s+(?P<amt>{_NUM}){_NOT_A_MONEY_UNIT}",
        re.I,
    ),
]
_CURRENCY_CODES = {
    "£": "GBP", "gbp": "GBP", "pound": "GBP", "pounds": "GBP", "quid": "GBP",
    "$": "USD", "usd": "USD", "dollar": "USD", "dollars": "USD",
    "€": "EUR", "eur": "EUR", "euro": "EUR", "euros": "EUR",
}
_SYMBOL = {"GBP": "£", "USD": "$", "EUR": "€"}
_PER_ITEM = re.compile(r"\b(each|apiece|per (?:item|unit|book|piece))\b", re.I)
_APPROXIMATE = [
    re.compile(r"(?:\b(?:around|about|approx\w*|roughly|circa)\b|~)\s*(?:[£$€]|\bgbp\b|\busd\b|\beur\b)?\s?\d", re.I),
    re.compile(r"\d\s?(?:[a-z]+\s)?(?:or so|ish)\b", re.I),
]


@dataclass
class AmountResult:
    cents: Optional[int] = None
    currency: Optional[str] = None
    problem: Optional[str] = None  # MISSING | AMBIGUOUS | CURRENCY_CONFLICT


def parse_amount(text: str) -> AmountResult:
    found = []  # (cents, currency or None)
    for pattern in _AMOUNT_PATTERNS:
        for m in pattern.finditer(text):
            try:
                value = Decimal(m.group("amt").replace(",", ""))
            except InvalidOperation:
                continue
            cur = m.groupdict().get("cur")
            code = _CURRENCY_CODES.get(cur.lower()) if cur else None
            found.append((int((value * 100).to_integral_value()), code))
    if not found:
        return AmountResult(problem="MISSING")
    if len({c for c, _ in found}) > 1:
        return AmountResult(problem="AMBIGUOUS")
    currencies = {code for _, code in found if code}
    if len(currencies) > 1:
        return AmountResult(problem="CURRENCY_CONFLICT")
    return AmountResult(cents=found[0][0], currency=next(iter(currencies), None))


# ---------------------------------------------------------------------------
# Proposal
# ---------------------------------------------------------------------------
@dataclass
class Proposal:
    status: str
    reason: Optional[str]
    message: str
    expires_at: datetime
    merchant: Optional[str] = None
    merchant_display: Optional[str] = None
    network_names: List[str] = field(default_factory=list)
    amount_cents: Optional[int] = None
    currency: Optional[str] = None
    warnings: List[str] = field(default_factory=list)


_CLARIFY = {
    "AMOUNT_MISSING": "What is the most this task may spend?",
    "AMOUNT_AMBIGUOUS": "More than one amount was mentioned. What is the single maximum for this task?",
    "AMOUNT_APPROXIMATE": "Give a firm maximum instead of an approximate amount.",
    "AMOUNT_PER_ITEM": "Is that amount per item or the total? Give the total maximum for the task.",
    "CURRENCY_CONFLICT": "More than one currency was mentioned. Which one should the task use?",
    "MERCHANT_UNKNOWN": "Which merchant should this task use? None was recognised in the request.",
    "MERCHANT_AMBIGUOUS": "A task can use only one merchant. Which one?",
}
_REJECT = {
    "AGENT_FROZEN": "This agent is frozen, so it cannot start new tasks.",
    "INVALID_AMOUNT": "The amount is not valid for a task.",
    "CURRENCY_NOT_SUPPORTED": "Only GBP is supported right now.",
    "MERCHANT_NOT_ALLOWED": "This merchant is not on the agent's allowed list.",
    "EXCEEDS_TRANSACTION_LIMIT": "This is above the agent's per-purchase limit.",
    "EXCEEDS_MONTHLY_BUDGET": "This would exceed the agent's remaining monthly budget.",
}


def _cents(amount: float) -> int:
    return int(round((amount or 0.0) * 100))


def propose_contract(
    prompt: str,
    *,
    allowed_merchants: List[str],
    max_transaction: float,
    remaining_budget: float,
    is_frozen: bool = False,
    ttl_minutes: Optional[int] = None,
    now: Optional[datetime] = None,
    aliases: Optional[Dict[str, dict]] = None,
) -> Proposal:
    now = now or datetime.now(timezone.utc)
    ttl = DEFAULT_TTL_MINUTES if ttl_minutes is None else max(1, min(int(ttl_minutes), MAX_TTL_MINUTES))
    expires = now + timedelta(minutes=ttl)
    aliases = aliases or DEFAULT_MERCHANT_ALIASES
    warnings: List[str] = []

    def clarify(reason: str, **kw) -> Proposal:
        return Proposal(NEEDS_CLARIFICATION, reason, _CLARIFY[reason], expires, warnings=warnings, **kw)

    def reject(reason: str, **kw) -> Proposal:
        return Proposal(REJECTED, reason, _REJECT[reason], expires, warnings=warnings, **kw)

    if is_frozen:
        return reject("AGENT_FROZEN")

    if _PER_ITEM.search(prompt):
        return clarify("AMOUNT_PER_ITEM")
    if any(p.search(prompt) for p in _APPROXIMATE):
        return clarify("AMOUNT_APPROXIMATE")

    amount = parse_amount(prompt)
    if amount.problem == "MISSING":
        return clarify("AMOUNT_MISSING")
    if amount.problem == "AMBIGUOUS":
        return clarify("AMOUNT_AMBIGUOUS")
    if amount.problem == "CURRENCY_CONFLICT":
        return clarify("CURRENCY_CONFLICT")

    cents = amount.cents
    if cents is None or cents <= 0 or cents > MAX_AMOUNT_CENTS:
        return reject("INVALID_AMOUNT")

    currency = amount.currency
    if currency is None:
        currency = "GBP"
        warnings.append("CURRENCY_ASSUMED_GBP")
    if currency != "GBP":
        return reject("CURRENCY_NOT_SUPPORTED", currency=currency)

    merchants = find_merchants(prompt, aliases)
    if not merchants:
        return clarify("MERCHANT_UNKNOWN", amount_cents=cents, currency=currency)
    if len(merchants) > 1:
        return clarify("MERCHANT_AMBIGUOUS", amount_cents=cents, currency=currency)
    merchant = merchants[0]
    info = aliases[merchant]
    common = dict(
        merchant=merchant, merchant_display=info["display"],
        network_names=list(info["network_names"]), amount_cents=cents, currency=currency,
    )

    allowed = {m.strip().lower() for m in (allowed_merchants or [])}
    if merchant.lower() not in allowed:
        return reject("MERCHANT_NOT_ALLOWED", **common)
    if cents > _cents(max_transaction):
        return reject("EXCEEDS_TRANSACTION_LIMIT", **common)
    if cents > _cents(remaining_budget):
        return reject("EXCEEDS_MONTHLY_BUDGET", **common)

    message = (f"Spend up to {_SYMBOL[currency]}{cents / 100:.2f} at {info['display']}. "
               f"One purchase, valid for {ttl} minutes.")
    return Proposal(PROPOSED, None, message, expires, warnings=warnings, **common)
