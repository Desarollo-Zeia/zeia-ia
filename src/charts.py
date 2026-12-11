"""Normalización de los gráficos que pide el agente (render_chart).

Lo usan webapp.py (chat interno) y api_cliente.py (chat de clientes).
"""
from __future__ import annotations

import json
from typing import Optional


def _to_number(v):
    """Convierte a float tolerando '2,436.0', 'S/ 123', None, etc."""
    if v is None or isinstance(v, (int, float)):
        return v
    try:
        s = str(v).replace(",", "").replace("S/", "").strip()
        return float(s) if s not in ("", "-", "null", "None") else None
    except (TypeError, ValueError):
        return None


def sanitize_chart(spec: dict) -> Optional[dict]:
    """Normaliza un spec de gráfico; devuelve None si es irrecuperable."""
    if not isinstance(spec, dict):
        return None
    chart_type = spec.get("chart_type")
    series = spec.get("series")
    if chart_type not in ("line", "bar", "area", "pie") or not isinstance(series, list) or not series:
        return None
    clean_series = []
    for s in series:
        if not isinstance(s, dict) or not isinstance(s.get("data"), list):
            continue
        clean_series.append({
            "name": str(s.get("name", "")),
            "data": [_to_number(v) for v in s["data"]],
        })
    if not clean_series or all(all(v is None for v in s["data"]) for s in clean_series):
        return None
    x = spec.get("x")
    if not isinstance(x, list):
        x = []
    return {
        "chart_type": chart_type,
        "title": str(spec.get("title", "")),
        "x": [str(v) for v in x],
        "series": clean_series,
        "y_unit": str(spec.get("y_unit", "") or ""),
    }


def _canonical(v):
    """Forma canónica para comparar: 1 y 1.0 son el mismo dato."""
    if isinstance(v, bool) or v is None or isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, dict):
        return {k: _canonical(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_canonical(x) for x in v]
    return v


def dedupe_charts(charts: list[dict]) -> list[dict]:
    """Quita gráficos repetidos conservando el orden de la primera aparición.

    El modelo puede llamar a render_chart varias veces con el mismo gráfico
    (sobre todo en respuestas "incompleto"); comparamos por contenido ya
    saneado para no devolver copias idénticas.
    """
    vistos: set[str] = set()
    unicos: list[dict] = []
    for chart in charts:
        clave = json.dumps(_canonical(chart), sort_keys=True,
                           ensure_ascii=False, default=str)
        if clave in vistos:
            continue
        vistos.add(clave)
        unicos.append(chart)
    return unicos


def sanitize_charts(specs) -> list[dict]:
    """Sanea y deduplica los gráficos de una respuesta del agente."""
    saneados = (sanitize_chart(s) for s in (specs or []))
    return dedupe_charts([c for c in saneados if c])
