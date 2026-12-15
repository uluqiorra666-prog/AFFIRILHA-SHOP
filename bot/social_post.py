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
MAX_NEW_RUN = int(os.environ.get("SOCIAL_MAX_NEW_PER_RUN") or 10)   # NEW products: every available one is posted, in the active hours
MAX_NEW_DAY = int(os.environ.get("SOCIAL_MAX_NEW_PER_DAY") or 80)   # only a safety ceiling
MAX_OLD_RUN = int(os.environ.get("SOCIAL_MAX_OLD_PER_RUN") or 3)    # when you press Run workflow by hand
MAX_OLD_DAY = int(os.environ.get("SOCIAL_MAX_OLD_PER_DAY") or 10)   # OLDER in-stock products per day, spaced out
GAP_OLD_MIN = int(os.environ.get("SOCIAL_MIN_GAP_MIN") or 40)       # minutes between two older-product posts (never applies to new ones)


def _hours(spec, default):
    out = set()
    for part in (spec or default).split(","):
        a, _, b = part.strip().partition("-")
        out.update(range(int(a), int(b or a) + 1))
    return out


NEW_HOURS = _hours(os.environ.get("SOCIAL_NEW_HOURS"), "12-23")   # Algeria time. From your Instagram "most active times": the busiest periods are 12h to midnight
OLD_HOURS = _hours(os.environ.get("SOCIAL_OLD_HOURS"), "12-23")  # older products only at the busiest times
WINDOW_H = int(os.environ.get("SOCIAL_WINDOW_HOURS") or 72)   # only products first seen in the last 3 days
BACKLOG = (os.environ.get("SOCIAL_BACKLOG") or "1") == "1"       # when nothing is new, post older in-stock products too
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


def post_facebook(caption, urls):
    if len(urls) == 1:
        d = graph("POST", f"{PAGE_ID}/photos", url=urls[0], caption=caption, published="true")
        return d.get("post_id") or d.get("id")
    ids = [graph("POST", f"{PAGE_ID}/photos", url=u, published="false")["id"] for u in urls]
    d = graph("POST", f"{PAGE_ID}/feed", message=caption,
              attached_media=json.dumps([{"media_fbid": i} for i in ids]))
    return d.get("id")


def _ig_wait(c):
    for _ in range(25):
        st = graph("GET", c, fields="status_code").get("status_code")
        if st == "FINISHED":
            return
        if st in ("ERROR", "EXPIRED"):
            raise MetaError(f"Instagram could not process the photo ({st})")
        time.sleep(3)
    raise MetaError("Instagram took too long to process the photo")


def post_instagram(caption, urls):
    if len(urls) == 1:
        c = graph("POST", f"{IG_ID}/media", image_url=urls[0], caption=caption)["id"]
    else:
        kids = []
        for u in urls:
            k = graph("POST", f"{IG_ID}/media", image_url=u, is_carousel_item="true")["id"]
            _ig_wait(k)
            kids.append(k)
        c = graph("POST", f"{IG_ID}/media", media_type="CAROUSEL", children=",".join(kids), caption=caption)["id"]
    _ig_wait(c)
    return graph("POST", f"{IG_ID}/media_publish", creation_id=c)["id"]


# ---------------------------------------------------------------- what to post
def caption_for(item, site):
    price = f"{item['price']:,}".replace(",", " ") + " DZD" if item.get("price") else ""
    # the product's own landing page on the site (suppliers' products have no share page, so they open product.html)
    link = f"{site}/product.html?id={item['id']}&src=" if item.get("supplier") else f"{site}/shop/p/{item['id']}.html?src="
    head = "🆕 NOUVEAUTÉ · جديد" if item.get("kind") == "new" else "✅ Disponible en stock · متوفر الآن"
    lines = [head, f"🔥 {item['title']}"]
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
        # Instagram never makes links in a caption clickable. The bio link opens a page that lists every posted product with a tap-to-open button.
        lines.append("🔗 Lien dans la bio, touchez ce produit · الرابط في البايو")
        lines.append(f"Réf. {item['id']}")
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
        return [{"id": p["id"], "title": p["title"], "price": p["price"], "supplier": True, "image_url": (p.get("images") or [""])[0], "photos": [{"url": u, "local": None, "rel": u} for u in (p.get("images") or []) if u][:MAX_PHOTOS],
                 "t": parse_ts(p["created_at"])} for p in r.json() if p.get("images")]
    except Exception as e:
        alert(f"Could not read supplier products for posting: {e}")
        return []


MAX_PHOTOS = 10  # Instagram/Facebook carousel limit


def photos_of(p, site):
    names = []
    for x in [p.get("image")] + list(p.get("gallery") or []):
        if x and x not in names:
            names.append(x)
    return [{"url": f"{site}/shop/{x}", "local": SHOP / x, "rel": x} for x in names[:MAX_PHOTOS]]


def build_links_page(st):
    """links.html: the page to put in the Instagram bio. Lists the latest posted products, each one a tap-to-open button."""
    from html import escape
    items = []
    for pid, v in st.items():
        if v.get("link") and v.get("title") and (v.get("fb") not in (None, "seed") or v.get("ig") not in (None, "seed")):
            items.append((parse_ts(v.get("t")) or datetime(2000, 1, 1, tzinfo=timezone.utc), pid, v))
    items.sort(key=lambda x: x[0], reverse=True)
    cards = []
    for _, pid, v in items[:48]:
        img = v.get("img") or ""
        src = img if img.startswith("http") else ("shop/" + img if img else "")
        price = f"{int(v['price']):,}".replace(",", " ") if v.get("price") else ""
        cards.append(
            f'<a class="c" href="{escape(v["link"])}"><span class="i">' + (f'<img src="{escape(src)}" alt="" loading="lazy">' if src else "") +
            f'</span><span class="t">{escape(v["title"])}</span><span class="p">{price} DZD</span></a>')
    page = f"""<!doctype html><html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>AFFIRILHA · Produits</title><meta name="robots" content="noindex">
<style>body{{margin:0;font-family:system-ui,sans-serif;background:#0d0d10;color:#f5f3ee}}h1{{margin:0;padding:22px 16px 4px;font-size:22px;color:#ffe600}}
p{{margin:0;padding:0 16px 14px;color:#cfcbc2;font-size:14px}}.g{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;padding:0 16px 28px}}
.c{{display:flex;flex-direction:column;background:#16161b;border:1px solid #2b2b33;border-radius:14px;overflow:hidden;color:inherit;text-decoration:none}}
.i{{aspect-ratio:1;background:#1d1d24;display:block}}.i img{{width:100%;height:100%;object-fit:cover;display:block}}
.t{{font-size:13px;line-height:1.3;padding:8px 10px 0;height:34px;overflow:hidden}}.p{{padding:6px 10px 12px;font-weight:800;color:#ffe600}}
@media(min-width:700px){{.g{{grid-template-columns:repeat(4,minmax(0,1fr));max-width:1100px;margin:auto}}}}</style></head><body>
<h1>AFFIRILHA</h1><p>Touchez un produit pour commander · اضغط على المنتج للطلب</p><div class="g">{"".join(cards)}</div></body></html>"""
    (ROOT / "links.html").write_text(page, encoding="utf-8")


def hash_key(i):
    import zlib
    return zlib.crc32(str(i).encode())


def candidates(site, cfg, ov, only_id=None):
    start = now() - timedelta(hours=WINDOW_H)
    out = []
    for p in load(F_PRODUCTS, []):
        if p.get("removed") or (ov.get(str(p["id"])) or {}).get("hidden") or not p.get("image"):
            continue
        if only_id is None:
            t = parse_ts(p.get("first_seen"))
            if not p.get("in_stock"):
                continue  # out of stock: never posted
            if not BACKLOG and (not t or t < start):
                continue
        elif str(p["id"]) != str(only_id):
            continue
        title = ((ov.get(str(p["id"])) or {}).get("title") or p.get("title") or "").strip()
        price = price_of(p, cfg, ov)
        if not title or not price:
            continue
        out.append({"id": str(p["id"]), "title": title, "price": price, "image_url": f"{site}/shop/{p['image']}", "photos": photos_of(p, site),
                    "t": parse_ts(p.get("first_seen"))})
    for s in supplier_items(start if (only_id is None and not BACKLOG) else now() - timedelta(days=3650)):
        if only_id is None or str(s["id"]) == str(only_id):
            s["id"] = str(s["id"])
            out.append(s)
    # new products first (the newest of them first); the old backlog after them, in a stable shuffled order
    fresh = now() - timedelta(hours=WINDOW_H)
    for x in out:
        x["kind"] = "new" if (x["t"] and x["t"] >= fresh) else "old"
    out.sort(key=lambda x: (0, -x["t"].timestamp()) if (x["t"] and x["t"] >= fresh) else (1, hash_key(x["id"])))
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


SOCIAL_DIR = SHOP / "social"
RAW = (os.environ.get("SOCIAL_RAW_BASE") or "https://raw.githubusercontent.com/" + os.environ.get("GITHUB_REPOSITORY", "") + "/main").rstrip("/")


def _is_jpeg(data):
    return data[:3] == b"\xff\xd8\xff"


def make_jpeg(ph, key):
    """Facebook and Instagram get the SAME photo, always as a JPEG (Instagram refuses PNG/WEBP).
    Photos that are already JPEG are used as they are; PNG/WEBP are converted to a JPEG copy in shop/social/.
    Returns (public_url, pushed_needed)."""
    data = None
    local = ph.get("local")
    if local is not None and Path(local).exists():
        data = Path(local).read_bytes()
        if _is_jpeg(data):
            return f"{RAW}/shop/{Path(local).relative_to(SHOP).as_posix()}", False
    else:
        r = requests.get(ph["url"], timeout=30)
        r.raise_for_status()
        data = r.content
        if _is_jpeg(data):
            return ph["url"], False
    from io import BytesIO
    from PIL import Image
    im = Image.open(BytesIO(data))
    im.load()
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        im = bg
    else:
        im = im.convert("RGB")
    im.thumbnail((1080, 1350))
    SOCIAL_DIR.mkdir(exist_ok=True)
    out = SOCIAL_DIR / f"{key}.jpg"
    im.save(out, "JPEG", quality=88, optimize=True)
    return f"{RAW}/shop/social/{key}.jpg", True


def publish_files():
    """Push the converted JPEG so the public link works right now (GitHub Pages is not needed)."""
    if os.environ.get("SOCIAL_NO_GIT"):
        return
    import subprocess
    run = lambda *a: subprocess.run(a, cwd=ROOT, capture_output=True, text=True)
    run("git", "config", "user.name", "github-actions[bot]")
    run("git", "config", "user.email", "github-actions[bot]@users.noreply.github.com")
    run("git", "add", "shop/social")
    if run("git", "diff", "--staged", "--quiet").returncode != 0:
        run("git", "commit", "-m", "Social photo")
        run("git", "pull", "--rebase", "origin", "main")
        print("  photo copy pushed:", run("git", "push").returncode == 0)


def cleanup_social(keep_days=3):
    if not SOCIAL_DIR.exists():
        return
    for f in SOCIAL_DIR.iterdir():
        if f.is_file() and time.time() - f.stat().st_mtime > keep_days * 86400:
            f.unlink()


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


def cmd_diagnose():
    """Explain, for the 25 newest products, why each one was or was not posted."""
    cfg, ov = load(F_CFG, {}), load(F_OV, {})
    st = load(F_STATE, {})
    prods = load(F_PRODUCTS, [])
    fresh = now() - timedelta(hours=WINDOW_H)
    print(f"site_url in config: {cfg.get('site_url')!r}")
    print(f"Products in shop: {len(prods)} · in stock: {sum(1 for p in prods if p.get('in_stock') and not p.get('removed'))} · "
          f"new in the last {WINDOW_H}h: {sum(1 for p in prods if (parse_ts(p.get('first_seen')) or fresh - timedelta(days=1)) >= fresh)} · "
          f"already handled by the poster: {len(st)}")
    newest = sorted(prods, key=lambda p: parse_ts(p.get("first_seen")) or datetime(2000, 1, 1, tzinfo=timezone.utc), reverse=True)[:25]
    for p in newest:
        t = parse_ts(p.get("first_seen"))
        age = f"{int((now() - t).total_seconds() // 3600)}h old" if t else "NO first_seen date"
        o = ov.get(str(p["id"])) or {}
        title = (o.get("title") or p.get("title") or "").strip()
        rec = st.get(str(p["id"]))
        if p.get("removed"):
            why = "SKIPPED: removed"
        elif o.get("hidden"):
            why = "SKIPPED: hidden in dashboard"
        elif not p.get("in_stock"):
            why = "SKIPPED: out of stock"
        elif not p.get("image"):
            why = "SKIPPED: no photo"
        elif not title:
            why = "SKIPPED: no title"
        elif not price_of(p, cfg, ov):
            why = "SKIPPED: no price"
        elif rec and rec.get("fb") == "seed":
            why = ("marked as 'seed' · will be posted as a " + ("NEW product" if t and t >= fresh else "older product")) if BACKLOG else "marked as already posted by 'seed'"
        elif rec and (rec.get("fb") or rec.get("ig")):
            why = f"POSTED (fb={rec.get('fb') or '-'}, ig={rec.get('ig') or '-'}, kind={rec.get('kind', '?')})"
        elif rec and rec.get("fails"):
            why = f"FAILED before: {rec['fails']}"
        else:
            why = "waiting for its turn" + (" (new)" if t and t >= fresh else " (older)")
        print(f"- #{p['id']} {title[:40]!r}: {age} · {why}")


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
    cleanup_social()
    st = load(F_STATE, {})
    day_ago = now() - timedelta(hours=24)
    today = sum(1 for v in st.values() if (parse_ts(v.get("t")) or day_ago) > day_ago and (v.get("fb") not in (None, "seed") or v.get("ig") not in (None, "seed")))
    recent = [v for v in st.values() if (parse_ts(v.get("t")) or day_ago) > day_ago and (v.get("fb") not in (None, "seed") or v.get("ig") not in (None, "seed"))]
    left = {"new": max(0, MAX_NEW_DAY - sum(1 for v in recent if v.get("kind") == "new")),
            "old": max(0, MAX_OLD_DAY - sum(1 for v in recent if v.get("kind") == "old"))}
    bud = {"new": 1, "old": 1} if only_id else {"new": MAX_NEW_RUN, "old": MAX_OLD_RUN}
    scheduled = os.environ.get("GITHUB_EVENT") == "schedule" and not only_id
    if scheduled:
        hour = (now() + timedelta(hours=1)).hour   # Algeria is UTC+1 all year
        if hour not in NEW_HOURS:
            print(f"Algeria hour {hour}: outside the active hours, nothing to post.")
            return
        old_posts = [parse_ts(v.get("t")) for v in recent if v.get("kind") == "old" and parse_ts(v.get("t"))]
        if hour not in OLD_HOURS:
            bud["old"] = 0
        elif old_posts and now() - max(old_posts) < timedelta(minutes=GAP_OLD_MIN):
            bud["old"] = 0   # too soon after the last older-product post; new products are not held back
        else:
            bud["old"] = 1
    print(f"Mode: {'LIVE' if LIVE else 'DRY RUN (nothing will be posted)'} · posted in last 24h: {today} · this run: up to {bud['new']} new + {bud['old']} older · new left today: {left['new']} · older left today: {left['old']}")
    done = 0
    for c in candidates(site, cfg, ov, only_id):
        if bud["new"] <= 0 and bud["old"] <= 0:
            break
        if bud.get(c["kind"], 0) <= 0 or (not only_id and left.get(c["kind"], 0) <= 0):
            continue
        rec = st.get(c["id"], {})
        fails = rec.get("fails", {})
        want = [n for n in (["fb"] + (["ig"] if IG_ID else []))
                if (not rec.get(n) or (BACKLOG and rec.get(n) == "seed")) and fails.get(n, 0) < GIVE_UP_AFTER]
        if not want:
            continue
        if only_id is None and c["t"] and now() - c["t"] < timedelta(minutes=MIN_AGE_MIN):
            print(f"- {c['title'][:40]}: too new, waiting for the photo to be published")
            continue
        urls, pushed_any, bad = [], False, False
        for i, ph in enumerate(c.get("photos") or []):
            try:
                url, pushed = make_jpeg(ph, f"{c['id']}_{i}")
            except Exception as e:
                if i == 0:
                    bad = True
                    print(f"- {c['title'][:40]}: could not prepare the main photo ({e}), will retry")
                    break
                continue  # a broken extra photo is simply left out of the carousel
            if pushed and LIVE:
                pushed_any = True
            urls.append((url, pushed))
        if bad or not urls:
            continue
        if pushed_any:
            publish_files()
        good = []
        for url, pushed in urls:
            ok = False
            for _ in range(8 if pushed else 1):
                ok, _ct = image_ok(url)
                if ok:
                    break
                time.sleep(6)
            if ok:
                good.append(url)
            elif not good:
                break  # main photo not online
        if not good:
            print(f"- {c['title'][:40]}: photo not online yet, will retry")
            continue
        c["image_url"] = good
        print(f"- [{c['kind'].upper()}] {c['title'][:50]} · {c['price']} DZD · {len(good)} photo(s) · to: {', '.join(want)}")
        if not LIVE:
            print(full_caption(c, site, "fb").replace("\n", "\n    "))
            left[c["kind"]] -= 1
            bud[c["kind"]] -= 1
            done += 1
            continue
        rec.setdefault("t", now().isoformat())
        rec["kind"] = c["kind"]
        rec["title"] = c["title"][:90]
        rec["price"] = c["price"]
        rec["img"] = (c.get("photos") or [{}])[0].get("rel") or ""
        rec["link"] = caption_for(c, site)[1] + "bio"
        for net in want:
            try:
                fn = post_facebook if net == "fb" else post_instagram
                rec[net] = fn(full_caption(c, site, net), c["image_url"])
                print(f"  posted on {'Facebook' if net == 'fb' else 'Instagram'}: {rec[net]}")
            except MetaError as e:
                fails[net] = fails.get(net, 0) + 1
                rec["fails"] = fails
                alert(f"{'Facebook' if net == 'fb' else 'Instagram'} failed for '{c['title'][:40]}': {e} {token_hint(e)}".strip())
                if net == "fb":
                    break  # same post on both: if Facebook fails, do not post it on Instagram alone
                if e.code == 190:
                    break
            except Exception as e:
                fails[net] = fails.get(net, 0) + 1
                rec["fails"] = fails
                alert(f"{net} error for '{c['title'][:40]}': {e}")
        st[c["id"]] = rec
        F_STATE.write_text(json.dumps(st, indent=1), encoding="utf-8")
        build_links_page(st)
        left[c["kind"]] -= 1
        bud[c["kind"]] -= 1
        done += 1
        if any(a for a in ALERTS if "no longer valid" in a or "missing a permission" in a):
            break  # a key problem: stop now instead of trying more products
        time.sleep(5)
    if done == 0:
        print("Nothing to post." if BACKLOG else "Nothing new to post.")


def main():
    a = sys.argv[1:]
    cmd = a[0] if a and not a[0].startswith("-") else "post"
    only = a[a.index("--id") + 1] if "--id" in a and a.index("--id") + 1 < len(a) else None
    {"check": cmd_check, "seed": cmd_seed, "diagnose": cmd_diagnose}.get(cmd, lambda: cmd_post(only or None))()
    notify()
    if ALERTS:
        sys.exit(1)


if __name__ == "__main__":
    main()
