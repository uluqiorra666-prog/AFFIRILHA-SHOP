import os
import re
import json
from pathlib import Path
from urllib.parse import urlparse
import requests
from bs4 import BeautifulSoup

BASE_URL = "https://sawa9ly.app"
CATEGORY_URL = f"{BASE_URL}/category/1"
MARKUP_DZD = 500  # Change to 0 for no markup, or adjust as needed

ROOT_DIR = Path(__file__).resolve().parent.parent
SHOP_DIR = ROOT_DIR / "shop"
IMAGES_DIR = SHOP_DIR / "images"
OUTPUT_JSON = SHOP_DIR / "products.json"

EMAIL = os.environ["SAWA9LY_EMAIL"]
PASSWORD = os.environ["SAWA9LY_PASSWORD"]


def login(session: requests.Session) -> bool:
    resp = session.get(f"{BASE_URL}/login", timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    token_input = soup.find("input", {"name": "_token"})
    token = token_input["value"] if token_input and token_input.get("value") else None
    if not token:
        meta = soup.find("meta", {"name": "csrf-token"})
        token = meta["content"] if meta and meta.get("content") else None
    if not token:
        raise RuntimeError("Could not find CSRF _token on /login")

    post_resp = session.post(
        f"{BASE_URL}/login",
        data={
            "_token": token,
            "email": EMAIL,
            "password": PASSWORD,
            "remember": "on",
        },
        allow_redirects=True,
        timeout=20,
    )
    post_resp.raise_for_status()
    return "/login" not in post_resp.url and ("Achraf" in post_resp.text or "orders" in post_resp.text)


def parse_price_dzd(raw_text: str):
    digits = re.sub(r"[^\d]", "", raw_text or "")
    return int(digits) if digits else None


def download_image(session: requests.Session, img_url: str, prod_id: int):
    if not img_url:
        return None
    parsed = urlparse(img_url)
    ext = Path(parsed.path).suffix.lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
        ext = ".jpg"

    filename = f"{prod_id}{ext}"
    target_path = IMAGES_DIR / filename

    resp = session.get(img_url, timeout=25)
    resp.raise_for_status()
    target_path.write_bytes(resp.content)
    return f"images/{filename}"


def scrape_and_sync(session: requests.Session):
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    products = []
    seen_ids = set()
    page = 1

    while True:
        url = CATEGORY_URL if page == 1 else f"{CATEGORY_URL}?page={page}"
        resp = session.get(url, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        cards = soup.select('div[wire\\:snapshot*=\'"name":"product"\']')
        if not cards:
            break

        new_on_page = 0
        for card in cards:
            link = card.select_one('a[href*="/product/"]')
            href = link["href"] if link and link.get("href") else ""
            id_match = re.search(r"/product/(\d+)", href)
            prod_id = int(id_match.group(1)) if id_match else None

            if not prod_id or prod_id in seen_ids:
                continue
            seen_ids.add(prod_id)
            new_on_page += 1

            img = card.select_one("img")
            title_el = card.select_one("a span")
            price_el = card.select_one("div.text-center.font-bold")
            cart_btn = card.select_one('button[wire\\:click\\.prevent*="addToCart"]')

            raw_img_url = img["src"].strip() if img and img.get("src") else None
            local_img_rel = download_image(session, raw_img_url, prod_id)
            base_price = parse_price_dzd(price_el.get_text(" ", strip=True) if price_el else "")
            selling_price = (base_price + MARKUP_DZD) if base_price is not None else None

            products.append({
                "id": prod_id,
                "title": (title_el.get_text(strip=True) if title_el else (img.get("alt", "").strip() if img else "")),
                "base_price_dzd": base_price,
                "price_dzd": selling_price,
                "image": local_img_rel,
                "in_stock": cart_btn is not None,
            })

        if new_on_page == 0:
            break
        page += 1

    OUTPUT_JSON.write_text(json.dumps(products, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Synced {len(products)} products and images into {OUTPUT_JSON}")


if __name__ == "__main__":
    with requests.Session() as s:
        s.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept-Language": "ar,fr;q=0.9,en;q=0.8",
        })
        if not login(s):
            raise RuntimeError("Login failed on GitHub runner.")
        scrape_and_sync(s)
