from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ai_quota_monitor import collector
from ai_quota_monitor.providers import copilot
from ai_quota_monitor.schema import Provider, ProviderWindow, StatusReport

HELPER = Path(__file__).resolve().parents[1] / "scripts" / "helper_copilot_usage.sh"
# El fixture de abajo es de un ciclo que reiniciaba el 1 de septiembre; el reloj se fija
# dentro de ese ciclo para que el test no dependa del dia en que se corre.
INSIDE_AUGUST_CYCLE = datetime(2026, 8, 29, tzinfo=timezone.utc)


def _event(timestamp: str, used: int = 128) -> str:
    return json.dumps(
        {
            "type": "model.model_call_success",
            "timestamp": timestamp,
            "data": {
                "quotaSnapshots": {
                    "chat": {
                        "entitlementRequests": 200,
                        "usedRequests": used,
                        "remainingPercentage": 100 - used // 2,
                        "resetDate": "2026-09-01T00:00:00Z",
                    }
                }
            },
        }
    )


def _usage_event(timestamp: str, input_tokens: int, output_tokens: int) -> str:
    return json.dumps(
        {
            "type": "session.usage_record",
            "timestamp": timestamp,
            "data": {
                "usage": {
                    "inputTokens": input_tokens,
                    "outputTokens": output_tokens,
                    "cacheReadTokens": input_tokens // 2,
                    "cacheWriteTokens": input_tokens // 4,
                    "content": "private prompt must not be copied",
                }
            },
        }
    )


def test_latest_chat_snapshot_becomes_observed_quota(tmp_path, monkeypatch):
    events = tmp_path / "session" / "events.jsonl"
    events.parent.mkdir()
    events.write_text(
        _event("2026-08-28T23:00:00Z", used=128)
        + "\nnot-json\n"
        + _event("2026-08-28T22:00:00Z", used=100)
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(copilot, "COPILOT_SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(copilot, "_utcnow", lambda: INSIDE_AUGUST_CYCLE)

    provider = copilot.collect({})

    assert provider.status == "ok"
    window = provider.windows[0]
    assert window.id == "copilot_chat"
    assert window.used == 128
    assert window.limit == 200
    assert window.percent == 0.64
    assert window.reset_at == "2026-09-01T00:00:00Z"
    assert window.confidence == "local_observed"


def test_missing_snapshot_is_not_reported_as_zero(tmp_path, monkeypatch):
    monkeypatch.setattr(copilot, "COPILOT_SESSIONS_DIR", tmp_path)

    provider = copilot.collect({})

    assert provider.status == "degraded"
    assert provider.windows[0].percent is None
    assert provider.windows[0].limit is None
    assert provider.windows[0].confidence == "unknown"
    assert provider.windows[1].id == "copilot_activity"
    assert provider.windows[1].confidence == "unknown"


def test_invalid_entitlement_is_unknown(tmp_path, monkeypatch):
    events = tmp_path / "session" / "events.jsonl"
    events.parent.mkdir()
    events.write_text(
        json.dumps(
            {
                "type": "model.model_call_success",
                "timestamp": "2026-08-28T23:00:00Z",
                "data": {
                    "quotaSnapshots": {
                        "chat": {
                            "entitlementRequests": 0,
                            "usedRequests": 0,
                        }
                    }
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(copilot, "COPILOT_SESSIONS_DIR", tmp_path)

    provider = copilot.collect({})

    assert provider.status == "degraded"
    assert provider.windows[0].limit is None


def _write_august_snapshot(tmp_path):
    events = tmp_path / "session" / "events.jsonl"
    events.parent.mkdir()
    events.write_text(_event("2026-08-28T23:00:00Z", used=128) + "\n", encoding="utf-8")


GITHUB_ANSWER = {
    "source": "github copilot_internal/user",
    "plan": "individual",
    "reset_at": "2026-11-01T00:00:00.000Z",
    "chat": {"entitlement": 200, "remaining": 196, "percent_remaining": 98.3, "unlimited": False},
    "premium_interactions": {"entitlement": 0, "remaining": 0, "percent_remaining": 0.0, "unlimited": False},
}


def test_a_closed_cycle_is_not_shown_as_the_current_balance(tmp_path, monkeypatch):
    """falsified_by: 2026-10-04. Sin la regla del ciclo cerrado, el snapshot de agosto
    sale como saldo vigente (128 de 200 con reinicio el 1 de septiembre), que es lo que
    el widget mostraba ese dia mientras GitHub decia 196 libres."""
    _write_august_snapshot(tmp_path)
    monkeypatch.setattr(copilot, "COPILOT_SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(copilot, "_utcnow", lambda: datetime(2026, 10, 4, tzinfo=timezone.utc))

    provider = copilot.collect({})

    assert provider.status == "degraded"
    assert provider.windows[0].percent is None
    assert provider.windows[0].confidence == "unknown"
    assert "ciclo cerrado" in provider.error


def test_online_quota_comes_from_github(tmp_path, monkeypatch):
    now = datetime(2026, 10, 31, 15, tzinfo=timezone.utc)
    events = tmp_path / "session" / "events.jsonl"
    events.parent.mkdir()
    events.write_text(
        _usage_event(now.isoformat(), 120, 30)
        + "\n"
        + _usage_event((now - timedelta(days=1)).isoformat(), 1000, 1000)
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(copilot, "COPILOT_SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(copilot, "_utcnow", lambda: now)
    monkeypatch.setattr(copilot, "_run_helper", lambda: GITHUB_ANSWER)

    provider = copilot.collect({}, allow_network=True)

    assert provider.status == "ok"
    window = provider.windows[0]
    assert window.confidence == "official"
    assert window.limit == 200
    # percent_remaining manda sobre remaining: 98,3 % libre son 3,4 usadas, no 4.
    assert window.percent == pytest.approx(0.017)
    assert window.used == pytest.approx(3.4)
    assert window.reset_at == "2026-11-01T00:00:00Z"
    activity = provider.windows[1]
    assert activity.id == "copilot_activity"
    assert activity.used == 150
    assert activity.unit == "tokens"
    assert activity.metric_kind == "activity"
    assert activity.confidence == "local_observed"
    assert activity.source == "Copilot CLI session.usage_record"
    assert "private prompt" not in activity.model_dump_json()


def test_offline_never_asks_github(tmp_path, monkeypatch):
    def forbidden():
        raise AssertionError("el camino offline no debe llamar al helper")

    monkeypatch.setattr(copilot, "COPILOT_SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(copilot, "_run_helper", forbidden)

    assert copilot.collect({}, allow_network=False).status == "degraded"


@pytest.mark.parametrize(
    "answer",
    [None, {"error": "gh_api_failed"}, {**GITHUB_ANSWER, "chat": None},
     {**GITHUB_ANSWER, "chat": {**GITHUB_ANSWER["chat"], "unlimited": True}}],
)
def test_a_failed_github_read_keeps_the_last_good_value(tmp_path, monkeypatch, answer):
    """Ni el blip de red ni el snapshot local de un ciclo cerrado pueden pisar la cuota
    oficial de la corrida anterior: llegan como placeholder y merge_preserving conserva
    el valor previo marcado con stale_since."""
    _write_august_snapshot(tmp_path)
    monkeypatch.setattr(copilot, "COPILOT_SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(copilot, "_utcnow", lambda: datetime(2026, 10, 4, tzinfo=timezone.utc))
    monkeypatch.setattr(copilot, "_run_helper", lambda: answer)

    fresh_provider = copilot.collect({}, allow_network=True)
    assert fresh_provider.status == "degraded"
    assert fresh_provider.error.startswith("GitHub: ")

    official = copilot._official_window(GITHUB_ANSWER)
    prev = StatusReport(
        generated_at="2026-10-04T09:00:00-03:00",
        providers=[Provider(id="copilot", label="COPILOT", status="ok", windows=[official])],
    )
    merged = collector.merge_preserving(prev, StatusReport(providers=[fresh_provider]))
    kept = merged.providers[0].windows[0]
    assert kept.confidence == "official"
    assert kept.percent == pytest.approx(0.017)
    assert kept.stale_since == "2026-10-04T09:00:00-03:00"


def test_offline_snapshot_does_not_replace_last_official_quota(tmp_path, monkeypatch):
    now = datetime(2026, 10, 31, 15, tzinfo=timezone.utc)
    events = tmp_path / "session" / "events.jsonl"
    events.parent.mkdir()
    events.write_text(
        _event("2026-10-31T14:00:00Z", used=128).replace(
            "2026-09-01T00:00:00Z", "2026-11-01T00:00:00Z"
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(copilot, "COPILOT_SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(copilot, "_utcnow", lambda: now)

    fresh = copilot.collect({}, allow_network=False)
    previous_window = copilot._official_window(GITHUB_ANSWER)
    previous = StatusReport(
        generated_at="2026-10-31T12:00:00Z",
        providers=[Provider(id="copilot", label="COPILOT", status="ok", windows=[previous_window])],
    )
    merged = collector.merge_preserving(previous, StatusReport(providers=[fresh]))
    quota = next(w for w in merged.providers[0].windows if w.id == "copilot_chat")

    assert quota.confidence == "official"
    assert quota.used == pytest.approx(3.4)
    assert quota.stale_since == previous.generated_at


def _fake_gh(tmp_path, body: str, code: int = 0) -> dict[str, str]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    payload = tmp_path / "payload.txt"
    payload.write_text(body, encoding="utf-8")
    gh = bindir / "gh"
    gh.write_text(f"#!/bin/sh\ncat '{payload}'\nexit {code}\n", encoding="utf-8")
    gh.chmod(0o755)
    return {"HOME": str(tmp_path), "PATH": f"{bindir}:{os.environ['PATH']}"}


def _run(env):
    proc = subprocess.run([str(HELPER)], capture_output=True, text=True, env=env, timeout=30, check=False)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_helper_keeps_only_the_quota(tmp_path):
    """La respuesta de GitHub trae login, id y organizaciones; nada de eso sale."""
    answer = {
        "login": "someone",
        "id": 12345,
        "organization_list": [{"login": "acme"}],
        "analytics_tracking_id": "abc",
        "copilot_plan": "individual",
        "quota_reset_date_utc": "2026-11-01T00:00:00.000Z",
        "quota_snapshots": {
            "chat": {"entitlement": 200, "remaining": 196, "percent_remaining": 98.3,
                     "unlimited": False, "quota_id": "chat", "timestamp_utc": "x"},
        },
    }
    out = _run(_fake_gh(tmp_path, json.dumps(answer)))
    assert set(out) == {"source", "plan", "reset_at", "chat", "premium_interactions"}
    assert out["chat"] == {"entitlement": 200, "remaining": 196, "percent_remaining": 98.3, "unlimited": False}
    assert out["premium_interactions"] is None
    for private in ("someone", "12345", "acme", "abc"):
        assert private not in json.dumps(out)


@pytest.mark.parametrize(
    ("body", "code", "error"),
    [("", 1, "gh_api_failed"), ("<html>rate limited</html>", 0, "unexpected_payload")],
)
def test_helper_reports_failures_as_json(tmp_path, body, code, error):
    assert _run(_fake_gh(tmp_path, body, code)) == {"error": error}


def test_the_collector_asks_github_only_online(tmp_path, monkeypatch):
    """falsified_by: 2026-10-04. Llamar collect_copilot(cfg) sin allow_network deja el
    camino online sin cuota oficial y esto reprueba."""
    calls = {"n": 0}

    def helper():
        calls["n"] += 1
        return GITHUB_ANSWER

    monkeypatch.setattr(copilot, "COPILOT_SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(copilot, "_run_helper", helper)
    cfg = {
        "general": {"prefer_offline": True, "network_enabled": False},
        "providers": {name: {"enabled": name == "copilot"}
                      for name in ("claude", "codex", "gemini", "copilot", "deepseek")},
    }

    offline = collector.collect_all(cfg)
    assert calls["n"] == 0
    assert offline.network_used is False

    online = collector.collect_all(cfg, online=True)
    assert calls["n"] == 1
    assert online.network_used is True
    assert online.providers[0].windows[0].confidence == "official"


def test_copilot_pro_uses_premium_interactions_when_chat_is_unlimited(tmp_path, monkeypatch):
    """falsified_by: 2026-11-22, en el código previo `_official_window` solo miraba `chat`
    y devolvía None cuando `chat.unlimited` era True, degradando Copilot Pro/Pro+."""
    pro_answer = {
        "source": "github copilot_internal/user",
        "plan": "pro",
        "reset_at": "2026-12-01T00:00:00.000Z",
        "chat": {"entitlement": 0, "remaining": 0, "percent_remaining": 100.0, "unlimited": True},
        "premium_interactions": {
            "entitlement": 300,
            "remaining": 210,
            "percent_remaining": 70.0,
            "unlimited": False,
        },
    }
    monkeypatch.setattr(copilot, "COPILOT_SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(copilot, "_run_helper", lambda: pro_answer)

    provider = copilot.collect({}, allow_network=True)
    assert provider.status == "ok"
    assert provider.plan == "pro"
    window = provider.windows[0]
    assert window.id == "copilot_chat"
    assert window.confidence == "official"
    assert window.limit == 300.0
    assert window.used == pytest.approx(90.0)
    assert window.percent == pytest.approx(0.30)


def test_copilot_fully_unlimited_plan_is_ok_not_degraded(tmp_path, monkeypatch):
    """falsified_by: 2026-11-22, con ambos buckets unlimited=True el código previo
    marcaba Copilot como degraded ('sin cuota en la respuesta')."""
    unlimited_answer = {
        "source": "github copilot_internal/user",
        "plan": "enterprise",
        "reset_at": "2026-12-01T00:00:00.000Z",
        "chat": {"entitlement": 0, "remaining": 0, "percent_remaining": 100.0, "unlimited": True},
        "premium_interactions": {
            "entitlement": 0,
            "remaining": 0,
            "percent_remaining": 100.0,
            "unlimited": True,
        },
    }
    monkeypatch.setattr(copilot, "COPILOT_SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(copilot, "_run_helper", lambda: unlimited_answer)

    provider = copilot.collect({}, allow_network=True)
    assert provider.status == "ok"
    assert provider.plan == "enterprise"
    window = provider.windows[0]
    assert window.confidence == "official"
    assert window.percent is None
    assert "ilimitado" in window.note.lower()


def test_daily_activity_skips_old_files_by_mtime_and_preserves_parity(tmp_path, monkeypatch):
    """Archivos con mtime anterior a la medianoche local no se abren; en los de hoy
    el prefiltro substring mantiene paridad exacta con el parseo completo."""
    now = datetime(2026, 10, 31, 15, 0, tzinfo=timezone.utc)
    today_local = now.astimezone().date()
    today_start = datetime.combine(today_local, datetime.min.time()).astimezone()

    old_events = tmp_path / "sess-old" / "events.jsonl"
    old_events.parent.mkdir()
    # Incluso si tuviera un evento con timestamp de hoy, su mtime es de ayer -> no debe abrirse.
    old_events.write_text(_usage_event(now.isoformat(), 9999, 9999) + "\n", encoding="utf-8")
    old_mtime = (today_start - timedelta(seconds=60)).timestamp()
    os.utime(old_events, (old_mtime, old_mtime))

    today_events = tmp_path / "sess-today" / "events.jsonl"
    today_events.parent.mkdir()
    today_events.write_text(
        "\n".join(
            [
                json.dumps({"type": "assistant.message", "timestamp": now.isoformat(), "data": {"text": "ignore"}}),
                "not-valid-json-with-\"session.usage_record\"",
                _usage_event((now - timedelta(days=1)).isoformat(), 500, 500),
                _usage_event(now.isoformat(), 120, 30),
                _usage_event((now - timedelta(minutes=10)).isoformat(), 80, 20),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    today_mtime = now.timestamp()
    os.utime(today_events, (today_mtime, today_mtime))

    opened: list[Path] = []
    real_open = Path.open

    def tracking_open(self, *args, **kwargs):
        opened.append(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(copilot, "COPILOT_SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(copilot, "_utcnow", lambda: now)
    monkeypatch.setattr(Path, "open", tracking_open)

    activity = copilot._daily_activity()

    assert old_events not in opened
    assert today_events in opened
    assert activity.used == 250.0
    assert activity.confidence == "local_observed"
    assert activity.note == "200 input + 50 output tokens en 2 respuestas"


def test_latest_snapshot_stops_early_by_mtime_desc_and_skips_older_files(tmp_path, monkeypatch):
    """_latest_snapshot ordena por mtime descendente, ignora sesiones recientes sin
    quotaSnapshots, y corta sin abrir archivos más antiguos que el snapshot hallado."""
    newest_no_snap = tmp_path / "sess-3-newest-no-snap" / "events.jsonl"
    newest_no_snap.parent.mkdir()
    newest_no_snap.write_text(
        _usage_event("2026-08-29T10:00:00Z", 10, 5) + "\n", encoding="utf-8"
    )
    os.utime(newest_no_snap, (1_788_000_000.0, 1_788_000_000.0))

    mid_with_snap = tmp_path / "sess-2-mid-snap" / "events.jsonl"
    mid_with_snap.parent.mkdir()
    mid_with_snap.write_text(
        _event("2026-08-28T23:00:00Z", used=128) + "\n", encoding="utf-8"
    )
    mid_ts = datetime(2026, 8, 28, 23, 5, tzinfo=timezone.utc).timestamp()
    os.utime(mid_with_snap, (mid_ts, mid_ts))

    old_with_snap = tmp_path / "sess-1-old-snap" / "events.jsonl"
    old_with_snap.parent.mkdir()
    old_with_snap.write_text(
        _event("2026-08-20T12:00:00Z", used=40) + "\n", encoding="utf-8"
    )
    old_ts = datetime(2026, 8, 20, 12, 5, tzinfo=timezone.utc).timestamp()
    os.utime(old_with_snap, (old_ts, old_ts))

    opened: list[Path] = []
    real_open = Path.open

    def tracking_open(self, *args, **kwargs):
        opened.append(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(copilot, "COPILOT_SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(Path, "open", tracking_open)

    snap = copilot._latest_snapshot()

    assert snap is not None
    assert snap["chat"]["usedRequests"] == 128
    assert newest_no_snap in opened
    assert mid_with_snap in opened
    assert old_with_snap not in opened
