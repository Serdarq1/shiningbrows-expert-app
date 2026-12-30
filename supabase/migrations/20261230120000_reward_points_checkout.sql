begin;
set local lock_timeout = '4s';

alter table public.expert_payments
  drop constraint if exists expert_payments_amount_check;

alter table public.expert_payments
  add constraint expert_payments_amount_check check (amount >= 0);

alter table public.expert_payments
  add column if not exists points_used bigint not null default 0 check (points_used >= 0),
  add column if not exists points_discount numeric(12,2) not null default 0 check (points_discount >= 0),
  add column if not exists reward_client_id uuid,
  add column if not exists points_state text not null default 'none'
    check (points_state in ('none', 'held', 'committed', 'released'));

create or replace function public.complete_expert_payment(
  p_id uuid,
  p_payment text,
  p_amount numeric,
  p_mode text
)
returns text
language plpgsql
security invoker
set search_path = ''
as $$
declare
  receipt public.expert_payments%rowtype;
  ref text;
  summary text;
  units integer;
  order_notes text;
  is_full_points boolean;
begin
  select * into strict receipt from public.expert_payments where id = p_id for update;
  is_full_points := (receipt.amount = 0 and coalesce(receipt.points_used, 0) > 0);

  if is_full_points then
    if receipt.state not in ('starting', 'pending', 'review')
       or receipt.mode is distinct from p_mode
       or receipt.amount is distinct from p_amount
       or receipt.order_id is not null
       or receipt.payment_id is not null
       or nullif(p_payment, '') is null then
      return null;
    end if;
  else
    if receipt.state not in ('pending', 'review', 'failed', 'expired')
       or receipt.mode is distinct from p_mode
       or receipt.amount is distinct from p_amount
       or receipt.token is null
       or receipt.order_id is not null
       or receipt.payment_id is not null
       or nullif(p_payment, '') is null then
      return null;
    end if;
  end if;

  if receipt.mode = 'live' then
    select string_agg((x->>'qty') || ' × ' || (x->>'name'), E'\n'),
           sum((x->>'qty')::int)
      into summary, units
    from jsonb_array_elements(receipt.items) x;

    if is_full_points then
      order_notes := 'Ödül puanı · ' || receipt.points_used || ' Puan';
    elsif coalesce(receipt.points_used, 0) > 0 then
      order_notes := 'iyzico · ' || p_payment || ' · ' || receipt.amount || ' TRY + ' || receipt.points_used || ' Puan';
    else
      order_notes := 'iyzico · ' || p_payment || ' · ' || receipt.amount || ' TRY';
    end if;

    insert into public.orders(student_id, phone, order_text, items, status, created_at, notes, total_qty)
    values (
      receipt.student_id,
      receipt.delivery->>'phone',
      summary,
      receipt.items,
      'new',
      now(),
      order_notes,
      units
    )
    returning id::text into ref;
  else
    ref := 'TEST-' || left(p_id::text, 8);
  end if;

  update public.expert_payments
  set state = 'paid',
      released_at = case
        when state in ('failed', 'expired') then coalesce(released_at, now())
        else released_at
      end,
      payment_id = p_payment,
      order_id = ref,
      page_url = null
  where id = p_id;

  return ref;
end;
$$;

revoke all on function public.complete_expert_payment(uuid, text, numeric, text) from public, anon, authenticated;
grant execute on function public.complete_expert_payment(uuid, text, numeric, text) to service_role;

notify pgrst, 'reload schema';
commit;
