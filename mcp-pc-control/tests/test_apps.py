import subprocess
from unittest.mock import MagicMock

import pytest

from mcp_pc_control.apps import open_app
from mcp_pc_control.config import AppSpec
from mcp_pc_control.errors import PolicyError

APPS = {
    "obsidian": AppSpec(command=["obsidian"]),
    "terminal": AppSpec(command=["ptyxis"], process=""),
    "anki": AppSpec(command=["/usr/bin/anki"], confirm=True),
}


def _env(*, installed: bool = True, running: bool = False):
    run = MagicMock(return_value=MagicMock(returncode=0 if running else 1))
    popen = MagicMock()
    which = MagicMock(return_value="/usr/bin/x" if installed else None)
    return {"popen": popen, "run": run, "which": which}, popen, run


def test_launches_the_configured_command_without_a_shell() -> None:
    kwargs, popen, _ = _env()

    result = open_app(APPS, "obsidian", **kwargs)

    assert result == {"ok": True, "status": "launched", "app": "obsidian"}
    popen.assert_called_once()
    assert popen.call_args.args[0] == ["obsidian"]
    assert popen.call_args.kwargs["shell"] is False
    assert popen.call_args.kwargs["start_new_session"] is True


def test_name_matching_ignores_case_and_accents() -> None:
    kwargs, popen, _ = _env()

    assert open_app(APPS, "  OBSIDIAN ", **kwargs)["app"] == "obsidian"


def test_unknown_app_is_refused_and_lists_the_available_ones() -> None:
    kwargs, popen, _ = _env()

    with pytest.raises(PolicyError, match="anki, obsidian, terminal"):
        open_app(APPS, "rm -rf /", **kwargs)
    popen.assert_not_called()


def test_already_running_app_is_not_opened_twice() -> None:
    kwargs, popen, run = _env(running=True)

    assert open_app(APPS, "obsidian", **kwargs)["status"] == "already_running"
    assert run.call_args.args[0] == ["pgrep", "-x", "obsidian"]
    popen.assert_not_called()


def test_empty_process_name_skips_the_running_check() -> None:
    kwargs, popen, run = _env(running=True)

    assert open_app(APPS, "terminal", **kwargs)["status"] == "launched"
    run.assert_not_called()


def test_missing_pgrep_does_not_block_launching() -> None:
    kwargs, popen, run = _env()
    run.side_effect = FileNotFoundError("pgrep")

    assert open_app(APPS, "obsidian", **kwargs)["status"] == "launched"


def test_pgrep_timeout_does_not_block_launching() -> None:
    kwargs, popen, run = _env()
    run.side_effect = subprocess.TimeoutExpired("pgrep", 3)

    assert open_app(APPS, "obsidian", **kwargs)["status"] == "launched"


def test_not_installed_is_reported_not_raised() -> None:
    kwargs, popen, _ = _env(installed=False)

    result = open_app(APPS, "obsidian", **kwargs)

    assert result["ok"] is False and result["status"] == "not_installed"
    popen.assert_not_called()


def test_confirm_true_needs_the_user_to_agree_first() -> None:
    kwargs, popen, _ = _env()

    first = open_app(APPS, "anki", **kwargs)
    assert first["status"] == "confirmation_required"
    popen.assert_not_called()

    assert open_app(APPS, "anki", confirmed=True, **kwargs)["status"] == "launched"
    assert popen.call_args.args[0] == ["/usr/bin/anki"]
