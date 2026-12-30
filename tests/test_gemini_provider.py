from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from ai_quota_monitor.paths import HELPER_GEMINI
from ai_quota_monitor.providers import gemini


def _win(provider, window_id):
    return next((w for w in provider.windows if w.id == window_id), None)


def test_antigravity_and_gemini_cli_activity_are_separate(monkeypatch):
    monkeypatch.setattr(
        gemini,
        "_run_helper",
        lambda: {
            "agy_requests": 3,
            "cli_requests": 5,
            "agy_observed": True,
            "cli_observed": True,
            "agy_sources": 1,
            "cli_sources": 1,
            "requests_today": 99,
            "ccusage": {"status": "ok", "tokens": 123, "cost_usd": 0.02},
        },
    )

    provider = gemini.collect({})
    agy = _win(provider, "antigravity_activity")
    cli = _win(provider, "gemini_cli_activity")

    assert provider.label == "ANTIGRAVITY / GEMINI"
    assert agy.used == 3 and cli.used == 5
    assert agy.percent is None and cli.percent is None
    assert agy.limit is None and cli.limit is None
    assert agy.metric_kind == cli.metric_kind == "activity"
    assert agy.renewal_kind == cli.renewal_kind == "calendar_cutoff"
    assert agy.confidence == cli.confidence == "local_observed"
    assert "1000" not in cli.note


def test_zero_is_local_observed_only_with_explicit_source_evidence(monkeypatch):
    monkeypatch.setattr(
        gemini,
        "_run_helper",
        lambda: {"agy_requests": 0, "cli_requests": 0, "agy_observed": True,
                 "cli_observed": False, "agy_sources": 2, "cli_sources": 0},
    )

    provider = gemini.collect({})
    agy = _win(provider, "antigravity_activity")
    cli = _win(provider, "gemini_cli_activity")

    assert provider.status == "ok"
    assert agy.used == 0 and agy.confidence == "local_observed"
    assert agy.renewal_kind == "calendar_cutoff"
    assert cli.used == 0 and cli.confidence == "unknown"
    assert cli.renewal_kind == "unknown"
    assert cli.reset_at is None


def test_antigravity_failure_never_emits_a_configured_quota(monkeypatch):
    monkeypatch.setattr(gemini, "_run_helper", lambda: {"error": "jq_not_found"})
    # Sin red no se consulta `agy /usage`, así que tampoco hay cuota oficial que mostrar.
    monkeypatch.setattr(gemini, "_run_agy_usage", lambda: None)

    provider = gemini.collect({})
    # La invariante es la misma para toda ventana: un fallo no inventa un porcentaje.
    for win in provider.windows:
        assert win.percent is None
        assert win.limit is None
        assert win.confidence == "unknown"

    # El metric_kind sí depende de la ventana, y no es cosmético: collector.merge_preserving
    # preserva el último valor bueno de una cuota, pero deja pasar la actividad diaria
    # (un conteo de ayer sería un falso positivo). Ver test_antigravity_quota.py.
    kinds = {win.id: win.metric_kind for win in provider.windows}
    assert kinds["antigravity_activity"] == "activity"
    assert kinds["gemini_cli_activity"] == "activity"
    assert kinds["antigravity_gemini_weekly"] == "quota"
    assert kinds["antigravity_claude_gpt_weekly"] == "quota"


def test_helper_extracts_antigravity_tokens_and_converts_utc_to_local_day(tmp_path: Path):
    brain_logs = (
        tmp_path
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / "conv-test"
        / ".system_generated"
        / "logs"
    )
    brain_logs.mkdir(parents=True)
    transcript = brain_logs / "transcript.jsonl"
    # En UTC-3 (Chile):
    # - 2026-10-25T01:30:00Z = 2026-10-24 22:30:00-03:00 (AYER -> debe excluirse)
    # - 2026-10-25T15:00:00Z = 2026-10-25 12:00:00-03:00 (HOY -> debe incluirse)
    # - 2026-10-26T01:30:00Z = 2026-10-25 22:30:00-03:00 (HOY -> antes se perdía por startswith UTC)
    rows = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "created_at": "2026-10-25T01:30:00Z",
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-10-25T01:31:00Z",
            "input_tokens": 99999,
            "output_tokens": 88888,
            "cache_read_tokens": 77777,
        },
        {
            "step_index": 2,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "created_at": "2026-10-25T15:00:00Z",
        },
        {
            "step_index": 3,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-10-25T15:00:10Z",
            "input_tokens": 10000,
            "output_tokens": 1500,
            "cache_read_tokens": 50000,
        },
        {
            "step_index": 4,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "created_at": "2026-10-26T01:30:00Z",
        },
        {
            "step_index": 5,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-10-26T01:30:20Z",
            "input_tokens": 20000,
            "output_tokens": 2500,
            "cache_read_tokens": 150000,
        },
    ]
    transcript.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    env = {
        **os.environ,
        "AIQ_GEMINI_HOME_OVERRIDE": str(tmp_path),
        "AIQ_GEMINI_TODAY_OVERRIDE": "2026-10-25",
        "AIQ_GEMINI_TZ_OFFSET_HOURS": "-3",
        "XDG_DATA_HOME": str(tmp_path / ".local" / "share"),
    }
    proc = subprocess.run(
        [str(HELPER_GEMINI)],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
        env=env,
    )
    payload = json.loads(proc.stdout)
    assert payload["agy_observed"] is True
    assert payload["agy_requests"] == 2
    assert payload["agy_model_turns"] == 2
    assert payload["agy_input_tokens"] == 30000
    assert payload["agy_output_tokens"] == 4000
    assert payload["agy_net_tokens"] == 34000
    assert payload["agy_cache_read_tokens"] == 200000
    assert payload["agy_total_tokens"] == 234000


def test_collect_surfaces_antigravity_token_and_turn_telemetry_in_note(monkeypatch):
    monkeypatch.setattr(
        gemini,
        "_run_helper",
        lambda: {
            "agy_requests": 5,
            "agy_model_turns": 89,
            "agy_input_tokens": 1_030_868,
            "agy_output_tokens": 71_823,
            "agy_cache_read_tokens": 10_026_166,
            "agy_net_tokens": 1_102_691,
            "agy_total_tokens": 11_128_857,
            "agy_subagents": 3,
            "agy_subagent_turns": 14,
            "agy_subagent_tokens": 185_400,
            "agy_active_model": "Gemini 4 Argon (Medium)",
            "cli_requests": 2,
            "cli_tokens": 4500,
            "agy_observed": True,
            "cli_observed": True,
            "agy_sources": 1,
            "cli_sources": 1,
            "requests_today": 7,
            "ccusage": {"status": "empty", "tokens": None, "cost_usd": None},
        },
    )
    monkeypatch.setattr(
        gemini,
        "_run_agy_usage",
        lambda: {
            "command": {
                "data": {
                    "groups": [
                        {
                            "buckets": [
                                {
                                    "id": "gemini-weekly",
                                    "remaining_fraction": 0.926,
                                    "reset_time": "2026-11-02T14:25:00Z",
                                    "description": "Gemini weekly quota",
                                },
                                {
                                    "id": "gemini-5h",
                                    "remaining_fraction": 0.724,
                                    "reset_time": "2026-10-25T18:45:00Z",
                                    "description": "Gemini 5h quota",
                                },
                                {
                                    "id": "3p-weekly",
                                    "remaining_fraction": 1.0,
                                    "reset_time": "2026-11-02T14:25:00Z",
                                    "description": "Claude/GPT weekly quota",
                                },
                            ]
                        }
                    ]
                }
            }
        },
    )

    provider = gemini.collect({}, allow_network=True)
    agy = _win(provider, "antigravity_activity")
    cli = _win(provider, "gemini_cli_activity")
    gem_w = _win(provider, "antigravity_gemini_weekly")

    assert agy.used == 5
    assert agy.unit == "requests"
    assert "89 turnos modelo (3 subagentes, 14 turnos, 185.4k tok)" in agy.note
    assert "1.10M tok netos (1.03M in + 71.8k out) + 10.03M caché" in agy.note
    assert "modelo: Gemini 4 Argon (Medium)" in agy.note
    # La ventana 5h de Gemini es ventana propia (anillo externo), no nota de la semanal.
    gem_5h = _win(provider, "antigravity_gemini_5h")
    assert round(gem_5h.percent, 3) == 0.276
    assert gem_5h.reset_at == "2026-10-25T18:45:00Z"
    assert gem_5h.cycle_days is None
    assert "ventana 5h" not in gem_w.note
    assert "4.5k tokens locales" in cli.note
