# Estado de Finalización y Validación Técnica — Troko

**Rama:** `main` (base: `144219a` — *feat: integrate security control plane and MCP services*)
**Estado Git:** Sin commits adicionales ni push; únicamente cambios locales verificados en `main`.

## 1. Resumen por dominios

| Dominio | Alcance | Estado |
|---|---|---|
| **A. Core y orquestación (`troko-agent`)** | `TrokoAgent`, `CapabilityRegistry`, cascada LLM (Gemini + Groq), `CanonicalHistory`, confirmación determinista con argumento en memoria, redacción de secretos en logs/auditoría y resúmenes honestos de migración/reversión parcial. | Completo y probado |
| **B. MCP, VitaOS y PC Control** | `mcp-vitaos` (13 herramientas + `ObsidianClient.patch_file` con encabezados no-ASCII), `mcp-pc-control` (20 herramientas: archivos, ventanas, organización y migración académica recuperable con paginación por cursor), `mcp-browser` (SSRF + sesiones aisladas), `mcp-integrations` (Calendar + WhatsApp Cloud API + webhook HMAC). | Completo y probado |
| **C. Seguridad y Operation Journal** | `security.json`, `policies.json` (`default: deny`), `security.local.json`, aislamiento de variables de entorno MCP, `ConfirmationEngine` de un solo uso con expiración y digest de argumentos, journal SQLite WAL (`0700`/`0600`) con `uncertain` ante reinicios. | Completo y probado |
| **D. Clientes, Gateway y QA** | Gateway WebSocket (`ws://` loopback / `wss://` TLS 1.2+ obligatorio fuera de loopback), `TrokoWSClient`, `GuiClientController` + `LocalGuiHttpServer` endurecido, `HardwareSimulator` ESP32-S3 y suite de pruebas en 5 paquetes. | Completo y probado |

## 2. Defectos cerrados en la fase final de validación

1. **Recuperación de migraciones académicas (`mcp-pc-control/src/mcp_pc_control/academic.py`)**:
   - `apply()` inicializa y persiste `.pc_history/academic/<plan_id>.json` **antes** de comenzar el lote y actualiza cada elemento por transición (`pending` → `moving` → `moved` / `failed` / `uncertain`) verificando SHA-256 tras mover.
   - Ante una interrupción (`moving` / `uncertain`), `recover(plan_id)` y la reanudación de `apply(plan_id)` concilian disco vs historial sin duplicar archivos ya movidos ni sobreescribir destinos, identificando explícitamente los archivos movidos, pendientes, fallidos e inciertos (`[INCIERTO]` en el reporte Markdown de `01 Inbox/`).
   - `troko_agent/agent.py` informa explícitamente los casos parciales e inciertos en el resumen determinista post-confirmación.

2. **Reversión parcial e idempotencia en `undo()` (`mcp-pc-control/src/mcp_pc_control/academic.py`)**:
   - `undo()` y `_latest_applied()` registran estado por elemento (`pending` → `restoring` → `restored` / `conflict` / `missing` / `error`), conservan `undone_at = null` y `undo_state = "partial"` cuando resta algún archivo pendiente, en conflicto o incierto, evitan sobrescribir archivos existentes en la ruta original y permiten reintentos idempotentes sin volver a mover los ya restaurados (`already_restored`), tolerando también interrupciones ocurridas durante la propia reversión.
   - `undone_at` y `undo_state = "completed"` solo se fijan cuando cero elementos movidos ni inciertos quedan pendientes.

3. **Detección explícita y paginación de inventario académico incompleto (`MAX_SCAN_FILES = 2000`)**:
   - `_scan_sources()` y `propose()` detectan de forma exacta cuando existen archivos más allá del límite `MAX_SCAN_FILES` (sin falsos positivos cuando la cantidad coincide exactamente con el límite).
   - La respuesta de propuesta y el informe Markdown exponen `inventory_status` (`"incomplete"` / `"complete"`), `incomplete_inventory`, `scanned_files`, `cumulative_scanned`, `scan_limit`, `has_more`, `pending_files_remaining`, `inventory_warning` y `next_cursor` firmado por ámbito (`sources`, `vitaos_root`, `recursive`) para continuar de forma segura mediante `propose_academic_migration(..., cursor=...)`.
   - Está explícitamente prohibido omitir la advertencia o presentar un lote truncado como inventario completo.

4. **Endurecimiento de seguridad de la GUI HTTP local (`troko-agent/src/troko_agent/clients/gui.py`)**:
   - Enlace restringido estrictamente a direcciones loopback (`127.0.0.1`, `localhost`, `::1`).
   - Validación estricta de `Host` y puerto contra ataques de **DNS rebinding**, rechazando `Host` ausente, duplicado, con IP/dominio externo o puerto distinto con `403` (`400` en cabeceras duplicadas).
   - Validación de `Origin`, `Referer` y `Sec-Fetch-Site` (rechazando `cross-site`, `same-site` en APIs, `Origin: null` y orígenes cruzados incluso entre alias como `localhost` vs `127.0.0.1`).
   - Autenticación obligatoria (`401 Unauthorized`) vía `Authorization: Bearer`, `X-Troko-Token` o bootstrap inicial `GET /?token=...` que emite una cookie de sesión `HttpOnly; SameSite=Strict; Path=/` y limpia `?token=` del historial del navegador (`history.replaceState`); los endpoints `/api/*` rechazan tokens por query string.
   - Protección CSRF obligatoria en todas las mutaciones (`POST /api/message`, `POST /api/confirm`, `POST /api/barge-in`, `POST /api/history`) mediante cabecera custom `X-Troko-CSRF` validada en tiempo constante, exigencia de `Content-Type: application/json` (`415`), `CSP` con `nonce` por respuesta, `X-Frame-Options: DENY` y `Cross-Origin-Resource-Policy: same-origin` (sin CORS permisivo).
   - Separación explícita entre rutas de lectura (`GET /`, `GET /api/state`) y escritura (`POST /api/*`), devolviendo `405 Method Not Allowed` con cabecera `Allow`.

5. **Permisos ejecutables y coherencia de contratos/catálogo**:
   - `scripts/test_all.sh` conserva su permiso `100755` en el índice y sistema de archivos.
   - `troko-agent/tool_catalog.json` (33 herramientas activas: `vitaos=13`, `pc=20`), `security.json` (56 definiciones) y `policies.json` (`default: deny`, 56 reglas) se encuentran sincronizados, incluyendo el parámetro `cursor` de `propose_academic_migration`.

## 3. Conciliación del conteo de archivos en Git

El conteo autoritativo mediante `git status -uall --porcelain` respecto al commit `144219a` en `main` arroja:

- **54 archivos modificados (`M`)**
- **13 archivos nuevos sin seguimiento (`??`)** (12 archivos previos de implementación/pruebas más el presente documento `docs/COMPLETION_PROGRESS.md`)

**Causa exacta de la discrepancia reportada anteriormente (53 mod / 11 nuevos vs revisión ZIP 55 mod / 12 nuevos):**

1. **Archivos nuevos (11 vs 12/13):** `git status --short` (sin `-uall`) colapsa directorios nuevos completos como `troko-agent/src/troko_agent/clients/` (que contiene 4 archivos: `__init__.py`, `gui.py`, `hardware.py`, `ws_client.py`) en una sola línea, o un conteo intermedio omitió archivos añadidos posteriormente en pruebas (`mcp-browser/tests/test_server.py`, `troko-agent/tests/test_clients.py`), mientras que al inspeccionar un archivo ZIP completo se enumera cada archivo nuevo por separado (`12` en esa revisión; `13` tras crear `docs/COMPLETION_PROGRESS.md`).
2. **Archivos modificados (53 vs 54 vs 55):** Sobre la base revisada actualmente en Git hay **54** archivos modificados confirmados (`README.md`, documentación, servidores MCP, `tool_catalog.json`, `policies.json`, `security.json`, `troko-agent`). El archivo `#55` detectado en el ZIP externo corresponde a pérdida de permiso ejecutable (`100755` → `100644`) en `scripts/test_all.sh` durante el empaquetado/extracción sin preservar bits POSIX (justo el defecto auditado en el punto 5; en el árbol Git actual `scripts/test_all.sh` mantiene `100755` sin diff).

## 4. Validación ejecutada y alcance real vs simulado

| Paquete / Comprobación | Resultado | Alcance |
|---|---|---|
| `troko-agent` (`.venv/bin/pytest -q`) | **306 passed** | Pruebas locales unitarias, de integración con servidores MCP reales por stdio en sandbox temporal, WebSocket/HTTP loopback real (`LocalGuiHttpServer`, `GatewayServer`, `HardwareSimulator`), Journal SQLite, seguridad y contratos; proveedores LLM (`genai.Client` / Groq `MockTransport`) y TTS/STT de simulador sustituidos por doubles/fixtures locales. |
| `mcp-vitaos` (`.venv/bin/pytest -q` + `ruff check`) | **78 passed**, lint OK | Pruebas locales y `MockTransport`/`tmp_path`; sin llamadas a la bóveda personal real ni al Obsidian vivo. |
| `mcp-pc-control` (`.venv/bin/pytest -q` + `ruff check`) | **280 passed**, lint OK | Operaciones reales sobre disco temporal (`tmp_path`), pruebas de corte/recuperación `apply()`, `undo()` parcial, conflictos, inventario `> 2000` archivos con paginación y control de ventanas con runners simulados; sin modificar archivos personales. |
| `mcp-browser` (`.venv/bin/pytest -q`) | **13 passed** | Validación SSRF local y pruebas unitarias sobre handlers del servidor con páginas simuladas (`_FakePage` / `_FakeLocator`); sin Chromium real ni navegación a sitios externos en vivo. |
| `mcp-integrations` (`.venv/bin/pytest -q`) | **12 passed** | Clientes Google Calendar / WhatsApp Cloud API y webhook FastAPI probados mediante `httpx.MockTransport` y base SQLite temporal; sin credenciales ni tráfico de red hacia Google/Meta reales. |
| `git diff --check` | **OK (código 0)** | Sin marcadores de conflicto ni errores de espaciado/EOF en el diff completo. |

## 5. Limitaciones restantes conocidas

- **Idempotencia extremo a extremo con APIs externas:** El Operation Journal local evita reejecutar automáticamente operaciones `uncertain` tras un reinicio, pero Google Calendar / WhatsApp Cloud API externas pueden haber completado una petición si la red falla antes de recibir la respuesta (pendiente conciliación por recibo/clave idempotente en proveedor cuando se habilite `mcp-integrations` en producción).
- **Hardware físico y servicios externos en vivo:** Por alcance de la misión, el firmware físico ESP32-S3, credenciales reales OAuth/Meta, Obsidian Local REST API real y conectividad externa en vivo con Gemini/Groq/Internet no se ejecutan ni validan contra cuentas de producción.
- **Linters en subpaquetes sin `ruff` instalado:** `mcp-vitaos` y `mcp-pc-control` incluyen y pasan `ruff check` en sus `.venv`; `troko-agent`, `mcp-browser` y `mcp-integrations` no declaran `ruff` en sus `dev` dependencies de CI.
