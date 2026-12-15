-- update_6: order confirmation is now done by the supplier, not by you.
-- Safe to run more than once.
insert into public.settings(key, value) values ('require_confirm', 'false')
  on conflict (key) do update set value = 'false';
alter table public.orders alter column confirm_status set default 'confirmed';
update public.orders set confirm_status = 'confirmed' where confirm_status = 'unconfirmed';
