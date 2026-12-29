BEGIN;
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '8s';
-- Mobile and web traffic goes through the Expert API using service_role.
ALTER POLICY "Allow anon read/write for photos" ON public.photos TO service_role;
DO $rls$
DECLARE
  t text;
  r text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'banners',
    'books',
    'campaigns',
    'education_content',
    'faqs',
    'orders',
    'photo_feedbacks',
    'photo_reactions',
    'photos',
    'product_contents',
    'products',
    'quick_tips',
    'rules',
    'shining_brows_student_database',
    'workshop_access',
    'workshop_join_sessions',
    'workshop_live_attendance',
    'workshop_live_events',
    'workshop_signups',
    'workshops'
  ] LOOP
    EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.%I FROM anon, authenticated', t);
    FOREACH r IN ARRAY ARRAY['anon','authenticated'] LOOP
      IF has_table_privilege(r, format('public.%I', t), 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR EXISTS (SELECT FROM pg_roles WHERE rolname=r AND rolbypassrls)
      THEN RAISE EXCEPTION 'Unexpected access for % to %', r,t;
      END IF;
    END LOOP;
    FOREACH r IN ARRAY ARRAY['SELECT','INSERT','UPDATE','DELETE'] LOOP
      IF NOT has_table_privilege('service_role',format('public.%I',t),r)
        OR NOT EXISTS (SELECT FROM pg_roles WHERE rolname='service_role' AND rolbypassrls)
      THEN RAISE EXCEPTION 'Backend missing % on %',r,t;
      END IF;
    END LOOP;
  END LOOP;
END
$rls$;
COMMIT;
