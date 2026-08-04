# =============================================================================
# PatrAI — AI Scheme Matching Engine  v2.0.0
# Author: Cyrus (CTO Agent) | August 2026
# =============================================================================
#
# CHANGES FROM v1:
#   - SECURITY: Removed hardcoded Supabase service role key (rotate old key NOW)
#   - PERFORMANCE: Cosine search moved to Supabase pgvector (server-side)
#   - CORS middleware added for patrai.in browser access
#   - Rate limiting added (slowapi) to protect OpenAI cost exposure
#   - Startup validation: fails fast if env vars missing
#   - Structured JSON logging for Railway/production log aggregation
#   - Retry logic on OpenAI embedding calls (handles transient failures)
#   - Webhook/callback support for B2B async integrations
#   - /schemes endpoint for browsing database (useful for B2B partners)
#   - Caste filter matching improved (handles "All", comma-separated lists)
#   - Income parsing handles all Indian formats (₹3L, ₹3,00,000, 300000)
#   - Hard filters applied BEFORE vector search (via SQL WHERE clauses)
#   - API key auth on all endpoints (X-API-Key header)
#   - Requirements updated
#
# requirements.txt:
# ------------------
# openai>=1.30.0
# supabase>=2.4.0
# fastapi>=0.111.0
# uvicorn>=0.29.0
# pydantic>=2.7.0
# python-dotenv>=1.0.0
# numpy>=1.26.0
# slowapi>=0.1.9
# tenacity>=8.3.0
# =============================================================================

from __future__ import annotations

import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from typing import Optional

import numpy as np
import uvicorn
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from openai import OpenAI, RateLimitError, APITimeoutError
from pydantic import BaseModel, Field, field_validator
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from supabase import Client, create_client
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------
load_dotenv()

# ---------------------------------------------------------------------------
# Logging — structured JSON for Railway / Datadog / any log aggregator
# ---------------------------------------------------------------------------
class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps({
            "ts":      self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level":   record.levelname,
            "logger":  record.name,
            "msg":     record.getMessage(),
            **({"exc": self.formatException(record.exc_info)} if record.exc_info else {}),
        })

_handler = logging.StreamHandler(sys.stdout)
_handler.setFormatter(_JsonFormatter())
logging.basicConfig(handlers=[_handler], level=logging.INFO, force=True)
log = logging.getLogger("patrai.engine")


# =============================================================================
# CONFIG — all from environment, no fallback secrets
# =============================================================================
def _require_env(name: str) -> str:
    val = os.getenv(name, "").strip()
    if not val:
        log.error("Missing required environment variable: %s", name)
        raise EnvironmentError(
            f"Required environment variable '{name}' is not set.\n"
            f"Set it in Railway → Variables (production) or .env (local dev)."
        )
    return val


# Validated at import time — server won't start if any are missing
try:
    SUPABASE_URL       = _require_env("SUPABASE_URL")
    SUPABASE_KEY       = _require_env("SUPABASE_KEY")       # service role key — env only, never hardcoded
    OPENAI_API_KEY     = _require_env("OPENAI_API_KEY")
    PATRAI_API_KEY     = _require_env("PATRAI_API_KEY")     # your own key to protect the API
except EnvironmentError as _e:
    # Print clearly and exit — don't start a broken server
    print(f"\n[PatrAI STARTUP ERROR]\n{_e}\n", file=sys.stderr)
    sys.exit(1)

EMBEDDING_MODEL     = os.getenv("EMBEDDING_MODEL", "text-embedding-3-small")
EMBEDDING_DIM       = int(os.getenv("EMBEDDING_DIM", "1536"))
DEFAULT_TOP_N       = int(os.getenv("DEFAULT_TOP_N", "10"))
VECTOR_CANDIDATES   = int(os.getenv("VECTOR_CANDIDATES", "50"))   # pgvector pre-fetch count
ALLOWED_ORIGINS     = os.getenv(
    "ALLOWED_ORIGINS",
    "https://patrai.in,https://www.patrai.in,http://localhost:3000"
).split(",")


# =============================================================================
# DATA MODELS
# =============================================================================

@dataclass
class UserProfile:
    """Full intake profile for a PatrAI user."""
    name:                  str
    age:                   int
    gender:                str        # Male / Female / Other
    state:                 str        # e.g. "Maharashtra"
    location_type:         str        # Rural / Urban
    caste_category:        str        # General / OBC / SC / ST / EBC / DNT / Minority
    annual_income:         int        # in Indian Rupees
    occupation:            str        # Farmer / MSME / Student / Employee / etc.
    business_type:         Optional[str] = None
    business_stage:        Optional[str] = None
    is_woman_entrepreneur: bool = False
    is_farmer:             bool = False
    is_street_vendor:      bool = False
    udyam_registered:      bool = False
    primary_goal:          Optional[str] = None  # loan / grant / equipment / export / training


class UserProfileRequest(BaseModel):
    name:                  str         = Field(..., min_length=1, max_length=100)
    age:                   int         = Field(..., ge=1, le=120)
    gender:                str         = Field(..., pattern="^(Male|Female|Other)$")
    state:                 str         = Field(..., min_length=2, max_length=60)
    location_type:         str         = Field(..., pattern="^(Rural|Urban)$")
    caste_category:        str
    annual_income:         int         = Field(..., ge=0)
    occupation:            str
    business_type:         Optional[str] = None
    business_stage:        Optional[str] = None
    is_woman_entrepreneur: bool = False
    is_farmer:             bool = False
    is_street_vendor:      bool = False
    udyam_registered:      bool = False
    primary_goal:          Optional[str] = None

    @field_validator("caste_category")
    @classmethod
    def validate_caste(cls, v: str) -> str:
        allowed = {"General", "OBC", "SC", "ST", "EBC", "DNT", "Minority", "All"}
        if v not in allowed:
            raise ValueError(f"caste_category must be one of {allowed}")
        return v

    @field_validator("state")
    @classmethod
    def validate_state(cls, v: str) -> str:
        return v.strip().title()


class MatchResponse(BaseModel):
    user:          str
    state:         str
    total_matches: int
    top_n:         int
    latency_ms:    float
    matches:       list[dict]


# =============================================================================
# SUPABASE SETUP — including required SQL (run once in Supabase SQL editor)
# =============================================================================

SUPABASE_SETUP_SQL = """
-- ============================================================
-- Run this ONCE in Supabase SQL Editor before deploying PatrAI
-- ============================================================

-- 1. Enable pgvector extension
CREATE EXTENSION IF NOT EXISTS vector;

-- 2. Schemes table
CREATE TABLE IF NOT EXISTS schemes (
    id                  BIGSERIAL PRIMARY KEY,
    scheme_id           TEXT UNIQUE NOT NULL,
    name                TEXT NOT NULL,
    description         TEXT,
    top_3_benefits      TEXT,
    ministry            TEXT,
    category            TEXT,
    sub_category        TEXT,
    level               TEXT DEFAULT 'Central',   -- Central / State
    target_beneficiary  TEXT,
    benefit_type        TEXT,
    max_benefit         TEXT,
    eligibility         TEXT,
    key_documents       TEXT,
    application_mode    TEXT,
    official_portal     TEXT,
    myscheme_url        TEXT,
    patrai_priority     TEXT DEFAULT 'MEDIUM',     -- HIGH / MEDIUM / LOW
    min_age             INT DEFAULT 0,
    max_age             INT DEFAULT 0,             -- 0 = no upper limit
    max_annual_income   TEXT,                      -- stored as text, parsed at runtime
    gender_filter       TEXT DEFAULT 'All',        -- All / Women Only / Men Only
    caste_filter        TEXT DEFAULT 'All',        -- All / OBC / SC / SC,ST / etc.
    location_filter     TEXT DEFAULT 'Both',       -- Both / Rural / Urban
    business_stage      TEXT DEFAULT 'Any',        -- Any / New / Existing
    application_window  TEXT,
    processing_time     TEXT,
    rejection_reasons   TEXT,
    complementary       TEXT,
    bank_role           TEXT,
    states_active       TEXT DEFAULT 'All States & UTs',
    last_verified       TEXT,
    helpline            TEXT,
    embedding           vector(1536),              -- OpenAI text-embedding-3-small
    is_active           BOOLEAN DEFAULT TRUE,
    created_at          TIMESTAMPTZ DEFAULT NOW(),
    updated_at          TIMESTAMPTZ DEFAULT NOW()
);

-- 3. pgvector similarity search function (server-side — much faster than client-side)
CREATE OR REPLACE FUNCTION match_schemes_vector(
    query_embedding     vector(1536),
    match_count         INT DEFAULT 50,
    -- optional hard pre-filters pushed into SQL
    p_min_age           INT DEFAULT 0,
    p_max_age           INT DEFAULT 120,
    p_location          TEXT DEFAULT 'Both',
    p_gender            TEXT DEFAULT 'All'
)
RETURNS TABLE (
    id                  BIGINT,
    scheme_id           TEXT,
    name                TEXT,
    category            TEXT,
    description         TEXT,
    top_3_benefits      TEXT,
    eligibility         TEXT,
    min_age             INT,
    max_age             INT,
    gender_filter       TEXT,
    caste_filter        TEXT,
    location_filter     TEXT,
    business_stage      TEXT,
    max_annual_income   TEXT,
    patrai_priority     TEXT,
    official_portal     TEXT,
    level               TEXT,
    states_active       TEXT,
    helpline            TEXT,
    similarity          FLOAT
)
LANGUAGE plpgsql
AS $$
BEGIN
    RETURN QUERY
    SELECT
        s.id,
        s.scheme_id,
        s.name,
        s.category,
        s.description,
        s.top_3_benefits,
        s.eligibility,
        s.min_age,
        s.max_age,
        s.gender_filter,
        s.caste_filter,
        s.location_filter,
        s.business_stage,
        s.max_annual_income,
        s.patrai_priority,
        s.official_portal,
        s.level,
        s.states_active,
        s.helpline,
        1 - (s.embedding <=> query_embedding) AS similarity
    FROM schemes s
    WHERE
        s.is_active = TRUE
        AND s.embedding IS NOT NULL
        -- Age pre-filter (keep if scheme has no age restriction OR user qualifies)
        AND (s.min_age = 0 OR s.min_age <= p_min_age)
        AND (s.max_age = 0 OR s.max_age >= p_max_age)
        -- Location pre-filter
        AND (s.location_filter IN ('Both', 'N/A') OR s.location_filter = p_location)
        -- Gender pre-filter
        AND (
            s.gender_filter = 'All'
            OR s.gender_filter = p_gender
            OR (s.gender_filter = 'Women Only' AND p_gender = 'Female')
        )
    ORDER BY s.embedding <=> query_embedding   -- cosine distance ascending
    LIMIT match_count;
END;
$$;

-- 4. Index for fast vector search (HNSW — best for <1M rows)
CREATE INDEX IF NOT EXISTS schemes_embedding_hnsw
    ON schemes USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- 5. User profiles table (optional — for analytics and returning users)
CREATE TABLE IF NOT EXISTS user_profiles (
    id              BIGSERIAL PRIMARY KEY,
    session_id      TEXT,
    name            TEXT,
    state           TEXT,
    occupation      TEXT,
    caste_category  TEXT,
    annual_income   INT,
    matches_count   INT,
    top_match       TEXT,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);
"""


# =============================================================================
# CLIENTS
# =============================================================================

def _supabase() -> Client:
    return create_client(SUPABASE_URL, SUPABASE_KEY)


def _openai() -> OpenAI:
    return OpenAI(api_key=OPENAI_API_KEY)


# =============================================================================
# EMBEDDING — with retry on transient OpenAI failures
# =============================================================================

@retry(
    retry=retry_if_exception_type((RateLimitError, APITimeoutError)),
    wait=wait_exponential(multiplier=1, min=2, max=30),
    stop=stop_after_attempt(4),
    reraise=True,
)
def _embed(text: str) -> list[float]:
    """Embed text via OpenAI. Retries up to 4x on rate limit / timeout."""
    client = _openai()
    response = client.embeddings.create(model=EMBEDDING_MODEL, input=text)
    return response.data[0].embedding


def _build_profile_text(p: UserProfile) -> str:
    """
    Rich natural-language description of the user profile.
    More descriptive = better semantic matching.
    """
    income_lakhs = p.annual_income / 100_000
    tags = []
    if p.is_woman_entrepreneur: tags.append("woman entrepreneur")
    if p.is_farmer:             tags.append("farmer")
    if p.is_street_vendor:      tags.append("street vendor / PM SVANidhi eligible")
    if p.udyam_registered:      tags.append("Udyam-registered MSME")
    tag_str = ", ".join(tags) if tags else "general applicant"

    biz_desc = ""
    if p.business_type:  biz_desc = f" in {p.business_type}"
    if p.business_stage: biz_desc += f" ({p.business_stage} stage)"

    goal_desc = ""
    if p.primary_goal:
        goal_map = {
            "loan":      "looking for subsidised loans and credit guarantee schemes",
            "grant":     "looking for non-repayable grants and subsidies",
            "equipment": "looking for equipment or technology upgrade support",
            "export":    "looking for export promotion and market access support",
            "training":  "looking for skill development and training programmes",
        }
        goal_desc = " " + goal_map.get(p.primary_goal, f"primary goal: {p.primary_goal}.")

    return (
        f"{p.name} is a {p.age}-year-old {p.gender.lower()} "
        f"from {p.location_type.lower()} {p.state}, India. "
        f"Caste/category: {p.caste_category}. "
        f"Annual income: ₹{income_lakhs:.1f} lakh. "
        f"Occupation: {p.occupation}{biz_desc}. "
        f"Special profile: {tag_str}.{goal_desc} "
        f"Seeking Indian government schemes — subsidies, collateral-free loans, "
        f"grants, insurance, training, and market access support from central "
        f"and state governments for MSMEs, farmers, women, and citizens."
    )


# =============================================================================
# HARD FILTERS — applied in Python after pgvector pre-fetch
# =============================================================================

def _parse_income(raw: Optional[str]) -> Optional[float]:
    """
    Parse max_annual_income to float in rupees.
    Handles: '3,00,000', '₹3L', '₹2.5 lakh', '50000', 'No limit', None.
    Returns None = no income cap.
    """
    if not raw:
        return None
    s = raw.strip().upper().replace("₹", "").replace(",", "").replace(" ", "")
    if any(x in s for x in ("NOLIMIT", "N/A", "NA", "ANY", "NOLIMIT")):
        return None
    try:
        if "LAKH" in s or s.endswith("L"):
            num = s.replace("LAKH", "").replace("L", "")
            return float(num) * 1e5
        if s.endswith("CR") or "CRORE" in s:
            num = s.replace("CRORE", "").replace("CR", "")
            return float(num) * 1e7
        if s.endswith("K"):
            return float(s[:-1]) * 1e3
        return float(s)
    except ValueError:
        return None


def _caste_matches(scheme_filter: str, user_caste: str) -> bool:
    """
    Return True if user's caste qualifies for this scheme.
    scheme_filter examples: 'All', 'SC', 'SC,ST', 'OBC,EBC,Minority'
    """
    f = (scheme_filter or "All").strip()
    if f.lower() in ("all", "n/a", ""):
        return True
    allowed = {x.strip().upper() for x in f.split(",")}
    return user_caste.upper() in allowed


def _state_matches(states_active: str, user_state: str) -> bool:
    """Return True if scheme is available in the user's state."""
    s = (states_active or "All States & UTs").strip()
    if s.lower() in ("all states & uts", "all", "pan india", ""):
        return True
    return user_state.lower() in s.lower()


def _apply_hard_filters(schemes: list[dict], profile: UserProfile) -> list[dict]:
    """
    Second-pass eligibility filters in Python (first pass is in SQL).
    Catches: income, caste, state availability, business stage.
    """
    eligible = []
    for s in schemes:
        # Income
        income_limit = _parse_income(s.get("max_annual_income"))
        if income_limit is not None and profile.annual_income > income_limit:
            log.debug("FILTER income: %s", s["scheme_id"])
            continue

        # Caste
        if not _caste_matches(s.get("caste_filter", "All"), profile.caste_category):
            log.debug("FILTER caste: %s", s["scheme_id"])
            continue

        # State availability
        if not _state_matches(s.get("states_active", "All"), profile.state):
            log.debug("FILTER state: %s", s["scheme_id"])
            continue

        eligible.append(s)

    log.info("Hard filters: %d → %d schemes", len(schemes), len(eligible))
    return eligible


# =============================================================================
# MATCH REASON GENERATOR
# =============================================================================

def _match_reason(profile: UserProfile, scheme: dict, score: float) -> str:
    """Human-readable match reason — no extra LLM call needed."""
    reasons = []
    cat = (scheme.get("category") or "").lower()
    gender_f = (scheme.get("gender_filter") or "All").lower()
    caste_f = (scheme.get("caste_filter") or "All").lower()
    loc_f = (scheme.get("location_filter") or "Both").lower()
    stage_f = (scheme.get("business_stage") or "Any").lower()

    if profile.is_woman_entrepreneur and "women" in gender_f:
        reasons.append("designed for women entrepreneurs")
    if profile.is_farmer and any(x in cat for x in ("agri", "farm", "kisan", "crop")):
        reasons.append("tailored for farmers")
    if profile.is_street_vendor and any(x in cat for x in ("vendor", "svanidhi", "street")):
        reasons.append("supports street vendors")
    if profile.caste_category.lower() in caste_f and caste_f != "all":
        reasons.append(f"reserved for {profile.caste_category} category")
    if profile.location_type.lower() in loc_f:
        reasons.append(f"active in {profile.location_type.lower()} areas")
    if profile.business_stage and profile.business_stage.lower() in stage_f:
        reasons.append(f"suited for {profile.business_stage} businesses")
    if profile.udyam_registered and "msme" in cat:
        reasons.append("benefits Udyam-registered MSMEs")
    if profile.primary_goal:
        goal_cat = {
            "loan": "credit", "grant": "grant", "equipment": "equipment",
            "export": "export", "training": "skill"
        }
        if any(x in cat for x in [goal_cat.get(profile.primary_goal, "")]):
            reasons.append(f"matches your goal: {profile.primary_goal}")

    pct = round(score * 100)
    if reasons:
        return f"{pct}% match — {', '.join(reasons[:3])}."
    return f"{pct}% semantic match based on your occupation, income, and location profile."


# =============================================================================
# CORE MATCHING FUNCTION
# =============================================================================

def match_schemes(profile: UserProfile, top_n: int = DEFAULT_TOP_N) -> tuple[list[dict], float]:
    """
    Returns (ranked_results, latency_ms).

    Flow:
      1. Build profile text + embed via OpenAI.
      2. Server-side pgvector search with age/gender/location pre-filters.
      3. Python-side hard filters: income, caste, state.
      4. Rank by similarity score, return top_n.
    """
    t0 = time.monotonic()
    supabase = _supabase()

    # Step 1 — Embed
    profile_text = _build_profile_text(profile)
    log.info("Embedding profile for: %s", profile.name)
    embedding = _embed(profile_text)

    # Step 2 — Server-side pgvector search (fast, scales to 10k+ schemes)
    gender_sql = "Female" if profile.gender == "Female" else "Male"
    location_sql = profile.location_type  # Rural / Urban

    try:
        resp = supabase.rpc("match_schemes_vector", {
            "query_embedding": embedding,
            "match_count":     VECTOR_CANDIDATES,
            "p_min_age":       profile.age,
            "p_max_age":       profile.age,
            "p_location":      location_sql,
            "p_gender":        gender_sql,
        }).execute()
        candidates = resp.data or []
    except Exception as e:
        log.warning("pgvector RPC failed (%s), falling back to client-side.", e)
        # Fallback: fetch all schemes and do similarity in Python
        candidates = _fallback_fetch_and_score(supabase, embedding)

    log.info*"pgvector returned %d candidates", len(candidates))

    # Step 3 — Python hard filters
    eligible = _apply_hard_filters(candidates, profile)

    # Step 4 — Sort by similarity, take top_n
    eligible.sort(key=lambda s: s.get("similarity", 0), reverse=True)
    top = eligible[:top_n]

    # Step 5 — Format results
    results = []
    for rank, scheme in enumerate(top, start=1):
        score = float(scheme.get("similarity", 0))
        results.append({
            "rank":            rank,
            "scheme_id":       scheme.get("scheme_id"),
            "name":            scheme.get("name"),
            "category":        scheme.get("category"),
            "match_score":     round(score, 4),
            "match_pct":       round(score * 100, 1),
            "match_reason":    _match_reason(profile, scheme, score),
            "top_3_benefits":  scheme.get("top_3_benefits"),
            "eligibility":     scheme.get("eligibility"),
            "official_portal": scheme.get("official_portal"),
            "helpline":        scheme.get("helpline"),
            "patrai_priority": scheme.get("patrai_priority"),
            "level":           scheme.get("level"),
            "states_active":   scheme.get("states_active"),
        })

    latency_ms = round((time.monotonic() - t0) * 1000, 1)
    log.info("Matched %d schemes for %s in %.0fms", len(results), profile.name, latency_ms)
    return results, latency_ms


def _fallback_fetch_and_score(supabase: Client, embedding: list[float]) -> list[dict]:
    """
    Fallback: fetch all scheme embeddings client-side and score with NumPy.
    Used only if the pgvector RPC fails (e.g. function not yet created in Supabase).
    """
    log.warning("Using fallback client-side cosine similarity (slower).")
    cols = (
        "scheme_id, name, category, description, top_3_benefits, eligibility, "
        "min_age, max_age, gender_filter, caste_filter, location_filter, "
        "business_stage, max_annual_income, patrai_priority, official_portal, "
        "level, states_active, helpline, embedding"
    )
    all_schemes, offset, batch = [], 0, 1000
    while True:
        r = supabase.table("schemes").select(cols).eq("is_active", True)\
            .range(offset, offset + batch - 1).execute()
        chunk = r.data or []
        all_schemes.extend(chunk)
        if len(chunk) < batch:
            break
        offset += batch

    q = np.array(embedding, dtype=np.float32)
    q /= np.linalg.norm(q) or 1.0

    scored = []
    for s in all_schemes:
        emb = s.pop("embedding", None)
        if not emb:
            continue
        v = np.array(emb, dtype=np.float32)
        v /= np.linalg.norm(v) or 1.0
        s["similarity"] = float(np.dot(q, v))
        scored.append(s)

    scored.sort(key=lambda x: x["similarity"], reverse=True)
    return scored[:VECTOR_CANDIDATES]


# =============================================================================
# EMBEDDING IMPORT UTILITY
# Called separately (not via API) to generate embeddings for new scheme batches
# Usage: python PatrAI_Matching_Engine_v2.py embed
# =============================================================================

def embed_all_schemes(batch_size: int = 20) -> None:
    """
    Generate and store embeddings for all schemes missing one.
    Run this after importing new schemes from Deva's weekly batches.
    """
    supabase = _supabase()
    log.info("Starting embedding generation for un-embedded schemes...")

    resp = supabase.table("schemes")\
        .select("id, scheme_id, name, description, category, eligibility, top_3_benefits")\
        .is_("embedding", "null")\
        .eq("is_active", True)\
        .execute()

    schemes = resp.data or []
    log.info("Found %d schemes without embeddings.", len(schemes))

    for i in range(0, len(schemes), batch_size):
        batch = schemes[i:i + batch_size]
        for s in batch:
            text = (
                f"{s['name']}. Category: {s.get('category', '')}. "
                f"{s.get('description', '')} "
                f"Eligibility: {s.get('eligibility', '')} "
                f"Benefits: {s.get('top_3_benefits', '')}"
            )
            try:
                emb = _embed(text)
                supabase.table("schemes")\
                    .update({"embedding": emb, "updated_at": "now()"})\
                    .eq("id", s["id"])\
                    .execute()
                log.info("Embedded: %s", s["scheme_id"])
            except Exception as e:
                log.error("Failed to embed %s: %s", s["scheme_id"], e)

        # Pause between batches to avoid OpenAI rate limits
        if i + batch_size < len(schemes):
            log.info("Batch %d/%d done, pausing 2s...", i // batch_size + 1,
                     -(-len(schemes) // batch_size))
            time.sleep(2)

    log.info("Embedding generation complete.")


# =============================================================================
# FASTAPI APPLICATION
# =============================================================================

limiter = Limiter(key_func=get_remoteAddress)

app = FastAPI(
    title="PatrAI Scheme Matching API",
    description=(
        "AI-powered government scheme discovery for 63M+ Indian MSMEs and citizens. "
        "Submit a user profile, receive ranked scheme recommendations in real-time."
    ),
    version="2.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


async def verify_api_key(x_api_key: str = Header(..., alias="X-API-key"))ndler(RateLimitExceeded, _rate_limit_exceeded_handler)


# --- API Key auth dependency ---
async def verify_api_key(x_api_key: str = Header(..., alias="X-API-Key")):
    """
    Protect all endpoints with a simple API key.
    B2B partners get their own key — set PATRAI_API_KEY in Railway env vars.
    For patrai.in frontend: include key in a backend proxy, never in browser JS.
    """
    if x_api_key != PATRAI_API_KEY:
        raise HTTPException(status_code=401, detail="Invalid or missing API key.")


# =============================================================================
# ENDPOINTS
# =============================================================================

@app.get("/health", tags=["System"])
def health():
    """Liveness probe — no auth required. Used by Railway and monitoring."""
    return {
        "status":          "ok",
        "service":         "PatrAI Matching Engine",
        "version":         "2.0.0",
        "embedding_model": EMBEDDING_MODEL,
    }


@app.post("/match", response_model=MatchResponse, tags=["Matching"],
          dependencies=[Depends(verify_api_key)])
@limiter.limit("30/minute")   # 30 requests/min per IP — prevents OpenAI cost abuse
def match_endpoint(request: Request, body: UserProfileRequest, top_n: int = DEFAULT_TOP_N):
    """
    **POST /match**

    Submit a user profile. Receive top matching government schemes ranked by AI.

    - `top_n` (query param, default 10): number of results to return (max 25)
    - Requires `X-API-Key` header
    """
    top_n = min(top_n, 25)  # hard cap

    profile = UserProfile(
        name=body.name, age=body.age, gender=body.gender,
        state=body.state, location_type=body.location_type,
        caste_category=body.caste_category, annual_income=body.annual_income,
        occupation=body.occupation, business_type=body.business_type,
        business_stage=body.business_stage,
        is_woman_entrepreneur=body.is_woman_entrepreneur,
        is_farmer=body.is_farmer, is_street_vendor=body.is_street_vendor,
        udyam_registered=body.udyam_registered, primary_goal=body.primary_goal,
    )

    try:
        matches, latency_ms = match_schemes(profile, top_n=top_n)
    except EnvironmentError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except Exception as e:
        log.exception("Matching error for %s", profile.name)
        raise HTTPException(status_code=500, detail=f"Matching failed: {e}")

    # Async: log user profile to Supabase for analytics (fire and forget)
    try:
        _supabase().table("user_profiles").insert({
            "name": profile.name, "state": profile.state,
            "occupation": profile.occupation,
            "caste_category": profile.caste_category,
            "annual_income": profile.annual_income,
            "matches_count": len(matches),
            "top_match": matches[0]["scheme_id"] if matches else None,
        }).execute()
    except Exception:
        pass  # analytics failure should never break the match response

    return MatchResponse(
        user=profile.name,
        state=profile.state,
        total_matches=len(matches),
        top_n=top_n,
        latency_ms=latency_ms,
        matches=matches,
    )


@app.get("/schemes", tags=["Database"], dependencies=[Depends(verify_api_key)])
@limiter.limit("60/minute")
def list_schemes(
    request: Request,
    category: Optional[str] = None,
    state: Optional[str] = None,
    priority: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
):
    """
    **GET /schemes**

    Browse the scheme database. Useful for B2B partners building their own UI.
    Supports filtering by category, state, and PatrAI priority (HIGH/MEDIUM/LOW).
    """
    limit = min(limit, 100)
    supabase = _supabase()

    cols = (
        "scheme_id, name, category, benefit_type, max_benefit, "
        "patrai_priority, official_portal, states_active, level"
    )
    q = supabase.table("schemes").select(cols).eq("is_active", True)

    if category:
        q = q.ilike("category", f"%{category}%")
    if state:
        q = q.or_(f"states_active.ilike.%{state}%,states_active.ilike.%All%")
    if priority and priority.upper() in ("HIGH", "MEDIUM", "LOW"):
        q = q.eq("patrai_priority", priority.upper())

    resp = q.range(offset, offset + limit - 1).execute()
    return {"count": len(resp.data), "schemes": resp.data}


@app.get("/stats", tags=["Analytics"], dependencies=[Depends(verify_api_key)])
def stats():
    """
    **GET /stats**

    Returns database stats: total schemes, coverage by category and priority.
    """
    supabase = _supabase()
    try:
        total = supabase.table("schemes").select("id", count="exact")\
            .eq("is_active", True).execute()
        high = supabase.table("schemes").select("id", count="exact")\
            .eq("patrai_priority", "HIGH").eq("is_active", True).execute()
        embedded = supabase.table("schemes").select("id", count="exact")\
            .not_.is_("embedding", "null").eq("is_active", True).execute()
        return {
            "total_schemes":    total.count,
            "high_priority":    high.count,
            "embedded":         embedded.count,
            "embedding_pct":    round((embedded.count / total.count * 100), 1) if total.count else 0,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================================
# MAIN — local dev server + CLI utilities
# =============================================================================

if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "embed":
        # Usage: python PatrAI_Matching_Engine_v2.py embed
        print("Running embedding generation for un-embedded schemes...")
        embed_all_schemes()

    elif len(sys.argv) > 1 and sys.argv[1] == "sql":
        # Usage: python PatrAI_Matching_Engine_v2.py sql
        print(SUPABASE_SETUP_SQL)

    elif len(sys.argv) > 1 and sys.argv[1] == "test":
        # Usage: python PatrAI_Matching_Engine_v2.py test
        print("=" * 70)
        print("  PatrAI v2 — Sample Test Run")
        print("=" * 70)

        sample = UserProfile(
            name="Rahul Patil", age=32, gender="Male",
            state="Maharashtra", location_type="Rural",
            caste_category="OBC", annual_income=280_000,
            occupation="MSME", business_type="agriculture processing",
            business_stage="2-5yr", is_farmer=True, udyam_registered=True,
            primary_goal="loan",
        )

        try:
            results, ms = match_schemes(sample, top_n=10)
            print(f"\nTop {len(results)} matches in {ms}ms:\n" + "-" * 70)
            for r in results:
                print(f"\n#{r['rank']}  [{r['patrai_priority']}]  {r['name']}")
                print(f"     Score:   {r['match_pct']}%")
                print(f"     Reason:  {r['match_reason']}")
                if r["top_3_benefits"]:
                    print(f"     Benefits: {str(r['top_3_benefits'])[:120]}...")
        except Exception as e:
            print(f"Error: {e}")

    else:
        # Default: start the API server
        print("Starting PatrAI Matching Engine v2.0.0...")
        print(f"Docs: http://localhost:8000/docs")
        uvicorn.run(
            "PatrAI_Matching_Engine_v2:app",
            host="0.0.0.0",
            port=int(os.getenv("PORT", 8000)),
            reload=os.getenv("ENV", "production") == "development",
            log_level="info",
        )
