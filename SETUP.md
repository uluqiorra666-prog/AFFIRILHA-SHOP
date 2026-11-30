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
1. Open `…github.io/sawa9ly-shop/admin.html` → **Settings → Orders & suppliers backend**: paste **Project URL** and **anon key** → **Save to GitHub**.
2. In GitHub: **Settings → Secrets and variables → Actions → New repository secret** — add two:
   - `SUPABASE_URL` = the Project URL
   - `SUPABASE_SERVICE_KEY` = the **service_role** key  (**secret! never put it in any file or in the dashboard**)
3. Your existing secrets `SAWA9LY_EMAIL` and `SAWA9LY_PASSWORD` stay as they are.

## Part 4 — Test the Sawa9ly order bot safely (DRY RUN)
1. **Actions → Place Sawa9ly Orders → Run workflow**, leave `live` = **false** → Run.
2. When it finishes, open the run → at the bottom **Artifacts → dry-run-debug** → download. It has a screenshot of every step (login, product, cart, checkout form, form filled with FAKE data) and `report.json`.
3. Nothing is ordered in a dry run. If `report.json` says "reached the final step without pressing confirm" and the last screenshot shows the form filled — the bot understands Sawa9ly. If it says "stopped: …", send me `report.json` and the screenshots `04…`/`05…`/`06…` and I will adjust it.

## Part 5 — Go live (only after Part 4 looks right)
1. Place ONE real test order on your shop for one cheap Sawa9ly product (use your own phone/address).
2. **GitHub → Settings → Secrets and variables → Actions → Variables → New repository variable**: name `SAWA9LY_LIVE`, value `1`.
3. Within ~10–20 min the bot places the order. Watch it in **admin → Orders** (status "Placed on Sawa9ly" with a reference). Check on Sawa9ly that it really exists.
4. The **ON/OFF switch** in admin → Orders stops all automatic ordering instantly. Set `SAWA9LY_LIVE` to `0` to stop the bot completely.

## Part 6 — Suppliers
- Give suppliers this link: `…github.io/sawa9ly-shop/supplier.html`.
- They sign up, create a store, add products with photos. You see them in **admin → Suppliers** → **Approve**. Approved products appear on your shop right away, with a store page (`?store=their-slug`) and a landing page per product (`product.html?id=…`).
- Their customers' orders appear in their portal (Orders) where they confirm / ship / deliver. You see everything in admin → Orders.

## Safety rules the bot always follows
- Only products from Sawa9ly are ever ordered there. Supplier products never go to Sawa9ly.
- It refuses an order if the price paid is below the Sawa9ly cost, the product is out of stock, or the daily limit is reached.
- If it pressed "confirm" but could not verify success, it marks the order **FAILED** and never retries by itself — check Sawa9ly, then use **Mark placed** or **Retry** in admin.
- Customer data is never written to the logs or to downloadable files.

## Good to know
- GitHub runs the bot roughly every 10 minutes (it can be late). Customers get a confirmation on screen immediately; Sawa9ly placement follows shortly after.
- Check that Sawa9ly's terms allow ordering through an automated tool for your account.
- Money between you and suppliers (commission, payouts) is not handled by the site.
