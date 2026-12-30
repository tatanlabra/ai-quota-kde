# AGENTS.md

## Objetivo
Widget KDE Plasma 6 local-first para visualizar uso de Claude Code, Codex, Gemini CLI y Copilot CLI.

## Reglas obligatorias
- No leer ni exponer credenciales directamente desde Python (usar helper scripts).
- No imprimir contenidos de logs brutos de IA.
- No subir fixtures crudos al repositorio (tests/fixtures/raw/ está en .gitignore).
- No ejecutar comandos destructivos.
- No instalar paquetes globales sin mostrar alternativa local.
- No inventar cuotas oficiales — marcar estimados como `local_observed`.
- Mantener modo offline por defecto (`prefer_offline = true`).
- Implementar `doctor` y `sample` antes de tocar datos reales.
- Escritura atómica a caché: write .tmp → fsync → rename.
- Permisos 0600 en todos los archivos bajo ~/.cache/ai-quota-monitor/ y ~/.config/ai-quota-monitor/.

## Flujo
1. Diagnosticar entorno (doctor).
2. Un cambio por vez.
3. Tests antes de instalar plasmoide.
4. Detenerse antes de tocar credenciales o cambiar config global.

## Lecciones operativas

- **Tres trampas de QML que `qmllint` no ve, las tres encontradas ejecutando.** Del 2026-09-06
  y 2026-09-08, sobre el plasmoide del HUD. (1) Un singleton llamado `Palette` lo **eclipsa**
  `QtQuick.Palette`: el plasmoide carga, ningún gate estático falla y el journal repite
  `TypeError: Property 'deepOf' of object QtQuick/Palette is not a function` mientras todo se
  dibuja sin color. `qmllint` calla porque resuelve el nombre contra el tipo de QtQuick. No
  bautizar un singleton como un tipo de QtQuick; se llamó `HudPalette`. (2) `{}` en un binding
  se lee como **bloque de código vacío**, no como objeto: una tabla de traducción vacía dejaba
  la propiedad `undefined` y la vista se rendía sin valores ni insignias. Cualquier literal de
  objeto insertado en un binding va entre paréntesis. (3) `Qt.formatDate` y `Qt.formatDateTime`
  con un formato escrito a mano usan el locale **C**, no el del escritorio: con la interfaz ya
  traducida seguían diciendo `Sat 12 Sep` donde tocaba `sáb 12 sept`. Medido con
  `QLocale("es_CL")` sobre la misma fecha; la vía correcta es
  `d.toLocaleDateString(Qt.locale(), fmt)`. Con el enum (`Locale.ShortFormat`) sí respeta el
  locale. Síntoma delator: una interfaz traducida a medias donde lo que queda en inglés son
  justo las fechas.
- **Borrar los marcadores `#, fuzzy` de un `.po` en bloque publica las adivinanzas de
  `msgmerge`.** Medido el 2026-09-08: al añadir `Antigravity (today)`, msgmerge la casó por
  parecido con una entrada obsoleta y propuso «Antigravity / Gemini», que no es su traducción;
  una regex que limpiaba los marcadores la aceptó en silencio y entró al `.mo` compilado. El
  control correcto **no** es borrar las entradas obsoletas `#~` —son de donde salen esos
  casamientos, pero también su razón de ser: una cadena que vuelve recupera su traducción—
  sino un gate que prohíba que una entrada llegue marcada como adivinanza, de modo que tras
  cada `msgmerge` o se revisa una por una o el test está rojo.
- **Una captura de un widget con máscaras de Kirigami necesita GPU, y una pantalla bloqueada
  cuelga el `grabToImage`.** El 2026-09-09 se descubrió que cuatro de los cinco logotipos del
  HUD llevaban dos días publicados en negro (el de Codex, blanco) con los 93 tests verdes:
  `Kirigami.Icon` con `isMask: true` recolorea a través de un `QSGMaterial` con shaders RHI y
  `QSGSoftwareRenderer` no tiene nodo equivalente, así que dibuja la textura sin el uniform de
  color. El contraste que aísla la causa: `ShadowedRectangle`, en la misma librería, **sí** trae
  `SoftwareRectangleNode`. `QT_QPA_PLATFORM=offscreen` fuerza `GraphicsApi.Software` y **no se
  corrige desde el entorno** —ni vaciando `QT_QUICK_BACKEND` ni pidiendo `QSG_RHI_BACKEND`—;
  `vnc` tampoco. Tiñen `xcb`, `wayland` y `eglfs`, pero las dos primeras exigen mapear una
  ventana y con `LockedHint=yes` el compositor deja de presentarla, así que `grabToImage()`
  nunca completa y el proceso se cuelga hasta el timeout: los mismos comandos funcionaron a las
  22:00 y colgaron a las 22:50. Lo que sirve desatendido es
  `QT_QPA_PLATFORM=eglfs EGL_PLATFORM=surfaceless`, que no abre ventana, no pide DRM master y
  deja `plasmashell` y `kwin` intactos; solo necesita `/dev/dri/renderD*`. Dos «mejoras» que
  fallan: `setOpacity(0)` hace que el compositor no renderice y `grabToImage()` devuelve un
  puntero **nulo**, y `Qt.ToolTip` sin padre corre el mismo riesgo de no mapearse. Trampa
  aparte: `eglfs` deriva el DPI lógico del panel real (100 frente a los 96 de `offscreen`) y con
  eso una vista creció 24 px sin cambiar una línea de QML, lo que habría puesto rojo el
  manifiesto del blog; se fija `QT_FONT_DPI=96`. Síntoma delator: una imagen que parece bien
  salvo que se mire el color de un píxel, con toda la geometría verde. Detalle en
  `activos/ai-quota-kde/docs/capturas-rhi-2026-09-09.md`.
- **Una excepción dentro de un slot de Qt no termina el proceso.** Python la imprime y el bucle
  de eventos sigue corriendo, así que el comando agota el timeout y **parece que la tarea tarda
  cuando en realidad ya falló**. Medido el 2026-09-09 con un `AttributeError` dentro de un
  `QTimer.singleShot`. Todo trabajo hecho dentro de un slot va en `try/except` que llame a
  `app.exit(<código>)`. Síntoma delator: un proceso Qt que no imprime nada y muere por timeout,
  con la traza ya escrita en stderr.

- **El endpoint de uso de Claude limita por token, y sondearlo congela el widget sin que nada
  falle.** Medido el 2026-10-03: `/api/oauth/usage` devolvía 429 con `retry-after: 3153` y el
  widget llevaba 1,5 h mostrando 0 %/0 % mientras el uso real era 6 %/1 %. La única lectura buena
  llegó 75 s después de que Claude Code renovara el token OAuth, con el timer sondeando cada 300 s
  toda la noche; un 429 no movió el plazo de espera. El servicio salía `0/SUCCESS` en cada 429, así
  que ni `OnFailure=` ni el journal lo delataban: solo `stale_since` en `status.json`. Claude Code
  ya trae el mismo % en el campo `rate_limits` de la entrada de su statusline (de las cabeceras
  `anthropic-ratelimit-unified-*`), con 0 llamadas extra; desde ese día es la fuente primaria y el
  endpoint es respaldo con espera persistida. Síntoma delator: `stale_since` de horas en una ventana
  `official` y `retry-after` cercano a 3600 en una consulta a mano (token por stdin, `-H @-`).
  Desde el 2026-10-04 `refresh --online` sale 75 cuando una cuota oficial lleva más de 30 min
  vieja en dos corridas, y `OnFailure=` avisa una vez.
- **El token de Claude Code no es del widget: si nadie usa Claude Code en el equipo, vence y
  el widget se congela días.** Del 2026-10-04 19:05 al 2026-10-10 09:34 Claude mostró la misma
  lectura (215 corridas solo el 10-09, todas «token expirado»): el helper lee
  `~/.claude/.credentials.json` y a propósito no lo renueva, porque rotar el refresh token deja
  sin sesión a Claude Code. Desde el 2026-10-10 prefiere un login propio en
  `~/.config/ai-quota-monitor/claude-login` —dentro de lo que la unidad declara en
  `ReadWritePaths`— y lo renueva él en `platform.claude.com/v1/oauth/token`, como el widget iOS. Además,
  Claude Code 2.1.296 llama `/api/oauth/usage` con su propio token (`/usage`, `extra-usage`,
  `cedar-ember`, `juniper-tide`), así que compartir el token es compartir la cuota del endpoint.
  Síntoma delator: `stale_since` de días y «token expirado» en el journal.
- **El video de demostración era no determinista por tres causas, y ninguna era una animación.**
  Medido el 2026-10-04: el QML del plasmoide no tiene `Behavior` ni `Animation`, y la hipótesis
  que se había registrado («animaciones con reloj real») era falsa. (1) `sample` leía el reloj
  dos veces (`generated_at` 0,35 ms después de los `reset_at`): al trasladar el informe al
  instante congelado, cada reinicio caía en `hh:59:59.9996`, y el motor JS de QML **redondea las
  fracciones al milisegundo** (`.999500` sube, `.999499` no), así que Copilot salía 22:59 o 23:00
  según la carga. (2) Los cortes de actividad van a la medianoche local, que un traslado no
  conserva. (3) El `Canvas` cooperativo de las donas entrega su pintura un fotograma tarde. Hoy
  `sample --now` escribe el informe en el instante congelado y la sonda captura hasta que dos
  capturas seguidas coinciden. Antes de suponer un mecanismo, `rg` en el código: la imagen de
  diferencias mostró un texto, no un anillo.
- **Copilot CLI dejó de adjuntar `quotaSnapshots` a sus eventos desde la 1.0.81.** La 1.0.44
  incluía ese dato en `model.model_call_success`; versiones posteriores conservan
  `session.usage_record` con tokens de entrada y salida, que el widget presenta como actividad
  local diaria, no como cuota. El saldo de la cuenta sale de `gh api /copilot_internal/user`
  (endpoint interno, solo con `--online`): conviene
  preferir `percent_remaining`, que trae los decimales que `remaining` redondea por la facturación
  por tokens. Un snapshot local cuyo `resetDate` ya pasó es de un ciclo cerrado y no se presenta
  como saldo. Síntoma delator: una fecha de reinicio en el pasado con `confidence` local.
- **El anillo blanco externo (7 segmentos) se clavaba en 1 segmento cuando el proveedor tenía
  una ventana de cuota de 5 h (`session`, `antigravity_gemini_5h`).** Medido el 2026-11-01 tras
  promover `antigravity_gemini_5h` a ventana `quota` propia: `nextQuotaReset(providerKey)` elegía
  el `reset_at` más próximo entre todas las ventanas `quota` sin distinguir subdiarias de
  multidiarias, y como `5 h < 7 d` ganaba siempre la de 5 h (`Math.ceil(delta / 86400000) == 1`).
  `isMultiDayQuota(win)` filtra `session` y `*_5h` (salvo `cycle_days >= 2` o `calendar_cutoff`
  mensual), prioriza las ventanas multidiarias pintadas en `gaugeWindows` y escala ciclos
  mensuales (`cycle_days > 7`, p. ej. Copilot con `cycle_days: 30`) a los 7 segmentos mediante
  `Math.ceil(7 * delta / (cycleDays * 86400000))`. Además, la salud de la dona (`_minFrac`,
  centro y alerta) debe evaluar `minQuotaFraction(providerKey)` sobre todas las ventanas `quota`
  usables del proveedor (incluyendo `antigravity_claude_gpt_weekly`) aunque la dona solo pinte 2
  anillos.
- **Tres errores operativos a evitar al validar o recolectar en `ai-quota-kde` (2026-11-01).**
  (1) Correr `ai-quota-monitor refresh --offline` encima de un `status.json` recién generado en
  modo online hace que `merge_preserving` conserve las ventanas online previas pero les estampe
  `stale_since = prev.generated_at` y degrade el estado (`modo offline: ... API no consultada`),
  por lo que las donas pasan a dibujarse punteadas (`stale`) aunque el dato tenga minutos; para
  validar anillos sólidos tras recargar `plasmashell`, refrescar por vía online o preservar
  `stale_since: null`. (2) En `scripts/helper_gemini_usage.sh`, `MODEL_CHANGE_RE` sin ancla
  alfanumérica tras `from ` y `to ` hacía match contra su propio código fuente cuando el script
  aparecía leído en un `transcript.jsonl`, produciendo `modelo: ([^\n`; anclar siempre con
  `[A-Za-z0-9]`. (3) El `pytest` del sistema fuera del venv requiere
  `-o pythonpath=/home/ende/Descargas/programaciones/activos/ai-quota-kde/src`, y `systemctl --user`
  requiere acceso al bus D-Bus de usuario (`/run/user/1000`), ausente dentro del sandbox.
