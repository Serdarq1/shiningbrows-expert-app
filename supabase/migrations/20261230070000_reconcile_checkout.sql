begin;
set local lock_timeout='4s';
alter table public.expert_payments add column next_check_at timestamptz,
  add column last_check_at timestamptz, add column last_check_result text,
  add column receipt_result jsonb;
create index expert_payment_retry on public.expert_payments(created_at)
  where mode='live' and token is not null and state <> 'paid';

-- Only a single-use random ticket reaches the worker. Never send a service key.
create schema if not exists sb_reconciliation;
revoke all on schema sb_reconciliation from public,anon,authenticated;
create table sb_reconciliation.tickets (
  ticket uuid primary key, checkout uuid not null unique references public.expert_payments(id) on delete cascade,
  expires timestamptz not null
);
create function public.consume_checkout_ticket(p_ticket uuid) returns uuid
language sql security definer set search_path='' as $$
  delete from sb_reconciliation.tickets where ticket=p_ticket and expires>now() returning checkout;
$$;
revoke all on function public.consume_checkout_ticket(uuid) from public,anon,authenticated;
grant execute on function public.consume_checkout_ticket(uuid) to service_role;

create or replace function public.complete_expert_payment(p_id uuid, p_payment text,p_amount numeric,p_mode text)
returns text language plpgsql security invoker set search_path='' as $$
declare
  receipt public.expert_payments%rowtype;
  ref text;
  summary text;
  units integer;
begin
  select * into strict receipt from public.expert_payments where id=p_id for update;
  if receipt.state not in ('pending','review','failed','expired') or receipt.mode is distinct from p_mode or receipt.amount is distinct from p_amount
    or receipt.token is null or receipt.order_id is not null or receipt.payment_id is not null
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
  update public.expert_payments set state='paid',
    -- Old checkouts must not displace a newer active cart.
    released_at=case when state in ('failed','expired') then coalesce(released_at,now()) else released_at end,
    payment_id=p_payment,order_id=ref,page_url=null where id=p_id;
  return ref;
end $$;
revoke all on function public.complete_expert_payment(uuid,text,numeric,text) from public,anon,authenticated;
grant execute on function public.complete_expert_payment(uuid,text,numeric,text) to service_role;
notify pgrst,'reload schema';
commit;
