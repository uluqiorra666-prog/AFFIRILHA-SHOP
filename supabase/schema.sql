-- ============================================================
-- AFFIRILHA backend (Supabase). Paste this whole file into
-- Supabase -> SQL Editor -> New query -> Run.   Safe to re-run.
-- ============================================================
create extension if not exists pgcrypto;

-- ---------- owner accounts ----------
create table if not exists public.admins (user_id uuid primary key references auth.users(id) on delete cascade);
alter table public.admins enable row level security;

create or replace function public.is_admin() returns boolean
language sql stable security definer set search_path = public as
$$ select exists (select 1 from public.admins where user_id = auth.uid()) $$;

create or replace function public.am_i_admin() returns boolean
language sql stable security definer set search_path = public as
$$ select public.is_admin() $$;

-- ---------- suppliers & their products ----------
create table if not exists public.suppliers (
  id uuid primary key references auth.users(id) on delete cascade,
  store_name text not null check (char_length(store_name) between 2 and 60),
  slug text not null unique check (slug ~ '^[a-z0-9-]{3,40}$'),
  whatsapp text default '',
  bio text default '',
  status text not null default 'pending' check (status in ('pending','approved','suspended')),
  created_at timestamptz default now()
);

create table if not exists public.sp_products (
  id uuid primary key default gen_random_uuid(),
  supplier_id uuid not null references public.suppliers(id) on delete cascade,
  title text not null check (char_length(title) between 2 and 200),
  description text default '',
  category text default '',
  price integer not null check (price > 0 and price < 10000000),
  images text[] default '{}',
  in_stock boolean default true,
  created_at timestamptz default now()
);
create index if not exists sp_products_supplier on public.sp_products(supplier_id);

-- ---------- orders ----------
create table if not exists public.orders (
  id bigint generated always as identity primary key,
  created_at timestamptz default now(),
  customer_name text not null,
  phone text not null,
  wilaya text not null,
  address text not null,
  note text default '',
  delivery_fee integer default 0,
  discount integer default 0,
  total integer not null,
  src text default '',
  status text default 'new' check (status in ('new','processing','done','cancelled'))
);

create table if not exists public.order_items (
  id bigint generated always as identity primary key,
  order_id bigint not null references public.orders(id) on delete cascade,
  source text not null check (source in ('sawa9ly','supplier')),
  product_ref text not null,
  supplier_id uuid references public.suppliers(id),
  title text not null,
  qty integer not null check (qty between 1 and 20),
  unit_price integer not null check (unit_price >= 0),
  base_cost integer,
  fulfil_status text not null default 'pending'
    check (fulfil_status in ('pending','placing','placed','failed','confirmed','shipped','delivered','cancelled')),
  external_ref text,
  error text,
  attempts integer default 0,
  updated_at timestamptz default now()
);
create index if not exists order_items_queue on public.order_items(source, fulfil_status);
create index if not exists order_items_supplier on public.order_items(supplier_id);
create index if not exists orders_phone on public.orders(phone, created_at);

create table if not exists public.settings (key text primary key, value jsonb not null);
insert into public.settings(key, value) values ('auto_place', 'true'), ('daily_cap', '30') on conflict do nothing;

-- ---------- row level security ----------
alter table public.suppliers   enable row level security;
alter table public.sp_products enable row level security;
alter table public.orders      enable row level security;
alter table public.order_items enable row level security;
alter table public.settings    enable row level security;

drop policy if exists sup_select on public.suppliers;
create policy sup_select on public.suppliers for select
  using (status = 'approved' or id = auth.uid() or public.is_admin());
drop policy if exists sup_insert on public.suppliers;
create policy sup_insert on public.suppliers for insert to authenticated
  with check (id = auth.uid() and status = 'pending');
drop policy if exists sup_update on public.suppliers;
create policy sup_update on public.suppliers for update to authenticated
  using (id = auth.uid() or public.is_admin()) with check (id = auth.uid() or public.is_admin());

-- suppliers can never approve themselves
create or replace function public.guard_supplier() returns trigger
language plpgsql security definer set search_path = public as
$$ begin
  if not public.is_admin() then new.status := old.status; new.id := old.id; end if;
  return new;
end $$;
drop trigger if exists trg_guard_supplier on public.suppliers;
create trigger trg_guard_supplier before update on public.suppliers
  for each row execute function public.guard_supplier();

drop policy if exists spp_select on public.sp_products;
create policy spp_select on public.sp_products for select using (
  supplier_id = auth.uid() or public.is_admin()
  or exists (select 1 from public.suppliers s where s.id = supplier_id and s.status = 'approved'));
drop policy if exists spp_write on public.sp_products;
create policy spp_write on public.sp_products for all to authenticated
  using (supplier_id = auth.uid() or public.is_admin())
  with check (supplier_id = auth.uid() or public.is_admin());

drop policy if exists ord_select on public.orders;
create policy ord_select on public.orders for select to authenticated using (
  public.is_admin()
  or exists (select 1 from public.order_items i where i.order_id = orders.id and i.supplier_id = auth.uid()));
drop policy if exists ord_admin_write on public.orders;
create policy ord_admin_write on public.orders for update to authenticated
  using (public.is_admin()) with check (public.is_admin());

drop policy if exists oi_select on public.order_items;
create policy oi_select on public.order_items for select to authenticated
  using (public.is_admin() or supplier_id = auth.uid());
drop policy if exists oi_admin_write on public.order_items;
create policy oi_admin_write on public.order_items for update to authenticated
  using (public.is_admin()) with check (public.is_admin());

drop policy if exists set_admin on public.settings;
create policy set_admin on public.settings for all to authenticated
  using (public.is_admin()) with check (public.is_admin());

-- ---------- public order intake (the only way customers can write) ----------
create or replace function public.place_order(payload jsonb) returns jsonb
language plpgsql security definer set search_path = public as
$$
declare
  v_name  text := btrim(coalesce(payload->>'name',''));
  v_phone text := regexp_replace(coalesce(payload->>'phone',''), '[\s.\-]', '', 'g');
  v_wil   text := btrim(coalesce(payload->>'wilaya',''));
  v_addr  text := btrim(coalesce(payload->>'address',''));
  v_note  text := left(btrim(coalesce(payload->>'note','')), 300);
  v_src   text := left(coalesce(payload->>'src',''), 40);
  v_fee   int  := least(greatest(coalesce((payload->>'delivery_fee')::int, 0), 0), 5000);
  v_disc  int  := greatest(coalesce((payload->>'discount')::int, 0), 0);
  v_sub   int  := 0;
  v_order bigint;
  v_qty   int;
  v_price int;
  it      jsonb;
  v_sp    public.sp_products%rowtype;
  v_sup   public.suppliers%rowtype;
begin
  if char_length(v_name) not between 3 and 80 then raise exception 'invalid name'; end if;
  if v_phone !~ '^(0|\+213|213)?[567][0-9]{8}$' then raise exception 'invalid phone'; end if;
  if char_length(v_wil) not between 1 and 60 then raise exception 'invalid wilaya'; end if;
  if char_length(v_addr) not between 3 and 200 then raise exception 'invalid address'; end if;
  if jsonb_typeof(payload->'items') is distinct from 'array'
     or jsonb_array_length(payload->'items') not between 1 and 20 then raise exception 'invalid items'; end if;
  if (select count(*) from public.orders where phone = v_phone and created_at > now() - interval '1 hour') >= 5 then
    raise exception 'too many orders, try again later';
  end if;

  insert into public.orders(customer_name, phone, wilaya, address, note, delivery_fee, discount, total, src)
  values (v_name, v_phone, v_wil, v_addr, v_note, v_fee, 0, 0, v_src) returning id into v_order;

  for it in select * from jsonb_array_elements(payload->'items') loop
    v_qty := (it->>'qty')::int;
    if v_qty is null or v_qty not between 1 and 20 then raise exception 'invalid quantity'; end if;

    if it->>'source' = 'supplier' then
      select * into v_sp from public.sp_products where id = (it->>'ref')::uuid;
      if not found or not coalesce(v_sp.in_stock, false) then raise exception 'product unavailable'; end if;
      select * into v_sup from public.suppliers where id = v_sp.supplier_id;
      if v_sup.status <> 'approved' then raise exception 'store unavailable'; end if;
      insert into public.order_items(order_id, source, product_ref, supplier_id, title, qty, unit_price)
      values (v_order, 'supplier', v_sp.id::text, v_sp.supplier_id, v_sp.title, v_qty, v_sp.price);
      v_sub := v_sub + v_sp.price * v_qty;

    elsif it->>'source' = 'sawa9ly' then
      v_price := (it->>'price')::int;
      if v_price is null or v_price <= 0 or v_price > 10000000 then raise exception 'invalid price'; end if;
      if coalesce(it->>'ref','') !~ '^[0-9]{1,9}$' then raise exception 'invalid product'; end if;
      insert into public.order_items(order_id, source, product_ref, title, qty, unit_price)
      values (v_order, 'sawa9ly', it->>'ref', left(coalesce(it->>'title','product'), 200), v_qty, v_price);
      v_sub := v_sub + v_price * v_qty;
    else
      raise exception 'invalid source';
    end if;
  end loop;

  if v_disc > v_sub then v_disc := v_sub; end if;
  update public.orders set discount = v_disc, total = v_sub - v_disc + v_fee where id = v_order;
  return jsonb_build_object('order_id', v_order, 'total', v_sub - v_disc + v_fee);
end
$$;
revoke all on function public.place_order(jsonb) from public;
grant execute on function public.place_order(jsonb) to anon, authenticated;

-- suppliers update the status of THEIR items only
create or replace function public.supplier_set_item_status(item_id bigint, new_status text, note text default null)
returns void language plpgsql security definer set search_path = public as
$$
begin
  if new_status not in ('confirmed','shipped','delivered','cancelled') then raise exception 'invalid status'; end if;
  update public.order_items
     set fulfil_status = new_status, error = coalesce(note, error), updated_at = now()
   where id = item_id and supplier_id = auth.uid() and source = 'supplier';
  if not found then raise exception 'not your item'; end if;
end
$$;
revoke all on function public.supplier_set_item_status(bigint, text, text) from public;
grant execute on function public.supplier_set_item_status(bigint, text, text) to authenticated;

-- ---------- product photo storage ----------
insert into storage.buckets (id, name, public) values ('product-images', 'product-images', true)
on conflict (id) do nothing;
drop policy if exists img_read on storage.objects;
create policy img_read on storage.objects for select using (bucket_id = 'product-images');
drop policy if exists img_insert on storage.objects;
create policy img_insert on storage.objects for insert to authenticated
  with check (bucket_id = 'product-images' and (storage.foldername(name))[1] = auth.uid()::text);
drop policy if exists img_delete on storage.objects;
create policy img_delete on storage.objects for delete to authenticated
  using (bucket_id = 'product-images' and (storage.foldername(name))[1] = auth.uid()::text);

-- ============================================================
-- AFTER running this file: make YOURSELF the owner.
-- 1) Supabase -> Authentication -> Users -> Add user (your email + password)
-- 2) New query, run this with your email:
--
--   insert into public.admins(user_id) select id from auth.users where email = 'YOUR@EMAIL.COM';
-- ============================================================
