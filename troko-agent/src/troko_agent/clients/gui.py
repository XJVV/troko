"""Troko Desk GUI controller and local loopback Web UI server."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import re
import secrets
import ssl
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

from troko_agent.clients.ws_client import TrokoWSClient
from troko_agent.core.events import VISUAL_METADATA, AgentState

logger = logging.getLogger(__name__)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_HOST_HEADER_RE = re.compile(
    r"^(?:\[(?P<v6>[0-9a-fA-F:]+)\]|(?P<host>[A-Za-z0-9.-]+))(?::(?P<port>\d{1,5}))?$"
)

_GUI_HTML = """<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Troko Desk — GUI</title>
  <style>
    :root { --bg:#0f1419; --panel:#171f27; --border:#273340; --text:#e6edf3; --muted:#8b98a5; --accent:#2f81f7; --ok:#2ea043; --warn:#d29922; --err:#f85149; }
    * { box-sizing:border-box; }
    body { margin:0; font-family:system-ui,-apple-system,sans-serif; background:var(--bg); color:var(--text); }
    .wrap { max-width:980px; margin:0 auto; padding:16px; display:grid; grid-template-columns:2fr 1fr; gap:14px; }
    header { grid-column:1/-1; background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:12px 16px; display:flex; justify-content:space-between; align-items:center; }
    .badge { padding:4px 10px; border-radius:999px; font-size:12px; font-weight:600; background:#212c38; }
    .panel { background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:14px; display:flex; flex-direction:column; gap:10px; }
    #messages { height:430px; overflow-y:auto; display:flex; flex-direction:column; gap:8px; }
    .msg { padding:10px 12px; border-radius:8px; max-width:88%; white-space:pre-wrap; word-break:break-word; }
    .msg.user { align-self:flex-end; background:#1c3554; }
    .msg.assistant { align-self:flex-start; background:#1e2730; border:1px solid var(--border); }
    .row { display:flex; gap:8px; }
    input[type=text] { flex:1; padding:10px 12px; border-radius:8px; border:1px solid var(--border); background:#0d1117; color:var(--text); }
    button { padding:9px 14px; border:none; border-radius:8px; font-weight:600; cursor:pointer; background:var(--accent); color:#fff; }
    button.ok { background:var(--ok); }
    button.err { background:var(--err); }
    button.sec { background:#273340; }
    .confirm-box { border:1px solid var(--warn); background:#251f10; padding:12px; border-radius:8px; display:none; flex-direction:column; gap:8px; }
    .list { max-height:200px; overflow-y:auto; font-size:12px; color:var(--muted); display:flex; flex-direction:column; gap:6px; }
    .item { padding:6px 8px; background:#121820; border-radius:6px; border:1px solid var(--border); }
    @media (max-width:760px) { .wrap { grid-template-columns:1fr; } }
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div><strong>Troko Desk</strong> <span id="conn" class="badge">disconnected</span></div>
      <div>Estado: <span id="agent-state" class="badge">IDLE</span></div>
    </header>
    <section class="panel">
      <div id="messages"></div>
      <div id="confirm" class="confirm-box">
        <div><strong>Confirmación requerida</strong> <span id="confirm-risk" class="badge"></span></div>
        <div id="confirm-prompt"></div>
        <div class="row">
          <button id="btn-approve" class="ok" type="button">Confirmar</button>
          <button id="btn-reject" class="err" type="button">Cancelar</button>
        </div>
      </div>
      <form id="chat-form" class="row">
        <input id="chat-input" type="text" placeholder="Escribe un mensaje a Troko..." autocomplete="off">
        <button type="submit">Enviar</button>
        <button id="btn-barge" class="sec" type="button">Interrumpir</button>
      </form>
    </section>
    <aside class="panel">
      <div><strong>Herramientas</strong></div>
      <div id="tools" class="list"></div>
      <div><strong>Errores</strong></div>
      <div id="errors" class="list"></div>
    </aside>
  </div>
  <script nonce="__TROKO_CSP_NONCE__">
    if (window.location.search) {
      window.history.replaceState(null, '', '/');
    }
    const CSRF_TOKEN = "__TROKO_CSRF_TOKEN__";
    const els = {
      conn: document.getElementById('conn'),
      state: document.getElementById('agent-state'),
      msgs: document.getElementById('messages'),
      tools: document.getElementById('tools'),
      errs: document.getElementById('errors'),
      confirm: document.getElementById('confirm'),
      confirmRisk: document.getElementById('confirm-risk'),
      confirmPrompt: document.getElementById('confirm-prompt'),
      form: document.getElementById('chat-form'),
      input: document.getElementById('chat-input'),
    };
    let currentActionId = null;

    async function postJson(path, body) {
      await fetch(path, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          'X-Troko-CSRF': CSRF_TOKEN,
        },
        body: JSON.stringify(body || {}),
      });
      await refresh();
    }

    function render(data) {
      els.conn.textContent = data.connection_state;
      els.state.textContent = data.agent_state + ' (' + data.expression + ')';

      els.msgs.replaceChildren();
      for (const m of data.messages || []) {
        const div = document.createElement('div');
        div.className = 'msg ' + (m.role === 'user' ? 'user' : 'assistant');
        div.textContent = m.text;
        els.msgs.appendChild(div);
      }
      els.msgs.scrollTop = els.msgs.scrollHeight;

      const pc = data.pending_confirmation;
      if (pc && pc.action_id) {
        currentActionId = pc.action_id;
        els.confirm.style.display = 'flex';
        els.confirmRisk.textContent = pc.risk_level || 'destructive';
        els.confirmPrompt.textContent = pc.prompt_text || 'Confirmar operación';
      } else {
        currentActionId = null;
        els.confirm.style.display = 'none';
      }

      els.tools.replaceChildren();
      for (const t of (data.tool_events || []).slice(-12).reverse()) {
        const d = document.createElement('div');
        d.className = 'item';
        d.textContent = '[' + t.status + '] ' + t.tool + ': ' + (t.summary || '');
        els.tools.appendChild(d);
      }

      els.errs.replaceChildren();
      for (const e of (data.errors || []).slice(-8).reverse()) {
        const d = document.createElement('div');
        d.className = 'item';
        d.textContent = (e.code || 'error') + ': ' + (e.message || '');
        els.errs.appendChild(d);
      }
    }

    async function refresh() {
      try {
        const r = await fetch('/api/state', { credentials: 'same-origin' });
        if (r.ok) render(await r.json());
      } catch (_) {}
    }

    els.form.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const text = els.input.value.trim();
      if (!text) return;
      els.input.value = '';
      await postJson('/api/message', { text });
    });
    document.getElementById('btn-approve').addEventListener('click', () => {
      if (currentActionId) postJson('/api/confirm', { action_id: currentActionId, approved: true });
    });
    document.getElementById('btn-reject').addEventListener('click', () => {
      if (currentActionId) postJson('/api/confirm', { action_id: currentActionId, approved: false });
    });
    document.getElementById('btn-barge').addEventListener('click', () => {
      postJson('/api/barge-in', {});
    });
    refresh();
    setInterval(refresh, 450);
  </script>
</body>
</html>
"""


class GuiClientController:
    """Async GUI state store backed by TrokoWSClient(role='gui')."""

    def __init__(
        self,
        ws_url: str,
        *,
        token: str,
        device_id: str = "troko-desk-gui",
        ssl_context: ssl.SSLContext | None = None,
        reconnect_min_delay: float = 0.2,
    ) -> None:
        self.connection_state: str = "disconnected"
        self.agent_state: AgentState = AgentState.IDLE
        self.expression: str = VISUAL_METADATA[AgentState.IDLE][0]
        self.led_pattern: str = VISUAL_METADATA[AgentState.IDLE][1]
        self.messages: list[dict[str, str]] = []
        self.tool_events: list[dict[str, Any]] = []
        self.pending_confirmation: dict[str, Any] | None = None
        self.errors: list[dict[str, Any]] = []
        self.last_event_ts: float = 0.0

        self._ws = TrokoWSClient(
            ws_url,
            role="gui",
            device_id=device_id,
            token=token,
            capabilities=[
                "text_input",
                "tool_stream",
                "confirm_ui",
                "barge_in",
                "history_sync",
                "error_events",
            ],
            ssl_context=ssl_context,
            reconnect_min_delay=reconnect_min_delay,
            on_event=self._handle_event,
            on_connection_change=self._handle_connection_change,
        )

    @property
    def is_connected(self) -> bool:
        return self._ws.is_connected

    async def start(self) -> None:
        await self._ws.start()

    async def stop(self) -> None:
        await self._ws.stop()

    async def wait_until_connected(self, timeout: float = 5.0) -> bool:
        return await self._ws.wait_until_connected(timeout=timeout)

    async def send_message(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("El mensaje no puede estar vacío")
        self.messages.append({"role": "user", "text": cleaned, "model": ""})
        await self._ws.send_text(cleaned)

    async def approve_confirmation(self, action_id: str | None = None) -> None:
        target = action_id or (self.pending_confirmation or {}).get("action_id")
        if not target:
            raise ValueError("No hay confirmación pendiente")
        await self._ws.send_confirmation(str(target), True, source="gui")

    async def reject_confirmation(self, action_id: str | None = None) -> None:
        target = action_id or (self.pending_confirmation or {}).get("action_id")
        if not target:
            raise ValueError("No hay confirmación pendiente")
        await self._ws.send_confirmation(str(target), False, source="gui")

    async def barge_in(self) -> None:
        await self._ws.send_barge_in(reason="button_press")

    async def refresh_history(self, *, limit: int = 50) -> None:
        await self._ws.request_history(limit=limit)

    def snapshot(self) -> dict[str, Any]:
        return {
            "connection_state": self.connection_state,
            "agent_state": self.agent_state.value,
            "expression": self.expression,
            "led_pattern": self.led_pattern,
            "messages": list(self.messages[-100:]),
            "tool_events": list(self.tool_events[-50:]),
            "pending_confirmation": self.pending_confirmation,
            "errors": list(self.errors[-20:]),
            "last_event_ts": self.last_event_ts,
            "reconnect_count": self._ws.reconnect_count,
        }

    async def _handle_connection_change(self, state: str) -> None:
        self.connection_state = state

    async def _handle_event(self, evt: dict[str, Any]) -> None:
        self.last_event_ts = time.time()
        etype = evt.get("type")
        if etype == "state_change":
            raw_state = str(evt.get("state") or "IDLE")
            with contextlib.suppress(ValueError):
                self.agent_state = AgentState(raw_state)
            self.expression = str(evt.get("expression") or VISUAL_METADATA[self.agent_state][0])
            self.led_pattern = str(evt.get("led_pattern") or VISUAL_METADATA[self.agent_state][1])
            if self.agent_state == AgentState.IDLE:
                self.pending_confirmation = None
        elif etype == "history_snapshot":
            msgs = evt.get("messages")
            if isinstance(msgs, list):
                self.messages = [
                    {
                        "role": str(m.get("role", "assistant")),
                        "text": str(m.get("text", "")),
                        "model": str(m.get("model", "")),
                    }
                    for m in msgs
                    if isinstance(m, dict)
                ]
        elif etype == "transcript":
            text = str(evt.get("text") or "").strip()
            if text:
                if not self.messages or self.messages[-1] != {
                    "role": "user",
                    "text": text,
                    "model": "",
                }:
                    self.messages.append({"role": "user", "text": text, "model": ""})
        elif etype == "assistant_text":
            text = str(evt.get("text") or "").strip()
            if text:
                self.messages.append(
                    {
                        "role": "assistant",
                        "text": text,
                        "model": str(evt.get("model_used") or ""),
                    }
                )
        elif etype == "tool_event":
            self.tool_events.append(
                {
                    "tool": str(evt.get("tool") or ""),
                    "status": str(evt.get("status") or ""),
                    "summary": str(evt.get("summary") or ""),
                }
            )
            if len(self.tool_events) > 100:
                self.tool_events = self.tool_events[-100:]
        elif etype == "confirmation_request":
            self.pending_confirmation = {
                "action_id": str(evt.get("action_id") or ""),
                "prompt_text": str(evt.get("prompt_text") or ""),
                "risk_level": str(evt.get("risk_level") or "destructive"),
                "targets": list(evt.get("targets") or []),
            }
        elif etype == "confirmation_response":
            action_id = str(evt.get("action_id") or "")
            if self.pending_confirmation and self.pending_confirmation.get("action_id") == action_id:
                self.pending_confirmation = None
        elif etype == "error":
            self.errors.append(
                {
                    "code": str(evt.get("code") or "error"),
                    "message": str(evt.get("message") or ""),
                    "recoverable": bool(evt.get("recoverable", True)),
                }
            )
            if len(self.errors) > 50:
                self.errors = self.errors[-50:]


_UNAUTH_HTML = """<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Troko Desk — Autorización</title>
  <style>
    body { margin:0; font-family:system-ui,-apple-system,sans-serif; background:#0f1419; color:#e6edf3; display:grid; place-items:center; min-height:100vh; }
    .card { background:#171f27; border:1px solid #273340; border-radius:10px; padding:24px; max-width:420px; width:90%; }
    input { width:100%; padding:10px 12px; margin:12px 0; border-radius:8px; border:1px solid #273340; background:#0d1117; color:#e6edf3; }
    button { padding:9px 14px; border:none; border-radius:8px; font-weight:600; cursor:pointer; background:#2f81f7; color:#fff; }
  </style>
</head>
<body>
  <div class="card">
    <h2>Troko Desk — Acceso local</h2>
    <p>Ingresa el token de sesión impreso por Troko CLI o abre la URL completa.</p>
    <form method="GET" action="/">
      <input type="password" name="token" placeholder="Token de sesión" autocomplete="off" required>
      <button type="submit">Entrar</button>
    </form>
  </div>
</body>
</html>
"""


class LocalGuiHttpServer:
    """Hardened loopback-only HTTP server exposing the Troko Desk GUI and JSON control API."""

    _READ_PATHS = frozenset({"/", "/api/state"})
    _WRITE_PATHS = frozenset({"/api/message", "/api/confirm", "/api/barge-in", "/api/history"})

    def __init__(
        self,
        controller: GuiClientController,
        *,
        host: str = "127.0.0.1",
        port: int = 8766,
        auth_token: str | None = None,
        csrf_token: str | None = None,
    ) -> None:
        if host not in _LOOPBACK_HOSTS:
            raise ValueError(f"GUI HTTP server solo permite direcciones loopback, recibido: {host}")
        self._controller = controller
        self._host = host
        self._port = port
        self._auth_token = (auth_token or "").strip() or secrets.token_urlsafe(32)
        self._csrf_token = (csrf_token or "").strip() or secrets.token_urlsafe(32)
        self._server: asyncio.AbstractServer | None = None

    @property
    def port(self) -> int:
        if self._server is not None and self._server.sockets:
            return int(self._server.sockets[0].getsockname()[1])
        return self._port

    @property
    def base_url(self) -> str:
        host_fmt = f"[{self._host}]" if ":" in self._host else self._host
        return f"http://{host_fmt}:{self.port}"

    @property
    def url(self) -> str:
        return f"{self.base_url}/?token={self._auth_token}"

    @property
    def auth_token(self) -> str:
        return self._auth_token

    @property
    def csrf_token(self) -> str:
        return self._csrf_token

    def auth_headers(self, *, csrf: bool = False, host: str | None = None) -> dict[str, str]:
        """Return valid authentication headers (and optional CSRF + Origin headers) for local clients."""
        origin = f"http://{host or (f'[{self._host}]' if ':' in self._host else self._host)}:{self.port}"
        hdrs = {
            "Authorization": f"Bearer {self._auth_token}",
        }
        if csrf:
            hdrs["X-Troko-CSRF"] = self._csrf_token
            hdrs["Origin"] = origin
            hdrs["Content-Type"] = "application/json"
        return hdrs

    async def start(self) -> None:
        if self._server is not None:
            return
        self._server = await asyncio.start_server(self._handle_http, self._host, self._port)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    def _validate_host_header(self, host_values: list[str]) -> tuple[str | None, int, str | None]:
        """Validate Host header strictly against loopback & bound port (anti DNS-rebinding)."""
        if len(host_values) > 1:
            return None, 400, "invalid_host_header"
        if not host_values or not host_values[0].strip():
            return None, 403, "invalid_host"
        raw = host_values[0].strip()
        if any(ch in raw for ch in ("@", "/", "\\", "?", "#", ",", " ", "\t")):
            return None, 403, "invalid_host"
        match = _HOST_HEADER_RE.match(raw)
        if not match:
            return None, 403, "invalid_host"
        hostname = (match.group("v6") or match.group("host") or "").casefold()
        if hostname not in _LOOPBACK_HOSTS:
            return None, 403, "invalid_host"
        port_raw = match.group("port")
        if port_raw is not None:
            try:
                port_val = int(port_raw)
            except ValueError:
                return None, 403, "invalid_host"
            if port_val != self.port:
                return None, 403, "invalid_host"
        elif self.port != 80:
            # Reject port-less Host on non-standard port when HTTP/1.1 specifies a different port.
            return None, 403, "invalid_host"
        return hostname, 200, None

    def _validate_origin_and_fetch_site(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        host_name: str,
    ) -> str | None:
        """Enforce same-origin Origin/Referer and Sec-Fetch-Site restrictions."""
        origin = headers.get("origin")
        if origin is not None:
            cleaned = origin.strip()
            if not cleaned or cleaned.casefold() == "null":
                return "forbidden_origin"
            parsed = urlparse(cleaned)
            origin_host = (parsed.hostname or "").casefold()
            origin_port = parsed.port if parsed.port is not None else 80
            if (
                parsed.scheme != "http"
                or parsed.username is not None
                or parsed.password is not None
                or origin_host != host_name
                or origin_port != self.port
                or parsed.path not in {"", "/"}
                or bool(parsed.query)
                or bool(parsed.fragment)
            ):
                return "forbidden_origin"

        referer = headers.get("referer")
        if referer is not None and (path.startswith("/api/") or method != "GET"):
            cleaned_ref = referer.strip()
            if not cleaned_ref or cleaned_ref.casefold() == "null":
                return "forbidden_referer"
            parsed_ref = urlparse(cleaned_ref)
            ref_host = (parsed_ref.hostname or "").casefold()
            ref_port = parsed_ref.port if parsed_ref.port is not None else 80
            if (
                parsed_ref.scheme != "http"
                or parsed_ref.username is not None
                or parsed_ref.password is not None
                or ref_host != host_name
                or ref_port != self.port
            ):
                return "forbidden_referer"

        sec_fetch_site = headers.get("sec-fetch-site")
        if sec_fetch_site is not None:
            sfs = sec_fetch_site.strip().casefold()
            if sfs == "cross-site":
                return "cross_site_forbidden"
            if path.startswith("/api/") or method != "GET":
                if sfs != "same-origin":
                    return "cross_site_forbidden"
            elif sfs not in {"same-origin", "none"}:
                return "cross_site_forbidden"

        return None

    @staticmethod
    def _parse_cookies(cookie_header: str) -> dict[str, str]:
        cookies: dict[str, str] = {}
        for chunk in cookie_header.split(";"):
            if "=" not in chunk:
                continue
            k, v = chunk.split("=", 1)
            key = k.strip()
            if key:
                cookies[key] = v.strip()
        return cookies

    def _is_authenticated(
        self,
        method: str,
        path: str,
        query: str,
        headers: dict[str, str],
    ) -> tuple[bool, bool]:
        """Return (authenticated, set_session_cookie)."""
        auth_header = headers.get("authorization", "").strip()
        if auth_header.lower().startswith("bearer "):
            candidate = auth_header[7:].strip()
            if candidate and hmac.compare_digest(candidate, self._auth_token):
                return True, False

        token_header = headers.get("x-troko-token", "").strip()
        if token_header and hmac.compare_digest(token_header, self._auth_token):
            return True, False

        cookies = self._parse_cookies(headers.get("cookie", ""))
        cookie_token = cookies.get("troko_gui_session", "")
        if cookie_token and hmac.compare_digest(cookie_token, self._auth_token):
            return True, False

        if method == "GET" and path == "/" and query:
            query_tokens = parse_qs(query).get("token", [])
            if query_tokens and hmac.compare_digest(query_tokens[0], self._auth_token):
                return True, True

        return False, False

    async def _handle_http(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
        except Exception:
            writer.close()
            return
        try:
            head_text = raw_head.decode("utf-8", errors="replace")
            lines = head_text.split("\r\n")
            request_line = lines[0].split(" ")
            if len(request_line) < 2:
                await self._send_response(
                    writer,
                    400,
                    "application/json; charset=utf-8",
                    b'{"error":"bad_request"}',
                )
                return
            method = request_line[0].upper()
            raw_target = request_line[1]
            parsed_target = urlparse(raw_target)
            path = parsed_target.path or "/"
            query = parsed_target.query

            headers: dict[str, str] = {}
            host_values: list[str] = []
            content_length_values: list[str] = []
            cookie_values: list[str] = []
            for line in lines[1:]:
                if not line or ":" not in line:
                    continue
                k, v = line.split(":", 1)
                lk = k.strip().lower()
                val = v.strip()
                if lk == "host":
                    host_values.append(val)
                elif lk == "content-length":
                    content_length_values.append(val)
                elif lk == "cookie":
                    cookie_values.append(val)
                else:
                    headers[lk] = val
            if cookie_values:
                headers["cookie"] = "; ".join(cookie_values)

            if "transfer-encoding" in headers or len(content_length_values) > 1:
                await self._send_response(
                    writer,
                    400,
                    "application/json; charset=utf-8",
                    b'{"error":"invalid_framing"}',
                )
                return

            content_length = 0
            if content_length_values:
                try:
                    content_length = int(content_length_values[0])
                except ValueError:
                    await self._send_response(
                        writer,
                        400,
                        "application/json; charset=utf-8",
                        b'{"error":"invalid_content_length"}',
                    )
                    return
                if content_length < 0:
                    await self._send_response(
                        writer,
                        400,
                        "application/json; charset=utf-8",
                        b'{"error":"invalid_content_length"}',
                    )
                    return
                if content_length > 65536:
                    await self._send_response(
                        writer,
                        413,
                        "application/json; charset=utf-8",
                        b'{"error":"payload_too_large"}',
                    )
                    return

            host_name, host_status, host_err = self._validate_host_header(host_values)
            if host_err or host_name is None:
                await self._send_response(
                    writer,
                    host_status,
                    "application/json; charset=utf-8",
                    json.dumps({"error": host_err or "invalid_host"}).encode("utf-8"),
                )
                return

            body_bytes = b""
            if content_length:
                body_bytes = await asyncio.wait_for(
                    reader.readexactly(content_length), timeout=5.0
                )

            origin_err = self._validate_origin_and_fetch_site(method, path, headers, host_name)
            if origin_err:
                await self._send_response(
                    writer,
                    403,
                    "application/json; charset=utf-8",
                    json.dumps({"error": origin_err}).encode("utf-8"),
                )
                return

            status, content_type, payload, extra_headers, csp = await self._route(
                method, path, query, headers, body_bytes
            )
            await self._send_response(
                writer,
                status,
                content_type,
                payload,
                extra_headers=extra_headers,
                csp=csp,
            )
        except Exception:  # noqa: BLE001
            with contextlib.suppress(Exception):
                await self._send_response(
                    writer,
                    500,
                    "application/json; charset=utf-8",
                    json.dumps({"error": "internal_error"}).encode("utf-8"),
                )
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _route(
        self,
        method: str,
        path: str,
        query: str,
        headers: dict[str, str],
        body_bytes: bytes,
    ) -> tuple[int, str, bytes, list[str], str | None]:
        authenticated, set_cookie = self._is_authenticated(method, path, query, headers)
        if not authenticated:
            auth_hdr = ['WWW-Authenticate: Bearer realm="Troko Desk GUI"']
            if method == "GET" and path == "/" and "application/json" not in headers.get("accept", ""):
                return (
                    401,
                    "text/html; charset=utf-8",
                    _UNAUTH_HTML.encode("utf-8"),
                    auth_hdr,
                    "default-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
                )
            return 401, "application/json; charset=utf-8", b'{"error":"unauthorized"}', auth_hdr, None

        if path in self._READ_PATHS and method != "GET":
            return 405, "application/json; charset=utf-8", b'{"error":"method_not_allowed"}', ["Allow: GET"], None
        if path in self._WRITE_PATHS and method != "POST":
            return 405, "application/json; charset=utf-8", b'{"error":"method_not_allowed"}', ["Allow: POST"], None

        if method == "GET" and path == "/":
            csp_nonce = secrets.token_urlsafe(16)
            rendered = (
                _GUI_HTML.replace("__TROKO_CSP_NONCE__", csp_nonce).replace(
                    "__TROKO_CSRF_TOKEN__", self._csrf_token
                )
            ).encode("utf-8")
            extra_headers = [f"X-Troko-CSRF: {self._csrf_token}"]
            if set_cookie:
                extra_headers.append(
                    f"Set-Cookie: troko_gui_session={self._auth_token}; HttpOnly; SameSite=Strict; Path=/"
                )
            csp = (
                f"default-src 'self'; script-src 'nonce-{csp_nonce}'; "
                "style-src 'unsafe-inline'; connect-src 'self'; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
            )
            return 200, "text/html; charset=utf-8", rendered, extra_headers, csp

        if method == "GET" and path == "/api/state":
            return (
                200,
                "application/json; charset=utf-8",
                json.dumps(self._controller.snapshot(), ensure_ascii=False).encode("utf-8"),
                [],
                None,
            )

        if method == "POST" and path in self._WRITE_PATHS:
            content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                return (
                    415,
                    "application/json; charset=utf-8",
                    b'{"error":"unsupported_media_type"}',
                    [],
                    None,
                )

            csrf_hdr = headers.get("x-troko-csrf", "").strip()
            if not csrf_hdr or not hmac.compare_digest(csrf_hdr, self._csrf_token):
                return 403, "application/json; charset=utf-8", b'{"error":"invalid_csrf"}', [], None

            try:
                body = json.loads(body_bytes.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                return 400, "application/json; charset=utf-8", b'{"error":"invalid_json"}', [], None
            if not isinstance(body, dict):
                return 400, "application/json; charset=utf-8", b'{"error":"expected_object"}', [], None
            try:
                if path == "/api/message":
                    await self._controller.send_message(str(body.get("text") or ""))
                elif path == "/api/confirm":
                    approved = bool(body.get("approved"))
                    aid = body.get("action_id")
                    if approved:
                        await self._controller.approve_confirmation(str(aid) if aid else None)
                    else:
                        await self._controller.reject_confirmation(str(aid) if aid else None)
                elif path == "/api/barge-in":
                    await self._controller.barge_in()
                elif path == "/api/history":
                    limit = int(body.get("limit") or 50)
                    await self._controller.refresh_history(limit=limit)
                return 200, "application/json; charset=utf-8", b'{"ok":true}', [], None
            except ValueError as exc:
                return (
                    400,
                    "application/json; charset=utf-8",
                    json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8"),
                    [],
                    None,
                )
            except ConnectionError:
                return 503, "application/json; charset=utf-8", b'{"error":"gateway_disconnected"}', [], None

        return 404, "application/json; charset=utf-8", b'{"error":"not_found"}', [], None

    @staticmethod
    async def _send_response(
        writer: asyncio.StreamWriter,
        status: int,
        content_type: str,
        body: bytes,
        *,
        extra_headers: list[str] | None = None,
        csp: str | None = None,
    ) -> None:
        reason = {
            200: "OK",
            400: "Bad Request",
            401: "Unauthorized",
            403: "Forbidden",
            404: "Not Found",
            405: "Method Not Allowed",
            413: "Content Too Large",
            415: "Unsupported Media Type",
            500: "Internal Server Error",
            503: "Service Unavailable",
        }.get(status, "OK")
        csp_value = csp or "default-src 'none'; frame-ancestors 'none'"
        lines = [
            f"HTTP/1.1 {status} {reason}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}",
            "Cache-Control: no-store",
            "Pragma: no-cache",
            "X-Content-Type-Options: nosniff",
            "X-Frame-Options: DENY",
            "Referrer-Policy: no-referrer",
            "Cross-Origin-Resource-Policy: same-origin",
            "Cross-Origin-Opener-Policy: same-origin",
            f"Content-Security-Policy: {csp_value}",
        ]
        if extra_headers:
            lines.extend(extra_headers)
        lines.append("Connection: close")
        header_bytes = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
        writer.write(header_bytes + body)
        await writer.drain()
