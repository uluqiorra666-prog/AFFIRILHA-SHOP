"""
AFFIRILHA sync bot
Logs into Sawa9ly, discovers every category, scrapes every product (title, price,
stock, description, gallery), downloads images locally, applies your markup and
writes shop/products.json. Runs on GitHub Actions - nothing stays on your PC.
"""
import os
import re
import json
import time
from pathlib import Path
from urllib.parse import urlparse, urljoin

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://sawa9ly.app"
ROOT_DIR = Path(__file__).resolve().parent.parent
SHOP_DIR = ROOT_DIR / "shop"
IMAGES_DIR = SHOP_DIR / "images"
OUTPUT_JSON = SHOP_DIR / "products.json"
CONFIG_JSON = SHOP_DIR / "config.json"

EMAIL = os.environ["SAWA9LY_EMAIL"].strip()
PASSWORD = os.environ["SAWA9LY_PASSWORD"]

MAX_PAGES_PER_CATEGORY = 50
MAX_GALLERY_IMAGES = 4
FETCH_DETAILS = True  # open each product page for description + gallery
DELAY = 0.3  # seconds between requests, be polite


def load_config():
    cfg = {"markup_flat": 500, "markup_percent": 0}
    if CONFIG_JSON.exists():
        try:
            cfg.update(json.loads(CONFIG_JSON.read_text(encoding="utf-8")))
        except Exception as e:
            print("config.json unreadable, using defaults:", e)
    return cfg


CFG = load_config()


def get(session, url, **kw):
    time.sleep(DELAY)
    resp = session.get(url, timeout=25, **kw)
    resp.raise_for_status()
    return resp


def login(session):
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
        data={"_token": token, "email": EMAIL, "password": PASSWORD, "remember": "on"},
        allow_redirects=True,
        timeout=25,
    )
    post.raise_for_status()
    test = session.get(f"{BASE_URL}/category/1", allow_redirects=False, timeout=25)
    return test.status_code == 200 and "/login" not in test.headers.get("Location", "")


def parse_price(text):
    digits = re.sub(r"[^\d]", "", text or "")
    return int(digits) if digits else None


def sell_price(base):
    if base is None:
        return None
    price = base * (1 + CFG.get("markup_percent", 0) / 100) + CFG.get("markup_flat", 0)
    return int(round(price / 50.0) * 50)  # round to nearest 50 DZD


def discover_categories(session):
    """Find all category links on the home page; fall back to category/1."""
    cats = {}
    try:
        soup = BeautifulSoup(get(session, BASE_URL).text, "html.parser")
        for a in soup.select('a[href*="/category/"]'):
            m = re.search(r"/category/(\d+)", a.get("href", ""))
            if m:
                name = a.get_text(" ", strip=True)
                cid = int(m.group(1))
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
    target = IMAGES_DIR / filename
    if target.exists() and target.stat().st_size > 0:
        return f"images/{filename}"  # already downloaded, skip
    try:
        resp = session.get(img_url, timeout=25)
        resp.raise_for_status()
        target.write_bytes(resp.content)
        return f"images/{filename}"
    except Exception as e:
        print(f"  image failed {img_url}: {e}")
        return None


def product_details(session, prod_id):
    """Best effort: description + extra gallery image URLs from the product page."""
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


def scrape_category(session, cid, cat_name, seen_ids):
    products = []
    page = 1
    while page <= MAX_PAGES_PER_CATEGORY:
        url = f"{BASE_URL}/category/{cid}" + ("" if page == 1 else f"?page={page}")
        try:
            soup = BeautifulSoup(get(session, url).text, "html.parser")
        except Exception as e:
            print(f"  page failed {url}: {e}")
            break

        cards = soup.select('div[wire\\:snapshot*=\'"name":"product"\']')
        if not cards:
            break

        new_on_page = 0
        for card in cards:
            link = card.select_one('a[href*="/product/"]')
            href = link.get("href", "") if link else ""
            m = re.search(r"/product/(\d+)", href)
            prod_id = int(m.group(1)) if m else None
            if not prod_id or prod_id in seen_ids:
                continue
            seen_ids.add(prod_id)
            new_on_page += 1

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
                "price_dzd": sell_price(base),
                "image": local_main,
                "gallery": [local_main] if local_main else [],
                "description": "",
                "in_stock": cart_btn is not None,
                "source_url": f"{BASE_URL}/product/{prod_id}",
            }

            if FETCH_DETAILS:
                det = product_details(session, prod_id)
                item["description"] = det["description"]
                extra = [u for u in det["gallery"] if u and u != main_src][: MAX_GALLERY_IMAGES - 1]
                for i, u in enumerate(extra, start=1):
                    p = download_image(session, u, f"{prod_id}_{i}")
                    if p:
                        item["gallery"].append(p)

            products.append(item)

        print(f"  [{cat_name}] page {page}: +{new_on_page}")
        if new_on_page == 0:
            break
        page += 1
    return products


def main():
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    with requests.Session() as s:
        s.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
            "Accept-Language": "ar,fr;q=0.9,en;q=0.8",
        })
        if not login(s):
            raise RuntimeError("Login failed on GitHub runner.")

        cats = discover_categories(s)
        print("Categories:", cats)

        all_products, seen = [], set()
        for cid, name in cats.items():
            print(f"Scraping {name} (#{cid})")
            all_products.extend(scrape_category(s, cid, name, seen))

    if not all_products:
        raise RuntimeError("Scraper found 0 products - keeping the old catalog untouched.")

    # remove images no longer used
    used = {Path(p).name for prod in all_products for p in prod["gallery"] if p}
    for f in IMAGES_DIR.iterdir():
        if f.is_file() and f.name not in used:
            f.unlink()

    OUTPUT_JSON.write_text(json.dumps(all_products, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Synced {len(all_products)} products into {OUTPUT_JSON}")


if __name__ == "__main__":
    main()
