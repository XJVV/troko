"""Unit tests for troko_agent.config."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from troko_agent.config import DEFAULT_LLM_CASCADE, ConfigError, Settings


class TestSettingsDefaults:
    def test_loads_api_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GEMINI_API_KEY", "k-123")
        s = Settings(_env_file=None, gemini_api_key="k-123")
        assert s.gemini_api_key == "k-123"

    def test_default_sample_rate(self, sample_settings: Settings) -> None:
        assert sample_settings.sample_rate == 16_000

    def test_default_silence_threshold(self, sample_settings: Settings) -> None:
        assert sample_settings.silence_threshold == 0.018

    def test_default_whisper_model(self, sample_settings: Settings) -> None:
        assert sample_settings.whisper_model == "small"

    def test_default_gemini_model(self, sample_settings: Settings) -> None:
        assert sample_settings.gemini_model == "gemini-3.5-flash"

    def test_default_thinking_budget(self, sample_settings: Settings) -> None:
        assert sample_settings.gemini_thinking_budget == 0

    def test_default_piper_length_scale(self, sample_settings: Settings) -> None:
        assert sample_settings.piper_length_scale == 0.88

    def test_hardened_gemini_defaults(self, sample_settings: Settings) -> None:
        assert sample_settings.gemini_timeout == 30_000
        assert sample_settings.gemini_attempts == 3

    def test_whisper_initial_prompt_has_domain_terms(self, sample_settings: Settings) -> None:
        for term in (
            "Troko",
            "VitaOS",
            "Obsidian",
            "Inbox",
            "KiCad",
            "Antigravity",
            "Ghostty",
            "Helium",
            "Neovim",
            "Spotify",
            "System of a Down",
            "Toxicity",
            "Chop Suey",
            "Julio",
        ):
            assert term in sample_settings.whisper_initial_prompt

    def test_exit_keywords_contains_adios(self, sample_settings: Settings) -> None:
        assert "adiós" in sample_settings.exit_keywords

    def test_system_prompt_mentions_troko(self, sample_settings: Settings) -> None:
        assert "Troko" in sample_settings.system_prompt

    def test_system_prompt_forbids_auto_confirm(self, sample_settings: Settings) -> None:
        assert "No confirmes ni descartes" in sample_settings.system_prompt

    def test_system_prompt_includes_spanglish_and_spotify_hints(
        self, sample_settings: Settings
    ) -> None:
        assert "kitkat" in sample_settings.system_prompt
        assert "antigravity" in sample_settings.system_prompt
        assert "spotify:search:" in sample_settings.system_prompt


class TestSettingsValidation:
    def test_missing_api_key_raises(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        # Prevent pydantic-settings from reading the real .env file
        monkeypatch.chdir(tmp_path)
        with pytest.raises(Exception):
            Settings()


def _write_servers(path: Path, servers: object) -> Path:
    path.write_text(json.dumps({"servers": servers}))
    return path


class TestMcpServers:
    def test_default_servers_file_is_servers_json(self, sample_settings: Settings) -> None:
        assert Settings(_env_file=None, gemini_api_key="k").mcp_servers_file == Path("servers.json")

    def test_falls_back_to_vitaos_when_file_is_missing(self, sample_settings: Settings) -> None:
        assert not sample_settings.mcp_servers_file.exists()
        (server,) = sample_settings.load_mcp_servers()

        assert server.name == "vitaos"
        assert server.enabled is True
        assert server.venv == sample_settings.mcp_server_venv
        assert server.module == sample_settings.mcp_server_module
        assert server.cwd == sample_settings.mcp_server_cwd
        assert server.src == sample_settings.mcp_server_src

    def test_loads_servers_from_file(self, sample_settings: Settings, tmp_path: Path) -> None:
        sample_settings.mcp_servers_file = _write_servers(
            tmp_path / "servers.json",
            [
                {"name": "vitaos", "venv": "/abs/py", "module": "mcp_vitaos.server", "cwd": "/abs"},
                {
                    "name": "pc",
                    "venv": "/abs/pc/py",
                    "module": "mcp_pc_control.server",
                    "cwd": "/abs/pc",
                    "src": "/abs/pc/src",
                    "enabled": False,
                    "env": {"TROKO_SAFE_DIRS": "~/Descargas"},
                },
            ],
        )
        vitaos, pc = sample_settings.load_mcp_servers()

        assert (vitaos.name, vitaos.enabled, vitaos.src, vitaos.env) == ("vitaos", True, None, {})
        assert pc.enabled is False
        assert pc.src == Path("/abs/pc/src")
        assert pc.env == {"TROKO_SAFE_DIRS": "~/Descargas"}

    def test_relative_paths_resolve_against_the_file_not_the_cwd(
        self, sample_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        agent_dir = tmp_path / "troko-agent"
        agent_dir.mkdir()
        sample_settings.mcp_servers_file = _write_servers(
            agent_dir / "servers.json",
            [
                {
                    "name": "vitaos",
                    "venv": "../mcp-vitaos/.venv/bin/python",
                    "module": "mcp_vitaos.server",
                    "cwd": "../mcp-vitaos",
                    "src": "../mcp-vitaos/src",
                }
            ],
        )
        elsewhere = tmp_path / "otro-lugar"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)

        (server,) = sample_settings.load_mcp_servers()

        assert server.venv == tmp_path / "mcp-vitaos" / ".venv" / "bin" / "python"
        assert server.cwd == tmp_path / "mcp-vitaos"
        assert server.src == tmp_path / "mcp-vitaos" / "src"

    @pytest.mark.parametrize(
        ("content", "fragment"),
        [
            ("{ no es json", "servers.json"),
            ('{"servers": [{"name": "pc", "venv": "/p", "cwd": "/c"}]}', "servers.0.module"),
            (
                '{"servers": [{"name": "pc", "venv": "/p", "module": "m", "cwd": "/c",'
                ' "enable": false}]}',
                "servers.0.enable",
            ),
            (
                '{"servers": [{"name": "1pc", "venv": "/p", "module": "m", "cwd": "/c"}]}',
                "servers.0.name",
            ),
            ('{"servidores": []}', "servers"),
        ],
    )
    def test_invalid_file_raises_readable_config_error(
        self, sample_settings: Settings, tmp_path: Path, content: str, fragment: str
    ) -> None:
        bad = tmp_path / "servers.json"
        bad.write_text(content)
        sample_settings.mcp_servers_file = bad

        with pytest.raises(ConfigError) as exc_info:
            sample_settings.load_mcp_servers()

        assert str(bad) in str(exc_info.value)
        assert fragment in str(exc_info.value)

    def test_duplicate_server_names_are_rejected(
        self, sample_settings: Settings, tmp_path: Path
    ) -> None:
        one = {"name": "pc", "venv": "/p", "module": "m", "cwd": "/c"}
        sample_settings.mcp_servers_file = _write_servers(tmp_path / "servers.json", [one, one])

        with pytest.raises(ConfigError, match="repetido"):
            sample_settings.load_mcp_servers()


class TestLlmCascadeSettings:
    def test_groq_is_off_unless_a_key_is_configured(self, sample_settings: Settings) -> None:
        assert Settings(_env_file=None, gemini_api_key="k").groq_api_key is None
        assert sample_settings.max_history_messages == 8
        assert sample_settings.groq_timeout == 20.0

    def test_cascade_can_be_overridden_from_the_environment_as_json(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GROQ_API_KEY", "gsk_x")
        monkeypatch.setenv("LLM_CASCADE", '["groq:openai/gpt-oss-120b", "gemma-4-31b-it"]')
        settings = Settings(_env_file=None, gemini_api_key="k")

        assert [c.key for c in settings.resolve_llm_cascade()] == [
            "groq:openai/gpt-oss-120b",
            "google:gemma-4-31b-it",  # a bare model name means Google
        ]

    def test_default_cascade_excludes_invalid_gemini_35_flash_lite(
        self, sample_settings: Settings
    ) -> None:
        assert "google:gemini-3.5-flash-lite" not in DEFAULT_LLM_CASCADE
        resolved = [c.key for c in sample_settings.resolve_llm_cascade()]
        assert "google:gemini-3.5-flash-lite" not in resolved
        assert resolved == [
            "google:gemini-3.1-flash-lite",
            "google:gemini-2.5-flash-lite",
            "google:gemma-4-31b-it",
        ]


class TestShippedServersJson:
    def test_lists_vitaos_and_pc_with_paths_relative_to_the_file(
        self, sample_settings: Settings
    ) -> None:
        shipped = Path(__file__).resolve().parent.parent / "servers.json"
        sample_settings.mcp_servers_file = shipped

        servers = {server.name: server for server in sample_settings.load_mcp_servers()}

        assert {"vitaos", "pc", "browser", "integrations"} <= servers.keys()
        pc = servers["pc"]
        assert pc.module == "mcp_pc_control.server"
        assert pc.venv == shipped.parent.parent / "mcp-pc-control/.venv/bin/python"
        assert pc.cwd == shipped.parent.parent / "mcp-pc-control"
        assert pc.enabled is True
        assert servers["browser"].enabled is False
        assert servers["integrations"].enabled is False


class TestSystemPromptForPcControl:
    def test_tells_the_model_to_call_destructive_tools_and_let_the_system_ask(
        self, sample_settings: Settings
    ) -> None:
        prompt = sample_settings.system_prompt
        assert "CONFIRMACIÓN REQUERIDA" in prompt
        assert "llama a la herramienta directamente, sin preguntar antes" in prompt
        assert "Tras propose_organize llama enseguida a apply_organize" in prompt

    def test_points_each_job_to_its_tool(self, sample_settings: Settings) -> None:
        prompt = sample_settings.system_prompt
        for tool in ("open_target", "media_control", "system_control", "trash_file", "find_files"):
            assert tool in prompt
        assert "open_app" not in prompt  # renamed to open_target

    def test_study_records_keep_their_own_confirmation_rule(
        self, sample_settings: Settings
    ) -> None:
        assert "No confirmes ni descartes por tu cuenta" in sample_settings.system_prompt

    def test_system_prompt_covers_markdown_reading_and_semantic_vitaos_organization(
        self, sample_settings: Settings
    ) -> None:
        prompt = sample_settings.system_prompt
        for tool in ("read_note", "read_text_file", "list_vault", "list_dir", "move_file"):
            assert tool in prompt
        assert "00 System" in prompt

    def test_system_prompt_enforces_explicit_paths_scope_and_ok_true_verification(
        self, sample_settings: Settings
    ) -> None:
        prompt = sample_settings.system_prompt
        assert "mcp-pc-control" in prompt
        assert "propose_organize" in prompt
        assert "~/Documentos/VitaOS/E.A.E.P.pdf" in prompt
        assert "~/Documentos/VitaOS/05 References/E.A.E.P.pdf" in prompt
        assert "rutas explícitas completas" in prompt
        assert "rutas relativas cortas" in prompt
        assert "nunca ejecutes propose_organize sobre ~/Descargas" in prompt
        assert "ok=True" in prompt

    def test_gateway_and_budget_defaults(self, sample_settings: Settings) -> None:
        assert sample_settings.ws_host == "127.0.0.1"
        assert sample_settings.ws_port == 8765
        assert sample_settings.ws_heartbeat_interval == 5.0
        assert sample_settings.max_tool_iterations == 12
        assert sample_settings.groq_tpm_limit == 7500
        assert sample_settings.listen_timeout_seconds == 10.0


def test_mcp_server_env_rejects_inline_secret_values(tmp_path):
    from troko_agent.config import MCPServerConfig
    import pytest
    with pytest.raises(ValueError, match="must reference an external environment variable"):
        MCPServerConfig(name="integrations", venv=tmp_path / "python", module="m", cwd=tmp_path, env={"API_TOKEN": "hard-coded-secret"})

def test_mcp_server_env_accepts_external_secret_reference(tmp_path):
    from troko_agent.config import MCPServerConfig
    server = MCPServerConfig(name="integrations", venv=tmp_path / "python", module="m", cwd=tmp_path, env={"API_TOKEN": "${TOKEN?}"})
    assert server.env["API_TOKEN"] == "${TOKEN?}"
