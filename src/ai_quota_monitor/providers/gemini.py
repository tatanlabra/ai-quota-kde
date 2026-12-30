from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..paths import AGY_USAGE_CACHE_JSON, ANTIGRAVITY_DIR, GEMINI_DIR, HELPER_GEMINI
from ..schema import Provider, ProviderWindow
from ..security import atomic_write, ensure_dirs


def _run_helper() -> dict[str, Any] | None:
    if not HELPER_GEMINI.exists():
        return None
    try:
        proc = subprocess.run(
            [str(HELPER_GEMINI)],
            capture_output=True,
            text=True,
            timeout=12,
            check=False,
            env={"HOME": os.environ.get("HOME", ""), "PATH": os.environ.get("PATH", "")},
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        return json.loads(proc.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
        return None


# ── Cuota oficial de Antigravity ──────────────────────────────────────────────
#
# `agy -p "/usage"` es un comando client-side: medido el 2026-08-17 devuelve
# total_tokens=0, tarda ~6 s, y NO crea un brain/transcript nuevo (129 -> 129 dirs),
# así que no contamina el conteo local de requests que calcula helper_gemini_usage.sh.
# Aun así es una request de red, y este workspace ya se comió un HTTP 429 por recolectar
# cuota en vivo: se invoca SOLO en el camino online (`refresh --online`, timer de 5 min),
# nunca desde una delegación.
#
# Antigravity expone DOS cuotas semanales independientes, con relojes distintos:
#   gemini-weekly -> modelos de Google (Gemini Flash/Pro)
#   3p-weekly     -> modelos de terceros (Claude Opus/Sonnet, GPT-OSS)
# El bucket 3p ES Claude, pero facturado por Google en el plan de Antigravity: es una
# ventana distinta de la cuota directa de Claude, así que la etiqueta lo dice explícito
# para que no queden dos cosas llamadas "Claude" indistinguibles en el widget.
AGY_USAGE_TIMEOUT_S = 20

# Gating adaptativo de `agy -p /usage`:
# Cada invocación de `agy` levanta el runtime completo (~5-6 s, ~500 MB RSS).
# En modo online (timer cada 5 min) reutilizamos la última cuota oficial dentro de un
# TTL adaptativo según la actividad local reciente de Antigravity:
#   - activo (mtime <= 15 min): TTL = 15 min
#   - reposo (sin actividad reciente): TTL = 60 min
# `--force` o `AI_QUOTA_FORCE_AGY=1` omiten el TTL y consultan en vivo.
AGY_ACTIVE_WINDOW_S = 900
AGY_ACTIVE_TTL_S = 900
AGY_IDLE_TTL_S = 3600
AGY_LIVE_SOURCE = "agy /usage"
AGY_CACHE_SOURCE = "agy /usage (cache)"


def _now() -> float:
    return time.time()


def _force_agy_from_env() -> bool:
    return os.environ.get("AI_QUOTA_FORCE_AGY", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _latest_antigravity_activity_mtime() -> float | None:
    """Devuelve el mtime más reciente de logs/sesiones locales de Antigravity.

    Reusa las mismas rutas que `scripts/helper_gemini_usage.sh` (solo Antigravity,
    excluyendo Gemini CLI): history.json, conversations/*.json y transcript.jsonl
    bajo antigravity-cli / antigravity-ide / antigravity.
    """
    latest: float | None = None

    def _consider(path: Path) -> None:
        nonlocal latest
        try:
            st = path.stat()
        except OSError:
            return
        if latest is None or st.st_mtime > latest:
            latest = st.st_mtime

    _consider(ANTIGRAVITY_DIR / "history.json")

    conv_dir = GEMINI_DIR / "antigravity" / "conversations"
    if conv_dir.is_dir():
        for path in conv_dir.glob("*.json"):
            _consider(path)

    for root_name in ("antigravity-cli", "antigravity-ide", "antigravity"):
        base = GEMINI_DIR / root_name
        if not base.is_dir():
            continue
        for pattern in (
            "brain/*/.system_generated/logs/transcript.jsonl",
            "*/.system_generated/logs/transcript.jsonl",
        ):
            for path in base.glob(pattern):
                _consider(path)

    return latest


def _effective_agy_ttl(now: float, last_activity_mtime: float | None) -> float:
    if last_activity_mtime is not None and (now - last_activity_mtime) <= AGY_ACTIVE_WINDOW_S:
        return float(AGY_ACTIVE_TTL_S)
    return float(AGY_IDLE_TTL_S)


def _sanitize_agy_usage(usage: dict[str, Any] | None) -> dict[str, Any] | None:
    """Conserva solo metadatos de plan y buckets de cuota numéricos para la caché."""
    if not isinstance(usage, dict):
        return None
    raw_data = (usage.get("command") or {}).get("data")
    if not isinstance(raw_data, dict):
        return None

    clean_data: dict[str, Any] = {}
    for key in ("plan", "plan_type", "tier", "subscription_tier"):
        val = raw_data.get(key)
        if isinstance(val, str) and val.strip():
            clean_data[key] = val.strip()

    clean_groups: list[dict[str, Any]] = []
    for group in raw_data.get("groups") or []:
        if not isinstance(group, dict):
            continue
        clean_buckets: list[dict[str, Any]] = []
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            bid = bucket.get("id")
            rem = bucket.get("remaining_fraction")
            if (
                not isinstance(bid, str)
                or not isinstance(rem, (int, float))
                or isinstance(rem, bool)
            ):
                continue
            entry: dict[str, Any] = {
                "id": bid,
                "remaining_fraction": float(rem),
            }
            for opt_key in ("name", "window", "reset_time", "description"):
                opt_val = bucket.get(opt_key)
                if isinstance(opt_val, str) and opt_val:
                    entry[opt_key] = opt_val
            clean_buckets.append(entry)
        if clean_buckets:
            group_entry: dict[str, Any] = {"buckets": clean_buckets}
            if isinstance(group.get("name"), str) and group["name"]:
                group_entry["name"] = group["name"]
            clean_groups.append(group_entry)

    if not clean_groups:
        return None
    clean_data["groups"] = clean_groups
    return {"command": {"data": clean_data}}


def _load_agy_usage_cache() -> tuple[float, dict[str, Any]] | None:
    try:
        raw = json.loads(AGY_USAGE_CACHE_JSON.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    fetched_at = raw.get("fetched_at")
    if not isinstance(fetched_at, (int, float)) or isinstance(fetched_at, bool):
        return None
    usage = _sanitize_agy_usage(raw.get("usage"))
    if usage is None:
        return None
    return float(fetched_at), usage


def _save_agy_usage_cache(usage: dict[str, Any], fetched_at: float) -> None:
    sanitized = _sanitize_agy_usage(usage)
    if sanitized is None:
        return
    payload = json.dumps(
        {"fetched_at": float(fetched_at), "usage": sanitized},
        separators=(",", ":"),
    )
    try:
        ensure_dirs(AGY_USAGE_CACHE_JSON.parent)
        atomic_write(AGY_USAGE_CACHE_JSON, payload)
    except OSError:
        pass

# Cada grupo trae además una ventana de 5 h. La de Gemini es ventana propia para que
# su dona lea como la de Claude (5h afuera, 7d adentro); la de 3p sigue como nota de
# su ventana semanal, porque la dona solo tiene dos anillos.
_ANTIGRAVITY_BUCKETS: tuple[tuple[str, str, str, int | None], ...] = (
    ("gemini-5h", "antigravity_gemini_5h", "Antigravity Gemini (5h)", None),
    ("gemini-weekly", "antigravity_gemini_weekly", "Antigravity Gemini (7d)", 7),
    ("3p-weekly", "antigravity_claude_gpt_weekly", "Antigravity Claude/GPT (7d)", 7),
)

_ANTIGRAVITY_5H_COMPANION: dict[str, str] = {
    "3p-weekly": "3p-5h",
}


def _run_agy_usage() -> dict[str, Any] | None:
    """Lee las cuotas semanales de Antigravity. None = no consultable."""
    exe = shutil.which("agy")
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "-p", "/usage", "--output-format", "json", "--print-timeout", "15s"],
            capture_output=True,
            text=True,
            timeout=AGY_USAGE_TIMEOUT_S,
            check=False,
            env={"HOME": os.environ.get("HOME", ""), "PATH": os.environ.get("PATH", "")},
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        data = json.loads(proc.stdout)
        return data if isinstance(data, dict) else None
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError, ValueError):
        return None


def _usage_buckets(usage: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(usage, dict):
        return {}
    groups = (usage.get("command") or {}).get("data", {}).get("groups") or []
    out: dict[str, dict[str, Any]] = {}
    for group in groups:
        if not isinstance(group, dict):
            continue
        for bucket in group.get("buckets") or []:
            bucket_id = bucket.get("id") if isinstance(bucket, dict) else None
            if isinstance(bucket_id, str):
                out[bucket_id] = bucket
    return out


def _unavailable_quota_window(
    window_id: str, label: str, note: str, cycle_days: int | None = 7
) -> ProviderWindow:
    """Placeholder de cuota NO usable, para que el merge preserve el último valor bueno.

    metric_kind DEBE ser "quota", nunca "activity": collector.merge_preserving deja pasar
    las ventanas de actividad sin preservarlas (una actividad diaria vieja sería un falso
    conteo), así que una cuota marcada como actividad parpadearía a cero cada vez que
    fallara la red.
    """
    return ProviderWindow(
        id=window_id,
        label=label,
        used=0.0,
        limit=None,
        unit="percent",
        percent=None,
        reset_at=None,
        metric_kind="quota",
        renewal_kind="unknown",
        cycle_days=cycle_days,
        confidence="unknown",
        source="unavailable",
        note=note,
    )


def _usage_plan(usage: dict[str, Any] | None) -> str | None:
    if not isinstance(usage, dict):
        return None
    data = (usage.get("command") or {}).get("data")
    if not isinstance(data, dict):
        return None
    for key in ("plan", "plan_type", "tier", "subscription_tier"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _dynamic_window_id(bucket_id: str) -> str:
    slug = "".join(ch if ch.isalnum() else "_" for ch in bucket_id.lower()).strip("_")
    while "__" in slug:
        slug = slug.replace("__", "_")
    return f"antigravity_{slug or 'quota'}"


def _build_antigravity_window(
    window_id: str,
    label: str,
    bucket: dict[str, Any],
    *,
    cycle_days: int | None,
    companion: dict[str, Any] | None = None,
    source: str = AGY_LIVE_SOURCE,
) -> ProviderWindow | None:
    remaining = bucket.get("remaining_fraction") if isinstance(bucket, dict) else None
    if not isinstance(remaining, (int, float)) or isinstance(remaining, bool):
        return None
    remaining = min(max(float(remaining), 0.0), 1.0)
    used_fraction = 1.0 - remaining
    reset_at = bucket.get("reset_time")
    note_parts: list[str] = []
    comp_rem = companion.get("remaining_fraction") if isinstance(companion, dict) else None
    if isinstance(comp_rem, (int, float)) and not isinstance(comp_rem, bool):
        comp_rem_clamped = min(max(float(comp_rem), 0.0), 1.0)
        comp_free_pct = round(comp_rem_clamped * 100.0)
        comp_used_pct = round((1.0 - comp_rem_clamped) * 100.0)
        note_parts.append(f"ventana 5h: {comp_free_pct}% libre ({comp_used_pct}% usado)")
    desc = str(bucket.get("description") or "").strip()
    if desc:
        note_parts.append(desc)
    return ProviderWindow(
        id=window_id,
        label=label,
        used=round(used_fraction * 100.0, 2),
        limit=100.0,
        unit="percent",
        percent=used_fraction,
        # RFC3339 absoluto tal cual lo entrega agy: nunca recalculado desde el
        # "refreshes in N days" de la descripción, que envejece en la caché.
        reset_at=reset_at if isinstance(reset_at, str) and reset_at else None,
        metric_kind="quota",
        renewal_kind="rolling",
        cycle_days=cycle_days,
        confidence="official",
        source=source,
        note=" · ".join(note_parts),
    )


def _antigravity_quota_windows(
    usage: dict[str, Any] | None,
    unavailable_note: str,
    *,
    source: str = AGY_LIVE_SOURCE,
) -> tuple[list[ProviderWindow], list[str]]:
    """Convierte los buckets de `agy /usage` en ventanas de cuota + absent_windows.

    INVERSIÓN: `remaining_fraction` es la fracción RESTANTE; `percent` del esquema es la
    fracción USADA. Con 0.0 restante la cuota está agotada -> percent = 1.0. Sin invertir,
    el widget pintaría el grupo agotado como si estuviera intacto.

    Cuando `agy /usage` respondió con al menos un bucket válido, cualquier bucket esperado
    ausente se declara en `absent_windows` (no como placeholder `unavailable`) para evitar
    fantasmas `stale_since` tras un cambio de plan de Google, y los buckets nuevos no
    listados se exponen dinámicamente.
    """
    buckets = _usage_buckets(usage)
    windows: list[ProviderWindow] = []
    absent: list[str] = []
    known_ids = {b[0] for b in _ANTIGRAVITY_BUCKETS} | set(_ANTIGRAVITY_5H_COMPANION.values())
    has_live_buckets = any(
        isinstance(b.get("remaining_fraction"), (int, float))
        and not isinstance(b.get("remaining_fraction"), bool)
        for b in buckets.values()
    )

    for bucket_id, window_id, label, cycle_days in _ANTIGRAVITY_BUCKETS:
        bucket = buckets.get(bucket_id)
        companion_id = _ANTIGRAVITY_5H_COMPANION.get(bucket_id)
        companion = buckets.get(companion_id) if companion_id else None
        built = _build_antigravity_window(
            window_id,
            label,
            bucket or {},
            cycle_days=cycle_days,
            companion=companion,
            source=source,
        )
        if built is not None:
            windows.append(built)
        elif has_live_buckets:
            absent.append(window_id)
        else:
            windows.append(
                _unavailable_quota_window(window_id, label, unavailable_note, cycle_days)
            )

    if has_live_buckets:
        seen_window_ids = {w.id for w in windows}
        for bucket_id, bucket in buckets.items():
            if bucket_id in known_ids:
                continue
            win_id = _dynamic_window_id(bucket_id)
            if win_id in seen_window_ids:
                continue
            raw_name = str(bucket.get("name") or bucket_id).strip()
            label = f"Antigravity {raw_name}" if not raw_name.lower().startswith("antigravity") else raw_name
            cycle = 7 if ("weekly" in bucket_id.lower() or str(bucket.get("window") or "").lower() == "weekly") else None
            built = _build_antigravity_window(
                win_id, label, bucket, cycle_days=cycle, source=source
            )
            if built is not None:
                seen_window_ids.add(win_id)
                windows.append(built)

    return windows, absent


def _next_local_midnight_iso() -> str:
    now = datetime.now().astimezone()
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return nxt.isoformat()


def _observed(raw: dict[str, Any], key: str, requests: int) -> bool:
    """Distingue un cero medido de la ausencia de una fuente compatible.

    Los helpers nuevos emiten `<key>_observed`. Para una caché/helper viejo, solo
    un conteo positivo prueba observación; un cero sin evidencia queda como unknown.
    """
    value = raw.get(f"{key}_observed")
    if isinstance(value, bool):
        return value
    return requests > 0


def _fmt_tokens(value: int | float) -> str:
    n = int(value or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _resolve_agy_usage(*, force: bool = False) -> tuple[dict[str, Any] | None, str]:
    """Obtiene la cuota oficial de Antigravity respetando el TTL adaptativo.

    Retorna `(usage, source)`. Si la caché persistente sigue vigente dentro del TTL
    adaptativo (15 min con actividad reciente, 60 min en reposo) y no se pidió `--force`
    ni `AI_QUOTA_FORCE_AGY=1`, reutiliza la caché sin invocar `agy -p /usage`.
    """
    now = _now()
    force_live = force or _force_agy_from_env()
    if not force_live:
        cached = _load_agy_usage_cache()
        if cached is not None:
            fetched_at, cached_usage = cached
            ttl = _effective_agy_ttl(now, _latest_antigravity_activity_mtime())
            age = now - fetched_at
            if 0.0 <= age < ttl:
                return cached_usage, AGY_CACHE_SOURCE

    live = _run_agy_usage()
    if live is not None:
        _save_agy_usage_cache(live, now)
    return live, AGY_LIVE_SOURCE


def collect(cfg: dict, allow_network: bool = False, *, force: bool = False) -> Provider:
    raw = _run_helper()
    ok = raw is not None and "error" not in raw
    # El default es offline: la cuota externa solo se consulta cuando el llamador
    # declara el camino online (`refresh --online`), con gating TTL adaptativo.
    if allow_network:
        agy_usage, quota_source = _resolve_agy_usage(force=force)
    else:
        agy_usage, quota_source = None, AGY_LIVE_SOURCE
    plan = _usage_plan(agy_usage)
    quota_windows, absent_windows = _antigravity_quota_windows(
        agy_usage,
        "modo offline; valor previo se preserva si existe"
        if not allow_network
        else "agy /usage no consultable",
        source=quota_source,
    )
    quota_ok = any(w.confidence == "official" for w in quota_windows)

    if ok:
        agy_requests = int(raw.get("agy_requests", 0) or 0)
        cli_requests = int(raw.get("cli_requests", 0) or 0)
        agy_model_turns = int(raw.get("agy_model_turns", 0) or 0)
        agy_input_tokens = int(raw.get("agy_input_tokens", 0) or 0)
        agy_output_tokens = int(raw.get("agy_output_tokens", 0) or 0)
        agy_cache_read_tokens = int(raw.get("agy_cache_read_tokens", 0) or 0)
        agy_net_tokens = int(
            raw.get("agy_net_tokens", agy_input_tokens + agy_output_tokens) or 0
        )
        agy_subagents = int(raw.get("agy_subagents", 0) or 0)
        agy_subagent_turns = int(raw.get("agy_subagent_turns", 0) or 0)
        agy_subagent_tokens = int(raw.get("agy_subagent_tokens", 0) or 0)
        agy_active_model = str(raw.get("agy_active_model") or "").strip()
        cli_tokens = int(raw.get("cli_tokens", 0) or 0)
        agy_observed = _observed(raw, "agy", agy_requests)
        cli_observed = _observed(raw, "cli", cli_requests)
        agy_sources = int(raw.get("agy_sources", 0) or 0)
        cli_sources = int(raw.get("cli_sources", 0) or 0)
        cli_bits = ["conteo local; sin cuota oficial"]
        ccusage = raw.get("ccusage")
        if isinstance(ccusage, dict):
            status = ccusage.get("status")
            if status == "ok":
                tokens = ccusage.get("tokens")
                cost = ccusage.get("cost_usd")
                cc_bits = []
                if isinstance(tokens, (int, float)) and tokens > 0:
                    cc_bits.append(f"{int(tokens)} tokens")
                if isinstance(cost, (int, float)) and cost > 0:
                    cc_bits.append(f"USD {cost:.4f}")
                if cc_bits:
                    cli_bits.append("ccusage " + ", ".join(cc_bits))
                else:
                    cli_bits.append("ccusage ok")
            elif status and status != "not_installed":
                cli_bits.append(f"ccusage {status}")
        cutoff = _next_local_midnight_iso()
        # NO es ilimitado: Antigravity corta por cuota semanal por grupo de modelos
        # (verificado 2026-08-17, gemini-weekly al 0% con reset a 5 días). Esta ventana
        # sigue siendo un conteo local de requests; la cuota real va en las ventanas
        # `antigravity_*_weekly`, y la nota explicita turnos de modelo y tokens medidos.
        if agy_observed:
            agy_bits: list[str] = []
            if agy_net_tokens > 0 or agy_cache_read_tokens > 0:
                tok_desc = (
                    f"{_fmt_tokens(agy_net_tokens)} tok netos "
                    f"({_fmt_tokens(agy_input_tokens)} in + {_fmt_tokens(agy_output_tokens)} out)"
                )
                if agy_cache_read_tokens > 0:
                    tok_desc += f" + {_fmt_tokens(agy_cache_read_tokens)} caché"
                agy_bits.append(tok_desc)
            if agy_model_turns > 0:
                turns_desc = f"{agy_model_turns} turnos modelo"
                if agy_subagents > 0:
                    turns_desc += (
                        f" ({agy_subagents} subagentes, "
                        f"{agy_subagent_turns} turnos, {_fmt_tokens(agy_subagent_tokens)} tok)"
                    )
                agy_bits.append(turns_desc)
            if agy_active_model:
                agy_bits.append(f"modelo: {agy_active_model}")
            agy_bits.append(f"{agy_sources} fuente(s) compatible(s)")
            agy_bits.append(
                "requests locales; la cuota semanal real va en las ventanas oficiales"
            )
            agy_note = "; ".join(agy_bits)
        else:
            agy_note = "sin registro local compatible hoy"
        if cli_observed:
            if cli_tokens > 0:
                cli_bits.append(f"{_fmt_tokens(cli_tokens)} tokens locales")
            cli_bits.append(f"{cli_sources} fuente(s) compatible(s)")
        else:
            cli_bits = ["sin registro local compatible hoy"]
        windows = [
            ProviderWindow(
                id="antigravity_activity",
                label="Antigravity (hoy)",
                used=float(agy_requests),
                limit=None,
                unit="requests",
                percent=None,
                reset_at=cutoff if agy_observed else None,
                metric_kind="activity",
                renewal_kind="calendar_cutoff" if agy_observed else "unknown",
                confidence="local_observed" if agy_observed else "unknown",
                source="agy transcript logs" if agy_observed else "unavailable",
                note=agy_note,
            ),
            ProviderWindow(
                id="gemini_cli_activity",
                label="Gemini CLI (hoy)",
                used=float(cli_requests),
                limit=None,
                unit="requests",
                percent=None,
                reset_at=cutoff if cli_observed else None,
                metric_kind="activity",
                renewal_kind="calendar_cutoff" if cli_observed else "unknown",
                confidence="local_observed" if cli_observed else "unknown",
                source="gemini cli logs" if cli_observed else "unavailable",
                note="; ".join(cli_bits),
            ),
        ]
        local_ok = agy_observed or cli_observed
        return Provider(
            id="gemini",
            label="ANTIGRAVITY / GEMINI",
            status="ok" if (quota_ok or local_ok) else "degraded",
            plan=plan,
            windows=quota_windows + windows,
            error=None if (quota_ok or local_ok) else "sin registros locales compatibles",
            absent_windows=absent_windows,
        )

    reason = raw.get("error") if isinstance(raw, dict) else "helper no disponible"
    return Provider(
        id="gemini",
        label="ANTIGRAVITY / GEMINI",
        # La cuota oficial y el conteo local son fuentes independientes: que el helper
        # local falle no invalida un /usage que sí respondió.
        status="ok" if quota_ok else "degraded",
        plan=plan,
        windows=quota_windows + [
            ProviderWindow(
                id="antigravity_activity",
                label="Antigravity (hoy)",
                used=0.0,
                limit=None,
                unit="requests",
                percent=None,
                metric_kind="activity",
                renewal_kind="unknown",
                confidence="unknown",
                source="unavailable",
                note="sin actividad local consultable",
            ),
            ProviderWindow(
                id="gemini_cli_activity",
                label="Gemini CLI (hoy)",
                used=0.0,
                limit=None,
                unit="requests",
                percent=None,
                metric_kind="activity",
                renewal_kind="unknown",
                confidence="unknown",
                source="unavailable",
                note="sin actividad local consultable",
            ),
        ],
        error=None if quota_ok else f"antigravity/gemini sin datos ({reason})",
        absent_windows=absent_windows,
    )
