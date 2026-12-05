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

## CI

GitHub Actions ejecuta las pruebas de troko-agent, mcp-vitaos y mcp-pc-control en Python
3.12. Los tres jobs deben pasar antes de integrar cambios.

## Persistencia y recuperación

El historial conversacional y las confirmaciones pendientes todavía son volátiles. PC
Control conserva registros JSON para deshacer movimientos y operaciones de papelera.
Consulta reliability-and-recovery.md para la estrategia SQLite, deduplicación y reglas
seguras tras reinicios.
