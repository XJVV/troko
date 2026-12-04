from pathlib import Path

import pytest

from mcp_pc_control.desktop import default_dirs, load_entries, parse_desktop_file, rank_apps

NO_TRYEXEC = lambda name: "/usr/bin/" + name  # noqa: E731
MISSING = lambda name: None  # noqa: E731


def _desktop(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[Desktop Entry]\nType=Application\nExec=app\n" + body)
    return path


@pytest.fixture()
def apps_dir(tmp_path: Path) -> Path:
    return tmp_path / "applications"


class TestParse:
    def test_reads_a_normal_app(self, apps_dir: Path) -> None:
        path = _desktop(apps_dir / "org.gnome.Nautilus.desktop", "Name=Files\nName[es]=Archivos\n")

        entry = parse_desktop_file(path, apps_dir, NO_TRYEXEC)

        assert entry is not None
        assert entry.desktop_id == "org.gnome.Nautilus"
        assert entry.name == "Files" and "Archivos" in entry.names

    @pytest.mark.parametrize(
        "extra",
        ["NoDisplay=true\n", "Hidden=true\n", "Terminal=true\n", "TryExec=missing-binary\n"],
    )
    def test_skips_entries_that_are_not_launchable_apps(self, apps_dir: Path, extra: str) -> None:
        path = _desktop(apps_dir / "x.desktop", "Name=X\n" + extra)

        assert parse_desktop_file(path, apps_dir, MISSING) is None

    def test_skips_links_and_entries_without_exec_or_name(self, apps_dir: Path) -> None:
        apps_dir.mkdir()
        link = apps_dir / "l.desktop"
        link.write_text("[Desktop Entry]\nType=Link\nName=L\nURL=https://x\n")
        no_exec = apps_dir / "e.desktop"
        no_exec.write_text("[Desktop Entry]\nType=Application\nName=E\n")
        no_name = _desktop(apps_dir / "n.desktop", "")

        for path in (link, no_exec, no_name):
            assert parse_desktop_file(path, apps_dir, NO_TRYEXEC) is None

    def test_only_the_main_section_counts(self, apps_dir: Path) -> None:
        path = _desktop(
            apps_dir / "a.desktop",
            "Name=Real\n\n[Desktop Action new]\nName=Nueva ventana\nExec=other\n",
        )

        entry = parse_desktop_file(path, apps_dir, NO_TRYEXEC)

        assert entry is not None and entry.name == "Real" and entry.names == ("Real",)

    def test_nested_files_get_a_dashed_id(self, apps_dir: Path) -> None:
        path = _desktop(apps_dir / "kde" / "okular.desktop", "Name=Okular\n")

        assert parse_desktop_file(path, apps_dir, NO_TRYEXEC).desktop_id == "kde-okular"  # type: ignore[union-attr]

    def test_unreadable_file(self, apps_dir: Path) -> None:
        assert parse_desktop_file(apps_dir / "nope.desktop", apps_dir, NO_TRYEXEC) is None


class TestLoadAndRank:
    def test_user_entries_override_system_ones_with_the_same_id(self, tmp_path: Path) -> None:
        user, system = tmp_path / "user", tmp_path / "system"
        _desktop(user / "app.desktop", "Name=Mi versión\n")
        _desktop(system / "app.desktop", "Name=Versión del sistema\n")

        entries = load_entries([user, system], NO_TRYEXEC)

        assert [e.name for e in entries] == ["Mi versión"]

    def test_ranking_prefers_exact_then_prefix_then_contains(self, apps_dir: Path) -> None:
        _desktop(apps_dir / "a.desktop", "Name=Spotify\n")
        _desktop(apps_dir / "b.desktop", "Name=Spotify Lite Tools\n")
        _desktop(apps_dir / "c.desktop", "Name=My Spotify Helper\n")

        ranked = rank_apps("spotify", [apps_dir], NO_TRYEXEC)

        assert [e.name for e, _ in ranked] == ["Spotify", "Spotify Lite Tools", "My Spotify Helper"]
        assert [s for _, s in ranked] == [100, 80, 60]

    def test_matching_ignores_case_and_accents_and_uses_localized_names(
        self, apps_dir: Path
    ) -> None:
        _desktop(apps_dir / "calc.desktop", "Name=Calculator\nName[es]=Calculadora\n")
        _desktop(apps_dir / "mail.desktop", "Name=Correo electrónico\n")

        assert rank_apps("CALCULADORA", [apps_dir], NO_TRYEXEC)[0][0].desktop_id == "calc"
        assert rank_apps("correo electronico", [apps_dir], NO_TRYEXEC)[0][0].desktop_id == "mail"

    def test_keywords_are_a_weaker_match(self, apps_dir: Path) -> None:
        _desktop(apps_dir / "music.desktop", "Name=Rhythm\nKeywords=music;audio;player;\n")

        ((entry, score),) = rank_apps("music", [apps_dir], NO_TRYEXEC)

        assert entry.name == "Rhythm" and score == 40

    def test_no_match_and_empty_query(self, apps_dir: Path) -> None:
        _desktop(apps_dir / "a.desktop", "Name=Algo\n")

        assert rank_apps("zzz", [apps_dir], NO_TRYEXEC) == []
        assert rank_apps("   ", [apps_dir], NO_TRYEXEC) == []

    def test_equal_top_scores_are_visible_to_the_caller(self, apps_dir: Path) -> None:
        _desktop(apps_dir / "a.desktop", "Name=Firefox Developer\n")
        _desktop(apps_dir / "b.desktop", "Name=Firefox Nightly\n")

        ranked = rank_apps("firefox", [apps_dir], NO_TRYEXEC)

        assert len({score for _, score in ranked}) == 1

    def test_fuzzy_matching_tolerates_phonetic_and_spacing_variants(self, apps_dir: Path) -> None:
        _desktop(apps_dir / "org.kicad.kicad.desktop", "Name=KiCad\n")
        _desktop(apps_dir / "antigravity.desktop", "Name=Antigravity\n")

        assert rank_apps("cicad", [apps_dir], NO_TRYEXEC)[0][0].name == "KiCad"
        assert rank_apps("kikad", [apps_dir], NO_TRYEXEC)[0][0].name == "KiCad"
        assert rank_apps("antigraviti", [apps_dir], NO_TRYEXEC)[0][0].name == "Antigravity"
        assert rank_apps("anti gravity", [apps_dir], NO_TRYEXEC)[0][0].name == "Antigravity"


def test_default_dirs_put_the_user_first_and_honor_the_xdg_variables(tmp_path: Path) -> None:
    env = {"XDG_DATA_HOME": str(tmp_path / "data"), "XDG_DATA_DIRS": "/opt/a:/opt/b"}

    dirs = default_dirs(tmp_path, env)

    assert dirs[0] == tmp_path / "data" / "applications"
    assert Path("/opt/a/applications") in dirs and Path("/opt/b/applications") in dirs
    assert tmp_path / ".local/share/flatpak/exports/share/applications" in dirs
    assert Path("/var/lib/flatpak/exports/share/applications") in dirs


def test_default_dirs_fall_back_to_the_xdg_defaults(tmp_path: Path) -> None:
    dirs = default_dirs(tmp_path, {})

    assert dirs[0] == tmp_path / ".local/share/applications"
    assert Path("/usr/share/applications") in dirs
