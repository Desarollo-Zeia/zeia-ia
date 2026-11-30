"""Sesiones, límite de uso y auditoría del chat de clientes (api_cliente.py).

- Sesiones en memoria CON DUEÑO: una sesión solo la usa el mismo usuario con
  las mismas empresas; si no, se trata como inexistente (404, sin revelar
  que existe). Expiran por inactividad y hay un máximo por usuario.
- Límite de preguntas por usuario en una ventana deslizante de 1 hora.
- Auditoría en SQLite local (data/, gitignored): quién preguntó qué, el SQL
  que corrió, tokens, duración y error. Sirve para costos y para investigar.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from collections import deque
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
AUDITORIA_DB = ROOT / "data" / "cliente_chat.sqlite"


@dataclass
class Sesion:
    session_id: str
    user_id: int
    enterprise_ids: tuple[int, ...]
    agent: Any
    last_used: float
    lock: threading.Lock = field(default_factory=threading.Lock)


class SesionesCliente:
    def __init__(self, ttl_seg: float, max_por_usuario: int,
                 reloj: Callable[[], float] = time.monotonic):
        self.ttl = ttl_seg
        self.max_por_usuario = max_por_usuario
        self.reloj = reloj
        self._sesiones: dict[str, Sesion] = {}
        self._lock = threading.Lock()

    def _purgar(self, ahora: float) -> None:
        for sid in [s for s, v in self._sesiones.items() if ahora - v.last_used > self.ttl]:
            self._sesiones.pop(sid, None)

    def obtener(self, session_id: str | None, user_id: int,
                enterprise_ids: tuple[int, ...]) -> Sesion | None:
        if not session_id:
            return None
        ahora = self.reloj()
        with self._lock:
            self._purgar(ahora)
            s = self._sesiones.get(session_id)
            if s is None or s.user_id != user_id or s.enterprise_ids != enterprise_ids:
                return None
            s.last_used = ahora
            return s

    def crear(self, user_id: int, enterprise_ids: tuple[int, ...], agent: Any) -> Sesion:
        ahora = self.reloj()
        s = Sesion(uuid.uuid4().hex, user_id, enterprise_ids, agent, ahora)
        with self._lock:
            self._purgar(ahora)
            propias = sorted((v for v in self._sesiones.values() if v.user_id == user_id),
                             key=lambda v: v.last_used)
            while len(propias) >= self.max_por_usuario:
                self._sesiones.pop(propias.pop(0).session_id, None)
            self._sesiones[s.session_id] = s
        return s

    def borrar(self, session_id: str, user_id: int) -> bool:
        with self._lock:
            s = self._sesiones.get(session_id)
            if s is None or s.user_id != user_id:
                return False
            del self._sesiones[session_id]
            return True

    def __len__(self) -> int:
        return len(self._sesiones)


class LimiteUso:
    """N preguntas por usuario en una ventana deslizante."""

    def __init__(self, maximo: int, ventana_seg: float = 3600,
                 reloj: Callable[[], float] = time.monotonic):
        self.maximo = maximo
        self.ventana = ventana_seg
        self.reloj = reloj
        self._hist: dict[int, deque] = {}
        self._lock = threading.Lock()

    def permitir(self, user_id: int) -> bool:
        ahora = self.reloj()
        with self._lock:
            q = self._hist.setdefault(user_id, deque())
            while q and ahora - q[0] >= self.ventana:
                q.popleft()
            if len(q) >= self.maximo:
                return False
            q.append(ahora)
            return True


_SCHEMA = """
CREATE TABLE IF NOT EXISTS preguntas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fecha TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    enterprise_ids TEXT NOT NULL,
    session_id TEXT,
    pregunta TEXT NOT NULL,
    queries TEXT,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    duracion_seg REAL,
    error TEXT
)
"""
_audit_lock = threading.Lock()


def auditar(*, user_id: int, enterprise_ids, session_id: str | None, pregunta: str,
            queries=None, usage=None, duracion_seg: float | None = None,
            error: str | None = None, ruta: Path | None = None) -> None:
    """Registra una pregunta. Nunca lanza: la auditoría no debe tumbar el chat."""
    ruta = ruta or AUDITORIA_DB
    usage = usage or {}
    try:
        ruta.parent.mkdir(parents=True, exist_ok=True)
        with _audit_lock, closing(sqlite3.connect(ruta)) as conn, conn:
            conn.execute(_SCHEMA)
            conn.execute(
                "INSERT INTO preguntas (fecha, user_id, enterprise_ids, session_id, pregunta,"
                " queries, prompt_tokens, completion_tokens, duracion_seg, error)"
                " VALUES (datetime('now'), ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (user_id, ",".join(str(i) for i in enterprise_ids), session_id, pregunta,
                 json.dumps(queries or [], ensure_ascii=False),
                 usage.get("prompt_tokens"), usage.get("completion_tokens"),
                 duracion_seg, error),
            )
    except Exception as e:  # pragma: no cover - solo log
        print(f"[auditoria] no se pudo registrar: {type(e).__name__}: {e}", flush=True)
