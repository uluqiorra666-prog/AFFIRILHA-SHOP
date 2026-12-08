#!/usr/bin/env python3
"""
AFFIRILHA auto-poster: puts NEW products on your Facebook Page and Instagram.

Usage (run by .github/workflows/social_post.yml):
    python bot/social_post.py            post new products (dry run unless SOCIAL_LIVE=1)
    python bot/social_post.py check      test your Meta keys, post nothing
    python bot/social_post.py seed       mark everything that exists today as "already posted"
    python bot/social_post.py post --id 12345   post one product now (even if it is old)

Secrets (GitHub -> Settings -> Secrets and variables -> Actions):
    META_PAGE_ID, META_PAGE_TOKEN       required for Facebook
    META_IG_USER_ID                     optional, turns Instagram on
    META_APP_ID, META_APP_SECRET        optional, only used by "check" to show when the token expires
    SUPABASE_URL, SUPABASE_SERVICE_KEY  optional, to also post supplier products
    NTFY_TOPIC                          optional, phone alert when something fails
Variable:  SOCIAL_LIVE = 1             real posting (anything else = dry run, nothing is posted)
"""
import json
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
SHOP = ROOT / "shop"
F_PRODUCTS, F_OV, F_CFG, F_STATE = (SHOP / n for n in ("products.json", "overrides.json", "config.json", "social_posted.json"))

GRAPH = os.environ.get("GRAPH_BASE", "https://graph.facebook.com").rstrip("/") + "/" + os.environ.get("GRAPH_VERSION", "v25.0")
LIVE = os.environ.get("SOCIAL_LIVE", "").strip().lower() in ("1", "true", "yes")
PAGE_ID = os.environ.get("META_PAGE_ID", "").strip()
PAGE_TOKEN = os.environ.get("META_PAGE_TOKEN", "").strip()
IG_ID = os.environ.get("META_IG_USER_ID", "").strip()
MAX_PER_RUN = int(os.environ.get("SOCIAL_MAX_PER_RUN") or 2)
MAX_PER_DAY = int(os.environ.get("SOCIAL_MAX_PER_DAY") or 5)
WINDOW_H = int(os.environ.get("SOCIAL_WINDOW_HOURS") or 72)   # only products first seen in the last 3 days
MIN_AGE_MIN = int(os.environ.get("SOCIAL_MIN_AGE_MIN") or 15)  # let GitHub Pages publish the photo first
GIVE_UP_AFTER = 3

ALERTS = []


def now():
    return datetime.now(timezone.utc)


def load(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def parse_ts(s):
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def alert(msg):
    print("ALERT:", msg)
    ALERTS.append(msg)


def notify():
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not (ALERTS and topic):
        return
    try:
        requests.post("https://ntfy.sh/" + topic, data="\n".join(ALERTS)[:900].encode("utf-8"),
                      headers={"Title": "AFFIRILHA social posting problem", "Priority": "4", "Tags": "warning"}, timeout=15)
    except Exception as e:
        print("could not send phone alert:", e)


def num(v, d=0.0):
    try:
        return d if v in (None, "") else float(v)
    except Exception:
        return d


def price_of(p, cfg, ov):
    """Same selling-price formula as the shop (index.html / sync_bot.py)."""
    o = ov.get(str(p["id"]), {})
    base = p.get("base_price_dzd")
    if base is None:
        return int(num(o.get("price"))) if num(o.get("price")) > 0 else None
    rr = int(num(cfg.get("round_to"), 50)) or 1
    floor = int(math.ceil(base * 1.05 / rr) * rr)
    if num(o.get("price")) > 0:
        return max(int(num(o["price"])), floor)
    pct = o.get("markup_percent")
    pct = cfg.get("markup_percent", 0) if pct in (None, "") else num(pct)
    flat = o.get("markup_flat")
    flat = cfg.get("markup_flat", 0) if flat in (None, "") else num(flat)
    v = base * (1 + num(pct) / 100) + num(flat)
    return max(int(int(v / rr + 0.5) * rr), floor)


# ---------------------------------------------------------------- Meta API helpers
class MetaError(Exception):
    def __init__(self, msg, code=None):
        super().__init__(msg)
        self.code = code


def graph(method, path, **params):
    params["access_token"] = PAGE_TOKEN
    r = requests.request(method, f"{GRAPH}/{path}", data=params if method == "POST" else None,
                         params=params if method != "POST" else None, timeout=60)
    try:
        d = r.json()
    except Exception:
        d = {}
    if r.status_code >= 400 or "error" in d:
        e = d.get("error", {})
        raise MetaError(e.get("message") or f"HTTP {r.status_code}", e.get("code"))
    return d


def token_hint(e):
    if e.code == 190:
        return "The Facebook key (META_PAGE_TOKEN) is no longer valid. Make a new one and replace the secret."
    if e.code in (10, 200, 283):
        return "The Facebook key is missing a permission. Re-do the key with all permissions ticked."
    if e.code in (4, 17, 32, 613):
        return "Meta says too many requests. It will retry later."
    return ""


def post_facebook(caption, image_url):
    d = graph("POST", f"{PAGE_ID}/photos", url=image_url, caption=caption, published="true")
    return d.get("post_id") or d.get("id")


def post_instagram(caption, image_url):
    c = graph("POST", f"{IG_ID}/media", image_url=image_url, caption=caption)["id"]
    for _ in range(20):
        st = graph("GET", c, fields="status_code").get("status_code")
        if st == "FINISHED":
            break
        if st in ("ERROR", "EXPIRED"):
            raise MetaError(f"Instagram could not process the photo ({st})")
        time.sleep(3)
    else:
        raise MetaError("Instagram took too long to process the photo")
    return graph("POST", f"{IG_ID}/media_publish", creation_id=c)["id"]


# ---------------------------------------------------------------- what to post
def caption_for(item, site):
    price = f"{item['price']:,}".replace(",", " ") + " DZD" if item.get("price") else ""
    link = f"{site}/shop/p/{item['id']}.html?src="
    lines = [f"🔥 {item['title']}"]
    if price:
        lines.append(f"💰 {price}")
    lines += ["🚚 Livraison 58 wilayas · التوصيل لـ 58 ولاية",
              "✅ Paiement à la livraison · الدفع عند الاستلام"]
    return lines, link


def full_caption(item, site, network):
    lines, link = caption_for(item, site)
    if network == "fb":
        lines.append(f"👉 {link}facebook")
    else:  # Instagram does not make links clickable
        lines.append(f"👉 {site.replace('https://', '').replace('http://', '')}")
        lines.append("🔗 Lien dans la bio · الرابط في البايو")
        lines.append("#algerie #algeria #dz #livraison58wilayas #shopping")
    return "\n".join(lines)[:2000]


def supplier_items(window_start):
    url, key = os.environ.get("SUPABASE_URL", "").strip().rstrip("/"), os.environ.get("SUPABASE_SERVICE_KEY", "").strip()
    if not (url and key):
        return []
    try:
        r = requests.get(
            url + "/rest/v1/sp_products",
            params={"select": "id,title,price,images,created_at,suppliers!inner(status)", "suppliers.status": "eq.approved",
                    "in_stock": "eq.true", "created_at": "gte." + window_start.isoformat(), "order": "created_at.desc", "limit": "50"},
            headers={"apikey": key, "Authorization": "Bearer " + key}, timeout=30)
        r.raise_for_status()
        return [{"id": p["id"], "title": p["title"], "price": p["price"], "image_url": (p.get("images") or [""])[0],
                 "t": parse_ts(p["created_at"])} for p in r.json() if p.get("images")]
    except Exception as e:
        alert(f"Could not read supplier products for posting: {e}")
        return []


def candidates(site, cfg, ov, only_id=None):
    start = now() - timedelta(hours=WINDOW_H)
    out = []
    for p in load(F_PRODUCTS, []):
        if p.get("removed") or (ov.get(str(p["id"])) or {}).get("hidden") or not p.get("image"):
            continue
        if only_id is None:
            t = parse_ts(p.get("first_seen"))
            if not t or t < start:
                continue
        elif str(p["id"]) != str(only_id):
            continue
        title = ((ov.get(str(p["id"])) or {}).get("title") or p.get("title") or "").strip()
        price = price_of(p, cfg, ov)
        if not title or not price:
            continue
        out.append({"id": str(p["id"]), "title": title, "price": price, "image_url": f"{site}/shop/{p['image']}",
                    "t": parse_ts(p.get("first_seen"))})
    for s in supplier_items(start if only_id is None else now() - timedelta(days=3650)):
        if only_id is None or str(s["id"]) == str(only_id):
            s["id"] = str(s["id"])
            out.append(s)
    out.sort(key=lambda x: x["t"] or now())
    return out


def image_ok(url):
    """The photo must already be public on the website (GitHub Pages takes a minute after each update)."""
    try:
        r = requests.get(url, stream=True, timeout=20)
        ok = r.status_code == 200
        ctype = r.headers.get("content-type", "")
        r.close()
        return ok, ctype
    except Exception:
        return False, ""


# ---------------------------------------------------------------- commands
def cmd_check():
    if not (PAGE_ID and PAGE_TOKEN):
        alert("Add the secrets META_PAGE_ID and META_PAGE_TOKEN first.")
        return
    try:
        pg = graph("GET", PAGE_ID, fields="name,link")
        print(f"Facebook Page OK: {pg.get('name')}  ({pg.get('link','')})")
    except MetaError as e:
        alert(f"Facebook check failed: {e} {token_hint(e)}")
        return
    if IG_ID:
        try:
            ig = graph("GET", IG_ID, fields="username")
            print(f"Instagram OK: @{ig.get('username')}")
        except MetaError as e:
            alert(f"Instagram check failed: {e} {token_hint(e)}")
    else:
        print("Instagram is OFF (no META_IG_USER_ID secret). Facebook only.")
    app_id, app_secret = os.environ.get("META_APP_ID", "").strip(), os.environ.get("META_APP_SECRET", "").strip()
    if app_id and app_secret:
        try:
            r = requests.get(f"{GRAPH}/debug_token", params={"input_token": PAGE_TOKEN, "access_token": f"{app_id}|{app_secret}"}, timeout=30).json()["data"]
            exp = r.get("data_access_expires_at") or 0
            e = r.get("expires_at") or 0
            print("Key expires: NEVER (good)" if not e else "Key expires on " + datetime.fromtimestamp(e, timezone.utc).strftime("%Y-%m-%d"))
            print("Permissions on the key:", ", ".join(r.get("scopes") or []))
            if exp:
                print("Data access renews until", datetime.fromtimestamp(exp, timezone.utc).strftime("%Y-%m-%d"))
        except Exception as ex:
            print("Could not read key details (not a problem):", ex)
    print("LIVE posting is", "ON" if LIVE else "OFF (dry run)")


def cmd_seed():
    cfg, ov = load(F_CFG, {}), load(F_OV, {})
    site = (cfg.get("site_url") or "").rstrip("/")
    st = load(F_STATE, {})
    n = 0
    for c in candidates(site, cfg, ov):
        if c["id"] not in st:
            st[c["id"]] = {"t": now().isoformat(), "fb": "seed", "ig": "seed"}
            n += 1
    F_STATE.write_text(json.dumps(st, indent=1), encoding="utf-8")
    print(f"Marked {n} existing product(s) as already posted. Only products added from now on will be posted.")


def cmd_post(only_id=None):
    cfg, ov = load(F_CFG, {}), load(F_OV, {})
    site = (cfg.get("site_url") or "").rstrip("/")
    if not site:
        alert('shop/config.json has no "site_url". Add it, then run again.')
        return
    if not (PAGE_ID and PAGE_TOKEN):
        alert("Facebook secrets missing (META_PAGE_ID / META_PAGE_TOKEN).")
        return
    st = load(F_STATE, {})
    day_ago = now() - timedelta(hours=24)
    today = sum(1 for v in st.values() if (parse_ts(v.get("t")) or day_ago) > day_ago and (v.get("fb") not in (None, "seed") or v.get("ig") not in (None, "seed")))
    budget = 1 if only_id else min(MAX_PER_RUN, max(0, MAX_PER_DAY - today))
    print(f"Mode: {'LIVE' if LIVE else 'DRY RUN (nothing will be posted)'} · posted in last 24h: {today} · can post now: {budget}")
    done = 0
    for c in candidates(site, cfg, ov, only_id):
        if done >= budget:
            break
        rec = st.get(c["id"], {})
        fails = rec.get("fails", {})
        want = [n for n in (["fb"] + (["ig"] if IG_ID else [])) if not rec.get(n) and fails.get(n, 0) < GIVE_UP_AFTER]
        if not want:
            continue
        if only_id is None and c["t"] and now() - c["t"] < timedelta(minutes=MIN_AGE_MIN):
            print(f"- {c['title'][:40]}: too new, waiting for the photo to be published")
            continue
        ok, ctype = image_ok(c["image_url"])
        if not ok:
            print(f"- {c['title'][:40]}: photo not online yet ({c['image_url']}), will retry")
            continue
        if "ig" in want and "jpeg" not in ctype and "jpg" not in ctype:
            print(f"- {c['title'][:40]}: Instagram needs a JPEG photo ({ctype}), Facebook only")
            want.remove("ig")
            if not want:
                continue
        print(f"- {c['title'][:50]} · {c['price']} DZD · to: {', '.join(want)}")
        if not LIVE:
            print(full_caption(c, site, "fb").replace("\n", "\n    "))
            done += 1
            continue
        rec.setdefault("t", now().isoformat())
        for net in want:
            try:
                fn = post_facebook if net == "fb" else post_instagram
                rec[net] = fn(full_caption(c, site, net), c["image_url"])
                print(f"  posted on {'Facebook' if net == 'fb' else 'Instagram'}: {rec[net]}")
            except MetaError as e:
                fails[net] = fails.get(net, 0) + 1
                rec["fails"] = fails
                alert(f"{'Facebook' if net == 'fb' else 'Instagram'} failed for '{c['title'][:40]}': {e} {token_hint(e)}".strip())
                if e.code == 190:
                    break
            except Exception as e:
                fails[net] = fails.get(net, 0) + 1
                rec["fails"] = fails
                alert(f"{net} error for '{c['title'][:40]}': {e}")
        st[c["id"]] = rec
        F_STATE.write_text(json.dumps(st, indent=1), encoding="utf-8")
        done += 1
        if any(a for a in ALERTS if "no longer valid" in a):
            break
        time.sleep(5)
    if done == 0:
        print("Nothing new to post.")


def main():
    a = sys.argv[1:]
    cmd = a[0] if a and not a[0].startswith("-") else "post"
    only = a[a.index("--id") + 1] if "--id" in a and a.index("--id") + 1 < len(a) else None
    {"check": cmd_check, "seed": cmd_seed}.get(cmd, lambda: cmd_post(only or None))()
    notify()
    if ALERTS:
        sys.exit(1)


if __name__ == "__main__":
    main()
