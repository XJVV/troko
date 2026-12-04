import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from mcp_pc_control.config import AppSpec, TargetsPolicy
from mcp_pc_control.errors import PlanError, PolicyError
from mcp_pc_control.policy import PathPolicy
from mcp_pc_control.targets import open_target

TOOLS = {"xdg-open", "gtk-launch", "gio", "ghostty"}


class Env:
    """A launcher stand-in: nothing real is ever started."""

    def __init__(self, tmp_path: Path, tools: set[str] | None = None, exit_code: int = 0) -> None:
        self.popen = MagicMock()
        self.popen.return_value.wait.return_value = exit_code
        self.run = MagicMock(return_value=MagicMock(returncode=1))  # pgrep: not running
        self.which = lambda name: f"/usr/bin/{name}" if name in (TOOLS if tools is None else tools) else None
        self.apps_dir = tmp_path / "applications"

    def desktop(self, filename: str, body: str) -> None:
        self.apps_dir.mkdir(parents=True, exist_ok=True)
        (self.apps_dir / filename).write_text(
            "[Desktop Entry]\nType=Application\nExec=x\n" + body
        )

    def call(self, target: str, policy: PathPolicy, **overrides) -> dict:
        params = {
            "apps": {},
            "targets": TargetsPolicy(),
            "policy": policy,
            "desktop_dirs": [self.apps_dir],
            "popen": self.popen,
            "run": self.run,
            "which": self.which,
            **overrides,
        }
        return open_target(target, **params)

    @property
    def argv(self) -> list[str]:
        return self.popen.call_args.args[0]


@pytest.fixture()
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


class TestUris:
    def test_allowed_scheme_is_opened_with_xdg_open(self, env: Env, policy: PathPolicy) -> None:
        result = env.call("https://example.com/a?b=1", policy)

        assert result["status"] == "opened"
        assert env.argv == ["xdg-open", "https://example.com/a?b=1"]
        assert env.popen.call_args.kwargs["shell"] is False

    def test_spaces_and_accents_are_percent_encoded(self, env: Env, policy: PathPolicy) -> None:
        env.call("spotify:search:bad bunny año", policy)

        assert env.argv == ["xdg-open", "spotify:search:bad%20bunny%20a%C3%B1o"]

    @pytest.mark.parametrize(
        "uri",
        ["ssh://host", "file:///etc/passwd", "javascript:alert(1)", "smb://x/y", "data:text/html,x"],
    )
    def test_other_schemes_are_refused(self, env: Env, policy: PathPolicy, uri: str) -> None:
        with pytest.raises(PolicyError, match="Esquemas permitidos"):
            env.call(uri, policy)
        env.popen.assert_not_called()

    def test_scheme_matching_ignores_case(self, env: Env, policy: PathPolicy) -> None:
        assert env.call("HTTPS://example.com", policy)["status"] == "opened"

    def test_every_uri_is_refused_when_none_are_allowed(self, env: Env, policy: PathPolicy) -> None:
        with pytest.raises(PolicyError):
            env.call("https://example.com", policy, targets=TargetsPolicy(uri_schemes=[]))

    def test_control_characters_are_rejected(self, env: Env, policy: PathPolicy) -> None:
        for bad in ("https://x.com\nrm -rf", "spotify:search:a\x00b"):
            with pytest.raises(PolicyError):
                env.call(bad, policy)
        with pytest.raises(PlanError):
            env.call("   ", policy)
        env.popen.assert_not_called()

    def test_a_leading_dash_never_reaches_a_command(self, env: Env, policy: PathPolicy) -> None:
        result = env.call("--help", policy)

        assert result["status"] == "not_found"
        env.popen.assert_not_called()

    def test_missing_xdg_open_is_reported(self, tmp_path: Path, policy: PathPolicy) -> None:
        env = Env(tmp_path, tools=set())

        assert env.call("https://x.com", policy)["status"] == "not_installed"


class TestPaths:
    def test_a_folder_opens_in_the_file_manager(
        self, env: Env, policy: PathPolicy, home: Path, downloads: Path
    ) -> None:
        result = env.call("~/Descargas", policy)

        assert result == {"ok": True, "status": "opened", "target": "~/Descargas"}
        assert env.argv == ["xdg-open", str(downloads)]

    def test_a_document_opens_with_its_default_app(
        self, env: Env, policy: PathPolicy, home: Path, touch: Callable[..., Path]
    ) -> None:
        doc = touch(home / "tesis.pdf")

        assert env.call("~/tesis.pdf", policy)["status"] == "opened"
        assert env.argv == ["xdg-open", str(doc)]

    @pytest.mark.parametrize("name", ["instalar.sh", "run.desktop", "app.AppImage"])
    def test_scripts_and_launchers_are_never_opened(
        self, env: Env, policy: PathPolicy, home: Path, touch: Callable[..., Path], name: str
    ) -> None:
        touch(home / name)

        with pytest.raises(PolicyError, match="No abro programas"):
            env.call(f"~/{name}", policy)
        env.popen.assert_not_called()

    def test_executable_files_are_never_opened(
        self, env: Env, policy: PathPolicy, home: Path, touch: Callable[..., Path]
    ) -> None:
        binary = touch(home / "herramienta")
        binary.chmod(0o755)

        with pytest.raises(PolicyError, match="No abro programas"):
            env.call("~/herramienta", policy)

    def test_blocked_outside_and_missing_paths(
        self, env: Env, policy: PathPolicy, home: Path
    ) -> None:
        (home / ".ssh").mkdir()
        with pytest.raises(PolicyError, match="bloqueada"):
            env.call("~/.ssh", policy)
        with pytest.raises(PolicyError, match="fuera de las carpetas permitidas|bloqueada"):
            env.call("/etc/hosts", policy)
        with pytest.raises(PlanError, match="No existe"):
            env.call("~/no-existe", policy)
        env.popen.assert_not_called()


class TestAppsByName:
    def test_a_configured_alias_wins_and_uses_its_own_command(
        self, env: Env, policy: PathPolicy
    ) -> None:
        env.desktop("ghostty.desktop", "Name=Ghostty\n")
        apps = {"editor": AppSpec(command=["ghostty", "-e", "nvim"], process="")}

        result = env.call("Editor", policy, apps=apps)

        assert result == {"ok": True, "status": "launched", "app": "editor"}
        assert env.argv == ["ghostty", "-e", "nvim"]

    def test_an_installed_app_is_launched_by_its_desktop_id(
        self, env: Env, policy: PathPolicy
    ) -> None:
        env.desktop("org.gnome.Calculator.desktop", "Name=Calculator\nName[es]=Calculadora\n")

        result = env.call("calculadora", policy)

        assert result == {"ok": True, "status": "launched", "app": "Calculator"}
        assert env.argv == ["gtk-launch", "org.gnome.Calculator"]
        assert env.popen.call_args.kwargs["start_new_session"] is True

    def test_gio_is_the_fallback_when_gtk_launch_is_missing(
        self, tmp_path: Path, policy: PathPolicy
    ) -> None:
        env = Env(tmp_path, tools={"gio", "xdg-open"})
        env.desktop("calc.desktop", "Name=Calculator\n")

        env.call("calculator", policy)

        assert env.argv == ["gio", "launch", str(env.apps_dir / "calc.desktop")]

    def test_no_launcher_at_all_is_reported(self, tmp_path: Path, policy: PathPolicy) -> None:
        env = Env(tmp_path, tools=set())
        env.desktop("calc.desktop", "Name=Calculator\n")

        assert env.call("calculator", policy)["status"] == "not_installed"

    def test_unknown_app(self, env: Env, policy: PathPolicy) -> None:
        env.desktop("calc.desktop", "Name=Calculator\n")

        result = env.call("photoshop", policy)

        assert result["ok"] is False and result["status"] == "not_found"
        env.popen.assert_not_called()

    def test_several_equally_good_matches_are_left_to_the_user(
        self, env: Env, policy: PathPolicy
    ) -> None:
        env.desktop("a.desktop", "Name=Firefox Developer\n")
        env.desktop("b.desktop", "Name=Firefox Nightly\n")

        result = env.call("firefox", policy)

        assert result["status"] == "ambiguous"
        assert sorted(result["options"]) == ["Firefox Developer", "Firefox Nightly"]
        env.popen.assert_not_called()

    def test_an_exact_name_beats_longer_ones(self, env: Env, policy: PathPolicy) -> None:
        env.desktop("a.desktop", "Name=Firefox\n")
        env.desktop("b.desktop", "Name=Firefox Nightly\n")

        assert env.call("firefox", policy)["app"] == "Firefox"

    def test_an_app_that_dies_immediately_is_reported_as_failed(
        self, tmp_path: Path, policy: PathPolicy
    ) -> None:
        env = Env(tmp_path, exit_code=1)
        env.desktop("calc.desktop", "Name=Calculator\n")

        result = env.call("calculator", policy)

        assert result["ok"] is False and result["status"] == "failed"

    def test_an_app_still_running_after_the_wait_counts_as_launched(
        self, env: Env, policy: PathPolicy
    ) -> None:
        env.desktop("calc.desktop", "Name=Calculator\n")
        # the first wait (with a timeout) expires; the reaper thread's own wait returns
        env.popen.return_value.wait.side_effect = [subprocess.TimeoutExpired("gtk-launch", 1.5), 0]

        assert env.call("calculator", policy)["status"] == "launched"

    def test_without_desktop_apps_only_the_aliases_work(
        self, env: Env, policy: PathPolicy
    ) -> None:
        env.desktop("calc.desktop", "Name=Calculator\n")

        with pytest.raises(PolicyError, match="Apps disponibles: ninguna"):
            env.call("calculator", policy, targets=TargetsPolicy(desktop_apps=False))
        env.popen.assert_not_called()

    def test_executable_in_path_is_used_when_no_alias_or_desktop_matches(
        self, tmp_path: Path, policy: PathPolicy
    ) -> None:
        env = Env(tmp_path, tools={"antigravity"})

        result = env.call("Antigravity", policy)

        assert result == {"ok": True, "status": "launched", "app": "Antigravity"}
        assert env.argv == ["/usr/bin/antigravity"]

    def test_shipped_pc_control_json_includes_kicad_and_antigravity_aliases(
        self, tmp_path: Path, policy: PathPolicy
    ) -> None:
        from mcp_pc_control.config import PROJECT_ROOT, load_policy

        shipped = load_policy(PROJECT_ROOT / "pc-control.json")
        env = Env(tmp_path, tools={"kicad", "antigravity"})

        assert env.call("kicad", policy, apps=shipped.apps)["app"] == "kicad"
        assert env.argv == ["kicad"]
        assert env.call("antigravity", policy, apps=shipped.apps)["app"] == "antigravity"
        assert env.argv == ["antigravity"]


def test_executable_bit_check_uses_the_real_file(
    env: Env, policy: PathPolicy, home: Path, touch: Callable[..., Path]
) -> None:
    doc = touch(home / "nota.txt")
    assert not os.access(doc, os.X_OK)
    assert env.call("~/nota.txt", policy)["status"] == "opened"
