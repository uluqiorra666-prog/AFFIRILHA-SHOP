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
- price check  - unit_price must be >= Sawa9ly cost + 5% (blocks tampered / underpriced orders)
- stock check  - product must be in stock and not removed in the catalog
- never retries an order once the final button was pressed (no double orders);
    it is marked "failed" for a human to check in the dashboard.
No customer data is ever printed to the logs or saved to artifacts.
"""
import os
import re
from urllib.parse import urlparse
import sys
import json
import math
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
MIN_COMMISSION = 1.05  # Sawa9ly: minimum commission 5% above the Sawa9ly price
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
    def __init__(self, msg, submitted=False, final=False):
        super().__init__(msg)
        self.submitted = submitted
        self.final = final  # True = do not retry, a human must look (nothing was ordered)


def field_info(el):
    try:
        attrs = el.evaluate("e=>[...e.attributes].filter(a=>!['class','style'].includes(a.name)).map(a=>a.name+' '+a.value).join(' ')")
    except Exception:
        attrs = ""
    try:
        label = el.evaluate("e=>{const l=(e.labels&&e.labels[0])||e.closest('label')||(e.id&&document.querySelector('label[for=\"'+e.id+'\"]'));return l?l.innerText:''}")
    except Exception:
        label = ""
    return (attrs + " " + (label or "")).lower()


NOISE_RX = re.compile(r"(free_commission|products_quantity|wire:model\S* search\b|name q\b)", re.I)


def visible_fields(page):
    out = []
    for el in page.locator("input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=submit]),textarea,select").all():
        try:
            if el.is_visible() and el.is_enabled():
                info = field_info(el)
                if NOISE_RX.search(info):
                    continue  # search box / cart price / cart quantity are not checkout fields
                out.append((el, info, el.evaluate("e=>e.tagName.toLowerCase()"), (el.get_attribute("type") or "").lower()))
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


def local_phone(p):
    """Sawa9ly wants an Algerian number like 0557982235 (no +213 / 00213 prefix, no spaces)."""
    d = re.sub(r"\D", "", p or "")
    if d.startswith("00213"):
        d = d[5:]
    elif d.startswith("213"):
        d = d[3:]
    if len(d) == 9:
        d = "0" + d
    return d


def order_ref_near(body, phone, name):
    """Sawa9ly order list: the reference (e.g. #SW885732) sits at the top of each order card, above the customer's phone."""
    flat = re.sub(r"[\u200e\u200f\u202a-\u202e]", "", body)
    refs = [(m.start(), m.group(1)) for m in re.finditer(r"#\s*([A-Z]{1,3}\d{4,}|\d{4,})", flat)]
    refs += [(m.start(), m.group(1)) for m in re.finditer(r"([A-Z]{2}\d{4,})\s*#", flat)]
    refs.sort()
    pos = flat.find(phone) if phone else -1
    if pos < 0 and name:
        pos = flat.lower().find(name.lower())
    if pos < 0 or not refs:
        return None
    before = [r for p, r in refs if p <= pos]
    return before[-1] if before else refs[0][1]


def form_errors(page):
    """Visible validation messages of the Sawa9ly form (no customer values), for the error report."""
    try:
        msgs = page.evaluate("""() => [...document.querySelectorAll('[data-validation-error], .text-danger-600, .text-red-500, .text-red-600, .invalid-feedback, [role=alert]')]
            .map(e => (e.innerText || '').trim()).filter(t => t && t.length < 160)""")
    except Exception:
        msgs = []
    out, seen = [], set()
    for m in msgs:
        m = re.sub(r"\d{4,}", "#", m)
        if m not in seen:
            seen.add(m)
            out.append(m)
    return " | ".join(out)[:300]


def match_commune(opts, wanted):
    """Exact name first (ignoring case/accents/spaces); no fuzzy guessing - a wrong commune means a wrong delivery."""
    def k(x):
        x = unicodedata.normalize("NFKD", x or "").casefold()
        x = "".join(ch for ch in x if not unicodedata.combining(ch))
        return re.sub(r"[\s\-_'\u2019.]+", " ", x).strip()
    w = k(wanted)
    hits = [v for v, t in opts if k(t) == w]
    return hits[0] if len(hits) == 1 else None


def fill_form(page, cust, log):
    """Sawa9ly checkout (Filament form): #full_name #phone #adresse #wilaya_id #commune_id textarea(note)."""
    filled = set()
    wil_txt, _, commune = cust["wilaya"].partition("|")
    commune = commune.strip()
    if not commune:
        raise PlaceError("NEEDS REVIEW: this order has no commune (nothing was ordered)", final=True)
    code = re.match(r"\s*(\d+)", wil_txt).group(1) if re.match(r"\s*(\d+)", wil_txt) else "0"
    wname = re.sub(r"^\s*\d+\s*[-–:.]?\s*", "", wil_txt).strip()
    for role, sel, val in (("name", "#full_name", cust["name"]), ("phone", "#phone", local_phone(cust["phone"])), ("address", "#adresse", cust["address"])):
        el = page.locator(sel).first
        if el.count():
            el.fill(val)
            el.blur()
            filled.add(role)
    w = page.locator("#wilaya_id").first
    if w.count():
        pick_option(w, code, wname)
        filled.add("wilaya")
        page.wait_for_timeout(2000)  # commune list reloads (Livewire)
    c = page.locator("#commune_id").first
    if c.count():
        pick = None
        for _ in range(10):
            opts = c.evaluate("e=>[...e.options].filter(o=>o.value).map(o=>[o.value,o.text.trim()])")
            if opts:
                pick = match_commune(opts, commune)
                break
            page.wait_for_timeout(700)
        if not pick:
            raise PlaceError("NEEDS REVIEW: commune '%s' not found in Sawa9ly's list (nothing was ordered)" % commune[:40], final=True)
        c.select_option(pick)
        filled.add("commune")
        page.wait_for_timeout(1500)
    n = page.locator("textarea").first
    if n.count() and cust.get("note"):
        try:
            n.fill(cust["note"][:200])
            n.blur()
            filled.add("note")
        except Exception:
            pass
    page.wait_for_timeout(1500)
    return filled


def describe_page(page, log, key):
    """Dry-run only (fake data): visible buttons + text lines, to calibrate the bot."""
    try:
        btns = page.evaluate("()=>[...document.querySelectorAll('button,a[role=button]')].filter(b=>b.offsetParent!==null).map(b=>({t:(b.innerText||'').trim().slice(0,40),w:b.getAttribute('wire:click')||''})).filter(x=>x.t||x.w)")
        txt = page.inner_text("main") if page.locator("main").count() else page.inner_text("body")
        lines = [l.strip() for l in txt.splitlines() if l.strip()]
        log.setdefault("pages", {})[key] = {"url": page.url, "buttons": btns[:40], "text": lines[:70]}
    except Exception:
        pass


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
    describe_page(page, log, name)


def login(page, log):
    if not EMAIL or not PASSWORD:
        raise PlaceError("Sawa9ly login failed: SAWA9LY_EMAIL / SAWA9LY_PASSWORD secrets are empty or missing in this repo", final=True)
    why = ""
    for attempt in range(1, 4):  # retry: another bot or a session reset can kick us out
        try:
            page.goto(f"{BASE}/login", wait_until="domcontentloaded")
            page.fill('input[type="email"], input[name="email"]', EMAIL)
            page.fill('input[type="password"], input[name="password"]', PASSWORD)
            page.click('button[type="submit"]')
            page.wait_for_load_state("networkidle", timeout=20000)
            if "/login" not in page.url:
                break
            why = "still on the login page (wrong email/password, or Sawa9ly asked for a check)"
        except Exception as e:
            why = type(e).__name__ + " at " + urlparse(page.url).path
        if attempt == 3:
            raise PlaceError("Sawa9ly login failed: " + why)
        page.wait_for_timeout(5000 * attempt)
    shot(page, "01_logged_in", log)


def wire(page, kind, value, tag="*", exact=True):
    """Find an element by its Livewire binding, ignoring modifiers (wire:click, wire:click.prevent, wire:model.live.debounce.500ms ...)."""
    cond = f".='{value}'" if exact else f"contains(., '{value}')"
    return page.locator(f"xpath=//{tag}[@*[starts-with(name(),'wire:{kind}')][{cond}]]")


def clear_cart_except(page, keep):
    """Remove every item from the Sawa9ly cart that is not in `keep` (stale items would end up in the order)."""
    page.goto(f"{BASE}/panier", wait_until="networkidle")
    for _ in range(40):
        ids = [int(x) for x in re.findall(r"removeFromCart\((\d+)\)", page.content())]
        extra = [i for i in ids if i not in keep]
        if not extra:
            return
        wire(page, "click", f"removeFromCart({extra[0]})", "button").first.click()
        page.wait_for_timeout(1500)
    raise PlaceError("could not empty the Sawa9ly cart")


def add_to_cart(page, prod_id, log):
    page.goto(f"{BASE}/product/{prod_id}", wait_until="networkidle")
    shot(page, f"02_product_{prod_id}", log)
    # the button turns into "remove from cart" once added -> never click it twice
    rem = wire(page, "click", "removeFromCart", "button").first
    if rem.count() and rem.is_visible():
        return
    add = wire(page, "click", "addToCart", "button").filter(has_text="أضف إلى السلة").first
    if not add.count():
        add = page.get_by_role("button", name=ADD_RX).first
    if not add.count():
        raise PlaceError(f"add-to-cart button not found for product {prod_id}")
    add.click()
    page.wait_for_timeout(2000)
    if not wire(page, "click", "removeFromCart", "button").count():
        raise PlaceError(f"product {prod_id} did not enter the cart")
    shot(page, f"03_after_add_{prod_id}", log)


def cart_to_form(page, items, log):
    """On /panier: set quantity + OUR selling price (free commission) per item, then press continue."""
    page.goto(f"{BASE}/panier", wait_until="networkidle")
    shot(page, "04_cart", log)
    for it in items:
        pid = it["product_ref"]
        q = wire(page, "model", f"products_quantity.{pid}", "input").first
        pr = wire(page, "model", f"free_commission_prices.{pid}", "input").first
        if not q.count() or not pr.count():
            raise PlaceError(f"cart fields not found for product {pid}")
        if int(it["qty"]) != 1:
            q.fill(str(int(it["qty"])))
            page.wait_for_timeout(1500)
        pr.fill(str(int(it["unit_price"])))
        pr.blur()
        page.wait_for_timeout(1800)
    shot(page, "05_cart_priced", log)
    nxt = wire(page, "click", "next_step", "button").first
    if not nxt.count():
        nxt = page.get_by_role("button", name=NEXT_STEP_RX).first
    if not nxt.count():
        raise PlaceError("continue button not found in the cart")
    nxt.click()
    page.wait_for_timeout(2500)
    body = page.inner_text("body")
    try:
        page.wait_for_selector("#full_name", timeout=8000)
        on_form = True
    except Exception:
        on_form = False
    if not on_form:
        m = re.search(r"(خطأ[^\n]{0,90}|erreur[^\n]{0,90}|error[^\n]{0,90}|عمولة[^\n]{0,60}5[^\n]{0,60})", body, re.I)
        raise PlaceError("Sawa9ly rejected the cart: " + (m.group(0) if m else "checkout form did not open"))
    shot(page, "06_after_continue", log)


def read_fee(page):
    lines = [l.strip() for l in page.inner_text("body").splitlines() if l.strip()]
    for i, l in enumerate(lines):
        if "سعر التوصيل" in l:
            for nxt in [l] + lines[i + 1:i + 3]:
                m = re.search(r"([\d][\d,\s.]*)\s*دج", nxt)
                if m:
                    return int(re.sub(r"\D", "", m.group(1)))
    return None


def read_total_with_delivery(page):
    lines = [l.strip() for l in page.inner_text("body").splitlines() if l.strip()]
    for i, l in enumerate(lines):
        if "مع التوصيل" in l:
            for nxt in [l] + lines[i + 1:i + 3]:
                m = re.search(r"(\d[\d,\s.]*)\s*دج", nxt)
                if m:
                    return int(re.sub(r"\D", "", m.group(1)))
    return None


def check_fee(page, log):
    """Sawa9ly's own delivery fee is charged to the customer as it is. We never change our price for it.
    Only refuse when Sawa9ly shows no home-delivery fee at all (cannot be delivered/priced)."""
    fee = read_fee(page)
    log["sawa9ly_fee"] = fee
    log["sawa9ly_total"] = read_total_with_delivery(page)
    if fee is None:
        raise PlaceError("NEEDS REVIEW: Sawa9ly shows no home-delivery fee for this wilaya (nothing was ordered)", final=True)
    return fee


def place_one(page, items, cust, log):
    """Returns external ref (str). Raises PlaceError(submitted=bool)."""
    clear_cart_except(page, [])  # always start from an empty cart
    for it in items:
        add_to_cart(page, it["product_ref"], log)
    cart_to_form(page, items, log)
    filled = fill_form(page, cust, log)
    log["filled"] = sorted(filled)
    shot(page, "07_form_filled", log)
    if not {"name", "phone", "address", "wilaya", "commune"} <= filled:
        raise PlaceError("could not find the required checkout fields (" + ",".join(sorted(filled)) + ")")
    check_fee(page, log)
    if not LIVE:
        return "DRY-RUN"
    btn = wire(page, "click", "submit", "button").first
    if not btn.count():
        btn = page.get_by_role("button", name=SUBMIT_RX).last
    if not btn.count():
        raise PlaceError("final confirm button not found")
    btn.click()
    try:
        page.wait_for_load_state("networkidle", timeout=20000)
    except Exception:
        pass
    page.wait_for_timeout(2500)
    if page.locator("[data-validation-error]").count() and page.locator("#full_name").count():
        raise PlaceError("Sawa9ly form validation error: " + (form_errors(page) or "unknown") + " (nothing was ordered)")

    def redact(t):
        for v in (cust.get("name"), cust.get("phone"), local_phone(cust.get("phone")), cust.get("address"), cust.get("note")):
            if v and len(str(v)) > 2:
                t = re.sub(re.escape(str(v)), "#", t, flags=re.I)
        return re.sub(r"\d{6,}", "#", t)

    text = page.inner_text("body")
    ok = bool(OK_RX.search(text)) or "/panier" not in page.url
    ref = re.search(r"(?:#|n[\u00b0o]\s*|num[e\u00e9]ro\s*|order\s*(?:id|number|no)?\s*[:#]?\s*)([A-Z]{0,3}\d{4,})", text, re.I)
    ref = ref.group(1) if ref else None
    how = "page"
    after_path = urlparse(page.url).path
    after_text = redact(re.sub(chr(10), " | ", text))[:260]
    if not ok:
        # 1) the cart is consumed by a successful order
        try:
            page.goto(f"{BASE}/panier", wait_until="networkidle")
            if not re.search(r"removeFromCart\(\d+\)", page.content()):
                ok, how = True, "cart-empty"
        except Exception:
            pass
    if not ok or not ref:
        # 2) look for the order on Sawa9ly's own order list (matched by the customer's phone or name)
        try:
            page.goto(f"{BASE}/orders", wait_until="networkidle")
            body = page.inner_text("body")
            low = re.sub(r"\s+", " ", body).lower()
            ph = local_phone(cust.get("phone"))
            hit = (ph and ph in re.sub(r"[\s.\-]", "", body)) or (cust.get("name") and cust["name"].lower() in low)
            if hit:
                ok, how = True, "orders-list"
                ref = ref or order_ref_near(body, ph, cust.get("name"))
        except Exception:
            pass
    if not ok:
        raise PlaceError(f"submitted but success not recognised at {after_path}: {after_text} - CHECK ON SAWA9LY BEFORE RETRYING", submitted=True)
    return ref or f"ok ({how})"


# ------------------------------------------------------------ dry run
def scan_fees(page, log):
    """Dry-run only: read Sawa9ly's home-delivery fee for every wilaya (first commune)."""
    w = page.locator("#wilaya_id").first
    opts = w.evaluate("e=>[...e.options].filter(o=>o.value).map(o=>[o.value,o.text.trim()])")
    fees = {}
    communes = {}
    for val, text in opts:
        code = re.match(r"\s*(\d+)", text)
        if not code:
            continue
        try:
            w.select_option(val)
            page.wait_for_timeout(1500)
            c = page.locator("#commune_id").first
            for _ in range(8):
                co = c.evaluate("e=>[...e.options].filter(o=>o.value).map(o=>[o.value,o.text.trim()])")
                if co:
                    communes[str(int(code.group(1)))] = [t for _, t in co]
                    c.select_option(co[0][0])
                    break
                page.wait_for_timeout(500)
            page.wait_for_timeout(1200)
            fees[str(int(code.group(1)))] = read_fee(page)
        except Exception:
            fees[str(int(code.group(1)))] = None
    log["delivery_fees_home"] = fees
    log["communes"] = communes


def dry_run():
    catalog = json.loads((ROOT / "shop" / "products.json").read_text(encoding="utf-8"))
    cand = [p for p in catalog if p.get("in_stock") and not p.get("removed")]
    if not cand:
        print("No in-stock product in the catalog to test with.")
        return
    prod = cand[0]
    base = prod.get("base_price_dzd") or 1000
    price = int(math.ceil(base * 1.3 / 10) * 10)  # a typical selling price (cost + 30%)
    cust = {"name": "Test Client", "phone": "0550000000", "wilaya": "16 - Alger", "address": "Rue Test 1", "note": "dry run"}
    log = {"mode": "dry-run", "product": prod["id"]}
    with sync_playwright() as pw:
        br = pw.chromium.launch()
        page = br.new_context(viewport={"width": 1280, "height": 900}).new_page()
        page.on("dialog", lambda d: d.accept())
        try:
            login(page, log)
            cfgd = json.loads((ROOT / "shop" / "config.json").read_text(encoding="utf-8"))
            shop_fee = int((cfgd.get("delivery_fees") or {}).get("16", cfgd.get("delivery_fee", 0)) or 0)
            log["shop_fee_used"] = shop_fee
            place_one(page, [{"product_ref": prod["id"], "qty": 2, "unit_price": price, "_base": base}], cust, log)
            log["result"] = "reached the final step without pressing confirm"
            try:
                scan_fees(page, log)
            except Exception as e:
                log["fees_error"] = str(e)[:200]
        except Exception as e:
            log["result"] = f"stopped: {e}"
            shot(page, "99_stopped", log)
        try:  # leave your Sawa9ly cart clean
            clear_cart_except(page, [])
        except Exception:
            pass
        br.close()
    DEBUG.mkdir(exist_ok=True)
    (DEBUG / "report.json").write_text(json.dumps(log, indent=2, ensure_ascii=False), encoding="utf-8")
    print("DRY RUN:", log.get("result"), "| fields found:", len(log.get("fields", [])), "| filled:", log.get("filled"))


# ------------------------------------------------------------ live
def fees_main():
    """Daily: read Sawa9ly's current home-delivery fee per wilaya -> shop/fees.json (no order is placed)."""
    catalog = json.loads((ROOT / "shop" / "products.json").read_text(encoding="utf-8"))
    cand = [p for p in catalog if p.get("in_stock") and not p.get("removed")]
    if not cand:
        raise SystemExit("no in-stock product to open the checkout with")
    prod = min(cand, key=lambda p: p.get("base_price_dzd") or 10**9)
    price = int(math.ceil((prod.get("base_price_dzd") or 1000) * 1.3 / 10) * 10)
    log = {}
    with sync_playwright() as pw:
        br = pw.chromium.launch()
        page = br.new_context(viewport={"width": 1280, "height": 900}).new_page()
        page.on("dialog", lambda d: d.accept())
        try:
            login(page, log)
            clear_cart_except(page, [])
            add_to_cart(page, prod["id"], log)
            cart_to_form(page, [{"product_ref": prod["id"], "qty": 1, "unit_price": price}], log)
            scan_fees(page, log)
        finally:
            try:
                clear_cart_except(page, [])
            except Exception:
                pass
            br.close()
    fees = {k.zfill(2): v for k, v in (log.get("delivery_fees_home") or {}).items() if v}
    if len(fees) < 40:
        raise SystemExit(f"only {len(fees)} fees read - not saving (site layout changed?)")
    path = ROOT / "shop" / "fees.json"
    try:
        old = json.loads(path.read_text(encoding="utf-8")).get("fees", {})
    except Exception:
        old = {}
    merged = {**old, **fees}  # a wilaya that returned nothing keeps its last known fee
    changed = {k: (old.get(k), v) for k, v in merged.items() if old.get(k) != v}
    path.write_text(json.dumps({"updated": now(), "fees": merged}, indent=1, ensure_ascii=False), encoding="utf-8")
    cm = {k.zfill(2): v for k, v in (log.get("communes") or {}).items() if v}
    cpath = ROOT / "shop" / "communes.json"
    try:
        oldc = json.loads(cpath.read_text(encoding="utf-8")).get("communes", {})
    except Exception:
        oldc = {}
    if len(cm) >= 40:
        cpath.write_text(json.dumps({"updated": now(), "communes": {**oldc, **cm}}, indent=0, ensure_ascii=False), encoding="utf-8")
        print(f"communes saved: {len(cm)} wilayas")
    print(f"fees saved: {len(merged)} wilayas, {len(changed)} changed", dict(list(changed.items())[:10]))


ALERTS = []


def notify(lines):
    """Optional phone push through ntfy.sh (free app, no account). Set the NTFY_TOPIC secret to turn it on."""
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic or not lines:
        return
    try:
        requests.post("https://ntfy.sh/" + topic, data="\n".join(lines)[:900].encode("utf-8"),
                      headers={"Title": "AFFIRILHA: order needs you", "Priority": "high", "Tags": "warning"}, timeout=15)
    except Exception:
        pass


def main():
    if os.environ.get("FEES") == "1":
        fees_main()
        return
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
    need_confirm = settings.get("require_confirm") is True  # OFF by default: the supplier (Sawa9ly or the marketplace supplier) confirms the order with the customer
    if need_confirm:
        pend = sb("GET", "order_items?source=eq.sawa9ly&fulfil_status=eq.pending&select=*,orders!inner(*)&orders.confirm_status=eq.confirmed&order=id.asc&limit=60")
        waiting = sb("GET", "order_items?source=eq.sawa9ly&fulfil_status=eq.pending&select=id,orders!inner(confirm_status)&orders.confirm_status=eq.unconfirmed&limit=200")
        if waiting:
            print(f"{len(waiting)} item(s) waiting for your phone confirmation in the dashboard")
    else:
        pend = sb("GET", "order_items?source=eq.sawa9ly&fulfil_status=eq.pending&select=*,orders(*)&order=id.asc&limit=60")
    if not pend:
        print("no confirmed pending orders")
        return
    catalog = {p["id"]: p for p in json.loads((ROOT / "shop" / "products.json").read_text(encoding="utf-8"))}
    groups = {}
    for it in pend:
        groups.setdefault(it["order_id"], []).append(it)
    print(f"{len(groups)} order(s) waiting, daily room {room}")

    with sync_playwright() as pw:
        br = pw.chromium.launch()
        page = br.new_context(viewport={"width": 1280, "height": 900}).new_page()
        page.on("dialog", lambda d: d.accept())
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
                elif p.get("base_price_dzd") and it["unit_price"] < math.ceil(p["base_price_dzd"] * MIN_COMMISSION):
                    problem = "price below Sawa9ly cost + 5% minimum commission"
                else:
                    it["_base"] = p.get("base_price_dzd")
                    sb("PATCH", f"order_items?id=eq.{it['id']}", {"base_cost": p.get("base_price_dzd")})
                if problem:
                    break
            if problem:
                sb("PATCH", f"order_items?id=in.({','.join(map(str, ids))})", {"fulfil_status": "failed", "error": problem, "updated_at": now()})
                print(f"order #{oid}: rejected ({problem})")
                ALERTS.append(f"Order #{oid} NEEDS REVIEW: {problem}")
                continue
            try:
                if not logged_in:
                    login(page, log)
                    logged_in = True
                cust = {"name": order["customer_name"], "phone": order["phone"], "wilaya": order["wilaya"], "address": order["address"], "note": order.get("note") or ""}
                ref = place_one(page, items, cust, log)
                sf, shop_fee = log.get("sawa9ly_fee"), int(order.get("delivery_fee") or 0)
                note = f"info: Sawa9ly delivery fee {sf} DA, shop showed {shop_fee} DA" if sf is not None and sf != shop_fee else None
                sb("PATCH", f"order_items?id=in.({','.join(map(str, ids))})", {"fulfil_status": "placed", "external_ref": ref, "error": note, "updated_at": now()})
                print(f"order #{oid}: placed on Sawa9ly (ref {ref})")
            except PlaceError as e:
                if e.final:
                    sb("PATCH", f"order_items?id=in.({','.join(map(str, ids))})", {"fulfil_status": "failed", "error": str(e)[:300], "updated_at": now()})
                elif e.submitted:
                    sb("PATCH", f"order_items?id=in.({','.join(map(str, ids))})", {"fulfil_status": "failed", "error": str(e)[:300], "updated_at": now()})
                else:
                    att = max(i.get("attempts") or 0 for i in items) + 1
                    st = "failed" if att >= MAX_ATTEMPTS else "pending"
                    sb("PATCH", f"order_items?id=in.({','.join(map(str, ids))})", {"fulfil_status": st, "attempts": att, "error": str(e)[:300], "updated_at": now()})
                print(f"order #{oid}: {'FAILED' if (e.submitted or e.final) else 'retry later'} - {e}")
                if e.submitted or e.final or (not e.submitted and not e.final and att >= MAX_ATTEMPTS):
                    ALERTS.append(f"Order #{oid} FAILED: {str(e)[:150]}")
            except Exception as e:
                sb("PATCH", f"order_items?id=in.({','.join(map(str, ids))})", {"fulfil_status": "failed", "error": ("unexpected: " + type(e).__name__)[:300], "updated_at": now()})
                print(f"order #{oid}: unexpected error {type(e).__name__}")
                ALERTS.append(f"Order #{oid} FAILED: unexpected {type(e).__name__}")
            handled += 1
            time.sleep(3)
        br.close()
    if ALERTS:
        notify(ALERTS)
        print("\n".join(ALERTS))
        sys.exit(1)  # turns the GitHub run red -> GitHub emails you and pushes to the GitHub phone app


if __name__ == "__main__":
    main()