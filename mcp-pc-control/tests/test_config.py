import json
from pathlib import Path

import pytest

from mcp_pc_control.config import (
    PROJECT_ROOT,
    ConfigError,
    Settings,
    load_policy,
    safe_default_policy,
)


def _write(path: Path, data: object) -> Path:
    path.write_text(json.dumps(data) if not isinstance(data, str) else data)
    return path


def test_shipped_pc_control_json_is_valid() -> None:
    """The file you edit for your own PC must keep validating (the app names are yours)."""
    policy = load_policy(PROJECT_ROOT / "pc-control.json")

    assert policy.paths.allowed_roots, "needs at least one folder to browse"
    assert policy.paths.organize_roots, "needs at least one folder to organize"
    assert policy.apps, "needs at least one app"
    assert all(spec.command for spec in policy.apps.values())
    assert policy.commands.allowed == {}  # no command execution until the second cut


def test_missing_file_falls_back_to_a_browse_only_policy(tmp_path: Path) -> None:
    policy = load_policy(tmp_path / "nope.json")

    assert policy == safe_default_policy()
    assert policy.paths.organize_roots == []  # nothing can be moved
    assert policy.apps == {}  # nothing can be launched


def test_loads_a_valid_file(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "p.json",
        {
            "paths": {"allowed_roots": ["~/Proyectos"], "blocked_paths": ["**/.git", "/etc"]},
            "apps": {"obsidian": {"command": ["flatpak", "run", "md.obsidian.Obsidian"]}},
            "commands": {"allowed": {"update": {"command": ["dnf", "check-update"]}}},
        },
    )
    policy = load_policy(path)

    assert policy.paths.allowed_roots == ["~/Proyectos"]
    assert policy.apps["obsidian"].confirm is False
    assert policy.commands.allowed["update"].confirm is True  # risky by default


@pytest.mark.parametrize(
    ("content", "fragment"),
    [
        ("{ no es json", "p.json"),
        ({"paths": {"allowed_roots": ["Descargas"]}}, "paths.allowed_roots"),
        ({"paths": {"organize_roots": ["**/x"]}}, "paths.organize_roots"),
        ({"paths": {"blocked_paths": ["relativa"]}}, "paths.blocked_paths"),
        ({"apps": {"x": {"command": []}}}, "apps.x.command"),
        ({"apps": {"x": {"command": ["x"], "confrim": True}}}, "apps.x.confrim"),
        ({"paths": {}, "extra": 1}, "extra"),
    ],
)
def test_invalid_file_raises_a_readable_error(
    tmp_path: Path, content: object, fragment: str
) -> None:
    path = _write(tmp_path / "p.json", content)

    with pytest.raises(ConfigError) as exc_info:
        load_policy(path)

    assert str(path) in str(exc_info.value)
    assert fragment in str(exc_info.value)


def test_settings_defaults_live_next_to_the_project() -> None:
    settings = Settings(_env_file=None)

    assert settings.pc_control_config == PROJECT_ROOT / "pc-control.json"
    assert settings.pc_staging_dir == PROJECT_ROOT / ".pc_staging"
    assert settings.pc_history_dir == PROJECT_ROOT / ".pc_history"


class TestTargetsSystemAndWriteRoots:
    def test_old_files_without_the_new_sections_still_validate(self, tmp_path: Path) -> None:
        policy = load_policy(
            _write(tmp_path / "p.json", {"paths": {"allowed_roots": ["~"]}, "apps": {}})
        )

        assert policy.paths.write_roots == []  # move/trash stay off until you opt in
        assert policy.targets.uri_schemes == ["http", "https", "spotify", "mailto"]
        assert policy.targets.desktop_apps is True
        assert policy.system.max_volume_percent == 100
        assert policy.system.min_brightness_percent == 5

    def test_safe_default_cannot_modify_files_or_open_anything(self, tmp_path: Path) -> None:
        policy = load_policy(tmp_path / "nope.json")

        assert policy.paths.write_roots == []
        assert policy.targets.uri_schemes == []
        assert policy.targets.desktop_apps is False

    def test_uri_schemes_are_normalized(self, tmp_path: Path) -> None:
        path = _write(tmp_path / "p.json", {"targets": {"uri_schemes": ["HTTPS:", " Spotify "]}})

        assert load_policy(path).targets.uri_schemes == ["https", "spotify"]

    @pytest.mark.parametrize(
        ("content", "fragment"),
        [
            ({"targets": {"uri_schemes": ["ht tp"]}}, "targets.uri_schemes"),
            ({"targets": {"desktop_app": True}}, "targets.desktop_app"),
            ({"system": {"max_volume_percent": 500}}, "system.max_volume_percent"),
            ({"system": {"min_brightness_percent": 0}}, "system.min_brightness_percent"),
            ({"paths": {"write_roots": ["Documentos"]}}, "paths.write_roots"),
        ],
    )
    def test_invalid_values_are_reported(
        self, tmp_path: Path, content: object, fragment: str
    ) -> None:
        with pytest.raises(ConfigError, match=fragment):
            load_policy(_write(tmp_path / "p.json", content))
