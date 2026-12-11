"""Contexto de la empresa del usuario para el prompt del chat de clientes.

Consulta las vistas del esquema `ia` (como ia_reader, con SET LOCAL de las
empresas del usuario) y arma un bloque de texto con empresa → sedes →
tableros → puntos y sus ids, para que el agente filtre por id sin adivinar
nombres. Es SQL nuestro, no del LLM.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import db

MAX_PUNTOS = 300

_SQL_EMPRESAS = "SELECT id, name FROM enterprises_enterprise ORDER BY id"
_SQL_SEDES = """
    SELECT id, name, is_active, enterprise_id, energy_provider
    FROM enterprises_energyheadquarter ORDER BY enterprise_id, id
"""
_SQL_TABLEROS = """
    SELECT id, name, is_main, is_active, energy_headquarter_id
    FROM enterprises_electricalpanel ORDER BY energy_headquarter_id, id
"""
_SQL_PUNTOS = f"""
    SELECT mp.id, mp.name, mp.is_main, mp.is_active, d.electrical_panel_id
    FROM enterprises_measurementpoint mp
    JOIN devices_device d ON d.id = mp.device_id
    ORDER BY d.electrical_panel_id, mp.id
    LIMIT {MAX_PUNTOS + 1}
"""
_SQL_CICLOS = """
    SELECT bc.name, bc.start_date, bc.end_date, bc.total_consumption,
           bc.total_amount, eh.name AS headquarter_name
    FROM enterprises_billingcycle bc
    JOIN enterprises_energyheadquarter eh ON eh.id = bc.energy_headquarter_id
    WHERE bc.billing_type = 'energy'
      AND bc.total_consumption IS NOT NULL
    ORDER BY bc.start_date DESC, eh.name
    LIMIT 60
"""


@dataclass(frozen=True)
class ContextoEmpresa:
    empresas: list[dict]
    texto: str


def _estado(activo) -> str:
    return "" if activo else " (inactivo)"


def _lineas_ciclos(ciclos) -> list[str]:
    """Resumen de los últimos ciclos de facturación de energía, por sede."""
    grupos: dict[tuple, list[dict]] = {}
    for ciclo in ciclos or []:
        clave = (ciclo.get("name"), ciclo.get("start_date"), ciclo.get("end_date"))
        grupos.setdefault(clave, []).append(ciclo)
    if not grupos:
        return []

    lineas = ["", "## Facturación mensual (ciclos de energía)"]
    for (nombre, desde, hasta), items in list(grupos.items())[:12]:
        detalles = []
        total_kwh = 0.0
        total_soles = 0.0
        for ciclo in items:
            kwh = ciclo.get("total_consumption")
            if kwh is None:
                continue
            kwh = float(kwh)
            texto = f"{ciclo.get('headquarter_name') or 'Sede'} {kwh:,.1f} kWh"
            monto = ciclo.get("total_amount")
            if monto is not None:
                monto = float(monto)
                texto += f" / S/ {monto:,.2f}"
                total_soles += monto
            total_kwh += kwh
            detalles.append(texto)
        if not detalles:
            continue
        periodo = f" ({desde} a {hasta})" if desde and hasta else ""
        linea = f"- {nombre or 'Ciclo'}{periodo}: " + "; ".join(detalles)
        linea += f". Total: {total_kwh:,.1f} kWh"
        if total_soles:
            linea += f" / S/ {total_soles:,.2f}"
        lineas.append(linea)
    return lineas if len(lineas) > 2 else []


def formatear(empresas, sedes, tableros, puntos, ciclos=None) -> str:
    """Texto compacto del inventario (función pura, testeable sin base)."""
    lineas = []
    truncado = len(puntos) > MAX_PUNTOS
    puntos = puntos[:MAX_PUNTOS]
    for e in empresas:
        lineas.append(f"Empresa: {e['name']} (id {e['id']})")
        for s in (s for s in sedes if s["enterprise_id"] == e["id"]):
            prov = f", concesionaria {s['energy_provider']}" if s.get("energy_provider") else ""
            lineas.append(f"- Sede {s['name']} (id {s['id']}{prov}){_estado(s['is_active'])}")
            for t in (t for t in tableros if t["energy_headquarter_id"] == s["id"]):
                main = ", tablero principal" if t.get("is_main") else ""
                lineas.append(f"  - Tablero {t['name']} (id {t['id']}{main}){_estado(t['is_active'])}")
                for p in (p for p in puntos if p["electrical_panel_id"] == t["id"]):
                    llave = ", llave general is_main" if p.get("is_main") else ""
                    lineas.append(f"    - Punto {p['name']} (id {p['id']}{llave}){_estado(p['is_active'])}")
    if not empresas:
        lineas.append("El usuario no tiene sedes con datos de energía.")
    if truncado:
        lineas.append(f"(Se muestran {MAX_PUNTOS} puntos; consulta el resto en la base.)")
    lineas.extend(_lineas_ciclos(ciclos))
    lineas.append("Toda la base que ves contiene SOLO estos datos.")
    return "\n".join(lineas)


def cargar(enterprise_ids) -> ContextoEmpresa:
    empresas = db.query_cliente_interno(_SQL_EMPRESAS, enterprise_ids)
    sedes = db.query_cliente_interno(_SQL_SEDES, enterprise_ids)
    tableros = db.query_cliente_interno(_SQL_TABLEROS, enterprise_ids)
    puntos = db.query_cliente_interno(_SQL_PUNTOS, enterprise_ids)
    ciclos = db.query_cliente_interno(_SQL_CICLOS, enterprise_ids)
    return ContextoEmpresa(
        empresas=[{"id": e["id"], "name": e["name"]} for e in empresas],
        texto=formatear(empresas, sedes, tableros, puntos, ciclos),
    )
