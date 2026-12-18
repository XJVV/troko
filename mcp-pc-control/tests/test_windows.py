"""Unit tests for mcp_pc_control.windows (mocked desktop window backends)."""

from __future__ import annotations

import json
import subprocess

import pytest

from mcp_pc_control.errors import PlanError
from mcp_pc_control.windows import window_control


def _cp(stdout: str = "", stderr: str = "", rc: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


def test_window_control_list_and_focus_wmctrl() -> None:
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if argv == ["wmctrl", "-lp"]:
            return _cp(stdout="0x01200003  0 1234  localhost  Obsidian - VitaOS\n")
        return _cp()

    listed = window_control("list_windows", run=fake_run, which=lambda name: "/usr/bin/wmctrl" if name == "wmctrl" else None)
    assert listed["ok"] is True
    assert listed["count"] == 1
    assert listed["windows"][0]["title"] == "Obsidian - VitaOS"

    focused = window_control(
        "focus_window",
        target="Obsidian",
        run=fake_run,
        which=lambda name: "/usr/bin/wmctrl" if name == "wmctrl" else None,
    )
    assert focused["ok"] is True
    assert ["wmctrl", "-a", "Obsidian"] in calls


def test_window_control_close_requires_confirmation_and_supports_hyprctl() -> None:
    denied = window_control("close_window", target="Firefox", confirmed=False)
    assert denied["ok"] is False
    assert denied["status"] == "confirmation_required"

    calls: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if argv[:2] == ["hyprctl", "clients"]:
            return _cp(stdout=json.dumps([{"address": "0xabc", "title": "Firefox", "class": "firefox"}]))
        return _cp()

    closed = window_control(
        "close_window",
        target="Firefox",
        confirmed=True,
        run=fake_run,
        which=lambda name: "/usr/bin/hyprctl" if name == "hyprctl" else None,
    )
    assert closed["ok"] is True
    assert calls[-1] == ["hyprctl", "dispatch", "closewindow", "title:Firefox"]


def test_window_control_validates_action_and_control_chars() -> None:
    with pytest.raises(PlanError, match="no válida"):
        window_control("explode_window")
    with pytest.raises(PlanError, match="Indica el título"):
        window_control("focus_window", target="  ")
    with pytest.raises(PlanError, match="caracteres no válidos"):
        window_control("focus_window", target="bad\nwindow")
