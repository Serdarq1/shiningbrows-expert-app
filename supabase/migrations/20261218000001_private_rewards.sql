begin;
create or replace function public.sb_reward_phone(raw text)
returns text language sql immutable strict set search_path = '' as $$
  with normalized as (
    select regexp_replace(btrim(raw), '[ ().-]', '', 'g') as n
  )
  select case
    when n ~ '^(0|90|0090|[+]90)?[2-5][0-9]{9}$' then '+90' || right(n, 10)
    when n ~ '^([+]|00)[1-9][0-9]{7,14}$' then regexp_replace(n, '^00', '+')
  end from normalized
$$;
revoke all on function public.sb_reward_phone(text) from public, anon, authenticated;
grant execute on function public.sb_reward_phone(text) to service_role;

create table if not exists public.expert_reward_links (
  student_id bigint primary key references public.shining_brows_student_database(id) on delete cascade,
  client_id uuid unique not null,
  approved_phone text,
  approved_by bigint,
  created_at timestamptz not null default now()
);
alter table public.expert_reward_links enable row level security;
revoke all on public.expert_reward_links from public, anon, authenticated;
grant select, insert on public.expert_reward_links to service_role;

create or replace function public.expert_reward_identity(p_id bigint)
returns table(email text, phone text, client_id uuid, approved_phone text)
language sql stable security invoker set search_path = '' as $$
  with contacts as (
    select s.id, case when btrim(s.email) ~ '^[^@[:space:]]+@[^@[:space:]]+[.][^@[:space:]]+$'
      then lower(btrim(s.email)) end as mail,
      public.sb_reward_phone(s.phone::text) as tel
    from public.shining_brows_student_database s
  )
  select c.mail, c.tel, l.client_id, l.approved_phone
  from contacts c left join public.expert_reward_links l on l.student_id=c.id
  where c.id=p_id and (c.mail is not null or c.tel is not null)
    and not exists (select 1 from contacts other where other.id<>p_id
                    and (other.mail=c.mail or other.tel=c.tel))
$$;
revoke all on function public.expert_reward_identity(bigint) from public, anon, authenticated;
grant execute on function public.expert_reward_identity(bigint) to service_role;
commit;
