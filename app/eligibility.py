"""
PatrAI eligibility engine (rules first).

Rules decide who qualifies. Each scheme gets one of three outcomes:
  eligible  every rule passes and nothing is left to confirm
  likely    every hard rule passes, but the user must confirm something the
            form does not ask (e.g. "manufacturing unit", "BPL card")
  excluded  a hard rule fails (wrong state, caste, gender, age, income, occupation)

Ranking only orders the eligible/likely list. Optional AI ranking lives in
ranking.py and can never add a scheme that the rules excluded.

No personal identifiers are used: the profile has no name, phone, Aadhaar or PAN.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

STATES = [
    "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar", "Chhattisgarh", "Goa", "Gujarat", "Haryana",
    "Himachal Pradesh", "Jharkhand", "Karnataka", "Kerala", "Madhya Pradesh", "Maharashtra", "Manipur",
    "Meghalaya", "Mizoram", "Nagaland", "Odisha", "Punjab", "Rajasthan", "Sikkim", "Tamil Nadu", "Telangana",
    "Tripura", "Uttar Pradesh", "Uttarakhand", "West Bengal", "Andaman and Nicobar Islands", "Chandigarh",
    "Dadra and Nagar Haveli and Daman and Diu", "Delhi", "Jammu and Kashmir", "Ladakh", "Lakshadweep", "Puducherry",
]

OCCUPATIONS = {
    "biz_planning": "planning to start a business",
    "biz_new": "running a business (under 2 years)",
    "biz_existing": "running a business (2 years or more)",
    "farmer": "farmer, fisher or livestock keeper",
    "street_vendor": "street vendor",
    "artisan": "artisan, craftsperson or weaver",
    "student": "student",
    "salaried": "salaried employee",
    "job_seeker": "looking for work",
    "homemaker": "homemaker",
    "retired": "retired",
}

# Family income bands (rupees per year): code -> (low, high). high None = no upper bound.
INCOME_BANDS = {
    "below_1l": (0, 100_000),
    "1l_2l": (100_000, 200_000),
    "2l_3l": (200_000, 300_000),
    "3l_6l": (300_000, 600_000),
    "6l_8l": (600_000, 800_000),
    "8l_12l": (800_000, 1_200_000),
    "12l_25l": (1_200_000, 2_500_000),
    "above_25l": (2_500_000, None),
}

CATEGORIES = {"general", "ews", "obc", "sc", "st", "prefer_not"}
GENDERS = {"female", "male", "other"}
AREAS = {"rural", "urban"}
FLAGS = {
    "udyam": "Udyam registration",
    "bpl": "BPL or Antyodaya ration card",
    "minority": "notified minority community",
    "disability": "disability certificate",
    "dpiit_startup": "DPIIT startup recognition",
    "owns_farmland": "farm land in your name",
}
GOALS = {"loan", "subsidy", "insurance", "pension", "training", "scholarship", "health", "housing", "support"}

CASTE_LABEL = {"sc": "SC", "st": "ST", "obc": "OBC", "ews": "EWS", "general": "General"}
PRIORITY_POINTS = {"HIGH": 36, "MEDIUM": 22, "LOW": 10}


@dataclass
class Profile:
    state: str
    area: str
    age: int
    gender: str
    category: str
    income_band: str
    occupation: str
    flags: frozenset = field(default_factory=frozenset)
    goal: Optional[str] = None


@dataclass
class Decision:
    scheme: dict
    status: str                      # eligible | likely | excluded
    reasons: list = field(default_factory=list)
    to_confirm: list = field(default_factory=list)
    failed: list = field(default_factory=list)
    score: float = 0.0


def rupees(n: int) -> str:
    if n >= 100_000:
        lakh = n / 100_000
        return f"₹{lakh:g} lakh"
    return f"₹{n:,}"


def load_schemes(path: Path | str) -> tuple[dict, list[dict]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    active = [s for s in data["schemes"] if s.get("status") == "active" and s.get("rules")]
    return data.get("meta", {}), active


def _income_check(limit: int, band: str):
    low, high = INCOME_BANDS[band]
    if low >= limit and not (low == limit == 0):
        if low > limit:
            return "fail"
        return "check"
    if high is not None and high <= limit:
        return "pass"
    return "check"


def evaluate(scheme: dict, p: Profile) -> Decision:
    r = scheme["rules"]
    d = Decision(scheme=scheme, status="excluded")

    # State
    states = r.get("states") or ["ALL"]
    if "ALL" not in states:
        if p.state in states:
            d.reasons.append(f"A {p.state} government scheme")
        else:
            d.failed.append(f"only for {', '.join(states)}")

    # Age
    if r.get("min_age") and p.age < r["min_age"]:
        d.failed.append(f"minimum age {r['min_age']}")
    if r.get("max_age") and p.age > r["max_age"]:
        d.failed.append(f"maximum age {r['max_age']}")

    # Gender
    genders = r.get("genders")
    if genders:
        if p.gender in genders:
            d.reasons.append("For women applicants" if genders == ["female"] else "Matches your gender")
        elif p.gender == "other" and genders == ["female"]:
            d.to_confirm.append("This scheme is for women; check whether transgender applicants are covered")
        else:
            d.failed.append("women only" if genders == ["female"] else f"only for {', '.join(genders)}")

    # Caste / category
    castes = r.get("castes")
    if castes:
        label = "/".join(CASTE_LABEL.get(c, c.upper()) for c in castes)
        if p.category in castes:
            d.reasons.append(f"Reserved for {label} applicants, which matches your category")
        elif p.category == "prefer_not":
            d.to_confirm.append(f"Only for {label} applicants")
        else:
            d.failed.append(f"only for {label}")

    # Alternative rules (e.g. Stand-Up India: women OR SC/ST)
    alts = r.get("any_of")
    if alts:
        hit, maybe = None, False
        for alt in alts:
            if "gender" in alt and p.gender in alt["gender"]:
                hit = "For women entrepreneurs"
            if "castes" in alt:
                if p.category in alt["castes"]:
                    hit = hit or "For SC/ST entrepreneurs, which matches your category"
                elif p.category == "prefer_not":
                    maybe = True
        if hit:
            d.reasons.append(hit)
        elif maybe:
            d.to_confirm.append("Only for women or SC/ST applicants")
        else:
            d.failed.append("only for women or SC/ST")

    # Rural / urban
    loc = r.get("location")
    if loc:
        if p.area == loc:
            d.reasons.append(f"For {loc} areas")
        else:
            d.failed.append(f"{loc} areas only")

    # Family income
    limit = r.get("max_family_income")
    if limit:
        res = _income_check(limit, p.income_band)
        if res == "fail":
            d.failed.append(f"family income limit {rupees(limit)}")
        elif res == "check":
            d.to_confirm.append(f"Family income must be up to {rupees(limit)} a year")
        else:
            d.reasons.append(f"Your income is within the {rupees(limit)} limit")

    # Occupation
    occs = r.get("occupations")
    if occs:
        if p.occupation in occs:
            if len(occs) <= 3:
                d.reasons.append(f"Made for people who are {OCCUPATIONS[p.occupation]}")
            else:
                d.reasons.append(f"Open to people who are {OCCUPATIONS[p.occupation]}")
        else:
            d.failed.append("not for your occupation")

    # Already done (e.g. Udyam registration for someone already registered)
    skip = r.get("skip_if_flag")
    if skip and skip in p.flags:
        d.failed.append(f"you already have {FLAGS.get(skip, skip)}")

    # Conditions
    for c in r.get("conditions") or []:
        if c in FLAGS:
            if c in p.flags:
                d.reasons.append(f"You have {FLAGS[c]}")
                continue
            if c == "udyam":
                d.to_confirm.append("Needs Udyam registration (free, online at udyamregistration.gov.in)")
            elif c == "bpl":
                if p.income_band == "below_1l":
                    d.to_confirm.append("Needs a BPL or Antyodaya ration card")
                else:
                    d.failed.append("BPL families only")
            elif c in ("minority", "disability"):
                d.failed.append(f"needs {FLAGS[c]}")
            elif c == "dpiit_startup":
                d.to_confirm.append("Needs DPIIT startup recognition")
            elif c == "owns_farmland":
                d.to_confirm.append("Needs farm land records in your name")
        else:
            d.to_confirm.append(c)

    if d.failed:
        d.status = "excluded"
    else:
        d.status = "likely" if d.to_confirm else "eligible"
    return d


def score(d: Decision, p: Profile) -> float:
    s = d.scheme
    r = s["rules"]
    pts = PRIORITY_POINTS.get(s.get("priority", "LOW"), 10)
    if d.status == "eligible":
        pts += 6
    if r.get("castes") or r.get("any_of"):
        pts += 12
    if r.get("genders"):
        pts += 10
    if "ALL" not in (r.get("states") or ["ALL"]):
        pts += 12
    occs = r.get("occupations")
    if occs:
        pts += 10 if len(occs) <= 3 else 5
    else:
        pts -= 8  # general citizen scheme: useful, but less specific
    if p.goal and p.goal in (s.get("goals") or []):
        pts += 15
    pts -= min(6, 2 * len(d.to_confirm))
    if any("group scheme" in c for c in r.get("conditions") or []):
        pts -= 8  # needs a cluster, FPO or SHG, not one person applying alone
    return float(pts)


def match(schemes: Iterable[dict], p: Profile) -> tuple[list[Decision], int]:
    kept, excluded = [], 0
    for s in schemes:
        d = evaluate(s, p)
        if d.status == "excluded":
            excluded += 1
            continue
        d.score = score(d, p)
        kept.append(d)
    kept.sort(key=lambda d: (-d.score, d.scheme["name"]))
    return kept, excluded


def profile_summary(p: Profile) -> str:
    """Category-level description for optional AI ranking. Never includes identifiers."""
    low, high = INCOME_BANDS[p.income_band]
    inc = f"above {rupees(low)}" if high is None else f"{rupees(low)} to {rupees(high)}"
    parts = [
        f"A {p.age}-year-old {'woman' if p.gender == 'female' else 'man' if p.gender == 'male' else 'person'}",
        f"in a {p.area} area of {p.state}, India,",
        f"who is {OCCUPATIONS[p.occupation]},",
        f"with family income {inc} a year.",
    ]
    if p.goal:
        parts.append(f"Main need: {p.goal}.")
    return " ".join(parts)
