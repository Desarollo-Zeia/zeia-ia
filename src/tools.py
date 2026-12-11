"""Herramientas SQL que el agente puede invocar (function calling).

Las herramientas de base de datos operan sobre la base activa del agente
('energia' | 'ambiental'), pasado vía `dispatch(..., base=...)`.
"""
from __future__ import annotations

import json

from . import db
from . import pdf_tools

TOOL_SPECS = [
    {
        "type": "function",
        "function": {
            "name": "list_documents",
            "description": (
                "Lista los documentos PDF disponibles en la raíz del proyecto "
                "(p. ej. facturas mensuales de energía: 'enero-2025.pdf', "
                "'febrero-2025.pdf', ...). Devuelve nombre, tamaño y páginas."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "extract_pdf_text",
            "description": (
                "Extrae el texto de un PDF del proyecto como Markdown "
                "estructurado (incluye tablas). Úsala tras list_documents para "
                "leer facturas/reportes y compararlos entre sí."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {
                        "type": "string",
                        "description": "Nombre del PDF en la raíz del proyecto, p. ej. 'enero-2025.pdf'",
                    },
                    "page_from": {
                        "type": "integer",
                        "description": "Página inicial (1-indexed, opcional)",
                    },
                    "page_to": {
                        "type": "integer",
                        "description": "Página final inclusive (1-indexed, opcional)",
                    },
                },
                "required": ["filename"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_schemas",
            "description": "Lista los esquemas disponibles en la base de datos.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_tables",
            "description": "Lista las tablas y vistas de un esquema.",
            "parameters": {
                "type": "object",
                "properties": {
                    "schema": {"type": "string", "description": "Nombre del esquema, p. ej. 'public'"}
                },
                "required": ["schema"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "describe_table",
            "description": "Devuelve columnas, tipos, claves primarias y foráneas de una tabla.",
            "parameters": {
                "type": "object",
                "properties": {
                    "schema": {"type": "string"},
                    "table": {"type": "string"},
                },
                "required": ["schema", "table"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_query",
            "description": (
                "Ejecuta una consulta SQL de SOLO LECTURA (SELECT/WITH) contra la base de datos "
                "y devuelve columnas y filas (máx ~200). Recuerda citar con comillas dobles las "
                "columnas case-sensitive como \"P_value\"."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "Consulta SELECT en SQL PostgreSQL"}
                },
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "render_chart",
            "description": (
                "Genera un gráfico para el usuario a partir de datos ya consultados con run_query. "
                "Usa 'line'/'area' para series temporales, 'bar' para rankings/comparaciones y "
                "'pie' para composiciones porcentuales. Máximo 6 gráficos por respuesta."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "chart_type": {
                        "type": "string",
                        "enum": ["line", "bar", "area", "pie"],
                    },
                    "title": {"type": "string", "description": "Título del gráfico (en español)"},
                    "x": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Etiquetas del eje X (fechas, horas, nombres). No aplica en pie.",
                    },
                    "series": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "data": {"type": "array", "items": {"type": ["number", "null"]}},
                            },
                            "required": ["name", "data"],
                        },
                        "description": "Series numéricas; en 'pie' una sola serie con un valor por categoría.",
                    },
                    "y_unit": {"type": "string", "description": "Unidad del eje Y: kWh, kW, V, A, S/, %"},
                },
                "required": ["chart_type", "title", "series"],
            },
        },
    },
]

MAX_TOOL_RESULT_CHARS = 12000

# Herramientas del chat para clientes: sin PDFs (son facturas de un cliente
# concreto) ni list_schemas (solo existe el esquema de datos de la empresa).
_NO_CLIENTE = {"list_documents", "extract_pdf_text", "list_schemas"}
_CLIENTE_OVERRIDES = {
    "list_tables": {
        "type": "function",
        "function": {
            "name": "list_tables",
            "description": "Lista las tablas disponibles con datos de la empresa.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    "describe_table": {
        "type": "function",
        "function": {
            "name": "describe_table",
            "description": "Devuelve columnas y tipos de una tabla disponible.",
            "parameters": {
                "type": "object",
                "properties": {"table": {"type": "string"}},
                "required": ["table"],
            },
        },
    },
}
TOOL_SPECS_CLIENTE = [
    _CLIENTE_OVERRIDES.get(t["function"]["name"], t)
    for t in TOOL_SPECS
    if t["function"]["name"] not in _NO_CLIENTE
]


def _dispatch_cliente(name: str, args: dict, enterprise_ids) -> dict:
    if name == "list_tables":
        return db.list_tables_cliente()
    if name == "describe_table":
        return db.describe_table_cliente(args["table"])
    if name == "run_query":
        return db.run_query_cliente(args["sql"], enterprise_ids)
    if name == "render_chart":
        return _RENDER_CHART_OK
    return {"error": f"Herramienta no disponible: {name}"}


_RENDER_CHART_OK = {
    "ok": (
        "Gráfico registrado. No llames más herramientas: la respuesta final va "
        "en formato CARD: título, 1-3 frases con las cifras clave y el gráfico "
        "como detalle. No repitas los datos del gráfico en listas ni incluyas "
        "enlaces ni menciones la herramienta en el texto: el gráfico se muestra "
        "automáticamente. Máximo 1 línea '💡 ...' al final."
    )
}


def _sql_error_hint(error: Exception) -> str:
    """Pista accionable para los errores de dialecto que más repite el modelo."""
    mensaje = str(error)
    if "extract(unknown, unknown) is not unique" in mensaje:
        return ("Castea el literal de EXTRACT: EXTRACT(HOUR FROM TIMESTAMP '...') "
                "o EXTRACT(DOW FROM DATE '...').")
    if "round(double precision, integer) does not exist" in mensaje:
        return "Castea a numeric antes de redondear: ROUND(valor::numeric, 2)."
    if "canceling statement due to statement timeout" in mensaje:
        return ("La consulta tardó demasiado. Para un mes completo usa "
                "enterprises_billingcycle.total_consumption/total_amount; para "
                "readings reduce el rango o filtra por los puntos principales.")
    if "headquarter_id" in mensaje and "does not exist" in mensaje:
        return ("En enterprises_billingcycle la sede se une por "
                "energy_headquarter_id, no headquarter_id.")
    return ""


def dispatch(name: str, arguments_json: str, base: str | None = None,
             enterprise_ids=None) -> str:
    """Ejecuta la herramienta pedida y devuelve el resultado como string JSON.

    Con `enterprise_ids` (chat de clientes) solo corren las herramientas de
    TOOL_SPECS_CLIENTE, como ia_reader y filtradas por esas empresas.
    """
    try:
        args = json.loads(arguments_json or "{}")
    except json.JSONDecodeError:
        return json.dumps({"error": "Argumentos JSON inválidos"})

    try:
        if enterprise_ids is not None:
            result = _dispatch_cliente(name, args, enterprise_ids)
        elif name == "list_documents":
            result = pdf_tools.list_documents()
        elif name == "extract_pdf_text":
            result = pdf_tools.extract_pdf_text(
                args["filename"],
                args.get("page_from"),
                args.get("page_to"),
            )
        elif name == "list_schemas":
            result = db.list_schemas(base=base)
        elif name == "list_tables":
            result = db.list_tables(args["schema"], base=base)
        elif name == "describe_table":
            result = db.describe_table(args["schema"], args["table"], base=base)
        elif name == "run_query":
            result = db.run_query(args["sql"], base=base)
        elif name == "render_chart":
            # El gráfico no se ejecuta aquí: el caller (agente/web) lo captura
            # de los argumentos de la tool call. El mensaje de vuelta guía al
            # modelo a cerrar con texto y no repetir la herramienta.
            result = _RENDER_CHART_OK
        else:
            result = {"error": f"Herramienta desconocida: {name}"}
    except db.UnsafeQueryError as e:
        result = {"error": f"Consulta rechazada por seguridad: {e}"}
    except KeyError as e:
        result = {"error": f"Falta el argumento {e}"}
    except Exception as e:
        # Errores de SQL (sintaxis, columnas inexistentes...) se devuelven al
        # modelo para que los corrija, con una pista cuando es un error típico.
        result = {"error": f"{type(e).__name__}: {e}"}
        hint = _sql_error_hint(e)
        if hint:
            result["hint"] = hint

    out = json.dumps(result, ensure_ascii=False, default=str)
    if len(out) > MAX_TOOL_RESULT_CHARS:
        out = out[:MAX_TOOL_RESULT_CHARS] + "... [resultado truncado]"
    return out
