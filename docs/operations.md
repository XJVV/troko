# Operación y despliegue de Troko

## WebSocket seguro

El Gateway escucha en 127.0.0.1:8765 por defecto. Loopback puede usar ws://; cualquier
bind no-loopback exige WS_TLS_CERTFILE y WS_TLS_KEYFILE (certificado PEM y clave privada
coincidente). Se exige TLS 1.2 como mínimo.

Con proxy inverso, conserva WS_HOST=127.0.0.1, termina TLS en el proxy y restringe el
puerto local. El proxy debe preservar Upgrade/Connection headers y limitar tamaño de
mensajes y conexiones. No publiques el puerto del Gateway en texto claro.

WS_GUI_TOKEN y WS_HARDWARE_TOKEN deben ser secretos aleatorios separados de al menos
32 caracteres. No los incluyas en URLs, logs ni repositorios.

## MCP y secretos

Los servidores MCP tienen procesos independientes y reciben un entorno mínimo. El
Agent no transmite indiscriminadamente sus variables de entorno ni sus claves LLM.
Cada servidor solo recibe las variables base, las allowlisted en `servers.json` o las
referenciadas explícitamente por ese servidor. Los secretos reales deben proceder del
entorno/secret manager, nunca de JSON versionado.

`troko-agent/security.json` contiene metadata y permisos locales; `policies.json` usa
`default: deny`. Una herramienta sin regla explícita queda bloqueada. Las anotaciones MCP
no conceden autorización. Las acciones de riesgo elevado requieren confirmación ligada
a los argumentos retenidos en memoria; las confirmaciones se invalidan al reiniciar.

## Servidores opcionales

`mcp-browser` y `mcp-integrations` están definidos pero deshabilitados hasta instalar sus
entornos virtuales independientes y regenerar `tool_catalog.json`. Browser MCP usa
Playwright con contextos aislados y bloquea destinos privados/locales por defecto.
Integrations MCP usa únicamente Google Calendar API y WhatsApp Business Cloud API
oficiales. Las credenciales se inyectan solo en el proceso `integrations`.

El webhook de WhatsApp se ejecuta como servicio HTTPS separado:

```bash
uvicorn mcp_integrations.webhook:app --host 127.0.0.1 --port 8787
```

Debe publicarse detrás de un proxy HTTPS y configurarse con `WHATSAPP_WEBHOOK_VERIFY_TOKEN`
y `META_APP_SECRET`.

## CI y pruebas

GitHub Actions ejecuta cinco jobs en Python 3.12: `troko-agent`, `mcp-vitaos`,
`mcp-pc-control`, `mcp-browser` y `mcp-integrations`. Los cinco deben pasar antes de
integrar cambios.

## Persistencia y recuperación

La conversación, el journal de operaciones y la auditoría se guardan en SQLite local.
Una operación interrumpida durante la ejecución pasa a `uncertain`; no se reintenta
automáticamente. Las aprobaciones pendientes se cancelan al reiniciar. Consulta
`reliability-and-recovery.md` y `security-and-operations.md` para detalles.
