"""
FastAPI Backend for Google Business Scraper
Provides REST API for scraping functionality with authentication
"""

from fastapi import FastAPI, HTTPException, BackgroundTasks, Depends, status, Request, Response, Body, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, EmailStr, Field, field_validator
from typing import Any, List, Dict, Literal, Optional, Tuple
import os
import uuid
import json
import logging
from datetime import datetime, timedelta
from enum import Enum
from functools import lru_cache
import asyncio
import sys
import secrets
import hashlib
import re
from urllib.parse import quote_plus, urlparse, parse_qs, unquote, urljoin
import base64
from io import BytesIO
import config

from payments import safepay_checkout
from payments.safepay_service import SafepayError, SafepayNotConfigured, SafepayUnavailable
from payments.coinbase_service import (
    CoinbaseCommerceService,
    CoinbaseProviderUnavailableError,
    CoinbaseServiceError,
)
from payments.payment_processor import PaymentProcessor
from payments.pricing_engine import PricingEngine
from payments.webhook_handler import WebhookHandler
from promotions.promo_service import PromoService
from subscriptions.subscription_manager import SubscriptionManager
from audit import record_audit_event
from job_activity import (
    record_job_activity_event,
    get_job_activity_feed,
    get_job_activity_count,
    get_job_activity_event,
    get_job_activity_filters,
)

# Fix for Windows asyncio event loop
if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

from database import init_database, get_db, get_credit_config, CREDITS_STARTING
from job_service import RequiredField
import meta_ads
from auth import (
    verify_password, get_password_hash,
    create_access_token, decode_access_token
)

# ==================== ADMIN SETTINGS UTILITIES ====================

APPROVAL_DENIED = -1
APPROVAL_PENDING = 0
APPROVAL_APPROVED = 1


def _approval_state(value: object) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except Exception:
        return APPROVAL_PENDING


def _approval_state_label(value: object) -> str:
    state = _approval_state(value)
    if state == APPROVAL_APPROVED:
        return "approved"
    if state == APPROVAL_DENIED:
        return "denied"
    return "pending"


def _is_suspended(value: object) -> bool:
    try:
        return int(value) == 1  # type: ignore[arg-type]
    except Exception:
        return bool(value)


def _account_state_label(approval_value: object, suspended_value: object) -> str:
    if _is_suspended(suspended_value):
        return "suspended"
    return _approval_state_label(approval_value)


def _would_remove_last_admin_owner(cursor, role: Optional[str], is_admin: object) -> bool:
    normalized_role = (role or "").strip().lower()
    if not (bool(is_admin) or normalized_role in ("admin", "owner")):
        return False

    cursor.execute("SELECT COUNT(*) FROM users WHERE role IN ('admin', 'owner') OR is_admin = 1")
    admin_count = int((cursor.fetchone() or [0])[0] or 0)
    return admin_count <= 1


def get_admin_setting(key: str, default: str = "") -> str:
    """Get admin setting value from database."""
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM admin_settings WHERE `key` = ?", (key,))
        row = cursor.fetchone()
        conn.close()
        return row[0] if row else default
    except Exception:
        return default


def set_admin_setting(key: str, value: str, admin_id: Optional[int]) -> None:
    """Update admin setting in database."""
    conn = get_db()
    cursor = conn.cursor()
    now = datetime.now().isoformat()
    cursor.execute("SELECT 1 FROM admin_settings WHERE `key` = ? LIMIT 1", (key,))
    exists = cursor.fetchone() is not None
    if exists:
        cursor.execute(
            """
            UPDATE admin_settings
            SET value = ?, updated_at = ?, updated_by = ?
            WHERE `key` = ?
            """,
            (value, now, admin_id, key),
        )
    else:
        cursor.execute(
            """
            INSERT INTO admin_settings (`key`, value, updated_at, updated_by)
            VALUES (?, ?, ?, ?)
            """,
            (key, value, now, admin_id),
        )
    conn.commit()
    conn.close()


def admin_setting_exists(key: str) -> bool:
    """Return True if an admin setting key exists (even if value is empty)."""
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM admin_settings WHERE `key` = ? LIMIT 1", (key,))
        row = cursor.fetchone()
        conn.close()
        return row is not None
    except Exception:
        return False


def ensure_default_admin_settings() -> None:
    """
    Ensure required admin settings exist with safe defaults.

    These settings can be modified later via the existing admin settings API.
    """
    defaults: List[Tuple[str, str]] = [
        # When false, users see Payments Coming Soon instead of live payment screens.
        ("enable_live_payments", "false"),
        # Safepay is the only provider for new purchases (Coinbase kept for in-flight webhooks only).
        ("payment_methods_enabled", "safepay"),
    ]
    for key, value in defaults:
        if not admin_setting_exists(key):
            # System bootstrap: no acting user. (Attributing to id=1 violated the
            # users FK and crashed startup on a fresh DB with no admin yet.)
            set_admin_setting(key, value, admin_id=None)

    # Enforce Safepay-only payment methods for existing databases.
    current = get_admin_setting("payment_methods_enabled", "safepay")
    methods = [m.strip().lower() for m in str(current).split(",") if m.strip()]
    if methods != ["safepay"]:
        set_admin_setting("payment_methods_enabled", "safepay", admin_id=None)


def get_all_admin_settings() -> dict:
    """Get all admin settings as a dictionary."""
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT `key`, value FROM admin_settings")
        rows = cursor.fetchall()
        conn.close()
        return {row[0]: row[1] for row in rows}
    except Exception:
        return {}


def _get_starting_credits() -> int:
    raw = get_admin_setting("starting_credits", str(CREDITS_STARTING))
    try:
        credits = int(str(raw).strip())
        return max(0, credits)
    except Exception:
        return int(CREDITS_STARTING)

# ==================== CREDIT SYSTEM UTILITIES ====================

def estimate_credit_cost(num_cities: int, max_results_per_city: int) -> int:
    """Calculate estimated credit cost for a job (inputs clamped at 0)."""
    from job_service import estimate_cost
    return estimate_cost(num_cities, max_results_per_city, get_credit_config())


def _api_ts(value):
    """Stored naive server-local timestamp -> explicit UTC ISO string."""
    from job_service import to_api_ts
    return to_api_ts(value)


def get_user_credit_balance(user_id: int) -> int:
    """Get user's current credit balance"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT credit_balance FROM users WHERE id = ?", (user_id,))
    result = cursor.fetchone()
    conn.close()
    return result[0] if result else 0


def record_credit_transaction(user_id: int, amount: int, balance_after: int,
                              transaction_type: str, reason: str = None,
                              job_id: str = None, created_by: int = None):
    """Record a credit transaction in the ledger"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO credit_ledger (user_id, job_id, amount, balance_after, transaction_type, reason, created_at, created_by)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (user_id, job_id, amount, balance_after, transaction_type, reason, datetime.now().isoformat(), created_by))
    conn.commit()
    conn.close()


def _apply_credit_delta(user_id: int, delta: int, transaction_type: str, reason: str,
                        job_id: str = None, created_by: int = None, allow_negative: bool = False) -> int:
    """Change a balance and write its ledger row in ONE transaction.

    Uses ``credit_balance = credit_balance + ?`` (no read-modify-write race).
    Debits fail with ValueError instead of silently clamping at zero.
    """
    now = datetime.now().isoformat()
    conn = get_db()
    try:
        cursor = conn.cursor()
        if delta < 0 and not allow_negative:
            cursor.execute(
                "UPDATE users SET credit_balance = credit_balance + ?, credit_updated_at = ? "
                "WHERE id = ? AND credit_balance >= ?",
                (delta, now, user_id, -delta),
            )
        else:
            cursor.execute(
                "UPDATE users SET credit_balance = credit_balance + ?, credit_updated_at = ? WHERE id = ?",
                (delta, now, user_id),
            )
        if cursor.rowcount != 1:
            conn.rollback()
            raise ValueError("Insufficient credits" if delta < 0 else "User not found")
        cursor.execute("SELECT credit_balance FROM users WHERE id = ?", (user_id,))
        new_balance = int((cursor.fetchone() or [0])[0] or 0)
        cursor.execute(
            """
            INSERT INTO credit_ledger (user_id, job_id, amount, balance_after, transaction_type, reason, created_at, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, job_id, delta, new_balance, transaction_type, reason, now, created_by),
        )
        conn.commit()
        return new_balance
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def deduct_credits(user_id: int, amount: int, job_id: str = None, reason: str = None) -> int:
    """Deduct credits atomically. Raises ValueError if the balance is too low."""
    return _apply_credit_delta(user_id, -abs(int(amount)), "debit", reason or "Job charge", job_id)


def add_credits(user_id: int, amount: int, reason: str = None, created_by: int = None) -> int:
    """Add credits atomically. Returns new balance."""
    return _apply_credit_delta(user_id, abs(int(amount)), "credit", reason or "Admin grant", None, created_by)


def check_rate_limits(user_id: int) -> dict:
    """Check user's rate limits. Returns dict with can_proceed, reason, stats."""
    credit_config = get_credit_config()
    conn = get_db()
    cursor = conn.cursor()

    # Get or create rate limit record
    cursor.execute("SELECT window_start, jobs_in_window FROM rate_limits WHERE user_id = ?", (user_id,))
    rate_record = cursor.fetchone()

    now = datetime.now()
    one_hour_ago = now - timedelta(hours=1)

    if rate_record:
        window_start = datetime.fromisoformat(rate_record[0]) if rate_record[0] else one_hour_ago
        jobs_in_window = rate_record[1] or 0

        # Reset window if more than 1 hour has passed
        if window_start < one_hour_ago:
            cursor.execute("UPDATE rate_limits SET window_start = ?, jobs_in_window = 0 WHERE user_id = ?",
                          (now.isoformat(), user_id))
            conn.commit()
            jobs_in_window = 0
    else:
        # Create new rate limit record
        cursor.execute("INSERT INTO rate_limits (user_id, window_start, jobs_in_window) VALUES (?, ?, ?)",
                      (user_id, now.isoformat(), 0))
        conn.commit()
        jobs_in_window = 0

    # Check concurrent jobs
    cursor.execute("SELECT COUNT(*) FROM jobs WHERE user_id = ? AND status IN ('pending', 'running')", (user_id,))
    concurrent_jobs = cursor.fetchone()[0]

    conn.close()

    if concurrent_jobs >= credit_config["max_concurrent_jobs"]:
        return {
            "can_proceed": False,
            "reason": f"Maximum concurrent jobs ({credit_config['max_concurrent_jobs']}) reached. Wait for current jobs to complete.",
            "concurrent_jobs": concurrent_jobs,
            "jobs_in_hour": jobs_in_window
        }

    if jobs_in_window >= credit_config["max_jobs_per_hour"]:
        return {
            "can_proceed": False,
            "reason": f"Hourly job limit ({credit_config['max_jobs_per_hour']}) reached. Try again later.",
            "concurrent_jobs": concurrent_jobs,
            "jobs_in_hour": jobs_in_window
        }

    return {
        "can_proceed": True,
        "reason": None,
        "concurrent_jobs": concurrent_jobs,
        "jobs_in_hour": jobs_in_window
    }


def increment_rate_limit(user_id: int):
    """Increment user's job count in current rate limit window"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE rate_limits
        SET jobs_in_window = jobs_in_window + 1, last_job_at = ?
        WHERE user_id = ?
    """, (datetime.now().isoformat(), user_id))
    conn.commit()
    conn.close()

# Interactive docs/schema only in DEBUG (CLAUDE_DEEP_AUDIT M-18); never send
# tracebacks to clients.
app = FastAPI(
    title="Google Business Scraper API",
    version="2.0.0",
    debug=False,
    docs_url="/docs" if config.DEBUG else None,
    redoc_url="/redoc" if config.DEBUG else None,
    openapi_url="/openapi.json" if config.DEBUG else None,
)


@app.on_event("startup")
def _startup_init_db() -> None:
    # Serverless/test environments may want to skip migrations for faster cold-starts.
    if os.getenv("SKIP_DB_INIT", "").strip().lower() in ("1", "true", "t", "yes", "y"):
        return
    init_database()
    # Ensure feature flags exist for frontend gating.
    ensure_default_admin_settings()
    # Accounts whose stored number is already international get their country.
    try:
        import user_profile
        fixed = user_profile.backfill_phone_countries()
        if fixed:
            logger.info("Set the phone country on %d existing account(s)", fixed)
    except Exception as exc:
        logger.warning("Phone country backfill skipped: %r", exc)

    # ── Startup recovery ────────────────────────────────────────────────────
    # Jobs left 'running' by a previous process are NOT failed here. The job
    # runner's first sweep requeues any job whose heartbeat is stale and
    # resumes it from its last completed city (see job_service.requeue_stale_jobs).
    # Ensure analytics tables exist even if migration runner was skipped.
    try:
        from db.base import execute_query
        execute_query(
            """
            CREATE TABLE IF NOT EXISTS analytics_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER,
                session_id  TEXT NOT NULL,
                event_name  TEXT NOT NULL,
                page        TEXT,
                element     TEXT,
                feature     TEXT,
                click_x     REAL,
                click_y     REAL,
                viewport_w  INTEGER,
                viewport_h  INTEGER,
                extra_json  TEXT,
                date_bucket TEXT NOT NULL,
                created_at  TEXT NOT NULL
            )
            """,
            commit=True,
        )
        execute_query(
            "CREATE TABLE IF NOT EXISTS analytics_daily_stats (date_bucket TEXT PRIMARY KEY, dau INTEGER NOT NULL DEFAULT 0, new_users INTEGER NOT NULL DEFAULT 0, total_sessions INTEGER NOT NULL DEFAULT 0, total_events INTEGER NOT NULL DEFAULT 0, searches_started INTEGER NOT NULL DEFAULT 0, searches_completed INTEGER NOT NULL DEFAULT 0, credits_consumed INTEGER NOT NULL DEFAULT 0, credits_purchased INTEGER NOT NULL DEFAULT 0, computed_at TEXT NOT NULL)",
            commit=True,
        )
    except Exception as _e:
        logging.getLogger(__name__).warning("analytics table ensure failed (non-fatal): %s", _e)


_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))

# Country/region data registry lives in locations.py (shared with job_service);
# the old private names stay importable from main for compatibility.
from locations import (  # noqa: E402
    COUNTRY_DATA_FILES as _COUNTRY_DATA_FILES,
    COUNTRY_REGION_FIELD as _COUNTRY_REGION_FIELD,
    load_country_data as _load_country_data,
    find_country_for_region as _find_country_for_region,
    derive_job_location as _derive_job_location,
)

# Audit middleware (attaches request_id, client_ip, user_agent to request.state)
from audit.middleware import AuditMiddleware
app.add_middleware(AuditMiddleware)

# ── Durable job runner ───────────────────────────────────────────────────────
# Replaces the old created_at-based watchdog (which failed any job older than
# 2h even while it was healthy). Liveness is now heartbeat based; see
# job_runner.py / job_service.py. JOB_RUNNER_MODE=external lets a separate
# `python job_worker.py` process run scraping instead of the API process.


async def _safepay_reconcile_loop() -> None:
    interval = int(config.SAFEPAY_RECONCILE_INTERVAL_SECONDS)
    while True:
        await asyncio.sleep(interval)
        try:
            counts = await asyncio.to_thread(safepay_checkout.reconcile_open_transactions)
            if counts.get("completed") or counts.get("expired") or counts.get("errors"):
                logging.getLogger(__name__).info("Safepay reconcile: %s", counts)
        except Exception:
            logging.getLogger(__name__).exception("Safepay reconcile loop error")


@app.on_event("startup")
async def _startup_safepay_reconciler():
    if os.getenv("SKIP_DB_INIT", "").strip().lower() in ("1", "true", "t", "yes", "y"):
        return
    if int(config.SAFEPAY_RECONCILE_INTERVAL_SECONDS) > 0:
        asyncio.create_task(_safepay_reconcile_loop())


@app.on_event("startup")
async def _startup_job_runner():
    global _job_runner
    from job_runner import JobRunner, runner_mode

    if os.getenv("SKIP_DB_INIT", "").strip().lower() in ("1", "true", "t", "yes", "y"):
        return
    import job_service

    warning = job_service.refund_policy_warning()
    if warning:
        logging.getLogger(__name__).warning(warning)
    else:
        logging.getLogger(__name__).info("JOB_REFUND_POLICY=%s", job_service.refund_policy())
    mode = runner_mode()
    if mode != "inprocess":
        logging.getLogger(__name__).info("Job runner mode=%s: API will not execute jobs", mode)
        return
    _job_runner = JobRunner(run_job_by_id)
    _job_runner.start()


@app.on_event("shutdown")
async def _shutdown_job_runner():
    if _job_runner is not None:
        await _job_runner.stop()


@app.get("/")
async def root():
    return {"status": "ok", "service": "Google Business Scraper API"}

@app.get("/favicon.ico")
async def favicon():
    return Response(status_code=204)

# ==================== COUNTRY ENDPOINTS ====================

@app.get("/api/countries")
async def get_countries():
    """Get list of available countries."""
    return {"countries": list(_COUNTRY_DATA_FILES.keys())}

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.ALLOWED_ORIGINS,
    allow_origin_regex=config.ALLOWED_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Security
security = HTTPBearer()

# Configure logging
logging.basicConfig(
    level=config.LOG_LEVEL,
    format=config.LOG_FORMAT,
    handlers=[
        logging.FileHandler(config.LOG_FILE),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# Results directory
RESULTS_DIR = config.RESULTS_DIR
os.makedirs(RESULTS_DIR, exist_ok=True)

# ==================== MODELS ====================

class ScrapingStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_BYTES = 72  # bcrypt silently ignores bytes beyond 72


def _check_password_policy(value: str) -> str:
    if len(value) < PASSWORD_MIN_LENGTH:
        raise ValueError(f"Password must be at least {PASSWORD_MIN_LENGTH} characters")
    if len(value.encode("utf-8")) > PASSWORD_MAX_BYTES:
        raise ValueError("Password is too long (max 72 bytes)")
    if not value.strip():
        raise ValueError("Password cannot be blank")
    return value


class UserRegister(BaseModel):
    username: str
    email: EmailStr
    password: str
    phone: Optional[str] = None
    referral_code: Optional[str] = None
    # Optional so app versions that predate these fields can still register.
    full_name: Optional[str] = None
    company: Optional[str] = None
    phone_country: Optional[str] = None   # ISO 3166-1 alpha-2 chosen in the form
    visitor_id: Optional[str] = None      # links the account to its visit history
    session_id: Optional[str] = None
    geo_country: Optional[str] = None     # location the hosting edge gave the app
    geo_city: Optional[str] = None

    @field_validator("password")
    @classmethod
    def _password_policy(cls, v: str) -> str:
        return _check_password_policy(v)

class UserLogin(BaseModel):
    username: str
    password: str

class ForgotPasswordRequest(BaseModel):
    email: EmailStr

class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def _password_policy(cls, v: str) -> str:
        return _check_password_policy(v)


class BulkUserIdsRequest(BaseModel):
    user_ids: List[int]


class AdminUserProfileUpdateRequest(BaseModel):
    username: Optional[str] = None
    email: Optional[EmailStr] = None
    phone: Optional[str] = None
    phone_country: Optional[str] = None
    full_name: Optional[str] = None
    company: Optional[str] = None
    is_admin: Optional[bool] = None
    role: Optional[str] = None  # 'user', 'support', 'admin', 'owner'


class AdminUserSuspendRequest(BaseModel):
    reason: Optional[str] = None

class ScrapingRequest(BaseModel):
    category: str = Field(min_length=1, max_length=120)
    cities_data: List[str] = Field(min_length=1, max_length=500)
    max_results_per_city: int = Field(default=10, ge=1, le=100)
    required_fields: List[RequiredField] = Field(default_factory=list, max_length=4)
    exact_lead_details: bool = False
    idempotency_key: Optional[str] = Field(default=None, max_length=64)
    # "maps" (default) or "meta_ads" (Active Advertisers, admins only).
    source: Literal["maps", "meta_ads"] = "maps"

class ScrapingJob(BaseModel):
    job_id: str
    status: ScrapingStatus
    progress: int = 0
    total_cities: int = 0
    current_city: str = ""
    results: List[Dict] = []
    error: Optional[str] = None
    created_at: str
    completed_at: Optional[str] = None
    logs: List[str] = []

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: dict


class PurchaseRequest(BaseModel):
    package_id: int
    quantity: int = 1
    promo_code: Optional[str] = None
    # Flutter/web clients historically send `payment_provider`; keep both for compatibility.
    provider: str = "safepay"  # Safepay-only for new checkouts
    payment_provider: Optional[str] = None
    idempotency_key: str


class PromoValidateRequest(BaseModel):
    code: str
    package_id: Optional[int] = None
    quantity: int = 1
    subtotal_cents: Optional[int] = None
    applies_to: str = "packages"  # 'packages' or 'all'


class PriceCalcRequest(BaseModel):
    package_id: int
    quantity: int = 1
    promo_code: Optional[str] = None


class SubscribeRequest(BaseModel):
    plan_id: int
    idempotency_key: str


class AddPaymentMethodRequest(BaseModel):
    stripe_payment_method_id: str
    is_default: bool = False


class PricingTierCreateRequest(BaseModel):
    name: str
    min_monthly_credits: int = 0
    max_monthly_credits: Optional[int] = None
    price_per_credit_cents: float
    discount_percentage: float = 0.0
    requires_approval: bool = False
    is_active: bool = True


class PricingTierUpdateRequest(BaseModel):
    name: Optional[str] = None
    min_monthly_credits: Optional[int] = None
    max_monthly_credits: Optional[int] = None
    price_per_credit_cents: Optional[float] = None
    discount_percentage: Optional[float] = None
    requires_approval: Optional[bool] = None
    is_active: Optional[bool] = None


class PromoCreateRequest(BaseModel):
    code: str
    type: str  # percentage_off|fixed_amount_off|bonus_credits
    discount_percentage: float = 0.0
    discount_amount_cents: int = 0
    bonus_credits: int = 0
    max_uses: Optional[int] = None
    max_uses_per_user: int = 1
    min_purchase_cents: int = 0
    valid_from: Optional[str] = None
    valid_until: Optional[str] = None
    applies_to: str = "all"
    is_active: bool = True


class PromoUpdateRequest(BaseModel):
    code: Optional[str] = None
    type: Optional[str] = None
    discount_percentage: Optional[float] = None
    discount_amount_cents: Optional[int] = None
    bonus_credits: Optional[int] = None
    max_uses: Optional[int] = None
    max_uses_per_user: Optional[int] = None
    min_purchase_cents: Optional[int] = None
    valid_from: Optional[str] = None
    valid_until: Optional[str] = None
    applies_to: Optional[str] = None
    is_active: Optional[bool] = None


class CreditPackageCreateRequest(BaseModel):
    name: str
    credits: int
    base_price_cents: int
    display_price_cents: int
    discount_percentage: float = 0.0
    tier_id: Optional[int] = None
    is_active: bool = True
    is_featured: bool = False
    features: Optional[dict] = None


class CreditPackageUpdateRequest(BaseModel):
    name: Optional[str] = None
    credits: Optional[int] = None
    base_price_cents: Optional[int] = None
    display_price_cents: Optional[int] = None
    discount_percentage: Optional[float] = None
    tier_id: Optional[int] = None
    is_active: Optional[bool] = None
    is_featured: Optional[bool] = None
    features: Optional[dict] = None


class SubscriptionPlanCreateRequest(BaseModel):
    name: str
    billing_interval: str  # monthly|yearly
    credits_per_period: int
    base_price_cents: int
    stripe_price_id: Optional[str] = None
    rollover_credits: bool = True
    max_rollover_credits: int = 0
    trial_days: int = 0
    is_active: bool = True
    is_featured: bool = False
    features: Optional[dict] = None


class SubscriptionPlanUpdateRequest(BaseModel):
    name: Optional[str] = None
    billing_interval: Optional[str] = None
    credits_per_period: Optional[int] = None
    base_price_cents: Optional[int] = None
    stripe_price_id: Optional[str] = None
    rollover_credits: Optional[bool] = None
    max_rollover_credits: Optional[int] = None
    trial_days: Optional[int] = None
    is_active: Optional[bool] = None
    is_featured: Optional[bool] = None
    features: Optional[dict] = None

# ==================== AUTHENTICATION ====================

LOGIN_RATE_WINDOW_MINUTES = int(os.getenv("LOGIN_RATE_WINDOW_MINUTES", "10"))
LOGIN_RATE_MAX_ATTEMPTS = int(os.getenv("LOGIN_RATE_MAX_ATTEMPTS", "8"))
LOGIN_RATE_LOCKOUT_MINUTES = int(os.getenv("LOGIN_RATE_LOCKOUT_MINUTES", "10"))


LOGIN_EDGE_MAX_ATTEMPTS = int(os.getenv("LOGIN_EDGE_MAX_ATTEMPTS", "60"))


def _get_edge_ip(request: Request) -> Optional[str]:
    """IP that connected to Cloudflare (set by Cloudflare, not spoofable through
    the tunnel). X-Forwarded-For's first entry is client-controlled when the
    API is called directly, so the per-IP lockout could be bypassed by sending
    a new X-Forwarded-For on every attempt (audit H-6). This second scope uses
    the edge IP with a higher threshold because traffic proxied by Vercel
    shares Vercel's egress IPs."""
    value = (request.headers.get("cf-connecting-ip") or "").strip()
    return value[:64] or None


def _get_client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _get_login_rate_limit_record(cursor, scope: str, identifier: str):
    cursor.execute(
        "SELECT id, window_start, attempts_in_window, locked_until FROM login_rate_limits WHERE scope = ? AND identifier = ?",
        (scope, identifier),
    )
    return cursor.fetchone()


def _upsert_login_rate_limit_record(
    cursor,
    record_id,
    scope: str,
    identifier: str,
    window_start: str,
    attempts_in_window: int,
    locked_until: Optional[str],
    last_attempt_at: Optional[str] = None,
    last_success_at: Optional[str] = None,
):
    if record_id is None:
        cursor.execute(
            """
            INSERT INTO login_rate_limits (
                scope, identifier, window_start, attempts_in_window, locked_until, last_attempt_at, last_success_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                scope,
                identifier,
                window_start,
                attempts_in_window,
                locked_until,
                last_attempt_at,
                last_success_at,
            ),
        )
        return

    cursor.execute(
        """
        UPDATE login_rate_limits
        SET window_start = ?,
            attempts_in_window = ?,
            locked_until = ?,
            last_attempt_at = COALESCE(?, last_attempt_at),
            last_success_at = COALESCE(?, last_success_at)
        WHERE id = ?
        """,
        (
            window_start,
            attempts_in_window,
            locked_until,
            last_attempt_at,
            last_success_at,
            record_id,
        ),
    )


def _enforce_login_rate_limit(conn, scope: str, identifier: str):
    """Raise HTTP 429 when the given identifier is currently locked out."""
    cursor = conn.cursor()
    now = datetime.now()
    window_delta = timedelta(minutes=LOGIN_RATE_WINDOW_MINUTES)

    row = _get_login_rate_limit_record(cursor, scope, identifier)
    if not row:
        _upsert_login_rate_limit_record(
            cursor,
            None,
            scope,
            identifier,
            now.isoformat(),
            0,
            None,
        )
        conn.commit()
        return

    record_id, window_start_raw, attempts, locked_until_raw = row
    try:
        window_start = datetime.fromisoformat(window_start_raw) if window_start_raw else now
    except Exception:
        window_start = now

    locked_until = None
    if locked_until_raw:
        try:
            locked_until = datetime.fromisoformat(locked_until_raw)
        except Exception:
            locked_until = None

    if locked_until and locked_until > now:
        retry_after = max(1, int((locked_until - now).total_seconds()))
        raise HTTPException(
            status_code=429,
            detail="Too many login attempts. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )

    if window_start < now - window_delta:
        _upsert_login_rate_limit_record(
            cursor,
            record_id,
            scope,
            identifier,
            now.isoformat(),
            0,
            None,
        )
        conn.commit()


def _record_login_failure(conn, scope: str, identifier: str, max_attempts: Optional[int] = None) -> bool:
    """
    Record a failed attempt.

    Returns True when the attempt caused a lockout.
    """
    cursor = conn.cursor()
    now = datetime.now()
    window_delta = timedelta(minutes=LOGIN_RATE_WINDOW_MINUTES)
    lock_delta = timedelta(minutes=LOGIN_RATE_LOCKOUT_MINUTES)

    row = _get_login_rate_limit_record(cursor, scope, identifier)
    if row:
        record_id, window_start_raw, attempts, _locked_until_raw = row
        try:
            window_start = datetime.fromisoformat(window_start_raw) if window_start_raw else now
        except Exception:
            window_start = now

        if window_start < now - window_delta:
            attempts = 0
            window_start = now

        attempts = int(attempts or 0) + 1
        locked_until = None
        locked = attempts >= (max_attempts or LOGIN_RATE_MAX_ATTEMPTS)
        if locked:
            locked_until = (now + lock_delta).isoformat()

        _upsert_login_rate_limit_record(
            cursor,
            record_id,
            scope,
            identifier,
            window_start.isoformat(),
            attempts,
            locked_until,
            last_attempt_at=now.isoformat(),
        )
        conn.commit()
        return locked

    attempts = 1
    locked = attempts >= (max_attempts or LOGIN_RATE_MAX_ATTEMPTS)
    locked_until = (now + lock_delta).isoformat() if locked else None
    _upsert_login_rate_limit_record(
        cursor,
        None,
        scope,
        identifier,
        now.isoformat(),
        attempts,
        locked_until,
        last_attempt_at=now.isoformat(),
    )
    conn.commit()
    return locked


def _record_login_success(conn, scope: str, identifier: str):
    cursor = conn.cursor()
    now = datetime.now().isoformat()
    row = _get_login_rate_limit_record(cursor, scope, identifier)
    if not row:
        _upsert_login_rate_limit_record(
            cursor,
            None,
            scope,
            identifier,
            now,
            0,
            None,
            last_success_at=now,
        )
        conn.commit()
        return

    record_id = row[0]
    _upsert_login_rate_limit_record(
        cursor,
        record_id,
        scope,
        identifier,
        now,
        0,
        None,
        last_success_at=now,
    )
    conn.commit()


ROLE_HIERARCHY = {"owner": 3, "admin": 2, "support": 1, "user": 0}
VALID_ROLES = set(ROLE_HIERARCHY.keys())

def _user_role_level(user: dict) -> int:
    return ROLE_HIERARCHY.get(user.get("role", "user"), 0)


def _may_grant_credits_to(cursor, actor: dict, target_id: int) -> bool:
    """Credit grants follow the rank rule: admins credit support/user accounts;
    owners also credit admins and themselves, never another owner."""
    cursor.execute("SELECT role, is_admin FROM users WHERE id = ?", (target_id,))
    row = cursor.fetchone()
    if not row:
        return False
    actor_role = _stored_role(actor.get("role"), actor.get("is_admin"))
    if actor.get("id") == target_id:
        return actor_role == "owner"
    return ROLE_HIERARCHY.get(actor_role, 0) > ROLE_HIERARCHY.get(_stored_role(row[0], row[1]), 0)


def _stored_role(role: object, is_admin: object) -> str:
    """Effective role of a users row (legacy rows may only carry is_admin)."""
    normalized = (str(role).strip().lower() if role else "")
    if normalized in VALID_ROLES:
        return normalized
    return "admin" if bool(is_admin) else "user"


def _require_outranks(actor: dict, target_id: int, target_role: str, action: str) -> None:
    """Staff may only manage accounts ranked strictly below their own role.

    Owners therefore manage admins/support/users, admins manage support/users,
    and nobody can suspend, delete, deny, restore or edit an owner or a peer
    through these endpoints. Self-actions are handled by each endpoint.
    """
    if actor.get("id") == target_id:
        return
    if _user_role_level(actor) <= ROLE_HIERARCHY.get(target_role, 0):
        label = {"owner": "an owner", "admin": "an admin", "support": "a support user"}.get(target_role, "this user")
        raise HTTPException(
            status_code=403,
            detail=f"You can't {action} {label}. Only a higher-ranked account can do that.",
        )


async def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Get current authenticated user"""
    token = credentials.credentials
    payload = decode_access_token(token)

    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials"
        )

    username = payload.get("sub")
    if username is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials"
        )

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT id, username, email, phone, is_approved, is_admin, role, is_suspended, password_changed_at
        FROM users
        WHERE username = ?
        """,
        (username,),
    )
    user = cursor.fetchone()
    conn.close()

    # Tokens issued before the last password change are revoked (audit M-9):
    # a reset must end sessions an attacker may already hold.
    if user is not None and user[8]:
        from job_service import _parse_local
        changed_at = _parse_local(user[8])
        iat = payload.get("iat")
        issued = datetime.utcfromtimestamp(iat) if isinstance(iat, (int, float)) else None
        if changed_at is not None:
            changed_utc = changed_at.astimezone().astimezone(__import__("datetime").timezone.utc).replace(tzinfo=None)
            if issued is None or issued < changed_utc.replace(microsecond=0):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Session expired after a password change. Please sign in again.",
                )

    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found"
        )

    approval_state = _approval_state(user[4])
    if approval_state != APPROVAL_APPROVED:
        detail = "Account pending approval"
        if approval_state == APPROVAL_DENIED:
            detail = "Account denied"
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
    if _is_suspended(user[7]):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account suspended")

    # Derive role: use the role column, fall back to is_admin for backward compat
    role = user[6] if user[6] else ("admin" if bool(user[5]) else "user")

    return {
        "id": user[0],
        "username": user[1],
        "email": user[2],
        "phone": user[3],
        "is_admin": bool(user[5]),
        "is_suspended": False,
        "role": role,
    }


async def get_optional_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(HTTPBearer(auto_error=False)),
) -> Optional[dict]:
    """Return the current user if a valid JWT is provided, otherwise None (anonymous)."""
    if not credentials:
        return None
    try:
        payload = decode_access_token(credentials.credentials)
        if not payload:
            return None
        username = payload.get("sub")
        if not username:
            return None
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, username, role, is_admin, is_approved, is_suspended
            FROM users
            WHERE username = ?
            """,
            (username,),
        )
        row = cursor.fetchone()
        conn.close()
        if not row:
            return None
        if _approval_state(row[4]) != APPROVAL_APPROVED or _is_suspended(row[5]):
            return None
        return {"id": row[0], "username": row[1], "role": row[2] or ("admin" if bool(row[3]) else "user")}
    except Exception:
        return None


async def get_admin_user(current_user: dict = Depends(get_current_user)):
    """Require at least 'support' role for read-only admin access."""
    if _user_role_level(current_user) < ROLE_HIERARCHY["support"] and not current_user.get("is_admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required"
        )
    return current_user


async def get_admin_or_above(current_user: dict = Depends(get_current_user)):
    """Require at least 'admin' role for mutation endpoints."""
    if _user_role_level(current_user) < ROLE_HIERARCHY["admin"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin role required"
        )
    return current_user


async def get_owner_user(current_user: dict = Depends(get_current_user)):
    """Require 'owner' role for destructive/sensitive actions."""
    if _user_role_level(current_user) < ROLE_HIERARCHY["owner"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Owner access required"
        )
    return current_user

# ==================== AUTH ENDPOINTS ====================

@app.post("/api/auth/register", status_code=status.HTTP_201_CREATED)
async def register(user_data: UserRegister, request: Request, background_tasks: BackgroundTasks):
    """Register a new user (can be auto-approved if setting enabled)"""
    conn = get_db()
    cursor = conn.cursor()

    # Check if username exists
    cursor.execute("SELECT id FROM users WHERE username = ?", (user_data.username,))
    if cursor.fetchone():
        conn.close()
        raise HTTPException(status_code=400, detail="Username already exists")

    # Emails are stored lower-cased and compared without regard to case.
    import user_profile
    email_value = user_profile.normalize_email(user_data.email)
    cursor.execute("SELECT id FROM users WHERE LOWER(email) = ?", (email_value,))
    if cursor.fetchone():
        conn.close()
        raise HTTPException(status_code=400, detail="Email already exists")
    if user_profile.is_disposable_email(email_value):
        conn.close()
        raise HTTPException(
            status_code=400,
            detail="Please use a permanent email address. Temporary inboxes can't be used to sign up.",
        )

    # Phone: validated for its country and stored in one international format.
    try:
        # Strict only when the form sent a country (the current form always
        # does). Older app versions send free text: kept as typed, as before.
        phone_info = user_profile.normalize_phone(
            user_data.phone, user_data.phone_country, strict=bool(user_data.phone_country))
    except user_profile.PhoneError as exc:
        conn.close()
        raise HTTPException(status_code=400, detail=str(exc))
    if phone_info["country"]:
        cursor.execute("SELECT id FROM users WHERE phone = ?", (phone_info["phone"],))
        if cursor.fetchone():
            conn.close()
            raise HTTPException(status_code=400, detail="This phone number is already registered")
    full_name_value = user_profile.clean_text(user_data.full_name)
    company_value = user_profile.clean_text(user_data.company)
    signup = user_profile.signup_context(
        request.headers, request.client.host if request.client else None,
        user_data.visitor_id, user_data.session_id,
        {"geo_country": user_data.geo_country, "geo_city": user_data.geo_city},
    )

    # Check if auto-approve is enabled
    auto_approve = get_admin_setting("auto_approve_users", "false") == "true"
    starting_credits = _get_starting_credits()

    # Create user with proper approval status and credits
    password_hash = get_password_hash(user_data.password)
    phone_value = phone_info["phone"]
    created_at = datetime.now().isoformat()
    cursor.execute("""
        INSERT INTO users (username, email, password_hash, phone, is_approved, credit_balance, created_at,
                           full_name, company, phone_country,
                           signup_ip, signup_country, signup_city, signup_device,
                           signup_source, signup_referrer_host, signup_campaign, signup_visitor_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (user_data.username, email_value, password_hash, phone_value,
          1 if auto_approve else 0,
          starting_credits if auto_approve else 0,
          created_at,
          full_name_value, company_value, phone_info["country"],
          signup["signup_ip"], signup["signup_country"], signup["signup_city"], signup["signup_device"],
          signup["signup_source"], signup["signup_referrer_host"], signup["signup_campaign"],
          signup["signup_visitor_id"]))

    conn.commit()
    user_id = cursor.lastrowid
    conn.close()

    # Audit: registration
    from audit import record_audit_event
    record_audit_event(
        "auth.register",
        request_id=request.state.request_id,
        actor_user_id=int(user_id),
        actor_username=user_data.username,
        target_type="user",
        target_id=str(user_id),
        after={"username": user_data.username, "email": email_value, "auto_approved": auto_approve,
               "phone_country": phone_info["country"], "signup_country": signup["signup_country"],
               "signup_source": signup["signup_source"]},
        ip_address=request.state.client_ip,
        user_agent=request.state.user_agent,
    )

    # Optional referral capture
    try:
        from promotions.referral_service import ReferralService
        if user_data.referral_code:
            ReferralService().record_referral_signup(
                referred_user_id=int(user_id),
                referral_code=user_data.referral_code,
            )
    except Exception:
        pass

    if auto_approve:
        # Mark approval metadata + record starting credits in ledger (best effort).
        try:
            conn2 = get_db()
            cursor2 = conn2.cursor()
            cursor2.execute(
                "UPDATE users SET approved_at = ?, approved_by = NULL WHERE id = ?",
                (created_at, user_id),
            )
            conn2.commit()
            conn2.close()
        except Exception:
            pass

        try:
            from promotions.referral_service import ReferralService
            ReferralService().ensure_user_referral_code(int(user_id))
        except Exception:
            pass

        try:
            record_credit_transaction(
                user_id=int(user_id),
                amount=starting_credits,
                balance_after=starting_credits,
                transaction_type="credit",
                reason="Starting credits on auto-approval",
                created_by=None,
            )
        except Exception:
            pass
    else:
        # Notify admins of new pending signup (best effort).
        try:
            if get_admin_setting("admin_notification_on_signup", "true") == "true":
                from notifications.email_service import send_admin_new_signup_email

                recipients: List[str] = []
                try:
                    configured = getattr(config, "ADMIN_NOTIFICATION_EMAILS", None) or []
                    recipients = [e for e in configured if isinstance(e, str) and e.strip()]
                except Exception:
                    recipients = []

                if not recipients:
                    conn3 = get_db()
                    cursor3 = conn3.cursor()
                    cursor3.execute(
                        "SELECT email FROM users WHERE is_admin = 1 AND is_approved = 1 AND email IS NOT NULL AND TRIM(email) != ''"
                    )
                    recipients = [r[0] for r in (cursor3.fetchall() or []) if r and r[0]]
                    conn3.close()

                for to_email in recipients:
                    background_tasks.add_task(
                        send_admin_new_signup_email,
                        to_email=to_email,
                        username=user_data.username,
                        user_email=user_data.email,
                        created_at_iso=created_at,
                    )
        except Exception:
            pass

    # Send appropriate email
    try:
        if auto_approve:
            # Send welcome email to auto-approved user
            if get_admin_setting("send_welcome_email", "true") == "true":
                from notifications.email_service import send_welcome_email
                background_tasks.add_task(
                    send_welcome_email,
                    to_email=user_data.email,
                    username=user_data.username,
                    email=user_data.email,
                    starting_credits=starting_credits,
                )
            return {"message": "Registration successful! You can now log in."}
        else:
            return {"message": "Registration successful. Please wait for admin approval."}
    except Exception as e:
        logging.error(f"Error sending welcome email: {e}")
        if auto_approve:
            return {"message": "Registration successful! You can now log in."}
        else:
            return {"message": "Registration successful. Please wait for admin approval."}

@app.post("/api/auth/login", response_model=TokenResponse)
async def login(credentials: UserLogin, request: Request):
    """Login and get access token"""
    ip = _get_client_ip(request)
    edge_ip = _get_edge_ip(request)
    identifier_username = (credentials.username or "").strip().lower()

    conn = get_db()
    cursor = conn.cursor()

    try:
        _enforce_login_rate_limit(conn, "ip", ip)
        if edge_ip:
            _enforce_login_rate_limit(conn, "edge", edge_ip)
        if identifier_username:
            _enforce_login_rate_limit(conn, "username", identifier_username)

        # Allow users to sign in with either their username or their email
        cursor.execute(
            """
            SELECT id, username, email, phone, password_hash, is_approved, is_admin, role, is_suspended
            FROM users
            WHERE username = ? OR LOWER(email) = ?
            """,
            (credentials.username, (credentials.username or "").strip().lower()),
        )
        user = cursor.fetchone()

        if not user or not verify_password(credentials.password, user[4]):
            locked_ip = _record_login_failure(conn, "ip", ip)
            if edge_ip:
                _record_login_failure(conn, "edge", edge_ip, max_attempts=LOGIN_EDGE_MAX_ATTEMPTS)
            locked_user = False
            if identifier_username:
                locked_user = _record_login_failure(conn, "username", identifier_username)

            # Audit: failed login
            from audit import record_audit_event
            record_audit_event(
                "auth.login",
                request_id=request.state.request_id,
                actor_username=credentials.username,
                target_type="user",
                status="failure",
                failure_reason="Invalid credentials",
                ip_address=request.state.client_ip,
                user_agent=request.state.user_agent,
            )

            if locked_ip or locked_user:
                raise HTTPException(
                    status_code=429,
                    detail="Too many login attempts. Please try again later.",
                )

            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect username or password"
            )

        approval_state = _approval_state(user[5])
        if approval_state != APPROVAL_APPROVED:
            detail = "Account pending approval"
            if approval_state == APPROVAL_DENIED:
                detail = "Account denied"
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
        if _is_suspended(user[8]):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account suspended")

        _record_login_success(conn, "ip", ip)
        if identifier_username:
            _record_login_success(conn, "username", identifier_username)

        cursor.execute("UPDATE users SET last_login = ? WHERE id = ?", (datetime.now().isoformat(), user[0]))
        conn.commit()
    finally:
        conn.close()

    # Audit: successful login
    from audit import record_audit_event
    record_audit_event(
        "auth.login",
        request_id=request.state.request_id,
        actor_user_id=user[0],
        actor_username=user[1],
        target_type="user",
        target_id=str(user[0]),
        ip_address=request.state.client_ip,
        user_agent=request.state.user_agent,
    )

    # Create token
    access_token = create_access_token(data={"sub": user[1]})

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user": {
            "id": user[0],
            "username": user[1],
            "email": user[2],
            "phone": user[3],
            "is_admin": bool(user[6]),
            "is_suspended": False,
            "role": user[7] if user[7] else ("admin" if bool(user[6]) else "user"),
        }
    }

@app.get("/api/auth/me")
async def get_current_user_info(current_user: dict = Depends(get_current_user)):
    """Get current user information"""
    return current_user

@app.post("/api/auth/forgot-password")
async def forgot_password(request: ForgotPasswordRequest):
    """Request password reset token"""
    if not config.SMTP_USER or not config.SMTP_PASSWORD or config.SMTP_USER.startswith("your_") or config.SMTP_PASSWORD.startswith("your_"):
        raise HTTPException(status_code=503, detail="Password reset email is unavailable")
    conn = get_db()
    cursor = conn.cursor()

    # Check if email exists
    cursor.execute("SELECT id, username FROM users WHERE email = ?", (request.email,))
    user = cursor.fetchone()

    # Always return success message (security best practice - don't reveal if email exists)
    if not user:
        conn.close()
        return {"message": "If that email is registered, a password reset link has been sent."}

    user_id = user[0]

    # Generate secure random token
    reset_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(reset_token.encode()).hexdigest()

    # Token expires in 24 hours
    expires_at = (datetime.now() + timedelta(hours=24)).isoformat()

    # Store token in database
    cursor.execute("""
        INSERT INTO password_reset_tokens (user_id, token_hash, expires_at, created_at)
        VALUES (?, ?, ?, ?)
    """, (user_id, token_hash, expires_at, datetime.now().isoformat()))
    conn.commit()
    conn.close()

    from notifications.email_service import send_email

    reset_url = f"{config.FRONTEND_URL}/reset-password/{reset_token}"
    try:
        await asyncio.to_thread(
            send_email,
            to_email=request.email,
            subject="Reset your Infinity Leads password",
            html_body=f'<p>Use this link to reset your password:</p><p><a href="{reset_url}">Reset password</a></p>',
        )
    except Exception:
        logging.getLogger(__name__).exception("Password reset email failed")
        raise HTTPException(status_code=503, detail="Password reset email is unavailable")

    return {"message": "If that email is registered, a password reset link has been sent."}

@app.get("/api/auth/verify-reset-token/{token}")
async def verify_reset_token(token: str):
    """Verify if reset token is valid"""
    token_hash = hashlib.sha256(token.encode()).hexdigest()

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT rt.id, rt.user_id, rt.expires_at, rt.used, u.email
        FROM password_reset_tokens rt
        JOIN users u ON rt.user_id = u.id
        WHERE rt.token_hash = ?
    """, (token_hash,))

    token_data = cursor.fetchone()
    conn.close()

    if not token_data:
        raise HTTPException(status_code=400, detail="Invalid reset token")

    token_id, user_id, expires_at, used, email = token_data

    if used:
        raise HTTPException(status_code=400, detail="Reset token has already been used")

    if datetime.fromisoformat(expires_at) < datetime.now():
        raise HTTPException(status_code=400, detail="Reset token has expired")

    return {"valid": True, "email": email}

@app.post("/api/auth/reset-password")
async def reset_password(request: ResetPasswordRequest):
    """Reset password using token"""
    token_hash = hashlib.sha256(request.token.encode()).hexdigest()

    conn = get_db()
    cursor = conn.cursor()

    # Verify token
    cursor.execute("""
        SELECT id, user_id, expires_at, used
        FROM password_reset_tokens
        WHERE token_hash = ?
    """, (token_hash,))

    token_data = cursor.fetchone()

    if not token_data:
        conn.close()
        raise HTTPException(status_code=400, detail="Invalid reset token")

    token_id, user_id, expires_at, used = token_data

    if used:
        conn.close()
        raise HTTPException(status_code=400, detail="Reset token has already been used")

    if datetime.fromisoformat(expires_at) < datetime.now():
        conn.close()
        raise HTTPException(status_code=400, detail="Reset token has expired")

    # Update password
    new_password_hash = get_password_hash(request.new_password)
    cursor.execute(
        "UPDATE users SET password_hash = ?, password_changed_at = ? WHERE id = ?",
        (new_password_hash, datetime.now().isoformat(), user_id),
    )

    # Mark token as used
    cursor.execute("UPDATE password_reset_tokens SET used = 1, used_at = ? WHERE id = ?",
                   (datetime.now().isoformat(), token_id))

    conn.commit()
    conn.close()

    return {"message": "Password reset successful"}


# /internal/debug_users removed (CLAUDE_DEEP_AUDIT C-1): use GET /api/admin/users.

def _countries_differ(phone_country, signup_country) -> bool:
    import user_profile
    return user_profile.countries_differ(phone_country, signup_country)


@app.get("/api/admin/users")
async def get_all_users(admin: dict = Depends(get_admin_user)):
    """Get all users (admin only)"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, username, email, phone, is_approved, is_admin, credit_balance, created_at, last_login,
               approved_at, approved_by, denied_at, denied_by, denied_reason, role,
               is_suspended, suspended_at, suspended_by, suspension_reason,
               full_name, company, phone_country,
               signup_ip, signup_country, signup_city, signup_device,
               signup_source, signup_referrer_host, signup_campaign, signup_visitor_id
        FROM users ORDER BY created_at DESC
    """)
    users = cursor.fetchall()
    conn.close()

    return {
        "users": [
            {
                "id": u[0],
                "username": u[1],
                "email": u[2],
                "phone": u[3],
                "approval_status": _approval_state(u[4]),
                "approval_state": _approval_state_label(u[4]),
                "account_state": _account_state_label(u[4], u[15]),
                "is_approved": _approval_state(u[4]) == APPROVAL_APPROVED,
                "is_denied": _approval_state(u[4]) == APPROVAL_DENIED,
                "is_admin": bool(u[5]),
                "credit_balance": u[6] or 0,
                "created_at": u[7],
                "last_login": u[8],
                "approved_at": u[9],
                "approved_by": u[10],
                "denied_at": u[11],
                "denied_by": u[12],
                "denied_reason": u[13],
                "role": u[14] or ("admin" if bool(u[5]) else "user"),
                "is_suspended": _is_suspended(u[15]),
                "suspended_at": u[16],
                "suspended_by": u[17],
                "suspension_reason": u[18],
                "full_name": u[19],
                "company": u[20],
                "phone_country": u[21],
                "signup_ip": u[22],
                "signup_country": u[23],
                "signup_city": u[24],
                "signup_device": u[25],
                "signup_source": u[26],
                "signup_referrer_host": u[27],
                "signup_campaign": u[28],
                "signup_visitor_id": u[29],
                # Phone says one country, the sign-up IP another: worth a look.
                "country_mismatch": _countries_differ(u[21], u[23]),
            }
            for u in users
        ]
    }


@app.put("/api/admin/users/{user_id}")
async def update_user_profile(
    user_id: int,
    profile_data: AdminUserProfileUpdateRequest,
    request: Request,
    admin: dict = Depends(get_admin_or_above),
):
    """Update profile fields (username, email, phone) — never the role.

    Role changes go through ``PUT /api/admin/users/{id}/role`` (owner only).
    ``role`` / ``is_admin`` are still accepted here for older clients, but only
    when they match the stored value (no-op); a differing value is refused so a
    profile save can never silently promote or demote anyone.
    """
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute(
        "SELECT id, username, email, phone, is_admin, role FROM users WHERE id = ?",
        (user_id,),
    )
    existing = cursor.fetchone()
    if not existing:
        conn.close()
        raise HTTPException(status_code=404, detail="User not found")

    target_role = _stored_role(existing[5], existing[4])
    try:
        _require_outranks(admin, user_id, target_role, "edit the profile of")
    except HTTPException:
        conn.close()
        raise

    role_requested = profile_data.role is not None and profile_data.role.strip().lower() != target_role
    admin_flag_requested = (
        profile_data.is_admin is not None
        and bool(profile_data.is_admin) != bool(existing[4])
        and bool(profile_data.is_admin) != (target_role in ("admin", "owner"))
    )
    if role_requested or admin_flag_requested:
        conn.close()
        raise HTTPException(
            status_code=409,
            detail="Profile edits can't change a role. Use the Change role action (owner only).",
        )

    before_state = {
        "username": existing[1],
        "email": existing[2],
        "phone": existing[3],
        "role": target_role,
    }

    update_fields: List[str] = []
    params: List[object] = []

    if profile_data.username is not None:
        username = profile_data.username.strip()
        if len(username) < 3:
            conn.close()
            raise HTTPException(status_code=400, detail="Username must be at least 3 characters")
        cursor.execute(
            "SELECT id FROM users WHERE username = ? AND id != ?",
            (username, user_id),
        )
        if cursor.fetchone():
            conn.close()
            raise HTTPException(status_code=400, detail="Username already exists")
        update_fields.append("username = ?")
        params.append(username)

    if profile_data.email is not None:
        email = str(profile_data.email).strip().lower()
        cursor.execute(
            "SELECT id FROM users WHERE email = ? AND id != ?",
            (email, user_id),
        )
        if cursor.fetchone():
            conn.close()
            raise HTTPException(status_code=400, detail="Email already exists")
        update_fields.append("email = ?")
        params.append(email)

    # Only a phone that is actually being changed is validated: re-saving a
    # profile must never be refused because of a number stored long ago.
    phone_changed = profile_data.phone is not None and (
        profile_data.phone.strip() != (existing[3] or "").strip() or bool(profile_data.phone_country)
    )
    if phone_changed:
        import user_profile
        try:
            info = user_profile.normalize_phone(
                profile_data.phone, profile_data.phone_country, strict=bool(profile_data.phone_country))
        except user_profile.PhoneError as exc:
            conn.close()
            raise HTTPException(status_code=400, detail=str(exc))
        update_fields.append("phone = ?")
        params.append(info["phone"])
        update_fields.append("phone_country = ?")
        params.append(info["country"])

    if profile_data.full_name is not None:
        import user_profile
        update_fields.append("full_name = ?")
        params.append(user_profile.clean_text(profile_data.full_name))

    if profile_data.company is not None:
        import user_profile
        update_fields.append("company = ?")
        params.append(user_profile.clean_text(profile_data.company))

    if not update_fields:
        conn.close()
        raise HTTPException(status_code=400, detail="No profile fields to update")

    params.append(user_id)
    cursor.execute(
        f"UPDATE users SET {', '.join(update_fields)} WHERE id = ?",
        tuple(params),
    )
    conn.commit()
    conn.close()

    after_state = {
        k: v for k, v in profile_data.model_dump(exclude_unset=True).items()
        if k in ("username", "email", "phone", "phone_country", "full_name", "company")
    }

    record_audit_event(
        "admin.user.update",
        request_id=getattr(request.state, "request_id", None),
        actor_user_id=admin["id"],
        actor_username=admin["username"],
        target_type="user",
        target_id=str(user_id),
        before=before_state,
        after=after_state,
        ip_address=getattr(request.state, "client_ip", None),
        user_agent=getattr(request.state, "user_agent", None),
    )

    return {"ok": True}


class AdminUserRoleChangeRequest(BaseModel):
    role: str
    reason: Optional[str] = None


@app.put("/api/admin/users/{user_id}/role")
async def change_user_role(
    user_id: int,
    role_change: AdminUserRoleChangeRequest,
    request: Request,
    admin: dict = Depends(get_owner_user),
):
    """Explicit, audited role change (owner only).

    Owners cannot change their own role or another owner's role here, and the
    last admin/owner can never be demoted.
    """
    new_role = (role_change.role or "").strip().lower()
    if new_role not in VALID_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role. Must be one of: {', '.join(sorted(VALID_ROLES))}")
    if admin["id"] == user_id:
        raise HTTPException(status_code=400, detail="You can't change your own role")

    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id, username, is_admin, role FROM users WHERE id = ?", (user_id,))
        existing = cursor.fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="User not found")
        current_role = _stored_role(existing[3], existing[2])
        _require_outranks(admin, user_id, current_role, "change the role of")
        if new_role == current_role:
            return {"ok": True, "role": current_role, "changed": False}
        if (
            ROLE_HIERARCHY[current_role] >= ROLE_HIERARCHY["admin"]
            and ROLE_HIERARCHY[new_role] < ROLE_HIERARCHY["admin"]
            and _would_remove_last_admin_owner(cursor, current_role, existing[2])
        ):
            raise HTTPException(status_code=400, detail="Cannot remove the last admin/owner")
        cursor.execute(
            "UPDATE users SET role = ?, is_admin = ? WHERE id = ?",
            (new_role, 1 if new_role in ("admin", "owner") else 0, user_id),  # support is read-only (audit C-4)
        )
        conn.commit()
    finally:
        conn.close()

    record_audit_event(
        "admin.user.role_change",
        request_id=getattr(request.state, "request_id", None),
        actor_user_id=admin["id"],
        actor_username=admin["username"],
        target_type="user",
        target_id=str(user_id),
        before={"role": current_role},
        after={"role": new_role, "reason": (role_change.reason or None)},
        ip_address=getattr(request.state, "client_ip", None),
        user_agent=getattr(request.state, "user_agent", None),
    )
    return {"ok": True, "role": new_role, "changed": True}

@app.post("/api/admin/users/{user_id}/approve")
async def approve_user(
    user_id: int,
    request: Request,
    background_tasks: BackgroundTasks,
    admin: dict = Depends(get_admin_or_above),
):
    """Approve a user and grant starting credits (admin only)"""
    conn = get_db()
    cursor = conn.cursor()

    # Check if user exists and is not already approved
    cursor.execute("SELECT is_approved, credit_balance, email, username FROM users WHERE id = ?", (user_id,))
    user = cursor.fetchone()
    if not user:
        conn.close()
        raise HTTPException(status_code=404, detail="User not found")

    approval_state = _approval_state(user[0])
    if approval_state == APPROVAL_APPROVED:
        conn.close()
        return {"message": "User already approved"}
    if approval_state == APPROVAL_DENIED:
        conn.close()
        raise HTTPException(status_code=400, detail="User is denied. Restore the user before approving.")

    user_email = user[2]
    username = user[3]
    current_balance = int(user[1] or 0)
    starting_credits = _get_starting_credits()
    new_balance = current_balance + starting_credits
    now = datetime.now().isoformat()

    # Approve user and grant starting credits
    cursor.execute("""
        UPDATE users
        SET is_approved = 1,
            credit_balance = ?,
            credit_updated_at = ?,
            approved_at = ?,
            approved_by = ?,
            denied_at = NULL,
            denied_by = NULL,
            denied_reason = NULL
        WHERE id = ?
    """, (new_balance, now, now, admin["id"], user_id))
    conn.commit()
    conn.close()

    # Ensure user has a referral code for sharing
    try:
        from promotions.referral_service import ReferralService
        ReferralService().ensure_user_referral_code(user_id)
    except Exception:
        pass

    # Record the credit grant in ledger
    record_credit_transaction(
        user_id=user_id,
        amount=starting_credits,
        balance_after=new_balance,
        transaction_type="credit",
        reason="Starting credits on account approval",
        created_by=admin["id"]
    )

    # Send approval email if enabled
    try:
        if get_admin_setting("send_approval_email", "true") == "true" and user_email:
            from notifications.email_service import send_approval_email
            background_tasks.add_task(
                send_approval_email,
                to_email=user_email,
                username=username,
                starting_credits=starting_credits,
            )
    except Exception as e:
        logging.error(f"Error sending approval email: {e}")

    record_audit_event(
        "admin.user.approve",
        request_id=getattr(request.state, "request_id", None),
        actor_user_id=admin["id"],
        actor_username=admin["username"],
        target_type="user",
        target_id=str(user_id),
        before={"is_approved": approval_state},
        after={"is_approved": 1},
        ip_address=getattr(request.state, "client_ip", None),
        user_agent=getattr(request.state, "user_agent", None),
    )

    return {"message": f"User approved successfully with {starting_credits} starting credits"}


@app.post("/api/admin/users/bulk-approve")
async def bulk_approve_users(
    payload: BulkUserIdsRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    admin: dict = Depends(get_admin_or_above),
):
    """Bulk-approve users (admin only)."""
    user_ids = sorted({int(u) for u in (payload.user_ids or []) if int(u) > 0})
    if not user_ids:
        return {"approved": 0, "skipped": 0, "not_found": 0, "user_ids": []}

    conn = get_db()
    cursor = conn.cursor()
    now = datetime.now().isoformat()
    starting_credits = _get_starting_credits()

    approved_ids: List[int] = []
    skipped_ids: List[int] = []
    not_found_ids: List[int] = []
    approved_infos: List[Tuple[int, Optional[str], Optional[str], int]] = []

    try:
        for user_id in user_ids:
            cursor.execute("SELECT is_approved, credit_balance, email, username FROM users WHERE id = ?", (user_id,))
            row = cursor.fetchone()
            if not row:
                not_found_ids.append(user_id)
                continue

            state = _approval_state(row[0])
            if state != APPROVAL_PENDING:
                skipped_ids.append(user_id)
                continue

            current_balance = int(row[1] or 0)
            new_balance = current_balance + starting_credits

            cursor.execute(
                """
                UPDATE users
                SET is_approved = 1,
                    credit_balance = ?,
                    credit_updated_at = ?,
                    approved_at = ?,
                    approved_by = ?,
                    denied_at = NULL,
                    denied_by = NULL,
                    denied_reason = NULL
                WHERE id = ?
                """,
                (new_balance, now, now, admin["id"], user_id),
            )
            approved_ids.append(user_id)
            approved_infos.append((user_id, row[2], row[3], new_balance))

        conn.commit()
    finally:
        conn.close()

    # Best-effort post-approval steps (ledger + referral code)
    for user_id, user_email, username, new_balance in approved_infos:
        try:
            from promotions.referral_service import ReferralService
            ReferralService().ensure_user_referral_code(user_id)
        except Exception:
            pass

        try:
            record_credit_transaction(
                user_id=user_id,
                amount=starting_credits,
                balance_after=new_balance,
                transaction_type="credit",
                reason="Starting credits on account approval (bulk)",
                created_by=admin["id"],
            )
        except Exception:
            pass

        try:
            if get_admin_setting("send_approval_email", "true") == "true" and user_email and username:
                from notifications.email_service import send_approval_email
                background_tasks.add_task(
                    send_approval_email,
                    to_email=user_email,
                    username=username,
                    starting_credits=starting_credits,
                )
        except Exception:
            pass

    record_audit_event(
        "admin.user.bulk_approve",
        request_id=getattr(request.state, "request_id", None),
        actor_user_id=admin["id"],
        actor_username=admin["username"],
        target_type="user",
        ip_address=getattr(request.state, "client_ip", None),
        user_agent=getattr(request.state, "user_agent", None),
        metadata={"user_ids": approved_ids},
    )

    return {
        "approved": len(approved_ids),
        "skipped": len(skipped_ids),
        "not_found": len(not_found_ids),
        "user_ids": approved_ids,
    }

@app.post("/api/admin/users/{user_id}/deny")
async def deny_user(
    user_id: int,
    request: Request,
    background_tasks: BackgroundTasks,
    admin_note: Optional[str] = None,
    admin: dict = Depends(get_admin_or_above),
):
    """Deny/reject a user registration (admin only)"""
    conn = get_db()
    cursor = conn.cursor()

    # Check if user exists and is not approved
    cursor.execute("SELECT is_approved, email, username, role, is_admin FROM users WHERE id = ?", (user_id,))
    user = cursor.fetchone()
    if not user:
        conn.close()
        raise HTTPException(status_code=404, detail="User not found")
    if admin["id"] == user_id:
        conn.close()
        raise HTTPException(status_code=400, detail="You cannot deny your own account")
    try:
        _require_outranks(admin, user_id, _stored_role(user[3], user[4]), "deny")
    except HTTPException:
        conn.close()
        raise

    approval_state = _approval_state(user[0])
    if approval_state == APPROVAL_APPROVED:
        conn.close()
        raise HTTPException(status_code=400, detail="User is already approved")
    if approval_state == APPROVAL_DENIED:
        conn.close()
        return {"message": "User is already denied"}

    user_email = user[1]
    username = user[2]

    # Delete or mark as denied (we'll mark them with is_denied flag, or delete)
    # For now, let's soft delete by setting is_approved to -1 (denied state)
    cursor.execute("""
        UPDATE users
        SET is_approved = -1,
            denied_at = ?,
            denied_by = ?,
            denied_reason = ?,
            approved_at = NULL,
            approved_by = NULL
        WHERE id = ?
    """, (datetime.now().isoformat(), admin["id"], (admin_note or None), user_id))
    conn.commit()
    conn.close()

    # Send rejection email if enabled
    try:
        if get_admin_setting("send_rejection_email", "true") == "true" and user_email:
            from notifications.email_service import send_rejection_email
            background_tasks.add_task(
                send_rejection_email,
                to_email=user_email,
                username=username,
                admin_note=admin_note,
            )
    except Exception as e:
        logging.error(f"Error sending rejection email: {e}")

    record_audit_event(
        "admin.user.deny",
        request_id=getattr(request.state, "request_id", None),
        actor_user_id=admin["id"],
        actor_username=admin["username"],
        target_type="user",
        target_id=str(user_id),
        before={"is_approved": approval_state},
        after={"is_approved": -1},
        ip_address=getattr(request.state, "client_ip", None),
        user_agent=getattr(request.state, "user_agent", None),
    )

    return {"message": "User registration denied"}


@app.post("/api/admin/users/{user_id}/suspend")
async def suspend_user(
    user_id: int,
    request: Request,
    payload: Optional[AdminUserSuspendRequest] = Body(default=None),
    admin: dict = Depends(get_admin_or_above),
):
    """Suspend an approved user account (admin only)."""
    if admin["id"] == user_id:
        raise HTTPException(status_code=400, detail="You cannot suspend your own account")

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT username, email, is_approved, is_admin, role, is_suspended
        FROM users
        WHERE id = ?
        """,
        (user_id,),
    )
    user = cursor.fetchone()
    if not user:
        conn.close()
        raise HTTPException(status_code=404, detail="User not found")
    try:
        _require_outranks(admin, user_id, _stored_role(user[4], user[3]), "suspend")
    except HTTPException:
        conn.close()
        raise

    approval_state = _approval_state(user[2])
    if approval_state != APPROVAL_APPROVED:
        conn.close()
        raise HTTPException(status_code=400, detail="Only approved users can be suspended")
    if _is_suspended(user[5]):
        conn.close()
        return {"message": "User already suspended"}
    if _would_remove_last_admin_owner(cursor, user[4], user[3]):
        conn.close()
        raise HTTPException(status_code=400, detail="Cannot suspend the last admin/owner")

    reason = (payload.reason.strip() if payload and payload.reason else None)
    now = datetime.now().isoformat()
    cursor.execute(
        """
        UPDATE users
        SET is_suspended = 1,
            suspended_at = ?,
            suspended_by = ?,
            suspension_reason = ?
        WHERE id = ?
        """,
        (now, admin["id"], reason, user_id),
    )
    conn.commit()
    conn.close()

    record_audit_event(
        "admin.user.suspend",
        request_id=getattr(request.state, "request_id", None),
        actor_user_id=admin["id"],
        actor_username=admin["username"],
        target_type="user",
        target_id=str(user_id),
        before={"is_suspended": False},
        after={"is_suspended": True, "reason": reason},
        ip_address=getattr(request.state, "client_ip", None),
        user_agent=getattr(request.state, "user_agent", None),
    )

    return {"message": "User suspended successfully"}


@app.post("/api/admin/users/{user_id}/restore")
async def restore_user(user_id: int, request: Request, admin: dict = Depends(get_admin_or_above)):
    """Restore a denied user back to pending status (admin only)."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT is_approved, role, is_admin FROM users WHERE id = ?", (user_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="User not found")
    try:
        _require_outranks(admin, user_id, _stored_role(row[1], row[2]), "restore")
    except HTTPException:
        conn.close()
        raise

    state = _approval_state(row[0])
    if state != APPROVAL_DENIED:
        conn.close()
        raise HTTPException(status_code=400, detail="User is not denied")

    cursor.execute(
        """
        UPDATE users
        SET is_approved = 0,
            denied_at = NULL,
            denied_by = NULL,
            denied_reason = NULL
        WHERE id = ?
        """,
        (user_id,),
    )
    conn.commit()
    conn.close()
    record_audit_event(
        "admin.user.restore",
        request_id=getattr(request.state, "request_id", None),
        actor_user_id=admin["id"],
        actor_username=admin["username"],
        target_type="user",
        target_id=str(user_id),
        before={"is_approved": APPROVAL_DENIED},
        after={"is_approved": 0},
        ip_address=getattr(request.state, "client_ip", None),
        user_agent=getattr(request.state, "user_agent", None),
    )

    return {"message": "User restored to pending approval"}


@app.post("/api/admin/users/{user_id}/unsuspend")
async def unsuspend_user(user_id: int, request: Request, admin: dict = Depends(get_admin_or_above)):
    """Restore a suspended user account (admin only)."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT is_suspended, role, is_admin FROM users WHERE id = ?", (user_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="User not found")
    if admin["id"] == user_id:
        conn.close()
        raise HTTPException(status_code=400, detail="You cannot unsuspend your own account")
    try:
        _require_outranks(admin, user_id, _stored_role(row[1], row[2]), "unsuspend")
    except HTTPException:
        conn.close()
        raise

    if not _is_suspended(row[0]):
        conn.close()
        raise HTTPException(status_code=400, detail="User is not suspended")

    cursor.execute(
        """
        UPDATE users
        SET is_suspended = 0,
            suspended_at = NULL,
            suspended_by = NULL,
            suspension_reason = NULL
        WHERE id = ?
        """,
        (user_id,),
    )
    conn.commit()
    conn.close()
    record_audit_event(
        "admin.user.unsuspend",
        request_id=getattr(request.state, "request_id", None),
        actor_user_id=admin["id"],
        actor_username=admin["username"],
        target_type="user",
        target_id=str(user_id),
        before={"is_suspended": True},
        after={"is_suspended": False},
        ip_address=getattr(request.state, "client_ip", None),
        user_agent=getattr(request.state, "user_agent", None),
    )

    return {"message": "User restored successfully"}


@app.delete("/api/admin/users/{user_id}")
async def delete_user(user_id: int, request: Request, admin: dict = Depends(get_owner_user)):
    """Permanently delete a user after suspension/denial (owner only)."""
    if admin["id"] == user_id:
        raise HTTPException(status_code=400, detail="You cannot delete your own account")

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT id, username, email, is_admin, role, is_approved, is_suspended
        FROM users
        WHERE id = ?
        """,
        (user_id,),
    )
    existing = cursor.fetchone()
    if not existing:
        conn.close()
        raise HTTPException(status_code=404, detail="User not found")
    try:
        _require_outranks(admin, user_id, _stored_role(existing[4], existing[3]), "delete")
    except HTTPException:
        conn.close()
        raise

    approval_state = _approval_state(existing[5])
    is_suspended = _is_suspended(existing[6])
    if approval_state == APPROVAL_APPROVED and not is_suspended:
        conn.close()
        raise HTTPException(status_code=400, detail="Suspend the user before deleting.")
    if _would_remove_last_admin_owner(cursor, existing[4], existing[3]):
        conn.close()
        raise HTTPException(status_code=400, detail="Cannot delete the last admin/owner")

    before_state = {
        "id": existing[0],
        "username": existing[1],
        "email": existing[2],
        "is_admin": bool(existing[3]),
        "role": existing[4] or ("admin" if bool(existing[3]) else "user"),
        "account_state": _account_state_label(existing[5], existing[6]),
    }

    cursor.execute("DELETE FROM users WHERE id = ?", (user_id,))
    conn.commit()
    conn.close()

    record_audit_event(
        "admin.user.delete",
        request_id=getattr(request.state, "request_id", None),
        actor_user_id=admin["id"],
        actor_username=admin["username"],
        target_type="user",
        target_id=str(user_id),
        before=before_state,
        ip_address=getattr(request.state, "client_ip", None),
        user_agent=getattr(request.state, "user_agent", None),
    )

    return {"message": "User deleted successfully"}

@app.get("/api/admin/stats")
async def get_admin_stats(admin: dict = Depends(get_admin_user)):
    """Get admin dashboard statistics"""
    conn = get_db()
    cursor = conn.cursor()

    # Total users
    cursor.execute("SELECT COUNT(*) FROM users")
    total_users = cursor.fetchone()[0]

    # Approved users
    cursor.execute("SELECT COUNT(*) FROM users WHERE is_approved = 1 AND COALESCE(is_suspended, 0) = 0")
    approved_users = cursor.fetchone()[0]

    # Pending users
    cursor.execute("SELECT COUNT(*) FROM users WHERE is_approved = 0")
    pending_users = cursor.fetchone()[0]

    # Suspended users
    cursor.execute("SELECT COUNT(*) FROM users WHERE COALESCE(is_suspended, 0) = 1")
    suspended_users = cursor.fetchone()[0]

    # Total jobs
    cursor.execute("SELECT COUNT(*) FROM jobs")
    total_jobs = cursor.fetchone()[0]

    # Completed jobs
    cursor.execute("SELECT COUNT(*) FROM jobs WHERE status = 'completed'")
    completed_jobs = cursor.fetchone()[0]

    # Total results
    cursor.execute("SELECT COUNT(*) FROM results")
    total_results = cursor.fetchone()[0]

    # Total credits in circulation
    cursor.execute("SELECT SUM(credit_balance) FROM users")
    total_credits = cursor.fetchone()[0] or 0

    # Pending credit requests
    cursor.execute("SELECT COUNT(*) FROM credit_requests WHERE status = 'pending'")
    pending_credit_requests = cursor.fetchone()[0]

    # Recent jobs
    cursor.execute("""
        SELECT j.job_id, j.category, j.status, j.created_at, u.username
        FROM jobs j
        JOIN users u ON j.user_id = u.id
        ORDER BY j.created_at DESC
        LIMIT 10
    """)
    recent_jobs = [
        {
            "job_id": j[0],
            "category": j[1],
            "status": j[2],
            "created_at": j[3],
            "username": j[4]
        }
        for j in cursor.fetchall()
    ]

    conn.close()

    return {
        "total_users": total_users,
        "approved_users": approved_users,
        "pending_users": pending_users,
        "suspended_users": suspended_users,
        "total_jobs": total_jobs,
        "completed_jobs": completed_jobs,
        "total_results": total_results,
        "total_credits": total_credits,
        "pending_credit_requests": pending_credit_requests,
        "recent_jobs": recent_jobs
    }


# ==================== FEATURE FLAGS (Frontend Gating) ====================

@app.get("/api/features")
async def get_feature_flags(current_user: dict = Depends(get_current_user)):
    """
    Return non-sensitive feature flags for authenticated users.

    Note: Admin settings endpoints are admin-only; this endpoint exists so the
    frontend can gate UI safely for normal users.
    """
    enabled_raw = get_admin_setting("enable_live_payments", "false")
    enable_live_payments = str(enabled_raw).strip().lower() == "true"

    # Safepay-only: return a single method even if legacy settings contain others.
    methods = ["safepay"]

    return {
        "enable_live_payments": enable_live_payments,
        "payment_methods_enabled": methods,
        "stripe_publishable_key": config.STRIPE_PUBLISHABLE_KEY or None,
        "google_pay_merchant_id": config.GOOGLE_PAY_MERCHANT_ID or None,
        "google_pay_merchant_name": config.GOOGLE_PAY_MERCHANT_NAME or "Infinity Leads Pro",
        "google_pay_environment": config.GOOGLE_PAY_ENVIRONMENT or "TEST",
    }


# ==================== ADMIN SETTINGS ENDPOINTS ====================

@app.get("/api/admin/settings")
async def get_all_settings(admin: dict = Depends(get_admin_user)):
    """Get all admin settings (admin only)"""
    return get_all_admin_settings()


@app.get("/api/admin/settings/{key}")
async def get_setting(key: str, admin: dict = Depends(get_admin_user)):
    """Get a specific admin setting (admin only)"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT value FROM admin_settings WHERE `key` = ?", (key,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail=f"Setting '{key}' not found")
    return {"key": key, "value": row[0]}


class AdminSettingUpdate(BaseModel):
    value: str


OWNER_ONLY_SETTINGS = {"enable_live_payments"}


@app.put("/api/admin/settings/{key}")
async def update_setting(
    key: str,
    req: Request,
    payload: Optional[AdminSettingUpdate] = Body(default=None),
    value: Optional[str] = None,
    admin: dict = Depends(get_admin_or_above),
):
    """Update an admin setting (admin only; live payments: owner only)"""
    new_value = payload.value if payload is not None else value
    if new_value is None:
        raise HTTPException(status_code=400, detail="Missing setting value")
    if key in OWNER_ONLY_SETTINGS and _user_role_level(admin) < ROLE_HIERARCHY["owner"]:
        raise HTTPException(status_code=403, detail="Only an owner can change this setting")
    old_value = get_admin_setting(key)
    set_admin_setting(key, str(new_value), admin["id"])

    record_audit_event(
        "admin.setting.update",
        request_id=getattr(req.state, "request_id", None),
        actor_user_id=admin["id"],
        actor_username=admin["username"],
        target_type="setting",
        target_id=key,
        before={"value": old_value},
        after={"value": str(new_value)},
        ip_address=getattr(req.state, "client_ip", None),
        user_agent=getattr(req.state, "user_agent", None),
    )

    return {
        "message": f"Setting '{key}' updated successfully",
        "key": key,
        "value": str(new_value),
    }


# ==================== CREDIT ENDPOINTS ====================

class CreditEstimateRequest(BaseModel):
    num_cities: int = Field(ge=1, le=500)
    max_results_per_city: int = Field(default=10, ge=1, le=100)
    required_fields: List[RequiredField] = Field(default_factory=list, max_length=4)
    exact_lead_details: bool = False


class CreditRequestModel(BaseModel):
    """Either a free amount with a reason, or a package the user wants to buy.

    A package request (card payments are not open yet) lands with staff like
    any other credit request: they tell the user how to pay, and approving it
    after the payment arrives grants the package's credits.
    """
    amount_requested: Optional[int] = None
    reason: Optional[str] = None
    package_id: Optional[int] = None
    promo_code: Optional[str] = None
    contact: Optional[str] = None   # phone / WhatsApp the user wants to be reached on
    message: Optional[str] = None


CREDIT_REQUEST_TEXT_MAX = 500


def _one_line(value: Optional[str], limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _package_request(user_id: int, request: "CreditRequestModel") -> Tuple[int, str]:
    """Credits and staff-facing text of a package request, priced by the server."""
    from db.base import execute_query
    row = execute_query("SELECT name FROM credit_packages WHERE id = ? AND is_active = 1",
                        (request.package_id,), fetch_one=True, commit=False)
    if not row:
        raise HTTPException(status_code=404, detail="Package not found")
    promo = _one_line(request.promo_code, 40) or None
    try:
        price = _pricing_engine.calculate_for_package(user_id=user_id, package_id=request.package_id,
                                                      quantity=1, promo_code=promo)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    credits = int(price["credits_to_receive"])
    parts = [f"Package request: {row[0]}, {credits:,} credits, US${price['total_cents'] / 100:,.2f} to pay"]
    if price.get("promo"):
        parts.append(f"promo {price['promo'].code}")
    contact = _one_line(request.contact, 60)
    if contact:
        parts.append(f"contact: {contact}")
    message = _one_line(request.message, CREDIT_REQUEST_TEXT_MAX)
    if message:
        parts.append(f"message: {message}")
    return credits, ". ".join(parts)


# Upper bound for one manual grant; larger amounts take several deliberate grants.
ADMIN_GRANT_MAX = 1_000_000


class AdminCreditGrant(BaseModel):
    amount: int
    reason: Optional[str] = None


class BulkCreditRequestIdsRequest(BaseModel):
    request_ids: List[int]
    admin_note: Optional[str] = None


@app.get("/api/credits/config")
async def get_credits_config(current_user: dict = Depends(get_current_user)):
    """Credit system configuration, the active refund policy (delivered |
    unattempted | none) and the cost of the smallest search (1 city x 10 leads)."""
    import job_service

    return {
        **get_credit_config(),
        "refund_policy": job_service.refund_policy(),
        "min_job_cost": estimate_credit_cost(1, 10),
    }


@app.get("/api/credits/balance")
async def get_credit_balance(current_user: dict = Depends(get_current_user)):
    """Get current user's credit balance and rate limit status"""
    balance = get_user_credit_balance(current_user["id"])
    rate_status = check_rate_limits(current_user["id"])
    config = get_credit_config()

    return {
        "balance": balance,
        "rate_limits": {
            "max_jobs_per_hour": config["max_jobs_per_hour"],
            "max_concurrent_jobs": config["max_concurrent_jobs"],
            "jobs_in_hour": rate_status["jobs_in_hour"],
            "concurrent_jobs": rate_status["concurrent_jobs"],
            "can_create_job": rate_status["can_proceed"]
        }
    }


@app.post("/api/credits/estimate")
async def estimate_job_cost(request: CreditEstimateRequest, current_user: dict = Depends(get_current_user)):
    """Estimate credit cost for a job before submission"""
    from job_service import estimate_cost, search_billing_config

    cfg = search_billing_config(request.required_fields)
    cost = estimate_cost(request.num_cities, request.max_results_per_city, cfg)
    balance = get_user_credit_balance(current_user["id"])

    return {
        "estimated_cost": cost,
        "per_result": cfg["per_result"],
        "exact_lead_details": request.exact_lead_details,
        "current_balance": balance,
        "sufficient_credits": balance >= cost,
        "balance_after": balance - cost if balance >= cost else 0
    }


@app.get("/api/credits/history")
async def get_credit_history(current_user: dict = Depends(get_current_user)):
    """Get user's credit transaction history"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, job_id, amount, balance_after, transaction_type, reason, created_at
        FROM credit_ledger
        WHERE user_id = ?
        ORDER BY created_at DESC
        LIMIT 50
    """, (current_user["id"],))

    transactions = [
        {
            "id": row[0],
            "job_id": row[1],
            "amount": row[2],
            "balance_after": row[3],
            "transaction_type": row[4],
            "reason": row[5],
            "created_at": _api_ts(row[6])
        }
        for row in cursor.fetchall()
    ]
    conn.close()

    return {"transactions": transactions}


@app.post("/api/credits/request")
async def request_credits(request: CreditRequestModel, current_user: dict = Depends(get_current_user)):
    """Submit a request for more credits, or for a credit package"""
    if request.package_id is not None:
        amount, reason = _package_request(current_user["id"], request)
    else:
        amount = request.amount_requested
        reason = (request.reason or "").strip()[:CREDIT_REQUEST_TEXT_MAX] or None
        if amount is None or amount < 1 or amount > ADMIN_GRANT_MAX:
            raise HTTPException(status_code=400, detail="Enter how many credits you need.")

    conn = get_db()
    cursor = conn.cursor()

    # Check for pending requests
    cursor.execute("SELECT COUNT(*) FROM credit_requests WHERE user_id = ? AND status = 'pending'", (current_user["id"],))
    pending = cursor.fetchone()[0]
    if pending > 0:
        conn.close()
        raise HTTPException(status_code=400,
                            detail="You already have a request waiting. Our team will contact you about it.")

    cursor.execute("""
        INSERT INTO credit_requests (user_id, amount_requested, reason, created_at)
        VALUES (?, ?, ?, ?)
    """, (current_user["id"], amount, reason, datetime.now().isoformat()))
    conn.commit()
    conn.close()

    return {"message": "Credit request submitted successfully", "amount_requested": amount}


@app.get("/api/credits/requests")
async def get_my_credit_requests(current_user: dict = Depends(get_current_user)):
    """Get user's credit request history"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, amount_requested, reason, status, admin_note, created_at, reviewed_at
        FROM credit_requests
        WHERE user_id = ?
        ORDER BY created_at DESC
    """, (current_user["id"],))

    requests = [
        {
            "id": row[0],
            "amount_requested": row[1],
            "reason": row[2],
            "status": row[3],
            "admin_note": row[4],
            "created_at": row[5],
            "reviewed_at": row[6]
        }
        for row in cursor.fetchall()
    ]
    conn.close()

    return {"requests": requests}


# ==================== ADMIN CREDIT MANAGEMENT ====================

@app.get("/api/admin/credits/requests")
async def get_all_credit_requests(admin: dict = Depends(get_admin_user)):
    """Get all pending credit requests (admin only)"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT cr.id, cr.user_id, u.username, u.email, cr.amount_requested, cr.reason, cr.status, cr.created_at,
               u.phone
        FROM credit_requests cr
        JOIN users u ON cr.user_id = u.id
        WHERE cr.status = 'pending'
        ORDER BY cr.created_at ASC
    """)

    requests = [
        {
            "id": row[0],
            "user_id": row[1],
            "username": row[2],
            "email": row[3],
            "amount_requested": row[4],
            "reason": row[5],
            "status": row[6],
            "created_at": row[7],
            "phone": row[8],
        }
        for row in cursor.fetchall()
    ]
    conn.close()

    return {"requests": requests}


@app.post("/api/admin/credits/requests/{request_id}/approve")
async def approve_credit_request(request_id: int, req: Request, admin: dict = Depends(get_admin_or_above)):
    """Approve a credit request (admin only)"""
    conn = get_db()
    cursor = conn.cursor()

    # Get request details
    cursor.execute("SELECT user_id, amount_requested FROM credit_requests WHERE id = ? AND status = 'pending'", (request_id,))
    cr = cursor.fetchone()
    if not cr:
        conn.close()
        raise HTTPException(status_code=404, detail="Credit request not found or already processed")

    user_id, amount = cr
    if not _may_grant_credits_to(cursor, admin, int(user_id)):
        conn.close()
        raise HTTPException(status_code=403, detail="Your role can't approve credits for this account")

    # Update request status
    cursor.execute("""
        UPDATE credit_requests SET status = 'approved', reviewed_by = ?, reviewed_at = ?
        WHERE id = ?
    """, (admin["id"], datetime.now().isoformat(), request_id))
    conn.commit()
    conn.close()

    # Add credits to user
    new_balance = add_credits(user_id, amount, "Credit request approved", admin["id"])

    record_audit_event(
        "admin.credits.request_approve",
        request_id=getattr(req.state, "request_id", None),
        actor_user_id=admin["id"],
        actor_username=admin["username"],
        target_type="credit_request",
        target_id=str(request_id),
        ip_address=getattr(req.state, "client_ip", None),
        user_agent=getattr(req.state, "user_agent", None),
        metadata={"user_id": user_id, "amount": amount},
    )

    return {"message": "Credit request approved", "new_balance": new_balance}


@app.post("/api/admin/credits/requests/bulk-approve")
async def bulk_approve_credit_requests(payload: BulkCreditRequestIdsRequest, request: Request, admin: dict = Depends(get_admin_or_above)):
    """Bulk-approve credit requests (admin only)."""
    request_ids = sorted({int(r) for r in (payload.request_ids or []) if int(r) > 0})
    if not request_ids:
        return {"approved": 0, "skipped": 0, "not_found": 0, "request_ids": []}

    approved_ids: List[int] = []
    skipped_ids: List[int] = []
    not_found_ids: List[int] = []

    for request_id in request_ids:
        conn = get_db()
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT user_id, amount_requested FROM credit_requests WHERE id = ? AND status = 'pending'",
                (request_id,),
            )
            req = cursor.fetchone()
            if not req:
                cursor.execute("SELECT 1 FROM credit_requests WHERE id = ?", (request_id,))
                exists = cursor.fetchone()
                if exists:
                    skipped_ids.append(request_id)
                else:
                    not_found_ids.append(request_id)
                continue

            user_id, amount = req
            if not _may_grant_credits_to(cursor, admin, int(user_id)):
                skipped_ids.append(request_id)
                continue
            cursor.execute(
                """
                UPDATE credit_requests
                SET status = 'approved', reviewed_by = ?, reviewed_at = ?
                WHERE id = ?
                """,
                (admin["id"], datetime.now().isoformat(), request_id),
            )
            conn.commit()
        finally:
            conn.close()

        try:
            add_credits(int(user_id), int(amount), "Credit request approved (bulk)", admin["id"])
        except Exception:
            # Request is already approved; keep going (matches single-endpoint semantics).
            pass

        approved_ids.append(request_id)

    if approved_ids:
        record_audit_event(
            "admin.credits.bulk_approve", request_id=request.state.request_id,
            actor_user_id=admin["id"], actor_username=admin["username"],
            target_type="credit_request",
            metadata={"approved_ids": approved_ids, "count": len(approved_ids)},
            ip_address=request.state.client_ip, user_agent=request.state.user_agent,
        )

    return {
        "approved": len(approved_ids),
        "skipped": len(skipped_ids),
        "not_found": len(not_found_ids),
        "request_ids": approved_ids,
    }


@app.post("/api/admin/credits/requests/{request_id}/deny")
async def deny_credit_request(request_id: int, req: Request, admin_note: Optional[str] = None, admin: dict = Depends(get_admin_or_above)):
    """Deny a credit request (admin only)"""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE credit_requests SET status = 'denied', admin_note = ?, reviewed_by = ?, reviewed_at = ?
        WHERE id = ? AND status = 'pending'
    """, (admin_note, admin["id"], datetime.now().isoformat(), request_id))

    if cursor.rowcount == 0:
        conn.close()
        raise HTTPException(status_code=404, detail="Credit request not found or already processed")

    conn.commit()
    conn.close()

    record_audit_event(
        "admin.credits.request_deny",
        request_id=getattr(req.state, "request_id", None),
        actor_user_id=admin["id"],
        actor_username=admin["username"],
        target_type="credit_request",
        target_id=str(request_id),
        ip_address=getattr(req.state, "client_ip", None),
        user_agent=getattr(req.state, "user_agent", None),
    )

    return {"message": "Credit request denied"}


@app.post("/api/admin/credits/requests/bulk-deny")
async def bulk_deny_credit_requests(payload: BulkCreditRequestIdsRequest, request: Request, admin: dict = Depends(get_admin_or_above)):
    """Bulk-deny credit requests (admin only)."""
    request_ids = sorted({int(r) for r in (payload.request_ids or []) if int(r) > 0})
    if not request_ids:
        return {"denied": 0, "skipped": 0, "not_found": 0, "request_ids": []}

    conn = get_db()
    cursor = conn.cursor()
    denied_ids: List[int] = []
    skipped_ids: List[int] = []
    not_found_ids: List[int] = []
    now = datetime.now().isoformat()

    try:
        for request_id in request_ids:
            cursor.execute(
                "UPDATE credit_requests SET status = 'denied', admin_note = ?, reviewed_by = ?, reviewed_at = ? WHERE id = ? AND status = 'pending'",
                (payload.admin_note, admin["id"], now, request_id),
            )
            if cursor.rowcount > 0:
                denied_ids.append(request_id)
                continue

            cursor.execute("SELECT 1 FROM credit_requests WHERE id = ?", (request_id,))
            exists = cursor.fetchone()
            if exists:
                skipped_ids.append(request_id)
            else:
                not_found_ids.append(request_id)

        conn.commit()
    finally:
        conn.close()

    if denied_ids:
        record_audit_event(
            "admin.credits.bulk_deny", request_id=request.state.request_id,
            actor_user_id=admin["id"], actor_username=admin["username"],
            target_type="credit_request",
            metadata={"denied_ids": denied_ids, "count": len(denied_ids)},
            ip_address=request.state.client_ip, user_agent=request.state.user_agent,
        )

    return {
        "denied": len(denied_ids),
        "skipped": len(skipped_ids),
        "not_found": len(not_found_ids),
        "request_ids": denied_ids,
    }


@app.post("/api/admin/users/{user_id}/credits")
async def admin_grant_credits(user_id: int, grant: AdminCreditGrant, request: Request, admin: dict = Depends(get_admin_or_above)):
    """Manually grant credits (admin and owner).

    The amount must be a positive whole number and a reason is required (it is
    written to the ledger and the audit log). Admins may only grant to support
    and user accounts; owners may also grant to admins and to themselves, but
    never to another owner.
    """
    amount = int(grant.amount)
    if amount <= 0 or amount > ADMIN_GRANT_MAX:
        raise HTTPException(status_code=422, detail=f"Amount must be between 1 and {ADMIN_GRANT_MAX:,}")
    reason = (grant.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=422, detail="A reason is required for a credit grant")

    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id, role, is_admin FROM users WHERE id = ?", (user_id,))
        row = cursor.fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="User not found")
    target_role = _stored_role(row[1], row[2])
    if admin["id"] == user_id:
        if _stored_role(admin.get("role"), admin.get("is_admin")) != "owner":
            raise HTTPException(status_code=403, detail="You can't grant credits to your own account")
    else:
        _require_outranks(admin, user_id, target_role, "grant credits to")

    new_balance = add_credits(user_id, amount, reason, admin["id"])

    record_audit_event(
        "admin.credits.grant",
        request_id=getattr(request.state, "request_id", None),
        actor_user_id=admin["id"],
        actor_username=admin["username"],
        target_type="user",
        target_id=str(user_id),
        ip_address=getattr(request.state, "client_ip", None),
        user_agent=getattr(request.state, "user_agent", None),
        metadata={"amount": amount, "reason": reason},
    )

    return {"message": f"Granted {amount} credits", "new_balance": new_balance}


@app.get("/api/admin/users/{user_id}/credits")
async def get_user_credits_admin(user_id: int, admin: dict = Depends(get_admin_user)):
    """Get a user's credit balance and history (admin only)"""
    conn = get_db()
    cursor = conn.cursor()

    # Get user info
    cursor.execute("SELECT username, email, credit_balance FROM users WHERE id = ?", (user_id,))
    user = cursor.fetchone()
    if not user:
        conn.close()
        raise HTTPException(status_code=404, detail="User not found")

    # Get recent transactions
    cursor.execute("""
        SELECT id, job_id, amount, balance_after, transaction_type, reason, created_at
        FROM credit_ledger
        WHERE user_id = ?
        ORDER BY created_at DESC
        LIMIT 20
    """, (user_id,))

    transactions = [
        {
            "id": row[0],
            "job_id": row[1],
            "amount": row[2],
            "balance_after": row[3],
            "transaction_type": row[4],
            "reason": row[5],
            "created_at": row[6]
        }
        for row in cursor.fetchall()
    ]
    conn.close()

    return {
        "user_id": user_id,
        "username": user[0],
        "email": user[1],
        "credit_balance": user[2],
        "transactions": transactions
    }

# ==================== SCRAPER ====================

class GoogleBusinessScraper:
    _EMAIL_REGEX = re.compile(r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}", re.IGNORECASE)

    def __init__(self, headless: bool = None):
        """Create scraper instance. headless defaults to env PLAYWRIGHT_HEADLESS (True)"""
        self.playwright = None
        self.browser = None
        self.context = None
        self.page = None
        self._playwright_timeout_exc = None
        # Determine headless mode from param or environment
        if headless is None:
            self.headless = config.PLAYWRIGHT_HEADLESS
        else:
            self.headless = headless

    async def init_browser(self):
        """Initialize Playwright browser with proper async support for Windows"""
        try:
            logger.info('Initializing Playwright browser with async API')

            # Start Playwright
            from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeout  # lazy import

            self._playwright_timeout_exc = PlaywrightTimeout
            self.playwright = await async_playwright().start()

            # Launch browser
            self.browser = await self.playwright.chromium.launch(
                headless=self.headless,
                args=[
                    '--disable-blink-features=AutomationControlled',
                    '--disable-dev-shm-usage',
                    '--no-sandbox'
                ]
            )

            # Create browser context with realistic settings
            user_agent = config.PLAYWRIGHT_USER_AGENT

            self.context = await self.browser.new_context(
                viewport={"width": 1280, "height": 800},
                user_agent=user_agent,
                locale="en-US",
                extra_http_headers={"accept-language": "en-US,en;q=0.9"}
            )

            # Create page
            self.page = await self.context.new_page()

            # Hide webdriver flag
            await self.page.add_init_script('Object.defineProperty(navigator, "webdriver", {get: () => undefined})')

            # Block images for faster loading
            await self.context.route("**/*.{png,jpg,jpeg,gif,webp,svg,ico}", lambda route: route.abort())

            logger.info('Playwright browser initialized successfully')

        except Exception as e:
            logger.exception(f'Failed to initialize Playwright browser: {e}')
            raise

    @staticmethod
    def _normalize_website_url(website: str) -> str:
        """Normalize website links, including Google redirect URLs."""
        if not website:
            return ""

        normalized = website.strip()
        try:
            parsed = urlparse(normalized)
            host = (parsed.netloc or "").lower()
            if host.startswith("www.google.") or host == "google.com":
                query = parse_qs(parsed.query)
                target = (query.get("q") or query.get("url") or [""])[0]
                if target:
                    normalized = unquote(target)
        except Exception:
            return website.strip()

        return normalized

    @classmethod
    def _extract_first_email(cls, raw_text: str) -> str:
        if not raw_text:
            return ""

        for match in cls._EMAIL_REGEX.finditer(raw_text):
            candidate = match.group(0).strip(".,;:()[]{}<>\"'")
            candidate_lower = candidate.lower()
            if candidate_lower.endswith((
                ".png",
                ".jpg",
                ".jpeg",
                ".gif",
                ".webp",
                ".svg",
                ".ico",
                ".css",
                ".js",
                ".woff",
                ".woff2",
                ".ttf",
                ".pdf",
            )):
                continue
            return candidate
        return ""

    @staticmethod
    def _empty_contact_details() -> Dict[str, str]:
        return {
            "email": "",
        }

    @classmethod
    def _has_required_contact_details(cls, details: Dict[str, str]) -> bool:
        return bool((details.get("email") or "").strip())

    @staticmethod
    def _merge_contact_details(primary: Dict[str, str], secondary: Dict[str, str]) -> Dict[str, str]:
        return {
            "email": (primary.get("email") or secondary.get("email") or "").strip(),
        }

    @classmethod
    def _extract_contact_details_from_page(
        cls,
        raw_html: str,
        hrefs: List[str],
        *,
        base_url: str,
    ) -> Dict[str, str]:
        details = cls._empty_contact_details()
        if raw_html:
            details["email"] = cls._extract_first_email(raw_html)

        if cls._has_required_contact_details(details):
            return details

        for href in hrefs or []:
            href_str = str(href).strip()
            if not href_str:
                continue

            href_lower = href_str.lower()
            if not details["email"] and href_lower.startswith("mailto:"):
                details["email"] = cls._extract_first_email(href_str)
                if cls._has_required_contact_details(details):
                    break

        return details

    async def _extract_contact_from_website(self, website: str) -> Dict[str, str]:
        """
        Best-effort contact extraction from a business website.
        Tries homepage first, then at most one contact/about/support page.
        """
        if not self.page:
            return self._empty_contact_details()

        target_url = self._normalize_website_url(website)
        if not target_url.lower().startswith(("http://", "https://")):
            return self._empty_contact_details()

        try:
            await self.page.goto(target_url, wait_until="domcontentloaded", timeout=6000)
            page_html = await self.page.content()
            hrefs = await self.page.eval_on_selector_all(
                "a[href]",
                "els => els.map(el => el.getAttribute('href')).filter(Boolean)",
            )

            details = self._extract_contact_details_from_page(
                page_html,
                list(hrefs or []),
                base_url=target_url,
            )
            if self._has_required_contact_details(details):
                return details

            if not hrefs:
                return details

            for href in hrefs:
                href_str = str(href).strip()
                href_lower = href_str.lower()

                if not any(token in href_lower for token in ("contact", "about", "support")):
                    continue

                candidate_url = urljoin(target_url, href_str)
                if not candidate_url.lower().startswith(("http://", "https://")):
                    continue

                try:
                    await self.page.goto(candidate_url, wait_until="domcontentloaded", timeout=5000)
                    candidate_html = await self.page.content()
                    candidate_hrefs = await self.page.eval_on_selector_all(
                        "a[href]",
                        "els => els.map(el => el.getAttribute('href')).filter(Boolean)",
                    )
                    candidate_details = self._extract_contact_details_from_page(
                        candidate_html,
                        list(candidate_hrefs or []),
                        base_url=candidate_url,
                    )
                    details = self._merge_contact_details(details, candidate_details)
                    if self._has_required_contact_details(details):
                        return details
                except Exception:
                    continue

                # Only sample one likely contact page for performance.
                break

        except Exception:
            return self._empty_contact_details()

        return details


    async def _read_listing(self) -> Dict[str, str]:
        """Name, phone, website and address from the Maps place page that is open."""
        business_name = ""
        try:
            name_elem = await self.page.query_selector('h1')
            if name_elem:
                business_name = (await name_elem.text_content()).strip()
        except Exception:
            pass

        phone = ""
        try:
            phone_button = await self.page.query_selector('button[data-item-id*="phone"]')
            if phone_button:
                phone_text = await phone_button.get_attribute('aria-label')
                if phone_text:
                    # Extract just the number from aria-label
                    phone_match = re.search(r'[\d\s\-\(\)\+]+', phone_text)
                    if phone_match:
                        phone = phone_match.group(0).strip()
        except Exception:
            pass

        website = ""
        try:
            website_link = await self.page.query_selector('a[data-item-id*="authority"]')
            if website_link:
                website = await website_link.get_attribute('href')
        except Exception:
            pass
        website = self._normalize_website_url(website)

        address = ""
        try:
            address_button = await self.page.query_selector('button[data-item-id*="address"]')
            if address_button:
                address_text = await address_button.get_attribute('aria-label')
                if address_text:
                    # Remove "Address: " prefix if present
                    address = address_text.replace('Address:', '').strip()
        except Exception:
            pass

        return {"business_name": business_name, "phone": phone, "website": website, "address": address}

    @staticmethod
    def _maps_url_in_english(url: str) -> str:
        """The same Maps URL with hl=en, whatever language it asked for."""
        url = re.sub(r'([?&])hl=[^&#]*', r'\1hl=en', url)
        if 'hl=en' not in url:
            url += ('&' if '?' in url else '?') + 'hl=en'
        return url

    async def lookup_business(self, name: str, area: str, *, accept=None, want_email: bool = False,
                              max_candidates: int = 3) -> Optional[Dict[str, str]]:
        """Find one named business on Google Maps near ``area``.

        Returns the first listing for which ``accept(listing)`` is true (any
        listing when ``accept`` is None), with ``google_maps_url`` and, when
        ``want_email`` is set, the email found on its website. ``None`` when
        Maps has no acceptable match.
        """
        if not self.page:
            await self.init_browser()
        query = f"{name}, {area}"
        # hl=en: the server's region must not decide the language of the address,
        # which is what the state filter reads.
        await self.page.goto(f"https://www.google.com/maps/search/{quote_plus(query)}?hl=en",
                             wait_until="domcontentloaded", timeout=30000)
        try:
            await self.page.wait_for_selector(
                'div[role="feed"], button[data-item-id*="address"], button[data-item-id*="phone"]', timeout=8000)
        except Exception:
            pass

        # Maps answers a name search with a result list, or opens the place
        # itself when there is exactly one match. Either can take a moment to
        # settle after the first element shows.
        candidates: List[Optional[str]] = []
        for _ in range(8):
            if await self.page.query_selector('div[role="feed"]'):
                for link in await self.page.query_selector_all('div[role="feed"] a[href*="/maps/place/"]'):
                    try:
                        href = await link.get_attribute('href')
                    except Exception:
                        continue
                    if href and '/maps/place/' in href and href not in candidates:
                        candidates.append(href)
                        if len(candidates) >= max_candidates:
                            break
            elif '/maps/place/' in self.page.url or await self.page.query_selector(
                    'button[data-item-id*="address"], button[data-item-id*="phone"]'):
                candidates.append(None)  # the open page
            if candidates:
                break
            await asyncio.sleep(0.5)
        await asyncio.sleep(1)

        for url in candidates:
            try:
                if url:
                    await self.page.goto(self._maps_url_in_english(url), wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(1)
                else:
                    # A place opened straight from the search: give the address
                    # bar a moment to become the place's own link.
                    for _ in range(6):
                        if '/maps/place/' in self.page.url:
                            break
                        await asyncio.sleep(0.5)
                listing = await self._read_listing()
            except Exception as exc:
                logger.debug(f"Maps lookup: could not read a listing for {query}: {exc}")
                continue
            if not listing["business_name"]:
                continue
            listing["google_maps_url"] = url or self.page.url
            if accept is not None and not accept(listing):
                continue
            listing["email"] = ""
            if want_email and listing["website"]:
                listing["email"] = (await self._extract_contact_from_website(listing["website"])).get("email", "")
            return listing
        return None

    async def scrape_location(
        self,
        category: str,
        city: str,
        state: str,
        max_results: int = 10,
        *,
        on_result=None,
        should_stop=None,
        exclude_keys=None,
        required_fields: Tuple[RequiredField, ...] = (),
        missing_fields: Optional[Tuple[RequiredField, ...]] = None,
    ) -> List[Dict]:
        """Scrape businesses for a specific location using Playwright.

        on_result(index, total, business) -> awaitable, called as soon as each
            business is scraped so callers can persist it immediately (a later
            timeout or crash then loses nothing already found).
        should_stop() -> awaitable bool, polled between businesses so a
            cancellation takes effect within one business page.
        exclude_keys: set of job_service.dedupe_key_for() values already saved
            for this job; those listings are skipped without visiting them.
        """
        from job_service import dedupe_key_for, matches_required_fields
        exclude_keys = exclude_keys if exclude_keys is not None else set()
        # Required fields can reduce the yield. Look beyond the requested
        # count, while keeping the existing per-city time limit and a bounded pool.
        filtered = bool(required_fields) or missing_fields is not None
        candidate_limit = max_results * 3 if filtered else max_results
        listing_requirements = tuple(field for field in required_fields if field != "email")
        listing_exclusions = tuple(field for field in (missing_fields or ()) if field != "email")
        if not self.page:
            await self.init_browser()

        # Make sure we have the Playwright timeout exception class available for `except`.
        PlaywrightTimeout = self._playwright_timeout_exc
        if PlaywrightTimeout is None:
            from playwright.async_api import TimeoutError as PlaywrightTimeout  # lazy import
            self._playwright_timeout_exc = PlaywrightTimeout

        results = []
        search_term = f"{category} in {city}, {state}"

        try:
            logger.info(f"Starting scraping for {city}, {state}")

            search_url = f"https://www.google.com/maps/search/{quote_plus(search_term)}"
            logger.info(f"Searching Google Maps for: {search_term}")

            # Navigate to search page.
            # Use "domcontentloaded" instead of "networkidle": Google Maps keeps
            # background XHRs alive indefinitely, so "networkidle" can hang for
            # the full 30 s on every request (or forever if throttled).
            await self.page.goto(search_url, wait_until="domcontentloaded", timeout=30000)

            # Wait for results to load
            try:
                await self.page.wait_for_selector('div[role="feed"]', timeout=10000)
                logger.info("Results feed loaded")
            except PlaywrightTimeout:
                logger.warning("Results feed did not load, trying alternative selector")
                await asyncio.sleep(2)

            # Scroll the results panel to load more businesses
            results_panel = await self.page.query_selector('div[role="feed"]')
            if results_panel:
                logger.info("Scrolling to load more results")
                for _ in range(3):
                    await results_panel.evaluate('el => el.scrollTop = el.scrollHeight')
                    await asyncio.sleep(1)

            # Extract business links - Google Maps uses <a> tags with specific href patterns
            business_links = await self.page.query_selector_all('a[href*="/maps/place/"]')
            logger.info(f"Found {len(business_links)} business links")

            # Get unique business URLs (avoid duplicates)
            business_urls = []
            seen_urls = set()
            candidate_keys = set()
            skipped_known = 0
            for link in business_links:
                try:
                    href = await link.get_attribute('href')
                    if href and href not in seen_urls and '/maps/place/' in href:
                        seen_urls.add(href)
                        key = dedupe_key_for({"google_maps_url": href})
                        if key in exclude_keys or key in candidate_keys:
                            skipped_known += 1
                            continue
                        if filtered:
                            candidate_keys.add(key)
                        business_urls.append(href)
                        if len(business_urls) >= candidate_limit:
                            break
                except Exception as e:
                    logger.debug(f"Error getting link href: {e}")
                    continue

            logger.info(
                f"Processing {len(business_urls)} unique businesses "
                f"({skipped_known} already collected from earlier cities skipped)"
            )

            # Visit each business page to get details
            for idx, url in enumerate(business_urls):
                if should_stop is not None and await should_stop():
                    logger.info(f"Stop requested while scraping {city}, {state}")
                    break
                try:
                    logger.info(f"Scraping business {idx + 1}/{len(business_urls)}")

                    # Navigate to business page
                    await self.page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(1)

                    details = await self._read_listing()
                    business_name = details["business_name"] or "Unknown"
                    phone, website, address = details["phone"], details["website"], details["address"]

                    listing = {"phone": phone, "website": website, "address": address}
                    if not matches_required_fields(listing, listing_requirements, listing_exclusions):
                        continue

                    # Extract contact details by visiting business website (best effort).
                    # Run this last because it navigates away from Google Maps detail page.
                    contact_details = self._empty_contact_details()
                    listing_email = ""
                    if missing_fields is not None:
                        # A listing can publish a direct email without linking a website.
                        try:
                            mailto = await self.page.query_selector('[role="main"] a[href^="mailto:"]')
                            if mailto:
                                listing_email = self._extract_first_email(
                                    unquote((await mailto.get_attribute("href") or "").split("?", 1)[0])
                                )
                        except Exception:
                            pass
                    if website and not listing_email:
                        contact_details = await self._extract_contact_from_website(website)

                    business_data = {
                        'business_name': business_name,
                        'phone': phone,
                        'website': website,
                        'email': listing_email or contact_details.get("email", ""),
                        'address': address,
                        'category': category,
                        'city': city,
                        'state': state,
                        'google_maps_url': url
                    }

                    if not matches_required_fields(business_data, required_fields, missing_fields or ()):
                        continue
                    results.append(business_data)
                    logger.info(f"Scraped: {business_name}")
                    if on_result is not None:
                        await on_result(idx, len(business_urls), business_data)
                    if len(results) >= max_results:
                        break

                except PlaywrightTimeout:
                    logger.warning(f"Timeout loading business page: {url}")
                    continue
                except Exception as e:
                    logger.debug(f"Error scraping business at {url}: {e}")
                    continue

            logger.info(f"Found {len(results)} businesses for {city}, {state}")

        except Exception as e:
            logger.exception(f"Error scraping location {city}, {state}: {e}")
            return []

        return results

    async def close(self):
        """Close browser and Playwright safely"""
        try:
            if self.page:
                await self.page.close()
            if self.context:
                await self.context.close()
            if self.browser:
                await self.browser.close()
            if self.playwright:
                await self.playwright.stop()
            logger.info("Browser closed successfully")
        except Exception as e:
            logger.debug(f"Error closing browser: {e}")

_PER_CITY_TIMEOUT = float(os.getenv("JOB_CITY_TIMEOUT_SECONDS", "180"))
_HEARTBEAT_SECONDS = float(os.getenv("JOB_HEARTBEAT_SECONDS", "20"))


class _LostOwnership(Exception):
    """Another worker took over this job (our lease expired)."""


def _db_block(fn):
    """Run a short DB block on its own connection (never held across awaits)."""
    conn = get_db()
    try:
        cur = conn.cursor()
        result = fn(conn, cur)
        conn.commit()
        return result
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            conn.close()
        except Exception:
            pass


async def _db(fn, retries: int = 3):
    """Run a DB block in a thread with retry on transient errors."""
    delay = 0.5
    for attempt in range(retries):
        try:
            return await asyncio.to_thread(_db_block, fn)
        except _LostOwnership:
            raise
        except Exception as exc:
            if attempt == retries - 1:
                raise
            logger.warning("Transient DB error (attempt %d/%d): %r", attempt + 1, retries, exc)
            await asyncio.sleep(delay)
            delay *= 2


async def run_job_by_id(job_id: str, worker_id: str) -> None:
    """Run (or resume) one claimed job. Never raises.

    State lives in the database, not in this coroutine: cities before
    ``completed_cities`` are skipped, results are de-duplicated per job, and
    every write is conditional on ``worker_id`` still owning the job.
    """
    import job_service

    def _load(conn, cur):
        job = job_service.fetch_job_row(cur, job_id)
        if not job:
            return None
        cur.execute("SELECT dedupe_key FROM results WHERE job_id = ? AND dedupe_key IS NOT NULL", (job_id,))
        keys = {r[0] for r in cur.fetchall()}
        cur.execute("SELECT google_maps_url FROM results WHERE job_id = ? AND dedupe_key IS NULL", (job_id,))
        for (url,) in cur.fetchall():  # legacy rows saved before migration 014
            keys.add(job_service.dedupe_key_for({"google_maps_url": url}))
        cur.execute("SELECT COUNT(*) FROM results WHERE job_id = ?", (job_id,))
        job["_result_count"] = int((cur.fetchone() or [0])[0] or 0)
        job["_keys"] = keys
        job["_required_fields"] = tuple(job_service.parse_required_fields(job.get("required_fields")))
        if job["_required_fields"] or job.get("exact_lead_details"):
            job["_lead_counts"] = job_service.lead_counts_by_city(cur, [job_id]).get(job_id, {})
        return job

    try:
        job = await _db(_load)
    except Exception as exc:
        logger.error("Job %s: could not load state: %r", job_id, exc)
        return
    if not job:
        return
    if job.get("worker_id") not in (None, worker_id) or job.get("status") != "running":
        return

    user_id = job["user_id"]
    category = job["category"]
    cities = job_service.parse_cities(job.get("cities_data"))
    total = len(cities)
    max_results = int(job.get("max_results_per_city") or 10)
    required_fields = job["_required_fields"]
    exact_lead_details = bool(job.get("exact_lead_details"))
    missing_fields = (
        tuple(field for field in job_service.LEAD_DETAIL_FIELDS if field not in required_fields)
        if exact_lead_details else ()
    )
    filtered = bool(required_fields) or exact_lead_details
    start_index = min(int(job.get("completed_cities") or 0), total)
    seen_keys = job["_keys"]
    result_count = job["_result_count"]
    failed_cities = int(job.get("failed_cities") or 0)
    attempts = int(job.get("attempts") or 1)

    owned_sql = " WHERE job_id = ? AND worker_id = ? AND status = 'running'"

    def _owned_update(cur, set_sql: str, params: tuple) -> None:
        cur.execute("UPDATE jobs SET " + set_sql + owned_sql, params + (job_id, worker_id))
        if cur.rowcount != 1:
            raise _LostOwnership()

    def _status(cur) -> str:
        cur.execute("SELECT status, worker_id FROM jobs WHERE job_id = ?", (job_id,))
        row = cur.fetchone()
        if not row:
            return "deleted"
        status_value = str(row[0] or "")
        if status_value in ("completed", "cancelled", "failed"):
            return status_value
        if status_value == "running" and row[1] == worker_id:
            return "running"
        return "lost"  # requeued, completed elsewhere, or owned by another worker

    scraper = GoogleBusinessScraper()
    unit_timeout = _PER_CITY_TIMEOUT
    if (job.get("source") or meta_ads.SOURCE_MAPS) == meta_ads.SOURCE_META_ADS:
        # Same job loop, credits and retries; only the search behind each unit differs.
        scraper = meta_ads.ActiveAdvertiserSearch(scraper)
        unit_timeout = meta_ads.unit_timeout_seconds(max_results)
    stop_reason: Optional[str] = None  # "cancelled" | "failed" | "deleted" | "lost"
    hb_task: Optional[asyncio.Task] = None

    async def _heartbeat_loop():
        nonlocal stop_reason
        while True:
            await asyncio.sleep(_HEARTBEAT_SECONDS)
            try:
                ok = await asyncio.to_thread(job_service.heartbeat, job_id, worker_id)
                if not ok and stop_reason is None:
                    st = await _db(lambda c, cur: _status(cur))
                    if st == "completed":
                        return  # The worker has finished; settlement follows below.
                    stop_reason = st if st in ("cancelled", "failed", "deleted") else "lost"
            except Exception as exc:
                logger.warning("Heartbeat failed for job %s: %r", job_id, exc)

    try:
        resumed = start_index > 0 or attempts > 1

        def _startup(conn, cur):
            _owned_update(cur, "heartbeat_at = ?, error = NULL", (job_service.now_iso(),))
            msg = (
                f"Resuming job at city {start_index + 1}/{total} (attempt {attempts}, {result_count} leads kept)"
                if resumed else f"Starting scraping job for category: {category}"
            )
            job_service.add_log(job_id, msg, cur)

        await _db(_startup)
        hb_task = asyncio.create_task(_heartbeat_loop())

        if not resumed:
            record_job_activity_event(
                job_id=job_id, user_id=user_id, event_type="job_started", job_status="running",
                job_type=category, metadata={"total_cities": total, "max_results_per_city": max_results},
            )
            record_audit_event("job.start", actor_user_id=user_id, target_type="job",
                               target_id=job_id, after={"status": "running"})

        for idx in range(start_index, total):
            if stop_reason:
                break
            city_state = cities[idx]
            parts = city_state.split(",")
            if len(parts) < 2:
                def _skip(conn, cur, i=idx, raw=city_state):
                    _owned_update(cur, "completed_cities = ?, heartbeat_at = ?", (i + 1, job_service.now_iso()))
                    job_service.add_log(job_id, f"Skipped invalid city entry (expected 'City, State'): {raw}", cur)
                await _db(_skip)
                continue
            city, state = parts[0].strip(), parts[1].strip()

            def _pre_city(conn, cur, i=idx, c=city, s=state):
                st = _status(cur)
                if st != "running":
                    return st
                _owned_update(
                    cur, "current_city = ?, progress = ?, heartbeat_at = ?",
                    (f"{c}, {s}", min(99, int(i / max(1, total) * 100)), job_service.now_iso()),
                )
                job_service.add_log(job_id, f"Processing city {i + 1}/{total}: {c}, {s}", cur)
                return "running"

            st = await _db(_pre_city)
            if st != "running":
                stop_reason = st
                break

            city_new = 0
            city_dupes = 0
            city_limit = max_results
            if filtered:
                city_key = job_service.city_key_from_entry(city_state)
                already_saved = job["_lead_counts"].get(city_key, 0)
                city_limit = max(0, max_results - already_saved)

            async def _on_result(b_idx, b_total, data, i=idx, c=city, s=state):
                nonlocal city_new, city_dupes, result_count, stop_reason
                if filtered and (
                    city_new >= city_limit
                    or not job_service.matches_required_fields(data, required_fields, missing_fields)
                ):
                    return
                key = job_service.dedupe_key_for(data)
                if key in seen_keys:
                    city_dupes += 1
                    return

                def _save(conn, cur):
                    st2 = _status(cur)
                    if st2 != "running":
                        return st2, False
                    cur.execute(
                        job_service.insert_ignore_sql(
                            "results (job_id, business_name, phone, website, email, address, category, "
                            "city, state, google_maps_url, dedupe_key, ad_url)",
                            "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?",
                        ),
                        (job_id, data.get("business_name"), data.get("phone"), data.get("website"),
                         data.get("email"), data.get("address"), data.get("category"), data.get("city"),
                         data.get("state"), data.get("google_maps_url"), key, data.get("ad_url") or None),
                    )
                    inserted = cur.rowcount == 1
                    frac = (i + (b_idx + 1) / max(1, b_total)) / max(1, total)
                    _owned_update(cur, "progress = ?, heartbeat_at = ?",
                                  (min(99, int(frac * 100)), job_service.now_iso()))
                    if inserted:
                        job_service.add_log(
                            job_id,
                            f"Lead {b_idx + 1}/{b_total} in {c}, {s}: {data.get('business_name') or 'Unknown'}",
                            cur,
                        )
                    return "running", inserted

                st2, inserted = await _db(_save)
                if st2 != "running":
                    stop_reason = st2
                    return
                seen_keys.add(key)
                if inserted:
                    city_new += 1
                    result_count += 1
                else:
                    city_dupes += 1

            async def _should_stop():
                return stop_reason is not None

            timed_out = False
            try:
                if city_limit:
                    filter_options = {"required_fields": required_fields} if required_fields else {}
                    if exact_lead_details:
                        filter_options["missing_fields"] = missing_fields
                    await asyncio.wait_for(
                        scraper.scrape_location(
                            category, city, state, city_limit,
                            on_result=_on_result, should_stop=_should_stop, exclude_keys=seen_keys,
                            **filter_options,
                        ),
                        timeout=unit_timeout,
                    )
            except asyncio.TimeoutError:
                timed_out = True
                logger.error(f"City scraping timed out after {int(unit_timeout)}s for {city}, {state}")

            if stop_reason:
                break

            def _post_city(conn, cur, i=idx, c=city, s=state, to=timed_out, new=city_new, dup=city_dupes):
                nonlocal failed_cities
                fails = failed_cities + (1 if to else 0)
                _owned_update(
                    cur, "completed_cities = ?, failed_cities = ?, progress = ?, heartbeat_at = ?",
                    (i + 1, fails, min(99, int((i + 1) / max(1, total) * 100)), job_service.now_iso()),
                )
                if to:
                    job_service.add_log(
                        job_id,
                        f"Timeout scraping {c}, {s} after {int(unit_timeout)}s - kept {new} leads found before the timeout",
                        cur,
                    )
                # NOTE: "Found N businesses in" is parsed by requeue for legacy jobs; keep the prefix.
                job_service.add_log(
                    job_id,
                    f"Found {new} businesses in {c}, {s}" + (f" ({dup} duplicates skipped)" if dup else ""),
                    cur,
                )
                failed_cities = fails

            await _db(_post_city)
            if filtered:
                job["_lead_counts"][city_key] = already_saved + city_new
            logger.info(f"Job {job_id}: {city}, {state} done ({city_new} new, {city_dupes} duplicates)")
            await asyncio.sleep(1)

        # ---- terminal state -------------------------------------------------
        if stop_reason == "lost":
            logger.warning("Job %s: lease lost; another worker continues it", job_id)
            return
        if stop_reason == "deleted":
            return
        if stop_reason in ("cancelled", "failed"):
            def _stopped_log(conn, cur):
                job_service.add_log(job_id, f"Job stopped ({stop_reason}). {result_count} leads kept.", cur)
            await _db(_stopped_log)
        else:
            all_failed = total > 0 and failed_cities >= total and result_count == 0
            final_status = "failed" if all_failed else "completed"

            def _finish(conn, cur):
                now_s = job_service.now_iso()
                if all_failed:
                    _owned_update(
                        cur, "status = 'failed', error = ?, completed_at = ?, heartbeat_at = ?",
                        ("Every city timed out without results", now_s, now_s),
                    )
                    job_service.add_log(job_id, "Job failed: every city timed out without results", cur)
                else:
                    _owned_update(cur, "status = 'completed', progress = 100, completed_at = ?, heartbeat_at = ?",
                                  (now_s, now_s))
                    summary = f"Job completed. Total businesses found: {result_count}"
                    if failed_cities:
                        summary += f" ({failed_cities} of {total} cities timed out)"
                    job_service.add_log(job_id, summary, cur)

            await _db(_finish)
            record_job_activity_event(
                job_id=job_id, user_id=user_id,
                event_type="job_completed" if final_status == "completed" else "job_failed",
                job_status=final_status, job_type=category, result_count=result_count,
                metadata={"total_cities": total, "failed_cities": failed_cities,
                          "max_results_per_city": max_results},
            )
            record_audit_event(f"job.{'complete' if final_status == 'completed' else 'failed'}",
                               actor_user_id=user_id, target_type="job", target_id=job_id,
                               after={"status": final_status, "results": result_count})
            logger.info(f"Job {job_id} {final_status}. Leads: {result_count}")

    except _LostOwnership:
        logger.warning("Job %s: lease lost mid-write; another worker continues it", job_id)
        return
    except Exception as e:
        logger.exception(f"Job {job_id} failed with error: {repr(e)}")
        err = f"{type(e).__name__}: {str(e)[:500]}"

        def _fail(conn, cur):
            now_s = job_service.now_iso()
            cur.execute(
                "UPDATE jobs SET status = 'failed', error = ?, completed_at = ? " + owned_sql,
                (err, now_s, job_id, worker_id),
            )
            if cur.rowcount == 1:
                job_service.add_log(job_id, f"Job failed: {err}", cur)

        try:
            await _db(_fail, retries=5)
        except Exception as db_err:
            # Leave it 'running': the heartbeat stops, and the recovery sweep
            # requeues or fails it. Never strand it silently.
            logger.critical(f"Could not record failure for job {job_id}: {db_err!r}")
        try:
            record_job_activity_event(job_id=job_id, user_id=user_id, event_type="job_failed",
                                      job_status="failed", job_type=category, result_count=result_count,
                                      error_message=err)
            record_audit_event("job.failed", actor_user_id=user_id, target_type="job", target_id=job_id,
                               status="failure", failure_reason=err, after={"status": "failed"})
        except Exception as _ae:
            logger.error(f"Failed to record job failure events: {repr(_ae)}")
    finally:
        if hb_task:
            hb_task.cancel()
        try:
            await scraper.close()
        except Exception:
            pass
        # Settlement is idempotent and ignores active jobs. Always attempt it:
        # a heartbeat racing with the terminal write can report lost ownership
        # just as this worker completes, but credits must still settle.
        try:
            await asyncio.to_thread(job_service.settle_job_credits, job_id)
        except Exception as exc:
            logger.error("Settlement for job %s failed (sweep will retry): %r", job_id, exc)

# ==================== JOB ENDPOINTS ====================

_job_runner = None  # set at startup when JOB_RUNNER_MODE=inprocess


def _clean_cities(raw: List[str]) -> List[str]:
    cities = [str(c).strip() for c in raw if str(c).strip()]
    if not cities:
        raise HTTPException(status_code=422, detail="Add at least one target city")
    too_long = [c for c in cities if len(c) > 200]
    if too_long:
        raise HTTPException(status_code=422, detail="City entries must be 200 characters or fewer")
    return cities


@app.post("/api/jobs")
async def create_scraping_job(
    job_request: ScrapingRequest,
    req: Request,
    current_user: dict = Depends(get_current_user)
):
    """Create a scraping job: charge credits and enqueue in one transaction.

    Send an ``Idempotency-Key`` header (8-64 chars). Retrying with the same key
    returns the originally created job and never charges twice, so clients can
    safely retry after a timeout or dropped connection.
    """
    import job_service

    user_id = current_user["id"]
    category = job_request.category.strip()
    if not category:
        raise HTTPException(status_code=422, detail="Enter a lead category")
    cities = _clean_cities(job_request.cities_data)
    source = job_request.source
    if source == meta_ads.SOURCE_META_ADS:
        # Active Advertisers is an admin tool: enforced here, not only in the app.
        if _user_role_level(current_user) < ROLE_HIERARCHY["admin"]:
            raise HTTPException(status_code=403, detail="Active Advertisers is available to admins only")
        try:
            cities = meta_ads.normalize_units(cities)
        except meta_ads.UnitError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

    try:
        key = job_service.normalize_idempotency_key(
            req.headers.get("idempotency-key") or job_request.idempotency_key
        )
        outcome = await asyncio.to_thread(
            job_service.create_job_atomic,
            user_id=user_id,
            category=category,
            cities=cities,
            max_results_per_city=job_request.max_results_per_city,
            idempotency_key=key,
            required_fields=job_request.required_fields,
            exact_lead_details=job_request.exact_lead_details,
            source=source,
        )
    except job_service.JobCreateError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    job_id = outcome["job_id"]
    if not outcome["replayed"]:
        credit_cost = outcome["credit_cost"]
        record_job_activity_event(
            job_id=job_id, user_id=user_id, event_type="job_created", job_status="pending",
            job_type=category, result_count=0,
            metadata={"cities": len(cities), "max_results_per_city": job_request.max_results_per_city,
                      "credit_cost": credit_cost, "credit_balance_after": outcome["balance_after"]},
        )
        try:
            increment_rate_limit(user_id)  # informational counter for admin views
        except Exception:
            pass
        record_audit_event(
            "job.create", request_id=req.state.request_id, actor_user_id=user_id,
            actor_username=current_user["username"], target_type="job", target_id=job_id,
            after={"category": category, "cities": len(cities), "credit_cost": credit_cost, "source": source},
            ip_address=req.state.client_ip, user_agent=req.state.user_agent,
        )
        if _job_runner is not None:
            _job_runner.notify()

    def _read(conn, cur):
        job = job_service.fetch_job_row(cur, job_id, user_id)
        return job_service.job_payload(cur, job, include_results=False) if job else None

    payload = await asyncio.to_thread(_db_block, _read)
    if payload is None:
        raise HTTPException(status_code=500, detail="Job was created but could not be read back")
    payload["idempotent_replay"] = bool(outcome["replayed"])
    payload["credit_balance"] = outcome["balance_after"]
    payload["credit_cost"] = payload["credit_charged"]
    return payload


def _can_manage_job(job_user_id, current_user: dict) -> bool:
    return job_user_id == current_user["id"] or _user_role_level(current_user) >= ROLE_HIERARCHY["admin"]


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_scraping_job(
    job_id: str,
    request: Request,
    current_user: dict = Depends(get_current_user),
):
    """Cancel a pending/running job.

    The worker notices within one business page (or one heartbeat) and stops;
    leads already found are kept and undelivered work is refunded once.
    """
    import job_service

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT user_id, status, category FROM jobs WHERE job_id = ?", (job_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Job not found")

    job_user_id, status_value, job_category = row[0], row[1], (row[2] or "unknown")
    if not _can_manage_job(job_user_id, current_user):
        conn.close()
        raise HTTPException(status_code=404, detail="Job not found")

    if status_value in ("completed", "failed", "cancelled"):
        conn.close()
        return {"message": f"Job already {status_value}", "status": status_value}

    now = datetime.now().isoformat()
    cursor.execute(
        "UPDATE jobs SET status = 'cancelled', error = ?, completed_at = ? "
        "WHERE job_id = ? AND status IN ('pending', 'running')",
        ("Cancelled by user", now, job_id),
    )
    changed = cursor.rowcount == 1
    if changed:
        cursor.execute(
            "INSERT INTO job_logs (job_id, log_message, created_at) VALUES (?, ?, ?)",
            (job_id, "Cancellation requested by user", now),
        )
    conn.commit()
    conn.close()

    if not changed:
        return {"message": "Job already finished", "status": "unknown"}

    # A job that never started has no worker to settle it: settle now.
    if status_value == "pending":
        try:
            await asyncio.to_thread(job_service.settle_job_credits, job_id)
        except Exception as exc:
            logger.error("Settlement after cancel failed for %s: %r", job_id, exc)

    record_audit_event(
        "job.cancel", request_id=request.state.request_id, actor_user_id=current_user["id"],
        actor_username=current_user["username"], target_type="job", target_id=job_id,
        before={"status": status_value}, after={"status": "cancelled"},
        ip_address=request.state.client_ip, user_agent=request.state.user_agent,
    )
    record_job_activity_event(
        job_id=job_id, user_id=job_user_id, event_type="job_cancelled", job_status="cancelled",
        job_type=str(job_category), error_message="Cancelled by user",
        metadata={"cancelled_by_user_id": current_user["id"],
                  "cancelled_by_username": current_user.get("username")},
    )
    return {"message": "Cancellation requested", "status": "cancelled"}


@app.delete("/api/jobs/{job_id}")
async def delete_scraping_job(
    job_id: str,
    request: Request,
    current_user: dict = Depends(get_current_user),
):
    """Delete a completed/failed/cancelled job and its results/logs (owner or admin)."""
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT user_id, status, category FROM jobs WHERE job_id = ?", (job_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Job not found")

    job_user_id, status_value, category = row[0], row[1], row[2]
    if not _can_manage_job(job_user_id, current_user):
        conn.close()
        raise HTTPException(status_code=404, detail="Job not found")

    if status_value in ("pending", "running"):
        conn.close()
        raise HTTPException(
            status_code=409,
            detail="Job is running. Cancel it first, then delete.",
        )

    # Results/logs are removed explicitly: SQLite connections in this app do not
    # always enforce ON DELETE CASCADE for rows created before foreign keys were on.
    cursor.execute("DELETE FROM results WHERE job_id = ?", (job_id,))
    cursor.execute("DELETE FROM job_logs WHERE job_id = ?", (job_id,))
    cursor.execute("DELETE FROM jobs WHERE job_id = ?", (job_id,))
    conn.commit()
    conn.close()

    record_audit_event(
        "job.delete", request_id=request.state.request_id, actor_user_id=current_user["id"],
        actor_username=current_user["username"], target_type="job", target_id=job_id,
        before={"status": status_value, "category": category},
        ip_address=request.state.client_ip, user_agent=request.state.user_agent,
    )
    return {"message": "Job deleted"}


@app.get("/api/jobs/active")
async def get_active_jobs(current_user: dict = Depends(get_current_user)):
    """Pending/running jobs of the current user (lets a refreshed page reattach)."""
    import job_service

    def _read(conn, cur):
        cur.execute(
            "SELECT job_id FROM jobs WHERE user_id = ? AND status IN ('pending', 'running') "
            "ORDER BY created_at DESC LIMIT 10",
            (current_user["id"],),
        )
        out = []
        for (jid,) in cur.fetchall():
            job = job_service.fetch_job_row(cur, jid, current_user["id"])
            if job:
                out.append(job_service.job_payload(cur, job, include_results=False, log_limit=200))
        return out

    jobs = await asyncio.to_thread(_db_block, _read)
    return {"jobs": jobs, "server_time": job_service.server_time_api()}


@app.get("/api/jobs/{job_id}")
async def get_job_status(
    job_id: str,
    include_results: bool = True,
    logs_after: Optional[int] = None,
    current_user: dict = Depends(get_current_user),
):
    """Job status.

    Pollers should pass ``include_results=false`` and ``logs_after=<next_log_cursor>``
    so each poll transfers only counters and new log lines.
    """
    import job_service

    def _read(conn, cur):
        job = job_service.fetch_job_row(cur, job_id, current_user["id"])
        if not job:
            return None
        return job_service.job_payload(cur, job, include_results=include_results, logs_after=logs_after)

    payload = await asyncio.to_thread(_db_block, _read)
    if payload is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return payload

_JOB_LIST_STATUS_FILTERS = {
    "all": None,
    "active": ("pending", "running"),
    "completed": ("completed",),
    "cancelled": ("cancelled",),
    "failed": ("failed",),
}


_JOB_LIST_SORTS = {
    "newest": "j.created_at DESC, j.id DESC",
    "oldest": "j.created_at ASC, j.id ASC",
    "most_leads": "result_count DESC, j.created_at DESC, j.id DESC",
}


def _like_param(text: str) -> str:
    """Case-folded LIKE pattern with ! as the (portable) escape character."""
    t = text.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    return f"%{t}%"


def _list_bound(value: Optional[str], name: str) -> Optional[str]:
    """ISO instant from the client -> stored (naive server-local) text form."""
    if not value:
        return None
    from job_service import _parse_local

    dt = _parse_local(value)
    if dt is None:
        raise HTTPException(status_code=422, detail=f"{name} must be an ISO date-time")
    return dt.isoformat(timespec="seconds")


@app.get("/api/jobs")
async def get_user_jobs(
    limit: Optional[int] = Query(None, ge=1, le=100),
    offset: int = Query(0, ge=0),
    status_filter: Optional[str] = Query(None, alias="status"),
    q: Optional[str] = Query(None, max_length=200),
    created_from: Optional[str] = Query(None, alias="from"),
    created_to: Optional[str] = Query(None, alias="to"),
    sort: str = Query("newest"),
    current_user: dict = Depends(get_current_user),
):
    """Jobs of the current user. Filtering, sorting and paging all run here.

    - ``q``: case-insensitive text match on category, city names or job id.
    - ``from`` / ``to``: ISO instants (the client sends local-day boundaries);
      ``from`` inclusive, ``to`` exclusive, on ``created_at``.
    - ``status``: all | active | completed | cancelled | failed (active = pending + running).
    - ``sort``: newest (default) | oldest | most_leads.
    - ``limit`` (1-100) / ``offset`` page the filtered list. Without ``limit``
      every matching job is returned (backward compatible).
    Response: ``total`` = jobs matching every filter; ``counts`` = per status
    tab for the q/date filters; ``overall_total`` = all of the user's jobs.
    ``country`` / ``region`` are derived at read time and never written back.
    """
    import job_service

    key = (status_filter or "all").strip().lower()
    if key not in _JOB_LIST_STATUS_FILTERS:
        raise HTTPException(
            status_code=422,
            detail="status must be one of: " + ", ".join(_JOB_LIST_STATUS_FILTERS),
        )
    sort_key = (sort or "newest").strip().lower()
    if sort_key not in _JOB_LIST_SORTS:
        raise HTTPException(status_code=422, detail="sort must be one of: " + ", ".join(_JOB_LIST_SORTS))
    wanted = _JOB_LIST_STATUS_FILTERS[key]
    user_id = current_user["id"]
    lower_bound = _list_bound(created_from, "from")
    upper_bound = _list_bound(created_to, "to")
    text = (q or "").strip()

    # Filters shared by the tab counts and the list (everything except status).
    base_where = "j.user_id = ?"
    base_params: List = [user_id]
    created_expr = "REPLACE(j.created_at, ' ', 'T')"  # rows may use either separator
    if lower_bound:
        base_where += f" AND {created_expr} >= ?"
        base_params.append(lower_bound)
    if upper_bound:
        base_where += f" AND {created_expr} < ?"
        base_params.append(upper_bound)
    if text:
        folded = text.casefold()
        # cities_data is JSON text with non-ASCII escaped (json.dumps default),
        # so match the escaped spelling there as well as the plain one.
        escaped = json.dumps(folded)[1:-1]
        base_where += (
            " AND (LOWER(j.category) LIKE ? ESCAPE '!' OR LOWER(j.cities_data) LIKE ? ESCAPE '!'"
            " OR LOWER(j.cities_data) LIKE ? ESCAPE '!' OR LOWER(j.job_id) LIKE ? ESCAPE '!')"
        )
        base_params.extend([_like_param(folded), _like_param(escaped), _like_param(folded), _like_param(folded)])
        # A country name ("Canada", "United Kingdom") matches searches whose
        # stored "City, Region" strings end in one of that country's regions.
        from locations import country_query_suffixes

        suffixes = country_query_suffixes(text)
        if suffixes:
            terms = []
            for suffix in suffixes:
                tail = json.dumps(", " + suffix.casefold())[1:-1] + '"'
                terms.append("LOWER(j.cities_data) LIKE ? ESCAPE '!'")
                base_params.append("%" + _like_param(tail)[1:-1] + "%")
            base_where = base_where[:-1] + " OR " + " OR ".join(terms) + ")"

    conn = get_db()
    try:
        cursor = conn.cursor()

        cursor.execute("SELECT COUNT(*) FROM jobs j WHERE j.user_id = ?", (user_id,))
        overall_total = int((cursor.fetchone() or [0])[0] or 0)

        cursor.execute(f"SELECT j.status, COUNT(*) FROM jobs j WHERE {base_where} GROUP BY j.status",
                       tuple(base_params))
        per_status = {str(r[0]): int(r[1] or 0) for r in cursor.fetchall()}
        counts = {
            "all": sum(per_status.values()),
            "active": per_status.get("pending", 0) + per_status.get("running", 0),
            "completed": per_status.get("completed", 0),
            "cancelled": per_status.get("cancelled", 0),
            "failed": per_status.get("failed", 0),
        }
        total = counts["all"] if wanted is None else sum(per_status.get(s, 0) for s in wanted)

        where = base_where
        params: List = list(base_params)
        if wanted is not None:
            where += " AND j.status IN (" + ",".join("?" * len(wanted)) + ")"
            params.extend(wanted)
        page_sql = ""
        if limit is not None:
            page_sql = f" LIMIT {int(limit)} OFFSET {int(offset)}"
        elif offset:
            page_sql = f" LIMIT 1000000 OFFSET {int(offset)}"

        cursor.execute(f"""
            SELECT j.job_id, j.category, j.status, j.progress,
                   j.total_cities, j.credit_estimate, j.credit_charged,
                   j.created_at, j.completed_at, j.cities_data,
                   (SELECT COUNT(*) FROM results r WHERE r.job_id = j.job_id) AS result_count,
                   j.completed_cities, j.credit_refunded, j.error, j.current_city,
                   j.max_results_per_city, j.failed_cities, j.settled_at, j.required_fields, j.exact_lead_details,
                   j.source
            FROM jobs j WHERE {where} ORDER BY {_JOB_LIST_SORTS[sort_key]}{page_sql}
        """, tuple(params))

        job_rows = cursor.fetchall()
        job_ids = [row[0] for row in job_rows]
        lead_counts = job_service.lead_counts_by_city(cursor, job_ids)
        timeouts = job_service.timed_out_keys_by_job(cursor, job_ids)

        # Top city per job (most saved leads).
        top_cities = {}
        if job_ids:
            placeholders = ",".join("?" * len(job_ids))
            cursor.execute(f"""
                SELECT job_id, city, state, COUNT(*) as cnt
                FROM results
                WHERE job_id IN ({placeholders}) AND city IS NOT NULL AND city != ''
                GROUP BY job_id, city, state
                ORDER BY job_id, cnt DESC
            """, job_ids)
            for tc_row in cursor.fetchall():
                jid = tc_row[0]
                if jid not in top_cities:
                    city_name = tc_row[1]
                    state_name = tc_row[2] or ""
                    label = f"{city_name}, {state_name}" if state_name else city_name
                    top_cities[jid] = {"name": label, "count": tc_row[3]}
    finally:
        conn.close()

    from job_service import parse_cities

    jobs = []
    for row in job_rows:
        job_id = row[0]
        cities = parse_cities(row[9])
        result_count = row[10] or 0
        tc = top_cities.get(job_id)
        top_city_text = f"{tc['name']} ({tc['count']})" if tc else None
        outcomes = job_service.city_outcomes(
            cities,
            status=row[2],
            completed_cities=int(row[11] or 0),
            lead_counts=lead_counts.get(job_id, {}),
            timed_out=timeouts.get(job_id, set()),
        )

        jobs.append({
            "job_id": job_id,
            "category": row[1],
            "status": row[2],
            "progress": row[3],
            "total_cities": row[4],
            "credit_estimate": row[5],
            "credit_charged": row[6],
            "created_at": _api_ts(row[7]),
            "completed_at": _api_ts(row[8]),
            "cities": cities,
            "result_count": result_count,
            "top_city": top_city_text,
            "completed_cities": int(row[11] or 0),
            "credit_refunded": int(row[12] or 0),
            "error": row[13],
            "current_city": row[14] or "",
            "max_results_per_city": int(row[15]) if row[15] is not None else None,
            "failed_cities": int(row[16] or 0),
            "settled": bool(row[17]),
            "required_fields": job_service.parse_required_fields(row[18]),
            "exact_lead_details": bool(row[19]),
            "source": row[20] or "maps",
            "settled_at": _api_ts(row[17]),
            "city_summary": outcomes["city_summary"],
            **_derive_job_location(cities),
        })

    return {
        "jobs": jobs,
        "total": total,
        "counts": counts,
        "overall_total": overall_total,
        "sort": sort_key,
    }

@app.get("/api/jobs/{job_id}/results")
async def get_job_results(job_id: str, current_user: dict = Depends(get_current_user)):
    """Get scraping results"""
    import job_service

    conn = get_db()
    cursor = conn.cursor()

    # Verify job ownership
    cursor.execute("SELECT user_id FROM jobs WHERE job_id = ?", (job_id,))
    job = cursor.fetchone()
    if not job or job[0] != current_user["id"]:
        conn.close()
        raise HTTPException(status_code=404, detail="Job not found")

    # Get results (lead_id / lead_key: see job_service.RESULT_API_COLUMNS)
    cursor.execute(
        f"SELECT {job_service.RESULT_API_COLUMNS} FROM results WHERE job_id = ? ORDER BY id",
        (job_id,),
    )
    results = [job_service.result_api_dict(row) for row in cursor.fetchall()]

    conn.close()

    return {
        "job_id": job_id,
        "total_results": len(results),
        "results": results
    }

# --- Export hardening (D4) -------------------------------------------------
# Scraped strings are untrusted: a business name such as '=HYPERLINK(...)' must
# never become a formula, control characters must not crash openpyxl, and only
# well-formed http(s)/mailto targets become hyperlinks.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_SHEET_TITLE_FORBIDDEN_RE = re.compile(r"[\[\]:*?/\\]")
_EXPORT_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")


def _xlsx_clean(value) -> str:
    """str(value) without the control characters openpyxl rejects."""
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

    if value is None:
        return ""
    return ILLEGAL_CHARACTERS_RE.sub("", str(value))


def _xlsx_set_text(cell, value) -> None:
    """Store ``value`` as literal text. Values that a spreadsheet would read as a
    formula keep their exact text (no apostrophe prefix) but are typed as string
    with the Text number format, so '+1 555 0100' still reads naturally."""
    text = _xlsx_clean(value)
    cell.value = text
    if text.startswith(_FORMULA_PREFIXES):
        cell.data_type = "s"
        cell.number_format = "@"


def _safe_http_url(value) -> Optional[str]:
    from urllib.parse import urlparse

    text = _xlsx_clean(value).strip()
    if not text or any(ch.isspace() for ch in text):
        return None
    try:
        parsed = urlparse(text)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return text


def _safe_email(value) -> Optional[str]:
    text = _xlsx_clean(value).strip()
    return text if text and len(text) <= 254 and _EXPORT_EMAIL_RE.match(text) else None


def safe_sheet_title(raw: str) -> str:
    """Excel sheet name: no []:*?/\\ or control characters, no leading/trailing
    apostrophe, at most 31 characters, never blank or the reserved 'History'."""
    title = _SHEET_TITLE_FORBIDDEN_RE.sub("", _xlsx_clean(raw))
    title = re.sub(r"[\t\r\n]", " ", title).strip().strip("'").strip()
    title = title[:31].strip().strip("'").strip()
    if not title or title.lower() == "history":
        return "Leads"
    return title


def safe_download_filename(*parts: str) -> str:
    """ASCII letters, digits, '-' and '_' only, ending in '.xlsx'."""
    import unicodedata

    raw = "_".join(p for p in parts if p)
    ascii_text = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii")
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", ascii_text)
    stem = re.sub(r"_+", "_", stem).strip("_-")[:100].strip("_-")
    return f"{stem or 'Leads'}.xlsx"


def create_formatted_xlsx(results: List[Dict], category: str, location: str) -> bytes:
    """Create a professionally formatted Excel file"""
    # openpyxl is relatively heavy; keep import local to avoid slowing API cold-start.
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

    wb = Workbook()
    ws = wb.active

    # Generate sheet title from category and location (Excel rules enforced).
    ws.title = safe_sheet_title(f"{location}_{category}".replace(" ", "_"))

    # Define styles
    header_font = Font(name='Calibri', size=12, bold=True, color='FFFFFF')
    header_fill = PatternFill(start_color='4472C4', end_color='4472C4', fill_type='solid')
    header_alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)

    cell_font = Font(name='Calibri', size=11)
    cell_alignment = Alignment(horizontal='left', vertical='center', wrap_text=True)
    link_font = Font(name='Calibri', size=11, color='0563C1', underline='single')

    thin_border = Border(
        left=Side(style='thin', color='D9D9D9'),
        right=Side(style='thin', color='D9D9D9'),
        top=Side(style='thin', color='D9D9D9'),
        bottom=Side(style='thin', color='D9D9D9')
    )

    # Define column headers and widths
    headers = [
        '#',
        'Business Name',
        'Phone',
        'Website',
        'Email',
        'Address',
        'City',
        'State',
        'Google Maps',
    ]
    col_widths = [5, 35, 18, 36, 34, 50, 20, 15, 45]
    has_ads = any(r.get('ad_url') for r in results)  # Active Advertisers searches
    if has_ads:
        headers.append('Active Ad')
        col_widths.append(18)

    # Write headers
    for col, (header, width) in enumerate(zip(headers, col_widths), 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_alignment
        cell.border = thin_border
        ws.column_dimensions[cell.column_letter].width = width

    # Set row height for header
    ws.row_dimensions[1].height = 25

    def text_cell(row_idx, col, value, font=cell_font):
        cell = ws.cell(row=row_idx, column=col)
        _xlsx_set_text(cell, value)
        cell.font = font
        cell.alignment = cell_alignment
        cell.border = thin_border
        return cell

    # Write data
    for row_idx, result in enumerate(results, 2):
        # Row number
        cell = ws.cell(row=row_idx, column=1, value=row_idx - 1)
        cell.font = cell_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = thin_border

        text_cell(row_idx, 2, result.get('business_name') or 'N/A', Font(name='Calibri', size=11, bold=True))
        text_cell(row_idx, 3, result.get('phone') or 'N/A')

        # Website (hyperlink only for well-formed http(s) URLs)
        website = result.get('website') or 'N/A'
        cell = text_cell(row_idx, 4, website)
        url = _safe_http_url(website)
        if url:
            cell.hyperlink = url
            cell.font = link_font

        # Email (mailto only for well-formed addresses)
        email = result.get('email') or 'N/A'
        cell = text_cell(row_idx, 5, email)
        addr = _safe_email(email)
        if addr:
            cell.hyperlink = f"mailto:{addr}"
            cell.font = link_font

        text_cell(row_idx, 6, result.get('address') or 'N/A')
        text_cell(row_idx, 7, result.get('city') or 'N/A')
        text_cell(row_idx, 8, result.get('state') or 'N/A')

        # Google Maps URL (as hyperlink)
        maps_url = _safe_http_url(result.get('google_maps_url'))
        cell = ws.cell(row=row_idx, column=9)
        if maps_url:
            cell.value = 'View on Maps'
            cell.hyperlink = maps_url
            cell.font = link_font
        else:
            cell.value = 'N/A'
            cell.font = cell_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = thin_border

        if has_ads:
            ad_link = _safe_http_url(result.get('ad_url'))
            cell = ws.cell(row=row_idx, column=10)
            if ad_link:
                cell.value = 'View ad'
                cell.hyperlink = ad_link
                cell.font = link_font
            else:
                cell.value = 'N/A'
                cell.font = cell_font
            cell.alignment = Alignment(horizontal='center', vertical='center')
            cell.border = thin_border

        # Alternate row coloring
        if row_idx % 2 == 0:
            alt_fill = PatternFill(start_color='F2F2F2', end_color='F2F2F2', fill_type='solid')
            for col in range(1, len(headers) + 1):
                ws.cell(row=row_idx, column=col).fill = alt_fill

    # Freeze the header row
    ws.freeze_panes = 'A2'

    # Add auto-filter
    ws.auto_filter.ref = f"A1:{ws.cell(row=1, column=len(headers)).column_letter}{len(results) + 1}"

    # Save to bytes
    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return output.getvalue()


@app.get("/api/jobs/{job_id}/download")
async def download_results(job_id: str, current_user: dict = Depends(get_current_user)):
    """Download saved leads as a formatted Excel (.xlsx) file.

    Completed, cancelled and failed searches can be downloaded as long as at
    least one lead was saved (partial results are still paid-for leads).
    """
    import job_service

    conn = get_db()
    try:
        cursor = conn.cursor()

        # Verify job ownership and get job details
        cursor.execute("SELECT status, category FROM jobs WHERE job_id = ? AND user_id = ?",
                       (job_id, current_user["id"]))
        job = cursor.fetchone()
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")

        if job[0] not in job_service.TERMINAL_STATUSES:
            raise HTTPException(status_code=409, detail="This search is still running")

        category = job[1] or "Business"

        cursor.execute(
            f"SELECT {job_service.RESULT_COLUMNS}, ad_url FROM results WHERE job_id = ? ORDER BY id", (job_id,))
        rows = cursor.fetchall()
    finally:
        conn.close()

    if not rows:
        raise HTTPException(status_code=404, detail="No leads were saved for this search")

    results = []
    cities_set = set()
    for row in rows:
        results.append({
            "business_name": row[0],
            "phone": row[1],
            "website": row[2],
            "email": row[3],
            "address": row[4],
            "category": row[5],
            "city": row[6],
            "state": row[7],
            "google_maps_url": row[8],
            "ad_url": row[9],
        })
        if row[6]:
            cities_set.add(row[6])

    # Generate location name for filename
    if len(cities_set) == 1:
        location = str(list(cities_set)[0]).replace(" ", "_")
    elif len(cities_set) > 1:
        location = f"{len(cities_set)}_Cities"
    else:
        location = "Results"

    # Create formatted Excel file
    xlsx_bytes = create_formatted_xlsx(results, category, location)
    xlsx_base64 = base64.b64encode(xlsx_bytes).decode('utf-8')

    # Filename: Location_Category.xlsx (e.g., "City_of_London_Hotels.xlsx"), ASCII-safe.
    filename = safe_download_filename(location, category)

    return {
        "filename": filename,
        "content": xlsx_base64,
        "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "encoding": "base64"
    }

# ==================== PAYMENTS & SUBSCRIPTIONS ====================

_payment_processor = PaymentProcessor()
_pricing_engine = PricingEngine()
_promo_service = PromoService()
_subscription_manager = SubscriptionManager()
_webhook_handler = WebhookHandler()
_coinbase_service = CoinbaseCommerceService()


@app.get("/api/payments/packages")
async def get_credit_packages(current_user: dict = Depends(get_current_user)):
    """List active credit packages"""
    from db.payment_crud import list_active_packages

    packages = []
    for row in list_active_packages():
        # credit_packages schema: (id, name, credits, base_price_cents, display_price_cents, discount_percentage,
        #                          tier_id, is_active, is_featured, features, created_at, updated_at)
        features = None
        try:
            features = json.loads(row[9]) if row[9] else None
        except Exception:
            features = None

        packages.append({
            "id": row[0],
            "name": row[1],
            "credits": row[2],
            "base_price_cents": row[3],
            "display_price_cents": row[4],
            "discount_percentage": row[5],
            "tier_id": row[6],
            "is_active": bool(row[7]),
            "is_featured": bool(row[8]),
            "features": features,
        })

    return packages


@app.get("/api/public/credit-packs")
async def public_credit_packs():
    """Active credit packs and list prices for the public pricing section (no account needed).

    Uses the same price rule as checkout (display price when set, otherwise base price minus the
    pack discount). Per-user tier pricing, if any, is applied at checkout and shown there.
    """
    from db.payment_crud import list_active_packages

    packs = []
    for row in list_active_packages():
        base, display, discount = int(row[3] or 0), int(row[4] or 0), float(row[5] or 0)
        price = display if display > 0 else max(0, base - int(round(base * discount / 100.0)))
        packs.append({"id": row[0], "name": row[1], "credits": int(row[2] or 0),
                      "price_cents": price, "is_featured": bool(row[8])})
    return {"currency": config.SAFEPAY_CHARGE_CURRENCY, "packs": packs}


@app.get("/api/payments/packages/{package_id}")
async def get_credit_package_details(package_id: int, current_user: dict = Depends(get_current_user)):
    """Get a single credit package"""
    from db.payment_crud import get_credit_package

    row = get_credit_package(package_id)
    if not row or not bool(row[7]):
        raise HTTPException(status_code=404, detail="Package not found")

    features = None
    try:
        features = json.loads(row[9]) if row[9] else None
    except Exception:
        features = None

    return {
        "id": row[0],
        "name": row[1],
        "credits": row[2],
        "base_price_cents": row[3],
        "display_price_cents": row[4],
        "discount_percentage": row[5],
        "tier_id": row[6],
        "is_active": bool(row[7]),
        "is_featured": bool(row[8]),
        "features": features,
    }


@app.post("/api/payments/calculate-price")
async def calculate_price(req: PriceCalcRequest, current_user: dict = Depends(get_current_user)):
    """Calculate final price for a credit package (tier + promo + tax)"""
    try:
        price = _pricing_engine.calculate_for_package(
            user_id=current_user["id"],
            package_id=req.package_id,
            quantity=req.quantity,
            promo_code=req.promo_code,
        )
        return {
            "subtotal_cents": price["subtotal_cents"],
            "discount_cents": price["discount_cents"],
            "tax_cents": price["tax_cents"],
            "total_cents": price["total_cents"],
            "credits_to_receive": price["credits_to_receive"],
            "bonus_credits": price["bonus_credits"],
            "promo_code_applied": price["promo"].code if price.get("promo") else None,
            "pricing_tier": price["tier"].name if price.get("tier") else None,
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/payments/checkout-config")
async def get_checkout_config(current_user: dict = Depends(get_current_user)):
    """What the checkout screen may offer this user (no secrets)."""
    available, reason, env = safepay_checkout.checkout_availability(current_user)
    return {
        "provider": "safepay",
        "environment": env,
        "currency": config.SAFEPAY_CHARGE_CURRENCY,
        "checkout_available": available,
        "unavailable_reason": reason,
    }


@app.post("/api/payments/purchase")
async def purchase_credits(req: PurchaseRequest, current_user: dict = Depends(get_current_user)):
    """Start a Safepay hosted checkout for a credit package.

    Credits are NOT granted here or on the browser return; only a verified Safepay
    webhook or a server-to-server tracker lookup completes the purchase.
    """
    provider = (req.payment_provider or req.provider or "safepay").strip().lower()
    if provider != "safepay":
        raise HTTPException(status_code=410, detail="This payment method is no longer available. Please pay by card.")
    if req.quantity != 1:
        raise HTTPException(status_code=400, detail="quantity must be 1")
    try:
        return await asyncio.to_thread(
            lambda: safepay_checkout.start_package_checkout(
                user=current_user,
                package_id=req.package_id,
                quantity=req.quantity,
                promo_code=req.promo_code,
                idempotency_key=req.idempotency_key,
            )
        )
    except safepay_checkout.CheckoutUnavailable as e:
        raise HTTPException(status_code=403, detail=str(e))
    except SafepayUnavailable:
        raise HTTPException(status_code=503, detail="Card payments are temporarily unavailable. Please try again in a few minutes.")
    except SafepayNotConfigured:
        raise HTTPException(status_code=503, detail="Card payments are not configured yet.")
    except SafepayError:
        logging.exception("Safepay checkout creation failed")
        raise HTTPException(status_code=502, detail="Could not start the card checkout. Please try again.")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/payments/safepay/{transaction_id}/status")
async def safepay_payment_status(transaction_id: str, current_user: dict = Depends(get_current_user)):
    """Status for the return page. May ask Safepay server-to-server; never trusts the browser."""
    try:
        return await asyncio.to_thread(safepay_checkout.status_for_user, transaction_id, int(current_user["id"]))
    except LookupError:
        raise HTTPException(status_code=404, detail="Transaction not found")


@app.post("/api/payments/safepay/{transaction_id}/cancel")
async def safepay_payment_cancelled(transaction_id: str, current_user: dict = Depends(get_current_user)):
    """The shopper returned through Safepay's cancel link. A tracker that was actually paid still credits."""
    try:
        return await asyncio.to_thread(safepay_checkout.cancel_by_user, transaction_id, int(current_user["id"]))
    except LookupError:
        raise HTTPException(status_code=404, detail="Transaction not found")


class PayPalCaptureRequest(BaseModel):
    transaction_id: str


@app.post("/api/payments/paypal/capture")
async def capture_paypal_order(
    req: PayPalCaptureRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Capture a PayPal order and finalize the transaction.

    This is a pragmatic "for now" flow: the UI creates an order and sends the user
    to PayPal to approve it, then calls this endpoint to capture.
    """
    from db.payment_crud import get_transaction
    from payments.paypal_service import PayPalService

    txn = get_transaction(req.transaction_id)
    if not txn or txn[2] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Transaction not found")

    provider = str(txn[3] or "").lower()
    if provider != "paypal":
        raise HTTPException(status_code=400, detail="Not a PayPal transaction")

    if str(txn[7] or "").lower() == "completed":
        return {
            "status": "completed",
            "transaction_id": req.transaction_id,
            "payment_provider": "paypal",
            "amount_cents": int(txn[5] or 0),
            "credits_purchased": int(txn[8] or 0),
            "invoice_id": txn[13],
        }

    order_id = str(txn[4] or "").strip()
    if not order_id:
        raise HTTPException(status_code=400, detail="Missing PayPal order id")

    paypal = PayPalService()
    capture = paypal.capture_order(order_id)
    status = str(capture.get("status") or "").upper()
    if status != "COMPLETED":
        raise HTTPException(status_code=400, detail=f"PayPal order not completed (status={status})")

    # Best-effort paid amount extraction
    paid_cents = None
    try:
        pu = (capture.get("purchase_units") or [])[0]
        payments = (pu.get("payments") or {})
        captures = (payments.get("captures") or [])
        cap0 = captures[0] if captures else {}
        amt = (cap0.get("amount") or {})
        value = float(amt.get("value") or 0.0)
        paid_cents = int(round(value * 100))
    except Exception:
        paid_cents = None

    result = _payment_processor.finalize_transaction_completed(
        transaction_id=req.transaction_id,
        provider_txn_id=order_id,
        provider="paypal",
        paid_amount_cents=paid_cents,
    )

    # Shape response to match frontend PaymentSuccessScreen expectations.
    return {
        **result,
        "transaction_id": req.transaction_id,
        "payment_provider": "paypal",
        "amount_cents": int(paid_cents or txn[5] or 0),
        "credits_purchased": int(txn[8] or 0),
    }


class SimplePurchaseRequest(BaseModel):
    credits: int  # Must be >= 100
    promo_code: Optional[str] = None


@app.post("/api/payments/simple-purchase")
async def simple_purchase(
    request: SimplePurchaseRequest,
    current_user: dict = Depends(get_current_user)
):
    """Retired: the Coinbase flat-rate checkout. New purchases use credit packs via Safepay."""
    raise HTTPException(status_code=410, detail="Please choose a credit pack to buy credits.")


@app.post("/api/payments/crypto/create-charge")
async def create_crypto_charge(req: PurchaseRequest, current_user: dict = Depends(get_current_user)):
    """Retired: Coinbase checkouts are closed for new purchases (existing ones still settle via webhook)."""
    raise HTTPException(status_code=410, detail="Crypto payments are no longer available. Please pay by card.")


@app.get("/api/payments/methods")
async def list_payment_methods(current_user: dict = Depends(get_current_user)):
    """List saved payment methods"""
    from db.payment_crud import get_user_payment_methods

    rows = get_user_payment_methods(current_user["id"])
    methods = []
    for r in rows:
        methods.append({
            "id": r[0],
            "user_id": r[1],
            "stripe_payment_method_id": r[2],
            "type": r[3],
            "is_default": bool(r[4]),
            "card_brand": r[5],
            "card_last4": r[6],
            "card_exp_month": r[7],
            "card_exp_year": r[8],
            "billing_name": r[9],
            "billing_email": r[10],
            "billing_address": r[11],
            "created_at": r[12],
            "updated_at": r[13],
        })
    return methods


@app.post("/api/payments/methods")
async def add_payment_method(req: AddPaymentMethodRequest, current_user: dict = Depends(get_current_user)):
    """Store a Stripe payment method ID and (best-effort) attach it to the user's Stripe customer."""
    from db.payment_crud import create_payment_method, set_default_payment_method

    # Best-effort Stripe attach + card details fetch
    card_brand = None
    card_last4 = None
    card_exp_month = None
    card_exp_year = None

    try:
        import stripe
        # If keys are left as placeholders, skip talking to Stripe.
        if config.STRIPE_SECRET_KEY and not config.STRIPE_SECRET_KEY.startswith("sk_test_..."):
            stripe.api_key = config.STRIPE_SECRET_KEY
            # Ensure customer exists
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT stripe_customer_id FROM users WHERE id = ?", (current_user["id"],))
            customer_id = cursor.fetchone()[0]
            conn.close()

            if not customer_id:
                customer = stripe.Customer.create(email=current_user["email"], metadata={"user_id": str(current_user["id"])})
                customer_id = customer["id"]
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("UPDATE users SET stripe_customer_id = ? WHERE id = ?", (customer_id, current_user["id"]))
                conn.commit()
                conn.close()

            stripe.PaymentMethod.attach(req.stripe_payment_method_id, customer=str(customer_id))
            pm = stripe.PaymentMethod.retrieve(req.stripe_payment_method_id)
            card = pm.get("card") or {}
            card_brand = card.get("brand")
            card_last4 = card.get("last4")
            card_exp_month = card.get("exp_month")
            card_exp_year = card.get("exp_year")
    except Exception:
        # Don't block storing the ID if Stripe is unreachable/misconfigured during dev.
        pass

    method_id = create_payment_method(
        user_id=current_user["id"],
        stripe_payment_method_id=req.stripe_payment_method_id,
        method_type="card",
        is_default=req.is_default,
        card_brand=card_brand,
        card_last4=card_last4,
        card_exp_month=card_exp_month,
        card_exp_year=card_exp_year,
    )

    if req.is_default:
        set_default_payment_method(current_user["id"], int(method_id))

    return {"id": int(method_id)}


@app.delete("/api/payments/methods/{method_id}")
async def remove_payment_method(method_id: int, current_user: dict = Depends(get_current_user)):
    from db.payment_crud import delete_payment_method

    # Minimal safety: delete by ID (CRUD helper doesn't verify user_id)
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT user_id, stripe_payment_method_id FROM payment_methods WHERE id = ?", (method_id,))
    row = cursor.fetchone()
    conn.close()
    if not row or row[0] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Payment method not found")

    stripe_pm_id = row[1]
    try:
        import stripe
        if config.STRIPE_SECRET_KEY and not config.STRIPE_SECRET_KEY.startswith("sk_test_..."):
            stripe.api_key = config.STRIPE_SECRET_KEY
            stripe.PaymentMethod.detach(stripe_pm_id)
    except Exception:
        pass

    ok = delete_payment_method(method_id)
    return {"deleted": bool(ok)}


@app.put("/api/payments/methods/{method_id}/default")
async def set_default_method(method_id: int, current_user: dict = Depends(get_current_user)):
    from db.payment_crud import set_default_payment_method

    ok = set_default_payment_method(current_user["id"], method_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Payment method not found")
    return {"ok": True}


@app.get("/api/payments/transactions")
async def list_my_transactions(current_user: dict = Depends(get_current_user)):
    """List current user's payment transactions"""
    from db.payment_crud import get_user_transactions

    rows = get_user_transactions(current_user["id"], limit=100)
    txns = []
    for r in rows:
        txns.append({
            "id": r[0],
            "transaction_id": r[1],
            "user_id": r[2],
            "payment_provider": r[3],
            "provider_transaction_id": r[4],
            "amount_cents": r[5],
            "currency": r[6],
            "status": r[7],
            "credits_purchased": r[8],
            "idempotency_key": r[9],
            "package_id": r[10],
            "subscription_id": r[11],
            "promo_code_id": r[12],
            "invoice_id": r[13],
            "created_at": r[14],
            "updated_at": r[15],
        })
    return {"transactions": txns}


@app.get("/api/payments/transactions/{transaction_id}")
async def get_transaction_details(transaction_id: str, current_user: dict = Depends(get_current_user)):
    """Get payment transaction details (and provider status if available)"""
    from db.payment_crud import get_transaction

    txn = get_transaction(transaction_id)
    if not txn or txn[2] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Transaction not found")

    resp = {
        "id": txn[0],
        "transaction_id": txn[1],
        "user_id": txn[2],
        "payment_provider": txn[3],
        "provider_transaction_id": txn[4],
        "amount_cents": txn[5],
        "currency": txn[6],
        "status": txn[7],
        "credits_purchased": txn[8],
        "invoice_id": txn[13],
        "created_at": txn[14],
        "updated_at": txn[15],
    }

    # Optional: enrich Coinbase status
    if resp["payment_provider"] == "coinbase" and resp.get("provider_transaction_id"):
        try:
            charge = _coinbase_service.get_charge(resp["provider_transaction_id"])
            timeline = charge.get("timeline") or []
            last_status = timeline[-1]["status"] if timeline else None
            resp["provider_status"] = last_status
        except Exception:
            resp["provider_status"] = None

    return resp


@app.get("/api/payments/crypto/status/{charge_id}")
async def get_crypto_status(charge_id: str, current_user: dict = Depends(get_current_user)):
    """Poll Coinbase Commerce charge status"""
    try:
        charge = _coinbase_service.get_charge(charge_id)
        timeline = charge.get("timeline") or []
        status_value = timeline[-1]["status"] if timeline else "NEW"
        return {"charge_id": charge_id, "status": status_value, "hosted_url": charge.get("hosted_url")}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/webhooks/stripe")
async def stripe_webhook(request: Request):
    """Stripe webhook endpoint (signature-verified)"""
    payload = await request.body()
    sig = request.headers.get("stripe-signature")
    if not sig:
        raise HTTPException(status_code=400, detail="Missing Stripe signature header")

    try:
        return _webhook_handler.handle_stripe_webhook(payload, sig)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/webhooks/coinbase")
async def coinbase_webhook(request: Request):
    """Coinbase Commerce webhook endpoint (signature-verified)"""
    payload = await request.body()
    sig = request.headers.get("x-cc-webhook-signature") or request.headers.get("X-CC-Webhook-Signature")
    if not sig:
        raise HTTPException(status_code=400, detail="Missing Coinbase signature header")

    try:
        return _webhook_handler.handle_coinbase_webhook(payload, sig)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/webhooks/safepay")
async def safepay_webhook(request: Request):
    """Safepay Payments 2.0 webhook (X-SFPY-SIGNATURE = hex HMAC-SHA512 of the body)."""
    payload = await request.body()
    sig = request.headers.get("x-sfpy-signature") or ""
    if not sig:
        raise HTTPException(status_code=401, detail="Missing Safepay signature")
    try:
        return await asyncio.to_thread(safepay_checkout.handle_webhook, payload, sig)
    except safepay_checkout.WebhookRejected as e:
        logging.warning("Safepay webhook rejected: %s", e)
        raise HTTPException(status_code=401, detail="Invalid signature")
    except Exception:
        logging.exception("Safepay webhook processing failed")
        raise HTTPException(status_code=500, detail="Webhook processing failed")


@app.get("/api/subscriptions/plans")
async def list_subscription_plans(current_user: dict = Depends(get_current_user)):
    """List active subscription plans"""
    from db.payment_crud import list_active_subscription_plans

    plans = []
    for row in list_active_subscription_plans():
        # schema: id, name, billing_interval, credits_per_period, base_price_cents, stripe_price_id,
        # rollover_credits, max_rollover_credits, trial_days, is_active, is_featured, features, created_at, updated_at
        features = None
        try:
            features = json.loads(row[11]) if row[11] else None
        except Exception:
            features = None
        plans.append({
            "id": row[0],
            "name": row[1],
            "billing_interval": row[2],
            "credits_per_period": row[3],
            "base_price_cents": row[4],
            "stripe_price_id": row[5],
            "rollover_credits": bool(row[6]),
            "max_rollover_credits": row[7],
            "trial_days": row[8],
            "is_active": bool(row[9]),
            "is_featured": bool(row[10]),
            "features": features,
        })
    return plans


# ==================== INVOICES ====================

@app.get("/api/invoices")
async def list_invoices(current_user: dict = Depends(get_current_user)):
    from db.payment_crud import get_user_invoices

    rows = get_user_invoices(current_user["id"])
    invoices = []
    for r in rows:
        invoices.append({
            "id": r[0],
            "invoice_number": r[1],
            "user_id": r[2],
            "transaction_id": r[3],
            "subscription_id": r[4],
            "invoice_type": r[5],
            "amount_cents": r[6],
            "tax_amount_cents": r[7],
            "total_amount_cents": r[8],
            "status": r[9],
            "pdf_path": r[10],
            "created_at": r[15],
        })
    return {"invoices": invoices}


@app.get("/api/invoices/{invoice_id}")
async def invoice_details(invoice_id: int, current_user: dict = Depends(get_current_user)):
    from db.payment_crud import get_invoice_by_id

    inv = get_invoice_by_id(invoice_id)
    if not inv or inv[2] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Invoice not found")
    return {
        "id": inv[0],
        "invoice_number": inv[1],
        "user_id": inv[2],
        "transaction_id": inv[3],
        "subscription_id": inv[4],
        "invoice_type": inv[5],
        "amount_cents": inv[6],
        "tax_amount_cents": inv[7],
        "total_amount_cents": inv[8],
        "status": inv[9],
        "pdf_path": inv[10],
        "created_at": inv[15],
        "updated_at": inv[16],
    }


@app.get("/api/invoices/{invoice_id}/download")
async def download_invoice(invoice_id: int, current_user: dict = Depends(get_current_user)):
    from db.payment_crud import get_invoice_by_id
    from invoices.invoice_service import ensure_invoice_pdf

    inv = get_invoice_by_id(invoice_id)
    if not inv or inv[2] != current_user["id"]:
        raise HTTPException(status_code=404, detail="Invoice not found")

    _, pdf_bytes = ensure_invoice_pdf(invoice_id)
    b64 = base64.b64encode(pdf_bytes).decode("utf-8")
    filename = f"{inv[1]}.pdf"
    return {
        "filename": filename,
        "content": b64,
        "content_type": "application/pdf",
        "encoding": "base64",
    }


@app.post("/api/subscriptions/subscribe")
async def subscribe(req: SubscribeRequest, current_user: dict = Depends(get_current_user)):
    """Create a Stripe subscription and return the payment client_secret if needed"""
    try:
        result = _subscription_manager.create_subscription(
            user_id=current_user["id"],
            email=current_user["email"],
            plan_id=req.plan_id,
            idempotency_key=req.idempotency_key,
        )
        return result
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/subscriptions/my-subscription")
async def my_subscription(current_user: dict = Depends(get_current_user)):
    """Get current user's active subscription record"""
    from db.payment_crud import get_user_active_subscription

    sub = get_user_active_subscription(current_user["id"])
    if not sub:
        raise HTTPException(status_code=404, detail="No active subscription")
    return {
        "id": sub[0],
        "user_id": sub[1],
        "subscription_plan_id": sub[2],
        "stripe_subscription_id": sub[3],
        "status": sub[4],
        "current_period_start": sub[5],
        "current_period_end": sub[6],
        "next_billing_date": sub[7],
        "cancel_at_period_end": bool(sub[8]) if len(sub) > 8 else False,
    }


def _require_subscription_owner(stripe_subscription_id: str, user_id: int) -> None:
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 FROM user_subscriptions WHERE stripe_subscription_id = ? AND user_id = ? LIMIT 1",
            (stripe_subscription_id, user_id),
        )
        if cursor.fetchone() is None:
            raise HTTPException(status_code=404, detail="Subscription not found")
    finally:
        conn.close()


@app.put("/api/subscriptions/{stripe_subscription_id}/cancel")
async def cancel_subscription(stripe_subscription_id: str, immediate: bool = False, current_user: dict = Depends(get_current_user)):
    """Cancel subscription (at period end by default)"""
    _require_subscription_owner(stripe_subscription_id, current_user["id"])
    try:
        return _subscription_manager.cancel(stripe_subscription_id, at_period_end=not immediate)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.put("/api/subscriptions/{stripe_subscription_id}/pause")
async def pause_subscription(stripe_subscription_id: str, current_user: dict = Depends(get_current_user)):
    _require_subscription_owner(stripe_subscription_id, current_user["id"])
    try:
        return _subscription_manager.pause(stripe_subscription_id)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.put("/api/subscriptions/{stripe_subscription_id}/resume")
async def resume_subscription(stripe_subscription_id: str, current_user: dict = Depends(get_current_user)):
    _require_subscription_owner(stripe_subscription_id, current_user["id"])
    try:
        return _subscription_manager.resume(stripe_subscription_id)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/promos/validate")
async def validate_promo(req: PromoValidateRequest, current_user: dict = Depends(get_current_user)):
    """Validate a promo code and return its calculated effect for the provided context."""
    code = (req.code or "").strip()
    if not code:
        raise HTTPException(status_code=400, detail="code is required")

    applies_to = (req.applies_to or "packages").strip().lower()
    if applies_to not in ("packages", "all"):
        raise HTTPException(status_code=400, detail="applies_to must be 'packages' or 'all'")

    # Compute a baseline subtotal without promo, then validate against it.
    if applies_to == "packages":
        if not req.package_id:
            raise HTTPException(status_code=400, detail="package_id is required for package promos")
        baseline = _pricing_engine.calculate_for_package(
            user_id=current_user["id"],
            package_id=req.package_id,
            quantity=req.quantity,
            promo_code=None,
        )
        subtotal_cents = int(baseline["subtotal_cents"])
    else:
        if req.subtotal_cents is None:
            raise HTTPException(status_code=400, detail="subtotal_cents is required for applies_to='all'")
        subtotal_cents = int(req.subtotal_cents)

    effect = _promo_service.validate_and_calculate(
        user_id=current_user["id"],
        code=code,
        subtotal_cents=subtotal_cents,
        applies_to=applies_to,
    )

    if not effect:
        return {"valid": False}

    promo_def = _promo_service.get_promo_by_code(code) or {}
    return {
        "valid": True,
        "code": effect.code,
        "type": promo_def.get("type"),
        "discount_percentage": promo_def.get("discount_percentage"),
        "discount_amount_cents": promo_def.get("discount_amount_cents"),
        "discount_cents": effect.discount_cents,
        "bonus_credits": effect.bonus_credits,
        "subtotal_cents": subtotal_cents,
        "total_cents": max(0, subtotal_cents - int(effect.discount_cents or 0)),
    }


@app.get("/api/promos/my-referral-code")
async def my_referral_code(current_user: dict = Depends(get_current_user)):
    from promotions.referral_service import ReferralService

    code = ReferralService().ensure_user_referral_code(current_user["id"])
    return {"referral_code": code}


@app.get("/api/promos/referral-stats")
async def referral_stats(current_user: dict = Depends(get_current_user)):
    from promotions.referral_service import ReferralService

    return ReferralService().get_referrer_stats(current_user["id"])


@app.get("/api/pricing/my-tier")
async def my_pricing_tier(current_user: dict = Depends(get_current_user)):
    tier = _pricing_engine.get_user_pricing_tier(current_user["id"])
    if not tier:
        return None
    return {
        "id": tier.id,
        "name": tier.name,
        "price_per_credit_cents": tier.price_per_credit_cents,
        "discount_percentage": tier.discount_percentage,
        "requires_approval": tier.requires_approval,
    }


@app.get("/api/pricing/tiers")
async def list_pricing_tiers(current_user: dict = Depends(get_current_user)):
    from db.payment_crud import list_pricing_tiers as _list

    tiers = []
    for r in _list(active_only=True):
        # schema: id, name, min_monthly_credits, max_monthly_credits, price_per_credit_cents,
        # discount_percentage, requires_approval, is_active, created_at, updated_at
        tiers.append({
            "id": r[0],
            "name": r[1],
            "min_monthly_credits": r[2],
            "max_monthly_credits": r[3],
            "price_per_credit_cents": r[4],
            "discount_percentage": r[5],
            "requires_approval": bool(r[6]),
            "is_active": bool(r[7]),
        })
    return tiers


@app.post("/api/admin/pricing/tiers")
async def admin_create_pricing_tier(req: PricingTierCreateRequest, request: Request, admin_user: dict = Depends(get_admin_or_above)):
    from db.payment_crud import create_pricing_tier

    tier_id = create_pricing_tier(
        name=req.name,
        min_monthly_credits=req.min_monthly_credits,
        max_monthly_credits=req.max_monthly_credits,
        price_per_credit_cents=req.price_per_credit_cents,
        discount_percentage=req.discount_percentage,
        requires_approval=req.requires_approval,
        is_active=req.is_active,
    )
    record_audit_event(
        "admin.pricing.tier_create", request_id=request.state.request_id,
        actor_user_id=admin_user["id"], actor_username=admin_user["username"],
        target_type="pricing_tier", target_id=str(tier_id),
        after={"name": req.name},
        ip_address=request.state.client_ip, user_agent=request.state.user_agent,
    )
    return {"id": int(tier_id)}


@app.put("/api/admin/pricing/tiers/{tier_id}")
async def admin_update_pricing_tier(tier_id: int, req: PricingTierUpdateRequest, request: Request, admin_user: dict = Depends(get_admin_or_above)):
    from db.payment_crud import update_pricing_tier

    updates = {}
    for field in ("name", "min_monthly_credits", "max_monthly_credits", "price_per_credit_cents", "discount_percentage", "requires_approval", "is_active"):
        value = getattr(req, field)
        if value is not None:
            if field in ("requires_approval", "is_active"):
                updates[field] = 1 if bool(value) else 0
            else:
                updates[field] = value

    ok = update_pricing_tier(tier_id, updates)
    if not ok:
        raise HTTPException(status_code=404, detail="Tier not found")
    record_audit_event(
        "admin.pricing.tier_update", request_id=request.state.request_id,
        actor_user_id=admin_user["id"], actor_username=admin_user["username"],
        target_type="pricing_tier", target_id=str(tier_id),
        after=updates,
        ip_address=request.state.client_ip, user_agent=request.state.user_agent,
    )
    return {"ok": True}


# ==================== ADMIN PROMO MANAGEMENT ====================

@app.post("/api/admin/promos")
async def admin_create_promo(req: PromoCreateRequest, request: Request, admin_user: dict = Depends(get_admin_or_above)):
    from db.payment_crud import create_promo_code

    promo_id = create_promo_code(
        code=req.code,
        promo_type=req.type,
        discount_percentage=req.discount_percentage,
        discount_amount_cents=req.discount_amount_cents,
        bonus_credits=req.bonus_credits,
        max_uses=req.max_uses,
        max_uses_per_user=req.max_uses_per_user,
        min_purchase_cents=req.min_purchase_cents,
        valid_from=req.valid_from,
        valid_until=req.valid_until,
        applies_to=req.applies_to,
        is_active=req.is_active,
    )
    record_audit_event(
        "admin.promo.create", request_id=request.state.request_id,
        actor_user_id=admin_user["id"], actor_username=admin_user["username"],
        target_type="promo", target_id=str(promo_id),
        after={"code": req.code, "type": req.type},
        ip_address=request.state.client_ip, user_agent=request.state.user_agent,
    )
    return {"id": int(promo_id)}


@app.get("/api/admin/promos")
async def admin_list_promos(admin_user: dict = Depends(get_admin_user)):
    from db.payment_crud import list_promo_codes

    promos = []
    for r in list_promo_codes(active_only=False):
        # schema: id, code, type, discount_percentage, discount_amount_cents, bonus_credits, max_uses, uses_count,
        # max_uses_per_user, min_purchase_cents, valid_from, valid_until, applies_to, is_active, created_at, updated_at
        promos.append({
            "id": r[0],
            "code": r[1],
            "type": r[2],
            "discount_percentage": r[3],
            "discount_amount_cents": r[4],
            "bonus_credits": r[5],
            "max_uses": r[6],
            "uses_count": r[7],
            "max_uses_per_user": r[8],
            "min_purchase_cents": r[9],
            "valid_from": r[10],
            "valid_until": r[11],
            "applies_to": r[12],
            "is_active": bool(r[13]),
            "created_at": r[14],
            "updated_at": r[15],
        })
    return {"promos": promos}


@app.put("/api/admin/promos/{promo_id}")
async def admin_update_promo(promo_id: int, req: PromoUpdateRequest, request: Request, admin_user: dict = Depends(get_admin_or_above)):
    from db.payment_crud import update_promo_code

    updates = {}
    for field in (
        "code",
        "type",
        "discount_percentage",
        "discount_amount_cents",
        "bonus_credits",
        "max_uses",
        "max_uses_per_user",
        "min_purchase_cents",
        "valid_from",
        "valid_until",
        "applies_to",
        "is_active",
    ):
        value = getattr(req, field)
        if value is not None:
            if field == "code" and isinstance(value, str):
                updates[field] = value.upper()
            elif field == "is_active":
                updates[field] = 1 if bool(value) else 0
            else:
                updates[field] = value

    ok = update_promo_code(promo_id, updates)
    if not ok:
        raise HTTPException(status_code=404, detail="Promo not found")
    record_audit_event(
        "admin.promo.update", request_id=request.state.request_id,
        actor_user_id=admin_user["id"], actor_username=admin_user["username"],
        target_type="promo", target_id=str(promo_id), after=updates,
        ip_address=request.state.client_ip, user_agent=request.state.user_agent,
    )
    return {"ok": True}


@app.delete("/api/admin/promos/{promo_id}")
async def admin_deactivate_promo(promo_id: int, request: Request, admin_user: dict = Depends(get_admin_or_above)):
    from db.payment_crud import deactivate_promo_code

    ok = deactivate_promo_code(promo_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Promo not found")
    record_audit_event(
        "admin.promo.delete", request_id=request.state.request_id,
        actor_user_id=admin_user["id"], actor_username=admin_user["username"],
        target_type="promo", target_id=str(promo_id),
        ip_address=request.state.client_ip, user_agent=request.state.user_agent,
    )
    return {"ok": True}


@app.get("/api/admin/promos/{promo_id}/usage")
async def admin_promo_usage(promo_id: int, admin_user: dict = Depends(get_admin_user)):
    from db.payment_crud import get_promo_usage_stats

    return get_promo_usage_stats(promo_id)


# ==================== ADMIN PACKAGES & PLANS ====================

@app.post("/api/admin/payments/packages")
async def admin_create_credit_package(req: CreditPackageCreateRequest, request: Request, admin_user: dict = Depends(get_admin_or_above)):
    from db.payment_crud import create_credit_package

    features_json = json.dumps(req.features) if req.features is not None else None
    pkg_id = create_credit_package(
        name=req.name,
        credits=req.credits,
        base_price_cents=req.base_price_cents,
        display_price_cents=req.display_price_cents,
        discount_percentage=req.discount_percentage,
        tier_id=req.tier_id,
        is_active=req.is_active,
        is_featured=req.is_featured,
        features=features_json,
    )
    record_audit_event(
        "admin.package.create", request_id=request.state.request_id,
        actor_user_id=admin_user["id"], actor_username=admin_user["username"],
        target_type="credit_package", target_id=str(pkg_id),
        after={"name": req.name, "credits": req.credits, "price_cents": req.display_price_cents},
        ip_address=request.state.client_ip, user_agent=request.state.user_agent,
    )
    return {"id": int(pkg_id)}


@app.get("/api/admin/payments/packages")
async def admin_list_credit_packages(admin_user: dict = Depends(get_admin_user)):
    from db.base import execute_query

    rows = execute_query("SELECT * FROM credit_packages ORDER BY display_price_cents ASC", fetch_all=True, commit=False)
    packages = []
    for row in rows or []:
        features = None
        try:
            features = json.loads(row[9]) if row[9] else None
        except Exception:
            features = None
        packages.append({
            "id": row[0],
            "name": row[1],
            "credits": row[2],
            "base_price_cents": row[3],
            "display_price_cents": row[4],
            "discount_percentage": row[5],
            "tier_id": row[6],
            "is_active": bool(row[7]),
            "is_featured": bool(row[8]),
            "features": features,
        })
    return {"packages": packages}


@app.put("/api/admin/payments/packages/{package_id}")
async def admin_update_credit_package(package_id: int, req: CreditPackageUpdateRequest, request: Request, admin_user: dict = Depends(get_admin_or_above)):
    from db.payment_crud import update_credit_package

    updates = {}
    for field in ("name", "credits", "base_price_cents", "display_price_cents", "discount_percentage", "tier_id"):
        value = getattr(req, field)
        if value is not None:
            updates[field] = value
    # Keep base/display aligned when admin edits only the display price.
    if "display_price_cents" in updates and "base_price_cents" not in updates:
        updates["base_price_cents"] = updates["display_price_cents"]
    if req.is_active is not None:
        updates["is_active"] = 1 if bool(req.is_active) else 0
    if req.is_featured is not None:
        updates["is_featured"] = 1 if bool(req.is_featured) else 0
    if req.features is not None:
        updates["features"] = json.dumps(req.features)

    ok = update_credit_package(package_id, updates)
    if not ok:
        raise HTTPException(status_code=404, detail="Package not found")
    record_audit_event(
        "admin.package.update", request_id=request.state.request_id,
        actor_user_id=admin_user["id"], actor_username=admin_user["username"],
        target_type="credit_package", target_id=str(package_id), after=updates,
        ip_address=request.state.client_ip, user_agent=request.state.user_agent,
    )
    return {"ok": True}


@app.delete("/api/admin/payments/packages/{package_id}")
async def admin_delete_credit_package(package_id: int, request: Request, admin_user: dict = Depends(get_admin_or_above)):
    from db.payment_crud import delete_credit_package

    ok = delete_credit_package(package_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Package not found")
    record_audit_event(
        "admin.package.delete", request_id=request.state.request_id,
        actor_user_id=admin_user["id"], actor_username=admin_user["username"],
        target_type="credit_package", target_id=str(package_id),
        ip_address=request.state.client_ip, user_agent=request.state.user_agent,
    )
    return {"ok": True}


@app.post("/api/admin/subscriptions/plans")
async def admin_create_subscription_plan(req: SubscriptionPlanCreateRequest, request: Request, admin_user: dict = Depends(get_admin_or_above)):
    from db.payment_crud import create_subscription_plan

    features_json = json.dumps(req.features) if req.features is not None else None
    plan_id = create_subscription_plan(
        name=req.name,
        billing_interval=req.billing_interval,
        credits_per_period=req.credits_per_period,
        base_price_cents=req.base_price_cents,
        stripe_price_id=req.stripe_price_id,
        rollover_credits=req.rollover_credits,
        max_rollover_credits=req.max_rollover_credits,
        trial_days=req.trial_days,
        is_active=req.is_active,
        is_featured=req.is_featured,
        features=features_json,
    )
    record_audit_event(
        "admin.plan.create", request_id=request.state.request_id,
        actor_user_id=admin_user["id"], actor_username=admin_user["username"],
        target_type="subscription_plan", target_id=str(plan_id),
        after={"name": req.name, "billing_interval": req.billing_interval},
        ip_address=request.state.client_ip, user_agent=request.state.user_agent,
    )
    return {"id": int(plan_id)}


@app.get("/api/admin/subscriptions/plans")
async def admin_list_subscription_plans(admin_user: dict = Depends(get_admin_user)):
    from db.payment_crud import list_subscription_plans

    plans = []
    for row in list_subscription_plans(active_only=False):
        features = None
        try:
            features = json.loads(row[11]) if row[11] else None
        except Exception:
            features = None
        plans.append({
            "id": row[0],
            "name": row[1],
            "billing_interval": row[2],
            "credits_per_period": row[3],
            "base_price_cents": row[4],
            "stripe_price_id": row[5],
            "rollover_credits": bool(row[6]),
            "max_rollover_credits": row[7],
            "trial_days": row[8],
            "is_active": bool(row[9]),
            "is_featured": bool(row[10]),
            "features": features,
        })
    return {"plans": plans}


@app.put("/api/admin/subscriptions/plans/{plan_id}")
async def admin_update_subscription_plan(plan_id: int, req: SubscriptionPlanUpdateRequest, request: Request, admin_user: dict = Depends(get_admin_or_above)):
    from db.payment_crud import update_subscription_plan

    updates = {}
    for field in ("name", "billing_interval", "credits_per_period", "base_price_cents", "stripe_price_id", "max_rollover_credits", "trial_days"):
        value = getattr(req, field)
        if value is not None:
            updates[field] = value
    if req.rollover_credits is not None:
        updates["rollover_credits"] = 1 if bool(req.rollover_credits) else 0
    if req.is_active is not None:
        updates["is_active"] = 1 if bool(req.is_active) else 0
    if req.is_featured is not None:
        updates["is_featured"] = 1 if bool(req.is_featured) else 0
    if req.features is not None:
        updates["features"] = json.dumps(req.features)

    ok = update_subscription_plan(plan_id, updates)
    if not ok:
        raise HTTPException(status_code=404, detail="Plan not found")
    record_audit_event(
        "admin.plan.update", request_id=request.state.request_id,
        actor_user_id=admin_user["id"], actor_username=admin_user["username"],
        target_type="subscription_plan", target_id=str(plan_id), after=updates,
        ip_address=request.state.client_ip, user_agent=request.state.user_agent,
    )
    return {"ok": True}


@app.delete("/api/admin/subscriptions/plans/{plan_id}")
async def admin_delete_subscription_plan(plan_id: int, request: Request, admin_user: dict = Depends(get_admin_or_above)):
    from db.payment_crud import delete_subscription_plan

    ok = delete_subscription_plan(plan_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Plan not found")
    record_audit_event(
        "admin.plan.delete", request_id=request.state.request_id,
        actor_user_id=admin_user["id"], actor_username=admin_user["username"],
        target_type="subscription_plan", target_id=str(plan_id),
        ip_address=request.state.client_ip, user_agent=request.state.user_agent,
    )
    return {"ok": True}

# ==================== ADMIN ACTIVITY / AUDIT ENDPOINTS ====================


@app.get("/api/admin/activity")
async def get_activity_feed_endpoint(
    user_id: Optional[int] = None,
    action: Optional[str] = None,
    target_type: Optional[str] = None,
    status: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    admin: dict = Depends(get_admin_user),
):
    """Global activity feed with filters."""
    from audit.queries import get_activity_feed as _get_feed, get_audit_event_count
    events = _get_feed(
        actor_user_id=user_id, action=action, target_type=target_type,
        status=status, date_from=date_from, date_to=date_to,
        limit=min(limit, 200), offset=offset,
    )
    total = get_audit_event_count(
        actor_user_id=user_id, action=action, target_type=target_type,
        status=status, date_from=date_from, date_to=date_to,
    )
    return {"events": events, "total": total, "limit": limit, "offset": offset}


@app.get("/api/admin/activity/actions")
async def get_activity_actions(admin: dict = Depends(get_admin_user)):
    """Return distinct action strings for filter dropdowns."""
    from audit.queries import get_distinct_actions
    return {"actions": get_distinct_actions()}


@app.get("/api/admin/job-activity")
async def get_job_activity_feed_endpoint(
    user_id: Optional[int] = None,
    event_type: Optional[str] = None,
    job_status: Optional[str] = None,
    job_type: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    admin: dict = Depends(get_admin_user),
):
    """Job lifecycle activity feed with server-side filters for admin dashboard."""
    safe_limit = max(1, min(limit, 200))
    safe_offset = max(0, offset)
    events = get_job_activity_feed(
        user_id=user_id,
        event_type=event_type,
        job_status=job_status,
        job_type=job_type,
        date_from=date_from,
        date_to=date_to,
        limit=safe_limit,
        offset=safe_offset,
    )
    total = get_job_activity_count(
        user_id=user_id,
        event_type=event_type,
        job_status=job_status,
        job_type=job_type,
        date_from=date_from,
        date_to=date_to,
    )
    return {
        "events": events,
        "total": total,
        "limit": safe_limit,
        "offset": safe_offset,
    }


@app.get("/api/admin/job-activity/filters")
async def get_job_activity_filters_endpoint(admin: dict = Depends(get_admin_user)):
    """Filter options for job activity queries."""
    return get_job_activity_filters()


@app.get("/api/admin/job-activity/{event_id}")
async def get_job_activity_event_endpoint(
    event_id: int,
    admin: dict = Depends(get_admin_user),
):
    """Single job activity event by id."""
    event = get_job_activity_event(event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Job activity event not found")
    return event


@app.get("/api/admin/activity/export")
async def export_activity_csv_endpoint(
    user_id: Optional[int] = None,
    action: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    admin: dict = Depends(get_admin_user),
):
    """Export activity log as CSV."""
    from audit.queries import export_activity_csv as _export
    import csv
    from io import StringIO

    rows = _export(actor_user_id=user_id, action=action, date_from=date_from, date_to=date_to)
    output = StringIO()
    if rows:
        writer = csv.DictWriter(output, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=activity_log.csv"},
    )


@app.get("/api/admin/users/{user_id}/timeline")
async def get_user_timeline_endpoint(
    user_id: int,
    limit: int = 100,
    offset: int = 0,
    admin: dict = Depends(get_admin_user),
):
    """User-specific activity timeline."""
    from audit.queries import get_user_timeline as _get_timeline
    events = _get_timeline(user_id=user_id, limit=limit, offset=offset)
    return {"events": events, "user_id": user_id}


@app.get("/api/admin/users/{user_id}/kpis")
async def get_user_kpis_endpoint(
    user_id: int,
    admin: dict = Depends(get_admin_user),
):
    """Per-user value KPIs."""
    from audit.queries import get_user_kpis as _kpis
    return _kpis(user_id)


@app.get("/api/admin/users/{user_id}/credit-report")
async def get_user_credit_report_endpoint(
    user_id: int,
    page: int = 1,
    page_size: int = 25,
    admin: dict = Depends(get_admin_user),
):
    """Classified credit totals, reconciliation and paginated ledger (read-only)."""
    from admin_reporting import get_user_credit_report

    report = await asyncio.to_thread(get_user_credit_report, user_id, page, page_size)
    if report is None:
        raise HTTPException(status_code=404, detail="User not found")
    return report


@app.get("/api/admin/overview")
async def get_admin_overview_endpoint(
    range: str = "24h",
    admin: dict = Depends(get_admin_user),
):
    """Time-windowed admin overview metrics plus a current snapshot (read-only)."""
    from admin_reporting import RANGES, get_overview_metrics

    if range not in RANGES:
        raise HTTPException(status_code=422, detail=f"range must be one of: {', '.join(RANGES)}")
    return await asyncio.to_thread(get_overview_metrics, range)


@app.get("/api/admin/health")
async def get_admin_health_endpoint(admin: dict = Depends(get_admin_user)):
    """Internal dependency health of this API process (database, migrations, job runner)."""
    from admin_reporting import get_internal_health

    return await asyncio.to_thread(get_internal_health, _job_runner)


@app.get("/api/admin/users/{user_id}/jobs")
async def get_user_jobs_admin(
    user_id: int,
    admin: dict = Depends(get_admin_user),
):
    """List all jobs for a specific user (admin view)."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT j.job_id, j.category, j.status, j.progress, j.total_cities,
               j.credit_estimate, j.credit_charged, j.created_at, j.completed_at,
               (SELECT COUNT(*) FROM results r WHERE r.job_id = j.job_id) as result_count
        FROM jobs j WHERE j.user_id = ?
        ORDER BY j.created_at DESC
    """, (user_id,))
    jobs = [
        {
            "job_id": r[0], "category": r[1], "status": r[2], "progress": r[3],
            "total_cities": r[4], "credit_estimate": r[5], "credit_charged": r[6],
            "created_at": r[7], "completed_at": r[8], "result_count": r[9],
        }
        for r in cursor.fetchall()
    ]
    conn.close()
    return {"jobs": jobs, "user_id": user_id}


@app.get("/api/admin/jobs")
async def get_all_jobs_admin(
    status: Optional[str] = None,
    page: int = 1,
    limit: int = 50,
    admin: dict = Depends(get_admin_or_above),
):
    """List jobs across all users (admin view) with pagination/filtering."""
    safe_page = max(1, page)
    safe_limit = max(1, min(limit, 200))
    safe_offset = (safe_page - 1) * safe_limit

    status_filter = (status or "").strip().lower()
    allowed_statuses = {"pending", "running", "completed", "failed", "cancelled"}
    if status_filter and status_filter != "all" and status_filter not in allowed_statuses:
        raise HTTPException(status_code=400, detail="Invalid status filter")

    where_clauses: List[str] = []
    params: List[object] = []
    if status_filter and status_filter != "all":
        where_clauses.append("LOWER(j.status) = ?")
        params.append(status_filter)

    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute(
        f"""
        SELECT COUNT(*)
        FROM jobs j
        {where_sql}
        """,
        tuple(params),
    )
    total = int((cursor.fetchone() or [0])[0] or 0)

    cursor.execute(
        f"""
        SELECT
            j.job_id,
            j.user_id,
            COALESCE(u.username, '') as username,
            j.category,
            j.status,
            j.progress,
            j.total_cities,
            j.credit_estimate,
            j.credit_charged,
            j.created_at,
            j.completed_at,
            (SELECT COUNT(*) FROM results r WHERE r.job_id = j.job_id) as result_count
        FROM jobs j
        LEFT JOIN users u ON u.id = j.user_id
        {where_sql}
        ORDER BY j.created_at DESC
        LIMIT ? OFFSET ?
        """,
        tuple(params + [safe_limit, safe_offset]),
    )

    jobs = [
        {
            "job_id": row[0],
            "user_id": row[1],
            "username": row[2] or f"user_{row[1]}",
            "category": row[3],
            "status": row[4],
            "progress": row[5],
            "total_cities": row[6],
            "credit_estimate": row[7],
            "credit_charged": row[8],
            "created_at": _api_ts(row[9]),
            "completed_at": _api_ts(row[10]),
            "result_count": row[11],
        }
        for row in cursor.fetchall()
    ]

    cursor.execute(
        """
        SELECT
            COUNT(*) as total_jobs,
            SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) as completed_jobs,
            SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) as failed_jobs,
            SUM(CASE WHEN status = 'running' THEN 1 ELSE 0 END) as running_jobs
        FROM jobs
        """
    )
    stat_row = cursor.fetchone() or [0, 0, 0, 0]

    conn.close()

    total_pages = (total + safe_limit - 1) // safe_limit if total > 0 else 1
    return {
        "jobs": jobs,
        "page": safe_page,
        "limit": safe_limit,
        "total": total,
        "total_pages": total_pages,
        "status": status_filter or "all",
        "stats": {
            "total_jobs": int(stat_row[0] or 0),
            "completed": int(stat_row[1] or 0),
            "failed": int(stat_row[2] or 0),
            "running": int(stat_row[3] or 0),
        },
    }


@app.get("/api/admin/jobs/{job_id}/results")
async def get_job_results_admin(
    job_id: str,
    limit: int = 100,
    offset: int = 0,
    search: Optional[str] = None,
    admin: dict = Depends(get_admin_user),
):
    """View job results (admin view, no ownership check) with pagination/search."""
    safe_limit = max(1, min(limit, 500))
    safe_offset = max(0, offset)
    conn = get_db()
    cursor = conn.cursor()
    where_clause = "WHERE job_id = ?"
    params: List[object] = [job_id]

    if search:
        search_term = f"%{search.strip().lower()}%"
        if search_term != "%%":
            where_clause += """
                AND (
                    LOWER(COALESCE(business_name, '')) LIKE ?
                    OR LOWER(COALESCE(phone, '')) LIKE ?
                    OR LOWER(COALESCE(website, '')) LIKE ?
                    OR LOWER(COALESCE(email, '')) LIKE ?
                    OR LOWER(COALESCE(address, '')) LIKE ?
                    OR LOWER(COALESCE(city, '')) LIKE ?
                    OR LOWER(COALESCE(state, '')) LIKE ?
                )
            """
            params.extend([search_term] * 7)

    cursor.execute(f"SELECT COUNT(*) FROM results {where_clause}", tuple(params))
    total = int(cursor.fetchone()[0] or 0)

    cursor.execute(
        f"""
        SELECT id, business_name, phone, website, email, address, category, city, state, google_maps_url
        FROM results
        {where_clause}
        ORDER BY id DESC
        LIMIT ? OFFSET ?
        """,
        tuple(params + [safe_limit, safe_offset]),
    )
    results = [
        {
            "id": r[0], "business_name": r[1], "phone": r[2], "website": r[3],
            "email": r[4], "address": r[5], "category": r[6], "city": r[7], "state": r[8],
            "google_maps_url": r[9],
        }
        for r in cursor.fetchall()
    ]
    conn.close()
    return {
        "results": results,
        "job_id": job_id,
        "total": total,
        "limit": safe_limit,
        "offset": safe_offset,
    }


@app.get("/api/admin/audit/integrity")
async def verify_audit_integrity(
    limit: int = 1000,
    admin: dict = Depends(get_owner_user),
):
    """Verify tamper-evident hash chain integrity (owner only)."""
    from audit.retention import verify_hash_chain
    return verify_hash_chain(limit=limit)


@app.post("/api/admin/audit/archive")
async def trigger_audit_archive(
    request: Request,
    admin: dict = Depends(get_owner_user),
):
    """Manually trigger archival of old audit events (owner only)."""
    from audit.retention import archive_old_events
    count = archive_old_events(hot_days=90)
    record_audit_event(
        "admin.audit.archive", request_id=request.state.request_id,
        actor_user_id=admin["id"], actor_username=admin["username"],
        metadata={"archived_count": count},
        ip_address=request.state.client_ip, user_agent=request.state.user_agent,
    )
    return {"archived": count}


# ==================== 2-STEP APPROVAL ENDPOINTS ====================


@app.get("/api/admin/approvals/pending")
async def list_pending_approvals(admin: dict = Depends(get_admin_user)):
    """List pending 2-step approval requests."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT pa.id, pa.request_id, pa.requested_by, u.username,
               pa.action, pa.target_type, pa.target_id, pa.payload,
               pa.status, pa.expires_at, pa.created_at
        FROM pending_approvals pa
        LEFT JOIN users u ON pa.requested_by = u.id
        WHERE pa.status = 'pending' AND pa.expires_at > ?
        ORDER BY pa.created_at DESC
    """, (datetime.now().isoformat(),))
    approvals = [
        {
            "id": r[0], "request_id": r[1], "requested_by": r[2],
            "requested_by_username": r[3], "action": r[4],
            "target_type": r[5], "target_id": r[6],
            "payload": json.loads(r[7]) if r[7] else None,
            "status": r[8], "expires_at": r[9], "created_at": r[10],
        }
        for r in cursor.fetchall()
    ]
    conn.close()
    return {"approvals": approvals}


@app.post("/api/admin/approvals/{approval_id}/approve")
async def approve_pending_action(
    approval_id: int,
    request: Request,
    admin: dict = Depends(get_owner_user),
):
    """Approve a pending destructive action (owner only)."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, requested_by, action, target_type, target_id, payload, status, expires_at FROM pending_approvals WHERE id = ?",
        (approval_id,),
    )
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Approval request not found")

    if row[6] != "pending":
        conn.close()
        raise HTTPException(status_code=400, detail=f"Request already {row[6]}")

    if row[7] and row[7] < datetime.now().isoformat():
        conn.close()
        raise HTTPException(status_code=400, detail="Approval request has expired")

    if row[1] == admin["id"]:
        conn.close()
        raise HTTPException(status_code=400, detail="Cannot approve your own request")

    now = datetime.now().isoformat()
    cursor.execute(
        "UPDATE pending_approvals SET status = 'approved', reviewed_by = ?, reviewed_at = ? WHERE id = ?",
        (admin["id"], now, approval_id),
    )
    conn.commit()
    conn.close()

    record_audit_event(
        "admin.approval.approve", request_id=request.state.request_id,
        actor_user_id=admin["id"], actor_username=admin["username"],
        target_type="pending_approval", target_id=str(approval_id),
        metadata={"original_action": row[2], "target_type": row[3], "target_id": row[4]},
        ip_address=request.state.client_ip, user_agent=request.state.user_agent,
    )

    return {"ok": True, "message": "Action approved"}


@app.post("/api/admin/approvals/{approval_id}/reject")
async def reject_pending_action(
    approval_id: int,
    request: Request,
    admin: dict = Depends(get_admin_or_above),
):
    """Reject a pending destructive action (admin or above)."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, status FROM pending_approvals WHERE id = ?",
        (approval_id,),
    )
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Approval request not found")

    if row[1] != "pending":
        conn.close()
        raise HTTPException(status_code=400, detail=f"Request already {row[1]}")

    now = datetime.now().isoformat()
    cursor.execute(
        "UPDATE pending_approvals SET status = 'rejected', reviewed_by = ?, reviewed_at = ? WHERE id = ?",
        (admin["id"], now, approval_id),
    )
    conn.commit()
    conn.close()

    record_audit_event(
        "admin.approval.reject", request_id=request.state.request_id,
        actor_user_id=admin["id"], actor_username=admin["username"],
        target_type="pending_approval", target_id=str(approval_id),
        ip_address=request.state.client_ip, user_agent=request.state.user_agent,
    )

    return {"ok": True, "message": "Action rejected"}


# ==================== UTILITY ENDPOINTS ====================

@app.get("/api/health")
async def health_check():
    """Health check endpoint"""
    return {"status": "healthy", "timestamp": datetime.now().isoformat()}


# ==================== ANALYTICS ====================

@app.get("/api/analytics/spending")
async def user_spending_analytics(current_user: dict = Depends(get_current_user)):
    from analytics.user_analytics import get_spending_series

    return {"series": get_spending_series(current_user["id"], months=6)}


@app.get("/api/analytics/usage")
async def user_usage_analytics(current_user: dict = Depends(get_current_user)):
    from analytics.user_analytics import get_usage_summary

    return get_usage_summary(current_user["id"], days=30)


@app.get("/api/admin/analytics/revenue")
async def admin_revenue_dashboard(admin: dict = Depends(get_admin_user)):
    from analytics.revenue_analytics import get_revenue_dashboard

    return get_revenue_dashboard()


@app.get("/api/admin/analytics/mrr")
async def admin_mrr(admin: dict = Depends(get_admin_user)):
    from analytics.revenue_analytics import get_mrr_cents, get_mrr_series

    return {"mrr_cents": get_mrr_cents(), "series": get_mrr_series(months=6)}


@app.get("/api/admin/analytics/churn")
async def admin_churn(admin: dict = Depends(get_admin_user)):
    from analytics.revenue_analytics import get_churn_summary

    return get_churn_summary()


@app.get("/api/admin/analytics/top-customers")
async def admin_top_customers(admin: dict = Depends(get_admin_user)):
    from analytics.revenue_analytics import get_top_customers

    return {"customers": get_top_customers(limit=25)}


@app.get("/api/admin/analytics/conversion")
async def admin_conversion(admin: dict = Depends(get_admin_user)):
    from analytics.revenue_analytics import get_conversion_funnel

    return get_conversion_funnel()

@app.get("/api/states")
async def get_states():
    """Get list of all available states/regions for all countries"""
    return {country: list(_load_country_data(country).keys()) for country in _COUNTRY_DATA_FILES.keys()}


@app.get("/api/locations/summary")
async def get_locations_summary():
    """Region term and per-region city counts for every country (read-only, public like /api/states)."""
    out = {}
    for country in _COUNTRY_DATA_FILES.keys():
        data = _load_country_data(country)
        out[country] = {
            "region_term": _COUNTRY_REGION_FIELD.get(country, "region"),
            "regions": {region: len(cities or []) for region, cities in data.items()},
        }
    return {"countries": out}

@app.get("/api/states/{state}/cities")
async def get_cities(state: str):
    """Get list of cities for a specific state/region"""
    country = _find_country_for_region(state)
    if not country:
        raise HTTPException(status_code=404, detail="State or region not found")

    data = _load_country_data(country)
    payload = {"country": country, "cities": data[state]}
    payload[_COUNTRY_REGION_FIELD.get(country, "region")] = state
    return payload

# ============================================================================
# ANALYTICS: Behavioral event ingestion + admin dashboard queries
# ============================================================================

@app.post("/api/analytics/events")
async def ingest_analytics_events_endpoint(
    request: Request,
    body: dict = Body(...),
    current_user: Optional[dict] = Depends(get_optional_user),
):
    """
    Batch ingest frontend behavioral events from tracker.js.
    Accepts anonymous (pre-login) and authenticated events.
    User ID from JWT overrides any client-supplied user_id.
    """
    from analytics.ingest import ingest_events
    raw_events = body.get("events", [])
    if not raw_events or not isinstance(raw_events, list):
        return {"ingested": 0}
    auth_user_id = current_user["id"] if current_user else None
    count = ingest_events(raw_events, auth_user_id=auth_user_id)
    return {"ingested": count}


@app.post("/api/analytics/visit")
async def record_site_visit_endpoint(
    request: Request,
    body: Any = Body(None),
    current_user: Optional[dict] = Depends(get_optional_user),
):
    """
    Visitor beacon (public): one call per page change. The first call of a
    browser session stores where it came from (IP, geo, referrer, device);
    later calls bump its page count. Never fails loudly.
    """
    from analytics.visits import record_visit
    auth_user_id = current_user["id"] if current_user else None
    client_host = request.client.host if request.client else None
    ok = await asyncio.to_thread(record_visit, body, request.headers, client_host, auth_user_id)
    return {"ok": bool(ok)}


# ==================== CONTACT FORM ====================

class ContactUpdate(BaseModel):
    status: Optional[str] = None
    admin_note: Optional[str] = None


@app.post("/api/contact")
async def contact_submit_endpoint(
    request: Request,
    body: Any = Body(None),
    current_user: Optional[dict] = Depends(get_optional_user),
):
    """Contact form (public): stores the message for the admin console."""
    import contact_messages
    try:
        result = await asyncio.to_thread(
            contact_messages.submit, body, request.headers,
            request.client.host if request.client else None, current_user,
        )
    except contact_messages.ContactError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "message": "Thanks, your message has been sent. We will get back to you by email."} \
        if result.get("ok") else result


@app.get("/api/admin/contact")
async def admin_contact_list_endpoint(
    status: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    admin: dict = Depends(get_admin_user),
):
    """Contact messages, newest first. status: new | read | replied | archived | open."""
    import contact_messages
    return await asyncio.to_thread(contact_messages.list_messages, status, q, limit, offset)


@app.get("/api/admin/contact/summary")
async def admin_contact_summary_endpoint(admin: dict = Depends(get_admin_user)):
    """Message counts by status (drives the unread badge)."""
    import contact_messages
    return await asyncio.to_thread(contact_messages.counts)


@app.put("/api/admin/contact/{message_id}")
async def admin_contact_update_endpoint(
    message_id: int,
    update: ContactUpdate,
    request: Request,
    admin: dict = Depends(get_admin_user),
):
    """Mark a message read / replied / archived and/or save a note."""
    import contact_messages
    try:
        updated = await asyncio.to_thread(
            contact_messages.update_message, message_id, admin["id"], update.status, update.admin_note)
    except contact_messages.ContactError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if updated is None:
        raise HTTPException(status_code=404, detail="Message not found")
    if update.status in ("replied", "archived"):
        record_audit_event(
            "admin.contact." + update.status,
            request_id=getattr(request.state, "request_id", None),
            actor_user_id=admin["id"],
            actor_username=admin["username"],
            target_type="contact_message",
            target_id=str(message_id),
            ip_address=getattr(request.state, "client_ip", None),
            user_agent=getattr(request.state, "user_agent", None),
        )
    return updated


@app.get("/api/geo/hint")
async def geo_hint_endpoint(request: Request):
    """Country of the caller from the edge headers (public; used to preselect
    the dial code on the sign-up form). {"country": "PK"} or {"country": null}."""
    from analytics.visits import resolve_geo
    return {"country": resolve_geo(request.headers).get("country")}


@app.get("/api/admin/visitors")
async def admin_visitors_endpoint(
    days: int = 7,
    limit: int = 50,
    offset: int = 0,
    q: Optional[str] = None,
    country: Optional[str] = None,
    kind: str = "all",
    source: Optional[str] = None,
    live: bool = False,
    user_id: Optional[int] = None,
    admin: dict = Depends(get_admin_user),
):
    """Visit log, newest first: who opened the app, from where, on what.
    live=true returns only sessions active in the last few minutes."""
    from analytics.visits import list_visits
    return await asyncio.to_thread(list_visits, days, limit, offset, q, country, kind, source, live, user_id)


@app.get("/api/admin/visitors/summary")
async def admin_visitors_summary_endpoint(
    days: int = 7,
    admin: dict = Depends(get_admin_user),
):
    """Visitor totals, daily series and top sources/countries/pages/devices."""
    from analytics.visits import get_summary
    return await asyncio.to_thread(get_summary, days)


@app.get("/api/admin/visitors/{session_id}")
async def admin_visitor_detail_endpoint(
    session_id: str,
    admin: dict = Depends(get_admin_user),
):
    """One visit with its page trail and the same visitor's other visits."""
    from analytics.visits import get_visit_detail
    detail = await asyncio.to_thread(get_visit_detail, session_id)
    if not detail:
        raise HTTPException(status_code=404, detail="Visit not found")
    return detail


@app.get("/api/admin/analytics/dau")
async def analytics_dau_endpoint(
    days: int = 30,
    admin: dict = Depends(get_admin_user),
):
    """Daily Active Users for last N days."""
    from analytics.event_queries import get_dau
    return {"data": get_dau(days=min(days, 365)), "days": days}


@app.get("/api/admin/analytics/mau")
async def analytics_mau_endpoint(
    months: int = 12,
    admin: dict = Depends(get_admin_user),
):
    """Monthly Active Users for last N months."""
    from analytics.event_queries import get_mau
    return {"data": get_mau(months=min(months, 24)), "months": months}


@app.get("/api/admin/analytics/feature-adoption")
async def analytics_feature_adoption_endpoint(
    days: int = 30,
    admin: dict = Depends(get_admin_user),
):
    """Feature tab usage breakdown."""
    from analytics.event_queries import get_feature_adoption
    return {"data": get_feature_adoption(days=min(days, 365)), "days": days}


@app.get("/api/admin/analytics/funnel")
async def analytics_funnel_endpoint(
    days: int = 90,
    admin: dict = Depends(get_admin_user),
):
    """Conversion funnel: Landing → Registration → First Search → Credit Purchase."""
    from analytics.event_queries import get_conversion_funnel
    return {"data": get_conversion_funnel(days=min(days, 365)), "days": days}


@app.get("/api/admin/analytics/top-pages")
async def analytics_top_pages_endpoint(
    days: int = 30,
    limit: int = 20,
    admin: dict = Depends(get_admin_user),
):
    """Most visited pages ranked by views and unique users."""
    from analytics.event_queries import get_top_pages
    return {"data": get_top_pages(days=min(days, 365), limit=min(limit, 50)), "days": days}


@app.get("/api/admin/analytics/top-clicks")
async def analytics_top_clicks_endpoint(
    days: int = 30,
    admin: dict = Depends(get_admin_user),
):
    """Most-clicked [data-track] elements."""
    from analytics.event_queries import get_top_clicks
    return {"data": get_top_clicks(days=min(days, 365)), "days": days}


@app.get("/api/admin/analytics/heatmap")
async def analytics_heatmap_endpoint(
    page: str,
    days: int = 30,
    admin: dict = Depends(get_admin_user),
):
    """Click coordinate data for a specific page route."""
    from analytics.event_queries import get_heatmap_data
    return {"data": get_heatmap_data(page=page, days=min(days, 365)), "page": page, "days": days}


@app.get("/api/admin/analytics/retention")
async def analytics_retention_endpoint(
    days: int = 60,
    admin: dict = Depends(get_admin_user),
):
    """User retention by cohort (D1/D7/D30 rates)."""
    from analytics.event_queries import get_retention
    return {"data": get_retention(days=min(days, 180)), "days": days}


@app.get("/api/admin/analytics/credit-patterns")
async def analytics_credit_patterns_endpoint(
    days: int = 30,
    admin: dict = Depends(get_admin_user),
):
    """Daily credit consumption vs purchase from credit_ledger."""
    from analytics.event_queries import get_credit_usage_over_time
    return {"data": get_credit_usage_over_time(days=min(days, 365)), "days": days}


@app.get("/api/admin/analytics/session-stats")
async def analytics_session_stats_endpoint(
    days: int = 30,
    admin: dict = Depends(get_admin_user),
):
    """Aggregate session metrics: bounce rate, total sessions."""
    from analytics.event_queries import get_session_stats
    return get_session_stats(days=min(days, 365))


@app.get("/api/admin/analytics/user-journey/{user_id}")
async def analytics_user_journey_endpoint(
    user_id: int,
    limit: int = 100,
    admin: dict = Depends(get_admin_user),
):
    """Full event timeline for a single user (their journey on the platform)."""
    from analytics.event_queries import get_user_journey
    return {"user_id": user_id, "events": get_user_journey(user_id=user_id, limit=min(limit, 500))}


# CRM Phase 1 (/api/crm, off unless CRM_ENABLED=true; docs/CRM_PHASE1_CONTRACT.md).
from crm import install as _install_crm  # noqa: E402

_install_crm(app, get_current_user)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
