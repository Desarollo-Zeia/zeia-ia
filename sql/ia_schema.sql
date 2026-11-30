-- =====================================================================
-- Esquema `ia`: datos por empresa para el chat de CLIENTES (api_cliente.py)
-- =====================================================================
-- Crea:
--   ia_owner  (NOLOGIN) dueño de las vistas; SELECT solo en las tablas usadas
--   ia_reader (LOGIN)   rol con el que se conecta zeia-ia para clientes;
--                       solo ve las vistas de `ia`, nunca `public`
--   esquema ia          vistas con los MISMOS nombres que las tablas de public,
--                       filtradas por la variable de transacción ia.enterprise_ids
--
-- zeia-ia ejecuta en cada consulta:  SET LOCAL ia.enterprise_ids = '13';
-- Sin esa variable las vistas devuelven 0 filas (falla cerrado).
--
-- Ejecutar como postgres (primero en la copia LOCAL):
--   psql -h 127.0.0.1 -p 5432 -U postgres -d energy -v ON_ERROR_STOP=1 ^
--        -v ia_reader_password=LA_CLAVE -f sql/ia_schema.sql
-- Revertir: sql/ia_schema_revert.sql
-- =====================================================================

BEGIN;

CREATE ROLE ia_owner NOLOGIN;
CREATE ROLE ia_reader LOGIN PASSWORD :'ia_reader_password';
ALTER ROLE ia_reader SET default_transaction_read_only = on;
ALTER ROLE ia_reader SET statement_timeout = '120s';
ALTER ROLE ia_reader SET search_path = ia;

CREATE SCHEMA ia AUTHORIZATION ia_owner;

GRANT USAGE ON SCHEMA public TO ia_owner;
GRANT SELECT ON
  public.enterprises_enterprise, public.enterprises_energyheadquarter,
  public.enterprises_electricalpanel, public.devices_device,
  public.enterprises_measurementpoint, public.enterprises_clampassignment,
  public.readings_reading, public.alerts_alert, public.alerts_alertthreshold,
  public.alerts_energythresholdprofile, public.enterprises_billingcycle,
  public.enterprises_billingdata, public.enterprises_power
TO ia_owner;

SET ROLE ia_owner;

-- Empresas permitidas en ESTA transacción ({} si no se fijó)
CREATE FUNCTION ia.enterprise_ids() RETURNS int[] LANGUAGE sql STABLE AS $$
  SELECT COALESCE(
    string_to_array(NULLIF(current_setting('ia.enterprise_ids', true), ''), ',')::int[],
    '{}'::int[])
$$;

CREATE VIEW ia.enterprises_enterprise WITH (security_barrier) AS
  SELECT t.* FROM public.enterprises_enterprise t
  WHERE t.id = ANY (ia.enterprise_ids());

-- Sin home_assistant_webhook (URL secreta)
CREATE VIEW ia.enterprises_energyheadquarter WITH (security_barrier) AS
  SELECT t.id, t.created_at, t.modified_at, t.name, t.is_active, t.energy_provider,
         t.supply_number, t.tariff_rating, t.reactive_energy_capacitive,
         t.first_max_demand_last_six_months, t.second_max_demand_last_six_months,
         t.billing_data_id, t.enterprise_id, t.water_discharge_factor
  FROM public.enterprises_energyheadquarter t
  WHERE t.enterprise_id = ANY (ia.enterprise_ids());

CREATE VIEW ia.enterprises_electricalpanel WITH (security_barrier) AS
  SELECT t.* FROM public.enterprises_electricalpanel t
  WHERE t.energy_headquarter_id IN (SELECT id FROM ia.enterprises_energyheadquarter);

CREATE VIEW ia.devices_device WITH (security_barrier) AS
  SELECT t.* FROM public.devices_device t
  WHERE t.electrical_panel_id IN (SELECT id FROM ia.enterprises_electricalpanel);

CREATE VIEW ia.enterprises_measurementpoint WITH (security_barrier) AS
  SELECT t.* FROM public.enterprises_measurementpoint t
  WHERE t.device_id IN (SELECT id FROM ia.devices_device);

CREATE VIEW ia.enterprises_clampassignment WITH (security_barrier) AS
  SELECT t.* FROM public.enterprises_clampassignment t
  WHERE t.measurement_point_id IN (SELECT id FROM ia.enterprises_measurementpoint);

CREATE VIEW ia.readings_reading WITH (security_barrier) AS
  SELECT t.* FROM public.readings_reading t
  WHERE t.measurement_point_id IN (SELECT id FROM ia.enterprises_measurementpoint);

CREATE VIEW ia.alerts_alert WITH (security_barrier) AS
  SELECT a.* FROM public.alerts_alert a
  WHERE EXISTS (
    SELECT 1 FROM public.readings_reading r
    WHERE r.id = a.reading_id
      AND r.measurement_point_id IN (SELECT id FROM ia.enterprises_measurementpoint));

-- Sin email_recipients / whatsapp_recipients (datos personales)
CREATE VIEW ia.alerts_alertthreshold WITH (security_barrier) AS
  SELECT t.id, t.name, t.alert_type, t.threshold_value, t.measurement, t.is_active,
         t.electrical_panel_id, t.energy_headquarter_id, t.enterprise_id,
         t.measurement_point_id, t.created_at, t.description, t.modified_at,
         t.email_sending, t.whatsapp_sending, t.enabled_subtypes,
         t.average_margin_percent, t.measurement_point_water_id
  FROM public.alerts_alertthreshold t
  WHERE t.enterprise_id = ANY (ia.enterprise_ids())
     OR t.energy_headquarter_id IN (SELECT id FROM ia.enterprises_energyheadquarter)
     OR t.electrical_panel_id   IN (SELECT id FROM ia.enterprises_electricalpanel)
     OR t.measurement_point_id  IN (SELECT id FROM ia.enterprises_measurementpoint);

CREATE VIEW ia.alerts_energythresholdprofile WITH (security_barrier) AS
  SELECT t.* FROM public.alerts_energythresholdprofile t
  WHERE t.enterprise_id = ANY (ia.enterprise_ids())
     OR t.energy_headquarter_id IN (SELECT id FROM ia.enterprises_energyheadquarter)
     OR t.measurement_point_id  IN (SELECT id FROM ia.enterprises_measurementpoint);

CREATE VIEW ia.enterprises_billingcycle WITH (security_barrier) AS
  SELECT t.* FROM public.enterprises_billingcycle t
  WHERE t.energy_headquarter_id IN (SELECT id FROM ia.enterprises_energyheadquarter);

CREATE VIEW ia.enterprises_power WITH (security_barrier) AS
  SELECT t.* FROM public.enterprises_power t
  WHERE t.energy_headquarter_id IN (SELECT id FROM ia.enterprises_energyheadquarter);

CREATE VIEW ia.enterprises_billingdata WITH (security_barrier) AS
  SELECT t.* FROM public.enterprises_billingdata t
  WHERE t.id IN (SELECT billing_data_id FROM ia.enterprises_energyheadquarter);

RESET ROLE;

GRANT USAGE ON SCHEMA ia TO ia_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA ia TO ia_reader;
GRANT EXECUTE ON FUNCTION ia.enterprise_ids() TO ia_reader;

-- El LLM no debe poder cambiar ia.enterprise_ids con SELECT set_config(...).
-- (zeia-ia usa la sentencia SET LOCAL, que no necesita este permiso.)
-- Los superusuarios no se ven afectados; a los demás roles con login que ya
-- existen (p. ej. zeia_agent) se les devuelve el permiso explícitamente.
REVOKE EXECUTE ON FUNCTION pg_catalog.set_config(text, text, boolean) FROM PUBLIC;
DO $$
DECLARE r record;
BEGIN
  FOR r IN SELECT rolname FROM pg_roles
           WHERE rolcanlogin AND NOT rolsuper AND rolname <> 'ia_reader'
  LOOP
    EXECUTE format('GRANT EXECUTE ON FUNCTION pg_catalog.set_config(text, text, boolean) TO %I',
                   r.rolname);
  END LOOP;
END $$;

COMMIT;
