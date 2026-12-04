import subprocess
from unittest.mock import MagicMock

import pytest

from mcp_pc_control.errors import PlanError
from mcp_pc_control.media import media_control

TAB = "\t"


def done(stdout: str = "", stderr: str = "", code: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, stdout, stderr)


def runner(*results: subprocess.CompletedProcess[str]) -> MagicMock:
    return MagicMock(side_effect=list(results))


HAVE = lambda name: "/usr/bin/playerctl"  # noqa: E731
NOT_HAVE = lambda name: None  # noqa: E731
NOW = done(f"Playing{TAB}Bad Bunny{TAB}Monaco{TAB}Nadie sabe{TAB}spotify\n")


def test_control_actions_run_playerctl_then_report_what_is_playing() -> None:
    run = runner(done(), NOW)

    result = media_control("next", run=run, which=HAVE)

    assert run.call_args_list[0].args[0] == ["playerctl", "next"]
    assert result == {
        "ok": True,
        "action": "next",
        "status": "Playing",
        "artist": "Bad Bunny",
        "title": "Monaco",
        "album": "Nadie sabe",
        "player": "spotify",
    }


@pytest.mark.parametrize(
    ("action", "playerctl_arg"),
    [("play", "play"), ("pause", "pause"), ("play_pause", "play-pause"), ("stop", "stop"),
     ("previous", "previous")],
)
def test_every_control_action_maps_to_its_playerctl_command(action: str, playerctl_arg: str) -> None:
    run = runner(done(), NOW)

    media_control(action, run=run, which=HAVE)

    assert run.call_args_list[0].args[0] == ["playerctl", playerctl_arg]


def test_a_specific_player_is_passed_with_dash_p() -> None:
    run = runner(done(), NOW)

    media_control("pause", "spotify", run=run, which=HAVE)

    assert run.call_args_list[0].args[0] == ["playerctl", "-p", "spotify", "pause"]
    assert all(call.kwargs["timeout"] == 3 for call in run.call_args_list)


def test_now_playing_and_status_read_the_metadata() -> None:
    for action in ("now_playing", "status"):
        result = media_control(action, run=runner(NOW), which=HAVE)
        assert result["title"] == "Monaco" and result["status"] == "Playing"


def test_missing_metadata_fields_are_empty_not_errors() -> None:
    result = media_control("now_playing", run=runner(done(f"Paused{TAB}{TAB}Un video\n")), which=HAVE)

    assert result["status"] == "Paused" and result["title"] == "Un video" and result["artist"] == ""


def test_list_players() -> None:
    result = media_control("list_players", run=runner(done("spotify\nfirefox.instance123\n")), which=HAVE)

    assert result == {"ok": True, "players": ["spotify", "firefox.instance123"]}


def test_no_player_running_is_a_clear_answer() -> None:
    run = runner(done(stderr="No players found", code=1))

    result = media_control("pause", run=run, which=HAVE)

    assert result["ok"] is False and result["status"] == "no_player"


def test_other_playerctl_errors_are_summarized() -> None:
    run = runner(done(stderr="Could not connect to bus\nmore detail", code=1))

    result = media_control("play", run=run, which=HAVE)

    assert result["status"] == "error" and result["error"] == "Could not connect to bus"


def test_playerctl_not_installed_gives_the_install_hint() -> None:
    run = runner()

    result = media_control("play", run=run, which=NOT_HAVE)

    assert result["status"] == "not_installed" and "dnf install playerctl" in result["error"]
    run.assert_not_called()


@pytest.mark.parametrize("bad", ["", "volume_up", "play; rm -rf /", "--help"])
def test_unknown_actions_are_refused(bad: str) -> None:
    run = runner()
    with pytest.raises(PlanError, match="Acción no válida"):
        media_control(bad, run=run, which=HAVE)
    run.assert_not_called()


@pytest.mark.parametrize("bad", ["x; rm", "-p", "a b", "$(id)", "x" * 80])
def test_player_names_cannot_inject_options_or_commands(bad: str) -> None:
    run = runner()
    with pytest.raises(PlanError, match="reproductor"):
        media_control("play", bad, run=run, which=HAVE)
    run.assert_not_called()
