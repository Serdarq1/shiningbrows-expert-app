begin;
set local lock_timeout = '3s';

create table public.expert_shipment_notifications (
  order_id text not null,
  student_id bigint not null,
  channel text not null check (channel in ('email','push')),
  state text not null default 'pending' check (state in ('pending','claimed','accepted','skipped','unconfirmed','historical')),
  created_at timestamptz not null default now(),
  claimed_at timestamptz,
  primary key (order_id, channel)
);
alter table public.expert_shipment_notifications enable row level security;
revoke all on public.expert_shipment_notifications from public, anon, authenticated;
grant select, insert, update on public.expert_shipment_notifications to service_role;

create function public.queue_expert_shipment() returns trigger
language plpgsql set search_path = '' as $$
begin
  if new.student_id is not null and new.status = 'shipped'
     and lower(trim(coalesce(old.status, ''))) not in
       ('shipped','kargoda','kargoya verildi','kargoya_verildi','delivered','completed','ulaşıldı','ulasildi','teslim edildi') then
    insert into public.expert_shipment_notifications(order_id,student_id,channel)
      values (new.id::text,new.student_id,'email'),(new.id::text,new.student_id,'push')
    on conflict (order_id,channel) do nothing;
  end if;
  return new;
end;
$$;
revoke execute on function public.queue_expert_shipment() from public, anon, authenticated;
create trigger expert_shipment_after_status after update of status on public.orders
for each row execute function public.queue_expert_shipment();

-- Never notify old shipments, even when their status is later corrected.
insert into public.expert_shipment_notifications(order_id,student_id,channel,state)
select o.id::text,o.student_id,c.channel,'historical'
from public.orders o cross join (values ('email'),('push')) as c(channel)
where o.student_id is not null and lower(trim(o.status)) in
 ('shipped','kargoda','kargoya verildi','kargoya_verildi','delivered','completed','ulaşıldı','ulasildi','teslim edildi');
notify pgrst, 'reload schema';
commit;
