-- Manual web orders have no associated payment. Live checkout uses the private payment snapshot.
ALTER TABLE public.orders ADD COLUMN IF NOT EXISTS billing jsonb;
