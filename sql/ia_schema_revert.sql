-- Revierte sql/ia_schema.sql (ejecutar como postgres):
--   psql -h 127.0.0.1 -p 5432 -U postgres -d energy -v ON_ERROR_STOP=1 -f sql/ia_schema_revert.sql
BEGIN;
DROP SCHEMA ia CASCADE;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM ia_owner;
REVOKE USAGE ON SCHEMA public FROM ia_owner;
DROP ROLE ia_reader;
DROP ROLE ia_owner;
GRANT EXECUTE ON FUNCTION pg_catalog.set_config(text, text, boolean) TO PUBLIC;
COMMIT;
