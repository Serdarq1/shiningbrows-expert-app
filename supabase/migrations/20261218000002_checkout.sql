begin;
create table public.expert_delivery (
  student_id bigint primary key references public.shining_brows_student_database(id) on delete cascade,
  delivery jsonb not null
);
create table public.expert_payments (
  id uuid primary key,
  student_id bigint not null references public.shining_brows_student_database(id),
  mode text not null check (mode in ('sandbox','live')),
  amount numeric(12,2) not null check(amount>0),
  items jsonb not null,
  delivery jsonb not null,
  state text not null default 'starting' check(state in ('starting','pending','review','paid','failed','expired')),
  token text unique,
  page_url text,
  payment_id text,
  acknowledged_at timestamptz,
  order_id text,
  created_at timestamptz not null default now(),
  unique(mode,payment_id)
);
create unique index one_active_payment on public.expert_payments(student_id,mode)
  where state in ('starting','pending','review') or (state='paid' and acknowledged_at is null);
create table public.expert_campaign_choices (
  student_id bigint primary key references public.shining_brows_student_database(id) on delete cascade,
  whatsapp boolean not null default false,
  phone text,
  push boolean not null default false,
  push_token text unique,
  updated_at timestamptz not null default now(),
  notice_version text not null
);
alter table public.expert_delivery enable row level security;
alter table public.expert_payments enable row level security;
alter table public.expert_campaign_choices enable row level security;
revoke all on public.expert_delivery, public.expert_payments, public.expert_campaign_choices from public,anon,authenticated;
grant select,insert,update on public.expert_delivery, public.expert_payments, public.expert_campaign_choices to service_role;

-- A callback and an app refresh may finish at the same time.
create or replace function public.complete_expert_payment(p_id uuid, p_payment text,p_amount numeric,p_mode text)
returns text language plpgsql security invoker set search_path='' as $$
declare
  receipt public.expert_payments%rowtype;
  ref text;
  summary text;
  units integer;
begin
  select * into strict receipt from public.expert_payments where id=p_id for update;
  if receipt.state not in ('pending','review') or receipt.mode is distinct from p_mode or receipt.amount is distinct from p_amount
    or nullif(p_payment,'') is null then return null; end if;
  if receipt.mode='live' then
    select string_agg((x->>'qty')||' × '||(x->>'name'), E'\n'),sum((x->>'qty')::int)
      into summary,units from jsonb_array_elements(receipt.items) x;
    insert into public.orders(student_id,phone,order_text,items,status,created_at,notes,total_qty)
    values (receipt.student_id,receipt.delivery->>'phone',summary,receipt.items,'new',now(),
      'iyzico · '||p_payment||' · '||receipt.amount||' TRY',units)
    returning id::text into ref;
  else
    ref:='TEST-'||left(p_id::text,8);
  end if;
  update public.expert_payments set state='paid',payment_id=p_payment,order_id=ref,page_url=null where id=p_id;
  return ref;
end $$;
revoke all on function public.complete_expert_payment(uuid,text,numeric,text) from public,anon,authenticated;
grant execute on function public.complete_expert_payment(uuid,text,numeric,text) to service_role;
commit;
