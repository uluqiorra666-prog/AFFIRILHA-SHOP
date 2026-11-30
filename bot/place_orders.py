#!/usr/bin/env python3
"""
Places AFFIRILHA customer orders (Sawa9ly products only) on Sawa9ly.

DRY RUN (default, LIVE=0): walks the whole Sawa9ly flow with FAKE customer data,
  never presses the final confirm button, and saves screenshots + a list of the
  form fields it found into ./debug (uploaded as a workflow artifact). Use this to
  verify / calibrate the bot without placing anything.

LIVE (LIVE=1): reads pending Sawa9ly items from Supabase, validates them, places
  each order through a real browser, and records the result.

Safety rules (always on in LIVE):
- kill switch  - settings.auto_place must be true (dashboard toggle)
- daily cap    - settings.daily_cap orders per day
- price check  - unit_price must be >= Sawa9ly cost (blocks tampered / underpriced orders)
- stock check  - product must be in stock and not removed in the catalog
- never retries an order once the final button was pressed (no double orders);
    it is marked "failed" for a human to check in the dashboard.
No customer data is ever printed to the logs or saved to artifacts.
"""
import os
import re
import sys
import json
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

BASE = "https://sawa9ly.app"
ROOT = Path(__file__).resolve().parent.parent
DEBUG = ROOT / "debug"
LIVE = os.environ.get("LIVE") == "1"
SB_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SB_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")
EMAIL = os.environ.get("SAWA9LY_EMAIL", "").strip()
PASSWORD = os.environ.get("SAWA9LY_PASSWORD", "")
MAX_ORDERS_PER_RUN = 10
MAX_ATTEMPTS = 3

RX = {
    "name": r"(full.?name|first.?name|customer|client|\bname\b|\bnom\b|الاسم|اسم)",
    "phone": r"(phone|mobile|\btel\b|t[ée]l[ée]phone|whatsapp|هاتف|الهاتف|رقم)",
    "wilaya": r"(wilaya|state|province|region|ولاية|الولاية)",
    "commune": r"(commune|city|ville|baladiya|بلدية|البلدية|مدينة)",
    "address": r"(address|adresse|street|rue|location|عنوان|العنوان)",
    "note": r"(note|comment|remarque|message|ملاحظ)",
}
ADD_RX = re.compile(r"(add to cart|ajouter|panier|أضف|اضف|اضافة|إضافة|cart)", re.I)
NEXT_STEP_RX = re.compile(r"(استمرار|continuer|next|suivant)", re.I)
SUBMIT_RX = re.compile(r"(confirm|place order|order now|commander|valider|passer|finaliser|checkout|تأكيد|إتمام|اتمام|اطلب|طلب|إرسال|ارسال)", re.I)
OK_RX = re.compile(r"(thank|merci|شكرا|success|réussi|succ[eè]s|تم (ال)?(تسجيل|إرسال|ارسال|إنشاء|انشاء|طلب)|order (placed|received|confirmed)|commande (confirm|re[cç]u|pass))", re.I)


# ------------------------------------------------------------ supabase (service role)
def sb(method, path, body=None, prefer=None):
    h = {"apikey": SB_KEY, "Authorization": "Bearer " + SB_KEY, "Content-Type": "application/json"}
    if prefer:
        h["Prefer"] = prefer
    r = requests.request(method, SB_URL + "/rest/v1/" + path, headers=h, data=json.dumps(body) if body is not None else None, timeout=30)
    if not r.ok:
        raise RuntimeError(f"Supabase {method} {path.split('?')[0]} -> {r.status_code}")
    return r.json() if r.text else None


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9 ]", " ", s).strip()


# ------------------------------------------------------------ browser helpers
class PlaceError(Exception):
    def __init__(self, msg, submitted=False):
        super().__init__(msg)
        self.submitted = submitted


def field_info(el):
    attrs = " ".join((el.get_attribute(a) or "") for a in ("name", "id", "placeholder", "aria-label", "type", "wire:model", "wire:model.defer", "wire:model.live", "wire:model.blur"))
    try:
        label = el.evaluate("e=>{const l=(e.labels&&e.labels[0])||e.closest('label')||(e.id&&document.querySelector('label[for=\"'+e.id+'\"]'));return l?l.innerText:''}")
    except Exception:
        label = ""
    return (attrs + " " + (label or "")).lower()


def visible_fields(page):
    out = []
    for el in page.locator("input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=submit]),textarea,select").all():
        try:
            if el.is_visible() and el.is_enabled():
                out.append((el, field_info(el), el.evaluate("e=>e.tagName.toLowerCase()"), (el.get_attribute("type") or "").lower()))
        except Exception:
            pass
    return out


def pick_option(el, wanted_code, wanted_name):
    opts = el.evaluate("e=>[...e.options].map(o=>[o.value,o.text])")
    wn = norm(wanted_name)
    best = None
    for val, text in opts:
        t = norm(text)
        if wn and (wn == t or wn in t or t in wn) and t:
            best = val
            break
    if best is None:
        for val, text in opts:
            if re.match(rf"^0*{int(wanted_code)}\b", norm(text)) or val.lstrip("0") == str(int(wanted_code)):
                best = val
                break
    if best is None:
        raise PlaceError("wilaya option not found")
    el.select_option(best)


def fill_form(page, cust, log):
    """Match visible fields by name/placeholder/label. Returns the set of roles filled."""
    filled, used = set(), set()
    fields = visible_fields(page)
    log["fields"] = [{"tag": t, "type": ty, "hint": info.strip()[:120]} for _, info, t, ty in fields]
    code = re.match(r"\s*(\d+)", cust["wilaya"]).group(1) if re.match(r"\s*(\d+)", cust["wilaya"]) else "0"
    wname = re.sub(r"^\s*\d+\s*[-–:.]?\s*", "", cust["wilaya"])
    for role in ("wilaya", "name", "phone", "address", "commune", "note"):
        fields = visible_fields(page) if role == "commune" else fields
        for i, (el, info, tag, ty) in enumerate(fields):
            if i in used or not re.search(RX[role], info, re.I):
                continue
            if role == "wilaya" and tag != "select":
                continue
            if role == "name" and (ty in ("tel", "email", "password") or re.search(RX["address"] + "|" + RX["phone"], info, re.I)):
                continue
            if role == "phone" and ty not in ("tel", "text", "number", ""):
                continue
            try:
                if role == "wilaya":
                    pick_option(el, code, wname)
                    page.wait_for_timeout(1200)
                elif role == "commune" and tag == "select":
                    opts = el.evaluate("e=>[...e.options].filter(o=>o.value).map(o=>o.value)")
                    if opts:
                        el.select_option(opts[0])
                        filled.add(role)
                    used.add(i)
                    break
                elif role == "commune":
                    el.fill(cust["address"][:60])
                else:
                    el.fill({"name": cust["name"], "phone": cust["phone"], "address": cust["address"], "note": cust["note"]}[role])
                used.add(i)
                filled.add(role)
                break
            except PlaceError:
                raise
            except Exception:
                continue
    return filled


def shot(page, name, log):
    if LIVE:
        return  # never store pages that contain customer data
    DEBUG.mkdir(exist_ok=True)
    try:
        page.screenshot(path=str(DEBUG / f"{name}.png"), full_page=True)
        (DEBUG / f"{name}.html").write_text(page.content(), encoding="utf-8")
    except Exception:
        pass
    log.setdefault("steps", []).append({"step": name, "url": page.url})


def login(page, log):
    page.goto(f"{BASE}/login", wait_until="domcontentloaded")
    page.fill('input[type="email"], input[name="email"]', EMAIL)
    page.fill('input[type="password"], input[name="password"]', PASSWORD)
    page.click('button[type="submit"]')
    page.wait_for_load_state("networkidle", timeout=20000)
    if "/login" in page.url:
        raise PlaceError("Sawa9ly login failed")
    shot(page, "01_logged_in", log)


def add_to_cart(page, prod_id, qty, log):
    page.goto(f"{BASE}/product/{prod_id}", wait_until="networkidle")
    shot(page, f"02_product_{prod_id}", log)
    btn = None
    for sel in ('button[wire\\:click*="addToCart"]', 'button[wire\\:click\\.prevent*="addToCart"]'):
        loc = page.locator(sel).first
        if loc.count() and loc.is_visible():
            btn = loc
            break
    if btn is None:
        loc = page.get_by_role("button", name=ADD_RX).first
        if loc.count():
            btn = loc
    if btn is None:
        raise PlaceError(f"add-to-cart button not found for product {prod_id}")
    q = page.locator('input[type="number"]').first
    if qty > 1 and q.count() and q.is_visible():
        q.fill(str(qty))
        btn.click()
        page.wait_for_timeout(1200)
    else:
        for _ in range(qty):
            btn.click()
            page.wait_for_timeout(1200)
    shot(page, f"03_after_add_{prod_id}", log)


def go_checkout(page, log):
    if not re.search(r"/(panier|cart|checkout)(/|$)", page.url):
        for sel in ('a[href*="/panier"]', 'a[href*="/cart"]', 'a[href*="/checkout"]'):
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                try:
                    loc.click(timeout=4000)
                    page.wait_for_load_state("networkidle", timeout=15000)
                    break
                except Exception:
                    continue
        else:
            for path in ("/panier", "/checkout", "/cart"):
                page.goto(BASE + path, wait_until="networkidle")
                if page.url.rstrip("/").endswith(path):
                    break
    shot(page, "04_cart_or_checkout", log)

    if not [f for f in visible_fields(page) if re.search(RX["phone"], f[1], re.I)]:
        step_btn = page.locator('button[wire\\:click*="next_step"]').first
        if not step_btn.count():
            step_btn = page.get_by_role("button", name=NEXT_STEP_RX).first
        if step_btn.count() and step_btn.is_visible():
            step_btn.click()
            page.wait_for_timeout(1500)
            try:
                page.locator('input[wire\\:model*="phone"], input[wire\\:model*="name"], input[wire\\:model*="adresse"]').first.wait_for(state="visible", timeout=10000)
            except Exception:
                pass
            shot(page, "05_checkout_form", log)
        else:
            nxt = page.get_by_role("button", name=SUBMIT_RX).first
            if not nxt.count():
                nxt = page.locator('main a[href*="checkout"], main a[href*="panier"], main a[href*="cart"]').first
            if nxt.count() and nxt.is_visible():
                nxt.click()
                page.wait_for_load_state("networkidle", timeout=15000)
                shot(page, "05_checkout_form", log)


def place_one(page, items, cust, log):
    """Returns external ref (str). Raises PlaceError(submitted=bool)."""
    for it in items:
        add_to_cart(page, it["product_ref"], it["qty"], log)
    go_checkout(page, log)
    filled = fill_form(page, cust, log)
    log["filled"] = sorted(filled)
    shot(page, "06_form_filled", log)
    if not {"name", "phone"} <= filled or not ({"address", "commune"} & filled):
        raise PlaceError("could not find the required checkout fields (" + ",".join(sorted(filled)) + ")")
    if not LIVE:
        return "DRY-RUN"
    btn = page.get_by_role("button", name=SUBMIT_RX).last
    if not btn.count():
        raise PlaceError("final confirm button not found")
    btn.click()
    try:
        page.wait_for_load_state("networkidle", timeout=20000)
    except Exception:
        pass
    page.wait_for_timeout(1500)
    text = page.inner_text("body")
    ok = bool(OK_RX.search(text)) or bool(re.search(r"(success|thank|confirm|order)", page.url, re.I))
    ref = re.search(r"(?:#|n[°o]\s*|num[eé]ro\s*|order\s*(?:id|number|no)?\s*[:#]?\s*)(\d{3,})", text, re.I)
    if not ok:
        raise PlaceError("submitted but success page not recognised - CHECK ON SAWA9LY BEFORE RETRYING", submitted=True)
    return ref.group(1) if ref else "ok"


# ------------------------------------------------------------ dry run
def dry_run():
    catalog = json.loads((ROOT / "shop" / "products.json").read_text(encoding="utf-8"))
    cand = [p for p in catalog if p.get("in_stock") and not p.get("removed")]
    if not cand:
        print("No in-stock product in the catalog to test with.")
        return
    prod = cand[0]
    cust = {"name": "Test Client", "phone": "0550000000", "wilaya": "16 - Alger", "address": "Rue Test 1", "note": "dry run"}
    log = {"mode": "dry-run", "product": prod["id"]}
    with sync_playwright() as pw:
        br = pw.chromium.launch()
        page = br.new_context(viewport={"width": 1280, "height": 900}).new_page()
        try:
            login(page, log)
            place_one(page, [{"product_ref": prod["id"], "qty": 1}], cust, log)
            log["result"] = "reached the final step without pressing confirm"
        except Exception as e:
            log["result"] = f"stopped: {e}"
            shot(page, "99_stopped", log)
        br.close()
    DEBUG.mkdir(exist_ok=True)
    (DEBUG / "report.json").write_text(json.dumps(log, indent=2, ensure_ascii=False), encoding="utf-8")
    print("DRY RUN:", log.get("result"), "| fields found:", len(log.get("fields", [])), "| filled:", log.get("filled"))


# ------------------------------------------------------------ live
def main():
    if not LIVE:
        dry_run()
        return
    if not (SB_URL and SB_KEY):
        raise SystemExit("SUPABASE_URL / SUPABASE_SERVICE_KEY missing")
    settings = {r["key"]: r["value"] for r in sb("GET", "settings?select=key,value")}
    if settings.get("auto_place") is not True:
        print("auto_place is OFF (kill switch) - nothing to do")
        return
    cap = int(settings.get("daily_cap") or 30)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00Z")
    done_today = len(sb("GET", f"order_items?source=eq.sawa9ly&fulfil_status=eq.placed&updated_at=gte.{today}&select=id"))
    room = max(0, cap - done_today)
    pend = sb("GET", "order_items?source=eq.sawa9ly&fulfil_status=eq.pending&select=*,orders(*)&order=id.asc&limit=60")
    if not pend:
        print("no pending orders")
        return
    catalog = {p["id"]: p for p in json.loads((ROOT / "shop" / "products.json").read_text(encoding="utf-8"))}
    groups = {}
    for it in pend:
        groups.setdefault(it["order_id"], []).append(it)
    print(f"{len(groups)} order(s) waiting, daily room {room}")

    with sync_playwright() as pw:
        br = pw.chromium.launch()
        page = br.new_context(viewport={"width": 1280, "height": 900}).new_page()
        log = {}
        logged_in = False
        handled = 0
        for oid, items in groups.items():
            if handled >= MAX_ORDERS_PER_RUN or handled >= room:
                print("limit reached, rest stays pending")
                break
            order = items[0]["orders"]
            ids = [i["id"] for i in items]
            # claim (prevents double processing)
            claimed = sb("PATCH", f"order_items?id=in.({','.join(map(str, ids))})&fulfil_status=eq.pending",
                         {"fulfil_status": "placing", "updated_at": now()}, prefer="return=representation")
            if len(claimed) != len(items):
                continue
            # validate every item
            problem = None
            for it in items:
                p = catalog.get(int(it["product_ref"])) if it["product_ref"].isdigit() else None
                if not p or p.get("removed"):
                    problem = "product no longer on Sawa9ly"
                elif not p.get("in_stock"):
                    problem = "out of stock on Sawa9ly"
                elif p.get("base_price_dzd") and it["unit_price"] < p["base_price_dzd"]:
                    problem = "price below Sawa9ly cost"
                else:
                    sb("PATCH", f"order_items?id=eq.{it['id']}", {"base_cost": p.get("base_price_dzd")})
                if problem:
                    break
            if problem:
                sb("PATCH", f"order_items?id=in.({','.join(map(str, ids))})", {"fulfil_status": "failed", "error": problem, "updated_at": now()})
                print(f"order #{oid}: rejected ({problem})")
                continue
            try:
                if not logged_in:
                    login(page, log)
                    logged_in = True
                cust = {"name": order["customer_name"], "phone": order["phone"], "wilaya": order["wilaya"], "address": order["address"], "note": order.get("note") or ""}
                ref = place_one(page, items, cust, log)
                sb("PATCH", f"order_items?id=in.({','.join(map(str, ids))})", {"fulfil_status": "placed", "external_ref": ref, "error": None, "updated_at": now()})
                print(f"order #{oid}: placed on Sawa9ly (ref {ref})")
            except PlaceError as e:
                if e.submitted:
                    sb("PATCH", f"order_items?id=in.({','.join(map(str, ids))})", {"fulfil_status": "failed", "error": str(e)[:300], "updated_at": now()})
                else:
                    att = max(i.get("attempts") or 0 for i in items) + 1
                    st = "failed" if att >= MAX_ATTEMPTS else "pending"
                    sb("PATCH", f"order_items?id=in.({','.join(map(str, ids))})", {"fulfil_status": st, "attempts": att, "error": str(e)[:300], "updated_at": now()})
                print(f"order #{oid}: {'FAILED' if e.submitted else 'retry later'} - {e}")
            except Exception as e:
                sb("PATCH", f"order_items?id=in.({','.join(map(str, ids))})", {"fulfil_status": "failed", "error": ("unexpected: " + type(e).__name__)[:300], "updated_at": now()})
                print(f"order #{oid}: unexpected error {type(e).__name__}")
            handled += 1
            time.sleep(3)
        br.close()


if __name__ == "__main__":
    main()
