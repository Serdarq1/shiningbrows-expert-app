begin;
set local lock_timeout = '4s';

alter table public.orders
  drop constraint if exists orders_status_check;

alter table public.orders
  add constraint orders_status_check
  check (status in ('new', 'confirmed', 'preparing', 'shipped', 'delivered', 'cancelled'));

notify pgrst, 'reload schema';
commit;
