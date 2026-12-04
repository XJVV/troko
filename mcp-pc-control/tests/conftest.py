import os
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from mcp_pc_control.config import PathsPolicy
from mcp_pc_control.organize import Organizer
from mcp_pc_control.policy import PathPolicy


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture()
def make_policy(home: Path) -> Callable[..., PathPolicy]:
    def _make(
        allowed: list[str] | None = None,
        blocked: list[str] | None = None,
        organize: list[str] | None = None,
        write: list[str] | None = None,
    ) -> PathPolicy:
        return PathPolicy(
            PathsPolicy(
                allowed_roots=["~"] if allowed is None else allowed,
                blocked_paths=blocked or [],
                organize_roots=["~/Descargas"] if organize is None else organize,
                write_roots=["~"] if write is None else write,
            ),
            home,
        )

    return _make


@pytest.fixture()
def policy(make_policy: Callable[..., PathPolicy]) -> PathPolicy:
    return make_policy()


@pytest.fixture()
def downloads(home: Path) -> Path:
    path = home / "Descargas"
    path.mkdir()
    return path


@pytest.fixture()
def organizer(policy: PathPolicy, tmp_path: Path) -> Organizer:
    return Organizer(policy, tmp_path / "staging", tmp_path / "history")


@pytest.fixture()
def touch() -> Callable[..., Path]:
    """Create a file aged *age* seconds (old enough not to look like a live download)."""

    def _touch(path: Path, content: str = "x", age: float = 3600) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))
        return path

    return _touch
