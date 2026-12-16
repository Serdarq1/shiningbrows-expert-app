begin;
alter table public.expert_portfolios add column if not exists instagram text;
commit;
