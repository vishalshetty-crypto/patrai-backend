"""
Build PatrAI's clean scheme dataset.

Reads:
  data/sources/PatrAI_Schemes_Import.csv      (94 schemes)
  data/sources/new_schemes_part1..4.py        (63 schemes, read as data, never executed)

Writes:
  data/schemes_master.json        the one dataset the API uses
  data/normalisation_report.md    what was merged, dropped, corrected or flagged

Run:  python data/build_dataset.py

Every scheme keeps its original text fields. On top of that each scheme gets a
"rules" block that the eligibility engine reads. Where the source data was
vague, conflicting, or looked out of date, the field is listed under
"unverified" so you know to check it on the official portal before relying on it.
Nothing here is a new scheme fact: rules come from the source fields, and where
a rule needed judgement it is written down in "review_notes".
"""
from __future__ import annotations

import ast
import csv
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "sources"
# Official-source checks (Dec 2026). Overrides status, record fields and rules
# for the schemes listed, and adds source_urls and a verified date.
VERIFICATION = HERE / "verification_dec2026.json"

# --------------------------------------------------------------------------
# Occupation codes used by the intake form (question 7)
# --------------------------------------------------------------------------
OCCUPATIONS = [
    "biz_planning",   # planning to start a business
    "biz_new",        # running a business, under 2 years
    "biz_existing",   # running a business, 2 years or more
    "farmer",         # farmer, fisher, livestock or dairy
    "street_vendor",
    "artisan",        # artisan, craftsperson, weaver
    "student",
    "salaried",
    "job_seeker",
    "homemaker",
    "retired",
]
BIZ = ["biz_planning", "biz_new", "biz_existing", "street_vendor", "artisan"]
BIZ_RUN = ["biz_new", "biz_existing", "street_vendor", "artisan"]
BIZ_NEW = ["biz_planning", "biz_new"]
BIZ_EST = ["biz_existing"]
FARM = ["farmer"]
STU = ["student"]
SKILL = ["job_seeker", "student", "homemaker", "salaried"]
ANY = None

# Conditions the engine can check from the optional ticks on question 8.
FLAG_CONDITIONS = {"udyam", "bpl", "minority", "disability", "dpiit_startup", "owns_farmland"}

# --------------------------------------------------------------------------
# Curated rules, one line per scheme. Keys:
#   occ     occupations allowed (None = anyone)
#   req     conditions: flag codes above, or plain text the user must confirm
#   st      status: active | duplicate | not_matchable | needs_review | closed | unconfirmed
#   why     reason for a non-active status
#   dup     scheme_id this one duplicates
#   castes  override caste list    gender  override gender list
#   any_of  alternative rule, e.g. women OR SC/ST
#   loc     override location ("" = no restriction)
#   age     (min, max) override, max None = no limit
#   inc     override max family income (rupees), None = no income test
#   unv     fields to mark unverified    note   reviewer note
#   skip_if user flag that makes the scheme pointless (already done)
#   goal    benefit kinds for ranking: loan, subsidy, insurance, pension,
#           training, scholarship, health, housing, support
#
# Schemes listed in verification_dec2026.json were checked against official
# sources in Dec 2026; that file overrides the status, notes and rules here.
# --------------------------------------------------------------------------
C = {
    # ---------- CSV (94) ----------
    "pmegp": dict(occ=BIZ_NEW, req=["Project not already funded by another government subsidy"], goal=["loan", "subsidy"]),
    "mudra-shishu": dict(occ=BIZ, req=["Non-farm income-generating activity"], goal=["loan"]),
    "mudra-kishor": dict(occ=BIZ, req=["Non-farm income-generating activity"], goal=["loan"]),
    "mudra-tarun": dict(occ=BIZ_RUN, req=["Non-farm income-generating activity", "Earlier MUDRA loan repaid (for Tarun Plus)"], goal=["loan"]),
    "cgtmse": dict(occ=BIZ, req=["Micro or small enterprise taking a bank loan"], goal=["loan"]),
    "clcss": dict(occ=BIZ_RUN, req=["udyam", "Technology upgrade by a micro or small unit"], goal=["subsidy"], unv=["status"],
                  note="Could not confirm CLCSS is still open to new claims; verify on dcmsme.gov.in."),
    "zed": dict(occ=BIZ_RUN, req=["udyam", "Manufacturing MSME"], goal=["subsidy"]),
    "sfurti": dict(occ=["artisan"] + BIZ_RUN, req=["Applies as an artisan cluster through an implementing agency (group scheme)"], goal=["subsidy", "training"]),
    "standup": dict(occ=BIZ_NEW, any_of=[{"gender": ["female"]}, {"castes": ["sc", "st"]}], gender=None, castes=None,
                    req=["First-time (greenfield) enterprise"], goal=["loan"]),
    "startup-india": dict(occ=BIZ, req=["Company, LLP or partnership firm under 10 years old"], goal=["support", "subsidy"]),
    "aspire": dict(occ=BIZ + FARM, goal=["support", "training"], unv=["max_age"]),
    "msme-samadhan": dict(occ=BIZ_RUN, req=["udyam", "A buyer has not paid you within 45 days"], goal=["support"]),
    "gem-seller": dict(occ=BIZ_RUN, goal=["support"]),
    "treds": dict(occ=BIZ_RUN, req=["udyam", "You supply on credit to larger companies or government buyers"], goal=["loan"]),
    "udyam-reg": dict(occ=BIZ, skip_if="udyam", goal=["support"]),
    "nsic-credit": dict(occ=BIZ_RUN, req=["udyam"], goal=["loan"]),
    "msme-champ": dict(occ=BIZ_RUN, req=["udyam"], goal=["support"]),
    "eclgs": dict(st="needs_review", why="ECLGS appears to have closed to new guarantees in March 2023; verify before showing."),
    "rcmc": dict(occ=BIZ_RUN, req=["Exporter with an Import Export Code (IEC)"], goal=["support"]),
    "epcg": dict(occ=BIZ_RUN, req=["Exporter importing capital goods for manufacturing"], goal=["subsidy"]),
    "pmjdy": dict(occ=ANY, req=["Do not already have a basic savings bank account"], goal=["support"]),
    "pmjjby": dict(occ=ANY, req=["Have a savings bank account"], goal=["insurance"]),
    "pmsby": dict(occ=ANY, req=["Have a savings bank account"], goal=["insurance"]),
    "apy": dict(occ=ANY, inc=None, req=["Not an income-tax payer"], goal=["pension"], unv=["max_annual_income"],
                note="Source says taxpayers are now eligible; my understanding is the opposite (taxpayers barred since Oct 2022). Verify."),
    "pmvvy": dict(st="needs_review", why="PMVVY appears to have closed to new subscribers in March 2023; verify before showing."),
    "scss": dict(occ=ANY, goal=["pension"]),
    "ssy": dict(occ=ANY, gender=None, age=(18, None), req=["Parent or guardian of a girl child under 10"], goal=["support"],
                note="Source age/gender filters describe the child, not the applicant; moved to a condition."),
    "pm-kisan-cc": dict(occ=FARM, loc="", goal=["loan"], note="Rural-only filter removed: farmers living in towns can apply."),
    "pm-kisan": dict(occ=FARM, loc="", inc=None, req=["owns_farmland", "Not an income-tax payer and not a government employee"], goal=["support"]),
    "pmfby": dict(occ=FARM, loc="", goal=["insurance"]),
    "pm-kusum": dict(occ=FARM, req=["owns_farmland", "Your state DISCOM runs PM-KUSUM"], goal=["subsidy"]),
    "pkvy": dict(occ=FARM, req=["Farming in an organic farmer cluster"], goal=["subsidy"]),
    "mgnregs": dict(occ=ANY, inc=None, req=["Willing to do unskilled manual work"], goal=["support"],
                    note="Source lists BPL; MGNREGS is open to any rural household adult. BPL test removed."),
    "nabard-agri": dict(occ=FARM + BIZ, goal=["loan"]),
    "pmgsy": dict(st="not_matchable", why="Road infrastructure; no individual application."),
    "midh": dict(occ=FARM, req=["Horticulture (fruit, vegetable, flower) farming"], goal=["subsidy"]),
    "pm-yasasvi": dict(occ=STU, castes=["obc"], goal=["scholarship"], note="Also open to EBC and DNT students; the form groups them under OBC."),
    "nsp-sc": dict(occ=STU, castes=["sc"], req=["Studying in Class 11 or above"], goal=["scholarship"]),
    "nsp-st": dict(occ=STU, castes=["st"], req=["Studying in Class 11 or above"], goal=["scholarship"], unv=["max_annual_income"]),
    "nsp-minority": dict(occ=STU, castes=None, req=["minority", "Studying in Class 11 or above"], goal=["scholarship"]),
    "aicte-pragati": dict(occ=STU, req=["Admitted to an AICTE-approved degree or diploma course"], goal=["scholarship"]),
    "vidya-lakshmi": dict(occ=STU, req=["Admission to a higher education institution"], goal=["loan", "scholarship"]),
    "eklavya": dict(occ=STU, req=["Lives in an area with an Eklavya Model Residential School"], goal=["scholarship"]),
    "pm-jay": dict(occ=ANY, inc=None, req=["Family is listed in the Ayushman Bharat (SECC) database"], goal=["health"]),
    "pm-jay-senior": dict(occ=ANY, inc=None, goal=["health"]),
    "jsy": dict(occ=ANY, inc=None, castes=None, req=["Pregnant", "BPL, SC or ST family in most states"], goal=["health"]),
    "pmmvy": dict(occ=ANY, req=["Pregnant or breastfeeding (first child; check current rules for second child)"], goal=["health"]),
    "np-ncd": dict(occ=ANY, goal=["health"], note="Free screening programme, not an application."),
    "rbsk": dict(occ=ANY, goal=["health"], note="School and anganwadi health screening for children."),
    "pmay-g": dict(occ=ANY, inc=None, req=["No pucca house; listed in the Awaas+ / SECC survey"], goal=["housing"]),
    "pmay-u": dict(occ=ANY, inc=1800000, req=["No pucca house anywhere in India in the family's name"], goal=["housing"], unv=["max_annual_income"],
                   note="Income limits look like PMAY-U 1.0 (up to 18L). PMAY-U 2.0 may use lower limits; verify."),
    "ddu-gky": dict(occ=SKILL, inc=None, req=["Poor rural family (BPL or MGNREGS worker household)"], goal=["training"]),
    "pmkvy": dict(occ=SKILL, goal=["training"]),
    "naps": dict(occ=["student", "job_seeker"], goal=["training"]),
    "ddugky": dict(st="duplicate", dup="ddu-gky", why="Same scheme as ddu-gky."),
    "nulm-sep": dict(occ=BIZ + ["job_seeker"], inc=None, req=["Urban poor household"], goal=["loan", "training"], unv=["status"]),
    "pm-svnidhi": dict(occ=["street_vendor"], inc=None, goal=["loan"]),
    "nfbs": dict(occ=ANY, inc=None, req=["bpl", "The family's main earner (aged 18-59) has died"], goal=["support"]),
    "ignoaps": dict(occ=ANY, inc=None, req=["bpl"], goal=["pension"]),
    "ignwps": dict(occ=ANY, inc=None, req=["bpl", "Widow"], goal=["pension"]),
    "bbbp": dict(st="not_matchable", why="Awareness campaign; no individual benefit to apply for (verify)."),
    "sc-st-hub": dict(occ=BIZ, castes=["sc", "st"], goal=["support", "training"]),
    "wep": dict(occ=BIZ, goal=["support"]),
    "nhm-swasthya": dict(occ=ANY, inc=None, req=["Working as an ASHA worker"], goal=["support"]),
    "digidhan": dict(st="needs_review", why="DigiDhan incentives ran in 2016-17; verify that anything is still open."),
    "tide-20": dict(occ=BIZ, inc=None, req=["Tech startup incubated at a TIDE 2.0 incubator"], goal=["subsidy"]),
    "nsg": dict(st="not_matchable", why="Research supercomputing programme; not a citizen or MSME benefit."),
    "bhim-upi": dict(occ=BIZ_RUN, goal=["support"]),
    "gem-startup": dict(occ=BIZ, inc=None, req=["dpiit_startup"], goal=["support"]),
    "fas-tag": dict(occ=ANY, req=["Own a vehicle"], goal=["support"], note="A service, not a benefit; low priority."),
    "pm-gati": dict(st="not_matchable", why="Infrastructure planning platform; no individual application."),
    "pmuy": dict(occ=ANY, inc=None, req=["Poor household without an LPG connection"], goal=["support"]),
    "swachh": dict(occ=ANY, inc=None, req=["Household without a toilet"], goal=["support"]),
    "har-ghar-jal": dict(st="not_matchable", why="Village water supply works; no individual application."),
    "pm-surya-ghar": dict(occ=ANY, inc=None, req=["Own a house with a roof and a home electricity connection"], goal=["subsidy"]),
    "nalsa": dict(occ=ANY, inc=None, req=["Belong to a group eligible for free legal aid (e.g. woman, child, SC/ST, disabled, low income)"], goal=["support"]),
    "nhrc": dict(st="not_matchable", why="Complaint service, not a benefit scheme."),
    "startup-tax": dict(occ=BIZ_RUN, inc=None, req=["dpiit_startup", "Certificate from the Inter-Ministerial Board"], goal=["subsidy"]),
    "80c-tax": dict(occ=["salaried", "biz_new", "biz_existing", "retired"], inc=None, req=["Pay income tax under the old tax regime"], goal=["subsidy"]),
    "gst-comp": dict(occ=BIZ_RUN, inc=None, req=["GST registered", "Turnover under the composition limit for your state and sector"], goal=["subsidy"]),
    "msme-tax": dict(st="needs_review", why="Section 115BAB needed manufacturing to start by 31 Mar 2024; verify if any new-unit relief remains."),
    "tops": dict(occ=ANY, inc=None, req=["Elite athlete identified by SAI"], goal=["support"]),
    "khelo-india": dict(occ=STU, req=["Athlete selected through Khelo India trials"], goal=["scholarship"]),
    "prashad": dict(st="not_matchable", why="Pilgrimage site development; no individual application."),
    "swadesh-darshan": dict(st="not_matchable", why="Tourism infrastructure for state governments; no individual application."),
    "nia": dict(occ=BIZ, req=["Innovative product or technology"], goal=["support"]),
    "sidbi-msme": dict(occ=BIZ_EST, inc=None, goal=["loan"]),
    "pm-fme": dict(occ=BIZ, inc=None, req=["Micro food processing unit (or planning one)"], goal=["subsidy", "loan"]),
    "nsh": dict(occ=["artisan"], inc=None, req=["Registered handloom weaver or allied worker"], goal=["insurance", "support"]),
    "pmegp-sc": dict(st="duplicate", dup="pmegp", why="Special-category rates are part of PMEGP itself."),
    "geo-ind": dict(occ=BIZ + FARM, req=["Producer of a GI-tagged product"], goal=["support"]),
    "nssh": dict(occ=BIZ + ["job_seeker"], castes=["sc"], inc=300000, goal=["loan"], unv=["max_annual_income", "scheme_id"],
                 note="Slug says nssh but the scheme is NSFDC. Income limit conflicts: CSV says 98K rural / 1.2L urban, part 3 says 3L. Used 3L and flagged."),
    "nstfdc": dict(occ=BIZ + ["job_seeker"], castes=None, inc=300000, req=["Safai karamchari or dependant"], goal=["loan"], unv=["scheme_id"],
                   note="Slug says nstfdc but the scheme is NSKFDC (safai karamcharis)."),
    "trifed-sfurti": dict(occ=["artisan"] + BIZ, castes=["st"], inc=None, goal=["support"]),

    # ---------- Parts 1-4 (63) ----------
    "pm-daksh": dict(occ=SKILL, castes=["sc", "obc"], goal=["training"], note="Also open to DNT and safai karamcharis."),
    "nulm-skill": dict(occ=["job_seeker", "street_vendor", "homemaker", "salaried"], goal=["training"], unv=["max_annual_income"]),
    "jan-samarth": dict(occ=BIZ + FARM + STU, goal=["loan"], note="A portal for several loan schemes."),
    "sidbi-transform": dict(occ=BIZ_RUN, goal=["loan"]),
    "birac-sbiri": dict(occ=BIZ, age=(18, None), req=["Biotech startup or company"], goal=["subsidy"]),
    "dst-nidhi": dict(occ=BIZ + STU, age=(18, None), req=["Tech innovator or startup"], goal=["subsidy", "support"]),
    "stpi-it-export": dict(occ=BIZ_RUN, loc="", req=["IT/software exporter registered with STPI"], goal=["support"], unv=["top_3_benefits"],
                           note="Tax exemption text looks outdated (Section 10A ended in 2011; 10AA is for SEZ units). Verify before showing benefits."),
    "esic-msme": dict(occ=["salaried"], inc=None, age=(18, None), req=["Monthly wage up to Rs 21,000 at an ESI-registered employer"], goal=["insurance", "health"],
                      note="Source put the wage ceiling in the family income field; moved to a condition."),
    "abha-health-id": dict(occ=ANY, goal=["health"]),
    "svamitva-scheme": dict(occ=ANY, req=["Own a house in a village (abadi) area that has been surveyed"], goal=["housing"]),
    "divyangjan-adip": dict(occ=ANY, req=["disability"], goal=["support"]),
    "dgft-rodtep": dict(occ=BIZ_RUN, age=(18, None), req=["Exporter of goods"], goal=["subsidy"]),
    "vivad-se-vishwas": dict(st="needs_review", why="Vivad se Vishwas 2024 had a fixed filing window; verify it is still open."),
    "msme-delayed-payment2": dict(st="duplicate", dup="msme-samadhan", why="Same MSME Samadhaan portal."),
    "mudra-tarun@part": dict(st="duplicate", dup="mudra-tarun", why="Already in the CSV."),
    "aspire-scheme": dict(st="duplicate", dup="aspire", why="Same as aspire."),
    "pm-vishwakarma": dict(occ=["artisan", "biz_planning", "biz_new", "biz_existing"], req=["Work in one of the 18 listed traditional trades"], goal=["loan", "training"]),
    "design-clinic": dict(occ=BIZ_RUN, age=(18, None), req=["udyam", "Manufacturing MSME, at least 1 year old"], goal=["subsidy"]),
    "msme-ipr": dict(occ=BIZ_RUN, req=["udyam", "Have filed a patent or trademark application"], goal=["subsidy"]),
    "tuf-textile": dict(st="needs_review", why="ATUFS appears to have ended in March 2022; verify what replaced it."),
    "msme-samridhi": dict(st="needs_review", why="Could not confirm a SIDBI scheme by this name; verify before showing."),
    "mahila-udyam-nidhi": dict(occ=BIZ, goal=["loan"]),
    "stree-shakti": dict(occ=BIZ, req=["Majority woman-owned business"], goal=["loan"]),
    "tread-scheme": dict(occ=BIZ_NEW, goal=["loan", "training"], unv=["max_annual_income"]),
    "udyogini": dict(occ=BIZ_NEW, goal=["loan"], unv=["max_annual_income"]),
    "ambedkar-hastshilp": dict(occ=["artisan"], goal=["support", "training"], unv=["caste_filter"]),
    "nsfdc-loan": dict(st="duplicate", dup="nssh", why="Same body (NSFDC) as nssh in the CSV."),
    "tribal-entrepreneur": dict(occ=BIZ + ["job_seeker"], goal=["loan"], unv=["max_annual_income"]),
    "obc-finance": dict(occ=BIZ + ["job_seeker"], goal=["loan"]),
    "fpo-support": dict(occ=FARM, req=["Join or form a Farmer Producer Organisation (group scheme)"], goal=["support"]),
    "pm-matsya": dict(occ=FARM + BIZ, req=["Fisher, fish farmer or fisheries business"], goal=["subsidy"]),
    "pmksy-drip": dict(occ=FARM, req=["owns_farmland"], goal=["subsidy"]),
    "animal-husbandry-infra": dict(occ=BIZ + FARM, loc="", req=["Dairy, meat processing or animal feed project"], goal=["loan"]),
    "soil-health-card": dict(occ=FARM, goal=["support"]),
    "e-nam": dict(occ=FARM, goal=["support"]),
    "pmfby-rabi": dict(st="duplicate", dup="pmfby", why="Rabi season cover is part of PMFBY."),
    "fishermen-insurance": dict(occ=FARM, req=["Fisher or fish farmer"], goal=["insurance"]),
    "nabard-fpo-credit": dict(occ=FARM, req=["Member of a registered Farmer Producer Organisation (group scheme)"], goal=["loan"]),
    "mah-cmegp": dict(occ=BIZ_NEW, goal=["loan", "subsidy"]),
    "mah-mavim": dict(occ=BIZ, req=["Member of a women's self-help group"], goal=["loan", "training"]),
    "mah-startup": dict(occ=BIZ, loc="", req=["Startup registered in Maharashtra"], goal=["subsidy"]),
    "mah-msme-cluster": dict(occ=BIZ_RUN, age=(18, None), req=["Applies as an MSME cluster or association (group scheme)"], goal=["subsidy"]),
    "kar-elevate": dict(occ=BIZ, req=["Startup registered in Karnataka"], goal=["subsidy"]),
    "kar-sc-st-corp": dict(occ=BIZ + ["job_seeker"], goal=["loan", "subsidy"]),
    "kar-msme-subsidy": dict(occ=BIZ_NEW, age=(18, None), req=["New manufacturing unit"], goal=["subsidy"]),
    "kar-women-startup": dict(occ=BIZ_NEW, req=["At least 51% woman ownership"], goal=["subsidy"]),
    "guj-msme-assistance": dict(occ=BIZ_NEW, age=(18, None), req=["New manufacturing unit"], goal=["subsidy"]),
    "guj-startup": dict(occ=BIZ + STU, goal=["subsidy", "support"]),
    "guj-women-entrepreneur": dict(occ=BIZ, goal=["loan"]),
    "guj-gidc": dict(occ=BIZ, age=(18, None), goal=["support"]),
    "tn-msme-policy": dict(occ=BIZ_NEW, age=(18, None), req=["New manufacturing unit"], goal=["subsidy"]),
    "tn-women-shg": dict(occ=BIZ + ["homemaker"], req=["Member of a women's self-help group"], goal=["loan"]),
    "tn-startup": dict(occ=BIZ, goal=["subsidy"]),
    "tn-sc-corp": dict(occ=BIZ + ["job_seeker"], goal=["loan", "subsidy"], unv=["max_annual_income"]),
    "up-odop": dict(occ=BIZ, req=["Make your district's ODOP product"], goal=["loan", "subsidy"]),
    "up-vishwakarma-shram": dict(occ=["artisan", "biz_planning"], goal=["training", "loan"]),
    "up-agri-msme": dict(occ=BIZ_NEW + FARM, age=(18, None), req=["Food processing or agri-business project"], goal=["subsidy"]),
    "raj-msme-policy": dict(occ=BIZ_NEW, age=(18, None), req=["New manufacturing unit"], goal=["subsidy"]),
    "raj-women-entrepreneur": dict(occ=BIZ_NEW, goal=["loan", "subsidy"]),
    "raj-rural-agri": dict(occ=BIZ_NEW + FARM, goal=["subsidy"]),
    "mp-msme-policy": dict(occ=BIZ_NEW, age=(18, None), req=["New manufacturing unit"], goal=["subsidy"]),
    "mp-swarozgar": dict(occ=BIZ_NEW + ["job_seeker"], goal=["loan", "subsidy"], unv=["status"],
                         note="Could not confirm this scheme is still running; MP may have replaced it. Verify."),
    "mp-tribal-enterprise": dict(occ=BIZ_NEW + ["job_seeker"], goal=["loan", "subsidy"]),
}

ALL_STATES = "ALL"
STATE_NAMES = [
    "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar", "Chhattisgarh", "Goa", "Gujarat", "Haryana",
    "Himachal Pradesh", "Jharkhand", "Karnataka", "Kerala", "Madhya Pradesh", "Maharashtra", "Manipur",
    "Meghalaya", "Mizoram", "Nagaland", "Odisha", "Punjab", "Rajasthan", "Sikkim", "Tamil Nadu", "Telangana",
    "Tripura", "Uttar Pradesh", "Uttarakhand", "West Bengal", "Andaman and Nicobar Islands", "Chandigarh",
    "Dadra and Nagar Haveli and Daman and Diu", "Delhi", "Jammu and Kashmir", "Ladakh", "Lakshadweep", "Puducherry",
]


def _int(v, default=0):
    try:
        return int(float(str(v).strip() or default))
    except ValueError:
        return default


def parse_income(text: str):
    """Return a rupee limit when the text is a clear family-income ceiling, else None."""
    t = (text or "").replace(",", "").replace("₹", "").replace("Rs.", "").strip()
    if not t or re.search(r"no (income )?limit|n/a", t, re.I):
        return None
    if re.search(r"turnover|outstanding|revenue|crore|\bcr\b", t, re.I):
        return None  # business size, not family income
    m = re.fullmatch(r"(\d+(?:\.\d+)?)", t)
    if m:
        return int(float(m.group(1)))
    m = re.match(r"(\d+(?:\.\d+)?)\s*lakh", t, re.I)
    if m and "family" in t.lower():
        return int(float(m.group(1)) * 100000)
    return None


def parse_gender(text: str):
    t = (text or "").lower()
    if t in ("women only", "female"):
        return ["female"]
    if t == "men only":
        return ["male"]
    return None


def parse_castes(text: str):
    t = (text or "").strip().lower()
    if not t or t.startswith("all"):
        return None
    if any(w in t for w in ("priority", "focus", "eligible")):
        return None  # these groups get preference, others are not barred
    tokens = re.split(r"[/,\s]+", t.replace("only", "").replace("entrepreneurs", ""))
    out = []
    for tok in tokens:
        if tok in ("sc", "st", "obc", "ews"):
            out.append(tok)
        elif tok == "tribal":
            out.append("st")
        elif tok == "ebc":
            out.append("obc")
    return sorted(set(out)) or None


def parse_states(level: str, text: str):
    t = (text or "").strip()
    if level.lower() == "state":
        hits = [s for s in STATE_NAMES if s.lower() in t.lower()]
        return hits or [t]
    return [ALL_STATES]


def split_list(text: str):
    parts = re.split(r"\n|\s\|\s|(?<=\S)\s+(?=\d\.\s)", text or "")
    return [re.sub(r"^\d\.\s*", "", p).strip() for p in parts if p and p.strip()]


def from_csv():
    rows = []
    with open(SRC / "PatrAI_Schemes_Import.csv", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            rows.append(dict(
                scheme_id=r["scheme_id"], name=r["name"], description=r["description"],
                benefits=split_list(r["top_3_benefits"]), ministry=r["ministry"], category=r["category"],
                sub_category=r["sub_category"], level=r["level"], target_beneficiary=r["target_beneficiary"],
                benefit_type=r["benefit_type"], max_benefit=r["max_benefit"], eligibility_text=r["eligibility_highlights"],
                documents=[d.strip() for d in r["key_documents"].split(",") if d.strip()], app_mode=r["app_mode"],
                official_portal=r["official_portal"], myscheme_slug=r["myscheme_url"], priority=r["patrai_priority"].upper(),
                min_age=r["min_age"], max_age=r["max_age"], max_annual_income=r["max_annual_income"],
                gender_filter=r["gender_filter"], caste_filter=r["caste_filter"], location_filter=r["location_filter"],
                business_stage=r["business_stage"], application_window=r["app_window"], processing_time=r["processing_time"],
                rejection_reasons=split_list(r["rejection_reasons"]), complementary_schemes=r["complementary_schemes"],
                bank_nbfc_role=r["bank_nbfc_role"], states_active=r["states_active"], last_verified=r["last_verified"],
                helpline=r["helpline"], source="PatrAI_Schemes_Import.csv",
            ))
    return rows


def from_parts():
    rows = []
    for i in range(1, 5):
        path = SRC / f"new_schemes_part{i}.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        cols = None
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) == "COLS":
                cols = ast.literal_eval(node.value)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "s":
                v = [ast.literal_eval(a) for a in node.args]
                d = dict(zip(range(len(v)), v))
                rows.append(dict(
                    scheme_id=d[0], name=d[1], description=d[2], benefits=split_list(d[3]), ministry=d[4],
                    category=d[5], sub_category=d[6], level=d[7], target_beneficiary=d[8], benefit_type=d[9],
                    max_benefit=d[10], eligibility_text=d[11], documents=[x.strip() for x in d[12].split(",") if x.strip()],
                    app_mode=d[13], official_portal=d[14], myscheme_slug=d[15], priority=str(d[16]).upper(),
                    min_age=d[17], max_age=d[18], max_annual_income=str(d[19]), gender_filter=d[20], caste_filter=d[21],
                    location_filter=d[22], business_stage=d[23], application_window=d[24], processing_time=d[25],
                    rejection_reasons=split_list(d[26]), complementary_schemes=d[27], bank_nbfc_role=d[28],
                    states_active=d[29], last_verified=d[30], helpline=str(d[31]), source=f"new_schemes_part{i}.py",
                ))
        assert cols and len(cols) == 32, path
    return rows


def load_verification():
    if not VERIFICATION.exists():
        return None, {}
    v = json.loads(VERIFICATION.read_text(encoding="utf-8"))
    return v["checked"], v["schemes"]


def build():
    csv_rows, part_rows = from_csv(), from_parts()
    checked, ver = load_verification()
    seen, out, report = set(), [], []
    for row in csv_rows + part_rows:
        sid = row["scheme_id"]
        key = sid
        if sid in seen:
            key = f"{sid}@part"
        cur = C.get(key)
        if cur is None:
            raise SystemExit(f"No curated rules for {key}; add a line to C before building.")
        seen.add(sid)

        v = ver.get(key)
        if v:
            cur = dict(cur)
            for k, val in (v.get("rules") or {}).items():
                cur[k] = tuple(val) if k == "age" else val
            if v["status"] != "active":
                cur["st"], cur["why"] = v["status"], v["why"]
            row = dict(row, **(v.get("set") or {}))

        status = cur.get("st", "active")
        rules = None
        if status == "active":
            gender = cur["gender"] if "gender" in cur else parse_gender(row["gender_filter"])
            castes = cur["castes"] if "castes" in cur else parse_castes(row["caste_filter"])
            loc = cur.get("loc", (row["location_filter"] or "Both").strip())
            loc = None if loc in ("", "Both", "N/A") else loc.lower()
            if "age" in cur:
                min_age, max_age = cur["age"]
            else:
                min_age, max_age = _int(row["min_age"]), _int(row["max_age"]) or None
            inc = cur["inc"] if "inc" in cur else parse_income(row["max_annual_income"])
            reqs = list(cur.get("req", []))
            raw_inc = (row["max_annual_income"] or "").lower()
            if "inc" not in cur and "bpl" in raw_inc and "bpl" not in reqs:
                reqs.append("bpl")
            rules = dict(
                states=parse_states(row["level"], row["states_active"]),
                min_age=min_age or None, max_age=max_age,
                genders=gender, castes=castes, any_of=cur.get("any_of"), location=loc,
                max_family_income=inc, occupations=cur.get("occ"),
                conditions=reqs, skip_if_flag=cur.get("skip_if"),
            )
        rec = {k: row[k] for k in ("scheme_id", "name", "description", "benefits", "ministry", "category", "sub_category",
                                   "level", "target_beneficiary", "benefit_type", "max_benefit", "eligibility_text",
                                   "documents", "app_mode", "official_portal", "myscheme_slug", "priority",
                                   "application_window", "processing_time", "rejection_reasons", "complementary_schemes",
                                   "bank_nbfc_role", "states_active", "last_verified", "helpline", "source")}
        if key.endswith("@part"):
            rec["scheme_id"] = sid + "-part-dup"
        rec["status"] = status
        rec["status_reason"] = cur.get("why")
        rec["duplicate_of"] = cur.get("dup")
        rec["goals"] = cur.get("goal", [])
        rec["rules"] = rules
        rec["source_filters"] = {k: row[k] for k in ("min_age", "max_age", "max_annual_income", "gender_filter",
                                                     "caste_filter", "location_filter", "business_stage")}
        rec["unverified"] = sorted(set(cur.get("unv", [])) | {"all_fields_last_checked_" + (row["last_verified"] or "unknown").replace(" ", "_")})
        rec["review_notes"] = cur.get("note")
        rec["source_urls"] = []
        rec["verified"] = None
        if v:
            rec["last_verified"] = checked
            rec["verified"] = checked
            rec["source_urls"] = v.get("sources", [])
            rec["unverified"] = sorted(v.get("unverified", []))
            rec["review_notes"] = v.get("note") if v["status"] == "active" else None
        out.append(rec)
        if status != "active" or cur.get("note") or cur.get("unv"):
            report.append(rec)

    # sanity: every duplicate points at a real active scheme
    ids = {r["scheme_id"]: r for r in out}
    for r in out:
        if r["duplicate_of"]:
            assert ids[r["duplicate_of"]]["status"] == "active", r["scheme_id"]
    unused = set(C) - {k for k in C if k.split("@")[0] in {r["scheme_id"].replace("-part-dup", "") for r in out}}
    assert not unused, unused
    missing = set(ver) - set(C)
    assert not missing, f"verification file names unknown schemes: {missing}"
    return csv_rows, part_rows, out, report


def write(csv_rows, part_rows, out, report):
    active = [r for r in out if r["status"] == "active"]
    meta = dict(
        dataset="PatrAI schemes master", version="2026-12-22",
        sources=["PatrAI_Schemes_Import.csv"] + [f"new_schemes_part{i}.py" for i in range(1, 5)],
        counts=dict(csv=len(csv_rows), parts=len(part_rows), total_records=len(out), active=len(active),
                    duplicate=sum(r["status"] == "duplicate" for r in out),
                    not_matchable=sum(r["status"] == "not_matchable" for r in out),
                    needs_review=sum(r["status"] == "needs_review" for r in out),
                    closed=sum(r["status"] == "closed" for r in out),
                    unconfirmed=sum(r["status"] == "unconfirmed" for r in out),
                    verified_dec_2026=sum(bool(r["verified"]) for r in out)),
        note="Schemes with a 'verified' date were checked against official sources in Dec 2026 (see source_urls; "
             "anything still uncertain is under 'unverified'). All other schemes come from the source files, last checked "
             "May 2026 by the original author. Treat every result as 'check before applying'.",
    )
    (HERE / "schemes_master.json").write_text(json.dumps(dict(meta=meta, schemes=out), ensure_ascii=False, indent=1), encoding="utf-8")

    lines = ["# Scheme dataset: what changed\n", f"Built {meta['version']}. Counts: " +
             ", ".join(f"{k} {v}" for k, v in meta["counts"].items()) + ".\n",
             "Sources: 94 schemes from the CSV and 63 from parts 1 to 4 (the brief said 61; the files hold 63).\n",
             "The older patrai_schemes_phase1.json / Scheme_Database_v2 (154 records) was not merged: its extra 60 records "
             "repeat CSV schemes under different slugs and carry auto-generated tags (for example PM-KISAN tagged 'employee', "
             "MUDRA Shishu labelled 'PM SVANidhi base tier'). This dataset replaces it.\n"]
    for title, st in (("Duplicates (kept out of matching)", "duplicate"), ("Not matchable (no individual application)", "not_matchable"),
                      ("Needs review before showing (possibly closed or unconfirmed)", "needs_review"),
                      ("Switched off after the Dec 2026 check: closed", "closed"),
                      ("Switched off after the Dec 2026 check: could not confirm it exists or runs", "unconfirmed")):
        lines.append(f"\n## {title}\n")
        for r in out:
            if r["status"] == st:
                extra = f" (same as {r['duplicate_of']})" if r["duplicate_of"] else ""
                lines.append(f"- **{r['scheme_id']}** {r['name']}{extra}: {r['status_reason']}")
    lines.append("\n## Active schemes checked against official sources (Dec 2026)\n")
    for r in out:
        if r["status"] == "active" and r["verified"]:
            unv = r["unverified"]
            lines.append(f"- **{r['scheme_id']}** {r['name']}: {r['review_notes'] or 'Confirmed.'}"
                         + (f" Still unverified: {'; '.join(unv)}." if unv else ""))
    lines.append("\n## Active schemes with corrections or fields to verify (not yet checked)\n")
    for r in out:
        if r["status"] == "active" and not r["verified"] and (r["review_notes"] or len(r["unverified"]) > 1):
            unv = [u for u in r["unverified"] if not u.startswith("all_fields")]
            lines.append(f"- **{r['scheme_id']}** {r['name']}: {r['review_notes'] or ''}"
                         + (f" Verify: {', '.join(unv)}." if unv else ""))
    lines.append("\n## Rules applied to every scheme\n")
    lines += [
        "- Business-turnover limits (e.g. turnover under 100 Cr) are not treated as family income; they become a condition the user confirms.",
        "- Where two sources disagree on a limit, the more inclusive value is used and the field is flagged, so nobody is wrongly told they don't qualify.",
        "- Conditions the form cannot check (e.g. 'manufacturing unit', 'pregnant', 'exporter') make a result 'likely' instead of 'eligible'.",
        "- Records not yet checked carry an unverified marker with the source's last-checked date. Checked records carry source_urls and a verified date instead.",
    ]
    (HERE / "normalisation_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(meta["counts"]))


if __name__ == "__main__":
    write(*build())
