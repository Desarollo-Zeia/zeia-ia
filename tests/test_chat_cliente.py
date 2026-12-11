"""Pruebas del chat para clientes (sin base de datos ni red).

    python -m unittest tests.test_chat_cliente -v

Cubre: validación de SQL en modo cliente, herramientas disponibles, prompt
sin datos de otros clientes, autenticación contra /user/me/ (mockeada),
sesiones con dueño, límite de uso y la API (FastAPI TestClient).
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
if not (ROOT / ".env").exists():
    os.environ.setdefault("OPENROUTER_API_KEY", "sin-uso-en-pruebas")

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    from fastapi.testclient import TestClient

from src import auth_cliente, config, contexto_cliente, db, prompts, tools  # noqa: E402
from src.sesiones_cliente import LimiteUso, SesionesCliente, auditar  # noqa: E402

NOMBRES_CLIENTES = re.compile(
    r"Sanna|BanBif|Oechsle|Pizza Hut|Burger King|KFC|Madam Tusan|TestCorp|Kallpa|"
    r"TIENDAS PERUANAS|Salaverry|San Borja|TG-TR|\bBK\b")


class ValidacionSqlCliente(unittest.TestCase):
    RECHAZADAS = [
        "SELECT set_config('ia.enterprise_ids', '1,2,3', true)",
        "SELECT pg_catalog.set_config('ia.enterprise_ids', '1', true)",
        "SELECT current_setting('ia.enterprise_ids')",
        "SELECT query FROM pg_stat_activity",
        "SELECT * FROM information_schema.tables",
        "SELECT * FROM public.readings_reading",
        "SELECT * FROM PUBLIC . authtoken_token",
        'SELECT U&"set\\005fconfig"(\'a\', \'b\', true)',
        "SELECT * FROM dblink('x', 'y')",
        "SET ia.enterprise_ids = '1'",
        "DELETE FROM readings_reading",
        "SELECT 1; SELECT 2",
    ]

    def test_rechaza_lo_que_sale_del_esquema_ia(self):
        for sql in self.RECHAZADAS:
            with self.subTest(sql=sql), self.assertRaises(db.UnsafeQueryError):
                db.validate_sql_cliente(sql)

    def test_acepta_consultas_normales(self):
        sql = ('SELECT mp.name, MAX(r."EPpos_value") - MIN(r."EPpos_value") AS kwh '
               "FROM readings_reading r JOIN enterprises_measurementpoint mp "
               "ON r.measurement_point_id = mp.id "
               "WHERE r.created_at >= '2026-10-01 00:00-05' GROUP BY mp.name")
        self.assertEqual(db.validate_sql_cliente(sql), sql)

    def test_enterprise_ids_solo_enteros_positivos(self):
        self.assertEqual(db.normalize_enterprise_ids([13, 1, 13]), "1,13")
        for malo in ([], [0], [-1], ["1; DROP TABLE x"], ["1,2"]):
            with self.subTest(malo=malo), self.assertRaises(ValueError):
                db.normalize_enterprise_ids(malo)


class HerramientasCliente(unittest.TestCase):
    def test_sin_pdfs_ni_esquemas(self):
        nombres = {t["function"]["name"] for t in tools.TOOL_SPECS_CLIENTE}
        self.assertEqual(nombres, {"list_tables", "describe_table", "run_query", "render_chart"})
        self.assertIn("list_documents", {t["function"]["name"] for t in tools.TOOL_SPECS})

    def test_dispatch_con_tenant_no_lee_pdfs(self):
        out = tools.dispatch("list_documents", "{}", enterprise_ids=(1,))
        self.assertIn("no disponible", out)
        out = tools.dispatch("extract_pdf_text", '{"filename": "enero-2025.pdf"}',
                             enterprise_ids=(1,))
        self.assertIn("no disponible", out)

    def test_dispatch_con_tenant_usa_run_query_cliente(self):
        with mock.patch.object(db, "run_query_cliente", return_value={"rows": []}) as rq, \
                mock.patch.object(db, "run_query") as interno:
            tools.dispatch("run_query", '{"sql": "SELECT 1"}', enterprise_ids=(13,))
        rq.assert_called_once_with("SELECT 1", (13,))
        interno.assert_not_called()

    def test_sql_rechazado_vuelve_como_error(self):
        out = tools.dispatch("run_query", '{"sql": "SELECT set_config(\'a\',\'b\',true)"}',
                             enterprise_ids=(13,))
        self.assertIn("rechazada por seguridad", out)


class PromptCliente(unittest.TestCase):
    def test_no_menciona_otros_clientes(self):
        p = prompts.build_prompt_cliente("Empresa: Demo (id 999)", [999])
        self.assertEqual(NOMBRES_CLIENTES.findall(p), [])
        self.assertNotIn("list_documents", p)
        self.assertIn("## Contexto del usuario", p)
        self.assertIn("Empresa: Demo (id 999)", p)
        self.assertIn("## Cómo trabajar", p)

    def test_notas_solo_para_su_empresa(self):
        self.assertNotIn("## Reglas de su empresa", prompts.build_prompt_cliente("x", [1]))
        p = prompts.build_prompt_cliente("x", [3])
        self.assertIn("## Reglas de su empresa", p)
        self.assertIn("EXCEPCIÓN OECHSLE", p)

    def test_formatear_contexto(self):
        texto = contexto_cliente.formatear(
            [{"id": 1, "name": "Acme"}],
            [{"id": 10, "name": "Lima", "is_active": True, "enterprise_id": 1,
              "energy_provider": "Luz del Sur"}],
            [{"id": 20, "name": "TG", "is_main": True, "is_active": True,
              "energy_headquarter_id": 10}],
            [{"id": 30, "name": "Llave", "is_main": True, "is_active": False,
              "electrical_panel_id": 20}],
        )
        self.assertIn("Empresa: Acme (id 1)", texto)
        self.assertIn("Sede Lima (id 10, concesionaria Luz del Sur)", texto)
        self.assertIn("Tablero TG (id 20, tablero principal)", texto)
        self.assertIn("Punto Llave (id 30, llave general is_main) (inactivo)", texto)


def _respuesta(status: int, payload=None):
    return SimpleNamespace(status_code=status, json=lambda: payload)


ME_OK = {"id": 7, "email": "a@b.pe", "first_name": "Ana", "last_name": "Paz",
         "is_user_energy_monitoring": True, "companies": [{"id": 13, "name": "X"}],
         "energy_modules": [{"name": "IA", "url": "/energia/dashboard/asistente",
                             "is_active": True, "children": []}]}


class AuthCliente(unittest.TestCase):
    def setUp(self):
        auth_cliente.limpiar_cache()
        p = mock.patch.object(config, "CLIENTE_MODULO_URL", "")
        p.start()
        self.addCleanup(p.stop)

    def _resolver(self, payload=ME_OK, status=200, header="Token abc"):
        with mock.patch.object(auth_cliente.httpx, "get",
                               return_value=_respuesta(status, payload)) as get:
            return auth_cliente.resolve(header), get

    def test_header_faltante_o_mal_formado(self):
        for h in (None, "", "Bearer abc", "Token", "Token a b"):
            with self.subTest(h=h), self.assertRaises(auth_cliente.AuthError) as cm:
                auth_cliente.resolve(h)
            self.assertEqual(cm.exception.status, 401)

    def test_token_invalido_en_django(self):
        for status in (401, 403):
            auth_cliente.limpiar_cache()
            with self.subTest(status=status), self.assertRaises(auth_cliente.AuthError) as cm:
                self._resolver(status=status, payload={"detail": "x"})
            self.assertEqual(cm.exception.status, 401)

    def test_usa_companies_y_manda_el_token(self):
        user, get = self._resolver()
        self.assertEqual(user.enterprise_ids, (13,))
        self.assertEqual(user.nombre, "Ana Paz")
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Token abc")
        self.assertTrue(get.call_args.args[0].endswith("/user/me/"))

    def test_sin_companies_consulta_la_base(self):
        me = {k: v for k, v in ME_OK.items() if k != "companies"}
        with mock.patch.object(auth_cliente, "_enterprise_ids_desde_db",
                               return_value=(1, 3)) as dbq:
            user, _ = self._resolver(payload=me)
        dbq.assert_called_once_with(7)
        self.assertEqual(user.enterprise_ids, (1, 3))

    def test_sin_empresas_o_sin_energia(self):
        for me in ({**ME_OK, "companies": []}, {**ME_OK, "is_user_energy_monitoring": False}):
            auth_cliente.limpiar_cache()
            with self.subTest(me=me), self.assertRaises(auth_cliente.AuthError) as cm:
                self._resolver(payload=me)
            self.assertEqual(cm.exception.status, 403)

    def test_exige_modulo_si_esta_configurado(self):
        with mock.patch.object(config, "CLIENTE_MODULO_URL", "energia/dashboard/asistente"):
            user, _ = self._resolver()
            self.assertEqual(user.user_id, 7)
            auth_cliente.limpiar_cache()
            with self.assertRaises(auth_cliente.AuthError) as cm:
                self._resolver(payload={**ME_OK, "energy_modules": []})
            self.assertEqual(cm.exception.status, 403)

    def test_cache_no_vuelve_a_llamar_a_django(self):
        with mock.patch.object(auth_cliente.httpx, "get",
                               return_value=_respuesta(200, ME_OK)) as get:
            auth_cliente.resolve("Token abc")
            auth_cliente.resolve("Token abc")
        self.assertEqual(get.call_count, 1)


class Reloj:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class SesionesYLimite(unittest.TestCase):
    def test_sesion_con_duenio(self):
        s = SesionesCliente(ttl_seg=60, max_por_usuario=3)
        ses = s.crear(1, (13,), agent="a")
        self.assertIs(s.obtener(ses.session_id, 1, (13,)), ses)
        self.assertIsNone(s.obtener(ses.session_id, 2, (13,)))   # otro usuario
        self.assertIsNone(s.obtener(ses.session_id, 1, (14,)))   # cambió de empresa
        self.assertFalse(s.borrar(ses.session_id, 2))
        self.assertTrue(s.borrar(ses.session_id, 1))
        self.assertIsNone(s.obtener(ses.session_id, 1, (13,)))

    def test_expira_y_maximo_por_usuario(self):
        reloj = Reloj()
        s = SesionesCliente(ttl_seg=60, max_por_usuario=2, reloj=reloj)
        a = s.crear(1, (13,), "a")
        reloj.t += 1
        b = s.crear(1, (13,), "b")
        reloj.t += 1
        c = s.crear(1, (13,), "c")          # descarta la más antigua (a)
        self.assertIsNone(s.obtener(a.session_id, 1, (13,)))
        self.assertIsNotNone(s.obtener(b.session_id, 1, (13,)))
        reloj.t += 61
        self.assertIsNone(s.obtener(c.session_id, 1, (13,)))

    def test_limite_por_hora(self):
        reloj = Reloj()
        lim = LimiteUso(maximo=2, ventana_seg=3600, reloj=reloj)
        self.assertTrue(lim.permitir(1))
        self.assertTrue(lim.permitir(1))
        self.assertFalse(lim.permitir(1))
        self.assertTrue(lim.permitir(2))
        reloj.t += 3600
        self.assertTrue(lim.permitir(1))

    def test_auditoria_en_sqlite(self):
        import sqlite3
        from contextlib import closing
        with tempfile.TemporaryDirectory() as tmp:
            ruta = Path(tmp) / "a.sqlite"
            auditar(user_id=7, enterprise_ids=(13,), session_id="s", pregunta="hola",
                    queries=["SELECT 1"], usage={"prompt_tokens": 5}, ruta=ruta)
            with closing(sqlite3.connect(ruta)) as conn:
                fila = conn.execute("SELECT user_id, enterprise_ids, pregunta, queries,"
                                    " prompt_tokens FROM preguntas").fetchone()
        self.assertEqual(fila, (7, "13", "hola", '["SELECT 1"]', 5))


class FakeAgent:
    def __init__(self, answer="### Consumo\nOK", error=None, charts=None):
        self.answer, self.error, self.preguntas = answer, error, []
        self.charts = charts if charts is not None else [
            {"chart_type": "bar", "title": "t", "x": ["a"],
             "series": [{"name": "kWh", "data": ["1,200.5"]}]}]

    def ask(self, pregunta):
        self.preguntas.append(pregunta)
        return SimpleNamespace(
            answer=self.answer, error=self.error, queries=["SELECT 1"],
            usage={"prompt_tokens": 1, "completion_tokens": 1},
            charts=self.charts,
        )


class ApiCliente(unittest.TestCase):
    def setUp(self):
        import api_cliente
        self.api = api_cliente
        self.usuario = auth_cliente.UserContext(7, "a@b.pe", "Ana", (13,))
        api_cliente.app.dependency_overrides[api_cliente.usuario_actual] = lambda: self.usuario
        self.addCleanup(api_cliente.app.dependency_overrides.clear)
        api_cliente.sesiones = SesionesCliente(ttl_seg=600, max_por_usuario=3)
        api_cliente.limite = LimiteUso(maximo=3)
        self.agente = FakeAgent()
        for nombre, valor in (("crear_agente", lambda user: self.agente),
                              ("auditar", lambda **kw: None)):
            p = mock.patch.object(api_cliente, nombre, valor)
            p.start()
            self.addCleanup(p.stop)
        self.client = TestClient(api_cliente.app)

    def test_chat_responde_sin_sql_ni_usage(self):
        r = self.client.post("/api/cliente/chat", json={"message": "consumo de ayer"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(set(body), {"session_id", "answer", "charts", "error"})
        self.assertEqual(body["charts"][0]["series"][0]["data"], [1200.5])
        r2 = self.client.post("/api/cliente/chat",
                              json={"message": "y hoy", "session_id": body["session_id"]})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(self.agente.preguntas, ["consumo de ayer", "y hoy"])

    def test_graficos_duplicados_se_deduplican(self):
        grafico = {"chart_type": "pie", "title": "Distribución",
                   "x": ["a", "b"],
                   "series": [{"name": "kWh", "data": [1, 2]}]}
        # El modelo repite el mismo gráfico, incluso con los números como
        # texto; tras sanear y comparar por contenido debe quedar uno solo.
        copia = {**grafico, "series": [{"name": "kWh", "data": ["1", "2"]}]}
        otro = {**grafico, "title": "Otro"}
        self.agente = FakeAgent(charts=[grafico, copia, grafico, otro])
        r = self.client.post("/api/cliente/chat", json={"message": "a"})
        self.assertEqual(r.status_code, 200)
        charts = r.json()["charts"]
        self.assertEqual([c["title"] for c in charts], ["Distribución", "Otro"])
        self.assertEqual(charts[0]["series"][0]["data"], [1, 2])

    def test_sesion_ajena_404(self):
        sid = self.client.post("/api/cliente/chat", json={"message": "hola"}).json()["session_id"]
        self.usuario = auth_cliente.UserContext(8, "otro@b.pe", "Otro", (14,))
        r = self.client.post("/api/cliente/chat", json={"message": "hola", "session_id": sid})
        self.assertEqual(r.status_code, 404)

    def test_mensaje_vacio_o_largo(self):
        self.assertEqual(self.client.post("/api/cliente/chat", json={"message": "  "}).status_code, 400)
        largo = "x" * (config.CLIENTE_MAX_CHARS_MENSAJE + 1)
        self.assertEqual(self.client.post("/api/cliente/chat", json={"message": largo}).status_code, 400)

    def test_limite_429(self):
        for _ in range(3):
            self.assertEqual(self.client.post("/api/cliente/chat", json={"message": "a"}).status_code, 200)
        self.assertEqual(self.client.post("/api/cliente/chat", json={"message": "a"}).status_code, 429)

    def test_error_del_modelo_502_sin_detalle(self):
        self.agente = FakeAgent(answer="", error="Error llamando al modelo: secreto SELECT")
        r = self.client.post("/api/cliente/chat", json={"message": "a"})
        self.assertEqual(r.status_code, 502)
        self.assertNotIn("SELECT", r.text)

    def test_reset_y_sin_auth(self):
        sid = self.client.post("/api/cliente/chat", json={"message": "a"}).json()["session_id"]
        self.assertEqual(self.client.post("/api/cliente/reset", json={"session_id": sid}).status_code, 200)
        r = self.client.post("/api/cliente/chat", json={"message": "a", "session_id": sid})
        self.assertEqual(r.status_code, 404)
        self.api.app.dependency_overrides.clear()
        auth_cliente.limpiar_cache()
        self.assertEqual(self.client.post("/api/cliente/chat", json={"message": "a"}).status_code, 401)

    def test_cors_solo_origen_configurado(self):
        ok = self.client.options("/api/cliente/chat", headers={
            "Origin": config.CLIENTE_CORS_ORIGINS[0], "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type"})
        self.assertEqual(ok.headers.get("access-control-allow-origin"), config.CLIENTE_CORS_ORIGINS[0])
        malo = self.client.options("/api/cliente/chat", headers={
            "Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
        self.assertIsNone(malo.headers.get("access-control-allow-origin"))

    def test_no_expone_rutas_internas(self):
        rutas = {getattr(r, "path", "") for r in self.api.app.routes}
        self.assertFalse({"/monitor", "/api/monitor/estado", "/chat", "/api/chat"} & rutas)


if __name__ == "__main__":
    unittest.main()
