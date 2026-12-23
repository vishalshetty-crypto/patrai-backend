"""
Run:  python -m pytest -q          (from the engine folder)
Print sample results:  python tests/test_engine.py
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("USE_OPENAI", "false")
os.environ.setdefault("RATE_LIMIT_PER_MINUTE", "1000")

from fastapi.testclient import TestClient  # noqa: E402

from app.eligibility import Profile, evaluate, load_schemes, match  # noqa: E402
from app.main import app  # noqa: E402

_, SCHEMES = load_schemes(ROOT / "data" / "schemes_master.json")
BY_ID = {s["scheme_id"]: s for s in SCHEMES}

PROFILES = {
    "Pune woman MSME founder": dict(state="Maharashtra", area="urban", age=34, gender="female", category="general",
                                    income_band="6l_8l", occupation="biz_new", flags=["udyam"], goal="loan"),
    "Rural farmer (UP)": dict(state="Uttar Pradesh", area="rural", age=46, gender="male", category="obc",
                              income_band="1l_2l", occupation="farmer", flags=["owns_farmland"], goal=None),
    "SC applicant (Karnataka, planning a business)": dict(state="Karnataka", area="urban", age=27, gender="male",
                                                          category="sc", income_band="1l_2l", occupation="biz_planning",
                                                          flags=[], goal="loan"),
    "Urban salaried employee (Delhi)": dict(state="Delhi", area="urban", age=29, gender="male", category="general",
                                            income_band="8l_12l", occupation="salaried", flags=[], goal=None),
}


def prof(**kw):
    kw = dict(kw)
    kw["flags"] = frozenset(kw.get("flags", []))
    return Profile(**kw)


def ids(profile):
    found, _ = match(SCHEMES, prof(**profile))
    return [d.scheme["scheme_id"] for d in found]


# ---------- hard filters ----------
def test_state_schemes_only_for_their_state():
    woman = PROFILES["Pune woman MSME founder"]
    got = ids(woman)
    assert "mah-cmegp" in got
    assert not any(i.startswith(("kar-", "guj-", "tn-", "up-", "raj-", "mp-")) for i in got)


def test_sc_only_schemes_hidden_from_general():
    got = ids(PROFILES["Urban salaried employee (Delhi)"])
    for sid in ("nsp-sc", "nssh", "sc-st-hub", "kar-sc-st-corp", "obc-finance", "tribal-entrepreneur"):
        assert sid not in got


def test_sc_applicant_gets_sc_schemes():
    got = ids(PROFILES["SC applicant (Karnataka, planning a business)"])
    for sid in ("nssh", "standup", "kar-sc-st-corp", "pmegp", "sc-st-hub"):
        assert sid in got, sid
    assert "tribal-entrepreneur" not in got  # ST only


def test_women_only_hidden_from_men():
    got = ids(PROFILES["Rural farmer (UP)"])
    assert "mahila-udyam-nidhi" not in got and "wep" not in got


def test_occupation_filter():
    farmer = ids(PROFILES["Rural farmer (UP)"])
    assert "pm-kisan" in farmer and "pmfby" in farmer and "pm-kisan-cc" in farmer
    assert "pmegp" not in farmer and "pm-svnidhi" not in farmer and "nsp-sc" not in farmer
    salaried = ids(PROFILES["Urban salaried employee (Delhi)"])
    assert "pm-kisan" not in salaried and "mudra-shishu" not in salaried


def test_income_limit_excludes_and_flags():
    p = dict(PROFILES["SC applicant (Karnataka, planning a business)"], income_band="8l_12l")
    assert "nssh" not in ids(p)                      # 5L limit (Dec 2026), clearly above
    p2 = dict(p, income_band="2l_3l")
    d = evaluate(BY_ID["nssh"], prof(**p2))          # band touches the limit -> confirm
    assert d.status in ("eligible", "likely")


def test_business_stage():
    est = dict(PROFILES["Pune woman MSME founder"], occupation="biz_existing")
    assert "sidbi-msme" in ids(est)
    assert "sidbi-msme" not in ids(PROFILES["Pune woman MSME founder"])  # under 2 years


def test_udyam_registration_hidden_when_already_registered():
    assert "udyam-reg" not in ids(PROFILES["Pune woman MSME founder"])
    no_udyam = dict(PROFILES["Pune woman MSME founder"], flags=[])
    assert "udyam-reg" in ids(no_udyam)


def test_prefer_not_to_say_shows_caste_schemes_as_confirm():
    p = dict(PROFILES["SC applicant (Karnataka, planning a business)"], category="prefer_not")
    d = evaluate(BY_ID["nssh"], prof(**p))
    assert d.status == "likely" and any("SC" in c for c in d.to_confirm)


def test_age_limits():
    old = dict(PROFILES["Urban salaried employee (Delhi)"], age=45)
    assert "apy" not in ids(old)          # 18-40
    assert "apy" in ids(PROFILES["Urban salaried employee (Delhi)"])


def test_pm_kisan_ranks_high_for_farmers():
    assert ids(PROFILES["Rural farmer (UP)"]).index("pm-kisan") < 3


def test_closed_schemes_switched_off():
    import json
    raw = {s["scheme_id"]: s for s in json.loads((ROOT / "data" / "schemes_master.json").read_text())["schemes"]}
    for sid in ("clcss", "nulm-sep", "pmvvy", "msme-samridhi", "pm-daksh"):
        assert raw[sid]["status"] in ("closed", "unconfirmed"), sid
    assert all(raw[s]["source_urls"] for s in raw if raw[s]["verified"])


def test_inactive_records_never_match():
    from app.eligibility import load_schemes as ls
    import json
    raw = json.loads((ROOT / "data" / "schemes_master.json").read_text())["schemes"]
    inactive = {s["scheme_id"] for s in raw if s["status"] != "active"}
    for p in PROFILES.values():
        assert not inactive & set(ids(p))


# ---------- API ----------
client = TestClient(app)


def body(name):
    return dict(PROFILES[name], consent=True)


def test_api_match_ok():
    r = client.post("/match", json=body("Pune woman MSME founder"))
    assert r.status_code == 200
    j = r.json()
    assert j["total_matches"] > 0 and j["matches"][0]["why_you_match"]
    assert "name" not in r.text.lower().split('"name":')[0]  # sanity


def test_api_rejects_name_and_identifiers():
    for extra in ({"name": "Asha"}, {"aadhaar": "123412341234"}, {"pan": "ABCDE1234F"}):
        r = client.post("/match", json={**body("Pune woman MSME founder"), **extra})
        assert r.status_code == 422


def test_api_requires_consent():
    b = body("Pune woman MSME founder")
    b["consent"] = False
    assert client.post("/match", json=b).status_code == 422
    b.pop("consent")
    assert client.post("/match", json=b).status_code == 422


def test_api_validates_state_and_age():
    assert client.post("/match", json={**body("Pune woman MSME founder"), "state": "Atlantis"}).status_code == 422
    assert client.post("/match", json={**body("Pune woman MSME founder"), "age": 5}).status_code == 422


def test_health_has_no_secrets():
    j = client.get("/health").json()
    assert set(j) == {"status", "version", "schemes"}


def test_cors_only_patrai():
    ok = client.options("/match", headers={"Origin": "https://patrai.in", "Access-Control-Request-Method": "POST"})
    assert ok.headers.get("access-control-allow-origin") == "https://patrai.in"
    bad = client.options("/match", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
    assert "access-control-allow-origin" not in bad.headers


def test_rate_limit():
    import app.main as m
    old = m.RATE_LIMIT_PER_MINUTE
    m.RATE_LIMIT_PER_MINUTE = 3
    m._hits.clear()
    try:
        codes = [client.post("/match", json=body("Rural farmer (UP)"), headers={"X-Forwarded-For": "9.9.9.9"}).status_code
                 for _ in range(5)]
        assert codes[:3] == [200, 200, 200] and codes[3] == 429
    finally:
        m.RATE_LIMIT_PER_MINUTE = old
        m._hits.clear()


def test_no_secrets_in_code():
    import re
    for f in list((ROOT / "app").glob("*.py")) + list((ROOT / "web").glob("*.html")):
        text = f.read_text(encoding="utf-8")
        assert not re.search(r"eyJ[A-Za-z0-9_-]{20,}", text), f   # JWT-style keys
        assert "supabase.co" not in text, f
        assert not re.search(r"sk-[A-Za-z0-9]{20,}", text), f


if __name__ == "__main__":
    for name, p in PROFILES.items():
        found, excluded = match(SCHEMES, prof(**p))
        el = sum(d.status == "eligible" for d in found)
        print(f"\n=== {name}: {len(found)} matches ({el} eligible, {len(found) - el} likely), {excluded} excluded")
        for d in found[:10]:
            conf = f"  | confirm: {d.to_confirm[0]}" if d.to_confirm else ""
            print(f"  {d.score:5.0f}  {d.status:8s} {d.scheme['name'][:60]}{conf[:70]}")
