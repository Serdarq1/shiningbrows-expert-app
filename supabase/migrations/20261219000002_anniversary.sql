begin;
-- Populate separately with the reviewed account IDs. No roster in source control.
create table if not exists public.anniversary_2026 (
    student_id bigint primary key references public.shining_brows_student_database(id) on delete cascade
);
alter table public.anniversary_2026 enable row level security;
revoke all on public.anniversary_2026 from public, anon, authenticated;
grant select on public.anniversary_2026 to service_role;
commit;
