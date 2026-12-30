begin;
set local lock_timeout='4s';
alter table public.expert_payments
  add column callback_seen_at timestamptz,
  add column decline_seen_at timestamptz,
  add column decline_payment_id text;
notify pgrst,'reload schema';
commit;
