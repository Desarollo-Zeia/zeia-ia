"""Capa de acceso a datos con seguridad de solo lectura (multi-base).

Defensa en profundidad (aplica a CADA base):
1. Sesión Postgres con default_transaction_read_only=on y statement_timeout.
2. Validación sintáctica: solo se aceptan sentencias SELECT/WITH/EXPLAIN.
3. LIMIT automático si la consulta no lo trae, y truncado del resultado.

Cada base (energía / ambiental) tiene su propio engine y su propio túnel SSH.
"""
from __future__ import annotations

import re

import sqlparse
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, URL

from . import config, tunnel
from .config import DBConfig

FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|copy|"
    r"vacuum|analyze|call|execute|do|set|comment|refresh|reindex|cluster|"
    r"listen|notify|unlisten|lock|discard|prepare|deallocate)\b",
    re.IGNORECASE,
)
ALLOWED_STARTERS = {"select", "with", "explain", "show", "values", "table"}

_engines: dict[str, Engine] = {}


def get_engine(base: str | None = None) -> Engine:
    """Devuelve el engine de la base pedida ('energia' | 'ambiental')."""
    cfg = config.get_db_config(base or config.DEFAULT_BASE)
    # Re-verifica el túnel SSH en cada acceso: si el proceso ssh murió
    # (hibernación, corte de red), lo relanza antes de consultar.
    tunnel.ensure_tunnel(cfg.name)
    if cfg.name not in _engines:
        url = URL.create(
            "postgresql+psycopg2",
            username=cfg.user,
            password=cfg.password,
            host=cfg.host,
            port=cfg.port,
            database=cfg.dbname,
        )
        timeout_ms = (
            config.CLIENTE_DB_TIMEOUT_MS
            if cfg.name == config.IA_DB.name
            else 120000
        )
        _engines[cfg.name] = create_engine(
            url,
            pool_pre_ping=True,
            connect_args={
                "options": (
                    "-c default_transaction_read_only=on "
                    # El chat interno conserva 120s. El chat de clientes usa
                    # 45s: un mes completo se responde con billingcycle y una
                    # consulta cruda de un mes no debe bloquear la respuesta.
                    f"-c statement_timeout={timeout_ms} "
                    + ("-c search_path=ia " if cfg.name == config.IA_DB.name else "")
                    + f"-c application_name=zeia-agent-{cfg.name}"
                )
            },
        )
    return _engines[cfg.name]


class UnsafeQueryError(ValueError):
    pass


def validate_sql(sql: str) -> str:
    """Valida que el SQL sea de solo lectura. Devuelve el SQL limpio."""
    cleaned = sql.strip().rstrip(";").strip()
    if not cleaned:
        raise UnsafeQueryError("Consulta vacía.")

    statements = [s for s in sqlparse.split(cleaned) if s.strip()]
    if len(statements) != 1:
        raise UnsafeQueryError("Solo se permite una sentencia por consulta.")

    first = sqlparse.parse(statements[0])[0]
    first_token = next(
        (t for t in first.tokens if not t.is_whitespace and t.ttype not in sqlparse.tokens.Comment),
        None,
    )
    keyword = sqlparse.parse(statements[0])[0].get_type().lower()
    starter = (first_token.value if first_token else "").lower()
    if keyword not in ALLOWED_STARTERS and starter not in ALLOWED_STARTERS:
        raise UnsafeQueryError(
            f"Solo se permiten consultas de lectura (SELECT/WITH/EXPLAIN). Recibido: '{starter or keyword}'."
        )
    if FORBIDDEN.search(cleaned):
        raise UnsafeQueryError("La consulta contiene palabras clave no permitidas.")
    return cleaned


def _has_limit(sql: str) -> bool:
    return bool(re.search(r"\blimit\s+\d+", sql, re.IGNORECASE)) or bool(
        re.search(r"\bfetch\s+first\b", sql, re.IGNORECASE)
    )


# ---------- Modo cliente (api_cliente.py): rol ia_reader + esquema ia ----------
#
# La seguridad real está en la base (sql/ia_schema.sql): ia_reader solo ve las
# vistas de `ia`, filtradas por `SET LOCAL ia.enterprise_ids`, y no puede
# ejecutar set_config(). Esto es una segunda capa: rechazar a nivel de texto
# lo que intenta salir del esquema `ia` o tocar la variable de la empresa.
CLIENTE_FORBIDDEN = re.compile(
    r"(set_config|current_setting|\bpg_|information_schema|\bpublic\s*\.|"
    r"\bia_auth\b|dblink|\blo_|u&)",
    re.IGNORECASE,
)


def validate_sql_cliente(sql: str) -> str:
    """validate_sql() + restricciones del modo cliente."""
    cleaned = validate_sql(sql)
    if CLIENTE_FORBIDDEN.search(cleaned):
        raise UnsafeQueryError(
            "La consulta usa funciones o esquemas no permitidos. Usa solo las "
            "tablas del esquema de datos disponible."
        )
    return cleaned


def normalize_enterprise_ids(enterprise_ids) -> str:
    """'1,13' a partir de una lista de ids. Solo enteros positivos: el valor
    va dentro de un SET LOCAL (no admite parámetros) y nunca debe venir de
    texto del usuario."""
    ids = sorted({int(i) for i in enterprise_ids})
    if not ids or any(i <= 0 for i in ids):
        raise ValueError("enterprise_ids vacío o inválido")
    return ",".join(str(i) for i in ids)


def _tenant_conn(enterprise_ids):
    """Transacción en IA_DB con la empresa fijada SOLO para esa transacción."""
    ids = normalize_enterprise_ids(enterprise_ids)
    conn = get_engine(config.IA_DB.name).begin()
    return conn, ids


def run_query_cliente(sql: str, enterprise_ids, max_rows: int = 200,
                      max_chars: int = 12000) -> dict:
    """Como run_query(), pero como ia_reader y con la empresa del usuario."""
    safe_sql = validate_sql_cliente(sql)
    if not _has_limit(safe_sql) and safe_sql.lower().startswith(("select", "with", "table")):
        safe_sql = f"{safe_sql} LIMIT {max_rows + 1}"
    ctx, ids = _tenant_conn(enterprise_ids)
    with ctx as conn:
        conn.execute(text(f"SET LOCAL ia.enterprise_ids = '{ids}'"))
        # exec_driver_sql evita que SQLAlchemy interprete literales como
        # '00:00' como bind params (:00) en el SQL que escribe el LLM.
        result = conn.exec_driver_sql(safe_sql)
        columns = list(result.keys())
        rows = [list(r) for r in result.fetchmany(max_rows + 1)]
    return _format_result(columns, rows, max_rows, max_chars)


def query_cliente_interno(sql: str, enterprise_ids, params: dict | None = None) -> list[dict]:
    """SQL escrito por NOSOTROS (no por el LLM) con la empresa del usuario,
    p. ej. el contexto de sedes/puntos que se inyecta al prompt."""
    ctx, ids = _tenant_conn(enterprise_ids)
    with ctx as conn:
        conn.execute(text(f"SET LOCAL ia.enterprise_ids = '{ids}'"))
        result = conn.execute(text(sql), params or {})
        return [dict(r._mapping) for r in result]


def list_tables_cliente() -> list[dict]:
    return list_tables("ia", base=config.IA_DB.name)


def describe_table_cliente(table: str) -> dict:
    return describe_table("ia", table, base=config.IA_DB.name)


def _format_result(columns: list, rows: list, max_rows: int, max_chars: int) -> dict:
    truncated = len(rows) > max_rows
    rows = rows[:max_rows]

    # Serializar valores no JSON-friendly
    def norm(v):
        if v is None or isinstance(v, (int, float, str, bool)):
            return v
        return str(v)

    rows = [[norm(v) for v in row] for row in rows]

    out = {"columns": columns, "rows": rows, "row_count": len(rows), "truncated": truncated}
    text_repr = repr(out)
    if len(text_repr) > max_chars:
        # Recortar filas hasta caber
        while rows and len(repr(out)) > max_chars:
            rows = rows[: max(1, len(rows) // 2)]
            out = {"columns": columns, "rows": rows, "row_count": len(rows), "truncated": True}
        out["note"] = "Resultado recortado por tamaño; refina la consulta o agrega filtros/LIMIT."
    return out


def run_query(sql: str, base: str | None = None, max_rows: int = 200, max_chars: int = 12000) -> dict:
    """Ejecuta un SELECT seguro en la base pedida y devuelve dict con columnas,
    filas y metadatos."""
    safe_sql = validate_sql(sql)
    if not _has_limit(safe_sql) and safe_sql.lower().startswith(("select", "with", "table")):
        safe_sql = f"{safe_sql} LIMIT {max_rows + 1}"

    with get_engine(base).connect() as conn:
        # Igual que en modo cliente: el SQL lo escribe el LLM y puede tener
        # literales con ":" (p. ej. '00:00'), que no son bind params.
        result = conn.exec_driver_sql(safe_sql)
        columns = list(result.keys())
        rows = [list(r) for r in result.fetchmany(max_rows + 1)]

    return _format_result(columns, rows, max_rows, max_chars)


# ---------- Utilidades de introspección (usadas por las herramientas) ----------

def list_schemas(base: str | None = None) -> list[str]:
    q = """
        SELECT schema_name
        FROM information_schema.schemata
        WHERE schema_name NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
        ORDER BY schema_name
    """
    with get_engine(base).connect() as conn:
        return [r[0] for r in conn.execute(text(q))]


def list_tables(schema: str, base: str | None = None) -> list[dict]:
    q = text("""
        SELECT table_name, table_type
        FROM information_schema.tables
        WHERE table_schema = :schema
        ORDER BY table_name
    """)
    with get_engine(base).connect() as conn:
        return [
            {"table": r[0], "type": r[1]}
            for r in conn.execute(q, {"schema": schema})
        ]


def describe_table(schema: str, table: str, base: str | None = None) -> dict:
    cols_q = text("""
        SELECT column_name, data_type, is_nullable, column_default
        FROM information_schema.columns
        WHERE table_schema = :schema AND table_name = :table
        ORDER BY ordinal_position
    """)
    pk_q = text("""
        SELECT kcu.column_name
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
          ON tc.constraint_name = kcu.constraint_name
         AND tc.table_schema = kcu.table_schema
         AND tc.table_name = kcu.table_name
        WHERE tc.constraint_type = 'PRIMARY KEY'
          AND tc.table_schema = :schema AND tc.table_name = :table
    """)
    fk_q = text("""
        SELECT kcu.column_name, ccu.table_schema AS ref_schema,
               ccu.table_name AS ref_table, ccu.column_name AS ref_column
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
          ON tc.constraint_name = kcu.constraint_name
         AND tc.table_schema = kcu.table_schema
         AND tc.table_name = kcu.table_name
        JOIN information_schema.constraint_column_usage ccu
          ON tc.constraint_name = ccu.constraint_name
        WHERE tc.constraint_type = 'FOREIGN KEY'
          AND tc.table_schema = :schema AND tc.table_name = :table
    """)
    params = {"schema": schema, "table": table}
    with get_engine(base).connect() as conn:
        columns = [
            {"column": r[0], "type": r[1], "nullable": r[2] == "YES", "default": r[3]}
            for r in conn.execute(cols_q, params)
        ]
        pks = [r[0] for r in conn.execute(pk_q, params)]
        fks = [
            {"column": r[0], "references": f"{r[1]}.{r[2]}.{r[3]}"}
            for r in conn.execute(fk_q, params)
        ]
    return {
        "schema": schema,
        "table": table,
        "columns": columns,
        "primary_key": pks,
        "foreign_keys": fks,
    }