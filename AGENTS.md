# ZEIA-IA — Agente de IA para análisis de consumo energético

Agente conversacional que responde preguntas en español sobre los datos de
monitoreo energético almacenados en la base PostgreSQL `energy` (producción).

**Multi-base (desde 20-ago-2026)**: el mismo agente soporta DOS módulos/bases:
- `energia` → base `energy` (consumo eléctrico) — el original
- `ambiental` → base `valhalladb` (monitoreo ambiental de interiores: CO2,
  temperatura, humedad de salas; Sanna San Borja activa)

`EnergyAgent(base=...)` (src/agent.py) elige prompt y base. Web: selector de
módulo en el header. CLI: `python cli.py --base ambiental`. Config por
prefijos `ENERGIA_DB_*` / `AMBIENTAL_DB_*` en `.env` (`.env.example` como
plantilla). En el trabajo ambas bases corren en 127.0.0.1 (5432 energía /
5433 ambiental); en casa vía túnel SSH por base (ver docs/producto_cliente.md).

## Arquitectura

```
cli.py                  Chat en terminal (--base energia|ambiental)
webapp.py               App web (FastAPI): chat + gráficos + voz + MONITOR EN VIVO
                        (/monitor, /api/monitor/*) + reportes /reporte-semanal y
                        /reporte-gateways (con /pdf) → python webapp.py (:8000)
api_cliente.py          ★ Chat para CLIENTES del dashboard (tanstack-zeia), :8010:
                        token del login Django (/user/me/), sesiones con dueño,
                        límite/hora, auditoría (data/cliente_chat.sqlite); consulta
                        como ia_reader sobre el esquema `ia` filtrado por empresa
                        (sql/ia_schema.sql). Ver docs/chat_cliente.md
web/static/index.html   UI de chat (selector de MÓDULO + modelo, chips, 🎙 modo
                        conversación por voz con VAD: detecta habla/silencio)
web/static/monitor.html Monitor EN VIVO (salud de datos): tablero "TV" con TODOS
                        los puntos activos y los minutos de HOY (verde/rojo, sin
                        clics, auto-refresh 20s); vista Resumen tienda→punto;
                        semáforos por última lectura y ritmo; incidentes;
                        deep-links ?base=&vista=&tienda=&uid=
web/static/vendor/      echarts.min.js + marked.min.js locales (sin CDN)
src/
  monitor.py            Estado en vivo multi-base: qué punto/combo dejó de
                        reportar (última lectura + ritmo real + fuente congelada).
                        Energía=1/min; ambiental=cadencia por combo (14 días)
  config.py             Carga .env; DBConfig por base (ENERGIA_DB/AMBIENTAL_DB),
                        DEFAULT_MODEL y credenciales; alias DB_* = energía (retrocompat)
  tunnel.py             Túnel SSH POR BASE (reutiliza uno existente si el puerto ya
                        está abierto; con USE_SSH_TUNNEL_<BASE>=false NUNCA abre túnel)
  db.py                 SQLAlchemy + seguridad por base: read_only, statement_timeout,
                        validación SELECT-only (sqlparse), LIMIT y truncado;
                        get_engine(base)/run_query(sql, base); re-verifica túnel
  tools.py              Function calling: list_schemas/list_tables/describe_table/
                        run_query/render_chart (gráficos: specs capturadas en agent.py
                        y renderizadas por la web; en CLI se ignoran) — todas con base
                        + list_documents/extract_pdf_text (leer PDFs de la raíz)
  pdf_tools.py          Lista y extrae PDFs del proyecto (pdf-inspector → Markdown
                        con tablas; fallback pypdf). Facturas Kallpa: enero-2025.pdf…
                        diciembre-2025.pdf (Tiendas Peruanas S.A. = Oechsle Salaverry)
  elevenlabs.py         Voz (ElevenLabs): transcribe() STT scribe_v1 (es),
                        synthesize() TTS eleven_flash_v2_5, clean_for_speech()
                        (quita markdown/emojis, máx 1,500 chars). Sin API key la
                        UI deshabilita el mic. Endpoints: /api/voice/{status,
                        transcribe,tts,speak} (audio crudo en body, máx 10 MB).
  speech.py             Resumen HABLADO de las respuestas (la voz no lee el
                        texto: 1-3 frases con cifras clave vía LLM rápido
                        VOICE_SUMMARY_MODEL; fallback = clean_for_speech).
  telegram.py           Avisos al equipo por bot de Telegram (gratis):
                        send_message (silent=True → sin sonido), get_me,
                        get_updates; el token nunca sale en los errores.
                        Config TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID en .env.
                        + send_photo, send_chat_action, set_my_commands
  foto_salas.py         Foto de lo PEOR de hoy por módulo para el bot (/ambiental
                        salas, /energia equipos, /agua medidores): SOLO lo que
                        tuvo problemas, todas las empresas juntas, de peor a
                        mejor (máx. 10 filas + aviso al pie si hay más); barra
                        del día en tramos de 10 min verde/ámbar/rojo; HTML →
                        PNG con Playwright (Chromium; si no, Edge/Chrome).
                        foto_peores(modulo, dia=...) = ese día completo (cierre)
  foto_cierre.py        Foto de cierre: a FOTO_CIERRE (00:10) el bot manda sola,
                        sin sonido, la foto de cada módulo del día ANTERIOR
                        completo (00:00–24:00); si la PC estaba apagada, apenas
                        vuelve el bot (solo el último día). Lo enviado queda en
                        data/foto_cierre.json (no repite); no depende de AVISOS_MODO
  fotos_dia.py          Fotos del día: a FOTOS_DIA (09:00,14:00,20:00) manda solas,
                        sin sonido, las fotos de HOY acumulado (como /energia…);
                        tarde solo ≤60 min; registro en data/fotos_dia.json
  gateways.py           Mapeo EUI → gateway de Sanna (no está en las bases);
                        lo usan webapp.py (reportes por gateway) y los avisos
  avisos.py             ★ Motor de avisos automáticos (PURO: sin base ni red):
                        🔴 gateway/sede/plataforma caída 24/7, 🟠 en horario
                        (sin datos ≥60 min, batería <10 %, no mide, 3 días mal),
                        🟡 resumen 08:00; histéresis, agrupado, mantenimiento
  avisos_datos.py       Historia en memoria minuto a minuto (solo lectura) para
                        el motor: igual en vivo que en el backtest. Vigila lo
                        que reportó en 30 días, salvo lo que vuelve tras ≥30
                        días sin datos con <24 h con datos (vigilada())
  avisos_vivo.py        Motor en vivo (ciclo 5 min, hilo del bot), estado en
                        SQLite local data/ (gitignored), /avisos, /mantenimiento,
                        backtest(). AVISOS_MODO = simular (defecto) | enviar | apagado
  agent.py              Loop del agente (OpenRouter, máx 15 iteraciones, temperature 0.1)
  prompts.py            System prompt con TODO el conocimiento del dominio (¡mantener al día!)
  reporte_pdf.py        Helpers compartidos de los reportes: buscar Chrome/Edge y
                        imprimir HTML → PDF headless (espera a que el archivo esté
                        completo: tamaño estable + %%EOF)
docs/
  bitacora.md           ★ Historial de sesiones: hallazgos, decisiones, resultados
                        (leer al inicio de toda sesión; actualizar al final)
  question_catalog.md   Catálogo de preguntas de negocio + diccionario de
                        indicadores (lenguaje cliente → columnas DB)
  reportes_analisis.md  Análisis de los reportes mensuales actuales (patrones
                        adoptados: consumo base, P95, umbrales 3 niveles…)
scripts/
  test_connection.py    Verifica túnel + login + lista esquemas
  introspect.py         Regenera docs/schema.md y docs/schema_full.json (con filas de ejemplo)
  reporte_conectividad.py  ★ Reporte semanal para jefes en PDF: 1 página por empresa
                        con datos (energía + ambiental + agua), % lecturas/esperadas
                        por día (1,440 energía; 288/sensor ambiental; agua = ritmo
                        propio del medidor), rojo <90%, energía por tablero y agua
                        por tubería (sin gateways: no están en la DB) y al final la
                        conectividad final = promedio simple de sus módulos. Equipos
                        recién instalados entran la semana siguiente. Lo inactivo o
                        desactivado (la unidad o su tablero/sede/sala) no entra. Un
                        medidor de agua dependiente sale solo él, medido con las
                        lecturas de su fuente (la fuente no se muestra).
                        Consulta en vivo; Chrome headless
  reporte_alertas.py    ★ Reporte MANUAL de alertas y notificaciones por correo
                        (energía + agua + ambiental) en PDF, para un rango elegido
                        a mano (--desde/--hasta; default: semana pasada). Orden:
                        1. Resumen general (4 KPIs, gráfico de correos por día,
                        tabla alertas vs correos por módulo y 3 hallazgos);
                        2. Energía, 3. Agua y 4. Ambiental: cada bloque separa por
                        empresa, con 4 KPIs (alertas, correos, críticas y cobertura
                        media de datos) y debajo el detalle de correos día por día
                        (registrados / programados / inferidos). La cobertura diaria
                        de energía se envía a las 05:00 y en el detalle muestra el %
                        de cobertura de datos del día anterior (lecturas / puntos ×
                        1,440). Los envíos fuera del rango salen en su propia fila.
                        Sin anexos.
                        Agrupa alertas repetidas en episodios (--corte, default 15
                        min; 0 = una por alerta).
                        Fuentes: alerts_alert + alertthreshold (energía),
                        alerts_wateralert (agua), alerts_limitalert (ambiental),
                        huecos de lecturas ≥ timeout_minutes (correos de «sin
                        datos» ambiental, marcados INFERIDO) y las tablas de
                        reportes programados (estado actual: 1 correo por horario
                        12:05/21:05 con todos sus puntos; cobertura diaria; consumo
                        mensual). Cada correo lleva su evidencia: Registrado (la base
                        guarda la hora), Programado (solo configuración: no hay log
                        de envíos) o Inferido. En ambiental solo humedad y
                        temperatura de Sanna generan correo (5 destinatarios,
                        regla de negocio); CO₂ no. --sin-correos omite el anexo B.
                        Solo lectura; no envía nada.
                        Contra producción: scripts\reporte_alertas.cmd
  reporte_alertas.cmd   Atajo Windows del anterior: fuerza los túneles SSH de
                        producción (energía 55432, ambiental 5435) sin tocar .env
  telegram_setup.py     Valida el token del bot, muestra el id del grupo y con
                        --test manda 2 mensajes de prueba (con y sin sonido)
  telegram_bot.py       Bot del grupo (long polling, sin URL pública):
                        /ambiental, /energia, /agua (foto de lo peor de hoy),
                        /avisos, /mantenimiento y /ayuda; /salas = alias de
                        /ambiental; corre los avisos automáticos en un hilo y
                        la foto de cierre diaria en su bucle; solo responde en
                        TELEGRAM_CHAT_ID; una instancia por PC (candado
                        127.0.0.1:47831). Arranque: scripts\telegram_bot.cmd
                        (producción en vivo por túnel; log logs/telegram_bot.*);
                        en Mac: scripts/telegram_bot.sh --fondo (+ caffeinate)
  avisos.py             Avisos: --backtest (semanas pasadas → analisis/),
                        --ciclo (uno ahora, simulado), --estado. No envía.
                        Contra producción: scripts\avisos.cmd
  autoarranque.vbs      Al iniciar sesión lanza bot + webapp ocultos (tarea de
                        Windows); no duplica si ya corren. Lo registra
                        instalar_autoarranque.cmd/.ps1 (sin administrador)
tests/                  unittest sin DB (python -m unittest discover -s tests)
deploy/bot/             ★ Bot de Telegram SOLO en una EC2 Ubuntu 24/7 (ver README):
                        empaquetar.py (lista cerrada de archivos → dist/*.tar.gz;
                        --env arma dist/bot.env solo con variables del bot),
                        instalar.sh (usuario zeiabot, /opt/zeia-bot, systemd
                        aislado, prueba antes y vuelve atrás si falla),
                        verificar.py (bases, Telegram y Chromium sin mandar nada).
                        Con data\bot_en_servidor.txt el autoarranque de la laptop
                        ya no lanza el bot (solo la webapp).
                        EN PRODUCCIÓN desde 03-nov-2026: EC2 zeia-bot-cobertura,
                        ubuntu@23.23.69.185, llave ~/.ssh/zeia-bot-cobertura.pem.
                        Actualizar desde la Mac: bash deploy/bot/actualizar.sh
eval/
  questions.yaml        Preguntas de prueba con hechos esperados
  questions_carga.yaml  Prueba de carga: 3 meses × 2 puntos/tableros
  compare_models.py     Corre preguntas × modelos (--file para elegir YAML);
                        guarda JSON en eval/results/
docs/
  schema.md             Esquema legible de la DB (63 tablas, esquema public)
  producto_cliente.md   ★ Especificaciones del asistente multi-base para
                        clientes: config, arranque en el trabajo, sync, agente
```

## Infraestructura de datos

- **Túnel SSH energía**: `ssh -i energy.pem -N -L 55432:172.31.29.136:5432 ubuntu@54.242.41.196`
  (el código lo levanta solo si el puerto no está abierto).
- **Túnel SSH ambiental**: `ssh -i valhallaprod.pem -N -L 5435:172.31.29.136:5432 ubuntu@ec2-44-206-41-101.compute-1.amazonaws.com`
  (mismo servidor remoto 172.31.29.136; cada base con su clave/bastión porque
  pg_hba restringe `energy` desde el host ambiental).
- `*.pem` y `.env` están gitignored — NUNCA commitear.
- **DB energía**: PostgreSQL 16, base `energy`, usuario `postgres` (el manual
  decía `Postgres`/`Energy`/puerto 5435 — todo eso estaba mal; lo correcto
  está en `.env`).
- **DB ambiental**: base `valhalladb` (Django), usuario `postgres`, contraseña
  en `.env` como `AMBIENTAL_DB_PASSWORD` (¡incluye el punto final!).
- **⚠️ DBs locales (plan trabajo, 20-ago-2026)**: en la máquina del trabajo
  ambas corren en `127.0.0.1` — energía `5432`, ambiental `5433`
  (`USE_SSH_TUNNEL_*=false`). En casa: **ambas por túnel** — energía 55432
  (`ENERGIA_DB_PORT=55432`) y ambiental 5435, con `USE_SSH_TUNNEL_*=true`
  (la app levanta los túneles sola; el monitor en vivo requiere esto para no
  ver la copia congelada). Sync: `scripts/sync_db.sh <energia|ambiental>` →
  `backups/<base>/`.

## Conocimiento clave del dominio (también en src/prompts.py)

- Jerarquía: `enterprises_enterprise` → `enterprises_energyheadquarter` →
  `enterprises_electricalpanel` → `devices_device` → `enterprises_measurementpoint`.
- `readings_reading` (~8.3M filas, 1 lectura/min/punto): columnas case-sensitive
  que REQUIEREN comillas dobles: `"P_value"` (W), `"EPpos_value"` (contador
  acumulado kWh → consumo = max−min), `"PF_value"`, `"Ua_value"`, etc.
- `created_at` es timestamptz en UTC; para horas/días locales usar
  `AT TIME ZONE 'America/Lima'` (Perú, UTC-5). Horas punta: 18:00–23:00 lun–vie.
- **Trampa de timezone**: NUNCA comparar created_at (timestamptz) contra un
  `::date` pelado (se castea en UTC → corta el día a las 19:00 Lima). Bounds
  siempre `::timestamp AT TIME ZONE 'America/Lima'` o literales '-05'.
  "Últimos N días" = N días calendario completos terminando ayer (hoy es
  parcial, excluir o etiquetar). Ver bitácora sesión 3 para el bug completo.
- `alerts_alert`: alert_status (moderate/critical), subtipos (fluctuation/power/
  current/energy_subtype), `notes` con descripción legible.
- Tarifas: `enterprises_billingdata` (S//kWh punta/fuera punta, PEN),
  `enterprises_billingcycle`, `enterprises_power` (potencia contratada kW).
- **Sensible**: `historical_readinghistory.data` contiene credenciales de
  dispositivos; `accounts_user`/`authtoken_token` datos personales;
  `enterprises_measurementpointwater.dev_eui_password` es credencial del
  medidor de agua. No exponer (nunca `SELECT *` en esas tablas).
- **Agua (en la base `energy`, desde sep-2026)**: sede (energyheadquarter) →
  `enterprises_waterpipe` (tubería) → `enterprises_measurementpointwater`
  (medidor) → `readings_readingwater` (`consumo_litros`/`consumo_m3` =
  contador acumulado → consumo = MAX−MIN; `estado_*`, `bateria_v`, rssi/snr).
  Solo Scotiabank: Jockey Plaza "Kitchenette" (desde 03-sep, 1 lectura cada
  10 min) y SITE Barranco "Principal" (desde 12-oct, cada 30 min). Barranco
  "Principal" es un medidor DEPENDIENTE de SITE Barranco (`dependency`,
  `dependency_point_id` = 3): sin equipo propio, sus lecturas se derivan de
  las de SITE Barranco (`derived_from_id`). Zeia Demo
  (Surco) es de prueba. El agente (prompts.py) aún NO conoce este módulo.
- Empresas reales: Sanna, BanBif, Oechsle, Pizza Hut, Burger King, KFC,
  Madam Tusan. `TestCorp_Email` es de pruebas (ignorar).
- **Datos activos**: solo Sanna y Oechsle reportan en vivo. Madam Tusan llega
  hasta 14-may-2026; Pizza Hut 20-abr-2026; KFC/BK 11-abr-2026. Preguntas con
  fechas posteriores deben responder "sin datos" (ver regla en prompts.py).
- **Nombres de sedes**: son simples ('Salaverry', 'San Borja') y 3 sedes
  distintas se llaman 'Salaverry' (Oechsle/Pizza Hut/KFC... corregir: BK y KFC
  también). Filtrar por eh.id, no por texto concatenado ("Oechsle Salaverry"
  NO existe).
- **EPpos es contador acumulado**: JAMÁS SUM() directo; consumo = MAX−MIN por
  punto por periodo (para punta/fuera de punta, agrupar por punto Y DÍA antes
  de restar — ver patrón canónico en prompts.py).
- **Total de tablero/sede**: punto `is_main` si existe; si no, Σ puntos.
  NUNCA llave + subcircuitos (duplica). TG-RT no tiene is_main (su carga
  principal es el punto "Tomógrafo").
- **⚠️ Total de Oechsle Salaverry (criterio del cliente, sesión 8)**: el
  consumo de la sede = SOLO los 2 tableros "Llave general TG-TR1" (punto 75)
  + "TG-TR2 (TF-AA) - HVAC" (punto 76). NO sumar "Red normal" (67) ni
  "Llave General TGE-TR1" (69) aunque tengan is_main=true. Con esta regla el
  monitoreo queda ~33% por debajo de la factura → pendiente validar qué
  miden esos otros 2 puntos y el periodo de lectura del medidor BRG.
- **⚠️ Salto de contador TG-TR2 (punto 76) el 23-mar-2026**: +62,979 kWh en
  un día (único evento en feb-jul 2026). **EXPLICADO (sesión 9)**: el ADW300
  (dispositivo 71) contaba al 50% desde su instalación (12-feb): ~1,400
  kWh/día vs ~2,800 kWh/día que sumaban sus subcircuitos (49-50% exacto). El
  23-mar 16:11 lo corrigieron: el salto de +62,499 = la energía no contada
  acumulada (~45 días × ~1,390/día) y desde entonces marca 100% de sus
  subcircuitos. NO es defecto general del ADW300: el punto 75 (TG-TR1, mismo
  modelo) rinde 110-117% de sus subcircuitos de forma estable, y ningún otro
  punto de Oechsle/Sanna/Madam Tusan saltó. Marzo registrado (121 MWh) incluye
  la corrección → el real fue ~90 MWh. Los demás "duplicados" feb→mar de
  Oechsle son artefacto: las lecturas EPpos arrancaron progresivamente el
  07-14-feb (febrero parcial).
- **Tarifa Oechsle = 39.15 S//kWh** en billingdata: casi seguro error de
  digitación en la fuente (las demás son 0.65). Reportarlo con transparencia,
  no ajustar en silencio. Sanna NO tiene tarifa registrada (billing_data_id
  NULL); los reportes actuales usan ~0.155 S//kWh implícito → pendiente
  confirmar con el equipo.
- **Performance DB**: agregación 3 meses × 1 punto ≈ 25s; 2 puntos 60–100s.
  statement_timeout = 120s. Recomendación DBA: índice covering
  (measurement_point_id, created_at) INCLUDE ("EPpos_value","P_value").
- **⚠️ P_value: unidades INCONSISTENTES por dispositivo** (sesión 7): Sanna
  TGA en kW, Sanna "cuarto de bombas" en W, Oechsle en unidades raras
  (avg ~1.8, máx ~400 — nada cuadra con EPpos). NO usar P_value de Oechsle
  para demanda/potencia; validar unidades antes de reportar kW. El EPpos
  (contador) sí es confiable.
- **Facturas 2026**: enero-2026.pdf…junio-2026.pdf en la raíz (mismos campos
  que 2025). Precio 2026: 38.2–39.2 US$/MWh; mayo-2026 = 39.15 = billingdata
  exacto (tarifa validada). Demanda HFP superó 686 kW (ene/mar) sin recargo
  (Exceso HP/HFP = 0.000).

## Resultados de la comparación de modelos (eval 2026-07-28)

60 corridas (6 modelos × 10 preguntas), en `eval/results/run_20260728_170746.json`:

| Modelo | Calidad | Velocidad | Costo/10 preg. | Veredicto |
|---|---|---|---|---|
| qwen/qwen3-coder | alta, honesto ante datos faltantes | 18 s/preg. | $0.05 | **default** |
| google/gemini-2.5-flash | media-alta (errores numéricos puntuales) | 9 s/preg. | $0.04 | rápido/barato |
| openai/gpt-4.1-mini | alta | 15 s/preg. | $0.06 | alternativa |
| anthropic/claude-sonnet-4.5 | la mejor (transparencia + presentación) | 68 s/preg. | $1.78 | tier premium |
| deepseek/deepseek-v3.2 | buena | 182 s/preg. (hasta 8 min) | $0.19 | demasiado lento |
| meta-llama/llama-3.3-70b | alucina, rompe formato de tools | 11 s/preg. | $0.006 | descartado |

Prueba posterior (17-ago-2026, 4 preguntas representativas contra la DB local;
runs `20260817_151421`/`20260817_152246`): `deepseek/deepseek-v4-pro` y
`deepseek/deepseek-v4-pro-0813` lograron 4/4 correctas (103–111 s/preg.,
$0.27–0.33), honestos ante datos faltantes; **-0813** fue el más rápido y
barato. Candidato a selector web para analítica pesada (alternativa a
gpt-4.1-mini).

## Comandos

```bash
source venv/bin/activate
python scripts/test_connection.py     # verificar conectividad
python cli.py --verbose               # chat terminal (muestra herramientas/SQL)
python cli.py --base ambiental        # chat del módulo ambiental (valhalladb)
python webapp.py                      # chat + monitor → http://localhost:8000
                                      #   monitor en vivo: http://localhost:8000/monitor
python scripts/introspect.py          # regenerar docs del esquema
python scripts/analisis_huecos.py --export   # informe de huecos → dashboard :8000/gaps
python scripts/reporte_conectividad.py       # PDF semana pasada, todas las empresas → ~/Downloads
python scripts/reporte_conectividad.py --desde 2026-09-28 --hasta 2026-10-04 --empresa Sanna
python scripts/reporte_alertas.py --desde 2026-11-02 --hasta 2026-11-08   # PDF de alertas/correos
python scripts/reporte_alertas.py --desde 2026-10-01 --hasta 2026-10-31 --detalle --empresa Sanna
                                      #   --detalle = anexo evento por evento; --corte N min
scripts\reporte_alertas.cmd --desde 2026-11-02 --hasta 2026-11-08   # contra PRODUCCIÓN (túneles)
python eval/compare_models.py --questions q1_empresas_puntos  # eval rápida
python scripts/telegram_setup.py      # bot de avisos: valida token + id del grupo
python scripts/telegram_setup.py --test   # 2 mensajes de prueba al grupo
scripts\telegram_bot.cmd              # bot del grupo: /ambiental /energia /agua (en vivo)
                                      #   + avisos automáticos (AVISOS_MODO, defecto simular)
scripts\instalar_autoarranque.cmd     # tarea al iniciar sesión: bot + webapp ocultos
                                      #   (una vez; se prueba con schtasks /run /tn "ZEIA-IA autoarranque")
scripts/telegram_bot.sh --fondo       # lo mismo en Mac: segundo plano y sin reposo
                                      #   detener: pkill -INT -f scripts/telegram_bot.py
scripts\avisos.cmd --backtest --desde 2026-09-23 --hasta 2026-10-20   # avisos de 4 semanas
scripts\avisos.cmd --ciclo            # qué avisaría ahora (no envía)
scripts/sync_db.sh ambiental full     # sync de una base (dump+restore+verifica)
```

## Convenciones

- Python 3.9 (system) — usar `from __future__ import annotations` para `X | Y`.
- Respuestas del agente y comentarios del código de dominio en español.
- Solo lectura contra la DB: toda consulta pasa por `db.run_query` (validación
  + sesión read-only). No agregar rutas de escritura.

## Agent skills

### Issue tracker

Issues and specs live as GitHub issues in `alonsomorante/zeia-ia`, via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default vocabulary: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` + `docs/adr/` at the repo root. See `docs/agents/domain.md`.
