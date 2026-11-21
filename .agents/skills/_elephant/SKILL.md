---
name: _elephant
description: Reglas centrales y arquitectura de VitaOS + Troko para ahorrar contexto.
---

# Contexto del Proyecto: Troko + VitaOS
- **Sistema Operativo:** Fedora Linux.
- **Fuente única de verdad:** La bóveda de Obsidian `VitaOS/` (carpetas `00 System` a `99 Templates`, `Home.md`). Nunca crear bases de datos paralelas.
- **Arquitectura objetivo (por fases):**
  1. Servidor `MCP VitaOS` en Python (`FastMCP`) conectado a `Obsidian Local REST API`.
  2. Asistente de voz local en PC (`openWakeWord` -> `faster-whisper` -> `Ollama` -> `Piper`).
  3. Interfaz física `ESP32-S3` con firmware `78/xiaozhi-esp32` apuntando al servidor local (`xinnan-tech/xiaozhi-esp32-server`).

# Reglas Inquebrantables de Acción
1. **Consulta:** Siempre segura (leer notas, tareas, proyectos).
2. **Captura provisional:** Alta confianza y baja irreversibilidad; escribe directo en `01 Inbox/`.
3. **Modificación estructural:** Crear proyecto, mover, editar plantilla, borrar o sobrescribir requiere **confirmación explícita**.
4. **Registro de evidencia:** Para `TPL - Study Record`, nunca inventar métricas ni evidencias; preparar borrador y pedir confirmación.
