-- ============================================================
-- AFFIRILHA update 3: instant phone notification for every new order
-- Run once in Supabase -> SQL Editor (safe to re-run).
-- Needs the free ntfy app on your phone (ntfy.sh) and a secret topic name.
-- ============================================================
create extension if not exists pg_net;

create or replace function public.notify_new_order() returns trigger
language plpgsql security definer set search_path = public as
$$
declare v_topic text;
begin
  begin
    select trim(both '"' from value::text) into v_topic from public.settings where key = 'ntfy_topic';
    if v_topic is not null and v_topic <> '' then
      perform net.http_post(
        url := 'https://ntfy.sh',
        body := jsonb_build_object(
          'topic', v_topic,
          'title', 'New order #' || new.id,
          'message', split_part(new.wilaya, '|', 1) || ' - ' || new.total || ' DZD. Call the customer and press Confirmed.',
          'priority', 4,
          'tags', jsonb_build_array('shopping_cart')),
        headers := '{"Content-Type":"application/json"}'::jsonb);
    end if;
  exception when others then
    null;  -- a notification problem must never block a customer's order
  end;
  return new;
end
$$;

drop trigger if exists trg_notify_new_order on public.orders;
create trigger trg_notify_new_order after update of total on public.orders
  for each row when (old.total = 0 and new.total > 0)
  execute function public.notify_new_order();

-- ---- LAST STEP: set YOUR secret topic (pick a long random name, then run this line) ----
-- insert into public.settings(key, value) values ('ntfy_topic', '"affirilha-CHANGE-ME-8k2q9x"')
--   on conflict (key) do update set value = excluded.value;
