#!/usr/bin/env bash
# Uso diario (requests, turnos de modelo y tokens) de Gemini/Antigravity (agy).
# La cuota semanal oficial vive en `agy -p /usage` (recolectada por gemini.py en modo
# online). Este helper mide la TELEMETRÍA LOCAL de hoy desde los registros reales:
#   1) $XDG_DATA_HOME/antigravity/history.json   (.conversations[].messages[] role=user)
#   2) ~/.gemini/antigravity/conversations/*.json (mismo esquema)
#   3) ~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl
#      (ruta vigente) y el nombre histórico antigravity-ide:
#      - convierte created_at (UTC Z) a zona horaria local antes de comparar con HOY
#      - cuenta requests explícitos (source == USER_EXPLICIT)
#      - cuenta turnos de modelo (type == PLANNER_RESPONSE) y suma input_tokens,
#        output_tokens y cache_read_tokens
#   + Gemini CLI: ~/.gemini/tmp/*/chats/session-*.jsonl y ~/.gemini/history
#      (turnos con .tokens y suma de tokens locales de hoy)
# Además del conteo, informa si encontró una fuente compatible: 0 observado no es
# lo mismo que "no había registro que leer".
# Salida: JSON saneado, sin texto de conversación. Exit 0 siempre.
set -eu

HOME_ROOT="${AIQ_GEMINI_HOME_OVERRIDE:-$HOME}"
TODAY="${AIQ_GEMINI_TODAY_OVERRIDE:-$(date +%Y-%m-%d)}"
CCUSAGE_STATUS="not_installed"
CCUSAGE_TOKENS="null"
CCUSAGE_COST_USD="null"
CCUSAGE_REQUESTS="null"

emit() { printf '%s\n' "$1"; exit 0; }
command -v jq >/dev/null 2>&1 || emit '{"error":"jq_not_found"}'

collect_ccusage() {
  [ -z "${AIQ_GEMINI_HOME_OVERRIDE:-}" ] || return 0
  command -v ccusage >/dev/null 2>&1 || return 0
  local out
  out=$(ccusage gemini daily --json --offline 2>/dev/null || true)
  [ -n "$out" ] || { CCUSAGE_STATUS="failed"; return 0; }
  local parsed
  parsed=$(printf '%s' "$out" | python3 -c '
import json
import sys

today = sys.argv[1]
try:
    data = json.load(sys.stdin)
except Exception:
    raise SystemExit(1)

tokens = 0.0
cost = 0.0
requests = 0.0
seen = False

def matches_today(obj):
    for key in ("date", "day", "timestamp", "created_at", "start", "startTime"):
        value = obj.get(key)
        if isinstance(value, str) and value.startswith(today):
            return True
    return False

def walk(obj, in_today=False):
    global tokens, cost, requests, seen
    if isinstance(obj, dict):
        here = in_today or matches_today(obj)
        if here:
            seen = True
            for key, value in obj.items():
                if not isinstance(value, (int, float)):
                    continue
                lk = key.lower()
                if "token" in lk:
                    tokens += float(value)
                elif "cost" in lk:
                    cost += float(value)
                elif "request" in lk or "message" in lk:
                    requests += float(value)
        for value in obj.values():
            walk(value, here)
    elif isinstance(obj, list):
        for value in obj:
            walk(value, in_today)

walk(data)
if not seen:
    print("empty null null null")
else:
    req = str(int(requests)) if requests > 0 else "null"
    print(f"ok {int(tokens)} {cost:.6f} {req}")
' "$TODAY" 2>/dev/null || true)
  if [ -z "$parsed" ]; then
    CCUSAGE_STATUS="parse_failed"
    return 0
  fi
  set -- $parsed
  CCUSAGE_STATUS="$1"
  CCUSAGE_TOKENS="$2"
  CCUSAGE_COST_USD="$3"
  CCUSAGE_REQUESTS="$4"
}

collect_ccusage

# Recolección unificada en Python con conversión explícita de timestamps UTC -> zona local
# para evitar perder actividad vespertina (p.ej. >21:00 America/Santiago cuando UTC ya cambió
# de fecha) y extraer tokens exactos de PLANNER_RESPONSE en antigravity-cli / antigravity-ide.
python3 - "$HOME_ROOT" "$TODAY" "$CCUSAGE_STATUS" "$CCUSAGE_TOKENS" "$CCUSAGE_COST_USD" "$CCUSAGE_REQUESTS" <<'PY'
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

home_root = Path(sys.argv[1])
today_str = sys.argv[2]
cc_status = sys.argv[3]
cc_tokens_raw = sys.argv[4]
cc_cost_raw = sys.argv[5]
cc_req_raw = sys.argv[6]

tz_override = os.environ.get("AIQ_GEMINI_TZ_OFFSET_HOURS")
if tz_override is not None and tz_override != "":
    local_tz = timezone(timedelta(hours=float(tz_override)))
else:
    local_tz = datetime.now().astimezone().tzinfo or timezone.utc


def is_local_today(ts_val: object) -> bool:
    if not isinstance(ts_val, str) or not ts_val:
        return False
    raw = ts_val.strip()
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is not None:
            dt = dt.astimezone(local_tz)
        return dt.strftime("%Y-%m-%d") == today_str
    except Exception:
        return raw.startswith(today_str)


agy_requests = 0
agy_model_turns = 0
agy_input_tokens = 0
agy_output_tokens = 0
agy_cache_read_tokens = 0
agy_subagents = 0
agy_subagent_turns = 0
agy_subagent_tokens = 0
agy_active_model: str | None = None
agy_active_model_ts: str = ""
agy_observed = False
agy_sources = 0

MODEL_CHANGE_RE = re.compile(
    r"changed setting `Model Selection` from [A-Za-z0-9][^\n]*? to ([A-Za-z0-9][^\n.<\"'`]*)"
)

cli_requests = 0
cli_tokens = 0
cli_observed = False
cli_sources = 0


def scan_history_json(path: Path) -> None:
    global agy_requests, agy_observed, agy_sources
    if not path.is_file():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return
    if not isinstance(data, dict):
        return
    count = 0
    for conv in data.get("conversations") or []:
        if not isinstance(conv, dict):
            continue
        for msg in conv.get("messages") or []:
            if not isinstance(msg, dict):
                continue
            if msg.get("role") in ("user", "USER"):
                ts = msg.get("timestamp") or msg.get("created_at") or ""
                if is_local_today(ts):
                    count += 1
    if count > 0:
        agy_observed = True
        agy_sources += 1
        agy_requests += count


xdg_data = Path(os.environ.get("XDG_DATA_HOME") or (home_root / ".local" / "share"))
scan_history_json(xdg_data / "antigravity" / "history.json")

conv_dir = home_root / ".gemini" / "antigravity" / "conversations"
if conv_dir.is_dir():
    for f in sorted(conv_dir.glob("*.json")):
        scan_history_json(f)

for root_name in ("antigravity-cli", "antigravity-ide", "antigravity"):
    base = home_root / ".gemini" / root_name
    if not base.is_dir():
        continue
    candidates = set(base.glob("brain/*/.system_generated/logs/transcript.jsonl"))
    candidates.update(base.glob("*/.system_generated/logs/transcript.jsonl"))
    for tf in sorted(candidates):
        if not tf.is_file():
            continue
        if not os.environ.get("AIQ_GEMINI_TODAY_OVERRIDE"):
            try:
                mtime_dt = datetime.fromtimestamp(tf.stat().st_mtime, tz=local_tz)
                cutoff_day = (datetime.now(tz=local_tz) - timedelta(days=1)).strftime("%Y-%m-%d")
                if mtime_dt.strftime("%Y-%m-%d") < cutoff_day:
                    continue
            except Exception:
                pass
        file_today_entries = 0
        file_user_reqs = 0
        file_model_turns = 0
        file_in = 0
        file_out = 0
        file_cache = 0
        file_is_subagent = False
        try:
            with tf.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if obj.get("step_index") == 0 and obj.get("source") == "SYSTEM":
                        file_is_subagent = True
                    created_at = obj.get("created_at")
                    if not is_local_today(created_at):
                        continue
                    file_today_entries += 1
                    content_str = obj.get("content")
                    if isinstance(content_str, str) and "Model Selection" in content_str:
                        m = MODEL_CHANGE_RE.search(content_str)
                        if m:
                            ts_s = str(created_at or "")
                            if ts_s >= agy_active_model_ts:
                                agy_active_model_ts = ts_s
                                agy_active_model = m.group(1).strip()
                    if obj.get("source") == "USER_EXPLICIT":
                        file_user_reqs += 1
                    if obj.get("type") == "PLANNER_RESPONSE":
                        file_model_turns += 1
                        inp = obj.get("input_tokens")
                        outp = obj.get("output_tokens")
                        cachep = obj.get("cache_read_tokens")
                        if isinstance(inp, (int, float)) and not isinstance(inp, bool):
                            file_in += int(inp)
                        if isinstance(outp, (int, float)) and not isinstance(outp, bool):
                            file_out += int(outp)
                        if isinstance(cachep, (int, float)) and not isinstance(cachep, bool):
                            file_cache += int(cachep)
        except Exception:
            continue
        if file_today_entries > 0:
            agy_observed = True
            agy_sources += 1
            agy_requests += file_user_reqs
            agy_model_turns += file_model_turns
            agy_input_tokens += file_in
            agy_output_tokens += file_out
            agy_cache_read_tokens += file_cache
            if file_is_subagent:
                agy_subagents += 1
                agy_subagent_turns += file_model_turns
                agy_subagent_tokens += file_in + file_out


def scan_cli_jsonl(sf: Path) -> None:
    global cli_requests, cli_tokens, cli_observed, cli_sources
    if not sf.is_file():
        return
    try:
        mtime_dt = datetime.fromtimestamp(sf.stat().st_mtime, tz=local_tz)
        if mtime_dt.strftime("%Y-%m-%d") < today_str:
            return
    except Exception:
        return
    valid_obj = False
    turns = 0
    toks = 0
    try:
        with sf.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                valid_obj = True
                t_obj = obj.get("tokens")
                if isinstance(t_obj, dict) and t_obj.get("total") is not None:
                    ts = obj.get("timestamp") or obj.get("created_at")
                    if ts is not None and not is_local_today(ts):
                        continue
                    turns += 1
                    tot = t_obj.get("total")
                    if isinstance(tot, (int, float)) and not isinstance(tot, bool):
                        toks += int(tot)
    except Exception:
        return
    if valid_obj:
        cli_observed = True
        cli_sources += 1
        cli_requests += turns
        cli_tokens += toks


tmp_dir = home_root / ".gemini" / "tmp"
if tmp_dir.is_dir():
    for sf in sorted(tmp_dir.rglob("session-*.jsonl")):
        if "chats" in sf.parts:
            scan_cli_jsonl(sf)

hist_dir = home_root / ".gemini" / "history"
if hist_dir.is_dir():
    for sf in sorted(hist_dir.rglob("*.jsonl")):
        scan_cli_jsonl(sf)


def parse_opt_num(val: str, as_int: bool = False):
    if val in ("null", "", None):
        return None
    try:
        return int(float(val)) if as_int else float(val)
    except Exception:
        return None


cc_tokens = parse_opt_num(cc_tokens_raw, as_int=True)
cc_cost = parse_opt_num(cc_cost_raw, as_int=False)
cc_requests = parse_opt_num(cc_req_raw, as_int=True)

total_requests = agy_requests + cli_requests
if isinstance(cc_requests, int) and cc_requests > total_requests:
    total_requests = cc_requests

agy_net_tokens = agy_input_tokens + agy_output_tokens
agy_total_tokens = agy_net_tokens + agy_cache_read_tokens

payload = {
    "source": "gemini-logs+ccusage",
    "day": today_str,
    "requests_today": total_requests,
    "agy_requests": agy_requests,
    "agy_model_turns": agy_model_turns,
    "agy_input_tokens": agy_input_tokens,
    "agy_output_tokens": agy_output_tokens,
    "agy_cache_read_tokens": agy_cache_read_tokens,
    "agy_net_tokens": agy_net_tokens,
    "agy_total_tokens": agy_total_tokens,
    "agy_subagents": agy_subagents,
    "agy_subagent_turns": agy_subagent_turns,
    "agy_subagent_tokens": agy_subagent_tokens,
    "agy_active_model": agy_active_model,
    "cli_requests": cli_requests,
    "cli_tokens": cli_tokens,
    "agy_observed": bool(agy_observed),
    "cli_observed": bool(cli_observed),
    "agy_sources": agy_sources,
    "cli_sources": cli_sources,
    "ccusage": {
        "status": cc_status,
        "tokens": cc_tokens,
        "cost_usd": cc_cost,
        "requests": cc_requests,
    },
}
print(json.dumps(payload, separators=(",", ":")))
PY
