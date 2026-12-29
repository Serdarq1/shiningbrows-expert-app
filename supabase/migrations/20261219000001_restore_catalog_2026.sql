-- FiyatListesi.pdf (2026). Bundle IDs are sequence-generated. Match by catalog name.
begin;
set local lock_timeout='5s';
do $restore$
declare n integer;
begin
update public.products p set price=v.current_price
from (values
('Brow Henna Medium', 2900, 1400),
('Brow Henna Dark', 2900, 1400),
('Brow Henna Light', 2900, 1400),
('Hybrid Remover', 6250, 4250),
('Saç & Kaş Vitamini', 6750, 4500),
('Vitamin Hair Elixir', 1490, 990),
('Vitamin Home Serum', 1350, 950),
('Intensive Repairing Care Cream', 1450, 950),
('3+1 Shining Vitamin', 20250, 13500),
('3+1 Shining Remover', 18750, 12750),
('3+1 Shining Henna Dark Brown', 8700, 4200),
('3+1 Shining Henna Medium Brown', 8700, 4200),
('3+1 Shining Henna Light Brown', 8700, 4200),
('5+1 Vitamin Home Serum', 6750, 4750),
('5+1 Intensive Repairing Care Cream', 7250, 4750),
('5+1 Vitamin Hair Elixir', 7450, 4950)
) as v(name,upcoming,current_price)
where p.name=v.name and p.price in (v.upcoming,v.current_price);
get diagnostics n = row_count;
if n<>16 then raise exception 'unexpected product names or prices'; end if;
end $restore$;
commit;
