"""
Optional: copy data/schemes_master.json into your Supabase "schemes" table.

Run on YOUR computer only (never on the server):
    export SUPABASE_URL="https://<your-project>.supabase.co"
    export SUPABASE_SERVICE_ROLE_KEY="<new service-role key>"     # from Supabase > Settings > API
    python scripts/upload_to_supabase.py

The service-role key can read and change everything in your project. Do not paste it
into code, chat, GitHub, Render or Railway. The API itself only needs the anon key.
"""
import json
import os
import sys
import urllib.request
from pathlib import Path

url = os.environ.get("SUPABASE_URL", "").rstrip("/")
key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
if not url or not key:
    sys.exit("Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY first (see the top of this file).")

data = json.loads((Path(__file__).resolve().parent.parent / "data" / "schemes_master.json").read_text(encoding="utf-8"))
rows = [{"scheme_id": s["scheme_id"], "status": s["status"], "data": s} for s in data["schemes"]]
req = urllib.request.Request(
    f"{url}/rest/v1/schemes?on_conflict=scheme_id",
    data=json.dumps(rows).encode(),
    method="POST",
    headers={"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json",
             "Prefer": "resolution=merge-duplicates,return=minimal"},
)
with urllib.request.urlopen(req, timeout=30) as resp:
    print(f"Uploaded {len(rows)} schemes (HTTP {resp.status}).")
