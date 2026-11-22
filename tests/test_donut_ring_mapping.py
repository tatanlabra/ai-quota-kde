"""Ejecuta las funciones JS reales de main.qml contra el esquema del proveedor.

No reimplementa la lógica en Python: extrae del propio main.qml el texto de las funciones
que deciden qué anillo pinta qué ventana y las corre en Node. Una reimplementación probaría
la copia, no el QML que se instala; y el mapeo anillo→ventana es justo lo que se puede
invertir sin que ningún test de Python se entere.

Se omite (skip) si no hay `node` en el sistema.
"""
from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from ai_quota_monitor.providers import gemini
from ai_quota_monitor.schema import StatusReport
from test_antigravity_quota import USAGE_MEDIDO

ROOT = Path(__file__).resolve().parents[1]
MAIN_QML = ROOT / "plasmoid/org.tatan.aiquota/contents/ui/main.qml"

# Funciones puras de main.qml que deciden el mapeo anillo -> ventana y días de reinicio.
FUNCIONES = (
    "getProviderByKey",
    "getWindowByKey",
    "windowOf",
    "metricKind",
    "renewalKind",
    "windowUsable",
    "hasUsableDetailData",
    "remainingFraction",
    "quotaWindows",
    "minQuotaFraction",
    "gaugeWindows",
    "detailWindows",
    "tooltipWindows",
    "gaugeOuterFraction",
    "gaugeInnerFraction",
    "gaugeSingleRing",
    "isMultiDayQuota",
    "_earliestResetWindow",
    "nextQuotaReset",
    "resetDaysRemaining",
    "providerDisplayName",
    "providerPlanLabel",
    "providerHeaderTitle",
    "_isUnlimitedWindow",
    "donutCenterText",
    "_fmtCount",
)


def _extraer_funcion(texto: str, nombre: str) -> str:
    """Recorta `function nombre(...) { ... }` balanceando llaves."""
    inicio = texto.index(f"function {nombre}(")
    i = texto.index("{", inicio)
    profundidad = 0
    for j in range(i, len(texto)):
        if texto[j] == "{":
            profundidad += 1
        elif texto[j] == "}":
            profundidad -= 1
            if profundidad == 0:
                return texto[inicio : j + 1]
    raise AssertionError(f"llaves sin balancear en {nombre}")


def _extraer_lista(texto: str, propiedad: str) -> list[str]:
    inicio = texto.index(f"readonly property var {propiedad}")
    cuerpo = texto[inicio : texto.index("]", inicio)]
    return re.findall(r'"([^"]+)"', cuerpo)


def _shim_js(texto: str) -> str:
    cuerpos = "\n".join(
        _extraer_funcion(texto, nombre)
        for nombre in FUNCIONES
        if f"function {nombre}(" in texto
    )
    gauge_order = json.dumps(_extraer_lista(texto, "gaugeOrder"))
    detail_order = json.dumps(_extraer_lista(texto, "detailOrder"))
    # `root`, `gaugeOrder` y `detailOrder` son las únicas referencias al contexto QML
    # que usan estas funciones; todo lo demás es JS puro tomado literal del archivo.
    return (
        "import {readFileSync} from 'node:fs';\n"
        "const report = JSON.parse(readFileSync(process.argv[2],'utf8'));\n"
        "const provider = process.argv[3] || 'gemini';\n"
        "if (process.argv[4]) { const fixed = Date.parse(process.argv[4]); Date.now = () => fixed; }\n"
        "const root = { report: report };\n"
        f"const gaugeOrder = {gauge_order};\n"
        f"const detailOrder = {detail_order};\n"
        f"{cuerpos}\n"
        "const nextWin = nextQuotaReset(provider);\n"
        "const out = {\n"
        "  ids: gaugeWindows(provider),\n"
        "  detail_ids: typeof detailWindows === 'function' ? detailWindows(provider) : [],\n"
        "  tooltip_ids: typeof tooltipWindows === 'function' ? tooltipWindows(provider) : [],\n"
        "  min_frac: typeof minQuotaFraction === 'function' ? minQuotaFraction(provider) : -1,\n"
        "  center_text: typeof donutCenterText === 'function' ? donutCenterText(provider, gaugeWindows(provider)) : '',\n"
        "  plan_label: typeof providerPlanLabel === 'function' ? providerPlanLabel(provider) : '',\n"
        "  header_title: typeof providerHeaderTitle === 'function' ? providerHeaderTitle(provider) : '',\n"
        "  outer: gaugeOuterFraction(provider),\n"
        "  inner: gaugeInnerFraction(provider),\n"
        "  single: gaugeSingleRing(provider),\n"
        "  reset_id: nextWin ? nextWin.id : null,\n"
        "  reset_days: resetDaysRemaining(provider),\n"
        "};\n"
        "console.log(JSON.stringify(out));\n"
    )


@pytest.fixture()
def reporte_gemini(monkeypatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(gemini, "_run_agy_usage", lambda: USAGE_MEDIDO)
    monkeypatch.setattr(
        gemini,
        "_run_helper",
        lambda: {
            "agy_requests": 4,
            "cli_requests": 0,
            "agy_observed": True,
            "cli_observed": False,
            "agy_sources": 1,
            "cli_sources": 0,
        },
    )
    provider = gemini.collect({}, allow_network=True)
    destino = tmp_path / "status.json"
    destino.write_text(StatusReport(providers=[provider]).model_dump_json(), encoding="utf-8")
    return destino


@pytest.mark.skipif(shutil.which("node") is None, reason="node no disponible")
def test_el_qml_real_mapea_gemini_afuera_y_los_terceros_adentro(reporte_gemini, tmp_path):
    script = tmp_path / "gauge.mjs"
    script.write_text(_shim_js(MAIN_QML.read_text(encoding="utf-8")), encoding="utf-8")

    proc = subprocess.run(
        ["node", str(script), str(reporte_gemini)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    resultado = json.loads(proc.stdout)

    # Dos anillos, no uno: es la condición que hacía imposible la dona doble antes.
    assert resultado["single"] is False
    assert resultado["ids"] == [
        "antigravity_gemini_weekly",
        "antigravity_claude_gpt_weekly",
    ]

    # Anillo EXTERNO = modelos propios de Google (gemini-weekly), 0.0 libre = agotado.
    assert resultado["outer"] == 0.0
    # Anillo INTERNO = modelos de terceros (3p-weekly), 0.9067 libre.
    assert round(resultado["inner"], 4) == 0.9067

    # Y no al revés: invertir el orden en gaugeOrder tiene que romper este test.
    assert resultado["outer"] != resultado["inner"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node no disponible")
def test_con_ventana_5h_antigravity_lee_como_claude(monkeypatch, tmp_path):
    """Con la ventana de 5 h, fuera va 5h y dentro 7d de Gemini, como en la dona de Claude."""
    usage = copy.deepcopy(USAGE_MEDIDO)
    grupos = usage["command"]["data"]["groups"]
    grupos[0]["buckets"].append({
        "id": "gemini-5h",
        "remaining_fraction": 0.6911,
        "reset_time": "2026-10-30T01:25:26Z",
        "description": "You have used some of your 5-hour limit.",
    })
    grupos[1]["buckets"].append({
        "id": "3p-5h",
        "remaining_fraction": 1,
        "reset_time": "2026-10-30T06:19:10Z",
    })
    monkeypatch.setattr(gemini, "_run_agy_usage", lambda: usage)
    monkeypatch.setattr(gemini, "_run_helper", lambda: {"error": "jq_not_found"})
    provider = gemini.collect({}, allow_network=True)
    reporte = tmp_path / "status.json"
    reporte.write_text(StatusReport(providers=[provider]).model_dump_json(), encoding="utf-8")

    script = tmp_path / "gauge.mjs"
    script.write_text(_shim_js(MAIN_QML.read_text(encoding="utf-8")), encoding="utf-8")
    proc = subprocess.run(
        ["node", str(script), str(reporte)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    resultado = json.loads(proc.stdout)

    assert resultado["ids"] == ["antigravity_gemini_5h", "antigravity_gemini_weekly"]
    # Anillo EXTERNO = ventana de horas; INTERNO = ventana de días agotada.
    assert round(resultado["outer"], 4) == 0.6911
    assert resultado["inner"] == 0.0
    # El grupo de terceros sale de la dona pero conserva su 5h como nota en el popup.
    terceros = next(w for w in provider.windows if w.id == "antigravity_claude_gpt_weekly")
    assert "ventana 5h: 100% libre" in terceros.note


@pytest.mark.skipif(shutil.which("node") is None, reason="node no disponible")
def test_anillo_externo_de_reinicio_ignora_ventana_5h_y_cuenta_dias_semanales(
    monkeypatch, tmp_path
):
    """El aro blanco de 7 segmentos cuenta días hasta el reinicio semanal, no la ventana de 5 h.

    falsified_by: 2026-11-01. Con `nextQuotaReset` eligiendo el `reset_at` más próximo
    entre todas las ventanas `quota`, la ventana de 5 h (`antigravity_gemini_5h` o
    `session` en Claude) gana siempre porque vence en <=5 h, y `Math.ceil(delta / 1d)`
    colapsa el anillo de 7 días a 1 solo segmento blanco aunque la cuota semanal acabe de
    renovar sus 7 días.
    """
    from ai_quota_monitor.providers import claude

    now_iso = "2026-11-01T11:53:32Z"
    usage = {
        "status": "SUCCESS",
        "command": {
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-5h",
                                "remaining_fraction": 1.0,
                                "reset_time": "2026-11-01T16:53:29Z",
                            },
                            {
                                "id": "gemini-weekly",
                                "remaining_fraction": 1.0,
                                "reset_time": "2026-11-08T02:08:38Z",
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "remaining_fraction": 0.5,
                                "reset_time": "2026-11-03T11:53:29Z",
                            },
                        ],
                    },
                ]
            }
        },
    }
    monkeypatch.setattr(gemini, "_run_agy_usage", lambda: usage)
    monkeypatch.setattr(gemini, "_run_helper", lambda: {"error": "jq_not_found"})
    gem_prov = gemini.collect({}, allow_network=True)

    monkeypatch.setattr(claude, "_statusline_snapshot", lambda _now: None)
    monkeypatch.setattr(
        claude,
        "_run_helper",
        lambda skip_oauth=False: {
            "five_hour": {"utilization": 1.0, "resets_at": "2026-11-01T16:40:00+00:00"},
            "seven_day": {"utilization": 12.0, "resets_at": "2026-11-06T22:00:00+00:00"},
        },
    )
    claude_prov = claude.collect({})

    reporte = tmp_path / "status.json"
    reporte.write_text(
        StatusReport(providers=[claude_prov, gem_prov]).model_dump_json(),
        encoding="utf-8",
    )

    script = tmp_path / "gauge.mjs"
    script.write_text(_shim_js(MAIN_QML.read_text(encoding="utf-8")), encoding="utf-8")

    proc_gem = subprocess.run(
        ["node", str(script), str(reporte), "gemini", now_iso],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert proc_gem.returncode == 0, proc_gem.stderr
    res_gem = json.loads(proc_gem.stdout)
    assert res_gem["reset_id"] == "antigravity_gemini_weekly"
    assert res_gem["reset_days"] == 7

    proc_claude = subprocess.run(
        ["node", str(script), str(reporte), "claude", now_iso],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert proc_claude.returncode == 0, proc_claude.stderr
    res_claude = json.loads(proc_claude.stdout)
    assert res_claude["reset_id"] == "weekly"
    assert res_claude["reset_days"] == 6


@pytest.mark.skipif(shutil.which("node") is None, reason="node no disponible")
def test_salud_terceros_escala_mensual_y_tooltip_sin_actividad_vacia(
    monkeypatch, tmp_path
):
    """Verifica:
    1) `tooltipWindows` omite actividad `unknown` en el tooltip pero `detailWindows` la conserva en el popup.
    2) `minQuotaFraction` y `donutCenterText` incluyen `antigravity_claude_gpt_weekly` aunque los 2 anillos pinten Gemini 5h + 7d.
    3) `resetDaysRemaining` escala ciclos mensuales (`copilot_chat`, 30 días) sobre los 7 segmentos en lugar de clavarse en 7 todo el mes.
    """
    from ai_quota_monitor.providers import copilot

    now_iso = "2026-11-16T00:00:00Z"  # mitad de noviembre: quedan 15 de 30 días
    usage = {
        "status": "SUCCESS",
        "command": {
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-5h",
                                "remaining_fraction": 0.90,
                                "reset_time": "2026-11-16T04:00:00Z",
                            },
                            {
                                "id": "gemini-weekly",
                                "remaining_fraction": 0.85,
                                "reset_time": "2026-11-22T00:00:00Z",
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "remaining_fraction": 0.08,
                                "reset_time": "2026-11-18T00:00:00Z",
                            },
                        ],
                    },
                ]
            }
        },
    }
    monkeypatch.setattr(gemini, "_run_agy_usage", lambda: usage)
    monkeypatch.setattr(gemini, "_run_helper", lambda: {"error": "jq_not_found"})
    gem_prov = gemini.collect({}, allow_network=True)

    monkeypatch.setattr(copilot, "COPILOT_SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(
        copilot,
        "_run_helper",
        lambda: {
            "source": "github copilot_internal/user",
            "plan": "individual",
            "reset_at": "2026-12-01T00:00:00Z",
            "chat": {
                "entitlement": 200,
                "remaining": 150,
                "percent_remaining": 75.0,
                "unlimited": False,
            },
        },
    )
    cop_prov = copilot.collect({}, allow_network=True)

    reporte = tmp_path / "status.json"
    reporte.write_text(
        StatusReport(providers=[gem_prov, cop_prov]).model_dump_json(),
        encoding="utf-8",
    )

    script = tmp_path / "gauge.mjs"
    script.write_text(_shim_js(MAIN_QML.read_text(encoding="utf-8")), encoding="utf-8")

    proc_gem = subprocess.run(
        ["node", str(script), str(reporte), "gemini", now_iso],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert proc_gem.returncode == 0, proc_gem.stderr
    res_gem = json.loads(proc_gem.stdout)
    # Los dos anillos siguen siendo 5h y 7d de Gemini, pero la salud y el centro ven el 8 % de 3p-weekly.
    assert res_gem["ids"] == ["antigravity_gemini_5h", "antigravity_gemini_weekly"]
    assert round(res_gem["min_frac"], 2) == 0.08
    assert res_gem["center_text"] == "8%"
    # El popup conserva las 5 ventanas; el tooltip oculta las 2 de actividad sin datos.
    assert len(res_gem["detail_ids"]) == 5
    assert res_gem["tooltip_ids"] == [
        "antigravity_gemini_5h",
        "antigravity_gemini_weekly",
        "antigravity_claude_gpt_weekly",
    ]

    proc_cop = subprocess.run(
        ["node", str(script), str(reporte), "copilot", now_iso],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert proc_cop.returncode == 0, proc_cop.stderr
    res_cop = json.loads(proc_cop.stdout)
    # A mitad de mes (15/30 días), ceil(7 * 15 / 30) = 4 segmentos (no 7 fijos).
    assert res_cop["reset_days"] == 4
    assert res_cop["tooltip_ids"] == ["copilot_chat"]
    assert res_cop["detail_ids"] == ["copilot_chat", "copilot_activity"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node no disponible")
def test_sin_cuota_el_qml_no_dibuja_anillos_falsos(monkeypatch, tmp_path):
    monkeypatch.setattr(gemini, "_run_agy_usage", lambda: None)
    monkeypatch.setattr(gemini, "_run_helper", lambda: {"error": "jq_not_found"})
    provider = gemini.collect({}, allow_network=True)
    reporte = tmp_path / "status.json"
    reporte.write_text(StatusReport(providers=[provider]).model_dump_json(), encoding="utf-8")

    script = tmp_path / "gauge.mjs"
    script.write_text(_shim_js(MAIN_QML.read_text(encoding="utf-8")), encoding="utf-8")
    proc = subprocess.run(
        ["node", str(script), str(reporte)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    resultado = json.loads(proc.stdout)

    # -1 es el contrato de DonutGauge para "sin datos": pista gris, ningún arco.
    assert resultado["ids"] == []
    assert resultado["outer"] == -1
    assert resultado["inner"] == -1
    assert resultado["single"] is True


@pytest.mark.skipif(shutil.which("node") is None, reason="node no disponible")
def test_qml_header_plan_dynamic_quota_window_and_unlimited_center(tmp_path):
    """falsified_by: 2026-11-22, antes main.qml no tenía providerHeaderTitle/providerPlanLabel,
    ignoraba ventanas de cuota fuera de gaugeOrder y devolvía '' en vez de '∞' para unlimited."""
    from ai_quota_monitor.schema import Provider, ProviderWindow

    codex_p = Provider(
        id="codex",
        label="CODEX",
        status="ok",
        plan="plus",
        windows=[
            ProviderWindow(
                id="session", label="Session (5h)", used=10.0, limit=100.0,
                unit="percent", percent=0.10, metric_kind="quota", confidence="official",
            ),
            ProviderWindow(
                id="codex_extra_bucket", label="Extra", used=40.0, limit=100.0,
                unit="percent", percent=0.40, metric_kind="quota", confidence="official",
            ),
        ],
    )
    copilot_inf = Provider(
        id="copilot",
        label="COPILOT",
        status="ok",
        plan="enterprise",
        windows=[
            ProviderWindow(
                id="copilot_chat", label="AI Credits / Premium requests", used=0.0,
                limit=None, unit="requests", percent=None, metric_kind="quota",
                confidence="official", note="plan enterprise · ilimitado",
            )
        ],
    )
    reporte = tmp_path / "status.json"
    reporte.write_text(
        StatusReport(providers=[codex_p, copilot_inf]).model_dump_json(),
        encoding="utf-8",
    )
    script = tmp_path / "gauge.mjs"
    script.write_text(_shim_js(MAIN_QML.read_text(encoding="utf-8")), encoding="utf-8")

    proc_codex = subprocess.run(
        ["node", str(script), str(reporte), "codex"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert proc_codex.returncode == 0, proc_codex.stderr
    res_codex = json.loads(proc_codex.stdout)
    assert res_codex["plan_label"] == "PLUS"
    assert res_codex["header_title"] == "CODEX · PLUS"
    assert res_codex["ids"] == ["session", "codex_extra_bucket"]

    proc_cop = subprocess.run(
        ["node", str(script), str(reporte), "copilot"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert proc_cop.returncode == 0, proc_cop.stderr
    res_cop = json.loads(proc_cop.stdout)
    assert res_cop["header_title"] == "COPILOT · ENTERPRISE"
    assert res_cop["center_text"] == "∞"
