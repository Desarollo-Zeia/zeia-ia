#!/usr/bin/env python
"""API del chat de IA para CLIENTES (la consume el dashboard tanstack-zeia).

Separada de webapp.py a propósito: aquí solo está el chat, con
autenticación por el token de Django, sesiones con dueño, límite de uso,
auditoría y consultas como ia_reader (solo los datos de la empresa del
usuario, ver sql/ia_schema.sql). El monitor y los reportes NO se exponen.

Uso:
    python api_cliente.py            → http://127.0.0.1:8010
    CLIENTE_PORT=8011 python api_cliente.py

Contrato: ver docs/chat_cliente.md.
"""
from __future__ import annotations

import sys
import time
import warnings

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from src import auth_cliente, config, contexto_cliente, prompts
from src.agent import EnergyAgent, TenantContext
from src.charts import sanitize_charts
from src.sesiones_cliente import LimiteUso, SesionesCliente, auditar

app = FastAPI(title="ZEIA - Asistente IA para clientes", docs_url=None, redoc_url=None)
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CLIENTE_CORS_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type"],
)

sesiones = SesionesCliente(ttl_seg=config.CLIENTE_SESION_TTL_MIN * 60,
                           max_por_usuario=config.CLIENTE_MAX_SESIONES_USUARIO)
limite = LimiteUso(maximo=config.CLIENTE_MAX_PREGUNTAS_HORA)

SUGERENCIAS = [
    "¿Cuál fue el consumo de energía de ayer y cuánto costó aproximadamente?",
    "¿Cómo se compara el consumo de este mes con el mes pasado?",
    "¿Hubo alertas críticas esta semana? ¿En qué tablero?",
    "Muéstrame la curva de demanda promedio por hora de la última semana.",
]


class ChatRequest(BaseModel):
    message: str
    session_id: str | None = None


class ResetRequest(BaseModel):
    session_id: str


def usuario_actual(authorization: str | None = Header(default=None)) -> auth_cliente.UserContext:
    try:
        return auth_cliente.resolve(authorization)
    except auth_cliente.AuthError as e:
        raise HTTPException(e.status, e.detail)


def crear_agente(user: auth_cliente.UserContext) -> EnergyAgent:
    """Agente nuevo con el contexto (sedes/tableros/puntos) de su empresa."""
    ctx = contexto_cliente.cargar(user.enterprise_ids)
    tenant = TenantContext(
        user_id=user.user_id,
        enterprise_ids=user.enterprise_ids,
        system_prompt=prompts.build_prompt_cliente(
            ctx.texto, user.enterprise_ids, persona=config.CLIENTE_PERSONA),
    )
    return EnergyAgent(
        model=config.CLIENTE_MODEL,
        persona=config.CLIENTE_PERSONA,
        tenant=tenant,
        max_iterations=config.CLIENTE_MAX_ITERACIONES,
        max_tool_rounds=config.CLIENTE_MAX_RONDAS_TOOLS,
        max_charts=config.CLIENTE_MAX_GRAFICOS,
        force_final_after_chart=config.CLIENTE_FORZAR_FINAL_TRAS_GRAFICO,
    )


@app.get("/api/cliente/health")
def health():
    return {"ok": True}


@app.get("/api/cliente/me")
def me(user: auth_cliente.UserContext = Depends(usuario_actual)):
    try:
        ctx = contexto_cliente.cargar(user.enterprise_ids)
    except Exception as e:
        print(f"[me] contexto: {type(e).__name__}: {e}", flush=True)
        raise HTTPException(503, "No se pudo cargar la información de la empresa.")
    return {
        "user": {"id": user.user_id, "nombre": user.nombre},
        "empresas": ctx.empresas,
        "sugerencias": SUGERENCIAS,
    }


@app.post("/api/cliente/chat")
def chat(req: ChatRequest, user: auth_cliente.UserContext = Depends(usuario_actual)):
    mensaje = req.message.strip()
    if not mensaje:
        raise HTTPException(400, "Mensaje vacío.")
    if len(mensaje) > config.CLIENTE_MAX_CHARS_MENSAJE:
        raise HTTPException(400, f"El mensaje supera {config.CLIENTE_MAX_CHARS_MENSAJE} caracteres.")

    sesion = None
    if req.session_id:
        sesion = sesiones.obtener(req.session_id, user.user_id, user.enterprise_ids)
        if sesion is None:
            raise HTTPException(404, "Conversación no encontrada o vencida.")

    if not limite.permitir(user.user_id):
        raise HTTPException(429, "Alcanzaste el límite de preguntas por hora. Intenta más tarde.")

    if sesion is None:
        try:
            sesion = sesiones.crear(user.user_id, user.enterprise_ids, crear_agente(user))
        except Exception as e:
            print(f"[chat] crear agente: {type(e).__name__}: {e}", flush=True)
            raise HTTPException(503, "El asistente no está disponible en este momento.")

    inicio = time.monotonic()
    with sesion.lock:  # una pregunta a la vez por conversación
        result = sesion.agent.ask(mensaje)
    duracion = time.monotonic() - inicio

    auditar(user_id=user.user_id, enterprise_ids=user.enterprise_ids,
            session_id=sesion.session_id, pregunta=mensaje, queries=result.queries,
            usage=result.usage, duracion_seg=round(duracion, 2), error=result.error)

    if result.error and not result.answer:
        # El detalle (puede incluir SQL o errores internos) queda en la auditoría.
        raise HTTPException(502, "El asistente no pudo responder. Intenta de nuevo.")

    return {
        "session_id": sesion.session_id,
        "answer": result.answer,
        "charts": sanitize_charts(result.charts),
        "error": "incompleto" if result.error else None,
    }


@app.post("/api/cliente/reset")
def reset(req: ResetRequest, user: auth_cliente.UserContext = Depends(usuario_actual)):
    sesiones.borrar(req.session_id, user.user_id)
    return {"ok": True}


if __name__ == "__main__":
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        print(f"Asistente IA clientes → http://127.0.0.1:{config.CLIENTE_PORT}  "
              f"(API Django: {config.ZEIA_API_URL})", flush=True)
        uvicorn.run(app, host="127.0.0.1", port=config.CLIENTE_PORT)
