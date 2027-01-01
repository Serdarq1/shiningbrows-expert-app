-- Apply Shining Brows 2027 official pricing across all 16 SKUs (singles + 3+1 / 5+1 bundles)
-- and deactivate the ended 2026 third-anniversary banner.
begin;
set local lock_timeout = '4s';

update public.products set price = v.new_price
from (values
  (6,  6750),   -- Saç & Kaş Vitamini (Shining Vitamin)
  (11, 20250),  -- 3+1 Shining Vitamin
  (5,  6250),   -- Hybrid Remover (Shining Remover)
  (12, 18750),  -- 3+1 Shining Remover
  (2,  2900),   -- Brow Henna Dark (Shining Henna Dark Brown)
  (13, 8700),   -- 3+1 Shining Henna Dark Brown
  (1,  2900),   -- Brow Henna Medium (Shining Henna Medium Brown)
  (14, 8700),   -- 3+1 Shining Henna Medium Brown
  (4,  2900),   -- Brow Henna Light (Shining Henna Light Brown)
  (15, 8700),   -- 3+1 Shining Henna Light Brown
  (9,  1350),   -- Vitamin Home Serum
  (16, 6750),   -- 5+1 Vitamin Home Serum
  (10, 1450),   -- Intensive Repairing Care Cream
  (17, 7250),   -- 5+1 Intensive Repairing Care Cream
  (8,  1490),   -- Vitamin Hair Elixir
  (18, 7450)    -- 5+1 Vitamin Hair Elixir
) as v(id, new_price)
where public.products.id = v.id;

-- Deactivate the ended 2026 anniversary banner in public.banners.
update public.banners
set is_active = false
where image_url like '%3-yil-2026%';

commit;
