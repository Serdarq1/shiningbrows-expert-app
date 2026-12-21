begin;

create table if not exists public.push_audiences (
  id bigint generated always as identity primary key,
  name text not null,
  student_ids jsonb not null default '[]'::jsonb,
  created_by bigint references public.shining_brows_student_database(id) on delete set null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

alter table public.push_audiences enable row level security;
revoke all on public.push_audiences from public, anon, authenticated;
grant select, insert, update, delete on public.push_audiences to service_role;
grant usage, select on sequence public.push_audiences_id_seq to service_role;

commit;
