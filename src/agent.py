"""Loop del agente: conversación + function calling contra OpenRouter.

Soporta dos bases (módulos): 'energia' (base `energy`) y 'ambiental'
(base `valhalladb`). Cada agente usa el system prompt y las herramientas
de SU base (dispatch con base).
"""
from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from openai import OpenAI

from . import config, tunnel
from .prompts import PERSONA_SUFFIXES, SYSTEM_PROMPT, SYSTEM_PROMPT_AMBIENTAL
from .tools import TOOL_SPECS, TOOL_SPECS_CLIENTE, dispatch

MAX_ITERATIONS = 15

BASE_PROMPTS = {
    "energia": SYSTEM_PROMPT,
    "ambiental": SYSTEM_PROMPT_AMBIENTAL,
}

DEFAULT_PERSONA = "analista"


def _build_system_prompt(base: str, persona: str | None) -> str:
    """System prompt de la base + sufijo del perfil de usuario."""
    prompt = BASE_PROMPTS[base]
    suffix = PERSONA_SUFFIXES.get(persona or DEFAULT_PERSONA, "")
    return prompt + suffix


def _with_today(system_prompt: str) -> str:
    """Añade la fecha actual (Lima) al prompt para que el modelo no especule."""
    now = datetime.now(timezone.utc).astimezone()
    lima = now.astimezone()  # la máquina local está en Lima (UTC-5)
    fecha = lima.strftime("%Y-%m-%d (%A)")
    return system_prompt.replace(
        "## Cómo trabajar",
        f"## Fecha de hoy\nHoy es {fecha} (hora local de Perú). Usa SIEMPRE esta fecha "
        f"como referencia para 'hoy', 'ayer', 'esta semana', 'este mes', etc.\n\n"
        f"## Cómo trabajar",
        1,
    )


@dataclass
class AgentResult:
    answer: str
    queries: list = field(default_factory=list)  # SQL ejecutadas
    charts: list = field(default_factory=list)   # specs de gráficos
    iterations: int = 0
    usage: dict = field(default_factory=dict)
    error: str | None = None
    fallback: bool = False  # respuesta armada con los datos si el modelo no cerró


@dataclass(frozen=True)
class TenantContext:
    """Chat de clientes: empresa(s) del usuario y su prompt ya armado
    (prompts.build_prompt_cliente). Con tenant, el agente consulta como
    ia_reader filtrado por esas empresas y sin herramientas de PDF."""
    user_id: int
    enterprise_ids: tuple[int, ...]
    system_prompt: str


class EnergyAgent:
    """Agente de consulta sobre UNA base de datos ('energia' | 'ambiental')."""

    def __init__(self, model: str | None = None, verbose: bool = False,
                 base: str | None = None, persona: str | None = None,
                 tenant: TenantContext | None = None,
                 max_iterations: int | None = None,
                 max_tool_rounds: int | None = None,
                 max_charts: int | None = None,
                 force_final_after_chart: bool | None = None):
        self.tenant = tenant
        self.base = config.IA_DB.name if tenant else (base or config.DEFAULT_BASE)
        self.persona = persona or DEFAULT_PERSONA
        self.model = model or config.DEFAULT_MODEL
        self.verbose = verbose
        # El chat de clientes usa un guardián anti-bucle; el chat interno
        # conserva el comportamiento histórico (15 iteraciones, sin forzar).
        self.loop_guard = tenant is not None
        self.max_iterations = max_iterations or MAX_ITERATIONS
        self.max_tool_rounds = max_tool_rounds
        self.max_charts = max_charts or 6
        self.force_final_after_chart = (
            self.loop_guard if force_final_after_chart is None
            else force_final_after_chart
        )
        self.tools = TOOL_SPECS_CLIENTE if tenant else TOOL_SPECS
        self.client = OpenAI(
            base_url=config.OPENROUTER_BASE_URL,
            api_key=config.OPENROUTER_API_KEY,
        )
        try:
            system_prompt = self._system_prompt()
        except KeyError:
            raise ValueError(
                f"Base desconocida: {self.base!r}. Usa una de {list(BASE_PROMPTS)}."
            )
        self.messages: list[dict] = [
            {"role": "system", "content": system_prompt}
        ]
        self.queries: list[str] = []
        self.charts: list[dict] = []
        tunnel.ensure_tunnel(self.base)

    def _system_prompt(self) -> str:
        if self.tenant:
            return _with_today(self.tenant.system_prompt)
        return _with_today(_build_system_prompt(self.base, self.persona))

    def set_persona(self, persona: str) -> None:
        """Cambia el perfil sin perder el historial de la conversación."""
        if persona == self.persona or self.tenant:
            return
        self.persona = persona or DEFAULT_PERSONA
        self.messages[0] = {"role": "system", "content": self._system_prompt()}

    def reset(self) -> None:
        self.messages = [{"role": "system", "content": self._system_prompt()}]
        self.queries = []
        self.charts = []

    def _log(self, msg: str) -> None:
        if self.verbose:
            print(msg, flush=True)

    def ask(self, question: str) -> AgentResult:
        self.messages.append({"role": "user", "content": question})
        queries_before = len(self.queries)
        charts_before = len(self.charts)
        result = AgentResult(answer="")
        total_usage = {"prompt_tokens": 0, "completion_tokens": 0}
        last_query: dict | None = None
        seen_tools: dict[str, str] = {}
        force_final = False
        tool_rounds = 0

        for i in range(1, self.max_iterations + 1):
            result.iterations = i
            try:
                kwargs = {
                    "model": self.model,
                    "messages": self.messages,
                    "temperature": 0.1,
                }
                # En la llamada final se ofrecen las herramientas pero con
                # tool_choice="none": así no las invoca ni las escribe como
                # texto (sin tools, el modelo puede "alucinar" <tool_call>).
                kwargs["tools"] = self.tools
                kwargs["tool_choice"] = "none" if force_final else "auto"
                resp = self.client.chat.completions.create(**kwargs)
            except Exception as e:
                if force_final and last_query:
                    fallback = self._fallback_answer(last_query)
                    if fallback:
                        result.answer = fallback
                        result.fallback = True
                        self._log(f"  → fallback tras error final: {fallback}")
                        break
                result.error = f"Error llamando al modelo: {e}"
                return result

            if resp.usage:
                total_usage["prompt_tokens"] += resp.usage.prompt_tokens or 0
                total_usage["completion_tokens"] += resp.usage.completion_tokens or 0

            msg = resp.choices[0].message
            tool_calls = msg.tool_calls or []

            if force_final and tool_calls:
                # Con tool_choice="none" no debería devolver tool_calls. Si
                # pasa, usamos el texto y evitamos dejar tool_calls huérfanos.
                self.messages.append({"role": "assistant", "content": msg.content or ""})
                result.answer = self._clean_answer(msg.content)
                break

            self.messages.append(msg.model_dump(exclude_none=True))
            if not tool_calls:
                result.answer = self._clean_answer(msg.content)
                break

            tool_rounds += 1
            duplicate = False
            for tc in tool_calls:
                self._log(f"  → herramienta: {tc.function.name}({tc.function.arguments[:200]})")
                signature = self._tool_signature(tc.function.name, tc.function.arguments)

                if self.loop_guard and signature in seen_tools:
                    # El modelo está repitiendo la misma consulta/gráfico.
                    # No se vuelve a ejecutar: se le devuelve el aviso y se
                    # fuerza la respuesta final en la siguiente llamada.
                    duplicate = True
                    self.messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": json.dumps({
                            "error": (
                                "Ya ejecutaste esta misma herramienta con los mismos "
                                "argumentos. Usa el resultado anterior y responde ahora; "
                                "no la repitas."
                            )
                        }, ensure_ascii=False),
                    })
                    continue

                if tc.function.name == "run_query":
                    try:
                        self.queries.append(json.loads(tc.function.arguments)["sql"])
                    except Exception:
                        pass
                elif tc.function.name == "render_chart":
                    try:
                        chart = json.loads(tc.function.arguments)
                        # Tope por respuesta, no por sesión: una conversación
                        # puede tener varios turnos con un gráfico cada uno.
                        if len(self.charts) - charts_before < self.max_charts:
                            self.charts.append(chart)
                    except (json.JSONDecodeError, TypeError):
                        pass

                output = dispatch(
                    tc.function.name, tc.function.arguments, base=self.base,
                    enterprise_ids=self.tenant.enterprise_ids if self.tenant else None,
                )
                seen_tools[signature] = output
                if tc.function.name == "run_query":
                    parsed = self._parse_query_output(output)
                    if parsed is not None and self._tiene_metrica(parsed):
                        last_query = parsed
                self.messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": output,
                    }
                )

            if not self.loop_guard:
                continue
            if duplicate:
                force_final = True
            if self.force_final_after_chart and len(self.charts) > charts_before:
                force_final = True
            if self.max_tool_rounds and tool_rounds >= self.max_tool_rounds:
                force_final = True
            if len(self.charts) - charts_before >= self.max_charts:
                force_final = True
        else:
            result.answer = (
                "No pude completar el análisis dentro del límite de pasos. "
                "Intenta reformular la pregunta o dividirla en partes."
            )
            result.error = "max_iterations"

        result.queries = self.queries[queries_before:]
        result.usage = total_usage

        # Red de seguridad: si el modelo no cerró pero ya tenemos datos,
        # devolvemos un resumen mínimo en vez del mensaje genérico.
        if self.loop_guard and (result.error == "max_iterations" or not result.answer.strip()):
            fallback = self._fallback_answer(last_query)
            if fallback:
                result.answer = fallback
                result.error = None
                result.fallback = True
                self._log(f"  → fallback: {fallback}")

        # Algunas veces el modelo escribe render_chart(...) como texto en vez
        # de llamar la herramienta. Se extrae para no mostrar código y, si no
        # hubo gráfico por tool, se agrega al resultado.
        result.answer, charts_texto = self._extraer_graficos_texto(result.answer)
        if charts_texto and not self.charts[charts_before:]:
            for chart in charts_texto:
                if len(self.charts) - charts_before < self.max_charts:
                    self.charts.append(chart)
        result.charts = self.charts[charts_before:]
        return result

    @staticmethod
    def _clean_answer(text: str | None) -> str:
        """Quita restos de tool calls que el modelo escriba como texto."""
        value = text or ""
        value = re.sub(r"<tool_call>.*?(?:</tool_call>|$)", "", value,
                       flags=re.DOTALL | re.IGNORECASE)
        value = re.sub(r"<function=.*?(?:</function>|$)", "", value,
                       flags=re.DOTALL | re.IGNORECASE)
        value = re.sub(r"</?tool_call>", "", value, flags=re.IGNORECASE)
        return value.strip()

    @staticmethod
    def _tool_signature(name: str, arguments_json: str) -> str:
        """Firma estable para detectar tool calls repetidas."""
        try:
            args = json.loads(arguments_json or "{}")
        except (TypeError, json.JSONDecodeError):
            return f"{name}:{arguments_json}"
        if not isinstance(args, dict):
            return f"{name}:{arguments_json}"
        if name == "run_query":
            # Normalizamos espacios, pero no el caso: los literales de SQL
            # pueden ser sensibles a mayúsculas/minúsculas.
            sql = " ".join(str(args.get("sql", "")).split())
            return f"run_query:{sql}"
        if name == "render_chart":
            # El título/unidad no importan: si los datos son los mismos,
            # es el mismo gráfico y no vale la pena volver a generarlo.
            payload = {
                "chart_type": args.get("chart_type"),
                "x": args.get("x"),
                "series": args.get("series"),
            }
            return "render_chart:" + json.dumps(
                payload, sort_keys=True, ensure_ascii=False, default=str)
        return f"{name}:" + json.dumps(
            args, sort_keys=True, ensure_ascii=False, default=str)

    @staticmethod
    def _parse_query_output(output: str) -> dict | None:
        """Devuelve el resultado de run_query si es JSON válido y tiene filas."""
        try:
            data = json.loads(output)
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict) or data.get("error"):
            return None
        if not isinstance(data.get("rows"), list) or not isinstance(data.get("columns"), list):
            return None
        return data

    @staticmethod
    def _tiene_metrica(data: dict) -> bool:
        """True si el resultado trae al menos un valor numérico no-ID."""
        columns = data.get("columns") or []
        rows = data.get("rows") or []
        for idx, column in enumerate(columns):
            nombre = str(column).lower()
            if nombre == "id" or nombre.endswith("_id"):
                continue
            for row in rows:
                if idx >= len(row):
                    continue
                value = row[idx]
                if isinstance(value, bool) or value is None:
                    continue
                try:
                    float(str(value).replace(",", "").strip())
                    return True
                except (TypeError, ValueError):
                    continue
        return False

    @staticmethod
    def _chart_desde_llamada(call: str) -> dict | None:
        """Convierte un render_chart(...) escrito como texto en un spec."""
        try:
            node = ast.parse(call.strip().rstrip(";"), mode="eval").body
        except SyntaxError:
            return None
        if not isinstance(node, ast.Call):
            return None
        if not isinstance(node.func, ast.Name) or node.func.id != "render_chart":
            return None
        datos = {}
        if len(node.args) == 1 and isinstance(node.args[0], ast.Dict):
            try:
                datos = ast.literal_eval(node.args[0])
            except (TypeError, ValueError, SyntaxError):
                return None
        for kw in node.keywords:
            if kw.arg is None:
                return None
            try:
                datos[kw.arg] = ast.literal_eval(kw.value)
            except (TypeError, ValueError, SyntaxError):
                return None
        if not isinstance(datos, dict) or not datos.get("chart_type") or not datos.get("series"):
            return None
        return datos

    @staticmethod
    def _extraer_graficos_texto(text: str) -> tuple[str, list[dict]]:
        """Quita render_chart(...) del texto y devuelve los specs encontrados."""
        if not text or "render_chart(" not in text:
            return text or "", []
        limpio = text
        charts = []
        while True:
            idx = limpio.find("render_chart(")
            if idx == -1:
                break
            i = idx + len("render_chart(")
            depth = 1
            quote = None
            escape = False
            while i < len(limpio) and depth:
                ch = limpio[i]
                if quote:
                    if escape:
                        escape = False
                    elif ch == "\\":
                        escape = True
                    elif ch == quote:
                        quote = None
                else:
                    if ch in ("'", '"'):
                        quote = ch
                    elif ch == "(":
                        depth += 1
                    elif ch == ")":
                        depth -= 1
                i += 1
            if depth:
                break
            chart = EnergyAgent._chart_desde_llamada(limpio[idx:i])
            if chart:
                charts.append(chart)
            limpio = (limpio[:idx] + limpio[i:]).strip()
        limpio = re.sub(r"```[a-zA-Z]*\s*```", "", limpio)
        limpio = re.sub(r"\n{3,}", "\n\n", limpio).strip()
        return limpio, charts

    @staticmethod
    def _fallback_answer(data: dict | None) -> str:
        """Resumen mínimo con los datos ya consultados (sin otra llamada al modelo)."""
        if not isinstance(data, dict):
            return ""
        columns = data.get("columns") or []
        rows = data.get("rows") or []
        if not columns or not rows:
            return ""

        def as_number(value):
            if isinstance(value, bool) or value is None:
                return None
            try:
                return float(str(value).replace(",", "").strip())
            except (TypeError, ValueError):
                return None

        numeric = []
        for idx, column in enumerate(columns):
            values = []
            for row_idx, row in enumerate(rows):
                if idx >= len(row):
                    continue
                number = as_number(row[idx])
                if number is not None:
                    values.append((row_idx, number))
            if values:
                numeric.append((idx, str(column), values))
        if not numeric:
            return f"La consulta devolvió {len(rows)} filas."

        # Los ids no son una métrica útil para el resumen.
        metricas = [
            item for item in numeric
            if not (item[1].lower() == "id" or item[1].lower().endswith("_id"))
        ]
        value_idx, column, values = (metricas or numeric)[0]

        preferidas = [
            idx for idx in range(len(columns))
            if idx != value_idx and any(
                clave in str(columns[idx]).lower()
                for clave in ("hour", "hora", "date", "fecha", "name", "nombre",
                              "sede", "punto")
            )
        ]
        x_idx = preferidas[0] if preferidas else next(
            (idx for idx in range(len(columns)) if idx != value_idx), None)

        def where(row_idx: int) -> str:
            if x_idx is None or x_idx >= len(rows[row_idx]):
                return f"en la fila {row_idx + 1}"
            value = rows[row_idx][x_idx]
            if value is None:
                return f"en la fila {row_idx + 1}"
            x_name = str(columns[x_idx]).lower()
            if "hour" in x_name or "hora" in x_name:
                return f"a las {value} h"
            return f"en {value}"

        max_row, max_value = max(values, key=lambda item: item[1])
        min_row, min_value = min(values, key=lambda item: item[1])
        if len(rows) == 1:
            return f"El resultado de la consulta fue {column} = {max_value:.2f}."
        return (
            f"La consulta devolvió {len(rows)} puntos. El máximo de {column} fue "
            f"{max_value:.2f} {where(max_row)} y el mínimo {min_value:.2f} "
            f"{where(min_row)}."
        )
