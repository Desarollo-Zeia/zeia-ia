# Chat de IA para clientes (`api_cliente.py`)

Servicio aparte de `webapp.py` para que los usuarios del dashboard
(tanstack-zeia) le pregunten al agente **solo por los datos de su empresa**.
`webapp.py`, `cli.py` y el bot no cambian: siguen como `postgres` y con el
prompt interno.

## Cómo funciona

```
tanstack-zeia ── Authorization: Token <token del login> ──► api_cliente.py (:8010)
  1. auth_cliente.resolve(): GET {ZEIA_API_URL}/user/me/ con el mismo token
     → user_id + empresas (companies; si Django aún no lo expone, se leen de
       accounts_userenterpriserole con la conexión interna). Caché 5 min (sha256).
  2. Sesión con dueño (user_id + enterprise_ids), TTL y máximo por usuario.
  3. EnergyAgent(tenant=...): prompt de cliente (sin nombres de otros clientes)
     + contexto de SU empresa (sedes/tableros/puntos con ids) + notas de su
     empresa; herramientas sin PDFs.
  4. run_query → db.run_query_cliente(): rol ia_reader, search_path=ia,
     SET LOCAL ia.enterprise_ids = '<ids>' en cada transacción.
```

La seguridad está en la base (`sql/ia_schema.sql`): `ia_reader` no puede
leer `public` ni ejecutar `set_config()`, y las vistas de `ia` devuelven 0
filas si no se fijó la empresa. `validate_sql_cliente()` es una segunda capa.

| Archivo | Qué hace |
|---------|----------|
| `api_cliente.py` | FastAPI: health, me, chat, reset; CORS; límites |
| `src/auth_cliente.py` | Valida el token con Django y resuelve empresas |
| `src/sesiones_cliente.py` | Sesiones con dueño, límite por hora, auditoría SQLite |
| `src/contexto_cliente.py` | Inventario de la empresa para el prompt |
| `src/prompts.py` | `SYSTEM_PROMPT_CLIENTE`, `NOTAS_POR_EMPRESA`, `build_prompt_cliente()` |
| `src/db.py` | `run_query_cliente`, `validate_sql_cliente`, `query_cliente_interno` |
| `src/tools.py` | `TOOL_SPECS_CLIENTE`, `dispatch(..., enterprise_ids=)` |
| `src/charts.py` | `sanitize_chart` / `sanitize_charts` (saneado y dedup; antes en webapp.py) |
| `sql/ia_schema.sql` / `sql/ia_schema_revert.sql` | Roles, esquema y vistas / reversa |
| `scripts/verificar_aislamiento.py` | Chequeos de permisos, aislamiento y rendimiento |
| `tests/test_chat_cliente.py` | Pruebas sin base ni red |

## Puesta en marcha (local)

1. Base local corriendo (copia de `energy` en 127.0.0.1:5432):
   `C:\pgsql16\pgsql\bin\pg_ctl.exe start -D C:\pgsql16\data -l %TEMP%\pg.log`
2. Crear roles y vistas (como postgres):
   ```
   psql -h 127.0.0.1 -p 5432 -U postgres -d energy -v ON_ERROR_STOP=1 -v ia_reader_password=LA_CLAVE -f sql/ia_schema.sql
   ```
3. En `.env`: `IA_DB_HOST=127.0.0.1`, `IA_DB_PORT=5432`, `IA_DB_PASSWORD=LA_CLAVE`,
   `USE_SSH_TUNNEL_IA=false` (ver `.env.example`).
4. `python scripts/verificar_aislamiento.py` → debe terminar en `TODO OK`.
5. `python api_cliente.py` → http://127.0.0.1:8010/api/cliente/health

Tokens: el dashboard hace login contra la API de producción, así que
`ZEIA_API_URL` apunta a producción y los `user_id` deben existir en la copia
local (la copia es un dump de producción).

## Contrato de la API

Todas las rutas (salvo health) requieren `Authorization: Token <token>`.

| Método | Ruta | Body | Respuesta |
|--------|------|------|-----------|
| GET | `/api/cliente/health` | – | `{ ok: true }` |
| GET | `/api/cliente/me` | – | `{ user: {id, nombre}, empresas: [{id, name}], sugerencias: string[] }` |
| POST | `/api/cliente/chat` | `{ message, session_id? }` | `{ session_id, answer, charts, error }` |
| POST | `/api/cliente/reset` | `{ session_id }` | `{ ok: true }` |

- `answer`: Markdown. `error`: `null` o `"incompleto"` (respuesta parcial).
- `charts[]`: `{ chart_type: 'line'|'bar'|'area'|'pie', title, x: string[], series: [{name, data: (number|null)[]}], y_unit }`. El backend sanea y deduplica por contenido (1 y 1.0 cuentan como el mismo dato).
- Errores: 400 mensaje vacío/largo · 401 token inválido · 403 sin energía,
  sin empresa o sin módulo · 404 sesión ajena o vencida · 429 límite por hora ·
  502 falló el modelo · 503 base no disponible. El cuerpo es `{ detail }`.
- Respuesta síncrona de 30 s a 2 min: usar timeout ≥ 180 s en el front.

## Auditoría

`data/cliente_chat.sqlite`, tabla `preguntas`: fecha, user_id, empresas,
sesión, pregunta, SQL ejecutado, tokens, duración y error.

## Pendiente

- Django: agregar `companies` a `/user/me/` y el módulo `asistente_ia`
  (`frontend_url = energia/dashboard/asistente`); luego `CLIENTE_MODULO_URL`.
- Agua (vistas + prompt), streaming SSE, sesiones persistentes, despliegue.
