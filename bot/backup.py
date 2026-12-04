"""Daily backup: copies every Supabase table to JSON files (the workflow then encrypts them)."""
import json, os, sys
from pathlib import Path
import requests

URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "backup")
TABLES = ["orders", "order_items", "suppliers", "sp_products", "settings", "blocked_phones", "admins"]

if not (URL and KEY):
    raise SystemExit("SUPABASE_URL / SUPABASE_SERVICE_KEY missing")
OUT.mkdir(parents=True, exist_ok=True)
H = {"apikey": KEY, "Authorization": "Bearer " + KEY}
for t in TABLES:
    rows, off = [], 0
    while True:
        r = requests.get(f"{URL}/rest/v1/{t}?select=*&limit=1000&offset={off}", headers={**H, "Range-Unit": "items"}, timeout=60)
        if r.status_code == 404 or (r.status_code == 400 and t == "blocked_phones"):
            break  # table not created yet
        r.raise_for_status()
        part = r.json()
        rows += part
        if len(part) < 1000:
            break
        off += 1000
    (OUT / f"{t}.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    print(f"{t}: {len(rows)} rows")
