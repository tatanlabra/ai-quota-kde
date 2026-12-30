from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..paths import COPILOT_SESSIONS_DIR, HELPER_COPILOT
from ..schema import Provider, ProviderWindow

OFFICIAL_SOURCE = "GitHub copilot_internal/user"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def _month_cycle_days(reset: datetime | None) -> int | None:
    if reset is None:
        return None
    utc_reset = reset.astimezone(timezone.utc)
    if utc_reset.day == 1:
        prev_last = utc_reset - timedelta(days=1)
        prev_first = prev_last.replace(day=1)
        days = (utc_reset.date() - prev_first.date()).days
        if days > 7:
            return days
    return 30


def _run_helper() -> dict[str, Any] | None:
    """El helper consulta GitHub con `gh api`; solo el helper toca credenciales."""
    if not HELPER_COPILOT.exists():
        return None
    try:
        proc = subprocess.run(
            [str(HELPER_COPILOT)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env={"HOME": os.environ.get("HOME", ""), "PATH": os.environ.get("PATH", "")},
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        return json.loads(proc.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
        return None


def _parse_plan(raw: Any) -> str | None:
    if not isinstance(raw, dict):
        return None
    value = raw.get("plan")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _finite_official_bucket(
    bucket: Any,
    *,
    window_id: str,
    label: str,
    reset: datetime | None,
    plan: str | None,
) -> ProviderWindow | None:
    if not isinstance(bucket, dict) or bucket.get("unlimited") is True:
        return None
    entitlement = bucket.get("entitlement")
    if not _is_number(entitlement) or entitlement <= 0:
        return None
    # percent_remaining trae decimales que `remaining` redondea: con la facturacion por
    # tokens una consulta puede costar 0,33 solicitudes (98,3 % libre con remaining=196).
    if _is_number(bucket.get("percent_remaining")):
        free = bucket["percent_remaining"] / 100
    elif _is_number(bucket.get("remaining")):
        free = bucket["remaining"] / entitlement
    else:
        return None
    free = min(max(free, 0.0), 1.0)
    note = "saldo de la cuenta en GitHub: incluye CLI, VS Code y web"
    if plan:
        note = f"plan {plan} · {note}"
    return ProviderWindow(
        id=window_id,
        label=label,
        used=round(entitlement * (1 - free), 2),
        limit=float(entitlement),
        unit="requests",
        percent=round(1 - free, 4),
        reset_at=reset.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if reset else None,
        metric_kind="quota",
        renewal_kind="calendar_cutoff",
        cycle_days=_month_cycle_days(reset),
        confidence="official",
        source=OFFICIAL_SOURCE,
        note=note,
    )


def _official_windows(raw: Any) -> list[ProviderWindow] | None:
    if not isinstance(raw, dict):
        return None
    plan = _parse_plan(raw)
    reset = _parse_utc(raw.get("reset_at"))
    chat = raw.get("chat")
    premium = raw.get("premium_interactions")

    # Copilot Pro / Pro+ / Business dejan `chat.unlimited=True` y mueven el cupo real
    # a `premium_interactions`; en Free/Individual el cupo activo vive en `chat`.
    prem_win = _finite_official_bucket(
        premium,
        window_id="copilot_chat",
        label="AI Credits / Premium requests",
        reset=reset,
        plan=plan,
    )
    chat_win = _finite_official_bucket(
        chat,
        window_id="copilot_chat" if prem_win is None else "copilot_chat_secondary",
        label="AI Credits / Premium requests" if prem_win is None else "Copilot Chat",
        reset=reset,
        plan=plan,
    )
    found = [w for w in (prem_win, chat_win) if w is not None]
    if found:
        return found

    # Plan genuinamente ilimitado: ambos buckets declaran unlimited=True.
    if (
        isinstance(chat, dict)
        and chat.get("unlimited") is True
        and isinstance(premium, dict)
        and premium.get("unlimited") is True
    ):
        note = f"plan {plan} · ilimitado" if plan else "ilimitado"
        return [
            ProviderWindow(
                id="copilot_chat",
                label="AI Credits / Premium requests",
                used=0.0,
                limit=None,
                unit="requests",
                percent=None,
                reset_at=reset.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if reset else None,
                metric_kind="quota",
                renewal_kind="calendar_cutoff" if reset else "none",
                cycle_days=_month_cycle_days(reset),
                confidence="official",
                source=OFFICIAL_SOURCE,
                note=note,
            )
        ]
    return None


def _official_window(raw: Any) -> ProviderWindow | None:
    windows = _official_windows(raw)
    return windows[0] if windows else None


def _event_files() -> list[Path]:
    if not COPILOT_SESSIONS_DIR.is_dir():
        return []
    return list(COPILOT_SESSIONS_DIR.glob("*/events.jsonl"))


def _event_files_with_mtime() -> list[tuple[float, Path]]:
    out: list[tuple[float, Path]] = []
    for path in _event_files():
        try:
            out.append((path.stat().st_mtime, path))
        except OSError:
            continue
    return out


# Margen de seguridad (s) al cortar el escaneo por mtime descendente en _latest_snapshot:
# absorbe redondeos sub-segundo o deriva mínima entre el timestamp del evento y st_mtime.
_SNAPSHOT_MTIME_MARGIN_S = 5.0


def _latest_snapshot() -> dict[str, Any] | None:
    latest: tuple[str, dict[str, Any]] | None = None
    latest_ts: float | None = None
    files = _event_files_with_mtime()
    files.sort(key=lambda item: item[0], reverse=True)

    for file_mtime, path in files:
        if latest is not None and latest_ts is not None and file_mtime + _SNAPSHOT_MTIME_MARGIN_S < latest_ts:
            break
        try:
            with path.open("rb") as stream:
                for raw_line in stream:
                    if b'"model.model_call_success"' not in raw_line or b'"quotaSnapshots"' not in raw_line:
                        continue
                    try:
                        event = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict) or event.get("type") != "model.model_call_success":
                        continue
                    data = event.get("data")
                    snapshots = data.get("quotaSnapshots") if isinstance(data, dict) else None
                    timestamp = event.get("timestamp")
                    if not isinstance(snapshots, dict) or not isinstance(timestamp, str):
                        continue
                    if latest is None or timestamp > latest[0]:
                        latest = (timestamp, snapshots)
                        parsed_ts = _parse_utc(timestamp)
                        latest_ts = parsed_ts.timestamp() if parsed_ts is not None else None
        except OSError:
            continue
    return latest[1] if latest else None


def _daily_activity() -> ProviderWindow:
    now = _utcnow().astimezone()
    today = now.date()
    today_start_ts = datetime.combine(today, datetime.min.time()).astimezone().timestamp()
    input_tokens = 0
    output_tokens = 0
    responses = 0

    for file_mtime, path in _event_files_with_mtime():
        if file_mtime < today_start_ts:
            continue
        try:
            with path.open("rb") as stream:
                for raw_line in stream:
                    if b'"session.usage_record"' not in raw_line:
                        continue
                    try:
                        event = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict) or event.get("type") != "session.usage_record":
                        continue
                    timestamp = _parse_utc(event.get("timestamp"))
                    if timestamp is None or timestamp.astimezone().date() != today:
                        continue
                    data = event.get("data")
                    usage = data.get("usage") if isinstance(data, dict) else None
                    if not isinstance(usage, dict):
                        continue
                    values = (usage.get("inputTokens"), usage.get("outputTokens"))
                    if any(
                        not isinstance(value, int) or isinstance(value, bool) or value < 0
                        for value in values
                    ):
                        continue
                    input_tokens += int(values[0])
                    output_tokens += int(values[1])
                    responses += 1
        except OSError:
            continue

    if responses:
        reset = datetime.combine(today + timedelta(days=1), datetime.min.time()).astimezone()
        return ProviderWindow(
            id="copilot_activity",
            label="Copilot CLI (today)",
            used=float(input_tokens + output_tokens),
            limit=None,
            unit="tokens",
            percent=None,
            reset_at=reset.isoformat(),
            metric_kind="activity",
            renewal_kind="calendar_cutoff",
            confidence="local_observed",
            source="Copilot CLI session.usage_record",
            note=f"{input_tokens} input + {output_tokens} output tokens en {responses} respuestas",
        )

    return ProviderWindow(
        id="copilot_activity",
        label="Copilot CLI (today)",
        used=0.0,
        limit=None,
        unit="tokens",
        percent=None,
        metric_kind="activity",
        renewal_kind="unknown",
        confidence="unknown",
        source="unavailable",
        note="sin registros locales de tokens hoy",
    )


def _window(snapshot: dict[str, Any]) -> ProviderWindow | None:
    entitlement = snapshot.get("entitlementRequests")
    used = snapshot.get("usedRequests")
    if (
        not isinstance(entitlement, (int, float))
        or isinstance(entitlement, bool)
        or entitlement <= 0
        or not isinstance(used, (int, float))
        or isinstance(used, bool)
    ):
        return None

    used = max(0.0, float(used))
    entitlement = float(entitlement)
    percent = min(max(used / entitlement, 0.0), 1.0)
    reset_at = snapshot.get("resetDate")
    return ProviderWindow(
        id="copilot_chat",
        label="AI Credits / Premium requests",
        used=used,
        limit=entitlement,
        unit="requests",
        percent=percent,
        reset_at=reset_at if isinstance(reset_at, str) else None,
        metric_kind="quota",
        renewal_kind="calendar_cutoff",
        cycle_days=_month_cycle_days(_parse_utc(reset_at)),
        confidence="local_observed",
        source="Copilot CLI quotaSnapshots",
        note="saldo observado desde la última respuesta de Copilot",
    )


def collect(cfg: dict, allow_network: bool = False) -> Provider:
    activity = _daily_activity()
    official_error = None
    plan: str | None = None
    if allow_network:
        raw = _run_helper()
        plan = _parse_plan(raw)
        official = _official_windows(raw)
        if official is not None:
            return Provider(
                id="copilot",
                label="COPILOT",
                status="ok",
                plan=plan,
                windows=[*official, activity],
            )
        official_error = "sin cuota en la respuesta"
        if isinstance(raw, dict) and raw.get("error"):
            official_error = raw["error"]
        elif raw is None:
            official_error = "helper no disponible"

    snapshots = _latest_snapshot()
    window = None
    if isinstance(snapshots, dict):
        for key in ("premium_interactions", "chat"):
            candidate = snapshots.get(key)
            if isinstance(candidate, dict):
                window = _window(candidate)
                if window is not None:
                    break
    reason = "sin snapshot local de cuota"
    if window is not None:
        # Un snapshot cuyo reinicio ya paso es el saldo de un ciclo cerrado, no el de
        # hoy. El 2026-10-04 el widget mostraba 128 de 200 usadas con reinicio el 1 de
        # septiembre, mientras GitHub decia 196 libres hasta el 1 de noviembre.
        reset = _parse_utc(window.reset_at)
        if reset is not None and reset <= _utcnow():
            reason = f"el ultimo snapshot local es de un ciclo cerrado (reinicio {window.reset_at})"
            window = None
    if official_error is not None:
        reason = f"GitHub: {official_error}; {reason}"

    if window is None:
        placeholder = ProviderWindow(
            id="copilot_chat",
            label="AI Credits / Premium requests",
            used=0.0,
            limit=None,
            unit="requests",
            percent=None,
            metric_kind="quota",
            renewal_kind="unknown",
            confidence="unknown",
            source="unavailable",
            note=reason,
        )
        return Provider(
            id="copilot",
            label="COPILOT",
            status="degraded",
            windows=[placeholder, activity],
            error=reason,
        )

    return Provider(
        id="copilot",
        label="COPILOT",
        status="degraded" if official_error is not None else "ok",
        windows=[window, activity],
        error=f"GitHub: {official_error}" if official_error is not None else None,
    )
