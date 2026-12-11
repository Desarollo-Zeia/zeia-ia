"""Configuración central: carga .env y expone constantes.

Soporta DOS bases de datos independientes (módulos del producto):

- `energia`   → PostgreSQL `energy`     (consumo eléctrico, puerto 5432 local)
- `ambiental` → PostgreSQL `valhalladb` (monitoreo ambiental, puerto 5433 local)

Cada una tiene su propia config de conexión y de túnel SSH opcional.
Se conservan las variables genéricas DB_* como alias de ENERGÍA para no
romper scripts/uso existentes.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


@dataclass(frozen=True)
class DBConfig:
    """Configuración de una base de datos + túnel SSH opcional."""

    name: str            # "energia" | "ambiental" (identificador del módulo)
    label: str           # nombre legible
    host: str
    port: int
    user: str
    password: str
    dbname: str
    use_ssh_tunnel: bool
    ssh_key: str
    ssh_user: str
    ssh_host: str
    ssh_remote_host: str
    ssh_remote_port: int


def _bool_env(key: str, default: str = "false") -> bool:
    return os.getenv(key, default).strip().lower() in {"1", "true", "yes", "on"}


def _db_config(prefix: str, name: str, label: str) -> DBConfig:
    return DBConfig(
        name=name,
        label=label,
        host=os.getenv(f"{prefix}_DB_HOST", "127.0.0.1"),
        port=int(os.getenv(f"{prefix}_DB_PORT", "5432")),
        user=os.getenv(f"{prefix}_DB_USER", "postgres"),
        password=os.getenv(f"{prefix}_DB_PASSWORD", ""),
        dbname=os.getenv(f"{prefix}_DB_NAME", ""),
        use_ssh_tunnel=_bool_env(f"USE_SSH_TUNNEL_{prefix}"),
        ssh_key=str(ROOT / os.getenv(f"SSH_KEY_{prefix}", "")),
        ssh_user=os.getenv(f"SSH_USER_{prefix}", "ubuntu"),
        ssh_host=os.getenv(f"SSH_HOST_{prefix}", ""),
        ssh_remote_host=os.getenv(f"SSH_REMOTE_HOST_{prefix}", ""),
        ssh_remote_port=int(os.getenv(f"SSH_REMOTE_PORT_{prefix}", "5432")),
    )


# Configuración de las dos bases
ENERGIA_DB = _db_config("ENERGIA", "energia", "Energía")
AMBIENTAL_DB = _db_config("AMBIENTAL", "ambiental", "Ambiental")

# Base del chat para CLIENTES (api_cliente.py): misma base `energy` pero con el
# rol ia_reader, que solo ve las vistas del esquema `ia` filtradas por empresa
# (sql/ia_schema.sql). Por defecto apunta al mismo host/puerto que energía.
IA_DB = DBConfig(
    name="energia_cliente",
    label="Energía (clientes)",
    host=os.getenv("IA_DB_HOST", ENERGIA_DB.host),
    port=int(os.getenv("IA_DB_PORT", str(ENERGIA_DB.port))),
    user=os.getenv("IA_DB_USER", "ia_reader"),
    password=os.getenv("IA_DB_PASSWORD", ""),
    dbname=os.getenv("IA_DB_NAME", ENERGIA_DB.dbname or "energy"),
    use_ssh_tunnel=_bool_env("USE_SSH_TUNNEL_IA"),
    ssh_key=ENERGIA_DB.ssh_key,
    ssh_user=ENERGIA_DB.ssh_user,
    ssh_host=ENERGIA_DB.ssh_host,
    ssh_remote_host=ENERGIA_DB.ssh_remote_host,
    ssh_remote_port=ENERGIA_DB.ssh_remote_port,
)

DBS = {ENERGIA_DB.name: ENERGIA_DB, AMBIENTAL_DB.name: AMBIENTAL_DB}
DEFAULT_BASE = "energia"  # módulo por defecto en CLI/webapp


def get_db_config(base: str) -> DBConfig:
    """Devuelve la config de la base pedida ('energia' | 'ambiental').

    IA_DB ('energia_cliente') no está en DBS (no es un módulo elegible en la
    web interna) pero se resuelve aquí para db.get_engine / tunnel."""
    if base == IA_DB.name:
        return IA_DB
    try:
        return DBS[base]
    except KeyError:
        raise ValueError(f"Base desconocida: {base!r}. Usa una de {list(DBS)}.")


# OpenRouter (solo el chat: agent.py, webapp, cli, eval). Opcional para que el
# bot de Telegram arranque sin ella; si falta, OpenAI(api_key=None) falla al
# crear el agente con un error claro.
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY") or None
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# Backward-compat: variables genéricas = ENERGÍA (comportamiento histórico)
DB_HOST = ENERGIA_DB.host
DB_PORT = ENERGIA_DB.port
DB_USER = ENERGIA_DB.user
DB_PASSWORD = ENERGIA_DB.password
DB_NAME = ENERGIA_DB.dbname
USE_SSH_TUNNEL = ENERGIA_DB.use_ssh_tunnel

SSH_KEY = ENERGIA_DB.ssh_key
SSH_USER = ENERGIA_DB.ssh_user
SSH_HOST = ENERGIA_DB.ssh_host
SSH_REMOTE_HOST = ENERGIA_DB.ssh_remote_host
SSH_REMOTE_PORT = ENERGIA_DB.ssh_remote_port

# Modelo por defecto (económico y fuerte en SQL); se puede cambiar por CLI
# Elegido tras la evaluación comparativa (ver eval/results/): mejor balance
# precisión/velocidad/costo; honesto cuando faltan datos.
DEFAULT_MODEL = os.getenv("DEFAULT_MODEL", "qwen/qwen3-coder")

# ElevenLabs (voz: STT + TTS). Sin API key, los endpoints de voz responden
# con error claro y la UI deshabilita el micrófono.
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY")
ELEVENLABS_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "21m00Tcm4TlvDq8ikWAM")
ELEVENLABS_STT_MODEL = os.getenv("ELEVENLABS_STT_MODEL", "scribe_v1")
ELEVENLABS_TTS_MODEL = os.getenv("ELEVENLABS_TTS_MODEL", "eleven_flash_v2_5")

# Modelo rápido para el resumen HABLADO de las respuestas (la voz no lee el
# texto completo: dice lo esencial en 1-3 frases). Barato y veloz.
VOICE_SUMMARY_MODEL = os.getenv("VOICE_SUMMARY_MODEL", "google/gemini-2.5-flash")

# Telegram (avisos del monitor para el equipo interno). Sin token o sin chat,
# el envío falla con un error claro; scripts/telegram_setup.py guía la
# configuración (valida el token y muestra el id del grupo).
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()


def _int_env(key: str, default: int, minimo: int = 1) -> int:
    try:
        return max(minimo, int(os.getenv(key, str(default)).strip()))
    except ValueError:
        return default


# Avisos automáticos (src/avisos*.py; los corre el bot de Telegram):
#   apagado → no corren · simular → evalúan y guardan lo que mandarían, sin
#   mandar nada (por defecto) · enviar → avisan al grupo de TELEGRAM_CHAT_ID.
AVISOS_MODO = os.getenv("AVISOS_MODO", "simular").strip().lower()
if AVISOS_MODO not in ("apagado", "simular", "enviar"):
    AVISOS_MODO = "simular"
AVISOS_HORARIO = os.getenv("AVISOS_HORARIO", "08:00-20:00").strip()   # 🟠 solo en este horario
AVISOS_RESUMEN = os.getenv("AVISOS_RESUMEN", "08:00").strip()         # hora del resumen 🟡
AVISOS_CICLO_MIN = _int_env("AVISOS_CICLO_MIN", 5)                    # cada cuánto se revisa

# Foto de cierre del día (src/foto_cierre.py; la manda el bot de Telegram): a
# esta hora (Lima) manda, sin sonido, las fotos de /ambiental, /energia y /agua
# del día ANTERIOR completo (00:00–24:00). "apagado" la desactiva. No depende
# de AVISOS_MODO: es la misma foto de los comandos, solo que llega sola.
FOTO_CIERRE = os.getenv("FOTO_CIERRE", "00:10").strip()

# Fotos del día (src/fotos_dia.py; las manda el bot): a estas horas (Lima,
# separadas por coma) manda, sin sonido, las fotos de /ambiental, /energia y
# /agua de HOY hasta esa hora. "apagado" las desactiva.
FOTOS_DIA = os.getenv("FOTOS_DIA", "09:00,14:00,20:00").strip()

# Chat para clientes (api_cliente.py). Valida el token contra la API Django
# (GET {ZEIA_API_URL}/user/me/) y consulta con IA_DB (rol ia_reader).
ZEIA_API_URL = os.getenv("ZEIA_API_URL", "https://api.energy.zeia.com.pe/api/v1").rstrip("/")
CLIENTE_PORT = _int_env("CLIENTE_PORT", 8010)
CLIENTE_CORS_ORIGINS = [
    o.strip() for o in os.getenv("CLIENTE_CORS_ORIGINS", "http://localhost:5173").split(",")
    if o.strip()
]
CLIENTE_MODEL = os.getenv("CLIENTE_MODEL", DEFAULT_MODEL).strip()
CLIENTE_PERSONA = os.getenv("CLIENTE_PERSONA", "gerente").strip()
# Guardián anti-bucle del chat de clientes: máximo de iteraciones, rondas de
# herramientas antes de forzar la respuesta final, gráficos por respuesta y
# si se cierra en cuanto hay un gráfico (lo normal) o se dejan varios.
CLIENTE_MAX_ITERACIONES = _int_env("CLIENTE_MAX_ITERACIONES", 8)
CLIENTE_MAX_RONDAS_TOOLS = _int_env("CLIENTE_MAX_RONDAS_TOOLS", 5)
CLIENTE_MAX_GRAFICOS = _int_env("CLIENTE_MAX_GRAFICOS", 3)
CLIENTE_FORZAR_FINAL_TRAS_GRAFICO = _bool_env(
    "CLIENTE_FORZAR_FINAL_TRAS_GRAFICO", "true")
# Tope de tiempo por consulta del chat de clientes. Las consultas normales
# (día/semana) tardan < 20 s; un mes completo se responde con billingcycle.
CLIENTE_DB_TIMEOUT_MS = _int_env("CLIENTE_DB_TIMEOUT_MS", 45000)
# URL del módulo en energy_modules (frontend_url). Vacío = no exigir módulo
# (útil en local mientras el módulo no exista en Django).
CLIENTE_MODULO_URL = os.getenv("CLIENTE_MODULO_URL", "").strip().strip("/")
CLIENTE_MAX_PREGUNTAS_HORA = _int_env("CLIENTE_MAX_PREGUNTAS_HORA", 30)
CLIENTE_MAX_CHARS_MENSAJE = _int_env("CLIENTE_MAX_CHARS_MENSAJE", 2000)
CLIENTE_SESION_TTL_MIN = _int_env("CLIENTE_SESION_TTL_MIN", 120)
CLIENTE_MAX_SESIONES_USUARIO = _int_env("CLIENTE_MAX_SESIONES_USUARIO", 3)
CLIENTE_AUTH_CACHE_SEG = _int_env("CLIENTE_AUTH_CACHE_SEG", 300)
