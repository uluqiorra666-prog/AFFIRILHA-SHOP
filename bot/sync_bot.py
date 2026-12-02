#!/usr/bin/env python3
"""
AFFIRILHA sync bot
------------------
Full run  : logs into Sawa9ly, scrapes every category, compares with the previous
            catalog and records what changed (new / out of stock / back in stock /
            removed / price changes), downloads images, writes shop/*.json,
            share pages (shop/p/ID.html for social previews), sitemap.xml, robots.txt.
Pages only: `python bot/sync_bot.py --pages-only` rebuilds share pages + sitemap
            from the existing catalog (used when you save from the dashboard).

Prices: the bot stores the SUPPLIER price (base_price_dzd). Your selling price is
computed from shop/config.json + shop/overrides.json (edited in admin.html).
"""
import math
import os
import re
import sys
import json
import time
import html
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlparse, urljoin

import requests
from bs4 import BeautifulSoup

try:
    from PIL import Image
except Exception:  # Pillow missing -> images are kept as downloaded
    Image = None

BASE_URL = "https://sawa9ly.app"
ROOT = Path(__file__).resolve().parent.parent
SHOP = ROOT / "shop"
IMAGES = SHOP / "images"
PAGES = SHOP / "p"
F_PRODUCTS = SHOP / "products.json"
F_CONFIG = SHOP / "config.json"
F_OV = SHOP / "overrides.json"
F_CHANGES = SHOP / "changes.json"
F_META = SHOP / "meta.json"

PAGES_ONLY = "--pages-only" in sys.argv
QUICK = "--quick" in sys.argv
MAX_PAGES_PER_CATEGORY = 60
MAX_GALLERY = 4
DELAY = 0.3
DETAILS_REFRESH_DAYS = 7
REMOVED_KEEP_DAYS = 45
MAX_EVENTS = 300
EPOCH = "2000-01-01T00:00:00Z"

DEFAULT_CFG = {
    "store_name": "AFFIRILHA",
    "site_url": "",
    "markup_flat": 500,
    "markup_percent": 0,
    "round_to": 50,
}


# ---------------------------------------------------------------- helpers
def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception:
        return datetime(2000, 1, 1, tzinfo=timezone.utc)


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_cfg():
    cfg = dict(DEFAULT_CFG)
    cfg.update(load_json(F_CONFIG, {}))
    return cfg


def site_url(cfg):
    if cfg.get("site_url"):
        return cfg["site_url"].rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner.lower()}.github.io/{name}"
    return ""


def num(v, default=0.0):
    try:
        if v in (None, ""):
            return default
        return float(v)
    except Exception:
        return default


def price_of(p, cfg, ov):
    """Same formula as index.html / admin.html."""
    o = ov.get(str(p["id"]), {})
    base = p.get("base_price_dzd")
    if base is None:
        return int(num(o["price"])) if num(o.get("price")) > 0 else None
    rr = int(num(cfg.get("round_to"), 50)) or 1
    floor = int(math.ceil(base * 1.05 / rr) * rr)  # Sawa9ly requires at least cost + 5%
    if num(o.get("price")) > 0:
        return max(int(num(o["price"])), floor)
    pct = o.get("markup_percent")
    pct = cfg.get("markup_percent", 0) if pct in (None, "") else num(pct)
    flat = o.get("markup_flat")
    flat = cfg.get("markup_flat", 0) if flat in (None, "") else num(flat)
    r = int(num(cfg.get("round_to"), 50)) or 1
    v = base * (1 + num(pct) / 100) + num(flat)
    return max(int(int(v / r + 0.5) * r), floor)


MAX_IMG_SIDE = 900
SHRINK_OVER_BYTES = 200_000


def shrink_file(path):
    """Resize a photo in place (same file name/format) so the site stays far below GitHub Pages' 1 GB limit."""
    if Image is None:
        return
    try:
        big = path.stat().st_size > SHRINK_OVER_BYTES
        with Image.open(path) as im:
            if not big and max(im.size) <= MAX_IMG_SIDE:
                return
            im.load()
            fmt = (im.format or "JPEG").upper()
            im = im.copy()
        im.thumbnail((MAX_IMG_SIDE, MAX_IMG_SIDE))
        if fmt in ("JPEG", "JPG"):
            im.convert("RGB").save(path, "JPEG", quality=82, optimize=True)
        elif fmt == "WEBP":
            im.save(path, "WEBP", quality=80)
        else:
            im.save(path, "PNG", optimize=True)
    except Exception as e:
        print("  shrink failed", path.name, e)


def get(session, url, **kw):
    last = None
    for attempt in range(3):
        try:
            time.sleep(DELAY)
            resp = session.get(url, timeout=25, **kw)
            resp.raise_for_status()
            return resp
        except Exception as e:
            last = e
            time.sleep(1.5 * (attempt + 1))
    raise last


# ---------------------------------------------------------------- scraping
def login(session, email, password):
    resp = get(session, f"{BASE_URL}/login")
    soup = BeautifulSoup(resp.text, "html.parser")
    token_input = soup.find("input", {"name": "_token"})
    token = token_input.get("value") if token_input else None
    if not token:
        meta = soup.find("meta", {"name": "csrf-token"})
        token = meta.get("content") if meta else None
    if not token:
        raise RuntimeError("Could not find CSRF token on /login")
    post = session.post(
        f"{BASE_URL}/login",
        data={"_token": token, "email": email, "password": password, "remember": "on"},
        allow_redirects=True,
        timeout=25,
    )
    post.raise_for_status()
    test = session.get(f"{BASE_URL}/category/1", allow_redirects=False, timeout=25)
    return test.status_code == 200 and "/login" not in test.headers.get("Location", "")


def parse_price(text):
    digits = re.sub(r"[^\d]", "", text or "")
    return int(digits) if digits else None


def discover_categories(session):
    cats = {}
    try:
        soup = BeautifulSoup(get(session, BASE_URL).text, "html.parser")
        for a in soup.select('a[href*="/category/"]'):
            m = re.search(r"/category/(\d+)", a.get("href", ""))
            if not m:
                continue
            cid = int(m.group(1))
            name = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
            if cid not in cats or (name and not cats[cid]):
                cats[cid] = name
    except Exception as e:
        print("Category discovery failed:", e)
    if not cats:
        cats = {1: ""}
    return {cid: (name or f"Category {cid}") for cid, name in sorted(cats.items())}


def download_image(session, img_url, name):
    if not img_url:
        return None
    img_url = urljoin(BASE_URL, img_url)
    ext = Path(urlparse(img_url).path).suffix.lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
        ext = ".jpg"
    filename = f"{name}{ext}"
    target = IMAGES / filename
    if target.exists() and target.stat().st_size > 0:
        return f"images/{filename}"
    try:
        resp = session.get(img_url, timeout=25)
        resp.raise_for_status()
        target.write_bytes(resp.content)
        shrink_file(target)
        return f"images/{filename}"
    except Exception as e:
        print(f"  image failed {img_url}: {e}")
        return None


def product_details(session, prod_id):
    out = {"description": "", "gallery": []}
    try:
        soup = BeautifulSoup(get(session, f"{BASE_URL}/product/{prod_id}").text, "html.parser")
        meta = soup.find("meta", {"name": "description"}) or soup.find("meta", {"property": "og:description"})
        if meta and meta.get("content"):
            out["description"] = meta["content"].strip()
        if not out["description"]:
            for sel in ("div.prose", "div.description", "#description", "article p"):
                el = soup.select_one(sel)
                if el and el.get_text(strip=True):
                    out["description"] = el.get_text(" ", strip=True)[:600]
                    break
        seen = set()
        for img in soup.select("img[src*='/storage/']"):
            src = img.get("src", "").strip()
            if src and src not in seen:
                seen.add(src)
                out["gallery"].append(src)
    except Exception as e:
        print(f"  details failed for {prod_id}: {e}")
    return out


DETAIL_BUDGET = [120]   # at most this many OLD products get their details refreshed per run (spreads the weekly refresh)


def card_id(card):
    link = card.select_one('a[href*="/product/"]')
    m = re.search(r"/product/(\d+)", link.get("href", "") if link else "")
    return int(m.group(1)) if m else None


def build_item(session, card, prod_id, cat_name, prev, ts, force_details=False):
    img = card.select_one("img")
    title_el = card.select_one("a span")
    price_el = card.select_one("div.text-center.font-bold")
    cart_btn = card.select_one('button[wire\\:click\\.prevent*="addToCart"]')

    title = title_el.get_text(strip=True) if title_el else (img.get("alt", "").strip() if img else "")
    base = parse_price(price_el.get_text(" ", strip=True)) if price_el else None
    main_src = img.get("src", "").strip() if img else None
    local_main = download_image(session, main_src, str(prod_id))

    item = {
        "id": prod_id,
        "title": title,
        "category": cat_name,
        "base_price_dzd": base,
        "image": local_main,
        "gallery": [local_main] if local_main else [],
        "description": "",
        "in_stock": cart_btn is not None,
        "removed": False,
        "source_url": f"{BASE_URL}/product/{prod_id}",
    }

    old = prev.get(prod_id)
    never = old is None or not old.get("details_at")
    due = (not never) and parse_ts(old["details_at"]) < datetime.now(timezone.utc) - timedelta(days=DETAILS_REFRESH_DAYS)
    refresh = never or force_details
    if due and not refresh and DETAIL_BUDGET[0] > 0:
        DETAIL_BUDGET[0] -= 1
        refresh = True
    if refresh:
        det = product_details(session, prod_id)
        item["description"] = det["description"] or (old or {}).get("description", "")
        extra = [u for u in det["gallery"] if u and u != main_src][: MAX_GALLERY - 1]
        for i, u in enumerate(extra, start=1):
            p = download_image(session, u, f"{prod_id}_{i}")
            if p:
                item["gallery"].append(p)
        if len(item["gallery"]) <= 1 and old:
            item["gallery"] = old.get("gallery") or item["gallery"]
        item["details_at"] = ts
    else:
        item["description"] = old.get("description", "")
        item["gallery"] = old.get("gallery") or item["gallery"]
        item["details_at"] = old["details_at"]
    return item


def scrape_category(session, cid, cat_name, seen_ids, prev, ts):
    products = []
    page, last_ids = 1, None
    while page <= MAX_PAGES_PER_CATEGORY:
        url = f"{BASE_URL}/category/{cid}" + ("" if page == 1 else f"?page={page}")
        try:
            soup = BeautifulSoup(get(session, url).text, "html.parser")
        except Exception as e:
            print(f"  page failed {url}: {e}")
            raise RuntimeError(f"category {cat_name} page {page} could not be read - aborting so nothing is wrongly removed")

        cards = soup.select('div[wire\\:snapshot*=\'"name":"product"\']')
        if not cards:
            if page == 1:
                print(f"  [{cat_name}] no product cards found (selector may need an update)")
            break

        page_ids = [card_id(c) for c in cards]
        # keep going while the page still has product cards (a page full of products already seen
        # in another category must NOT stop the category); stop if the site repeats the same page
        if page_ids == last_ids:
            break
        last_ids = page_ids

        new_on_page = 0
        for card, prod_id in zip(cards, page_ids):
            if not prod_id or prod_id in seen_ids:
                continue
            seen_ids.add(prod_id)
            new_on_page += 1
            products.append(build_item(session, card, prod_id, cat_name, prev, ts))

        print(f"  [{cat_name}] page {page}: +{new_on_page}")
        page += 1
    return products


def quick_new(session, prev, ts):
    """Quick mode: read the newest products shown on the dashboard and return the ones we do not know yet."""
    soup = BeautifulSoup(get(session, f"{BASE_URL}/dashboard").text, "html.parser")
    out = []
    for card in soup.select('div[wire\\:snapshot*=\'"name":"product"\']'):
        pid = card_id(card)
        if pid and pid not in prev:
            out.append(build_item(session, card, pid, "New", prev, ts, force_details=True))
    return out


# ---------------------------------------------------------------- change tracking
def event(ts, typ, p, detail=""):
    return {"t": ts, "type": typ, "id": p["id"], "title": p.get("title", ""), "detail": detail}


def merge(old, scraped, ts):
    prev = {p["id"]: p for p in old}
    first_run = not prev
    events, out, seen = [], [], set()

    for s in scraped:
        seen.add(s["id"])
        o = prev.get(s["id"])
        if not o:
            s["first_seen"] = EPOCH if first_run else ts
            if not first_run:
                events.append(event(ts, "new", s, f"{s.get('base_price_dzd')} DZD"))
        else:
            s["first_seen"] = o.get("first_seen") or EPOCH
            if o.get("removed"):
                events.append(event(ts, "relisted", s, "Back on Sawa9ly"))
            else:
                if o.get("in_stock") and not s["in_stock"]:
                    events.append(event(ts, "out_of_stock", s))
                elif not o.get("in_stock") and s["in_stock"]:
                    events.append(event(ts, "back_in_stock", s))
                ob, nb = o.get("base_price_dzd"), s.get("base_price_dzd")
                if ob and nb and ob != nb:
                    events.append(event(ts, "price_up" if nb > ob else "price_down", s, f"{ob} → {nb} DZD"))
        s["last_seen"] = ts
        s["missed"] = 0
        out.append(s)

    for pid, o in prev.items():
        if pid in seen:
            continue
        if not o.get("removed"):
            if int(o.get("missed") or 0) < 1:
                out.append(dict(o, missed=1))  # first miss: keep it, only remove if missing in two full scans in a row
                continue
            o = dict(o, removed=True, in_stock=False, removed_at=ts, missed=2)
            events.append(event(ts, "removed", o, "No longer listed on Sawa9ly"))
            out.append(o)
        elif parse_ts(o.get("removed_at", ts)) > datetime.now(timezone.utc) - timedelta(days=REMOVED_KEEP_DAYS):
            out.append(o)
    out.sort(key=lambda p: p["id"], reverse=True)
    return out, events


# ---------------------------------------------------------------- share pages / seo
def fetch_supplier_products(cfg):
    """Public (anon) read of approved suppliers' products, used for share pages."""
    sbc = cfg.get("supabase") or {}
    if not (sbc.get("url") and sbc.get("anon_key")):
        return []
    try:
        r = requests.get(
            sbc["url"].rstrip("/") + "/rest/v1/sp_products?select=id,title,description,price,images,in_stock,created_at,suppliers(store_name)&order=created_at.desc&limit=1000",
            headers={"apikey": sbc["anon_key"], "Authorization": "Bearer " + sbc["anon_key"]},
            timeout=30,
        )
        r.raise_for_status()
        return r.json()
    except Exception as e:
        print("Supplier products fetch failed:", e)
        return []


def write_pages(products, cfg, ov):
    """Static share pages: social networks read the photo + price from them, people get sent to the landing page."""
    site = site_url(cfg)
    PAGES.mkdir(parents=True, exist_ok=True)
    store = html.escape(cfg.get("store_name", "Store"))
    entries = []  # (page id, title, price, description, absolute image)
    for p in products:
        if p.get("removed") or (ov.get(str(p["id"])) or {}).get("hidden"):
            continue
        title = ((ov.get(str(p["id"])) or {}).get("title") or p.get("title") or "Product").strip()
        img = f"{site}/shop/{p['image']}" if p.get("image") and site else ""
        entries.append((str(p["id"]), title, price_of(p, cfg, ov), (p.get("description") or ""), img))
    for sp in fetch_supplier_products(cfg):
        imgs = sp.get("images") or []
        entries.append((sp["id"], sp.get("title", "Product"), sp.get("price"), sp.get("description") or "", imgs[0] if imgs else ""))

    keep = set()
    for pid, title, price, desc, img in entries:
        keep.add(f"{pid}.html")
        t = html.escape(title)
        price_txt = f"{price:,} DZD".replace(",", " ") if price else ""
        d = desc.strip().replace("\n", " ")[:140]
        blurb = html.escape(f"{price_txt} · {store} · Delivery all over Algeria, cash on delivery. {d}".strip(" ·"))
        url = f"{site}/shop/p/{pid}.html" if site else ""
        page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{t} — {store}</title>
<meta name="description" content="{blurb}">
<meta property="og:type" content="product">
<meta property="og:title" content="{t}">
<meta property="og:description" content="{blurb}">
<meta property="og:image" content="{html.escape(img)}">
<meta property="og:url" content="{url}">
<meta name="twitter:card" content="summary_large_image">
<style>body{{background:#0c0c0c;color:#fff;font-family:system-ui;display:grid;place-items:center;min-height:100vh}}a{{color:#ffe600}}</style>
<script>var q=location.search.replace(/^\\?/,'');location.replace('../../product.html?id={pid}'+(q?'&'+q:''));</script>
</head><body><p>Opening <a href="../../product.html?id={pid}">{t}</a>…</p></body></html>
"""
        (PAGES / f"{pid}.html").write_text(page, encoding="utf-8")
    for f in PAGES.glob("*.html"):
        if f.name not in keep:
            f.unlink()

    if site:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        urls = [f"{site}/"] + [f"{site}/product.html?id={n[:-5]}" for n in sorted(keep)]
        body = "\n".join(f"  <url><loc>{u}</loc><lastmod>{today}</lastmod></url>" for u in urls)
        (ROOT / "sitemap.xml").write_text(
            f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{body}\n</urlset>\n',
            encoding="utf-8",
        )
        (ROOT / "robots.txt").write_text(
            f"User-agent: *\nAllow: /\nDisallow: /admin.html\nDisallow: /supplier.html\nSitemap: {site}/sitemap.xml\n", encoding="utf-8"
        )


# ---------------------------------------------------------------- main
def main():
    SHOP.mkdir(exist_ok=True)
    IMAGES.mkdir(parents=True, exist_ok=True)
    cfg = load_cfg()
    ov = load_json(F_OV, {})
    old = load_json(F_PRODUCTS, [])

    if PAGES_ONLY:
        write_pages(old, cfg, ov)
        print(f"Rebuilt share pages for {len(old)} products")
        return

    email = os.environ["SAWA9LY_EMAIL"].strip()
    password = os.environ["SAWA9LY_PASSWORD"]
    ts = now()
    prev = {p["id"]: p for p in old}

    with requests.Session() as s:
        s.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
            "Accept-Language": "ar,fr;q=0.9,en;q=0.8",
        })
        if not login(s, email, password):
            raise RuntimeError("Login failed on GitHub runner.")
        if QUICK:
            fresh = quick_new(s, prev, ts)
            if not fresh:
                print("Quick check: nothing new.")
                return
            for p in fresh:
                p["first_seen"] = ts
                p["last_seen"] = ts
                p["missed"] = 0
            products = fresh + old
            events = [event(ts, "new", p, f"{p.get('base_price_dzd')} DZD") for p in fresh]
            save_json(F_CHANGES, (events + load_json(F_CHANGES, []))[:MAX_EVENTS])
            save_json(F_PRODUCTS, sorted(products, key=lambda p: p["id"], reverse=True))
            write_pages(products, cfg, ov)
            print(f"Quick check: {len(fresh)} new product(s):", [p["title"][:40] for p in fresh])
            return
        cats = discover_categories(s)
        print("Categories:", cats)

        scraped, seen = [], set()
        for cid, name in cats.items():
            print(f"Scraping {name} (#{cid})")
            scraped.extend(scrape_category(s, cid, name, seen, prev, ts))

    active_prev = [p for p in old if not p.get("removed")]
    if not scraped:
        raise RuntimeError("Scraper found 0 products - keeping the old catalog untouched.")
    if len(active_prev) >= 10 and len(scraped) < 0.5 * len(active_prev):
        raise RuntimeError(
            f"Only {len(scraped)} products found vs {len(active_prev)} before - looks like a scrape problem, catalog untouched."
        )

    products, events = merge(old, scraped, ts)

    used = {Path(p).name for prod in products for p in (prod.get("gallery") or []) if p}
    for f in IMAGES.iterdir():
        if f.is_file() and f.name not in used:
            f.unlink()
        elif f.is_file():
            shrink_file(f)  # also fixes photos downloaded by older versions

    changes = events + load_json(F_CHANGES, [])
    save_json(F_CHANGES, changes[:MAX_EVENTS])
    save_json(F_PRODUCTS, products)

    active = [p for p in products if not p.get("removed")]
    counts = {}
    for e in events:
        counts[e["type"]] = counts.get(e["type"], 0) + 1
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    run = os.environ.get("GITHUB_RUN_ID", "")
    save_json(F_META, {
        "last_sync": ts,
        "total": len(products),
        "active": len(active),
        "in_stock": sum(1 for p in active if p.get("in_stock")),
        "out_of_stock": sum(1 for p in active if not p.get("in_stock")),
        "removed": sum(1 for p in products if p.get("removed")),
        "last_events": counts,
        "run_url": f"https://github.com/{repo}/actions/runs/{run}" if repo and run else "",
    })
    write_pages(products, cfg, ov)
    print(f"Synced {len(active)} active products. Events: {counts or 'none'}")


if __name__ == "__main__":
    main()
