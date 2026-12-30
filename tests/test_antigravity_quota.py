from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ai_quota_monitor import cli, collector
from ai_quota_monitor.collector import merge_preserving, persistently_stale
from ai_quota_monitor.providers import gemini
from ai_quota_monitor.schema import Provider, ProviderWindow, StatusReport


# Payload real de `agy -p "/usage" --output-format json`, medido el 2026-08-17.
# remaining_fraction es la fracción RESTANTE (no la usada) y reset_time es RFC3339
# absoluto en UTC. Los dos grupos renuevan en fechas distintas: eso es justamente
# lo que hace que un solo número por proveedor sea inservible.
USAGE_MEDIDO = {
    "status": "SUCCESS",
    "usage": {"total_tokens": 0},
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "id": "gemini-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 0.0,
                            "reset_time": "2026-08-23T13:56:21Z",
                            "description": "You have hit your weekly limit.",
                        }
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {
                            "id": "3p-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 0.9067,
                            "reset_time": "2026-08-21T01:08:08Z",
                            "description": "You have used some of your weekly limit.",
                        }
                    ],
                },
            ]
        },
    },
}


def _win(provider: Provider, window_id: str) -> ProviderWindow | None:
    return next((w for w in provider.windows if w.id == window_id), None)


def _collect_online(monkeypatch, usage: dict | None) -> Provider:
    """Recolecta con la red permitida, sin helper local ni subprocess real."""
    monkeypatch.setattr(gemini, "_run_agy_usage", lambda: usage)
    monkeypatch.setattr(
        gemini,
        "_run_helper",
        lambda: {
            "agy_requests": 0,
            "cli_requests": 0,
            "agy_observed": True,
            "cli_observed": True,
            "agy_sources": 1,
            "cli_sources": 1,
        },
    )
    return gemini.collect({}, allow_network=True)


# ── 1. La inversión, con los dos valores reales medidos ───────────────────────

def test_remaining_fraction_se_invierte_a_usado(monkeypatch):
    """agy da lo RESTANTE; `percent` del esquema es lo USADO.

    Sin invertir, el grupo agotado (0.0 restante) se pintaría como intacto: es el modo
    de fallo más caro posible, porque el widget diría "hay cuota" justo cuando no hay.
    """
    provider = _collect_online(monkeypatch, USAGE_MEDIDO)

    agotada = _win(provider, "antigravity_gemini_weekly")
    holgada = _win(provider, "antigravity_claude_gpt_weekly")

    # gemini-weekly: 0.0 restante -> 100% usado
    assert agotada.percent == 1.0
    assert agotada.used == 100.0
    # 3p-weekly: 0.9067 restante -> 9.33% usado
    assert holgada.percent == 1.0 - 0.9067
    assert holgada.used == 9.33
    assert holgada.limit == 100.0

    # Y el consumidor que reconstruye "libre" recupera el valor original de agy.
    assert round(1.0 - agotada.percent, 4) == 0.0
    assert round(1.0 - holgada.percent, 4) == 0.9067


def test_fraccion_fuera_de_rango_se_recorta_sin_reventar(monkeypatch):
    payload = json.loads(json.dumps(USAGE_MEDIDO))
    payload["command"]["data"]["groups"][0]["buckets"][0]["remaining_fraction"] = 1.0000001
    payload["command"]["data"]["groups"][1]["buckets"][0]["remaining_fraction"] = -0.2

    provider = _collect_online(monkeypatch, payload)
    assert _win(provider, "antigravity_gemini_weekly").percent == 0.0
    assert _win(provider, "antigravity_claude_gpt_weekly").percent == 1.0


# ── 2. metric_kind debe ser cuota, nunca actividad ───────────────────────────

def test_ventanas_nuevas_son_quota_y_no_actividad(monkeypatch):
    """metric_kind="activity" haría que collector no preserve el valor tras un fallo."""
    provider = _collect_online(monkeypatch, USAGE_MEDIDO)

    for window_id in ("antigravity_gemini_weekly", "antigravity_claude_gpt_weekly"):
        win = _win(provider, window_id)
        assert win is not None, window_id
        assert win.metric_kind == "quota"
        assert win.renewal_kind == "rolling"
        assert win.cycle_days == 7
        assert win.confidence == "official"
        assert win.source == "agy /usage"

    # Incluso el placeholder de fallo tiene que declararse como cuota, o el merge
    # lo dejaría pasar sin preservar el valor previo.
    degradado = gemini.collect({}, allow_network=False)
    for window_id in ("antigravity_gemini_weekly", "antigravity_claude_gpt_weekly"):
        win = _win(degradado, window_id)
        assert win.metric_kind == "quota"
        assert win.confidence == "unknown"
        assert win.source == "unavailable"
        assert win.percent is None


def test_las_etiquetas_distinguen_el_claude_de_antigravity(monkeypatch):
    """3p-weekly ES Claude, pero facturado por Google: otra ventana que la de Claude.

    Si ambas se llamaran igual, el tablero mostraría dos "Claude semanal" con números
    y relojes distintos y nadie sabría cuál mira.
    """
    provider = _collect_online(monkeypatch, USAGE_MEDIDO)
    tercero = _win(provider, "antigravity_claude_gpt_weekly")

    assert "Antigravity" in tercero.label
    assert "Claude" in tercero.label
    assert tercero.label != "Weekly (7d)"          # la etiqueta de la cuota directa
    assert tercero.id != "weekly"


# ── 3. Un fetch fallido preserva el valor anterior ───────────────────────────

def test_fetch_fallido_preserva_la_cuota_en_vez_de_ponerla_en_cero(monkeypatch):
    t0 = 1_800_000_000.0
    monkeypatch.setattr(gemini, "_now", lambda: t0)
    bueno = _collect_online(monkeypatch, USAGE_MEDIDO)
    # Tras expirar el TTL adaptativo, la red falla y `agy /usage` no devuelve nada.
    monkeypatch.setattr(gemini, "_now", lambda: t0 + gemini.AGY_IDLE_TTL_S + 1.0)
    caido = _collect_online(monkeypatch, None)

    prev = StatusReport(generated_at="2026-08-17T21:00:00-04:00", providers=[bueno])
    fresh = StatusReport(generated_at="2026-08-17T21:05:00-04:00", providers=[caido])

    merged = merge_preserving(prev, fresh)
    preservada = _win(merged.providers[0], "antigravity_claude_gpt_weekly")

    assert preservada.percent == 1.0 - 0.9067        # NO 0.0 ni None
    assert preservada.confidence == "official"
    assert preservada.stale_since == "2026-08-17T21:00:00-04:00"
    assert preservada.reset_at == "2026-08-21T01:08:08Z"


def test_fetch_fallido_no_inventa_cuota_cuando_no_habia_previa(monkeypatch):
    monkeypatch.setattr(gemini, "_run_agy_usage", lambda: None)
    caido = gemini.collect({}, allow_network=True)
    merged = merge_preserving(None, StatusReport(providers=[caido]))
    win = _win(merged.providers[0], "antigravity_gemini_weekly")
    assert win.percent is None and win.limit is None
    assert win.confidence == "unknown"


# ── 4. reset_at llega al caché como RFC3339 absoluto, sin recalcular ─────────

def test_reset_at_se_propaga_literal_hasta_el_json_del_cache(monkeypatch):
    """El reloj no se recalcula desde el "refreshes in N days" de la descripción.

    Ese texto es relativo al instante del fetch y envejece dentro de la caché; el único
    dato estable es reset_time. Los dos grupos tienen relojes distintos, así que además
    hay que comprobar que no se colapsan en uno.
    """
    provider = _collect_online(monkeypatch, USAGE_MEDIDO)
    report = StatusReport(providers=[provider])

    # Round-trip por el mismo serializador que escribe ~/.cache/.../status.json.
    recargado = StatusReport.model_validate_json(report.model_dump_json())
    windows = {w.id: w for w in recargado.providers[0].windows}

    assert windows["antigravity_gemini_weekly"].reset_at == "2026-08-23T13:56:21Z"
    assert windows["antigravity_claude_gpt_weekly"].reset_at == "2026-08-21T01:08:08Z"
    assert (
        windows["antigravity_gemini_weekly"].reset_at
        != windows["antigravity_claude_gpt_weekly"].reset_at
    )


def test_reset_time_no_string_no_se_convierte_en_fecha_inventada(monkeypatch):
    payload = json.loads(json.dumps(USAGE_MEDIDO))
    payload["command"]["data"]["groups"][0]["buckets"][0]["reset_time"] = None
    provider = _collect_online(monkeypatch, payload)
    assert _win(provider, "antigravity_gemini_weekly").reset_at is None
    # y la otra ventana no se contamina
    assert _win(provider, "antigravity_claude_gpt_weekly").reset_at == "2026-08-21T01:08:08Z"


# ── 5. La llamada externa solo ocurre en el camino online ────────────────────

def test_el_modo_offline_no_llama_a_agy(monkeypatch):
    """Este workspace ya se comió un HTTP 429 por recolectar cuota en vivo."""
    llamadas = {"n": 0}

    def contar():
        llamadas["n"] += 1
        return USAGE_MEDIDO

    monkeypatch.setattr(gemini, "_run_agy_usage", contar)
    monkeypatch.setattr(gemini, "_run_helper", lambda: {"error": "jq_not_found"})

    gemini.collect({}, allow_network=False)
    assert llamadas["n"] == 0

    gemini.collect({}, allow_network=True)
    assert llamadas["n"] == 1


def test_collect_all_offline_no_consulta_la_cuota_de_antigravity(monkeypatch):
    llamadas = {"n": 0}
    monkeypatch.setattr(gemini, "_run_agy_usage", lambda: (llamadas.update(n=llamadas["n"] + 1), USAGE_MEDIDO)[1])
    monkeypatch.setattr(gemini, "_run_helper", lambda: {"error": "jq_not_found"})

    cfg = {
        "general": {"prefer_offline": True, "network_enabled": False},
        "providers": {
            "claude": {"enabled": False},
            "codex": {"enabled": False},
            "gemini": {"enabled": True},
            "deepseek": {"enabled": False},
        },
    }
    collector.collect_all(cfg)
    assert llamadas["n"] == 0

    collector.collect_all(cfg, online=True)
    assert llamadas["n"] == 1


def test_helper_local_caido_no_borra_la_cuota_oficial(monkeypatch):
    """Fuentes independientes: que el conteo local falle no invalida un /usage bueno."""
    monkeypatch.setattr(gemini, "_run_agy_usage", lambda: USAGE_MEDIDO)
    monkeypatch.setattr(gemini, "_run_helper", lambda: None)

    provider = gemini.collect({}, allow_network=True)
    assert provider.status == "ok"
    assert provider.error is None
    assert _win(provider, "antigravity_gemini_weekly").confidence == "official"


# ── 6. La dona doble: el orden de los anillos ───────────────────────────────

def test_el_orden_de_anillos_pone_los_modelos_propios_fuera(monkeypatch):
    """DonutGauge ya soporta anillo doble: ids[0]=externo, ids[1]=interno.

    gaugeOrder de main.qml es lo que decide el mapeo, así que el contrato se fija aquí
    en vez de confiar en el orden accidental de las ventanas.
    """
    from pathlib import Path

    main_qml = (
        Path(__file__).resolve().parents[1]
        / "plasmoid/org.tatan.aiquota/contents/ui/main.qml"
    ).read_text(encoding="utf-8")

    inicio = main_qml.index("readonly property var gaugeOrder")
    gauge_order = main_qml[inicio : main_qml.index("]", inicio)]
    externo = gauge_order.index('"antigravity_gemini_weekly"')
    interno = gauge_order.index('"antigravity_claude_gpt_weekly"')
    assert externo < interno, "el anillo externo debe ser el grupo de modelos propios"

    # El componente que los pinta sigue siendo el de doble anillo.
    donut = (
        Path(__file__).resolve().parents[1]
        / "plasmoid/org.tatan.aiquota/contents/ui/components/DonutGauge.qml"
    ).read_text(encoding="utf-8")
    assert "property real outerFraction" in donut
    assert "property real innerFraction" in donut
    assert "gauge.innerFraction, gauge.innerColor" in donut

    # Y el proveedor entrega las dos ventanas con percent, que es la condición que
    # gaugeWindows() exige para dibujar dos anillos en vez de uno.
    provider = _collect_online(monkeypatch, USAGE_MEDIDO)
    con_percent = [
        w.id
        for w in provider.windows
        if w.metric_kind == "quota" and w.percent is not None
    ]
    assert con_percent == ["antigravity_gemini_weekly", "antigravity_claude_gpt_weekly"]


def test_missing_bucket_on_healthy_agy_usage_goes_to_absent_windows_and_new_bucket_is_dynamic(monkeypatch):
    """falsified_by: 2026-11-22, en el código previo `gemini-5h` ausente en USAGE_MEDIDO
    quedaba como placeholder `unavailable` (congelando stale_since tras un cambio de plan)
    y los buckets nuevos no conocidos se ignoraban."""
    payload = json.loads(json.dumps(USAGE_MEDIDO))
    payload["command"]["data"]["groups"].append(
        {
            "name": "Ultra Models",
            "buckets": [
                {
                    "id": "ultra-weekly",
                    "name": "Ultra Weekly",
                    "window": "weekly",
                    "remaining_fraction": 0.4,
                    "reset_time": "2026-08-24T00:00:00Z",
                    "description": "Ultra weekly quota",
                }
            ],
        }
    )
    provider = _collect_online(monkeypatch, payload)
    assert _win(provider, "antigravity_gemini_5h") is None
    assert "antigravity_gemini_5h" in provider.absent_windows
    extra = _win(provider, "antigravity_ultra_weekly")
    assert extra is not None
    assert extra.metric_kind == "quota"
    assert extra.confidence == "official"
    assert round(extra.percent, 4) == 0.6


# ── 7. Gating adaptativo TTL de `agy -p /usage` ──────────────────────────────

def _touch_transcript(root: Path, mtime: float) -> Path:
    transcript = (
        root
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / "conv-ttl"
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text('{"step_index":0}\n', encoding="utf-8")
    os.utime(transcript, (mtime, mtime))
    return transcript


def _usage_with_gemini_remaining(rem: float, plan: str = "pro") -> dict:
    payload = json.loads(json.dumps(USAGE_MEDIDO))
    payload["command"]["data"]["plan"] = plan
    payload["command"]["data"]["groups"][0]["buckets"][0]["remaining_fraction"] = rem
    return payload


@pytest.mark.parametrize(
    ("activity_age_s", "cache_age_s", "expect_live_call"),
    [
        # Activo (<= 15m): TTL = 15m (900s)
        (300, 899, False),
        (300, 900, True),
        # Reposo (> 15m o sin logs): TTL = 60m (3600s)
        (1200, 2700, False),
        (None, 3599, False),
        (1200, 3600, True),
    ],
)
def test_adaptive_ttl_gates_agy_usage_by_recent_activity(
    monkeypatch, _isolate_agy_cache, activity_age_s, cache_age_s, expect_live_call
):
    """TTL adaptativo: 15 min con actividad reciente, 60 min en reposo.

    Mientras el TTL está vigente, reutiliza la cuota oficial sin invocar `agy /usage`,
    mantiene `stale_since=None` y `status='ok'`, y sigue actualizando el conteo local.
    """
    t0 = 1_800_000_000.0
    t1 = t0 + cache_age_s
    if activity_age_s is not None:
        _touch_transcript(_isolate_agy_cache, t1 - activity_age_s)

    calls = {"n": 0}
    helper_count = {"req": 2}

    def fake_agy():
        calls["n"] += 1
        return _usage_with_gemini_remaining(0.5 if calls["n"] == 1 else 0.25)

    monkeypatch.setattr(gemini, "_run_agy_usage", fake_agy)
    monkeypatch.setattr(
        gemini,
        "_run_helper",
        lambda: {
            "agy_requests": helper_count["req"],
            "cli_requests": 0,
            "agy_observed": True,
            "cli_observed": False,
            "agy_sources": 1,
            "cli_sources": 0,
        },
    )

    # Primera corrida en t0: sin caché previa -> consulta en vivo y persiste caché 0600.
    monkeypatch.setattr(gemini, "_now", lambda: t0)
    first = gemini.collect({}, allow_network=True)
    assert calls["n"] == 1
    assert _win(first, "antigravity_gemini_weekly").percent == pytest.approx(0.5)
    assert _win(first, "antigravity_gemini_weekly").source == gemini.AGY_LIVE_SOURCE
    assert gemini.AGY_USAGE_CACHE_JSON.exists()
    assert gemini.AGY_USAGE_CACHE_JSON.stat().st_mode & 0o077 == 0

    # Segunda corrida en t1 con actividad local incrementada.
    helper_count["req"] = 9
    monkeypatch.setattr(gemini, "_now", lambda: t1)
    second = gemini.collect({}, allow_network=True)

    assert _win(second, "antigravity_activity").used == 9.0
    assert second.status == "ok"
    assert second.error is None
    assert second.plan == "pro"
    gem_w = _win(second, "antigravity_gemini_weekly")
    assert gem_w.confidence == "official"
    assert gem_w.stale_since is None
    if expect_live_call:
        assert calls["n"] == 2
        assert gem_w.percent == pytest.approx(0.75)
        assert gem_w.source == gemini.AGY_LIVE_SOURCE
    else:
        assert calls["n"] == 1
        assert gem_w.percent == pytest.approx(0.5)
        assert gem_w.source == gemini.AGY_CACHE_SOURCE


def test_cached_agy_quota_within_idle_ttl_is_never_marked_stale_or_alerted(
    monkeypatch, _isolate_agy_cache
):
    """En reposo la caché dura 60 min (> STALE_ALERT_AFTER de 30 min): ni merge_preserving
    ni persistently_stale deben marcarla como stale ni disparar salida 75."""
    t0 = 1_800_000_000.0
    monkeypatch.setattr(gemini, "_run_agy_usage", lambda: _usage_with_gemini_remaining(0.8))
    monkeypatch.setattr(gemini, "_run_helper", lambda: None)
    monkeypatch.setattr(gemini, "_now", lambda: t0)
    first = gemini.collect({}, allow_network=True)

    # 45 min después, en reposo (sin actividad reciente): no llama a agy.
    monkeypatch.setattr(gemini, "_run_agy_usage", lambda: (_ for _ in ()).throw(AssertionError("no debe llamar agy")))
    monkeypatch.setattr(gemini, "_now", lambda: t0 + 2700.0)
    second = gemini.collect({}, allow_network=True)

    prev = StatusReport(generated_at="2026-10-04T11:00:00-03:00", providers=[first])
    fresh = StatusReport(generated_at="2026-10-04T11:45:00-03:00", providers=[second])
    merged = merge_preserving(prev, fresh)
    gem_w = _win(merged.providers[0], "antigravity_gemini_weekly")
    assert gem_w.percent == pytest.approx(0.2)
    assert gem_w.stale_since is None
    assert persistently_stale(prev, merged) == []


def test_force_flag_and_env_bypass_agy_ttl_cache(monkeypatch, _isolate_agy_cache):
    """`refresh --online --force` y `AI_QUOTA_FORCE_AGY=1` consultan en vivo aunque el TTL esté vigente."""
    t0 = 1_800_000_000.0
    calls = {"n": 0}

    def fake_agy():
        calls["n"] += 1
        return _usage_with_gemini_remaining(max(0.0, 1.0 - 0.1 * calls["n"]))

    monkeypatch.setattr(gemini, "_run_agy_usage", fake_agy)
    monkeypatch.setattr(gemini, "_run_helper", lambda: None)
    monkeypatch.setattr(gemini, "_now", lambda: t0)

    gemini.collect({}, allow_network=True)
    assert calls["n"] == 1

    # 60s después, sin force: usa caché.
    monkeypatch.setattr(gemini, "_now", lambda: t0 + 60.0)
    gemini.collect({}, allow_network=True)
    assert calls["n"] == 1

    # Con force=True: ignora caché y consulta en vivo.
    forced = gemini.collect({}, allow_network=True, force=True)
    assert calls["n"] == 2
    assert _win(forced, "antigravity_gemini_weekly").percent == pytest.approx(0.2)
    assert _win(forced, "antigravity_gemini_weekly").source == gemini.AGY_LIVE_SOURCE

    # Con AI_QUOTA_FORCE_AGY=1: también ignora caché.
    monkeypatch.setenv("AI_QUOTA_FORCE_AGY", "1")
    env_forced = gemini.collect({}, allow_network=True)
    assert calls["n"] == 3
    assert _win(env_forced, "antigravity_gemini_weekly").percent == pytest.approx(0.3)

    # CLI `refresh --online --force` propaga force=True a collector.collect_all.
    seen = {}

    def fake_collect_all(cfg, online=None, *, force=False):
        seen["online"] = online
        seen["force"] = force
        return StatusReport(providers=[env_forced])

    monkeypatch.setattr(cli, "STATUS_JSON", _isolate_agy_cache / "status.json")
    monkeypatch.setattr(cli, "CACHE_DIR", _isolate_agy_cache)
    monkeypatch.setattr(cli.config, "load", lambda: {})
    monkeypatch.setattr(collector, "collect_all", fake_collect_all)
    res = CliRunner().invoke(cli.app, ["refresh", "--online", "--force"])
    assert res.exit_code == 0, res.output
    assert seen == {"online": True, "force": True}


def test_corrupt_or_missing_agy_cache_falls_back_cleanly(monkeypatch, _isolate_agy_cache):
    """Caché corrupta o ausente consulta en vivo; si además falla la red, no inventa cuota."""
    gemini.AGY_USAGE_CACHE_JSON.write_text("{corrupt", encoding="utf-8")
    calls = {"n": 0}

    def fail_agy():
        calls["n"] += 1
        return None

    monkeypatch.setattr(gemini, "_run_agy_usage", fail_agy)
    monkeypatch.setattr(gemini, "_run_helper", lambda: None)

    provider = gemini.collect({}, allow_network=True)
    assert calls["n"] == 1
    assert provider.status == "degraded"
    gem_w = _win(provider, "antigravity_gemini_weekly")
    assert gem_w.percent is None
    assert gem_w.confidence == "unknown"
