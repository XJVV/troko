import subprocess
from unittest.mock import MagicMock

import pytest

from mcp_pc_control.config import SystemPolicy
from mcp_pc_control.errors import PlanError
from mcp_pc_control.system import system_control

SINK = "@DEFAULT_AUDIO_SINK@"
POLICY = SystemPolicy()


def done(stdout: str = "", stderr: str = "", code: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, stdout, stderr)


class Fake:
    """A pretend wpctl/brightnessctl that remembers the volume and brightness."""

    def __init__(self, volume: float = 0.45, muted: bool = False, brightness: int = 50) -> None:
        self.volume, self.muted, self.brightness = volume, muted, brightness
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        if argv[:2] == ["wpctl", "get-volume"]:
            return done(f"Volume: {self.volume:.2f}{' [MUTED]' if self.muted else ''}\n")
        if argv[:2] == ["wpctl", "set-volume"]:
            self.volume = float(argv[3])
            return done()
        if argv[:2] == ["wpctl", "set-mute"]:
            self.muted = {"1": True, "0": False, "toggle": not self.muted}[argv[3]]
            return done()
        if argv[:2] == ["brightnessctl", "-m"]:
            return done(f"intel_backlight,backlight,{self.brightness * 96},{self.brightness}%,9600\n")
        if argv[:2] == ["brightnessctl", "set"]:
            self.brightness = int(argv[2].rstrip("%"))
            return done()
        raise AssertionError(argv)


HAVE = lambda name: f"/usr/bin/{name}"  # noqa: E731


def call(action: str, value: int | None = None, fake: Fake | None = None, policy: SystemPolicy = POLICY):
    fake = fake or Fake()
    return system_control(action, value, policy, run=fake, which=HAVE), fake


class TestVolume:
    def test_reads_the_volume_and_the_mute_state(self) -> None:
        assert call("volume_get")[0] == {"ok": True, "volume_percent": 45, "muted": False}
        assert call("volume_get", fake=Fake(muted=True))[0]["muted"] is True

    def test_set_uses_wpctl_on_the_default_sink(self) -> None:
        result, fake = call("volume_set", 40)

        assert fake.calls[0] == ["wpctl", "set-volume", SINK, "0.40"]
        assert result == {"ok": True, "volume_percent": 40, "muted": False}

    def test_set_is_clamped_to_the_configured_maximum(self) -> None:
        assert call("volume_set", 130)[0]["volume_percent"] == 100
        assert call("volume_set", -20)[0]["volume_percent"] == 0
        loud = SystemPolicy(max_volume_percent=150)
        assert call("volume_set", 130, policy=loud)[0]["volume_percent"] == 130

    def test_up_and_down_use_the_default_or_the_given_step(self) -> None:
        assert call("volume_up")[0]["volume_percent"] == 50
        assert call("volume_down")[0]["volume_percent"] == 40
        assert call("volume_up", 20)[0]["volume_percent"] == 65
        assert call("volume_down", 10)[0]["volume_percent"] == 35

    def test_up_never_exceeds_the_maximum_and_down_never_goes_below_zero(self) -> None:
        assert call("volume_up", 30, fake=Fake(volume=0.95))[0]["volume_percent"] == 100
        assert call("volume_down", 30, fake=Fake(volume=0.10))[0]["volume_percent"] == 0
        assert call("volume_up", 999, fake=Fake(volume=0.50))[0]["volume_percent"] == 80  # step capped at 30

    @pytest.mark.parametrize(
        ("action", "flag", "muted"), [("mute", "1", True), ("unmute", "0", False), ("toggle_mute", "toggle", True)]
    )
    def test_mute_controls(self, action: str, flag: str, muted: bool) -> None:
        result, fake = call(action)

        assert fake.calls[0] == ["wpctl", "set-mute", SINK, flag]
        assert result["muted"] is muted

    def test_set_needs_a_number(self) -> None:
        with pytest.raises(PlanError, match="porcentaje"):
            call("volume_set")
        with pytest.raises(PlanError, match="entero"):
            call("volume_set", "mucho")  # type: ignore[arg-type]


class TestBrightness:
    def test_reads_the_percentage(self) -> None:
        assert call("brightness_get")[0] == {"ok": True, "brightness_percent": 50}

    def test_set_up_and_down(self) -> None:
        assert call("brightness_set", 70)[0]["brightness_percent"] == 70
        assert call("brightness_up")[0]["brightness_percent"] == 60
        assert call("brightness_down")[0]["brightness_percent"] == 40
        assert call("brightness_up", 25)[0]["brightness_percent"] == 75

    def test_never_goes_below_the_minimum_or_above_100(self) -> None:
        assert call("brightness_set", 0)[0]["brightness_percent"] == 5
        assert call("brightness_down", 50, fake=Fake(brightness=20))[0]["brightness_percent"] == 5
        assert call("brightness_up", 50, fake=Fake(brightness=80))[0]["brightness_percent"] == 100
        dim = SystemPolicy(min_brightness_percent=20)
        assert call("brightness_set", 0, policy=dim)[0]["brightness_percent"] == 20


class TestFailures:
    @pytest.mark.parametrize(("action", "tool"), [("volume_get", "wpctl"), ("brightness_get", "brightnessctl")])
    def test_missing_tools_say_what_to_install(self, action: str, tool: str) -> None:
        run = MagicMock()

        result = system_control(action, None, POLICY, run=run, which=lambda name: None)

        assert result["status"] == "not_installed" and tool in result["error"]
        run.assert_not_called()

    def test_a_failing_command_reports_its_first_error_line(self) -> None:
        run = MagicMock(side_effect=[done(stderr="Object not found\nmore", code=1)])

        result = system_control("mute", None, POLICY, run=run, which=HAVE)

        assert result["ok"] is False and result["error"] == "Object not found"

    def test_unreadable_output(self) -> None:
        run = MagicMock(return_value=done("algo raro"))

        assert system_control("volume_get", None, POLICY, run=run, which=HAVE)["ok"] is False
        assert system_control("brightness_get", None, POLICY, run=run, which=HAVE)["ok"] is False

    @pytest.mark.parametrize("bad", ["", "reboot", "volume_set; id", "--help"])
    def test_unknown_actions_are_refused(self, bad: str) -> None:
        run = MagicMock()
        with pytest.raises(PlanError, match="Acción no válida"):
            system_control(bad, None, POLICY, run=run, which=HAVE)
        run.assert_not_called()
