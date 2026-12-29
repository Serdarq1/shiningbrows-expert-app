-- Normalize new contacts on every write path. No backfill or change to reward approvals.
begin;
set local lock_timeout = '4s';
create or replace function public.sb_format_contact_phone()
returns trigger language plpgsql security invoker set search_path = '' as $$
declare
  n text;
begin
  if tg_op = 'UPDATE' and new.phone is not distinct from old.phone then
    return new;
  end if;
  if new.phone is null then return new; end if;
  n := regexp_replace(translate(new.phone, chr(160) || chr(8239) || '–‑', '    '),
                      '[[:space:]().-]', '', 'g');
  if n = '' and new.phone !~ '[().-]' then
    new.phone := '';
    return new;
  end if;

  -- Accept international access prefix, domestic trunk zero and the +05 typo.
  if n ~ '^00[1-9]' then n := '+' || substr(n, 3); end if;
  if n ~ '^([+]?90|[+]?0|[+]?900)?[2-5][0-9]{9}$' then
    -- Bare national numbers use the Turkish default. Explicit foreign codes stay intact.
    n := '+90' || right(n, 10);
  elsif n ~ '^[+]9940[1-9][0-9]{8}$' then
    n := '+994' || right(n, 9);
  elsif n ~ '^[+]310[1-9][0-9]{8}$' then
    n := '+31' || right(n, 9);
  elsif n ~ '^[+]490[1-9][0-9]{6,10}$' then
    n := '+49' || substr(n, 5);
  elsif n ~ '^[+]430[1-9][0-9]{6,11}$' then
    n := '+43' || substr(n, 5);
  end if;

  -- Reject ambiguous, incomplete or double-prefixed input instead of guessing a contact.
  if n !~ '^[+][1-9][0-9]{7,14}$'
     or (n like '+90%' and n !~ '^[+]90[2-5][0-9]{9}$') then
    raise exception using errcode = '22023',
      message = 'Geçersiz telefon numarası. Ülke koduyla girin (ör. +90 5XX XXX XX XX).';
  end if;
  new.phone := n;
  return new;
end;
$$;
revoke all on function public.sb_format_contact_phone() from public, anon, authenticated;

drop trigger if exists sb_normalize_contact_phone on public.shining_brows_student_database;
create trigger sb_normalize_contact_phone
before insert or update of phone on public.shining_brows_student_database
for each row
execute function public.sb_format_contact_phone();
commit;
