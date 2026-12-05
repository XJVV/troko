"""Unit & live loopback WebSocket tests for gateway/protocol.py and gateway/ws_server.py."""

from __future__ import annotations

import asyncio
import json
import struct
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from google.genai import types
from troko_agent.agent import TrokoAgent
from troko_agent.core.events import AgentState, EventBus
from troko_agent.gateway.protocol import (
    AUDIO_FRAME_BYTES,
    FLAG_BARGE_IN,
    FLAG_BOS,
    FLAG_EOS,
    HEADER_SIZE,
    STREAM_MIC_IN,
    STREAM_TTS_OUT,
    HelloMessage,
    ProtocolError,
    chunk_pcm_frames,
    pack_audio_frame,
    parse_client_message,
    should_deliver_to_role,
    unpack_audio_frame,
)
from troko_agent.gateway.ws_server import ConnectedClient, GatewayServer, _build_tls_context
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed

from tests.conftest import make_gemini_response

GUI_TEST_TOKEN = "gui-test-token-gui-0123456789abcdef0123456789abcdef"
HARDWARE_TEST_TOKEN = "hardware-test-token-esp32-0123456789abcdef0123456789abcdef"


class TestBinaryAudioProtocol:
    def test_header_is_4_bytes_little_endian_and_payload_is_1024_bytes(self) -> None:
        pcm = b"\x01\x00" * 512  # 512 samples int16 = 1024 bytes (32 ms at 16 kHz)
        raw = pack_audio_frame(STREAM_MIC_IN, FLAG_BOS | FLAG_EOS, 42, pcm)
        assert len(raw) == HEADER_SIZE + AUDIO_FRAME_BYTES
        assert raw[:4] == struct.pack("<BBH", STREAM_MIC_IN, FLAG_BOS | FLAG_EOS, 42)

        frame = unpack_audio_frame(raw)
        assert frame.stream_type == STREAM_MIC_IN
        assert frame.is_bos is True
        assert frame.is_eos is True
        assert frame.is_barge_in is False
        assert frame.seq_num == 42
        assert frame.payload == pcm

    def test_chunk_pcm_frames_splits_with_bos_eos_and_wrapping_seq(self) -> None:
        pcm = b"\x02\x00" * 1200  # 2400 bytes -> 1024 + 1024 + 352
        frames = chunk_pcm_frames(pcm, stream_type=STREAM_TTS_OUT, start_seq=65535)
        assert len(frames) == 3

        f0 = unpack_audio_frame(frames[0])
        f1 = unpack_audio_frame(frames[1])
        f2 = unpack_audio_frame(frames[2])

        assert (f0.seq_num, f0.is_bos, f0.is_eos, len(f0.payload)) == (65535, True, False, 1024)
        assert (f1.seq_num, f1.is_bos, f1.is_eos, len(f1.payload)) == (0, False, False, 1024)
        assert (f2.seq_num, f2.is_bos, f2.is_eos, len(f2.payload)) == (1, False, True, 352)

    def test_rejects_short_or_invalid_frames_and_invalid_json(self) -> None:
        with pytest.raises(ProtocolError):
            unpack_audio_frame(b"\x01\x00")
        with pytest.raises(ProtocolError):
            unpack_audio_frame(b"\x99\x00\x00\x00")
        with pytest.raises(ProtocolError):
            parse_client_message("{broken")
        with pytest.raises(ProtocolError):
            parse_client_message(
                json.dumps({"type": "confirmation_response", "decision": "approve"})
            )

    def test_role_filtering_matches_contract(self) -> None:
        for evt in ("state_change", "barge_in", "confirmation_request", "confirmation_response", "ping"):
            assert should_deliver_to_role("hardware", evt) is True
            assert should_deliver_to_role("gui", evt) is True

        for heavy in ("transcript", "assistant_text", "tool_event"):
            assert should_deliver_to_role("hardware", heavy) is False
            assert should_deliver_to_role("gui", heavy) is True
            assert should_deliver_to_role("cli", heavy) is True

        hello = parse_client_message(
            json.dumps(
                {
                    "type": "hello",
                    "role": "hardware",
                    "token": HARDWARE_TEST_TOKEN,
                    "device_id": "troko-desk-s3-01",
                    "capabilities": ["audio_in_16k", "audio_out_16k", "oled_128x64", "ws2812_16"],
                }
            )
        )
        assert isinstance(hello, HelloMessage)
        assert hello.device_id == "troko-desk-s3-01"


@pytest.fixture()
def ws_agent(sample_settings) -> TrokoAgent:
    sample_settings.llm_cascade = ["google:gemini-3.8-flash"]
    sample_settings.ws_host = "127.0.0.1"
    sample_settings.ws_port = 0  # ephemeral port in tests
    sample_settings.ws_heartbeat_interval = 0.0  # disable periodic timer noise unless tested
    sample_settings.ws_gui_token = GUI_TEST_TOKEN
    sample_settings.ws_hardware_token = HARDWARE_TEST_TOKEN

    bridge = AsyncMock()
    bridge.connect = AsyncMock(return_value=[types.Tool(function_declarations=[])])
    bridge.close = AsyncMock()
    bridge.call_tool = AsyncMock(return_value='{"ok": true, "trashed": "~/a.txt"}')
    bridge.requires_confirmation = MagicMock(side_effect=lambda name: name == "trash_file")
    bridge.server_for = MagicMock(return_value="pc")

    bus = EventBus()
    agent = TrokoAgent(sample_settings, bridge, event_bus=bus)
    agent._cascade._client = MagicMock()
    agent._initialized = True
    return agent


async def _recv_until(ws, predicate, *, timeout: float = 3.0) -> list:
    received = []
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        rem = max(0.05, deadline - asyncio.get_running_loop().time())
        msg = await asyncio.wait_for(ws.recv(), timeout=rem)
        received.append(msg)
        if predicate(received, msg):
            return received
    raise TimeoutError(f"Did not satisfy predicate; received={received!r}")


class TestGatewayAudioLimits:
    @pytest.mark.asyncio
    async def test_oversized_audio_utterance_closes_client_and_clears_buffer(
        self, ws_agent: TrokoAgent, sample_settings
    ) -> None:
        sample_settings.max_record_seconds = 1
        gw = GatewayServer(ws_agent, sample_settings)
        conn = AsyncMock()
        client = ConnectedClient(conn=conn, registered=True)
        oversized_pcm = bytes(16_000 * 2 + 2)

        await gw._handle_binary(
            client,
            pack_audio_frame(STREAM_MIC_IN, FLAG_BOS, 0, oversized_pcm),
        )

        conn.close.assert_awaited_once_with(
            code=4409, reason="Audio utterance exceeds the configured limit"
        )
        assert client.rx_pcm_buffer == bytearray()

class TestGatewayTLS:
    @pytest.mark.asyncio
    async def test_external_bind_requires_tls(self, ws_agent: TrokoAgent, sample_settings) -> None:
        sample_settings.ws_host = "0.0.0.0"
        gw = GatewayServer(ws_agent, sample_settings)
        with pytest.raises(RuntimeError, match="sin TLS"):
            await gw.start()

    @pytest.mark.asyncio
    async def test_tls_certificate_and_key_must_be_configured_together(
        self, ws_agent: TrokoAgent, sample_settings, tmp_path
    ) -> None:
        sample_settings.ws_tls_certfile = tmp_path / "cert.pem"
        gw = GatewayServer(ws_agent, sample_settings)
        with pytest.raises(RuntimeError, match="both WS_TLS_CERTFILE and WS_TLS_KEYFILE"):
            await gw.start()

    def test_tls_context_loads_certificate_and_enforces_tls_12(self, monkeypatch, tmp_path) -> None:
        context = MagicMock()
        factory = MagicMock(return_value=context)
        monkeypatch.setattr("troko_agent.gateway.ws_server.ssl.SSLContext", factory)
        result = _build_tls_context(tmp_path / "cert.pem", tmp_path / "key.pem")
        assert result is context
        assert context.minimum_version.name == "TLSv1_2"
        context.load_cert_chain.assert_called_once_with(
            certfile=str(tmp_path / "cert.pem"), keyfile=str(tmp_path / "key.pem")
        )

class TestGatewayServerLoopback:
    @pytest.mark.asyncio
    async def test_gateway_rejects_connections_without_authentication(
        self, ws_agent: TrokoAgent, sample_settings
    ) -> None:
        gw = GatewayServer(ws_agent, sample_settings)
        await gw.start()
        try:
            async with ws_connect(f"ws://127.0.0.1:{gw.port}") as ws:
                await ws.send(json.dumps({"type": "user_text", "text": "sin autenticar"}))
                with pytest.raises(ConnectionClosed) as exc_info:
                    await asyncio.wait_for(ws.recv(), timeout=2.0)
                assert exc_info.value.rcvd.code == 4401
        finally:
            await gw.stop()


    @pytest.mark.asyncio
    async def test_gateway_rejects_binary_audio_before_authentication(
        self, ws_agent: TrokoAgent, sample_settings
    ) -> None:
        gw = GatewayServer(ws_agent, sample_settings)
        await gw.start()
        try:
            async with ws_connect(f"ws://127.0.0.1:{gw.port}") as ws:
                await ws.send(pack_audio_frame(STREAM_MIC_IN, FLAG_BOS | FLAG_EOS, 0, b"\\x00" * 32))
                with pytest.raises(ConnectionClosed) as exc_info:
                    await asyncio.wait_for(ws.recv(), timeout=2.0)
                assert exc_info.value.rcvd.code == 4401
        finally:
            await gw.stop()

    @pytest.mark.asyncio
    async def test_gateway_rejects_role_spoofing_with_another_roles_token(
        self, ws_agent: TrokoAgent, sample_settings
    ) -> None:
        gw = GatewayServer(ws_agent, sample_settings)
        await gw.start()
        try:
            async with ws_connect(f"ws://127.0.0.1:{gw.port}") as ws:
                await ws.send(json.dumps({
                    "type": "hello",
                    "role": "hardware",
                    "token": sample_settings.ws_gui_token,
                    "device_id": "spoofed-hardware",
                }))
                with pytest.raises(ConnectionClosed) as exc_info:
                    await asyncio.wait_for(ws.recv(), timeout=2.0)
                assert exc_info.value.rcvd.code == 4403
                assert gw.clients == []
        finally:
            await gw.stop()


    @pytest.mark.asyncio
    async def test_gateway_refuses_short_authentication_tokens(
        self, ws_agent: TrokoAgent, sample_settings
    ) -> None:
        sample_settings.ws_gui_token = "too-short"
        gw = GatewayServer(ws_agent, sample_settings)
        with pytest.raises(RuntimeError, match="at least 32 characters"):
            await gw.start()

    @pytest.mark.asyncio
    async def test_gateway_refuses_to_start_without_any_auth_token(
        self, ws_agent: TrokoAgent, sample_settings
    ) -> None:
        sample_settings.ws_gui_token = None
        sample_settings.ws_hardware_token = None
        gw = GatewayServer(ws_agent, sample_settings)
        with pytest.raises(RuntimeError, match="authentication is required"):
            await gw.start()

    @pytest.mark.asyncio
    async def test_role_multiplexing_binary_audio_and_tts_streaming(
        self, ws_agent: TrokoAgent, sample_settings
    ) -> None:
        ws_agent._cascade._client.models.generate_content.return_value = make_gemini_response(
            text="Hola desde Troko."
        )

        async def fake_stt(audio: np.ndarray) -> str:
            assert audio.dtype == np.float32
            assert audio.size == 512
            return "Hola Troko"

        async def fake_tts(text: str) -> bytes:
            assert text == "Hola desde Troko."
            return b"\x11\x22" * 600  # 1200 bytes -> 2 binary frames (1024 + 176)

        gw = GatewayServer(
            ws_agent,
            sample_settings,
            transcribe_pcm=fake_stt,
            synthesize_pcm=fake_tts,
        )
        await gw.start()
        url = f"ws://127.0.0.1:{gw.port}"
        try:
            async with (
                ws_connect(url) as hw_ws,
                ws_connect(url) as gui_ws,
            ):
                await hw_ws.send(
                    json.dumps(
                        {
                            "type": "hello",
                            "role": "hardware",
                    "token": HARDWARE_TEST_TOKEN,
                            "device_id": "troko-desk-s3-01",
                            "capabilities": ["audio_in_16k", "audio_out_16k", "oled_128x64"],
                        }
                    )
                )
                await gui_ws.send(
                    json.dumps(
                        {
                            "type": "hello",
                            "role": "gui",
                            "token": GUI_TEST_TOKEN,
                            "device_id": "fedora-overlay-01",
                            "capabilities": ["ui"],
                        }
                    )
                )

                # Both receive immediate IDLE state_change snapshot.
                hw_snap = json.loads(await asyncio.wait_for(hw_ws.recv(), timeout=2.0))
                gui_snap = json.loads(await asyncio.wait_for(gui_ws.recv(), timeout=2.0))
                assert hw_snap["type"] == "state_change" and hw_snap["state"] == "IDLE"
                assert hw_snap["expression"] == "neutral"
                assert gui_snap["type"] == "state_change" and gui_snap["state"] == "IDLE"

                # Hardware sends 1 binary mic frame (512 int16 samples = 1024 bytes) with BOS|EOS.
                pcm_in = struct.pack("<512h", *([1000] * 512))
                await hw_ws.send(pack_audio_frame(STREAM_MIC_IN, FLAG_BOS | FLAG_EOS, 0, pcm_in))

                # GUI receives transcript + assistant_text + state changes.
                gui_msgs = await _recv_until(
                    gui_ws,
                    lambda msgs, last: (
                        isinstance(last, str)
                        and json.loads(last).get("type") == "assistant_text"
                    ),
                )
                gui_types = [json.loads(m)["type"] for m in gui_msgs if isinstance(m, str)]
                assert "transcript" in gui_types
                assert "assistant_text" in gui_types

                # Hardware receives binary 0x02 TTS audio frames, and NEVER transcript/assistant_text.
                hw_msgs = await _recv_until(
                    hw_ws,
                    lambda msgs, last: (
                        isinstance(last, bytes) and unpack_audio_frame(last).is_eos
                    ),
                )
                hw_json_types = [json.loads(m)["type"] for m in hw_msgs if isinstance(m, str)]
                assert "transcript" not in hw_json_types
                assert "assistant_text" not in hw_json_types
                assert "state_change" in hw_json_types

                bin_frames = [unpack_audio_frame(m) for m in hw_msgs if isinstance(m, bytes)]
                assert [len(f.payload) for f in bin_frames] == [1024, 176]
                assert bin_frames[0].stream_type == STREAM_TTS_OUT
                assert bin_frames[0].is_bos is True and bin_frames[-1].is_eos is True
        finally:
            await gw.stop()

    @pytest.mark.asyncio
    async def test_silence_audio_transitions_silently_to_idle_without_synthetic_text(
        self, ws_agent: TrokoAgent, sample_settings
    ) -> None:
        async def empty_stt(audio: np.ndarray) -> str:
            return ""

        gw = GatewayServer(ws_agent, sample_settings, transcribe_pcm=empty_stt)
        await gw.start()
        url = f"ws://127.0.0.1:{gw.port}"
        try:
            async with ws_connect(url) as gui_ws:
                await gui_ws.send(
                    json.dumps({
                        "type": "hello",
                        "role": "gui",
                        "token": GUI_TEST_TOKEN,
                        "device_id": "gui-1",
                    })
                )
                await asyncio.wait_for(gui_ws.recv(), timeout=2.0)  # IDLE snapshot

                pcm_silence = b"\x00" * 1024
                await gui_ws.send(pack_audio_frame(STREAM_MIC_IN, FLAG_BOS | FLAG_EOS, 1, pcm_silence))

                msgs = await _recv_until(
                    gui_ws,
                    lambda items, last: (
                        isinstance(last, str)
                        and json.loads(last).get("type") == "state_change"
                        and json.loads(last).get("state") == "IDLE"
                        and any(json.loads(x).get("state") == "TRANSCRIBING" for x in items)
                    ),
                )
                types_seen = [json.loads(m)["type"] for m in msgs if isinstance(m, str)]
                assert "transcript" not in types_seen
                assert "assistant_text" not in types_seen
                assert ws_agent.history.messages == []
                ws_agent._cascade._client.models.generate_content.assert_not_called()
        finally:
            await gw.stop()

    @pytest.mark.asyncio
    async def test_gui_confirmation_response_barge_in_and_ping_pong(
        self, ws_agent: TrokoAgent, sample_settings
    ) -> None:
        ws_agent._cascade._client.models.generate_content.side_effect = [
            make_gemini_response(function_calls=[("trash_file", {"path": "~/a.txt"})]),
            make_gemini_response(text="¿Mando ~/a.txt a la papelera?"),
        ]

        gw = GatewayServer(ws_agent, sample_settings)
        await gw.start()
        url = f"ws://127.0.0.1:{gw.port}"
        try:
            async with ws_connect(url) as gui_ws:
                await gui_ws.send(
                    json.dumps({"type": "hello", "role": "gui",
                            "token": GUI_TEST_TOKEN, "device_id": "gui-1"})
                )
                await asyncio.wait_for(gui_ws.recv(), timeout=2.0)

                # Ping -> Pong
                await gui_ws.send(json.dumps({"type": "ping", "ts_ms": 12345}))
                pong = json.loads(await asyncio.wait_for(gui_ws.recv(), timeout=2.0))
                assert pong == {"type": "pong", "ts_ms": 12345}

                # Trigger destructive tool via WS user_text
                await gui_ws.send(json.dumps({"type": "user_text", "text": "Borra a.txt"}))
                msgs = await _recv_until(
                    gui_ws,
                    lambda items, last: (
                        json.loads(last).get("type") == "assistant_text"
                        and any(json.loads(x).get("type") == "confirmation_request" for x in items)
                    ),
                )
                conf_req = next(
                    json.loads(m) for m in msgs if json.loads(m).get("type") == "confirmation_request"
                )
                action_id = conf_req["action_id"]
                assert conf_req["targets"] == ["~/a.txt"]

                # GUI approves with button click -> confirmation_response executes held tool!
                await gui_ws.send(
                    json.dumps(
                        {
                            "type": "confirmation_response",
                            "action_id": action_id,
                            "decision": "approve",
                            "source": "gui",
                        }
                    )
                )
                await _recv_until(
                    gui_ws,
                    lambda items, last: (
                        json.loads(last).get("type") == "assistant_text"
                        and "mandé" in json.loads(last).get("text", "").lower()
                    ),
                )
                ws_agent._bridge.call_tool.assert_awaited_once_with(
                    "trash_file", {"path": "~/a.txt"}
                )

                # Barge-in event broadcast
                await gui_ws.send(json.dumps({"type": "barge_in", "reason": "button_press"}))
                await _recv_until(
                    gui_ws,
                    lambda items, last: json.loads(last).get("type") == "barge_in",
                )
                assert ws_agent.state == AgentState.LISTENING
        finally:
            await gw.stop()

    @pytest.mark.asyncio
    async def test_binary_barge_in_flag_aborts_active_tts_streaming(
        self, ws_agent: TrokoAgent, sample_settings
    ) -> None:
        ws_agent._cascade._client.models.generate_content.return_value = make_gemini_response(
            text="Texto largo."
        )
        tts_started = asyncio.Event()

        async def slow_tts(text: str) -> bytes:
            tts_started.set()
            await asyncio.sleep(5.0)
            return b"\x00" * 2048

        gw = GatewayServer(ws_agent, sample_settings, synthesize_pcm=slow_tts)
        await gw.start()
        url = f"ws://127.0.0.1:{gw.port}"
        try:
            async with ws_connect(url) as hw_ws:
                await hw_ws.send(
                    json.dumps(
                        {
                            "type": "hello",
                            "role": "hardware",
                            "token": HARDWARE_TEST_TOKEN,
                            "device_id": "s3",
                            "capabilities": ["audio_in_16k", "audio_out_16k"],
                        }
                    )
                )
                await asyncio.wait_for(hw_ws.recv(), timeout=2.0)  # IDLE

                await ws_agent.process_turn("Hola")
                await asyncio.wait_for(tts_started.wait(), timeout=2.0)

                # Send binary mic frame with BARGE_IN flag -> aborts slow_tts immediately!
                await hw_ws.send(
                    pack_audio_frame(STREAM_MIC_IN, FLAG_BOS | FLAG_BARGE_IN, 0, b"\x00" * 1024)
                )
                msgs = await _recv_until(
                    hw_ws,
                    lambda items, last: isinstance(last, str)
                    and json.loads(last).get("type") == "barge_in",
                )
                assert all(not isinstance(m, bytes) for m in msgs)
        finally:
            await gw.stop()
