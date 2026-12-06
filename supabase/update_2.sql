-- ============================================================
-- AFFIRILHA update 2 (run ONCE after the first schema; safe to re-run)
-- Supabase -> SQL Editor -> New query -> paste all -> Run
-- Adds: phone confirmation, blocked phones, customer accounts,
--       order tracking, supplier delivery-fee lists.
-- ============================================================

alter table public.orders add column if not exists confirm_status text not null default 'unconfirmed';
do $$ begin
  alter table public.orders add constraint orders_confirm_chk check (confirm_status in ('unconfirmed','confirmed','refused'));
exception when duplicate_object then null; end $$;
alter table public.orders add column if not exists user_id uuid references auth.users(id) on delete set null;
create index if not exists orders_user on public.orders(user_id);

create table if not exists public.blocked_phones (
  phone text primary key,              -- last 9 digits
  reason text default '',
  created_at timestamptz default now()
);
alter table public.blocked_phones enable row level security;
drop policy if exists bp_admin on public.blocked_phones;
create policy bp_admin on public.blocked_phones for all to authenticated using (public.is_admin()) with check (public.is_admin());

alter table public.suppliers add column if not exists delivery_fees jsonb not null default '{}'::jsonb;
alter table public.suppliers add column if not exists delivery_fee_default integer not null default 0;

insert into public.settings(key, value) values ('require_confirm', 'true') on conflict do nothing;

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
  if exists (select 1 from public.blocked_phones where phone = right(regexp_replace(v_phone,'\D','','g'),9)) then
    raise exception 'We cannot process this order online. Please contact support.';
  end if;
  if (select count(*) from public.orders where phone = v_phone and created_at > now() - interval '1 hour') >= 5 then
    raise exception 'too many orders, try again later';
  end if;

  insert into public.orders(customer_name, phone, wilaya, address, note, delivery_fee, discount, total, src, user_id)
  values (v_name, v_phone, v_wil, v_addr, v_note, v_fee, 0, 0, v_src, auth.uid()) returning id into v_order;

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

-- ---------- customer-facing order status (never exposes cost prices or errors) ----------
create or replace function public._order_json(o public.orders) returns jsonb
language sql stable security definer set search_path = public as
$$
  select jsonb_build_object(
    'id', o.id, 'created_at', o.created_at, 'total', o.total, 'delivery_fee', o.delivery_fee, 'wilaya', o.wilaya,
    'status',
      case
        when o.confirm_status = 'refused' or o.status = 'cancelled' then 'cancelled'
        when o.confirm_status = 'unconfirmed' then 'awaiting_confirmation'
        when exists (select 1 from public.order_items i where i.order_id = o.id and i.fulfil_status = 'delivered')
             and not exists (select 1 from public.order_items i where i.order_id = o.id and i.fulfil_status not in ('delivered','cancelled')) then 'delivered'
        when exists (select 1 from public.order_items i where i.order_id = o.id and i.fulfil_status = 'shipped') then 'shipped'
        else 'preparing'
      end,
    'items', coalesce((select jsonb_agg(jsonb_build_object('title', i.title, 'qty', i.qty, 'price', i.unit_price) order by i.id)
                       from public.order_items i where i.order_id = o.id), '[]'::jsonb))
$$;
revoke all on function public._order_json(public.orders) from public;

create or replace function public.my_orders() returns jsonb
language sql stable security definer set search_path = public as
$$
  select coalesce(jsonb_agg(public._order_json(o) order by o.id desc), '[]'::jsonb)
  from (select * from public.orders where user_id = auth.uid() and auth.uid() is not null order by id desc limit 50) o
$$;
revoke all on function public.my_orders() from public;
grant execute on function public.my_orders() to authenticated;

create or replace function public.track_order(p_order bigint, p_phone text) returns jsonb
language plpgsql stable security definer set search_path = public as
$$
declare o public.orders;
begin
  select * into o from public.orders
   where id = p_order and right(regexp_replace(phone,'\D','','g'),9) = right(regexp_replace(coalesce(p_phone,''),'\D','','g'),9);
  if not found then return null; end if;
  return public._order_json(o);
end
$$;
revoke all on function public.track_order(bigint, text) from public;
grant execute on function public.track_order(bigint, text) to anon, authenticated;

grant select, insert, update, delete on public.blocked_phones to authenticated;
grant all on public.blocked_phones to service_role;
