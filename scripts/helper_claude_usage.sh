#!/usr/bin/env bash
# Lee accessToken de .credentials.json y llama api.anthropic.com/api/oauth/usage.
# Adjunta además el bloque activo de `ccusage` (uso local de Claude Code) como fuente
# resiliente: si el token OAuth expira o la API falla, el conteo local sobrevive.
# Salida: JSON con {five_hour, seven_day, extra_usage?, ccusage?, credentials,
# login_expires_at?} — sin credenciales.
# Este script es el único que toca los archivos de credenciales de Claude.
set -euo pipefail

CACHE="$HOME/.cache/ai-quota-monitor"
# Cloudflare delante de platform.claude.com/v1/oauth/token responde 429 sin retry-after
# al User-Agent por defecto de curl (medido el 2026-11-27). Un User-Agent propio pasa al origen.
USER_AGENT="ai-quota-monitor/0.1"
# Login propio del widget, como el del widget iOS (`CLAUDE_CONFIG_DIR=<dir> claude auth
# login --claudeai`). Con él, el helper renueva su token sin depender de que Claude Code
# se use en este equipo: del 2026-10-04 al 2026-10-10 el widget quedó 6 días sin dato
# porque el token de Claude Code venció y nadie lo renovó. El de Claude Code no se renueva
# aquí: rotar un refresh token invalida la copia del otro dueño. Vive bajo
# ~/.config/ai-quota-monitor porque es lo que la unidad declara escribible (ReadWritePaths).
OWN_DIR="$HOME/.config/ai-quota-monitor/claude-login"
if [[ -f "$OWN_DIR/.credentials.json" ]]; then
  CREDS="$OWN_DIR/.credentials.json"; OWN=1; KIND=widget
  # La espera es del token que recibió el 429, así que cada login lleva la suya.
  BACKOFF="$CACHE/claude-login-backoff"
else
  CREDS="$HOME/.claude/.credentials.json"; OWN=0; KIND=claude_code
  # Epoch hasta el que el endpoint pidió esperar. Cada 429 trae retry-after de ~1 h
  # (medido el 2026-10-03: 3153 s) y consultar antes solo gasta la cuota del token.
  BACKOFF="$CACHE/claude-oauth-backoff"
fi

_write_backoff() {
  [[ -d "$CACHE" ]] || return 0
  local tmp
  tmp=$(mktemp "$CACHE/.${BACKOFF##*/}.XXXXXX") || return 0
  printf '%s\n' "$1" > "$tmp" && mv -f "$tmp" "$BACKOFF" || rm -f "$tmp"
}

# 429 del endpoint de uso o del de renovación. retry-after puede venir vacío o como
# fecha HTTP: entonces 1 h, acotado a [60 s, 6 h].
_rate_limited() {
  local ra="$1"
  [[ "$ra" =~ ^[0-9]+$ ]] || ra=3600
  if (( ra < 60 )); then ra=60; fi
  if (( ra > 21600 )); then ra=21600; fi
  UNTIL=$(( NOW + ra ))
  _write_backoff "$UNTIL"
  OAUTH="{\"error\":\"rate_limited\",\"retry_after_until\":$UNTIL}"
}

# Imprime una línea de cinco campos: «TOKEN <token> - <vence_login> <plan>», «ERR <código>
# <retry_after> <vence_login> <plan>» o, con $1=0, «NONE - - <vence_login> <plan>» sin tocar la red.
# Con el login de Claude Code un token vencido es token_expired: solo Claude Code lo renueva.
# Con el login propio, renueva y guarda antes de devolver el token nuevo.
_read_token() {
  python3 - "$CREDS" "$OWN" "$1" "$USER_AGENT" <<'PY'
import fcntl, json, os, re, subprocess, sys, tempfile, time

# Ruta, client_id (público, el de Claude Code: es el que emite el login) y cuerpo medidos
# en el binario de Claude Code 2.1.289 (activos/ai_quota_widget_ios/AGENTS.md).
TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
AHEAD = 300  # renovar 5 min antes de que venza
PLAN_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

path, own, need, user_agent = sys.argv[1], sys.argv[2] == "1", sys.argv[3] == "1", sys.argv[4]
login_exp = None
plan_name = None


def say(kind, value=None, ra=None):
    print(" ".join("-" if v in (None, "") else str(v) for v in (kind, value, ra, login_exp, plan_name)), end="")
    sys.exit(0)


def secs(v):
    return v / 1000 if v > 1e12 else v


def load():
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return data, data["claudeAiOauth"]


def extract_plan(o):
    raw_sub = o.get("subscriptionType")
    if isinstance(raw_sub, str):
        cleaned = raw_sub.strip()
        if PLAN_RE.fullmatch(cleaned):
            return cleaned
    return None


def fresh(o):
    tok, exp = o.get("accessToken"), o.get("expiresAt")
    if tok and isinstance(exp, (int, float)) and time.time() < secs(exp) - AHEAD:
        return tok
    return None


try:
    data, o = load()
except Exception:
    say("ERR", "empty_token")

plan_name = extract_plan(o)
if own and isinstance(o.get("refreshTokenExpiresAt"), (int, float)):
    login_exp = int(secs(o["refreshTokenExpiresAt"]))
if not need:
    say("NONE")

if not own:
    exp = o.get("expiresAt")
    if isinstance(exp, (int, float)) and time.time() >= secs(exp) - 60:
        say("ERR", "token_expired")
    if not o.get("accessToken"):
        say("ERR", "empty_token")
    say("TOKEN", o["accessToken"])

if fresh(o):
    say("TOKEN", fresh(o))

# Un solo renovador a la vez: dos renovaciones con el mismo refresh token pueden dejar
# guardado el que el servidor ya invalidó. Tras esperar el turno, otro pudo haberlo hecho.
try:
    lock = os.open(os.path.join(os.path.dirname(path), ".refresh.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    data, o = load()
except Exception:
    say("ERR", "refresh_failed")
if fresh(o):
    say("TOKEN", fresh(o))
old_rt = o.get("refreshToken")
if not old_rt:
    say("ERR", "login_expired")

# El temporal se crea antes de pedir la renovación: si el directorio no admite escritura,
# se falla sin haber rotado nada en el servidor.
cdir = os.path.dirname(path)
try:
    fd, tmp = tempfile.mkstemp(dir=cdir, prefix=".credentials.", suffix=".tmp")
except OSError:
    say("ERR", "refresh_failed")


def drop_tmp_and_say(*args):
    try:
        os.close(fd)
        os.unlink(tmp)
    except OSError:
        pass
    say(*args)


body = {"grant_type": "refresh_token", "refresh_token": old_rt, "client_id": CLIENT_ID}
if isinstance(o.get("scopes"), list) and o["scopes"]:
    body["scope"] = " ".join(map(str, o["scopes"]))
try:
    # El cuerpo va por stdin: el refresh token nunca aparece en la línea de comandos.
    resp = subprocess.run(
        ["curl", "-q", "--silent", "--max-time", "6", "-X", "POST", TOKEN_URL,
         "-H", "Content-Type: application/json", "-H", "Accept: application/json",
         "-H", f"User-Agent: {user_agent}",
         "--data-binary", "@-", "-w", "\n%{http_code} %header{retry-after}"],
        input=json.dumps(body), capture_output=True, text=True, timeout=10,
    ).stdout
except Exception:
    resp = ""
text, _, tail = resp.rpartition("\n")
code, _, ra = tail.partition(" ")

try:
    r = json.loads(text)
except ValueError:
    r = None
if code == "429":
    drop_tmp_and_say("ERR", "rate_limited", ra.strip())
# RFC 6749 §5.2: un refresh token vencido o revocado es invalid_grant. Cualquier otro
# rechazo (scope, client, cuerpo) no prueba que haya que repetir el login.
if code in ("400", "401") and isinstance(r, dict) and r.get("error") == "invalid_grant":
    drop_tmp_and_say("ERR", "login_expired")
if code != "200" or not isinstance(r, dict) or not r.get("access_token"):
    drop_tmp_and_say("ERR", "refresh_failed")

now_ms = int(time.time() * 1000)
o["accessToken"] = r["access_token"]
if r.get("refresh_token"):
    o["refreshToken"] = r["refresh_token"]
if isinstance(r.get("expires_in"), (int, float)):
    o["expiresAt"] = now_ms + int(r["expires_in"] * 1000)
if isinstance(r.get("refresh_token_expires_in"), (int, float)):
    o["refreshTokenExpiresAt"] = now_ms + int(r["refresh_token_expires_in"] * 1000)
elif r.get("refresh_token") and r["refresh_token"] != old_rt:
    # Un refresh token nuevo trae su propia vida: la fecha del anterior ya no vale.
    o.pop("refreshTokenExpiresAt", None)
if isinstance(r.get("scope"), str) and r["scope"].split():
    o["scopes"] = r["scope"].split()

# Se guarda antes de usar el token: si algo muere después, el refresh token rotado ya
# quedó en disco. mkstemp crea 0600 en el mismo directorio, así que el rename es atómico.
# Si falla aquí, el servidor ya rotó el refresh token: el temporal se conserva, porque es
# la única copia del nuevo.
try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
except Exception:
    say("ERR", "refresh_failed")
try:
    # El rename ya está hecho; esto solo lo vuelve durable ante un corte de luz.
    dfd = os.open(cdir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
except OSError:
    pass
rte = o.get("refreshTokenExpiresAt")
login_exp = int(secs(rte)) if isinstance(rte, (int, float)) else None
say("TOKEN", o["accessToken"])
PY
}

NOW=$(date +%s)
UNTIL=0
if [[ -r "$BACKOFF" ]]; then read -r UNTIL < "$BACKOFF" || true; fi
[[ "$UNTIL" =~ ^[0-9]+$ ]] || UNTIL=0

# ── OAuth usage (porcentaje oficial 5h/7d) ──────────────────────────────────
OAUTH='{"error":"credentials_not_found"}'
LOGIN_EXP=-
PLAN_NAME=-
if [[ "${AIQ_CLAUDE_SKIP_OAUTH:-}" == "1" ]] || (( NOW < UNTIL )); then
  if [[ "${AIQ_CLAUDE_SKIP_OAUTH:-}" == "1" ]]; then
    # El colector ya tiene el % fresco de la statusline de Claude Code: sin red.
    OAUTH='{"error":"skipped"}'
  else
    OAUTH="{\"error\":\"rate_limited\",\"retry_after_until\":$UNTIL}"
  fi
  if [[ -f "$CREDS" ]]; then
    set -f; F=($(_read_token 0 2>/dev/null || true)); set +f
    LOGIN_EXP="${F[3]:--}"
    PLAN_NAME="${F[4]:--}"
  fi
elif [[ -f "$CREDS" ]]; then
  # Sin here-strings: bash puede respaldarlos en un archivo temporal, y aquí va el token.
  set -f; F=($(_read_token 1 2>/dev/null || true)); set +f
  STATE="${F[0]:-ERR}"; VALUE="${F[1]:-empty_token}"; LOGIN_EXP="${F[3]:--}"; PLAN_NAME="${F[4]:--}"
  if [[ "$STATE" == "TOKEN" ]]; then
    # Capturamos cuerpo + código HTTP para distinguir 429 (rate limit) de 401/403
    # (token rechazado) y de fallos de red. La usage endpoint limita agresivamente.
    # La cabecera con el token entra por stdin (-H @-), no por la línea de comandos.
    # -q primero: sin ~/.curlrc, que podría trazar o reenviar la petición con el token.
    RESP=$(printf 'Authorization: Bearer %s\n' "$VALUE" | curl -q --silent --max-time 6 \
      -w $'\n%{http_code} %header{retry-after}' \
      "https://api.anthropic.com/api/oauth/usage" \
      -H @- \
      -H "Content-Type: application/json" \
      -H "User-Agent: $USER_AGENT" \
      2>/dev/null) || RESP=$'\n000 '
    TAIL="${RESP##*$'\n'}"
    BODY="${RESP%$'\n'*}"
    CODE="${TAIL%% *}"
    case "$CODE" in
      200) OAUTH="$BODY"; rm -f "$BACKOFF" ;;
      429) _rate_limited "${TAIL#* }" ;;
      401|403) OAUTH='{"error":"token_rejected"}' ;;
      *)   OAUTH='{"error":"api_request_failed"}' ;;
    esac
  elif [[ "$VALUE" == "rate_limited" ]]; then
    _rate_limited "${F[2]:--}"
  elif [[ "$VALUE" =~ ^[a-z_]+$ ]]; then
    OAUTH="{\"error\":\"$VALUE\"}"
  else
    OAUTH='{"error":"empty_token"}'
  fi
  unset VALUE F
fi

# ── ccusage (uso local de Claude Code, siempre disponible offline) ──────────
CCUSAGE='null'
if command -v ccusage >/dev/null 2>&1; then
  CCUSAGE=$(timeout 10 ccusage blocks --json 2>/dev/null || echo 'null')
fi

# ── Fusión: OAuth + bloque activo de ccusage ────────────────────────────────
OAUTH_JSON="$OAUTH" CCUSAGE_JSON="$CCUSAGE" CRED_KIND="$KIND" LOGIN_EXP="$LOGIN_EXP" PLAN_NAME="$PLAN_NAME" python3 <<'PY'
import json, os, re

def _load(s):
    try:
        return json.loads(s)
    except Exception:
        return None

oauth = _load(os.environ.get("OAUTH_JSON", ""))
out = oauth if isinstance(oauth, dict) else {"error": "oauth_invalid"}
# De qué login salió el dato (widget = el propio, que el helper renueva) y cuándo vence
# ese login: Anthropic lo corta a los ~30 días aunque se renueve.
out["credentials"] = os.environ.get("CRED_KIND", "claude_code")
if os.environ.get("LOGIN_EXP", "").isdigit():
    out["login_expires_at"] = int(os.environ["LOGIN_EXP"])
raw_plan = os.environ.get("PLAN_NAME", "").strip()
if raw_plan and raw_plan != "-" and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", raw_plan):
    out["plan"] = raw_plan

cc = _load(os.environ.get("CCUSAGE_JSON", "null"))
if isinstance(cc, dict):
    blocks = cc.get("blocks") or []
    active = next((b for b in blocks if isinstance(b, dict) and b.get("isActive")), None)
    if active:
        tc = active.get("tokenCounts") or {}
        total = active.get("totalTokens")
        if total is None:
            total = sum(v for v in tc.values() if isinstance(v, (int, float)))
        proj = active.get("projection") or {}
        br = active.get("burnRate") or {}
        out["ccusage"] = {
            "total_tokens": total,
            "cost_usd": active.get("costUSD"),
            "reset_at": active.get("endTime"),
            "burn_per_min": br.get("tokensPerMinute"),
            "projection_cost": proj.get("totalCost"),
            "models": active.get("models") or [],
        }

print(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
PY
