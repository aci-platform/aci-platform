import os
import httpx
import re
import uuid
import time
import secrets
import hashlib
import json
import logging
import threading
from abc import ABC, abstractmethod
from collections import defaultdict, deque
from datetime import datetime, timezone, date, timedelta
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Header, Depends, Query, Response, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import (
    create_engine, Column, String, Float, Integer, Boolean, JSON, DateTime,
    inspect, text, update, or_, func,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import declarative_base, sessionmaker, Session

from contracts import (CARD_ISSUED, CONFIRMED, DENIED, EXPIRED, OPEN_STATUSES, PROPOSED,
                       USED, as_utc, is_expired, new_contract_id, propose_contract)
from approval_links import derive_secret, make_token, make_track_key, verify_token, verify_track_key
from confirm_page import render_confirm_page
from track_page import render_track_page
from stripe_auth import STRIPE_API_VERSION, Decision, decide, verify_signature

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("aci")

# ---------------------------------------------------------------------------
# Configuration (fails closed)
# ---------------------------------------------------------------------------
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN")
if not ADMIN_TOKEN:
    raise RuntimeError("ADMIN_TOKEN must be set. Refusing to start with open admin routes.")

# Approval links: signed, expiring links sent to the human (Slack), never to the agent.
APPROVAL_SECRET = os.getenv("APPROVAL_SECRET") or derive_secret(ADMIN_TOKEN)
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://aci-platform-9c2b.onrender.com").rstrip("/")

ISSUER_NAME = os.getenv("ISSUER", "mock")
CARD_CURRENCY = "GBP"
IP_SALT = os.getenv("IP_SALT", "aci-default-salt")

# Rate limits and caps (read at request time, so tests can change them)
REQUESTS_PER_MINUTE = int(os.getenv("REQUESTS_PER_MINUTE", "60"))        # per agent key
ADMIN_FAILS_PER_MINUTE = int(os.getenv("ADMIN_FAILS_PER_MINUTE", "10"))  # failed admin attempts per IP
SIGNUP_PER_IP_PER_HOUR = int(os.getenv("SIGNUP_PER_IP_PER_HOUR", "3"))   # successful signups per IP
SIGNUP_DAILY_CAP = int(os.getenv("SIGNUP_DAILY_CAP", "50"))

# Fixed, safe mandate for every self-serve sandbox agent
SANDBOX_MANDATE = {
    "max_transaction": 100.0,
    "monthly_limit": 500.0,
    "allowed_merchants": ["amazon.co.uk", "viking-direct.co.uk"],
    "allowed_categories": ["toner", "office_supplies", "software"],
    "require_approval_over": 50.0,
}

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# ---------------------------------------------------------------------------
# Database: Postgres when DATABASE_URL is set (Render), SQLite otherwise (local, tests)
# ---------------------------------------------------------------------------
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg2://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg2://", 1)

if DATABASE_URL:
    SQLALCHEMY_DATABASE_URL = DATABASE_URL
    engine = create_engine(SQLALCHEMY_DATABASE_URL, pool_pre_ping=True)
    logger.info("Database: Postgres")
else:
    SQLALCHEMY_DATABASE_URL = "sqlite:///./aci.db"
    engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False})
    logger.info("Database: SQLite (local file)")

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def hash_ip(ip: str) -> str:
    return hashlib.sha256((IP_SALT + ip).encode()).hexdigest()[:32]


def utcnow():
    return datetime.now(timezone.utc)

def send_slack_alert(agent_name: str, amount: float, merchant: str, category: str, decision: str, reason: str):
    slack_url = os.getenv("SLACK_WEBHOOK_URL")
    if not slack_url:
        return
    
    emoji = "✅" if decision == "ALLOW" else "⚠️" if decision == "REVIEW" else "🛑"
    title = "Agent Spent Money" if decision == "ALLOW" else "Human Review Needed" if decision == "REVIEW" else "Agent Blocked"
    
    text = f"{emoji} *{title}*\n*Agent:* {agent_name}\n*Amount:* £{amount:.2f}\n*Merchant:* {merchant}\n*Category:* {category}"
    if decision != "ALLOW":
        text += f"\n*Reason:* {reason.replace('_', ' ')}"
        
    try:
        import threading
        threading.Thread(target=httpx.post, args=(slack_url,), kwargs={"json": {"text": text}}).start()
    except Exception as e:
        logger.error(f"Slack alert failed: {e}")


def _slack_escape(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def send_slack_contract_alert(agent_name: str, summary: dict, status: str, link: Optional[str]):
    """Tell the human about a contract. The link carries approval power, so it is only ever
    sent here (the human's Slack channel), never returned to the agent."""
    slack_url = os.getenv("SLACK_WEBHOOK_URL")
    if not slack_url:
        return
    if status == "PROPOSED":
        text = (f"🔔 *Approval needed*\n*Agent:* {_slack_escape(agent_name)}\n"
                f"*Spend up to:* £{summary['amount']:.2f} at {_slack_escape(summary['merchant'])}\n"
                f"*Request:* {_slack_escape(summary['prompt'][:200])}\n"
                f"*Expires:* {summary['expires']}\n<{link}|Review and approve or reject>")
    else:
        text = (f"✅ *Contract auto-approved by policy*\n*Agent:* {_slack_escape(agent_name)}\n"
                f"*Spend up to:* £{summary['amount']:.2f} at {_slack_escape(summary['merchant'])}")
    try:
        threading.Thread(target=httpx.post, args=(slack_url,), kwargs={"json": {"text": text}},
                         daemon=True).start()
    except Exception as e:
        logger.error(f"Slack contract alert failed: {e}")


def parse_view_since(value: Optional[str]) -> Optional[datetime]:
    """Parse LEDGER_VIEW_SINCE into a naive UTC datetime, or None if unset or invalid."""
    if not value or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        logger.warning("Ignoring invalid LEDGER_VIEW_SINCE: %r", value)
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def current_period() -> str:
    return utcnow().strftime("%Y-%m")


def norm(value: str) -> str:
    return value.strip().lower()


class Agent(Base):
    __tablename__ = "agents"
    id = Column(String, primary_key=True, index=True)
    name = Column(String)
    api_key_hash = Column(String, unique=True, index=True)
    max_transaction = Column(Float)
    monthly_limit = Column(Float)
    spend_this_month = Column(Float, default=0.0)
    period = Column(String, nullable=True)
    allowed_merchants = Column(JSON)
    allowed_categories = Column(JSON)
    require_approval_over = Column(Float)
    is_frozen = Column(Boolean, default=False)
    deleted_at = Column(DateTime, nullable=True)


class Ledger(Base):
    __tablename__ = "ledger"
    id = Column(String, primary_key=True, index=True)
    agent_id = Column(String)
    amount = Column(Float)
    merchant = Column(String)
    category = Column(String)
    decision = Column(String)
    reason = Column(String)
    issuer_card_id = Column(String, nullable=True)
    review_status = Column(String, nullable=True)
    idempotency_key = Column(String, nullable=True)
    created_at = Column(DateTime, default=utcnow)


class Signup(Base):
    __tablename__ = "signups"
    id = Column(String, primary_key=True, index=True)
    email = Column(String, unique=True, index=True)
    agent_id = Column(String, index=True)
    ip_hash = Column(String)          # hashed, never the raw IP
    consent_at = Column(DateTime)
    created_at = Column(DateTime, default=utcnow, index=True)


class Contract(Base):
    """A task contract: one merchant, one maximum amount, one purchase, short expiry."""
    __tablename__ = "contracts"
    id = Column(String, primary_key=True, index=True)
    agent_id = Column(String, index=True)
    prompt_text = Column(String)                    # first 500 characters, for the audit trail
    prompt_hash = Column(String)
    merchant = Column(String, nullable=True)
    merchant_patterns = Column(JSON, nullable=True)  # names card networks show, used later
    amount_cents = Column(Integer, nullable=True)
    currency = Column(String, nullable=True)
    status = Column(String, index=True)
    reason = Column(String, nullable=True)
    summary = Column(String, nullable=True)
    warnings = Column(JSON, nullable=True)
    issuer_card_id = Column(String, nullable=True)
    expires_at = Column(DateTime)
    created_at = Column(DateTime, default=utcnow, index=True)
    confirmed_at = Column(DateTime, nullable=True)
    used_at = Column(DateTime, nullable=True)
    decided_by = Column(String, nullable=True)       # self-declared name or email of the approver
    decided_at = Column(DateTime, nullable=True)
    decision_method = Column(String, nullable=True)  # admin_token | signed_link | policy
    decision_note = Column(String, nullable=True)


class ContractEvent(Base):
    """One line on a contract's tracking timeline.
    kind 'scan' = recorded by ACI itself; kind 'note' = the agent's own, unverified words."""
    __tablename__ = "contract_events"
    id = Column(String, primary_key=True)
    contract_id = Column(String, index=True)
    at = Column(DateTime, default=utcnow, index=True)
    kind = Column(String)    # scan | note
    actor = Column(String)   # aci | person | stripe | agent
    event = Column(String)   # machine-readable code
    text = Column(String)


Base.metadata.create_all(bind=engine)


def ensure_schema():
    """Stop-gap migration for the prototype. Works on SQLite and Postgres.
    Replace with Alembic when the schema starts changing often."""
    dt = "TIMESTAMP" if engine.dialect.name == "postgresql" else "DATETIME"
    wanted = {
        "agents": {"period": "VARCHAR", "deleted_at": dt},
        "contracts": {
            "decided_by": "VARCHAR",
            "decided_at": dt,
            "decision_method": "VARCHAR",
            "decision_note": "VARCHAR",
        },
        "ledger": {
            "issuer_card_id": "VARCHAR",
            "review_status": "VARCHAR",
            "idempotency_key": "VARCHAR",
            "created_at": dt,
        },
    }
    insp = inspect(engine)
    for table, cols in wanted.items():
        existing = {c["name"] for c in insp.get_columns(table)}
        for name, ddl_type in cols.items():
            if name not in existing:
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl_type}"))
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_ledger_agent_idem "
            "ON ledger (agent_id, idempotency_key)"
        ))


ensure_schema()

# ---------------------------------------------------------------------------
# Rate limiting (in memory: fine for a single server process)
# ---------------------------------------------------------------------------
_rl_lock = threading.Lock()
_rl_hits = defaultdict(deque)


def _prune(q: deque, now: float, window_seconds: int) -> None:
    while q and now - q[0] > window_seconds:
        q.popleft()


def rate_limit(key: str, limit: int, window_seconds: int) -> bool:
    """Records a hit. Returns False when the key is over its limit for the window."""
    now = time.monotonic()
    with _rl_lock:
        q = _rl_hits[key]
        _prune(q, now, window_seconds)
        if len(q) >= limit:
            return False
        q.append(now)
        return True


def rate_limit_exceeded(key: str, limit: int, window_seconds: int) -> bool:
    """Checks the limit WITHOUT recording a hit."""
    now = time.monotonic()
    with _rl_lock:
        q = _rl_hits[key]
        _prune(q, now, window_seconds)
        return len(q) >= limit


def rate_limit_record(key: str) -> None:
    with _rl_lock:
        _rl_hits[key].append(time.monotonic())


def enforce_rate_limit(key: str, limit: int, window_seconds: int, message: str = "Rate limit exceeded"):
    if not rate_limit(key, limit, window_seconds):
        raise HTTPException(
            status_code=429, detail=message,
            headers={"Retry-After": str(window_seconds)},
        )


def client_ip(request: Request) -> str:
    # Render sits behind Cloudflare. These headers can be spoofed, so the per-IP limit is
    # a speed bump; the daily signup cap is the real backstop.
    ip = request.headers.get("cf-connecting-ip")
    if not ip:
        fwd = request.headers.get("x-forwarded-for")
        ip = fwd.split(",")[0].strip() if fwd else None
    if not ip and request.client:
        ip = request.client.host
    return ip or "unknown"


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class AgentCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    max_transaction: float = Field(gt=0)
    monthly_limit: float = Field(gt=0)
    allowed_merchants: List[str]
    allowed_categories: List[str]
    require_approval_over: float = Field(ge=0)


class AuthRequest(BaseModel):
    amount: float = Field(ge=0.01, le=1_000_000)
    merchant: str = Field(min_length=1, max_length=100)
    category: str = Field(min_length=1, max_length=100)


class DecisionBody(BaseModel):
    approver: Optional[str] = Field(default=None, max_length=200)


def clean_approver(body: Optional["DecisionBody"]) -> str:
    """Self-declared name or email, stripped of control characters and capped in length."""
    name = re.sub(r"[\x00-\x1f\x7f]", "", (body.approver if body else "") or "").strip()[:120]
    return name or "unnamed"


class ContractRequest(BaseModel):
    prompt: str = Field(min_length=3, max_length=1000)
    ttl_minutes: Optional[int] = Field(default=None, ge=1, le=60)


class SignupRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    consent: bool


# ---------------------------------------------------------------------------
# App + dependencies
# ---------------------------------------------------------------------------
app = FastAPI()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def require_admin(request: Request, x_admin_token: str = Header(None)):
    # .strip() removes accidental spaces, .encode() handles weird characters
    provided = (x_admin_token or "").strip().encode("utf-8")
    expected = ADMIN_TOKEN.strip().encode("utf-8")
    
    if not secrets.compare_digest(provided, expected):
        # Only failures count, so brute-forcing the token gets throttled.
        enforce_rate_limit(f"adminfail:{client_ip(request)}", ADMIN_FAILS_PER_MINUTE, 60,
                           "Too many failed attempts")
        raise HTTPException(status_code=401, detail="Admin token required")


def require_approver(contract_id: str, request: Request,
                     x_admin_token: str = Header(None),
                     x_approval_token: str = Header(None)):
    """Approve/reject routes accept EITHER a valid signed link for this contract OR the admin token."""
    if x_approval_token and verify_token(x_approval_token, contract_id, APPROVAL_SECRET, time.time()):
        return "signed_link"
    if x_approval_token and not x_admin_token:
        enforce_rate_limit(f"adminfail:{client_ip(request)}", ADMIN_FAILS_PER_MINUTE, 60,
                           "Too many failed attempts")
        raise HTTPException(status_code=401, detail="Approval link invalid or expired")
    require_admin(request, x_admin_token)
    return "admin_token"


def agent_public(a: Agent) -> dict:
    hidden = {"api_key_hash"}
    return {c.name: getattr(a, c.name) for c in Agent.__table__.columns if c.name not in hidden}


def roll_period(db: Session, agent: Agent) -> None:
    """Reset monthly spend atomically when the calendar month changes."""
    period = current_period()
    if agent.period != period:
        db.execute(
            update(Agent)
            .where(Agent.id == agent.id, or_(Agent.period.is_(None), Agent.period != period))
            .values(spend_this_month=0.0, period=period)
        )
        db.commit()
        db.refresh(agent)


def get_agent(authorization: str = Header(None), db: Session = Depends(get_db)) -> Agent:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    token = authorization.split(" ", 1)[1]
    agent = (
        db.query(Agent)
        .filter(Agent.api_key_hash == hash_key(token), Agent.deleted_at.is_(None))
        .first()
    )
    if not agent:
        raise HTTPException(status_code=401, detail="Invalid API Key")
    enforce_rate_limit(f"agent:{agent.id}", REQUESTS_PER_MINUTE, 60, "Rate limit exceeded for this key")
    roll_period(db, agent)
    return agent


def get_active_agent(db: Session, agent_id: str) -> Agent:
    agent = db.query(Agent).filter(Agent.id == agent_id, Agent.deleted_at.is_(None)).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    return agent


def new_agent_record(*, name, max_transaction, monthly_limit, merchants, categories, approval_over):
    """Builds an Agent plus its raw API key (the raw key is only ever returned once)."""
    agent_id = f"agent_{uuid.uuid4().hex[:8]}"
    raw_api_key = f"aci_test_{secrets.token_urlsafe(24)}"
    agent = Agent(
        id=agent_id, name=name.strip(), api_key_hash=hash_key(raw_api_key),
        max_transaction=max_transaction, monthly_limit=monthly_limit,
        spend_this_month=0.0, period=current_period(),
        allowed_merchants=[norm(m) for m in merchants],
        allowed_categories=[norm(c) for c in categories],
        require_approval_over=approval_over,
    )
    return agent, raw_api_key


# ---------------------------------------------------------------------------
# Issuer adapter
# ---------------------------------------------------------------------------


class Issuer(ABC):
    @abstractmethod
    def create_single_use_card(self, amount_cents: int, currency: str, merchant: str) -> dict: ...


def luhn_check_digit(partial: str) -> str:
    total = 0
    for i, d in enumerate(reversed(partial)):
        n = int(d)
        if i % 2 == 0:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return str((10 - total % 10) % 10)


class MockIssuer(Issuer):
    BIN = "999999"  # Fake BIN, cannot be mistaken for a live card

    def create_single_use_card(self, amount_cents, currency, merchant):
        body = self.BIN + "".join(str(secrets.randbelow(10)) for _ in range(9))
        number = body + luhn_check_digit(body)
        today = date.today()
        return {
            "id": f"sbx_card_{uuid.uuid4().hex[:12]}",
            "number": number,
            "cvc": f"{secrets.randbelow(1000):03d}",
            "exp_month": today.month,
            "exp_year": today.year + 1,
            "spending_limit_cents": amount_cents,
            "currency": currency,
            "single_use": True,
            "status": "active",
            "issuer": "mock",
            "sandbox": True,
        }


def build_issuer() -> Issuer:
    if ISSUER_NAME == "mock":
        return MockIssuer()
    if ISSUER_NAME == "stripe":
        # Imported lazily so the mock setup does not need the stripe package.
        # A bad or missing config stops the app at startup instead of silently using the mock.
        from stripe_issuer import StripeIssuer
        return StripeIssuer.from_env(os.environ)
    raise RuntimeError(f"Unsupported ISSUER '{ISSUER_NAME}'. Use 'mock' or 'stripe'.")


issuer = build_issuer()


def to_cents(amount: float) -> int:
    return int(round(amount * 100))


# ---------------------------------------------------------------------------
# Policy engine + budget reservation
# ---------------------------------------------------------------------------


def evaluate_policy(agent: Agent, request: AuthRequest):
    """Pure first-pass evaluation. The final budget check is the atomic reserve_budget()."""
    merchants = {norm(m) for m in agent.allowed_merchants}
    categories = {norm(c) for c in agent.allowed_categories}
    if agent.is_frozen:
        return "DECLINE", "AGENT_FROZEN"
    if request.amount > agent.max_transaction:
        return "DECLINE", "EXCEEDS_TRANSACTION_LIMIT"
    if norm(request.merchant) not in merchants:
        return "DECLINE", "MERCHANT_NOT_ALLOWED"
    if norm(request.category) not in categories:
        return "DECLINE", "CATEGORY_NOT_ALLOWED"
    if (agent.spend_this_month + request.amount) > agent.monthly_limit:
        return "DECLINE", "EXCEEDS_MONTHLY_BUDGET"
    if request.amount > agent.require_approval_over:
        return "REVIEW", "REQUIRES_HUMAN_APPROVAL"
    return "ALLOW", "WITHIN_POLICY"

    


def reserve_budget(db: Session, agent_id: str, amount: float) -> bool:
    """Atomic check-and-increment. Two concurrent requests cannot both pass."""
    res = db.execute(
        update(Agent)
        .where(
            Agent.id == agent_id,
            Agent.is_frozen.is_(False),
            Agent.deleted_at.is_(None),
            Agent.spend_this_month + amount <= Agent.monthly_limit,
        )
        .values(spend_this_month=Agent.spend_this_month + amount)
    )
    return res.rowcount == 1


# ---------------------------------------------------------------------------
# Ledger + idempotency helpers
# ---------------------------------------------------------------------------


def find_by_key(db: Session, agent_id: str, key: str) -> Optional[Ledger]:
    return db.query(Ledger).filter(Ledger.agent_id == agent_id, Ledger.idempotency_key == key).first()


def record_decision(db: Session, decision_id: str, agent_id: str, request: AuthRequest,
                    decision: str, reason: str, *, card_id: str = None,
                    review_status: str = None, key: str = None):
    """Adds a ledger row and commits (together with any pending budget reservation).
    Returns (row, created). If a concurrent request already used the idempotency key,
    rolls back and returns that existing row with created=False."""
    row = Ledger(
        id=decision_id, agent_id=agent_id, amount=request.amount,
        merchant=request.merchant, category=request.category,
        decision=decision, reason=reason, issuer_card_id=card_id,
        review_status=review_status, idempotency_key=key,
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = find_by_key(db, agent_id, key) if key else None
        if existing:
            return existing, False
        raise
    return row, True


def replay_response(row: Ledger) -> dict:
    body = {
        "decision": row.decision,
        "reason": row.reason,
        "evidence_id": row.id,
        "replayed": True,
    }
    if row.decision == "REVIEW":
        body["review_status"] = row.review_status
    if row.decision == "ALLOW":
        body["note"] = "Card credentials were returned on the original request and are not stored."
    return body


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


@app.get("/health")
def health():
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Public: self-serve sandbox signup
# ---------------------------------------------------------------------------


@app.post("/api/signup", status_code=201)
def signup(body: SignupRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    """Gives a developer their own sandbox agent and API key. No admin access involved."""
    response.headers["Cache-Control"] = "no-store"  # the response contains an API key

    if not body.consent:
        raise HTTPException(status_code=400, detail="Consent is required to create a sandbox key")
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="Please enter a valid email address")

    # Only SUCCESSFUL signups count toward the per-IP allowance (recorded at the end).
    ip_h = hash_ip(client_ip(request))
    ip_key = f"signup:{ip_h}"
    if rate_limit_exceeded(ip_key, SIGNUP_PER_IP_PER_HOUR, 3600):
        raise HTTPException(
            status_code=429, detail="Too many signups from this address. Try again later.",
            headers={"Retry-After": "3600"},
        )

    day_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    today_count = db.query(func.count(Signup.id)).filter(Signup.created_at >= day_start).scalar() or 0
    if today_count >= SIGNUP_DAILY_CAP:
        raise HTTPException(status_code=429, detail="Sandbox signups are full for today. Please try again tomorrow.")

    if db.query(Signup).filter(Signup.email == email).first():
        raise HTTPException(
            status_code=409,
            detail="This email already has a sandbox key. Keys are shown only once, so contact us for a new one.",
        )

    agent, raw_key = new_agent_record(
        name=f"Sandbox ({email.split('@')[0][:40]})",
        max_transaction=SANDBOX_MANDATE["max_transaction"],
        monthly_limit=SANDBOX_MANDATE["monthly_limit"],
        merchants=SANDBOX_MANDATE["allowed_merchants"],
        categories=SANDBOX_MANDATE["allowed_categories"],
        approval_over=SANDBOX_MANDATE["require_approval_over"],
    )
    now = utcnow()
    db.add(agent)
    db.add(Signup(id=f"su_{uuid.uuid4().hex[:10]}", email=email, agent_id=agent.id,
                  ip_hash=ip_h, consent_at=now, created_at=now))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="This email already has a sandbox key.")

    rate_limit_record(ip_key)
    return {"agent_id": agent.id, "api_key": raw_key, "mandate": SANDBOX_MANDATE}


# ---------------------------------------------------------------------------
# Admin / dashboard routes
# ---------------------------------------------------------------------------


@app.post("/api/agents", status_code=201, dependencies=[Depends(require_admin)])
def create_agent(agent: AgentCreate, db: Session = Depends(get_db)):
    # Reject mandates that can never make sense, e.g. a typo like max_transaction=5150
    # with monthly_limit=500.
    if agent.max_transaction > agent.monthly_limit:
        raise HTTPException(
            status_code=422,
            detail="max_transaction cannot be greater than monthly_limit",
        )
    db_agent, raw_api_key = new_agent_record(
        name=agent.name, max_transaction=agent.max_transaction, monthly_limit=agent.monthly_limit,
        merchants=agent.allowed_merchants, categories=agent.allowed_categories,
        approval_over=agent.require_approval_over,
    )
    db.add(db_agent)
    db.commit()
    return {"agent_id": db_agent.id, "api_key": raw_api_key}


@app.get("/api/agents", dependencies=[Depends(require_admin)])
def list_agents(db: Session = Depends(get_db)):
    return [agent_public(a) for a in db.query(Agent).filter(Agent.deleted_at.is_(None)).all()]


@app.post("/api/agents/{agent_id}/freeze", dependencies=[Depends(require_admin)])
def toggle_freeze(agent_id: str, db: Session = Depends(get_db)):
    agent = get_active_agent(db, agent_id)
    agent.is_frozen = not agent.is_frozen
    db.commit()
    return {"status": "ok", "is_frozen": agent.is_frozen}


@app.delete("/api/agents/{agent_id}", dependencies=[Depends(require_admin)])
def delete_agent(agent_id: str, db: Session = Depends(get_db)):
    """Soft delete: the agent stops working, but its audit history stays in the ledger."""
    agent = db.query(Agent).filter(Agent.id == agent_id).first()
    if agent and agent.deleted_at is None:
        agent.deleted_at = utcnow()
        agent.is_frozen = True
        db.commit()
    return {"status": "deleted"}


@app.get("/api/ledger", dependencies=[Depends(require_admin)])
def get_ledger(db: Session = Depends(get_db)):
    """Latest 10 decisions. If LEDGER_VIEW_SINCE is set (an ISO time such as
    2026-11-28T15:30:00Z), only entries from then on are shown. This is a display
    filter for demos: nothing is deleted and /api/usage is unaffected."""
    query = db.query(Ledger)
    cutoff = parse_view_since(os.getenv("LEDGER_VIEW_SINCE"))
    if cutoff is not None:
        query = query.filter(Ledger.created_at >= cutoff)
    return query.order_by(Ledger.created_at.desc()).limit(10).all()

@app.delete("/api/ledger", dependencies=[Depends(require_admin)])
def clear_ledger(confirm: str = "", db: Session = Depends(get_db)):
    """Permanently deletes ledger history. Admin only, and needs ?confirm=yes.

    Reviews that are still open (PENDING or APPROVED but not yet claimed) are kept,
    so an approval in progress is never lost. This also resets the activity counts
    in /api/usage, and it cannot be undone.
    """
    if confirm != "yes":
        raise HTTPException(status_code=400, detail="Add ?confirm=yes to confirm deleting history")
    keep_open_review = or_(
        Ledger.decision != "REVIEW",
        Ledger.review_status.is_(None),
        Ledger.review_status.notin_(["PENDING", "APPROVED"]),
    )
    deleted = db.query(Ledger).filter(keep_open_review).delete(synchronize_session=False)
    db.commit()
    logger.warning("Ledger cleared by admin: %d rows deleted", deleted)
    return {"status": "success", "deleted": deleted}



@app.get("/api/usage", dependencies=[Depends(require_admin)])
def usage(db: Session = Depends(get_db)):
    """Traction numbers for self-serve signups. Emails are not returned."""
    total = db.query(func.count(Signup.id)).scalar() or 0
    last_24h = (
        db.query(func.count(Signup.id))
        .filter(Signup.created_at >= utcnow() - timedelta(hours=24))
        .scalar() or 0
    )
    rows = (
        db.query(
            Signup.agent_id,
            func.count(Ledger.id),
            func.count(func.distinct(func.date(Ledger.created_at))),
        )
        .outerjoin(Ledger, Ledger.agent_id == Signup.agent_id)
        .group_by(Signup.agent_id)
        .all()
    )
    return {
        "signups_total": total,
        "signups_last_24h": last_24h,
        "made_at_least_one_request": sum(1 for r in rows if r[1] > 0),
        "active_on_two_or_more_days": sum(1 for r in rows if r[2] >= 2),
    }


# --- Human review workflow (admin side) ---


@app.get("/api/reviews", dependencies=[Depends(require_admin)])
def list_reviews(db: Session = Depends(get_db)):
    return (
        db.query(Ledger)
        .filter(Ledger.decision == "REVIEW", Ledger.review_status == "PENDING")
        .order_by(Ledger.created_at.desc())
        .all()
    )


def _set_review_status(db: Session, decision_id: str, new_status: str):
    res = db.execute(
        update(Ledger)
        .where(Ledger.id == decision_id, Ledger.decision == "REVIEW", Ledger.review_status == "PENDING")
        .values(review_status=new_status)
    )
    if res.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail="Review not found or already decided")
    db.commit()
    return {"evidence_id": decision_id, "review_status": new_status}


@app.post("/api/reviews/{decision_id}/approve", dependencies=[Depends(require_admin)])
def approve_review(decision_id: str, db: Session = Depends(get_db)):
    return _set_review_status(db, decision_id, "APPROVED")


@app.post("/api/reviews/{decision_id}/reject", dependencies=[Depends(require_admin)])
def reject_review(decision_id: str, db: Session = Depends(get_db)):
    return _set_review_status(db, decision_id, "REJECTED")


# Dashboard "test" button: DRY RUN. No budget reserved, no ledger entry, no card.
@app.post("/api/agents/{agent_id}/test", dependencies=[Depends(require_admin)])
def test_purchase(agent_id: str, request: AuthRequest, db: Session = Depends(get_db)):
    agent = get_active_agent(db, agent_id)
    roll_period(db, agent)
    decision, reason = evaluate_policy(agent, request)
    return {"decision": decision, "reason": reason, "dry_run": True}


# ---------------------------------------------------------------------------
# Agent-facing endpoints
# ---------------------------------------------------------------------------


@app.post("/v1/authorize")
def authorize_purchase(
    request: AuthRequest,
    response: Response,
    idempotency_key: Optional[str] = Header(None),
    agent: Agent = Depends(get_agent),
    db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"  # responses may contain card credentials
    agent_id = agent.id

    if idempotency_key:
        if len(idempotency_key) > 128:
            raise HTTPException(status_code=400, detail="Idempotency-Key too long (max 128)")
        existing = find_by_key(db, agent_id, idempotency_key)
        if existing:
            return replay_response(existing)

    decision_id = f"dec_{uuid.uuid4().hex[:8]}"
    decision, reason = evaluate_policy(agent, request)

    # DECLINE / REVIEW: log and return. No money reserved, no card issued.
    if decision in ("DECLINE", "REVIEW"):
        row, created = record_decision(
            db, decision_id, agent_id, request, decision, reason,
            review_status="PENDING" if decision == "REVIEW" else None,
            key=idempotency_key,
        )
        if not created:
            return replay_response(row)

        send_slack_alert(agent.name, request.amount, request.merchant, request.category, decision, reason)

        
        body = {"decision": decision, "reason": reason, "evidence_id": decision_id}
        if decision == "REVIEW":
            body["review_status"] = "PENDING"
        return body

    # ALLOW: atomically reserve budget, issue the card, then commit both together.
    if not reserve_budget(db, agent_id, request.amount):
        db.rollback()
        db.refresh(agent)
        d, r = evaluate_policy(agent, request)
        if d != "DECLINE":
            r = "EXCEEDS_MONTHLY_BUDGET"
        row, created = record_decision(
            db, decision_id, agent_id, request, "DECLINE", r, key=idempotency_key
        )
        if not created:
            return replay_response(row)
        return {"decision": "DECLINE", "reason": r, "evidence_id": decision_id}

    try:
        credentials = issuer.create_single_use_card(
            amount_cents=to_cents(request.amount),
            currency=CARD_CURRENCY,
            merchant=request.merchant,
        )
    except Exception as exc:
        db.rollback()  # releases the reservation
        logger.error("Card issuance failed for %s (%s): %s", agent_id, decision_id, exc)
        # No idempotency key stored on errors, so the agent can safely retry.
        record_decision(db, decision_id, agent_id, request, "ERROR", "ISSUER_ERROR")
        raise HTTPException(
            status_code=500,
            detail={
                "decision": "ERROR",
                "reason": "ISSUER_ERROR",
                "message": "Card could not be issued. No funds were reserved. Retry later.",
                "evidence_id": decision_id,
            },
        )

    card_id = credentials.pop("id")
    row, created = record_decision(
        db, decision_id, agent_id, request, "ALLOW", reason,
        card_id=card_id, key=idempotency_key,
    )
    if not created:
        return replay_response(row)

    send_slack_alert(agent.name, request.amount, request.merchant, request.category, "ALLOW", reason)

    

    return {
        "decision": "ALLOW",
        "reason": reason,
        "evidence_id": decision_id,
        "payment_credentials": credentials,
    }


@app.get("/v1/decisions/{decision_id}")
def get_decision(decision_id: str, response: Response,
                 agent: Agent = Depends(get_agent), db: Session = Depends(get_db)):
    """Lets an agent poll the status of a REVIEW decision."""
    response.headers["Cache-Control"] = "no-store"
    row = db.query(Ledger).filter(Ledger.id == decision_id, Ledger.agent_id == agent.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Decision not found")
    return {
        "evidence_id": row.id,
        "decision": row.decision,
        "reason": row.reason,
        "review_status": row.review_status,
    }


@app.post("/v1/reviews/{decision_id}/claim")
def claim_review(decision_id: str, response: Response,
                 agent: Agent = Depends(get_agent), db: Session = Depends(get_db)):
    """After a human approves a REVIEW, the agent claims its single-use card here."""
    response.headers["Cache-Control"] = "no-store"
    agent_id = agent.id
    row = (
        db.query(Ledger)
        .filter(Ledger.id == decision_id, Ledger.agent_id == agent_id, Ledger.decision == "REVIEW")
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Review not found")
    if row.review_status == "PENDING":
        raise HTTPException(status_code=409, detail="Awaiting human approval")
    if row.review_status == "REJECTED":
        raise HTTPException(status_code=403, detail="Rejected by reviewer")
    if row.review_status == "CLAIMED":
        raise HTTPException(status_code=409, detail="Already claimed")

    amount, merchant = row.amount, row.merchant

    # Atomically move APPROVED -> CLAIMED so a card can only be issued once.
    res = db.execute(
        update(Ledger)
        .where(Ledger.id == decision_id, Ledger.review_status == "APPROVED")
        .values(review_status="CLAIMED")
    )
    if res.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail="Already claimed")

    if not reserve_budget(db, agent_id, amount):
        db.rollback()  # status goes back to APPROVED; can be retried later
        raise HTTPException(
            status_code=409,
            detail={"decision": "DECLINE", "reason": "EXCEEDS_MONTHLY_BUDGET_OR_FROZEN"},
        )

    try:
        credentials = issuer.create_single_use_card(
            amount_cents=to_cents(amount), currency=CARD_CURRENCY, merchant=merchant
        )
    except Exception as exc:
        db.rollback()
        logger.error("Card issuance failed on claim %s: %s", decision_id, exc)
        raise HTTPException(
            status_code=500,
            detail={"decision": "ERROR", "reason": "ISSUER_ERROR", "evidence_id": decision_id},
        )

    card_id = credentials.pop("id")
    db.execute(update(Ledger).where(Ledger.id == decision_id).values(issuer_card_id=card_id))
    db.commit()
    return {
        "decision": "ALLOW",
        "reason": "HUMAN_APPROVED",
        "evidence_id": decision_id,
        "payment_credentials": credentials,
    }


# ---------------------------------------------------------------------------
# Task contracts (day 1: propose and read. Confirm, card issue and network
# enforcement come next.)
# ---------------------------------------------------------------------------
def _iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.isoformat() if dt.tzinfo else dt.isoformat() + "Z"


def track_url(contract_id: str) -> str:
    return f"{PUBLIC_BASE_URL}/track/{contract_id}?k={make_track_key(contract_id, APPROVAL_SECRET)}"


def log_event(db: Session, contract_id: str, kind: str, actor: str, event: str, text: str) -> None:
    """Add a line to a contract's tracking timeline. Logging must never break a request."""
    try:
        db.add(ContractEvent(id="ev_" + uuid.uuid4().hex[:12], contract_id=contract_id,
                             kind=kind, actor=actor, event=event, text=(text or "")[:300]))
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("could not log contract event")


def contract_public(row: Contract) -> dict:
    return {
        "contract_id": row.id,
        "status": row.status,
        "reason": row.reason,
        "message": row.summary,
        "merchant": row.merchant,
        "max_amount": row.amount_cents / 100 if row.amount_cents is not None else None,
        "currency": row.currency,
        "expires_at": _iso(row.expires_at),
        "warnings": row.warnings or [],
        "track_url": track_url(row.id),
    }


def expire_if_due(db: Session, row: Contract) -> None:
    """Lazy expiry: an open contract past its deadline becomes EXPIRED when it is read."""
    if row.status in OPEN_STATUSES and row.expires_at is not None and is_expired(row.expires_at):
        res = db.execute(
            update(Contract)
            .where(Contract.id == row.id, Contract.status.in_(list(OPEN_STATUSES)))
            .values(status=EXPIRED)
        )
        db.commit()
        db.refresh(row)
        if res.rowcount == 1:
            log_event(db, row.id, "scan", "aci", "EXPIRED", "The contract expired before it was used.")


@app.post("/v1/contracts", status_code=201)
def create_contract(
    body: ContractRequest,
    request: Request,
    response: Response,
    agent: Agent = Depends(get_agent),
    db: Session = Depends(get_db),
):
    """Turn a task request into a proposed contract. Always answers 201 with a status:
    PROPOSED (waiting for the user to confirm), CONFIRMED (auto-approved by the agent's
    autonomy level), NEEDS_CLARIFICATION, or REJECTED."""
    response.headers["Cache-Control"] = "no-store"
    remaining = max(0.0, (agent.monthly_limit or 0.0) - (agent.spend_this_month or 0.0))
    proposal = propose_contract(
        body.prompt,
        allowed_merchants=agent.allowed_merchants or [],
        max_transaction=agent.max_transaction or 0.0,
        remaining_budget=remaining,
        is_frozen=bool(agent.is_frozen),
        ttl_minutes=body.ttl_minutes,
    )
    row = Contract(
        id=new_contract_id(),
        agent_id=agent.id,
        prompt_text=body.prompt[:500],
        prompt_hash=hashlib.sha256(body.prompt.encode()).hexdigest(),
        merchant=proposal.merchant,
        merchant_patterns=proposal.network_names,
        amount_cents=proposal.amount_cents,
        currency=proposal.currency,
        status=proposal.status,
        reason=proposal.reason,
        summary=proposal.message,
        warnings=proposal.warnings,
        expires_at=proposal.expires_at,
    )
    # Autonomy levels: the dashboard stores them as the agent's approval threshold
    # (Level 1 = 0, Level 2 = 100, Level 3 = 500, or a custom value). A valid contract at or
    # under the threshold is confirmed by policy; anything above it waits for a human.
    # The merchant, max-transaction and budget checks inside propose_contract still applied.
    if (
        proposal.status == PROPOSED
        and proposal.amount_cents
        and proposal.amount_cents / 100 <= (agent.require_approval_over or 0.0)
    ):
        row.status = CONFIRMED
        row.confirmed_at = utcnow()
        row.reason = "AUTO_APPROVED_BY_POLICY"
        row.decided_by = "policy"
        row.decided_at = row.confirmed_at
        row.decision_method = "policy"
        row.decision_note = (f"Auto-approved: £{proposal.amount_cents / 100:.2f} is at or under this "
                             f"agent's approval threshold of £{agent.require_approval_over or 0.0:.2f}")
        logger.info("Contract %s auto-approved by policy (threshold %.2f)",
                    row.id, agent.require_approval_over or 0.0)
    db.add(row)
    db.commit()
    db.refresh(row)
    log_event(db, row.id, "scan", "aci", "REQUEST_RECEIVED",
              f'Request received: "{(row.prompt_text or "")[:150]}"')
    if row.status == PROPOSED:
        log_event(db, row.id, "scan", "aci", "WAITING_APPROVAL",
                  f"Waiting for a person to approve: up to £{(row.amount_cents or 0) / 100:.2f} at {row.merchant}.")
    elif row.status == CONFIRMED:
        log_event(db, row.id, "scan", "aci", "AUTO_APPROVED", row.decision_note or "Approved by policy.")
    else:
        log_event(db, row.id, "scan", "aci", "REFUSED",
                  f"Not approved by ACI's rules: {(row.reason or row.status).replace('_', ' ').lower()}.")
    if row.status in (PROPOSED, CONFIRMED) and row.amount_cents and row.expires_at:
        link = None
        if row.status == PROPOSED:
            expires_ts = int(as_utc(row.expires_at).timestamp())
            link = (f"{PUBLIC_BASE_URL}/v1/contracts/{row.id}/confirm"
                    f"?t={make_token(row.id, expires_ts, APPROVAL_SECRET)}")
        send_slack_contract_alert(
            agent.name,
            {"amount": row.amount_cents / 100, "merchant": row.merchant or "unknown",
             "prompt": row.prompt_text or "",
             "expires": as_utc(row.expires_at).strftime("%H:%M UTC")},
            row.status, link)
    return contract_public(row)


@app.get("/v1/contracts/{contract_id}")
def get_contract(
    contract_id: str,
    response: Response,
    agent: Agent = Depends(get_agent),
    db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    row = db.query(Contract).filter(Contract.id == contract_id, Contract.agent_id == agent.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Contract not found")
    expire_if_due(db, row)
    return contract_public(row)


@app.get("/api/contracts", dependencies=[Depends(require_admin)])
def list_contracts(db: Session = Depends(get_db)):
    rows = db.query(Contract).order_by(Contract.created_at.desc()).limit(20).all()
    for row in rows:
        expire_if_due(db, row)
    return [dict(contract_public(r), agent_id=r.agent_id, created_at=_iso(r.created_at),
                 decided_by=r.decided_by, decision_method=r.decision_method) for r in rows]


@app.get("/api/contracts/{contract_id}/receipt", dependencies=[Depends(require_admin)])
def contract_receipt(contract_id: str, response: Response, db: Session = Depends(get_db)):
    """One record per contract for finance and audit: the task, who decided, under which
    policy, and when. The approver name is self-declared, not a verified identity."""
    response.headers["Cache-Control"] = "no-store"
    row = db.query(Contract).filter(Contract.id == contract_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Contract not found")
    expire_if_due(db, row)
    return {
        "contract_id": row.id,
        "agent_id": row.agent_id,
        "request": row.prompt_text,
        "request_sha256": row.prompt_hash,
        "merchant": row.merchant,
        "max_amount": row.amount_cents / 100 if row.amount_cents is not None else None,
        "currency": row.currency,
        "status": row.status,
        "decision": {
            "by": row.decided_by,
            "method": row.decision_method,
            "note": row.decision_note,
            "at": _iso(row.decided_at),
            "approver_identity": "self-declared" if row.decision_method != "policy" else "policy",
        },
        "card_id": row.issuer_card_id,
        "tracking_url": track_url(row.id),
        "timeline": {
            "created_at": _iso(row.created_at),
            "expires_at": _iso(row.expires_at),
            "decided_at": _iso(row.decided_at),
            "used_at": _iso(row.used_at),
        },
    }


CONFIRM_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    # Inline script is needed by the page; frame-ancestors stops anyone framing the
    # Approve button on another site (clickjacking).
    "Content-Security-Policy": ("default-src 'none'; style-src 'unsafe-inline'; "
                                "script-src 'unsafe-inline'; connect-src 'self'; "
                                "frame-ancestors 'none'"),
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",  # the URL may carry an approval token
}


def _page_state(status: str) -> str:
    if status == PROPOSED:
        return "open"
    if status == EXPIRED:
        return "expired"
    if status in (CONFIRMED, CARD_ISSUED, USED):
        return "approved"
    return "rejected"


@app.get("/v1/contracts/{contract_id}/confirm", response_class=HTMLResponse)
def contract_confirm_page(contract_id: str, t: Optional[str] = Query(None),
                          db: Session = Depends(get_db)):
    row = db.query(Contract).filter(Contract.id == contract_id).first()
    if not row or row.amount_cents is None or row.expires_at is None:
        raise HTTPException(status_code=404, detail="Contract not found")
    expire_if_due(db, row)
    html = render_confirm_page(
        {
            "id": row.id,
            "merchant_display": row.merchant or "unknown merchant",
            "amount_cents": row.amount_cents,
            "currency": row.currency or "GBP",
            "expires_at": as_utc(row.expires_at),
            "prompt": row.prompt_text or "",
        },
        _page_state(row.status),
        approval_token=t if verify_token(t, row.id, APPROVAL_SECRET, time.time()) else "",
    )
    return HTMLResponse(html, headers=CONFIRM_PAGE_HEADERS)


def _move_proposed(db: Session, contract_id: str, new_status: str, **extra) -> Contract:
    """Atomically move PROPOSED -> new_status. Admin only (see the routes below)."""
    row = db.query(Contract).filter(Contract.id == contract_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Contract not found")
    expire_if_due(db, row)
    res = db.execute(
        update(Contract)
        .where(Contract.id == contract_id, Contract.status == PROPOSED)
        .values(status=new_status, **extra)
    )
    db.commit()
    db.refresh(row)
    if res.rowcount != 1:
        raise HTTPException(
            status_code=409,
            detail={"reason": "NOT_AWAITING_APPROVAL", "status": row.status},
        )
    return row


@app.post("/v1/contracts/{contract_id}/approve")
def approve_contract(
    contract_id: str,
    response: Response,
    body: Optional[DecisionBody] = None,
    method: str = Depends(require_approver),
    db: Session = Depends(get_db),
):
    """The human confirms. No card yet: the agent claims it next, so the card number
    is only ever handed to the agent, once, and never stored."""
    response.headers["Cache-Control"] = "no-store"
    now = utcnow()
    row = _move_proposed(db, contract_id, CONFIRMED, confirmed_at=now, decided_at=now,
                         decided_by=clean_approver(body), decision_method=method)
    logger.info("Contract %s approved by %s via %s", row.id, row.decided_by, method)
    log_event(db, row.id, "scan", "person", "APPROVED",
              f"Approved by {row.decided_by} ({'approval link' if method == 'signed_link' else 'admin'}).")
    return contract_public(row)


@app.post("/v1/contracts/{contract_id}/reject")
def reject_contract(
    contract_id: str,
    response: Response,
    body: Optional[DecisionBody] = None,
    method: str = Depends(require_approver),
    db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    row = _move_proposed(db, contract_id, DENIED, decided_at=utcnow(),
                         decided_by=clean_approver(body), decision_method=method)
    logger.info("Contract %s denied by %s via %s", row.id, row.decided_by, method)
    log_event(db, row.id, "scan", "person", "REJECTED", f"Rejected by {row.decided_by}. No card issued.")
    return contract_public(row)


@app.post("/v1/contracts/{contract_id}/claim")
def claim_contract(
    contract_id: str,
    response: Response,
    agent: Agent = Depends(get_agent),
    db: Session = Depends(get_db),
):
    """The agent collects the single-use card for a CONFIRMED contract (once only)."""
    response.headers["Cache-Control"] = "no-store"
    row = db.query(Contract).filter(Contract.id == contract_id, Contract.agent_id == agent.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Contract not found")
    expire_if_due(db, row)
    if row.status != CONFIRMED:
        raise HTTPException(status_code=409, detail={"reason": "NOT_CONFIRMED", "status": row.status})
    cid, cents, currency, merchant = row.id, row.amount_cents, row.currency, row.merchant

    res = db.execute(
        update(Contract).where(Contract.id == cid, Contract.status == CONFIRMED).values(status=CARD_ISSUED)
    )
    if res.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail="Already claimed")

    if not reserve_budget(db, agent.id, cents / 100):
        db.rollback()  # contract goes back to CONFIRMED
        raise HTTPException(
            status_code=409,
            detail={"decision": "DECLINE", "reason": "EXCEEDS_MONTHLY_BUDGET_OR_FROZEN"},
        )
    try:
        credentials = issuer.create_single_use_card(
            amount_cents=cents, currency=currency, merchant=merchant
        )
    except Exception as exc:
        db.rollback()
        logger.error("Card issuance failed for contract %s: %s", cid, exc)
        raise HTTPException(status_code=500, detail={"decision": "ERROR", "reason": "ISSUER_ERROR"})

    card_id = credentials.pop("id")
    db.execute(update(Contract).where(Contract.id == cid).values(issuer_card_id=card_id))
    db.commit()
    log_event(db, cid, "scan", "aci", "CARD_ISSUED",
              f"Single-use card issued, capped at £{cents / 100:.2f}. Valid for this contract only.")
    return {"contract_id": cid, "status": CARD_ISSUED, "payment_credentials": credentials}


@app.post("/v1/webhooks/stripe-auth")
async def stripe_auth_webhook(request: Request, db: Session = Depends(get_db)):
    """Stripe real-time authorization. Fails closed: any problem means decline."""
    body = await request.body()
    if not verify_signature(body, request.headers.get("stripe-signature"),
                            os.environ.get("STRIPE_WEBHOOK_SECRET")):
        raise HTTPException(status_code=400, detail="Bad signature")
    try:
        event = json.loads(body)
    except ValueError:
        raise HTTPException(status_code=400, detail="Bad JSON")
    if event.get("type") != "issuing_authorization.request":
        return {"received": True}

    d = Decision(False, "ERROR")
    cid = None
    try:
        auth = event["data"]["object"]
        row = db.query(Contract).filter(Contract.issuer_card_id == auth["card"]["id"]).first()
        if row:
            cid = row.id
            d = decide(
                auth,
                {
                    "status": row.status,
                    "merchant_names": row.merchant_patterns or [],
                    "amount_cents": row.amount_cents,
                    "currency": row.currency,
                    "expires_at": as_utc(row.expires_at) if row.expires_at else None,
                    "used": row.used_at is not None,
                },
            )
        else:
            d = Decision(False, "NO_CONTRACT")
        if d.approved:
            # Atomic single-use gate: only one authorization can flip CARD_ISSUED -> USED.
            res = db.execute(
                update(Contract)
                .where(Contract.id == cid, Contract.status == CARD_ISSUED, Contract.used_at.is_(None))
                .values(status=USED, used_at=utcnow())
            )
            db.commit()
            if res.rowcount != 1:
                d = Decision(False, "CONTRACT_ALREADY_USED")
    except Exception:
        db.rollback()
        logger.exception("stripe-auth failed; declining")
        d = Decision(False, "ERROR")
    logger.info("stripe-auth contract=%s approved=%s reason=%s", cid, d.approved, d.reason)
    if cid:
        if d.approved:
            log_event(db, cid, "scan", "stripe", "PAYMENT_AUTHORISED",
                      "Payment authorised by the card network, within the contract. The card is now used.")
        else:
            log_event(db, cid, "scan", "stripe", "PAYMENT_DECLINED",
                      f"A payment attempt was declined: {d.reason.replace('_', ' ').lower()}.")
    return JSONResponse({"approved": d.approved}, headers={"Stripe-Version": STRIPE_API_VERSION})


class NoteBody(BaseModel):
    note: str = Field(min_length=1, max_length=300)


@app.post("/v1/contracts/{contract_id}/events", status_code=201)
def add_agent_note(
    contract_id: str,
    body: NoteBody,
    response: Response,
    agent: Agent = Depends(get_agent),
    db: Session = Depends(get_db),
):
    """The agent narrates what it is doing. Shown on the tracking page as UNVERIFIED."""
    response.headers["Cache-Control"] = "no-store"
    row = db.query(Contract).filter(Contract.id == contract_id, Contract.agent_id == agent.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Contract not found")
    if row.status not in (PROPOSED, CONFIRMED, CARD_ISSUED, USED):
        raise HTTPException(status_code=409, detail={"reason": "CONTRACT_CLOSED", "status": row.status})
    if db.query(ContractEvent).filter(ContractEvent.contract_id == row.id,
                                      ContractEvent.kind == "note").count() >= 50:
        raise HTTPException(status_code=429, detail="Too many notes on this contract")
    note = re.sub(r"[\x00-\x1f\x7f]", " ", body.note).strip()
    if not note:
        raise HTTPException(status_code=422, detail="Note is empty")
    log_event(db, row.id, "note", "agent", "AGENT_NOTE", note)
    return {"ok": True}


TRACK_HEADERS = {
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": ("default-src 'none'; style-src 'unsafe-inline'; "
                                "script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'"),
    "X-Frame-Options": "DENY",
}


@app.get("/api/track/{contract_id}")
def track_json(contract_id: str, k: Optional[str] = Query(None), db: Session = Depends(get_db)):
    if not verify_track_key(k, contract_id, APPROVAL_SECRET):
        raise HTTPException(status_code=404, detail="Not found")
    row = db.query(Contract).filter(Contract.id == contract_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Not found")
    expire_if_due(db, row)
    events = (db.query(ContractEvent).filter(ContractEvent.contract_id == row.id)
              .order_by(ContractEvent.at.asc(), ContractEvent.id.asc()).all())
    return JSONResponse(
        {
            "contract_id": row.id,
            "request": row.prompt_text,
            "merchant": row.merchant,
            "max_amount": row.amount_cents / 100 if row.amount_cents is not None else None,
            "currency": row.currency,
            "status": row.status,
            "events": [{"at": _iso(e.at), "kind": e.kind, "actor": e.actor, "text": e.text} for e in events],
        },
        headers=TRACK_HEADERS,
    )


@app.get("/track/{contract_id}", response_class=HTMLResponse)
def track_page(contract_id: str, k: Optional[str] = Query(None)):
    if not verify_track_key(k, contract_id, APPROVAL_SECRET):
        raise HTTPException(status_code=404, detail="Not found")
    return HTMLResponse(render_track_page(contract_id, k), headers=TRACK_HEADERS)


app.mount("/", StaticFiles(directory="static", html=True), name="static")
