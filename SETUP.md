# AFFIRILHA v2 — setup guide (do it in this order)

You cannot break anything permanently: GitHub keeps every old version of every file.

## Part 1 — Upload the files to GitHub (10 min)
Unzip the kit on your PC, then in your repo use **Add file → Upload files** (open a folder first to upload into it):

| File | Goes in |
|---|---|
| `index.html`, `admin.html`, `product.html`, `supplier.html`, `sb.js`, `logo.jpg`, `SETUP.md` | repo root |
| `sync_bot.py`, `place_orders.py` | `bot/` |
| `sync_shop.yml`, `place_orders.yml` | `.github/workflows/` |
| `config.json`, `overrides.json` | `shop/` (**skip these two if you already saved your WhatsApp number / prices** — you can paste the new `supabase` block in the dashboard later) |
| `schema.sql` | `supabase/` (new folder: type `supabase/schema.sql` in the file name box) |

Then **Actions → Sync Sawa9ly Shop → Run workflow**. This run also shrinks all product photos (fixes the 5 GB Pages warning).

## Part 2 — Create the free database (15 min)
1. Go to **supabase.com** → sign up → **New project** (any name, choose a strong database password, region close to you).
2. Left menu **SQL Editor → New query** → paste the whole `supabase/schema.sql` → **Run**. It should say "Success".
3. Left menu **Authentication → Users → Add user → Create new user**: your email + a strong password. Tick "Auto Confirm User".
4. Back in **SQL Editor**, new query, run (with YOUR email):
   `insert into public.admins(user_id) select id from auth.users where email = 'YOUR@EMAIL.COM';`
   This makes you the owner.
5. **Authentication → Providers → Email**: for easiest supplier sign-up, turn **"Confirm email" OFF** (or leave it on if you want suppliers to confirm by email).
6. **Project Settings → API**: copy **Project URL**, the **anon public** key and (for Part 3) the **service_role** key.

## Part 3 — Connect everything (10 min)
1. Open `…github.io/AFFIRILHA-SHOP/admin.html` → **Settings → Orders & suppliers backend**: paste **Project URL** and **anon key** → **Save to GitHub**.
2. In GitHub: **Settings → Secrets and variables → Actions → New repository secret** — add two:
   - `SUPABASE_URL` = the Project URL
   - `SUPABASE_SERVICE_KEY` = the **service_role** key  (**secret! never put it in any file or in the dashboard**)
3. Your existing secrets `SAWA9LY_EMAIL` and `SAWA9LY_PASSWORD` stay as they are.

## Part 4 — Test the Sawa9ly order bot safely (DRY RUN)
1. **Actions → Place Sawa9ly Orders → Run workflow**, leave `live` = **false** → Run.
2. When it finishes, open the run → at the bottom **Artifacts → dry-run-debug** → download. It has a screenshot + saved page of every step (login, product, cart, price/quantity set, checkout form filled with FAKE data) and `report.json`.
3. **What the dry run does to your Sawa9ly account:** it empties your Sawa9ly cart, adds one product (quantity 2, price = cost + 30%), walks to the checkout form, fills FAKE customer data, then stops **without confirming**, and empties the cart again. Nothing is ordered.
4. Success looks like: `report.json` → `"result": "reached the final step without pressing confirm"`. If it says `stopped: …`, send me `report.json` and the screenshots and I will adjust the bot.
5. The saved pages show your Sawa9ly account name in the header (artifacts are kept 3 days). Don't share them publicly.
6. The dry run now also reads Sawa9ly's home-delivery fee for every wilaya (`report.json` → `delivery_fees_home`). Send me that file and I will give you the exact `delivery_fees` block for the dashboard.
7. **Check the delivery fee:** Sawa9ly adds its own delivery fee for the customer on the last step (`report.json` → `pages` → `07_form_filled` → text). Make sure the delivery fees in admin → Settings match Sawa9ly's, otherwise the customer will pay a different total than your site showed.

## Automatic delivery fees (new)
- `refresh_fees.yml` runs daily (and from Actions → **Refresh Sawa9ly Delivery Fees → Run workflow**). It reads Sawa9ly's current home-delivery fee for every wilaya into `shop/fees.json`; the shop uses it automatically. Run it once by hand now.
- **At order time:** the customer pays Sawa9ly's delivery fee exactly as Sawa9ly charges it. The bot never changes your selling price because of it. If Sawa9ly's fee differs from what your shop showed, the order is still placed and admin → Orders shows a note ("Sawa9ly delivery fee X DA, shop showed Y DA"). Only if Sawa9ly shows no home delivery at all for that wilaya, nothing is ordered (FAILED, "NEEDS REVIEW").
- Set "Free shipping over" to 0 (Sawa9ly always charges delivery).

## Catalog sync (how it stays up to date)
- **Full sync** (`sync_shop.yml`, every 3 h): reads every category page; detects new / out of stock / back in stock / price changes / removed. A product is marked **removed only if it is missing in two full syncs in a row**. Old products get their details re-read in small batches (120 per run), not all at once.
- **Quick check** (`quick_new.yml`, every 15 min): reads only the newest products and adds the ones we don't have. It never removes or edits anything else.

## Part 5 — Go live (only after Part 4 looks right)
1. Place ONE real test order on your shop for one cheap Sawa9ly product (use your own phone/address).
2. **GitHub → Settings → Secrets and variables → Actions → Variables → New repository variable**: name `SAWA9LY_LIVE`, value `1`.
3. Within ~10–20 min the bot places the order. Watch it in **admin → Orders** (status "Placed on Sawa9ly" with a reference). Check on Sawa9ly that it really exists.
4. The **ON/OFF switch** in admin → Orders stops all automatic ordering instantly. Set `SAWA9LY_LIVE` to `0` to stop the bot completely.

## Part 6 — Suppliers
- Give suppliers this link: `…github.io/AFFIRILHA-SHOP/supplier.html`.
- They sign up, create a store, add products with photos. You see them in **admin → Suppliers** → **Approve**. Approved products appear on your shop right away, with a store page (`?store=their-slug`) and a landing page per product (`product.html?id=…`).
- Their customers' orders appear in their portal (Orders) where they confirm / ship / deliver. You see everything in admin → Orders.

## Safety rules the bot always follows
- Only products from Sawa9ly are ever ordered there. Supplier products never go to Sawa9ly.
- It refuses an order if the price is below the Sawa9ly cost + 5% (Sawa9ly's minimum commission), the product is out of stock, or the daily limit is reached.
- If it pressed "confirm" but could not verify success, it marks the order **FAILED** and never retries by itself — check Sawa9ly, then use **Mark placed** or **Retry** in admin.
- Customer data is never written to the logs or to downloadable files.

## Good to know
- GitHub runs the bot roughly every 10 minutes (it can be late). Customers get a confirmation on screen immediately; Sawa9ly placement follows shortly after.
- Check that Sawa9ly's terms allow ordering through an automated tool for your account.
- Money between you and suppliers (commission, payouts) is not handled by the site.

---
## Update 2 (accounts, phone confirmation, supplier fees, backup)
1. Supabase → SQL Editor → New query → paste `supabase/update_2.sql` → Run (safe to run twice).
2. Repo secrets to add: `BACKUP_PASSPHRASE` (any long password you keep safe) and, optionally, `NTFY_TOPIC` (phone alerts via the ntfy app).
3. Admin → Orders: call each customer, press **Confirmed**; the bot only orders confirmed orders (switch in the same box).
4. Suppliers set their own prices per wilaya in supplier.html → **Delivery fees**.
5. Customers: `account.html` (sign up, my orders, track an order with number + phone).
