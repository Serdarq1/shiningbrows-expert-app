begin;

alter table public.products
  add column if not exists image_urls jsonb not null default '[]'::jsonb;

commit;
