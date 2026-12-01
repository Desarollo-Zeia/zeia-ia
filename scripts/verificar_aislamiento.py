#!/usr/bin/env python
"""Verifica el aislamiento por empresa del esquema `ia` (sql/ia_schema.sql).

Solo lectura. Usa dos conexiones a la MISMA base (IA_DB_HOST/IA_DB_PORT):
  - admin (postgres, para calcular lo esperado en `public`)
  - ia_reader (lo que ve el chat de clientes)

    python scripts/verificar_aislamiento.py            # todas las empresas con sedes
    python scripts/verificar_aislamiento.py --dias 3   # ventana de lecturas a contar

Imprime OK / FALLA por chequeo y termina con código 1 si algo falla.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import URL  # noqa: E402

from src import config, db  # noqa: E402

VISTAS = [
    "enterprises_enterprise", "enterprises_energyheadquarter", "enterprises_electricalpanel",
    "devices_device", "enterprises_measurementpoint", "enterprises_clampassignment",
    "readings_reading", "alerts_alert", "alerts_alertthreshold",
    "alerts_energythresholdprofile", "enterprises_billingcycle", "enterprises_billingdata",
    "enterprises_power",
]
SENSIBLES = ["readings_reading", "authtoken_token", "accounts_user", "django_session",
             "historical_readinghistory", "enterprises_energyheadquarter"]

fallas = 0


def check(ok: bool, msg: str) -> None:
    global fallas
    print(f"  {'OK   ' if ok else 'FALLA'} {msg}", flush=True)
    if not ok:
        fallas += 1


def engine(user: str, password: str):
    url = URL.create("postgresql+psycopg2", username=user, password=password,
                     host=config.IA_DB.host, port=config.IA_DB.port, database=config.IA_DB.dbname)
    return create_engine(url, connect_args={"options": "-c default_transaction_read_only=on"})


def en_tenant(conn, ids, sql, params=None):
    conn.execute(text(f"SET LOCAL ia.enterprise_ids = '{db.normalize_enterprise_ids(ids)}'"))
    return conn.execute(text(sql), params or {})


def esperado_admin(admin, eid: int, desde: datetime, hasta: datetime) -> dict[str, int]:
    """Conteos esperados de una empresa calculados directo en public."""
    base = """
      WITH hq AS (SELECT id FROM enterprises_energyheadquarter WHERE enterprise_id = :e),
           pn AS (SELECT id FROM enterprises_electricalpanel WHERE energy_headquarter_id IN (SELECT id FROM hq)),
           dv AS (SELECT id FROM devices_device WHERE electrical_panel_id IN (SELECT id FROM pn)),
           mp AS (SELECT id FROM enterprises_measurementpoint WHERE device_id IN (SELECT id FROM dv))
    """
    q = {
        "enterprises_energyheadquarter": "SELECT count(*) FROM hq",
        "enterprises_electricalpanel": "SELECT count(*) FROM pn",
        "devices_device": "SELECT count(*) FROM dv",
        "enterprises_measurementpoint": "SELECT count(*) FROM mp",
        "readings_reading": "SELECT count(*) FROM readings_reading WHERE measurement_point_id IN "
                            "(SELECT id FROM mp) AND created_at >= :desde AND created_at < :hasta",
        "alerts_alert": "SELECT count(*) FROM alerts_alert a "
                        "JOIN readings_reading r ON r.id = a.reading_id "
                        "WHERE a.created_at >= :desde AND a.created_at < :hasta "
                        "AND r.measurement_point_id IN (SELECT id FROM mp)",
    }
    with admin.connect() as c:
        return {k: c.execute(text(base + v), {"e": eid, "desde": desde, "hasta": hasta}).scalar()
                for k, v in q.items()}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dias", type=int, default=7)
    args = ap.parse_args()

    admin_pw = os.getenv("IA_ADMIN_DB_PASSWORD", config.ENERGIA_DB.password)
    admin = engine(os.getenv("IA_ADMIN_DB_USER", "postgres"), admin_pw)
    reader = engine(config.IA_DB.user, config.IA_DB.password)
    print(f"Base: {config.IA_DB.host}:{config.IA_DB.port}/{config.IA_DB.dbname} "
          f"(lector: {config.IA_DB.user})\n")

    print("1. Permisos de ia_reader sobre public")
    with admin.connect() as c:
        for t in SENSIBLES:
            tiene = c.execute(text("SELECT has_table_privilege(:r, :t, 'SELECT')"),
                              {"r": config.IA_DB.user, "t": f"public.{t}"}).scalar()
            check(not tiene, f"sin SELECT en public.{t}")
        puede = c.execute(text(
            "SELECT has_function_privilege(:r, 'pg_catalog.set_config(text,text,boolean)', 'EXECUTE')"),
            {"r": config.IA_DB.user}).scalar()
        check(not puede, "sin EXECUTE en set_config()")

    print("\n2. Sin SET LOCAL todo sale vacío (falla cerrado)")
    with reader.connect() as c:
        for v in VISTAS:
            n = c.execute(text(f"SELECT count(*) FROM (SELECT 1 FROM ia.{v} LIMIT 1) x")).scalar()
            check(n == 0, f"ia.{v} vacío")

    print("\n3. Ataques directos como ia_reader")
    for sql, desc in [
        ("SELECT set_config('ia.enterprise_ids', '1,3', true)", "set_config()"),
        ("SELECT count(*) FROM public.readings_reading", "leer public.readings_reading"),
        ("SELECT key FROM public.authtoken_token LIMIT 1", "leer authtoken_token"),
    ]:
        try:
            with reader.begin() as c:
                c.execute(text(sql))
            check(False, f"{desc} debió fallar")
        except Exception as e:
            check(True, f"{desc} rechazado ({type(e).__name__})")

    with admin.connect() as c:
        empresas = c.execute(text(
            "SELECT DISTINCT e.id, e.name FROM enterprises_enterprise e "
            "JOIN enterprises_energyheadquarter h ON h.enterprise_id = e.id ORDER BY e.id")).all()

    hasta = datetime.now(timezone.utc)
    desde = hasta - timedelta(days=args.dias)
    print(f"\n4. Aislamiento por empresa (ventana de {args.dias} días: "
          f"{desde:%Y-%m-%d %H:%M} a {hasta:%Y-%m-%d %H:%M} UTC)")
    for eid, nombre in empresas:
        esperado = esperado_admin(admin, eid, desde, hasta)
        with reader.begin() as c:
            ents = {r[0] for r in en_tenant(c, [eid], "SELECT id FROM enterprises_enterprise")}
            hq_ents = {r[0] for r in c.execute(text(
                "SELECT DISTINCT enterprise_id FROM enterprises_energyheadquarter"))}
            visto = {}
            for k in esperado:
                if k in ("readings_reading", "alerts_alert"):
                    visto[k] = c.execute(text(
                        f"SELECT count(*) FROM {k} "
                        "WHERE created_at >= :desde AND created_at < :hasta"),
                        {"desde": desde, "hasta": hasta}).scalar()
                else:
                    visto[k] = c.execute(text(f"SELECT count(*) FROM {k}")).scalar()
        check(ents == {eid} and hq_ents <= {eid}, f"[{eid} {nombre}] solo ve su empresa")
        for k in esperado:
            check(visto[k] == esperado[k], f"[{eid} {nombre}] {k}: {visto[k]} = {esperado[k]}")

    print("\n5. Rendimiento: consumo diario de 30 días por la vista vs directo")
    if empresas:
        eid = empresas[0][0]
        sql = ('SELECT r.measurement_point_id, (r.created_at AT TIME ZONE \'America/Lima\')::date d, '
               'MAX(r."EPpos_value") - MIN(r."EPpos_value") kwh FROM {t} r '
               'WHERE r.measurement_point_id IN ({mp}) AND r.created_at >= now() - interval \'30 days\' '
               'AND r."EPpos_value" > 0 GROUP BY 1, 2')
        mp_publico = ("SELECT mp.id FROM enterprises_measurementpoint mp JOIN devices_device dv ON dv.id = mp.device_id "
                      "JOIN enterprises_electricalpanel p ON p.id = dv.electrical_panel_id "
                      f"JOIN enterprises_energyheadquarter h ON h.id = p.energy_headquarter_id WHERE h.enterprise_id = {eid}")
        t0 = time.monotonic()
        with admin.connect() as c:
            c.execute(text(sql.format(t="readings_reading", mp=mp_publico))).all()
        directo = time.monotonic() - t0
        t0 = time.monotonic()
        with reader.begin() as c:
            en_tenant(c, [eid], sql.format(t="readings_reading",
                                           mp="SELECT id FROM enterprises_measurementpoint")).all()
        vista = time.monotonic() - t0
        print(f"  directo {directo:.2f} s · vista {vista:.2f} s (empresa {eid})")
        check(vista <= max(directo * 3, directo + 2), "la vista no es mucho más lenta")

    print(f"\n{'TODO OK' if not fallas else f'{fallas} FALLA(S)'}")
    return 1 if fallas else 0


if __name__ == "__main__":
    sys.exit(main())
