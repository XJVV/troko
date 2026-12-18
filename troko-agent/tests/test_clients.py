"""Live loopback tests for shared TrokoWSClient, GUI client + HTTP UI, and ESP32-S3 simulator."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from unittest.mock import AsyncMock, MagicMock

import pytest
from troko_agent.agent import TrokoAgent
from troko_agent.cli.app import _ensure_client_token, _install_log_redaction, run as cli_run
from troko_agent.clients.gui import GuiClientController, LocalGuiHttpServer
from troko_agent.clients.hardware import HardwareSimulator
from troko_agent.clients.ws_client import TrokoWSClient
from troko_agent.config import ConfigError
from troko_agent.core.events import ConfirmationRequestEvent, EventBus
from troko_agent.core.state_machine import PendingToolCall
from troko_agent.gateway.ws_server import GatewayServer
from troko_agent.security.redaction import RedactingLogFilter
from websockets.asyncio.client import connect as ws_connect

from tests.conftest import make_gemini_response

GUI_TOKEN = "gui-token-0123456789abcdef0123456789abcdef"
HW_TOKEN = "hw-token-0123456789abcdef0123456789abcdef0"


async def _http_call(
    port: int,
    method: str,
    path: str,
    body: dict | bytes | str | None = None,
    *,
    headers: dict[str, str] | None = None,
    raw_headers: list[tuple[str, str]] | None = None,
    include_host: bool = True,
) -> tuple[int, dict[str, str], str]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        if isinstance(body, (bytes, bytearray)):
            payload = bytes(body)
        elif isinstance(body, str):
            payload = body.encode("utf-8")
        elif body is not None:
            payload = json.dumps(body).encode("utf-8")
        else:
            payload = b""

        hdr_lines: list[str] = [f"{method} {path} HTTP/1.1"]
        if raw_headers is not None:
            for k, v in raw_headers:
                hdr_lines.append(f"{k}: {v}")
        else:
            sent_keys = {k.lower() for k in (headers or {})}
            if include_host and "host" not in sent_keys:
                hdr_lines.append(f"Host: 127.0.0.1:{port}")
            if headers:
                for k, v in headers.items():
                    hdr_lines.append(f"{k}: {v}")
            if payload and "content-type" not in sent_keys:
                hdr_lines.append("Content-Type: application/json")
        hdr_lines.append(f"Content-Length: {len(payload)}")
        hdr_lines.append("Connection: close")
        wire = ("\r\n".join(hdr_lines) + "\r\n\r\n").encode("ascii") + payload
        writer.write(wire)
        await writer.drain()
        raw = await reader.read()
        head, _, resp_body = raw.partition(b"\r\n\r\n")
        head_lines = head.decode("ascii", errors="replace").splitlines()
        status_code = int(head_lines[0].split()[1])
        resp_headers: dict[str, str] = {}
        for line in head_lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                resp_headers[k.strip().lower()] = v.strip()
        return status_code, resp_headers, resp_body.decode("utf-8", errors="replace")
    finally:
        writer.close()


def _make_gateway_agent(sample_settings, mock_bridge=None):
    if mock_bridge is None:
        mock_bridge = AsyncMock()
        mock_bridge.connect = AsyncMock(return_value=[])
        mock_bridge.close = AsyncMock()
        mock_bridge.call_tool = AsyncMock(return_value='{"ok": true}')
        mock_bridge.requires_confirmation = MagicMock(return_value=False)
        mock_bridge.server_for = MagicMock(return_value="vitaos")
    sample_settings.ws_gui_token = GUI_TOKEN
    sample_settings.ws_hardware_token = HW_TOKEN
    sample_settings.ws_host = "127.0.0.1"
    sample_settings.ws_port = 0
    sample_settings.llm_cascade = ["google:gemini-3.8-flash"]
    bus = EventBus()
    agent = TrokoAgent(sample_settings, mock_bridge, event_bus=bus)
    agent._cascade._client = MagicMock()
    agent._initialized = True
    return agent, bus, mock_bridge


@pytest.mark.asyncio
async def test_gui_controller_and_http_server_e2e(sample_settings) -> None:
    agent, bus, mock_bridge = _make_gateway_agent(sample_settings)
    agent._cascade._client.models.generate_content.return_value = make_gemini_response(
        text="Tienes 2 tareas pendientes."
    )
    gw = GatewayServer(agent, sample_settings, event_bus=bus)
    await gw.start()
    ws_url = f"ws://127.0.0.1:{gw.port}"

    gui = GuiClientController(ws_url, token=GUI_TOKEN)
    http_ui = LocalGuiHttpServer(gui, host="127.0.0.1", port=0)
    try:
        await gui.start()
        assert await gui.wait_until_connected(timeout=4.0)
        await http_ui.start()

        # Bootstrap authenticated browser session via tokenized GUI URL (sets HttpOnly SameSite=Strict cookie)
        code, hdrs, html = await _http_call(http_ui.port, "GET", f"/?token={http_ui.auth_token}")
        assert code == 200 and "Troko Desk" in html
        assert "httponly" in hdrs.get("set-cookie", "").lower()
        assert "samesite=strict" in hdrs.get("set-cookie", "").lower()
        assert hdrs.get("x-frame-options") == "DENY"
        assert hdrs.get("cross-origin-resource-policy") == "same-origin"
        assert "access-control-allow-origin" not in hdrs
        cookie_pair = hdrs["set-cookie"].split(";", 1)[0]
        csrf_match = re.search(r'const CSRF_TOKEN = "([^"]+)"', html)
        assert csrf_match is not None
        csrf_token = csrf_match.group(1)
        assert csrf_token == http_ui.csrf_token

        same_origin = f"http://127.0.0.1:{http_ui.port}"
        code, _, _ = await _http_call(
            http_ui.port,
            "POST",
            "/api/message",
            {"text": "¿Qué tareas tengo?"},
            headers={
                "Cookie": cookie_pair,
                "X-Troko-CSRF": csrf_token,
                "Origin": same_origin,
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert code == 200

        snap = {}
        for _ in range(40):
            s_code, _, state_raw = await _http_call(
                http_ui.port,
                "GET",
                "/api/state",
                headers={"Cookie": cookie_pair, "Sec-Fetch-Site": "same-origin"},
            )
            assert s_code == 200
            snap = json.loads(state_raw)
            if any(m.get("role") == "assistant" for m in snap["messages"]):
                break
            await asyncio.sleep(0.05)
        assert any("2 tareas" in m["text"] for m in snap["messages"])

        # Confirmation flow via HTTP UI API using Bearer auth + CSRF headers
        mock_bridge.requires_confirmation.return_value = True
        agent.state_machine.add_pending_call(
            PendingToolCall(id="c-1", name="move_file", args={"src": "~/a", "dst": "~/b"})
        )
        pending = agent.state_machine.pending
        assert pending is not None
        await agent.state_machine.finalize_pending_prompt("¿Confirmo mover a?")
        await bus.publish(
            ConfirmationRequestEvent(
                action_id=pending.action_id,
                prompt_text="¿Confirmo mover a?",
                risk_level="high",
                targets=["move_file"],
            )
        )
        for _ in range(30):
            if gui.pending_confirmation is not None:
                break
            await asyncio.sleep(0.03)
        assert gui.pending_confirmation is not None
        c_code, _, _ = await _http_call(
            http_ui.port,
            "POST",
            "/api/confirm",
            {"action_id": pending.action_id, "approved": True},
            headers=http_ui.auth_headers(csrf=True),
        )
        assert c_code == 200
        for _ in range(40):
            if mock_bridge.call_tool.await_count >= 1 and gui.pending_confirmation is None:
                break
            await asyncio.sleep(0.05)
        mock_bridge.call_tool.assert_awaited()

        # History sync after client message wipe
        gui.messages.clear()
        h_code, _, _ = await _http_call(
            http_ui.port,
            "POST",
            "/api/history",
            {"limit": 10},
            headers=http_ui.auth_headers(csrf=True),
        )
        assert h_code == 200
        for _ in range(40):
            if len(gui.messages) >= 2:
                break
            await asyncio.sleep(0.05)
        assert len(gui.messages) >= 2
    finally:
        await http_ui.stop()
        await gui.stop()
        await gw.stop()


@pytest.mark.asyncio
async def test_gui_http_server_enforces_host_origin_csrf_auth_and_method_separation(
    sample_settings,
) -> None:
    agent, bus, _ = _make_gateway_agent(sample_settings)
    gw = GatewayServer(agent, sample_settings, event_bus=bus)
    await gw.start()
    ws_url = f"ws://127.0.0.1:{gw.port}"
    gui = GuiClientController(ws_url, token=GUI_TOKEN)
    gui.send_message = AsyncMock()  # spy to prove blocked requests never mutate state
    gui.barge_in = AsyncMock()
    http_ui = LocalGuiHttpServer(gui, host="127.0.0.1", port=0)
    try:
        await http_ui.start()
        valid_headers = http_ui.auth_headers(csrf=True)

        # 1. Host header validation & DNS rebinding defense
        for bad_host in (
            f"evil.attacker.com:{http_ui.port}",
            f"192.168.1.50:{http_ui.port}",
            "127.0.0.1:9999",
            "127.0.0.1",
            f"127.0.0.1.evil.com:{http_ui.port}",
        ):
            code, _, body = await _http_call(
                http_ui.port,
                "GET",
                "/api/state",
                headers={**valid_headers, "Host": bad_host},
            )
            assert code == 403, f"Host '{bad_host}' debía rechazarse con 403, dio {code}"
            assert json.loads(body)["error"] == "invalid_host"

        # Missing Host or duplicate Host headers
        code, _, _ = await _http_call(
            http_ui.port, "GET", "/api/state", include_host=False, headers=valid_headers
        )
        assert code == 403
        code, _, _ = await _http_call(
            http_ui.port,
            "GET",
            "/api/state",
            raw_headers=[
                ("Host", f"127.0.0.1:{http_ui.port}"),
                ("Host", f"localhost:{http_ui.port}"),
                ("Authorization", f"Bearer {http_ui.auth_token}"),
            ],
        )
        assert code == 400

        # 2. Unauthorized Origin / Referer / Sec-Fetch-Site rejection
        for bad_origin in (
            "https://evil.com",
            "http://192.168.1.50:8766",
            f"http://localhost:{http_ui.port}",  # different origin from Host 127.0.0.1
            f"http://127.0.0.1:{http_ui.port + 1}",
            "null",
        ):
            code, _, body = await _http_call(
                http_ui.port,
                "POST",
                "/api/message",
                {"text": "pwn"},
                headers={**valid_headers, "Origin": bad_origin},
            )
            assert code == 403
            assert json.loads(body)["error"] == "forbidden_origin"

        code, _, body = await _http_call(
            http_ui.port,
            "POST",
            "/api/message",
            {"text": "pwn"},
            headers={**valid_headers, "Referer": "https://evil.com/csrf.html"},
        )
        assert code == 403
        assert json.loads(body)["error"] == "forbidden_referer"

        for bad_sfs in ("cross-site", "same-site"):
            code, _, body = await _http_call(
                http_ui.port,
                "POST",
                "/api/barge-in",
                {},
                headers={**valid_headers, "Sec-Fetch-Site": bad_sfs},
            )
            assert code == 403
            assert json.loads(body)["error"] == "cross_site_forbidden"

        # 3. Authentication enforcement (no token, wrong token, or query token on API)
        code, hdrs, unauth_html = await _http_call(http_ui.port, "GET", "/")
        assert code == 401
        assert "CSRF_TOKEN" not in unauth_html
        assert "www-authenticate" in hdrs

        code, _, _ = await _http_call(http_ui.port, "GET", "/api/state")
        assert code == 401
        code, _, _ = await _http_call(
            http_ui.port, "GET", f"/api/state?token={http_ui.auth_token}"
        )
        assert code == 401
        code, _, _ = await _http_call(
            http_ui.port,
            "POST",
            "/api/message",
            {"text": "sin auth"},
            headers={"X-Troko-CSRF": http_ui.csrf_token},
        )
        assert code == 401
        code, _, _ = await _http_call(
            http_ui.port,
            "POST",
            "/api/message",
            {"text": "token malo"},
            headers={
                "Authorization": "Bearer wrong-token",
                "X-Troko-CSRF": http_ui.csrf_token,
            },
        )
        assert code == 401

        # 4. CSRF & Content-Type enforcement on state-changing operations
        for write_path in ("/api/message", "/api/confirm", "/api/barge-in", "/api/history"):
            code, _, body = await _http_call(
                http_ui.port,
                "POST",
                write_path,
                {"text": "sin csrf"},
                headers={"Authorization": f"Bearer {http_ui.auth_token}"},
            )
            assert code == 403
            assert json.loads(body)["error"] == "invalid_csrf"

        code, _, _ = await _http_call(
            http_ui.port,
            "POST",
            "/api/message",
            {"text": "csrf incorrecto"},
            headers={
                "Authorization": f"Bearer {http_ui.auth_token}",
                "X-Troko-CSRF": "bad-csrf-token",
            },
        )
        assert code == 403

        # Reject form-encoded CSRF payload on mutating API
        code, _, _ = await _http_call(
            http_ui.port,
            "POST",
            "/api/message",
            "text=csrf",
            headers={**valid_headers, "Content-Type": "application/x-www-form-urlencoded"},
        )
        assert code == 415

        # 5. Read/Write endpoint method separation
        for path, method, expected_allow in (
            ("/api/message", "GET", "POST"),
            ("/api/confirm", "GET", "POST"),
            ("/api/state", "POST", "GET"),
            ("/api/state", "DELETE", "GET"),
            ("/", "POST", "GET"),
        ):
            code, hdrs, _ = await _http_call(
                http_ui.port, method, path, headers=valid_headers
            )
            assert code == 405
            assert hdrs.get("allow") == expected_allow

        gui.send_message.assert_not_awaited()
        gui.barge_in.assert_not_awaited()
    finally:
        await http_ui.stop()
        await gw.stop()


@pytest.mark.asyncio
async def test_hardware_simulator_voice_confirm_oled_tts_and_reconnect(sample_settings) -> None:
    agent, bus, mock_bridge = _make_gateway_agent(sample_settings)
    agent._cascade._client.models.generate_content.return_value = make_gemini_response(
        text="Respuesta hablada para ESP32."
    )
    tts_pcm = b"\x10\x00" * 1600
    gw = GatewayServer(
        agent,
        sample_settings,
        event_bus=bus,
        transcribe_pcm=AsyncMock(return_value="Hola Troko"),
        synthesize_pcm=AsyncMock(return_value=tts_pcm),
    )
    await gw.start()
    ws_url = f"ws://127.0.0.1:{gw.port}"

    hw = HardwareSimulator(ws_url, token=HW_TOKEN, reconnect_min_delay=0.1)
    try:
        await hw.start()
        assert await hw.wait_until_connected(timeout=4.0)
        assert hw.telemetry.oled_expression == "neutral"

        # Simulate hardware sending 16kHz PCM audio and receiving synthesized TTS frames
        sent_frames = await hw.send_synthetic_voice(duration_ms=100)
        assert sent_frames >= 3
        for _ in range(50):
            if hw.telemetry.tts_utterances_received >= 1:
                break
            await asyncio.sleep(0.05)
        assert hw.telemetry.tts_utterances_received == 1
        assert hw.received_tts_utterances[0] == tts_pcm

        # Simulate pending confirmation + hardware physical button press
        agent.state_machine.add_pending_call(
            PendingToolCall(id="hw-c1", name="trash_file", args={"path": "~/tmp.txt"})
        )
        pending = agent.state_machine.pending
        assert pending is not None
        await agent.state_machine.finalize_pending_prompt("¿Mando tmp.txt a la papelera?")
        await bus.publish(
            ConfirmationRequestEvent(
                action_id=pending.action_id,
                prompt_text="¿Mando tmp.txt a la papelera?",
                risk_level="high",
                targets=["trash_file"],
            )
        )
        for _ in range(30):
            if hw.telemetry.pending_action_id == pending.action_id:
                break
            await asyncio.sleep(0.03)
        assert hw.telemetry.oled_expression == "curious"
        assert await hw.press_confirm_button() is True
        for _ in range(40):
            if mock_bridge.call_tool.await_count >= 1:
                break
            await asyncio.sleep(0.05)
        mock_bridge.call_tool.assert_awaited()

        # Verify automatic reconnection when gateway drops and returns
        port = gw.port
        await gw.stop()
        for _ in range(30):
            if not hw.is_connected:
                break
            await asyncio.sleep(0.03)
        sample_settings.ws_port = port
        gw2 = GatewayServer(agent, sample_settings, event_bus=bus)
        await gw2.start()
        try:
            assert await hw.wait_until_connected(timeout=4.0)
            assert hw.telemetry.reconnect_count >= 1
        finally:
            await gw2.stop()
    finally:
        await hw.stop()


@pytest.mark.asyncio
async def test_gateway_rejects_bad_token_and_handshake_timeout(sample_settings) -> None:
    agent, bus, _ = _make_gateway_agent(sample_settings)
    gw = GatewayServer(agent, sample_settings, event_bus=bus)
    gw._hello_timeout_seconds = 0.2
    await gw.start()
    ws_url = f"ws://127.0.0.1:{gw.port}"
    try:
        bad_client = TrokoWSClient(
            ws_url, role="gui", device_id="bad-gui", token="wrong-token-0123456789abcdef012345"
        )
        await bad_client.start()
        assert await bad_client.wait_until_connected(timeout=3.0) is False
        assert bad_client.connection_state == "auth_failed"
        await bad_client.stop()

        async with ws_connect(ws_url) as raw_ws:
            await asyncio.wait_for(raw_ws.wait_closed(), timeout=2.0)
            assert raw_ws.close_code == 4401
    finally:
        await gw.stop()


@pytest.mark.asyncio
async def test_cli_redaction_filter_and_loopback_token_validation(sample_settings) -> None:
    _install_log_redaction()
    rec = logging.LogRecord(
        "troko_agent.test_redaction",
        logging.INFO,
        __file__,
        1,
        "Bearer my-secret-token key=%s",
        ("gsk_AbCdEfGhIjKlMnOpQrStUvWx",),
        None,
    )
    RedactingLogFilter().filter(rec)
    assert "my-secret-token" not in rec.msg
    assert "gsk_" not in str(rec.args)

    with pytest.raises(ConfigError, match="no uses --no-ws"):
        await cli_run(text_mode=True, enable_ws=False, gui_mode=True)

    sample_settings.ws_host = "0.0.0.0"
    with pytest.raises(ConfigError, match="WS_GUI_TOKEN"):
        _ensure_client_token(sample_settings, "ws_gui_token", "--gui")

    with pytest.raises(ValueError, match="loopback"):
        LocalGuiHttpServer(GuiClientController("ws://127.0.0.1:8765", token=GUI_TOKEN), host="0.0.0.0")
