begin;
set local lock_timeout = '3s';
alter table public.expert_payments add column released_at timestamptz;
-- Released forms are hidden from checkout but keep their token and original
-- immutable basket so a delayed authenticated callback can still settle them.
drop index public.one_active_payment;
create unique index one_active_payment on public.expert_payments(student_id,mode)
  where released_at is null and
    (state in ('starting','pending','review') or (state='paid' and acknowledged_at is null));
notify pgrst, 'reload schema';
commit;
