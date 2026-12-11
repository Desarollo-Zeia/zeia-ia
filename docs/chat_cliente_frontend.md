# Asistente IA para clientes — contrato para `tanstack-zeia`

> **Estado:** validado localmente contra la base de producción (2026-12-01).
> **Backend:** `zeia-ia/api_cliente.py` (FastAPI).
> **Pantalla:** todavía no existe en `tanstack-zeia`; este documento es la especificación para construirla.

## 1. Qué hace y qué no hace

El asistente responde preguntas **en lenguaje natural** sobre el consumo eléctrico de las empresas asignadas al usuario autenticado. Puede devolver texto Markdown y, cuando aplica, uno o más gráficos.

- Usa el **mismo token de Django** que ya usa el dashboard.
- Solo ve los datos de las empresas del usuario (`/user/me/` → `companies`).
- No expone SQL, errores internos, tokens ni datos de otras empresas.
- La respuesta es **síncrona** (no hay streaming SSE todavía): una pregunta puede tardar entre 20 y 120 segundos.
- No hay selector de empresa en la API: el agente trabaja con **todas** las empresas del usuario. Si el usuario tiene varias, el frontend puede mostrarlas, pero no puede filtrar por una desde esta versión.

## 2. URLs

| Entorno | Base URL |
|---|---|
| Local | `http://127.0.0.1:8010/api/cliente` |
| Producción (pendiente de despliegue) | `https://api.energy.zeia.com.pe/api/cliente` |

En el frontend usa una variable de entorno para no hardcodear la URL:

```ts
const CHAT_API_URL =
  import.meta.env.VITE_CHAT_API_URL ?? 'http://127.0.0.1:8010/api/cliente';
```

Cuando se despliegue en producción, configura `VITE_CHAT_API_URL=https://api.energy.zeia.com.pe/api/cliente`.

## 3. Autenticación

El token se obtiene con el login normal de Django:

```http
POST https://api.energy.zeia.com.pe/api/v1/accounts/request-token/
Content-Type: application/json

{ "email": "usuario@empresa.com", "password": "..." }
```

Respuesta:

```json
{ "token": "<token-de-django>" }
```

Todas las rutas salvo `/health` requieren exactamente este header:

```http
Authorization: Token <token>
```

> **Importante:** el esquema es `Token`, no `Bearer` ni `JWT`. Reutiliza el token que el dashboard ya tiene en su capa de autenticación; no hagas un login aparte para el asistente.

El backend valida el token contra `GET {ZEIA_API_URL}/user/me/` y cachea el resultado 5 minutos (por SHA-256, nunca guarda el token en claro). Si el token se revoca, el chat puede seguir funcionando hasta 5 minutos; después devolverá `401`.

## 4. CORS

El backend permite por configuración (`CLIENTE_CORS_ORIGINS`):

- `http://localhost:5173`
- `https://administrador.zeia.com.pe`

Métodos: `GET`, `POST`. Headers permitidos: `Authorization`, `Content-Type`. No se usan cookies: el token va en el header, así que no configures `credentials: 'include'`.

Si el frontend corre en otro origen (otro puerto, otro dominio), agrégalo a `CLIENTE_CORS_ORIGINS` en el `.env` del backend y reinicia el servicio. Un origen no permitido recibe `400` en el preflight y el navegador bloquea la petición.

## 5. Endpoints

### 5.1 `GET /health`

No requiere token. Sirve para mostrar el estado del asistente; **no comprueba la base de datos**.

```json
{ "ok": true }
```

`200 OK`.

### 5.2 `GET /me`

Requiere token. Devuelve el usuario, sus empresas y las sugerencias iniciales.

**Respuesta `200`:**

```json
{
  "user": { "id": 267, "nombre": "Soporte Jockey" },
  "empresas": [{ "id": 134, "name": "Scotiabank" }],
  "sugerencias": [
    "¿Cuál fue el consumo de energía de ayer y cuánto costó aproximadamente?",
    "¿Cómo se compara el consumo de este mes con el mes pasado?",
    "¿Hubo alertas críticas esta semana? ¿En qué tablero?",
    "Muéstrame la curva de demanda promedio por hora de la última semana."
  ]
}
```

Uso en la pantalla:

- Saludar con `user.nombre` (si viene vacío, usa “Usuario”).
- Mostrar `empresas` como contexto (“Datos de Scotiabank”).
- Renderizar `sugerencias` como chips; al hacer clic, envían ese texto como primer mensaje.

Errores posibles: `401` token inválido, `403` sin monitoreo de energía o sin empresas, `502` API de Django no disponible, `503` base de datos/contexto no disponible.

### 5.3 `POST /chat`

Requiere token. Es el endpoint principal.

**Request:**

```json
{
  "message": "¿Cuál fue el consumo de energía de ayer en Scotiabank?",
  "session_id": "opcional"
}
```

- `message`: obligatorio, 1–2000 caracteres después de `trim()`. Vacío → `400`.
- `session_id`: opcional. Omitirlo para iniciar una conversación; incluirlo en las siguientes preguntas para conservar el contexto.

**Respuesta `200`:**

```json
{
  "session_id": "<session_id>",
  "answer": "### Consumo de energía ayer en Scotiabank\n\nEl consumo total de energía en Scotiabank durante el día de ayer fue de 785.35 kWh.",
  "charts": [],
  "error": null
}
```

- `answer`: Markdown. Puede incluir títulos, tablas, listas y emojis.
- `charts`: array; puede venir vacío. Ver sección 6.
- `error`: `null` o `"incompleto"`. Si es `"incompleto"`, la respuesta puede estar parcial; muestra el texto/gráficos igualmente y añade una advertencia.

**Seguimiento con el mismo `session_id`:**

```json
{
  "message": "¿Y el mes pasado?",
  "session_id": "<session_id>"
}
```

Respuesta (mismo `session_id`, contexto recordado):

```json
{
  "session_id": "<session_id>",
  "answer": "### Consumo de energía en noviembre en Scotiabank\n\nEl consumo total de energía durante el mes de noviembre fue de 18,300.10 kWh.",
  "charts": [],
  "error": null
}
```

**Tiempos:** en las pruebas locales las respuestas tardaron 21–37 s. El backend no impone un timeout de respuesta al cliente, pero el frontend debe usar **≥ 180 s** (por ejemplo, `AbortController`). Mientras espera:

- Deshabilita el botón de enviar y el input.
- Muestra “Analizando…” con un indicador de progreso.
- No envíes otra pregunta en la misma sesión hasta que termine (el backend serializa, pero la UI debe prevenirlo).

### 5.4 `POST /reset`

Requiere token. Borra la sesión del usuario.

**Request:**

```json
{ "session_id": "<session_id>" }
```

**Respuesta `200`:**

```json
{ "ok": true }
```

Es idempotente: si la sesión no existe o no pertenece al usuario, igual devuelve `{"ok": true}`. Úsalo al pulsar “Nueva conversación” o al cerrar sesión; después limpia el `session_id` y los mensajes locales. No afecta el límite de preguntas por hora.

## 6. Formato de `charts[]`

Cada gráfico tiene esta forma:

```ts
export type ChartType = 'line' | 'bar' | 'area' | 'pie';

export interface ChartSeries {
  name: string;
  data: (number | null)[];
}

export interface Chart {
  chart_type: ChartType;
  title: string;
  x: string[];
  series: ChartSeries[];
  y_unit: string;
}
```

Ejemplo real (curva de demanda por hora; valores redondeados):

```json
{
  "chart_type": "line",
  "title": "Curva de Demanda Promedio por Hora (kW)",
  "x": ["0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11",
        "12", "13", "14", "15", "16", "17", "18", "19", "20", "21", "22", "23"],
  "series": [
    {
      "name": "kW",
      "data": [6.8699, 6.7326, 6.7290, 6.7529, 6.6767, 6.6297,
               6.6062, 6.5882, 7.7772, 13.1442, 14.0710, 14.2262,
               14.3821, 14.1267, 13.9622, 13.7632, 13.5286, 13.5446,
               11.8202, 8.5434, 7.1024, 7.0177, 6.8251, 6.7732]
    }
  ],
  "y_unit": "kW"
}
```

Ejemplo real (composición punta / fuera de punta):

```json
{
  "chart_type": "pie",
  "title": "Distribución del consumo: punta vs fuera de punta",
  "x": ["punta", "fuera_punta"],
  "series": [
    { "name": "kWh", "data": [653.95, 4910.65] }
  ],
  "y_unit": "kWh"
}
```

Reglas:

- `line` y `area`: series temporales. `x` son las etiquetas (horas, fechas, meses); cada `series[].data` debe alinearse por índice con `x`. Los `null` son huecos.
- `bar`: rankings o comparaciones; misma alineación `x` ↔ `data`.
- `pie`: una sola serie y un valor por categoría. Usa `x[i]` como etiqueta y `series[0].data[i]` como valor. Si `x` viene vacío o no coincide en longitud, usa `series[0].name` como etiqueta genérica.
- `y_unit`: unidad del eje Y (`kWh`, `kW`, `V`, `A`, `S/`, `%`). Puede venir vacío.
- `title` y `y_unit` siempre son strings.
- El backend sanea los gráficos: descarta tipos inválidos, series vacías y gráficos con todos los valores nulos; convierte números con formato (`"2,436.0"`, `"S/ 123"`) a `number`; convierte los `x` a string.
- **Deduplica por contenido:** en respuestas con `error: "incompleto"` el modelo puede repetir el mismo gráfico varias veces (se observaron 6 gráficos `pie` idénticos). El backend los deduplica después de sanear, comparando el contenido: `1` y `1.0`, o `"1,200.5"` y `1200.5`, cuentan como el mismo dato. El ejemplo de la sección 9 mantiene un dedup en el cliente como defensa por si apunta a un backend anterior.

## 7. Errores y manejo en la UI

Todos los errores tienen cuerpo JSON `{ "detail": "..." }`.

| HTTP | Cuándo | `detail` típico | Acción en la UI |
|---|---|---|---|
| `400` | Mensaje vacío o > 2000 caracteres | `Mensaje vacío.` / `El mensaje supera 2000 caracteres.` | Validar en el cliente; mostrar el error junto al input. |
| `401` | Falta el header, formato incorrecto, token inválido/vencido | `Falta el header Authorization.` / `Sesión inválida o vencida.` | Limpiar la sesión y redirigir al login. |
| `403` | Usuario sin `is_user_energy_monitoring`, sin empresas o sin el módulo del asistente | `El usuario no tiene habilitado el monitoreo de energía.` / `El usuario no tiene empresas asignadas.` | Mostrar “Tu usuario no tiene acceso al asistente” y no reintentar. |
| `404` | `session_id` inexistente, vencido o de otro usuario | `Conversación no encontrada o vencida.` | Limpiar `session_id`, avisar “La conversación venció” y ofrecer empezar de nuevo. |
| `429` | Límite de preguntas/hora por usuario (piloto: 10) | `Alcanzaste el límite de preguntas por hora. Intenta más tarde.` | Deshabilitar el envío y mostrar el mensaje; no hay `Retry-After`. |
| `502` | Falló el modelo/OpenRouter o la API de Django no respondió | `El asistente no pudo responder. Intenta de nuevo.` / `No se pudo validar la sesión (API no disponible).` | Mostrar error y permitir reintentar manualmente. |
| `503` | Base de datos/contexto no disponible | `El asistente no está disponible en este momento.` / `No se pudo cargar la información de la empresa.` | Mostrar “Servicio temporalmente no disponible” y permitir reintentar. |

`error: "incompleto"` llega con HTTP `200`. Significa que el modelo no terminó toda la respuesta (por ejemplo, alcanzó el límite de pasos). Muestra el `answer` y los `charts` que hayan llegado, con una advertencia discreta: “La respuesta puede estar incompleta; intenta reformular la pregunta”.

Timeout de red: si el navegador aborta a los 180 s, muestra “El asistente tardó demasiado” y permite reintentar. No reintentes automáticamente: cada intento consume cuota y puede duplicar la pregunta.

## 8. Sesiones y límites

Los valores de esta sección son configurables en el backend. **El piloto usa 10 preguntas/hora, 30 minutos de TTL y 2 sesiones por usuario**; no los hardcodees en el frontend, muéstralos solo como referencia.

- El primer `/chat` sin `session_id` crea una sesión y devuelve un `session_id` de 32 caracteres hex. Guárdalo en el estado de la pantalla y envíalo en cada pregunta posterior.
- TTL: **30 minutos** de inactividad en el piloto (`CLIENTE_SESION_TTL_MIN`). Si expira, `/chat` devuelve `404`.
- Máximo **2 sesiones por usuario** en el piloto (`CLIENTE_MAX_SESIONES_USUARIO`). Al crear la tercera, el backend elimina la más antigua. Si el usuario tiene varias pestañas, comparten ese límite.
- Una sesión pertenece al `user_id` y a sus `enterprise_ids`. Otro usuario recibe `404` (no se revela que existe).
- Las sesiones viven **en memoria** del proceso. Si el backend se reinicia, todos los `session_id` dejan de existir (`404`). El frontend debe estar preparado para empezar una conversación nueva.
- Las preguntas de una misma sesión se serializan en el servidor; aun así, deshabilita el envío mientras hay una petición en curso.
- Límite de uso: **10 preguntas por usuario en una ventana deslizante de 1 hora** en el piloto (`CLIENTE_MAX_PREGUNTAS_HORA`). Cada `/chat` válido consume una; un `400`/`401`/`403`/`404` no consume. Un `502`/`503` del modelo sí puede consumir.
- Mensaje máximo: **2000 caracteres**.

## 9. Ejemplo de cliente TypeScript

```ts
const CHAT_API_URL =
  import.meta.env.VITE_CHAT_API_URL ?? 'http://127.0.0.1:8010/api/cliente';

export type ChartType = 'line' | 'bar' | 'area' | 'pie';

export interface ChartSeries {
  name: string;
  data: (number | null)[];
}

export interface Chart {
  chart_type: ChartType;
  title: string;
  x: string[];
  series: ChartSeries[];
  y_unit: string;
}

export interface UserMe {
  user: { id: number; nombre: string };
  empresas: { id: number; name: string }[];
  sugerencias: string[];
}

export interface ChatResponse {
  session_id: string;
  answer: string;
  charts: Chart[];
  error: null | 'incompleto';
}

export class ChatApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

async function request<T>(
  path: string,
  token: string,
  init: RequestInit = {},
  timeoutMs = 180_000,
): Promise<T> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);

  try {
    const res = await fetch(`${CHAT_API_URL}${path}`, {
      ...init,
      signal: controller.signal,
      headers: {
        Authorization: `Token ${token}`,
        ...(init.body ? { 'Content-Type': 'application/json' } : {}),
        ...init.headers,
      },
    });

    const data = await res.json().catch(() => null);

    if (!res.ok) {
      throw new ChatApiError(
        res.status,
        data?.detail ?? `Error ${res.status}`,
      );
    }

    return data as T;
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') {
      throw new ChatApiError(0, 'El asistente tardó demasiado. Intenta de nuevo.');
    }
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

export const chatApi = {
  health: () =>
    fetch(`${CHAT_API_URL}/health`).then(
      (res) => res.json() as Promise<{ ok: boolean }>,
    ),

  me: (token: string) => request<UserMe>('/me', token),

  chat: (token: string, message: string, sessionId?: string) =>
    request<ChatResponse>('/chat', token, {
      method: 'POST',
      body: JSON.stringify({ message, session_id: sessionId }),
    }),

  reset: (token: string, sessionId: string) =>
    request<{ ok: true }>('/reset', token, {
      method: 'POST',
      body: JSON.stringify({ session_id: sessionId }),
    }),
};
```

Hook mínimo de React (pseudo-código):

```tsx
function useChat(token: string) {
  const [me, setMe] = useState<UserMe | null>(null);
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [messages, setMessages] = useState<Message[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    chatApi.me(token).then(setMe).catch((e) => setError(e.message));
  }, [token]);

  async function send(message: string) {
    if (!message.trim() || loading) return;
    setLoading(true);
    setError(null);
    setMessages((prev) => [...prev, { role: 'user', content: message }]);

    try {
      const res = await chatApi.chat(token, message, sessionId ?? undefined);
      setSessionId(res.session_id);
      setMessages((prev) => [
        ...prev,
        {
          role: 'assistant',
          content: res.answer,
          charts: dedupeCharts(res.charts),
          incomplete: res.error === 'incompleto',
        },
      ]);
    } catch (e) {
      if (e instanceof ChatApiError && e.status === 404) {
        setSessionId(null);
      }
      setError(e instanceof Error ? e.message : 'Error inesperado');
    } finally {
      setLoading(false);
    }
  }

  async function reset() {
    if (sessionId) {
      await chatApi.reset(token, sessionId).catch(() => undefined);
    }
    setSessionId(null);
    setMessages([]);
    setError(null);
  }

  return { me, messages, loading, error, send, reset };
}

function dedupeCharts(charts: Chart[]): Chart[] {
  // El backend ya deduplica por contenido; se mantiene como defensa por si
  // el frontend apunta a una versión anterior del asistente.
  const seen = new Set<string>();
  return charts.filter((chart) => {
    const key = JSON.stringify(chart);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}
```

## 10. Estructura sugerida de la pantalla

1. **Cabecera:** nombre del usuario, empresa(s) y estado del asistente (`/health`).
2. **Historial:** mensajes del usuario y del asistente. El `answer` se renderiza como Markdown (con `react-markdown` + `remark-gfm` + `rehype-sanitize`). Nunca uses `dangerouslySetInnerHTML` con HTML sin sanear.
3. **Gráficos:** debajo de cada respuesta, renderiza cada `Chart` (Recharts, Chart.js o ECharts). Usa `title` como título, `y_unit` como sufijo del eje, y `x` como categorías. Para `pie`, usa `x[i]`/`series[0].data[i]`.
4. **Sugerencias iniciales:** chips con `me.sugerencias` cuando no hay mensajes.
5. **Input:** textarea con contador de caracteres (máx. 2000), `Enter` para enviar y `Shift+Enter` para salto de línea. Deshabilitado mientras `loading`.
6. **Estado de carga:** “Analizando…” + spinner; opcionalmente un contador de segundos.
7. **Errores:** banner inline con el `detail`; para `404`, botón “Nueva conversación”; para `429`, mensaje de límite; para `502/503`, botón “Reintentar”.
8. **Nueva conversación:** llama a `/reset` y limpia mensajes, `session_id` y `error`.

Accesibilidad: usa `aria-live="polite"` para el estado de carga y los errores; mantén el foco en el input; no bloquees el scroll del historial.

## 11. Pruebas manuales

### Bash / Git Bash

```bash
BASE="http://127.0.0.1:8010/api/cliente"
TOKEN="<token>"

curl -s "$BASE/health"

curl -s -H "Authorization: Token $TOKEN" "$BASE/me"

curl -s --max-time 180 -X POST "$BASE/chat" \
  -H "Authorization: Token $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"message":"¿Cuál fue el consumo de energía de ayer en Scotiabank?"}'
```

### PowerShell (Windows)

Para evitar que PowerShell rompa las comillas del JSON, escribe el body en un archivo UTF-8 sin BOM:

```powershell
$BASE = 'http://127.0.0.1:8010/api/cliente'
$TOKEN = '<token>'
$body = '{"message":"¿Cuál fue el consumo de energía de ayer en Scotiabank?"}'
$file = Join-Path $env:TEMP 'chat.json'
[IO.File]::WriteAllText($file, $body, [Text.UTF8Encoding]::new($false))

curl.exe -s -H "Authorization: Token $TOKEN" "$BASE/me"
curl.exe -s --max-time 180 -X POST "$BASE/chat" `
  -H "Authorization: Token $TOKEN" `
  -H "Content-Type: application/json" `
  --data-binary "@$file"
```

Guarda el `session_id` de la respuesta y úsalo en la siguiente pregunta:

```json
{ "message": "¿Y el mes pasado?", "session_id": "<session_id>" }
```

Reset:

```powershell
$body = '{"session_id":"<session_id>"}'
[IO.File]::WriteAllText($file, $body, [Text.UTF8Encoding]::new($false))
curl.exe -s -X POST -H "Authorization: Token $TOKEN" `
  -H "Content-Type: application/json" --data-binary "@$file" "$BASE/reset"
```

### Casos negativos

| Prueba | Esperado |
|---|---|
| `GET /me` sin token | `401` |
| `GET /me` con token inválido | `401` |
| `POST /chat` con `message` vacío | `400` |
| `POST /chat` con `session_id` inexistente | `404` |
| `POST /chat` después de `/reset` | `404` |
| Origen CORS no permitido | preflight `400` |

## 12. Despliegue (referencia para backend)

- `api_cliente.py` debe correr con **un solo worker**: las sesiones y el límite por hora viven en memoria. Con varios workers, un `session_id` creado en un worker puede dar `404` en otro.
- Nginx (cuando se despliegue):

  ```nginx
  location /api/cliente/ {
      proxy_pass http://127.0.0.1:8010;
  }
  ```

  Sin barra final en `proxy_pass`: la ruta `/api/cliente/...` debe llegar completa al servicio.
- Si hay ALB/balanceador, sube el idle timeout a **300 s** para que las respuestas largas no corten la conexión.
- Variables de entorno relevantes: `OPENROUTER_API_KEY`, `CLIENTE_MODEL`, `CLIENTE_CORS_ORIGINS`, `CLIENTE_PORT`, `ZEIA_API_URL`, `IA_DB_*`, `CLIENTE_MODULO_URL`.
- `CLIENTE_MODULO_URL` está vacío mientras Django no exponga el módulo `asistente_ia`; cuando exista, configúralo para exigir el permiso y devolver `403` a quien no lo tenga.
- El frontend solo necesita la base URL; no debe conocer credenciales de base de datos ni la API key del modelo.

## 13. Checklist de aceptación

- [ ] La pantalla carga `/me` y muestra usuario, empresa(s) y sugerencias.
- [ ] El primer mensaje crea una sesión y muestra la respuesta.
- [ ] El seguimiento conserva el `session_id` y el contexto.
- [ ] El Markdown se renderiza con tablas y sanitización.
- [ ] Los gráficos `line`, `bar`, `area` y `pie` se renderizan; el backend ya deduplica los idénticos.
- [ ] `error: "incompleto"` muestra una advertencia sin romper la respuesta.
- [ ] `400`, `401`, `403`, `404`, `429`, `502` y `503` tienen un estado de UI claro.
- [ ] El envío se deshabilita mientras hay una petición en curso.
- [ ] El timeout del cliente es ≥ 180 s y el error de timeout es comprensible.
- [ ] “Nueva conversación” llama a `/reset` y limpia el estado local.
- [ ] La URL de producción se toma de `VITE_CHAT_API_URL`.
- [ ] El origen del frontend está en `CLIENTE_CORS_ORIGINS`.

## 14. Limitaciones conocidas

- Sin streaming SSE: la respuesta llega completa al final.
- Sesiones en memoria: se pierden al reiniciar el backend.
- Sin selector de empresa: el agente usa todas las empresas del usuario.
- El modelo puede repetir gráficos en respuestas `incompleto`; el backend los deduplica por contenido. El cliente puede mantener un dedup defensivo.
- Las cifras de costos que aparezcan en el texto pueden ser estimaciones del modelo; el contrato de la API no las valida.
