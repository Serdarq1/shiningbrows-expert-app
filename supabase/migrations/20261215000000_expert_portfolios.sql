begin;
create table if not exists public.expert_portfolios (
  student_id bigint primary key references public.shining_brows_student_database(id) on delete cascade,
  slug text unique not null,
  media jsonb not null default '[]',
  services jsonb not null default '[]',
  custom_services jsonb not null default '[]',
  instagram text,
  published boolean not null default false
);
alter table public.expert_portfolios add column if not exists instagram text;
alter table public.expert_portfolios enable row level security;
revoke all on public.expert_portfolios from public, anon, authenticated;
grant select, insert, update, delete on public.expert_portfolios to service_role;
commit;
