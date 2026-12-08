-- Prices are only shown to experts based in Türkiye (country = 'TR').
-- KKTC also uses +90, so the phone number can't decide this.
-- Existing experts start as 'TR': set KKTC experts to 'CY' and others to their ISO code.
-- New experts have no country (no prices) until an admin sets it.
alter table if exists public.shining_brows_student_database
  add column if not exists country text;

update public.shining_brows_student_database
  set country = 'TR'
  where country is null;
