"""El helper de Claude respeta el retry-after del endpoint de uso y renueva su login propio.

El endpoint limita por token y cada 429 trae retry-after de ~1 h (medido el 2026-10-03:
3153 s). Consultar antes solo gasta la cuota. Sin red: `curl` y `ccusage` son falsos,
cada invocación de `curl` queda anotada (uso o renovación) y su stdin se guarda para
comprobar qué token viajó.
"""
from __future__ import annotations

import json
import stat
import subprocess
import time
from pathlib import Path

import pytest

HELPER = Path(__file__).resolve().parents[1] / "scripts" / "helper_claude_usage.sh"

FAKE_CURL = """#!/bin/sh
echo "$*" | tr '\\n' ' ' >> "$CURL_DIR/args.log"; echo >> "$CURL_DIR/args.log"
case "$*" in
  *oauth/token*)
    echo refresh >> "$CURL_LOG"; cat > "$CURL_DIR/refresh.in"
    sleep "${FAKE_REFRESH_SLEEP:-0}"
    printf '%s\\n%s' "$FAKE_REFRESH_BODY" "$FAKE_REFRESH_TAIL" ;;
  *)
    echo usage >> "$CURL_LOG"; cat > "$CURL_DIR/usage.in"
    printf '%s\\n%s' "$FAKE_BODY" "$FAKE_TAIL" ;;
esac
"""

USAGE_OK = '{"five_hour":{"utilization":5.0,"resets_at":"2026-10-03T18:30:00Z"}}'
DAY_MS = 86_400_000


def _creds(access, expires_ms, refresh=None, refresh_exp_ms=None):
    oauth = {"accessToken": access, "expiresAt": expires_ms, "scopes": ["user:inference", "user:profile"]}
    if refresh:
        oauth["refreshToken"] = refresh
    if refresh_exp_ms:
        oauth["refreshTokenExpiresAt"] = refresh_exp_ms
    return json.dumps({"claudeAiOauth": oauth})


@pytest.fixture
def sandbox(tmp_path):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    cache = home / ".cache" / "ai-quota-monitor"
    cache.mkdir(parents=True)
    expires = int((time.time() + 3600) * 1000)
    (home / ".claude" / ".credentials.json").write_text(_creds("token-falso-de-prueba", expires))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("curl", FAKE_CURL), ("ccusage", "#!/bin/sh\necho null\n")):
        f = bindir / name
        f.write_text(body)
        f.chmod(0o755)
    log = tmp_path / "curl.log"
    log.touch()
    return {"home": home, "cache": cache, "bin": bindir, "log": log, "dir": tmp_path}


@pytest.fixture
def own_login(sandbox):
    """Login propio del widget, como lo deja `CLAUDE_CONFIG_DIR=<dir> claude auth login`."""
    d = sandbox["home"] / ".config" / "ai-quota-monitor" / "claude-login"
    d.mkdir(parents=True)
    creds = d / ".credentials.json"
    now_ms = int(time.time() * 1000)
    creds.write_text(_creds("acceso-widget-viejo", now_ms + 3_600_000, "refresco-widget-viejo", now_ms + 20 * DAY_MS))
    creds.chmod(0o600)
    sandbox["own"] = creds
    return sandbox


def _expire(creds):
    data = json.loads(creds.read_text())
    data["claudeAiOauth"]["expiresAt"] = int((time.time() - 10) * 1000)
    creds.write_text(json.dumps(data))


def _env(sb, body, tail, extra_env=None, refresh_body="", refresh_tail="000 "):
    return {
        "HOME": str(sb["home"]),
        "PATH": f"{sb['bin']}:/usr/bin:/bin",
        "CURL_LOG": str(sb["log"]),
        "CURL_DIR": str(sb["dir"]),
        "FAKE_BODY": body,
        "FAKE_TAIL": tail,
        "FAKE_REFRESH_BODY": refresh_body,
        "FAKE_REFRESH_TAIL": refresh_tail,
        **(extra_env or {}),
    }


def _run(sb, *args, **kwargs):
    proc = subprocess.run([str(HELPER)], capture_output=True, text=True, env=_env(sb, *args, **kwargs),
                          timeout=30, check=True)
    sb["stderr"] = proc.stderr
    return json.loads(proc.stdout)


def _curl_calls(sb, kind=None):
    calls = sb["log"].read_text().splitlines()
    return len([c for c in calls if kind in (None, c)])


def test_429_saves_retry_after_and_next_run_does_not_call_curl(sandbox):
    """falsified_by: 2026-10-03, quitando la rama `NOW < UNTIL` curl se llama dos veces."""
    before = int(time.time())
    out = _run(sandbox, '{"error":{"type":"rate_limit_error"}}', "429 120")
    assert out["error"] == "rate_limited"
    assert before + 120 <= out["retry_after_until"] <= int(time.time()) + 120
    backoff = sandbox["cache"] / "claude-oauth-backoff"
    assert stat.S_IMODE(backoff.stat().st_mode) == 0o600
    assert _curl_calls(sandbox) == 1

    again = _run(sandbox, "{}", "200 ")
    assert again == {"error": "rate_limited", "retry_after_until": out["retry_after_until"],
                     "credentials": "claude_code"}
    assert _curl_calls(sandbox) == 1
    assert not [p for p in sandbox["cache"].iterdir() if p.name.startswith(".claude-oauth-backoff.")]


def test_missing_retry_after_waits_one_hour(sandbox):
    before = int(time.time())
    out = _run(sandbox, "{}", "429 ")
    assert before + 3600 <= out["retry_after_until"] <= int(time.time()) + 3600


def test_expired_backoff_calls_again_and_200_clears_it(sandbox):
    backoff = sandbox["cache"] / "claude-oauth-backoff"
    backoff.write_text(f"{int(time.time()) - 5}\n")
    out = _run(sandbox, USAGE_OK, "200 ")
    assert out["five_hour"]["utilization"] == 5.0
    assert _curl_calls(sandbox) == 1
    assert not backoff.exists()


def test_skip_flag_never_calls_curl(sandbox):
    out = _run(sandbox, "{}", "200 ", {"AIQ_CLAUDE_SKIP_OAUTH": "1"})
    assert out == {"error": "skipped", "credentials": "claude_code"}
    assert _curl_calls(sandbox) == 0


def test_helper_does_not_leak_the_token(sandbox):
    out = _run(sandbox, '{"error":{"type":"rate_limit_error"}}', "429 60")
    assert "token-falso-de-prueba" not in json.dumps(out)
    assert "token-falso-de-prueba" not in (sandbox["cache"] / "claude-oauth-backoff").read_text()


def test_claude_code_token_is_never_refreshed(sandbox):
    """Rotar el refresh token de Claude Code lo dejaría sin sesión: vencido, solo se avisa."""
    _expire(sandbox["home"] / ".claude" / ".credentials.json")
    out = _run(sandbox, USAGE_OK, "200 ")
    assert out["error"] == "token_expired"
    assert _curl_calls(sandbox) == 0


def test_own_login_wins_and_has_its_own_backoff(own_login):
    """La espera del token de Claude Code no frena al login propio: cada token tiene su cuota.
    falsified_by: 2026-10-10, con BACKOFF común el login propio no llamaba al endpoint."""
    (own_login["cache"] / "claude-oauth-backoff").write_text(f"{int(time.time()) + 3000}\n")
    out = _run(own_login, USAGE_OK, "200 ")
    assert out["five_hour"]["utilization"] == 5.0
    assert out["credentials"] == "widget"
    assert _curl_calls(own_login, "refresh") == 0
    sent = (own_login["dir"] / "usage.in").read_text()
    assert "acceso-widget-viejo" in sent and "token-falso-de-prueba" not in sent


def test_expired_own_token_is_refreshed_saved_and_used(own_login):
    """falsified_by: 2026-10-10, sin os.replace el archivo conservaba el token viejo."""
    _expire(own_login["own"])
    refreshed = json.dumps({"access_token": "acceso-widget-nuevo", "refresh_token": "refresco-widget-nuevo",
                            "expires_in": 28800, "refresh_token_expires_in": 2_592_000,
                            "scope": "user:inference user:profile"})
    before_ms = int(time.time() * 1000)
    out = _run(own_login, USAGE_OK, "200 ", refresh_body=refreshed, refresh_tail="200 ")

    assert out["five_hour"]["utilization"] == 5.0
    assert _curl_calls(own_login, "refresh") == 1
    req = json.loads((own_login["dir"] / "refresh.in").read_text())
    assert req["grant_type"] == "refresh_token"
    assert req["refresh_token"] == "refresco-widget-viejo"
    assert req["client_id"] == "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
    assert req["scope"] == "user:inference user:profile"
    assert "acceso-widget-nuevo" in (own_login["dir"] / "usage.in").read_text()

    saved = json.loads(own_login["own"].read_text())["claudeAiOauth"]
    assert saved["accessToken"] == "acceso-widget-nuevo"
    assert saved["refreshToken"] == "refresco-widget-nuevo"
    assert before_ms + 28_800_000 <= saved["expiresAt"] <= int(time.time() * 1000) + 28_800_000
    assert out["login_expires_at"] == saved["refreshTokenExpiresAt"] // 1000
    assert stat.S_IMODE(own_login["own"].stat().st_mode) == 0o600
    assert not [p for p in own_login["own"].parent.iterdir() if p.name.endswith(".tmp")]

    for secret in ("acceso-widget", "refresco-widget"):
        assert secret not in json.dumps(out)


def test_refresh_without_new_refresh_token_keeps_the_old_one(own_login):
    _expire(own_login["own"])
    out = _run(own_login, USAGE_OK, "200 ",
               refresh_body='{"access_token":"acceso-widget-nuevo","expires_in":28800}', refresh_tail="200 ")
    saved = json.loads(own_login["own"].read_text())["claudeAiOauth"]
    assert out["five_hour"]["utilization"] == 5.0
    assert saved["refreshToken"] == "refresco-widget-viejo"
    assert "refreshTokenExpiresAt" in saved


def test_rejected_refresh_reports_expired_login_and_keeps_the_file(own_login):
    _expire(own_login["own"])
    before = own_login["own"].read_text()
    out = _run(own_login, USAGE_OK, "200 ", refresh_body='{"error":"invalid_grant"}', refresh_tail="400 ")
    assert out["error"] == "login_expired"
    assert out["credentials"] == "widget"
    assert _curl_calls(own_login, "usage") == 0
    assert own_login["own"].read_text() == before


def test_rate_limited_refresh_waits_like_the_endpoint(own_login):
    _expire(own_login["own"])
    before = int(time.time())
    out = _run(own_login, USAGE_OK, "200 ", refresh_body="{}", refresh_tail="429 900")
    assert out["error"] == "rate_limited"
    assert before + 900 <= out["retry_after_until"] <= int(time.time()) + 900
    assert (own_login["cache"] / "claude-login-backoff").exists()
    assert not (own_login["cache"] / "claude-oauth-backoff").exists()
    assert _curl_calls(own_login, "usage") == 0


def test_skip_still_reports_when_the_own_login_expires(own_login):
    """Sin red, el colector igual sabe cuándo vence el login para avisar antes."""
    out = _run(own_login, "{}", "200 ", {"AIQ_CLAUDE_SKIP_OAUTH": "1"})
    assert out["error"] == "skipped"
    saved = json.loads(own_login["own"].read_text())["claudeAiOauth"]
    assert out["login_expires_at"] == saved["refreshTokenExpiresAt"] // 1000
    assert _curl_calls(own_login) == 0


REFRESHED = json.dumps({"access_token": "acceso-widget-nuevo", "refresh_token": "refresco-widget-nuevo",
                        "expires_in": 28800, "refresh_token_expires_in": 2_592_000})


def test_secrets_never_reach_curl_args_or_stderr_and_curlrc_is_ignored(own_login):
    """falsified_by: 2026-10-10, sin -q como primer argumento el test queda rojo."""
    _expire(own_login["own"])
    _run(own_login, USAGE_OK, "200 ", refresh_body=REFRESHED, refresh_tail="200 ")
    calls = (own_login["dir"] / "args.log").read_text().splitlines()
    assert len(calls) == 2 and all(c.startswith("-q ") for c in calls)
    for secret in ("acceso-widget", "refresco-widget"):
        assert secret not in "\n".join(calls)
        assert secret not in own_login["stderr"]


def test_curl_sends_explicit_user_agent_on_refresh_and_usage(own_login):
    """Cloudflare delante de platform.claude.com/v1/oauth/token devuelve 429 sin retry-after
    al User-Agent por defecto de curl (medido el 2026-11-27); enviar un User-Agent propio
    pasa al origen.
    falsified_by: 2026-11-27, sin -H 'User-Agent: ai-quota-monitor/...' ambas llamadas fallan."""
    _expire(own_login["own"])
    _run(own_login, USAGE_OK, "200 ", refresh_body=REFRESHED, refresh_tail="200 ")
    calls = (own_login["dir"] / "args.log").read_text().splitlines()
    assert len(calls) == 2
    assert all("User-Agent: ai-quota-monitor/" in c for c in calls), calls


def test_other_oauth_rejection_is_not_reported_as_expired_login(own_login):
    """Solo invalid_grant prueba que el login murió; un invalid_scope no manda a repetirlo."""
    _expire(own_login["own"])
    before = own_login["own"].read_text()
    out = _run(own_login, USAGE_OK, "200 ", refresh_body='{"error":"invalid_scope"}', refresh_tail="400 ")
    assert out["error"] == "refresh_failed"
    assert own_login["own"].read_text() == before
    assert not [p for p in own_login["own"].parent.iterdir() if p.name.endswith(".tmp")]


def test_unwritable_login_dir_fails_before_rotating_anything(own_login):
    """Si no se puede guardar, no se pide la renovación: rotar sin guardar mata el login.
    falsified_by: 2026-10-10, con el temporal creado después del POST hay una renovación."""
    _expire(own_login["own"])
    # El lock ya existe (no lo crea esta corrida): lo que tiene que fallar es el temporal.
    (own_login["own"].parent / ".refresh.lock").touch(mode=0o600)
    own_login["own"].parent.chmod(0o500)
    try:
        out = _run(own_login, USAGE_OK, "200 ", refresh_body=REFRESHED, refresh_tail="200 ")
    finally:
        own_login["own"].parent.chmod(0o700)
    assert out["error"] == "refresh_failed"
    assert _curl_calls(own_login, "refresh") == 0


def test_two_concurrent_runs_refresh_once(own_login):
    """El segundo espera el lock, relee y usa el token que dejó el primero.
    falsified_by: 2026-10-10, sin la relectura tras el flock hay dos renovaciones."""
    _expire(own_login["own"])
    env = _env(own_login, USAGE_OK, "200 ", {"FAKE_REFRESH_SLEEP": "1"},
               refresh_body=REFRESHED, refresh_tail="200 ")
    procs = [subprocess.Popen([str(HELPER)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
             for _ in range(2)]
    outs = [json.loads(p.communicate(timeout=30)[0]) for p in procs]
    assert all(o["five_hour"]["utilization"] == 5.0 for o in outs)
    assert _curl_calls(own_login, "refresh") == 1
    assert _curl_calls(own_login, "usage") == 2
    assert json.loads(own_login["own"].read_text())["claudeAiOauth"]["refreshToken"] == "refresco-widget-nuevo"
