# PatrAI matching engine v2

This folder is a working, safer version of PatrAI: a scheme dataset, a matching
service (API), and the website form wired to it.

## What is in here

| Path | What it is |
|---|---|
| `data/schemes_master.json` | One clean dataset: 157 records merged from the CSV (94) and parts 1 to 4 (63). 114 are active after the December 2026 check; duplicates and closed or unconfirmed schemes are kept but switched off. |
| `data/normalisation_report.md` | Every merge, correction and "please verify" flag. Read this before launch. |
| `data/build_dataset.py` | Rebuilds the dataset from `data/sources/`. Edit the rules table here when you add or fix a scheme. |
| `data/verification_dec2026.json` | Results of the Dec 2026 official-source check for 122 schemes: status, corrected fields and rules, source links, and what is still unverified. The build applies it on top of the rules table. |
| `app/eligibility.py` | The rules engine. Rules decide who qualifies; nothing is guessed by AI. |
| `app/main.py` | The API (FastAPI). No keys or URLs in the code. |
| `app/ranking.py` | Optional OpenAI re-ranking. Off by default. |
| `web/index.html` | Your website with the new 8-question form, consent step, and live results from the API. |
| `tests/test_engine.py` | 21 automatic checks, including 4 sample people. |
| `supabase/`, `scripts/` | Optional: keep scheme data in Supabase. |

The old `PatrAI_Matching_Engine.py` should not be deployed again. It contained a Supabase
service-role key. Rotate that key in Supabase (Settings > API > rotate service_role / JWT secret)
even if you never use Supabase again, because anyone who saw the file could use it.

## How matching works now

1. The visitor answers 8 questions: state, village or town, age, gender, social category,
   family income range, what describes them (11 options, including business stage), and
   optional ticks (Udyam, BPL card, farm land, disability, minority, DPIIT startup).
2. They read a short notice and tick "I agree". Without that tick the API refuses the request.
3. The engine checks every active scheme against hard rules: state, age, gender, caste,
   rural/urban, family income, occupation and business stage.
4. Each scheme comes back as **Good fit** (all rules pass) or **Check first** (rules pass but
   the person must confirm something the form cannot know, like "manufacturing unit").
5. Results are ordered by priority, how specifically the scheme targets this person, and
   their main need. If you switch on OpenAI, it can only re-order this list, never add to it.

Privacy: no name, phone, Aadhaar or PAN is asked for or accepted (the API rejects them).
Answers are not stored. Caste is never sent to OpenAI.

## Try it on your computer (optional, 10 minutes)

You need Python 3.11 or newer.

```
cd engine
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
python -m pytest -q                # should say 21 passed
python tests/test_engine.py        # prints results for the 4 sample people
ENABLE_DOCS=true ALLOWED_ORIGINS=http://localhost:8080 uvicorn app.main:app --reload
```

Open http://localhost:8000/docs to try the API by hand.

## Deploy the API on Render (free plan)

1. Put this `engine` folder in a **private** GitHub repository. Check `.env` is not in it.
2. Go to render.com, sign in with GitHub, click **New > Blueprint**, and pick the repository.
   Render reads `render.yaml` and creates a web service called `patrai-api`.
   (Or **New > Web Service** with build command `pip install -r requirements.txt` and start
   command `uvicorn app.main:app --host 0.0.0.0 --port $PORT`.)
3. Wait for "Live". Open `https://<your-service>.onrender.com/health`. You should see
   `{"status":"ok","version":"2.0.0","schemes":114}`.
4. Optional: in Render > Settings > Custom Domains, add `api.patrai.in` and create the CNAME
   record it shows you at your domain registrar.

Free Render services sleep when idle, so the first check after a quiet spell can take
30 to 50 seconds. The paid Starter plan removes that.

## Or deploy on Railway

1. railway.app > **New Project > Deploy from GitHub repo** > pick the repository.
2. Railway detects Python and uses the `Procfile`. Under **Variables**, add the values from
   `.env.example` (at least `ALLOWED_ORIGINS`).
3. Under **Settings > Networking**, click **Generate Domain** (or add `api.patrai.in`).
4. Open `https://<your-domain>/health` to check.

## Connect the website

1. Open `web/index.html` and find this line near the top of the script:
   `var PATRAI_API = 'https://api.patrai.in';`
   Change it to your API address from Render or Railway if you did not set up `api.patrai.in`.
2. Upload `web/index.html` as the home page of patrai.in (Netlify, Vercel, GitHub Pages or
   your host). It no longer needs `patrai_schemes_phase1.json`.
   Upload `web/privacy.html` and `web/terms.html` next to it, so the footer and consent links work.
   Both are drafts: fill in the highlighted fields and remove the draft banner after legal review.
3. If your site is also reachable at another address (for example a Netlify preview), add it to
   `ALLOWED_ORIGINS` in the API settings, separated by commas. Other websites cannot call your API.

## Settings (environment variables)

| Name | Default | Meaning |
|---|---|---|
| `ALLOWED_ORIGINS` | `https://patrai.in,https://www.patrai.in` | Websites allowed to call the API |
| `RATE_LIMIT_PER_MINUTE` | `30` | Checks per minute from one visitor |
| `ENABLE_DOCS` | `false` | Shows the `/docs` page; keep off in production |
| `SCHEMES_SOURCE` | `file` | `file` uses the bundled dataset; `supabase` reads the table |
| `SUPABASE_URL`, `SUPABASE_ANON_KEY` | empty | Only for `SCHEMES_SOURCE=supabase`. Anon key only. |
| `USE_OPENAI` | `false` | `true` turns on AI re-ranking |
| `OPENAI_API_KEY` | empty | Needed only when `USE_OPENAI=true`; also install `requirements-ai.txt` |

## Optional: keep scheme data in Supabase

The file is enough to launch. Use Supabase when you want to edit schemes without redeploying.

1. Rotate your old keys first (see above).
2. Supabase > SQL Editor > paste `supabase/schema.sql` > Run. This makes a `schemes` table that
   the public can read but not change.
3. On your own computer, set `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY` in the terminal and run
   `python scripts/upload_to_supabase.py`. Never put the service-role key on Render, Railway or GitHub.
4. In Render/Railway set `SCHEMES_SOURCE=supabase`, `SUPABASE_URL` and `SUPABASE_ANON_KEY`
   (Supabase > Settings > API > anon public). Redeploy. If Supabase is down, the API falls back to the file.

## Updating schemes

1. Edit `data/sources/` (or add a new source file and load it in `build_dataset.py`).
2. Add or change the scheme's line in the `C` rules table in `data/build_dataset.py`.
3. Run `python data/build_dataset.py`, then `python -m pytest -q`.
4. Redeploy (and re-run the Supabase upload if you use it).

## Before you put this in front of real users

- 122 schemes were checked against official sources in Dec 2026: 28 are switched off (closed,
  could not be confirmed, duplicate or nothing to apply for) and 94 are live with corrections and
  source links. The 20 LOW-priority active schemes still date from May 2026 and have not been re-checked.
  RoDTEP ends 31 Dec 2026 unless extended: re-check it in January.
- The website still has claims elsewhere on the page that I did not change (for example
  "9 out of 10 eligible MSMEs receive ₹0" and "closing 30% more MSME loans on average").
  Keep them only if you have a source.
- Publish a privacy notice and terms page (the footer links point nowhere yet). The consent
  text in the form matches what the code does; keep them in step if you change either.
- The rate limit lives in memory, so it resets on restart and is per server. That is fine for one
  small server; use Redis or a gateway if you scale out.
