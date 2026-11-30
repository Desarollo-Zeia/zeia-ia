"""Autenticación del chat de clientes con el token del login de Django.

El dashboard (tanstack-zeia) manda el MISMO token que usa con la API Django
(`Authorization: Token <token>`). Aquí no se guardan usuarios ni claves:
se le pregunta a Django de quién es el token (GET /user/me/).

Empresas del usuario:
1. `companies` de /user/me/ (cuando Django lo exponga), o
2. si no viene, `accounts_userenterpriserole` de la base de energía
   (consulta NUESTRA, con la conexión interna; nunca SQL del LLM).

El token nunca se guarda ni se loguea en claro: la caché usa su sha256.
"""
from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass

import httpx
from sqlalchemy import text

from . import config


class AuthError(Exception):
    """Error de autenticación con su código HTTP (401 / 403 / 502)."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


@dataclass(frozen=True)
class UserContext:
    user_id: int
    email: str
    nombre: str
    enterprise_ids: tuple[int, ...]


_cache: dict[str, tuple[float, UserContext]] = {}
_lock = threading.Lock()


def _token_desde_header(authorization: str | None) -> str:
    if not authorization:
        raise AuthError(401, "Falta el header Authorization.")
    partes = authorization.strip().split()
    if len(partes) != 2 or partes[0].lower() != "token" or not partes[1]:
        raise AuthError(401, "Formato esperado: 'Authorization: Token <token>'.")
    return partes[1]


def _fetch_me(token: str) -> dict:
    try:
        resp = httpx.get(
            f"{config.ZEIA_API_URL}/user/me/",
            headers={"Authorization": f"Token {token}", "Accept": "application/json"},
            timeout=5.0,
        )
    except httpx.HTTPError:
        raise AuthError(502, "No se pudo validar la sesión (API no disponible).")
    if resp.status_code in (401, 403):
        raise AuthError(401, "Sesión inválida o vencida.")
    if resp.status_code != 200:
        raise AuthError(502, f"No se pudo validar la sesión (API respondió {resp.status_code}).")
    try:
        return resp.json()
    except ValueError:
        raise AuthError(502, "Respuesta inválida de la API al validar la sesión.")


def _enterprise_ids_desde_db(user_id: int) -> tuple[int, ...]:
    from . import db  # import diferido: los tests de auth no necesitan la base
    with db.get_engine(config.ENERGIA_DB.name).connect() as conn:
        rows = conn.execute(
            text("SELECT enterprise_id FROM accounts_userenterpriserole WHERE user_id = :uid"),
            {"uid": int(user_id)},
        )
        return tuple(sorted({int(r[0]) for r in rows}))


def _urls_modulos(modulos) -> set[str]:
    urls: set[str] = set()
    for m in modulos or []:
        if not isinstance(m, dict):
            continue
        if m.get("url") and m.get("is_active", True):
            urls.add(str(m["url"]).strip().strip("/"))
        urls |= _urls_modulos(m.get("children"))
    return urls


def _contexto_desde_me(me: dict) -> UserContext:
    try:
        user_id = int(me["id"])
    except (KeyError, TypeError, ValueError):
        raise AuthError(502, "Respuesta de /user/me/ sin id de usuario.")

    if not me.get("is_user_energy_monitoring", False):
        raise AuthError(403, "El usuario no tiene habilitado el monitoreo de energía.")

    if config.CLIENTE_MODULO_URL and config.CLIENTE_MODULO_URL not in _urls_modulos(
            me.get("energy_modules")):
        raise AuthError(403, "El usuario no tiene habilitado el Asistente IA.")

    companies = me.get("companies")
    if isinstance(companies, list):
        ids = tuple(sorted({int(c["id"]) for c in companies
                            if isinstance(c, dict) and c.get("id") is not None}))
    else:
        ids = _enterprise_ids_desde_db(user_id)
    if not ids:
        raise AuthError(403, "El usuario no tiene empresas asignadas.")

    nombre = " ".join(p for p in (me.get("first_name"), me.get("last_name")) if p).strip()
    return UserContext(user_id=user_id, email=str(me.get("email") or ""),
                       nombre=nombre or str(me.get("email") or ""), enterprise_ids=ids)


def resolve(authorization: str | None) -> UserContext:
    """Valida el header Authorization y devuelve el usuario (con caché)."""
    token = _token_desde_header(authorization)
    clave = hashlib.sha256(token.encode()).hexdigest()
    ahora = time.monotonic()
    with _lock:
        hit = _cache.get(clave)
        if hit and hit[0] > ahora:
            return hit[1]
    ctx = _contexto_desde_me(_fetch_me(token))
    with _lock:
        _cache[clave] = (ahora + config.CLIENTE_AUTH_CACHE_SEG, ctx)
        if len(_cache) > 1000:  # limpieza simple de vencidos
            for k in [k for k, (exp, _) in _cache.items() if exp <= ahora]:
                _cache.pop(k, None)
    return ctx


def limpiar_cache() -> None:
    with _lock:
        _cache.clear()
