"""
PatrAI Scheme Matching API (v2).

Run locally:   uvicorn app.main:app --reload
Settings come only from environment variables (see .env.example). There are
no keys or URLs in this file.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.request
from collections import defaultdict, deque
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import ranking
from .eligibility import (CATEGORIES, FLAGS, GOALS, INCOME_BANDS, OCCUPATIONS, STATES, Profile, load_schemes,
                          match, profile_summary)

VERSION = "2.0.0"
ROOT = Path(__file__).resolve().parent.parent

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("patrai.api")


# ---------------------------------------------------------------------------
# Settings (environment only)
# ---------------------------------------------------------------------------
def _env_list(name: str, default: str) -> list[str]:
    return [x.strip() for x in os.getenv(name, default).split(",") if x.strip()]


ALLOWED_ORIGINS = _env_list("ALLOWED_ORIGINS", "https://patrai.in,https://www.patrai.in")
RATE_LIMIT_PER_MINUTE = int(os.getenv("RATE_LIMIT_PER_MINUTE", "30"))
ENABLE_DOCS = os.getenv("ENABLE_DOCS", "false").lower() == "true"
SCHEMES_SOURCE = os.getenv("SCHEMES_SOURCE", "file").lower()          # file | supabase
SCHEMES_FILE = os.getenv("SCHEMES_FILE", str(ROOT / "data" / "schemes_master.json"))
MAX_BODY_BYTES = 4096


# ---------------------------------------------------------------------------
# Scheme data
# ---------------------------------------------------------------------------
def _load_from_supabase() -> list[dict]:
    """Read-only load with the public anon key. RLS must allow SELECT only (see supabase/schema.sql)."""
    url = os.environ["SUPABASE_URL"].rstrip("/") + "/rest/v1/schemes?select=data&status=eq.active"
    key = os.environ["SUPABASE_ANON_KEY"]
    req = urllib.request.Request(url, headers={"apikey": key, "Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        rows = json.loads(resp.read())
    return [r["data"] for r in rows if r.get("data", {}).get("rules")]


def load_data():
    if SCHEMES_SOURCE == "supabase":
        try:
            schemes = _load_from_supabase()
            if schemes:
                log.info("Loaded %d schemes from Supabase", len(schemes))
                return {"source": "supabase"}, schemes
            log.warning("Supabase returned no schemes; falling back to the bundled file")
        except Exception as exc:
            log.warning("Supabase load failed (%s); falling back to the bundled file", type(exc).__name__)
    meta, schemes = load_schemes(SCHEMES_FILE)
    log.info("Loaded %d active schemes from file", len(schemes))
    return meta, schemes


META, SCHEMES = load_data()


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
app = FastAPI(
    title="PatrAI Scheme Matching API",
    version=VERSION,
    docs_url="/docs" if ENABLE_DOCS else None,
    redoc_url=None,
    openapi_url="/openapi.json" if ENABLE_DOCS else None,
)


# Simple per-IP rate limit (in memory). Fine for one server; use Redis if you run several.
_hits: dict[str, deque] = defaultdict(deque)
_lock = threading.Lock()


def client_ip(request: Request) -> str:
    # Render and Railway put the visitor's IP at the end of X-Forwarded-For.
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


def rate_limited(ip: str) -> bool:
    now = time.monotonic()
    with _lock:
        q = _hits[ip]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= RATE_LIMIT_PER_MINUTE:
            return True
        q.append(now)
        if len(_hits) > 50_000:  # stop memory growing without bound
            _hits.clear()
        return False


@app.middleware("http")
async def guard(request: Request, call_next):
    if request.method == "POST":
        size = request.headers.get("content-length")
        if size is None or not size.isdigit() or int(size) > MAX_BODY_BYTES:
            return JSONResponse({"detail": "Request too large or missing length."}, status_code=413)
        if rate_limited(client_ip(request)):
            return JSONResponse({"detail": "Too many requests. Please wait a minute and try again."}, status_code=429)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


# CORS is added last so it wraps everything, including 413/429 replies.
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
    allow_credentials=False,
    max_age=600,
)


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    log.error("Unhandled error on %s: %s", request.url.path, type(exc).__name__)
    return JSONResponse({"detail": "Something went wrong. Please try again."}, status_code=500)


# ---------------------------------------------------------------------------
# Request model: no name, phone, Aadhaar or PAN; unknown fields are rejected
# ---------------------------------------------------------------------------
class MatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    consent: Literal[True] = Field(description="User agreed to the notice before submitting")
    state: str
    area: Literal["rural", "urban"]
    age: int = Field(ge=10, le=110)
    gender: Literal["female", "male", "other"]
    category: Literal["general", "ews", "obc", "sc", "st", "prefer_not"]
    income_band: Literal[tuple(INCOME_BANDS)]  # type: ignore[valid-type]
    occupation: Literal[tuple(OCCUPATIONS)]  # type: ignore[valid-type]
    flags: list[Literal[tuple(FLAGS)]] = Field(default_factory=list, max_length=len(FLAGS))  # type: ignore[valid-type]
    goal: Optional[Literal[tuple(GOALS)]] = None  # type: ignore[valid-type]

    @field_validator("state")
    @classmethod
    def known_state(cls, v: str) -> str:
        if v not in STATES:
            raise ValueError("Unknown state")
        return v


@app.get("/health")
def health():
    return {"status": "ok", "version": VERSION, "schemes": len(SCHEMES)}


@app.get("/options")
def options():
    """Lists the form uses, so the website and the API never drift apart."""
    return {
        "states": STATES,
        "occupations": OCCUPATIONS,
        "income_bands": list(INCOME_BANDS),
        "categories": sorted(CATEGORIES),
        "flags": FLAGS,
        "goals": sorted(GOALS),
        "scheme_count": len(SCHEMES),
    }


def _card(d) -> dict:
    s = d.scheme
    return {
        "scheme_id": s["scheme_id"],
        "name": s["name"],
        "status": d.status,
        "level": s.get("level"),
        "category": s.get("category"),
        "description": s.get("description"),
        "benefits": s.get("benefits", [])[:3],
        "max_benefit": s.get("max_benefit"),
        "why_you_match": d.reasons[:4],
        "to_confirm": d.to_confirm[:4],
        "documents": s.get("documents", [])[:5],
        "common_rejection_reasons": s.get("rejection_reasons", [])[:2],
        "how_to_apply": s.get("app_mode"),
        "official_portal": s.get("official_portal"),
        "helpline": s.get("helpline"),
        "last_checked": s.get("last_verified"),
        "source_urls": s.get("source_urls", [])[:2],
        "fields_to_verify": [u for u in s.get("unverified", []) if not u.startswith("all_fields")],
    }


@app.post("/match")
def match_endpoint(body: MatchRequest, top_n: int = Query(15, ge=1, le=30)):
    p = Profile(
        state=body.state, area=body.area, age=body.age, gender=body.gender, category=body.category,
        income_band=body.income_band, occupation=body.occupation, flags=frozenset(body.flags), goal=body.goal,
    )
    decisions, excluded = match(SCHEMES, p)
    decisions, ai_used = ranking.rerank(decisions, profile_summary(p))
    top = decisions[:top_n]
    return {
        "total_checked": len(SCHEMES),
        "total_matches": len(decisions),
        "eligible": sum(d.status == "eligible" for d in decisions),
        "likely": sum(d.status == "likely" for d in decisions),
        "excluded": excluded,
        "ai_ranking": ai_used,
        "notice": "Scheme details were last checked in May 2026 and can change. "
                  "Always confirm on the official portal before you apply. PatrAI does not store your answers.",
        "matches": [_card(d) for d in top],
    }
