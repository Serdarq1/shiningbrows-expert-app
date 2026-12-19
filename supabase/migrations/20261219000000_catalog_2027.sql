-- The mobile cart counts one bundle as one SKU. Do not multiply its price again.
begin;
set local lock_timeout = '4s';
lock table public.products in share row exclusive mode;
do $catalog$
declare
  item record;
  base public.products%rowtype;
  bundle text;
  intro text;
  details text;
  matches int;
begin
  for item in select * from (values
    (6, 'Saç & Kaş Vitamini', 'Shining Vitamin', '50–60 uygulamalık', 4500, 6750, 3, 20250),
    (5, 'Hybrid Remover', 'Shining Remover', '30–35 uygulamalık', 4250, 6250, 3, 18750),
    (2, 'Brow Henna Dark', 'Shining Henna Dark Brown', '10–15 uygulamalık', 1400, 2900, 3, 8700),
    (1, 'Brow Henna Medium', 'Shining Henna Medium Brown', '10–15 uygulamalık', 1400, 2900, 3, 8700),
    (4, 'Brow Henna Light', 'Shining Henna Light Brown', '10–15 uygulamalık', 1400, 2900, 3, 8700),
    (9, 'Vitamin Home Serum', 'Vitamin Home Serum', 'Tek paket', 950, 1350, 5, 6750),
    (10, 'Intensive Repairing Care Cream', 'Intensive Repairing Care Cream', 'Tek paket', 950, 1450, 5, 7250),
    (8, 'Vitamin Hair Elixir', 'Vitamin Hair Elixir', 'Tek paket', 990, 1490, 5, 7450)
  ) as v(pid,original,label,coverage,old_price,unit_price,paid,total)
  loop
    select * into strict base from public.products where id=item.pid and name=item.original;
    if base.price is null or base.price not in (item.old_price,item.unit_price) or item.paid*item.unit_price<>item.total then
      raise exception 'Unexpected catalog price for %', item.original;
    end if;
    intro := item.coverage || case when item.label<>item.original then ' · '||item.label else '' end || E'\n\n';
    details := coalesce(base.short_description,'');
    if starts_with(details,intro) then details := substr(details,length(intro)+1); end if;
    update public.products set price=item.unit_price, short_description=intro||details where id=base.id;
    bundle := item.paid||'+1 '||item.label;
    select count(*) into matches from public.products where name=bundle;
    if matches=0 then
      insert into public.products(name,price,short_description,usage,steps)
        values(bundle,item.total,format('%s adet · 1 adet hediye',item.paid+1)||E'\n\n'||
          case when item.coverage='Tek paket' then '' else 'Her biri '||item.coverage||E'.\n\n' end||
          details,base.usage,base.steps);
    elsif matches<>1 or not exists(select 1 from public.products where name=bundle and price=item.total) then
      raise exception 'Conflicting package %', bundle;
    end if;
  end loop;
end $catalog$;
commit;
