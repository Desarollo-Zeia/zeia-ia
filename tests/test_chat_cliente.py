"""Pruebas del chat para clientes (sin base de datos ni red).

    python -m unittest tests.test_chat_cliente -v

Cubre: validación de SQL en modo cliente, herramientas disponibles, prompt
sin datos de otros clientes, autenticación contra /user/me/ (mockeada),
sesiones con dueño, límite de uso y la API (FastAPI TestClient).
"""
from __future__ import annotations

import json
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

from src import agent as agent_mod  # noqa: E402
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

    def test_error_sql_incluye_hint(self):
        error = ValueError("function round(double precision, integer) does not exist")
        with mock.patch.object(db, "run_query_cliente", side_effect=error):
            out = tools.dispatch("run_query", '{"sql": "SELECT 1"}', enterprise_ids=(13,))
        data = json.loads(out)
        self.assertIn("hint", data)
        self.assertIn("numeric", data["hint"])

    def test_error_timeout_y_billingcycle_incluyen_hint(self):
        casos = (
            (ValueError("canceling statement due to statement timeout"), "billingcycle"),
            (ValueError("column bc.headquarter_id does not exist"), "energy_headquarter_id"),
        )
        for error, esperado in casos:
            with self.subTest(error=str(error)):
                with mock.patch.object(db, "run_query_cliente", side_effect=error):
                    out = tools.dispatch("run_query", '{"sql": "SELECT 1"}',
                                         enterprise_ids=(13,))
                data = json.loads(out)
                self.assertIn("hint", data)
                self.assertIn(esperado, data["hint"])


class PromptCliente(unittest.TestCase):
    def test_no_menciona_otros_clientes(self):
        p = prompts.build_prompt_cliente("Empresa: Demo (id 999)", [999])
        self.assertEqual(NOMBRES_CLIENTES.findall(p), [])
        self.assertNotIn("list_documents", p)
        self.assertIn("## Contexto del usuario", p)
        self.assertIn("Empresa: Demo (id 999)", p)
        self.assertIn("## Cómo trabajar", p)

    def test_contexto_incluye_ciclos_de_facturacion(self):
        texto = contexto_cliente.formatear(
            [{"id": 1, "name": "Acme"}], [], [], [],
            ciclos=[
                {"name": "Noviembre 2026", "start_date": "2026-10-29",
                 "end_date": "2026-11-28", "total_consumption": 8251.51,
                 "total_amount": 4950.91, "headquarter_name": "Jockey Plaza"},
                {"name": "Noviembre 2026", "start_date": "2026-10-29",
                 "end_date": "2026-11-28", "total_consumption": 8755.75,
                 "total_amount": 5253.45, "headquarter_name": "SITE Barranco"},
            ])
        self.assertIn("## Facturación mensual", texto)
        self.assertIn("Noviembre 2026", texto)
        self.assertIn("8,251.5 kWh", texto)
        self.assertIn("Jockey Plaza", texto)
        self.assertIn("Total: 17,007.3 kWh", texto)

    def test_incluye_hints_de_postgres(self):
        p = prompts.build_prompt_cliente("Empresa: Demo (id 999)", [999])
        self.assertIn("EXTRACT(HOUR FROM TIMESTAMP", p)
        self.assertIn("ROUND(valor::numeric, 2)", p)
        self.assertIn("charge_for_active_energy", p)

    def test_incluye_regla_de_periodos_mensuales(self):
        p = prompts.build_prompt_cliente("Empresa: Demo (id 999)", [999])
        self.assertIn("Regla para periodos mensuales", p)
        self.assertIn("Facturación mensual", p)
        self.assertIn("NO ejecutes SQL", p)
        self.assertIn("energy_headquarter_id", p)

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


class _FakeMessage:
    def __init__(self, content=None, tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls or []

    def model_dump(self, exclude_none=True):
        data = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            data["tool_calls"] = [
                {"id": tc.id, "type": "function",
                 "function": {"name": tc.function.name,
                              "arguments": tc.function.arguments}}
                for tc in self.tool_calls
            ]
        if exclude_none:
            data = {k: v for k, v in data.items() if v is not None}
        return data


class _FakeCompletions:
    def __init__(self, respuestas):
        self.respuestas = list(respuestas)
        self.llamadas = []

    def create(self, **kwargs):
        self.llamadas.append(kwargs)
        if not self.respuestas:
            raise AssertionError("El agente pidió más respuestas de las previstas")
        return self.respuestas.pop(0)


class _FakeClient:
    def __init__(self, respuestas):
        self.chat = SimpleNamespace(completions=_FakeCompletions(respuestas))


def _tool_call(name, args, call_id="tc1"):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name,
                                arguments=json.dumps(args, ensure_ascii=False)),
    )


def _llm_response(content=None, tool_calls=None, prompt=100, completion=10):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=_FakeMessage(content, tool_calls))],
        usage=SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion),
    )


class AgenteClienteLoop(unittest.TestCase):
    """El agente de clientes no debe quedarse repitiendo tool calls."""

    def setUp(self):
        self._dispatch_patch = mock.patch.object(
            agent_mod, "dispatch", side_effect=self._dispatch)
        self.dispatch = self._dispatch_patch.start()
        self.addCleanup(self._dispatch_patch.stop)

    def _dispatch(self, name, arguments_json, **kwargs):
        if name == "run_query":
            return json.dumps({
                "columns": ["hour", "avg_kw"],
                "rows": [["0", 5.0], ["1", 7.0], ["2", 6.0]],
                "row_count": 3,
                "truncated": False,
            })
        if name == "render_chart":
            return json.dumps({"ok": "registrado"})
        return json.dumps({})

    def _agente(self, respuestas, **kwargs):
        fake = _FakeClient(respuestas)
        p_openai = mock.patch.object(agent_mod, "OpenAI", return_value=fake)
        p_tunnel = mock.patch.object(agent_mod.tunnel, "ensure_tunnel",
                                     lambda base: None)
        p_openai.start()
        p_tunnel.start()
        self.addCleanup(p_openai.stop)
        self.addCleanup(p_tunnel.stop)
        tenant = agent_mod.TenantContext(
            user_id=7, enterprise_ids=(13,),
            system_prompt="Eres un asistente de prueba.")
        agent = agent_mod.EnergyAgent(
            tenant=tenant,
            max_iterations=kwargs.get("max_iterations", 8),
            max_tool_rounds=kwargs.get("max_tool_rounds", 5),
            max_charts=kwargs.get("max_charts", 3),
            force_final_after_chart=kwargs.get("force_final_after_chart", True),
        )
        return agent, fake

    @staticmethod
    def _chart(data=None, title="Demanda"):
        return {
            "chart_type": "line",
            "title": title,
            "x": ["0", "1"],
            "series": [{"name": "kW", "data": data or [5, 7]}],
        }

    def test_cierra_tras_primer_grafico(self):
        chart = self._chart()
        respuestas = [
            _llm_response(tool_calls=[_tool_call("run_query", {"sql": "SELECT 1"}, "q1")]),
            _llm_response(tool_calls=[_tool_call("render_chart", chart, "c1")]),
            _llm_response(content="La demanda máxima fue 7 kW."),
        ]
        agent, fake = self._agente(respuestas)
        result = agent.ask("curva")
        self.assertEqual(result.iterations, 3)
        self.assertIsNone(result.error)
        self.assertFalse(result.fallback)
        self.assertEqual(len(result.charts), 1)
        self.assertEqual(len(result.queries), 1)
        self.assertIn("7 kW", result.answer)
        self.assertIn("tools", fake.chat.completions.llamadas[1])
        self.assertEqual(fake.chat.completions.llamadas[2]["tool_choice"], "none")

    def test_extrae_grafico_escrito_como_texto(self):
        llamada = (
            'render_chart(chart_type="bar", title="Consumo", x=["A", "B"], '
            'series=[{"name": "kWh", "data": [1, 2]}], y_unit="kWh")'
        )
        respuestas = [
            _llm_response(tool_calls=[_tool_call("run_query", {"sql": "SELECT 1"}, "q1")]),
            _llm_response(content="Resumen de consumo.\n\n" + llamada + "\n\n💡 Nota."),
        ]
        agent, _ = self._agente(respuestas)
        result = agent.ask("consumo")
        self.assertEqual(len(result.charts), 1)
        self.assertEqual(result.charts[0]["chart_type"], "bar")
        self.assertNotIn("render_chart(", result.answer)
        self.assertIn("Resumen de consumo.", result.answer)

    def test_no_duplica_grafico_textual_si_hay_tool(self):
        chart = self._chart()
        llamada = (
            'render_chart(chart_type="line", title="Demanda", x=["0", "1"], '
            'series=[{"name": "kW", "data": [5, 7]}])'
        )
        respuestas = [
            _llm_response(tool_calls=[_tool_call("run_query", {"sql": "SELECT 1"}, "q1")]),
            _llm_response(tool_calls=[_tool_call("render_chart", chart, "c1")]),
            _llm_response(content="Respuesta.\n\n" + llamada),
        ]
        agent, _ = self._agente(respuestas)
        result = agent.ask("curva")
        self.assertEqual(len(result.charts), 1)
        self.assertNotIn("render_chart(", result.answer)

    def test_limpia_tool_call_del_texto_final(self):
        respuestas = [
            _llm_response(tool_calls=[_tool_call("run_query", {"sql": "SELECT 1"}, "q1")]),
            _llm_response(tool_calls=[_tool_call("render_chart", self._chart(), "c1")]),
            _llm_response(content=(
                "Resumen válido.\n<tool_call>\n<function=render_chart>\n"
                "<parameter=title>Demanda</parameter>\n</function>\n</tool_call>"
            )),
        ]
        agent, _ = self._agente(respuestas)
        result = agent.ask("curva")
        self.assertEqual(result.answer, "Resumen válido.")
        self.assertNotIn("<tool_call>", result.answer)

    def test_grafico_duplicado_no_se_repite(self):
        chart = self._chart()
        respuestas = [
            _llm_response(tool_calls=[_tool_call("run_query", {"sql": "SELECT 1"}, "q1")]),
            _llm_response(tool_calls=[_tool_call("render_chart", chart, "c1")]),
            _llm_response(tool_calls=[_tool_call("render_chart", chart, "c2")]),
            _llm_response(content="Respuesta final."),
        ]
        agent, fake = self._agente(respuestas, force_final_after_chart=False)
        result = agent.ask("curva")
        self.assertEqual(result.iterations, 4)
        self.assertIsNone(result.error)
        self.assertEqual(len(result.charts), 1)
        nombres = [c.args[0] for c in self.dispatch.call_args_list]
        self.assertEqual(nombres.count("render_chart"), 1)
        self.assertEqual(fake.chat.completions.llamadas[3]["tool_choice"], "none")

    def test_run_query_duplicada_no_se_repite(self):
        respuestas = [
            _llm_response(tool_calls=[_tool_call("run_query", {"sql": "SELECT 1"}, "q1")]),
            _llm_response(tool_calls=[_tool_call("run_query", {"sql": "SELECT 1"}, "q2")]),
            _llm_response(content="Respuesta final."),
        ]
        agent, fake = self._agente(respuestas, force_final_after_chart=False)
        result = agent.ask("consumo")
        self.assertEqual(result.iterations, 3)
        self.assertEqual(len(result.queries), 1)
        nombres = [c.args[0] for c in self.dispatch.call_args_list]
        self.assertEqual(nombres.count("run_query"), 1)
        self.assertEqual(fake.chat.completions.llamadas[2]["tool_choice"], "none")

    def test_max_rondas_tools_fuerza_final(self):
        respuestas = [
            _llm_response(tool_calls=[_tool_call("run_query", {"sql": f"SELECT {i}"}, f"q{i}")])
            for i in range(5)
        ]
        respuestas.append(_llm_response(content="Listo."))
        agent, fake = self._agente(respuestas, max_tool_rounds=5,
                                   force_final_after_chart=False)
        result = agent.ask("varias consultas")
        self.assertEqual(result.iterations, 6)
        self.assertEqual(result.answer, "Listo.")
        self.assertEqual(fake.chat.completions.llamadas[5]["tool_choice"], "none")

    def test_limite_iteraciones_usa_fallback(self):
        charts = [self._chart([5, 7]), self._chart([6, 8])]
        respuestas = [
            _llm_response(tool_calls=[_tool_call("run_query", {"sql": "SELECT 1"}, "q1")]),
        ] + [
            _llm_response(tool_calls=[_tool_call("render_chart", c, f"c{i}")])
            for i, c in enumerate(charts)
        ]
        agent, _ = self._agente(respuestas, max_iterations=3, max_tool_rounds=99,
                                force_final_after_chart=False, max_charts=99)
        result = agent.ask("curva")
        self.assertEqual(result.iterations, 3)
        self.assertIsNone(result.error)
        self.assertTrue(result.fallback)
        self.assertIn("máximo", result.answer.lower())
        self.assertIn("mínimo", result.answer.lower())

    def test_sin_datos_no_inventa_fallback(self):
        respuestas = [
            _llm_response(tool_calls=[_tool_call("render_chart", self._chart([5, 7]), "c1")]),
            _llm_response(tool_calls=[_tool_call("render_chart", self._chart([6, 8]), "c2")]),
        ]
        agent, _ = self._agente(respuestas, max_iterations=2, max_tool_rounds=99,
                                force_final_after_chart=False, max_charts=99)
        result = agent.ask("curva")
        self.assertEqual(result.iterations, 2)
        self.assertEqual(result.error, "max_iterations")
        self.assertFalse(result.fallback)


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


class CrearAgenteCliente(unittest.TestCase):
    def test_pasa_la_configuracion_del_piloto(self):
        import api_cliente
        user = auth_cliente.UserContext(7, "a@b.pe", "Ana", (13,))
        ctx = SimpleNamespace(texto="Empresa: Demo (id 13)", empresas=[])
        with mock.patch.object(api_cliente.contexto_cliente, "cargar", return_value=ctx), \
                mock.patch.object(api_cliente, "EnergyAgent") as fake_agent:
            api_cliente.crear_agente(user)
        kwargs = fake_agent.call_args.kwargs
        self.assertEqual(kwargs["max_iterations"], config.CLIENTE_MAX_ITERACIONES)
        self.assertEqual(kwargs["max_tool_rounds"], config.CLIENTE_MAX_RONDAS_TOOLS)
        self.assertEqual(kwargs["max_charts"], config.CLIENTE_MAX_GRAFICOS)
        self.assertEqual(kwargs["force_final_after_chart"],
                         config.CLIENTE_FORZAR_FINAL_TRAS_GRAFICO)
        self.assertEqual(kwargs["tenant"].enterprise_ids, (13,))


if __name__ == "__main__":
    unittest.main()
