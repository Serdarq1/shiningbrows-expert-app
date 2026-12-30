begin;
create extension if not exists pg_cron;
create extension if not exists pg_net;
create function sb_reconciliation.dispatch() returns void
language plpgsql set search_path='' as $$
declare
  p record;
  nonce uuid;
begin
  delete from sb_reconciliation.tickets where expires<=now();
  for p in select id,created_at from public.expert_payments
    where mode='live' and token is not null and order_id is null and payment_id is null
      and state in ('pending','review','failed','expired')
      and created_at > now()-interval '72 hours'
      and coalesce(next_check_at,created_at+interval '2 minutes') <= now()
    order by coalesce(next_check_at,created_at) limit 2 for update skip locked
  loop
    nonce := gen_random_uuid();
    insert into sb_reconciliation.tickets values(nonce,p.id,now()+interval '90 seconds');
    update public.expert_payments set next_check_at=now()+case
      when last_check_at is null then interval '2 minutes'
      when p.created_at>now()-interval '30 minutes' then interval '3 minutes'
      when p.created_at>now()-interval '3 hours' then interval '15 minutes'
      else interval '2 hours' end where id=p.id;
    perform net.http_post(url:='https://experts.shiningbrowsacademy.com/api/checkout/reconcile',
      headers:=jsonb_build_object('Content-Type','application/json','X-Checkout-Ticket',nonce),
      body:='{}'::jsonb,timeout_milliseconds:=60000);
  end loop;
end;
$$;
revoke all on function sb_reconciliation.dispatch() from public,anon,authenticated;
select cron.schedule('sb-checkout-reconciliation','* * * * *','select sb_reconciliation.dispatch()');
commit;
