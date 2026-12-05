from collections.abc import Callable
from pathlib import Path

import pytest

from mcp_pc_control.errors import PolicyError
from mcp_pc_control.policy import PathPolicy


def test_tilde_and_relative_paths_resolve_against_home(policy: PathPolicy, home: Path) -> None:
    (home / "Descargas").mkdir()

    assert policy.check("~/Descargas") == home / "Descargas"
    assert policy.check("Descargas") == home / "Descargas"  # relative -> under home
    assert policy.check("~") == home


@pytest.mark.parametrize("bad", ["", "   ", "~root/x"])
def test_empty_or_other_users_home_is_rejected(policy: PathPolicy, bad: str) -> None:
    with pytest.raises(PolicyError):
        policy.check(bad)


def test_outside_the_allowed_roots_is_denied(
    make_policy: Callable[..., PathPolicy], home: Path, tmp_path: Path
) -> None:
    policy = make_policy(allowed=["~/Proyectos"])
    (home / "Proyectos").mkdir()

    assert policy.check("~/Proyectos") == home / "Proyectos"
    for outside in ("~/Documentos", "/etc", str(tmp_path)):
        with pytest.raises(PolicyError, match="fuera de las carpetas permitidas"):
            policy.check(outside)


def test_dotdot_cannot_escape_a_root(
    make_policy: Callable[..., PathPolicy], home: Path
) -> None:
    policy = make_policy(allowed=["~/Proyectos"])
    (home / "Proyectos").mkdir()

    with pytest.raises(PolicyError):
        policy.check("~/Proyectos/../Documentos")


def test_blocked_prefix_and_everything_below_it(
    make_policy: Callable[..., PathPolicy], home: Path
) -> None:
    policy = make_policy(blocked=["~/.config"])
    (home / ".config" / "gh").mkdir(parents=True)

    for blocked in ("~/.config", "~/.config/gh"):
        with pytest.raises(PolicyError, match="bloqueada"):
            policy.check(blocked)


def test_glob_patterns_match_at_any_depth(
    make_policy: Callable[..., PathPolicy], home: Path
) -> None:
    policy = make_policy(blocked=["**/.obsidian", "**/*.pem"])
    for rel in (
        "Proyectos/app/.env",
        "Proyectos/app/.git/config",
        "Proyectos/app/.venv/bin",
        "Notas/vault/.obsidian/plugins/x",
        "Proyectos/llave.pem",
    ):
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        with pytest.raises(PolicyError, match="bloqueada"):
            policy.check(f"~/{rel}")

    (home / "Proyectos/app/main.py").parent.mkdir(parents=True, exist_ok=True)
    assert policy.check("~/Proyectos/app/main.py")  # not blocked


def test_built_in_secrets_stay_blocked_even_with_an_empty_blocklist(
    make_policy: Callable[..., PathPolicy], home: Path
) -> None:
    policy = make_policy(blocked=[])
    for rel in (
        ".ssh/id_ed25519",
        ".gnupg",
        ".aws/credentials",
        ".config/gh/hosts.yml",
        ".mozilla/firefox",
        ".netrc",
    ):
        with pytest.raises(PolicyError, match="bloqueada"):
            policy.check(f"~/{rel}")


def test_symlink_into_a_blocked_folder_is_denied(policy: PathPolicy, home: Path) -> None:
    (home / ".ssh").mkdir()
    (home / "Descargas").mkdir()
    (home / "Descargas" / "atajo").symlink_to(home / ".ssh")

    with pytest.raises(PolicyError, match="bloqueada"):
        policy.check("~/Descargas/atajo")


def test_symlink_out_of_the_allowed_roots_is_denied(
    make_policy: Callable[..., PathPolicy], home: Path, tmp_path: Path
) -> None:
    policy = make_policy(allowed=["~/Proyectos"])
    (home / "Proyectos").mkdir()
    (tmp_path / "secreto").mkdir()
    (home / "Proyectos" / "salida").symlink_to(tmp_path / "secreto")

    with pytest.raises(PolicyError, match="fuera de las carpetas permitidas"):
        policy.check("~/Proyectos/salida")


def test_display_shortens_the_home_folder(policy: PathPolicy, home: Path) -> None:
    assert policy.display(home) == "~"
    assert policy.display(home / "Descargas" / "a.pdf") == "~/Descargas/a.pdf"
    assert policy.display(Path("/etc/hosts")) == "/etc/hosts"


class TestWriteRoots:
    def test_modifying_files_is_off_without_write_roots(
        self, make_policy: Callable[..., PathPolicy], home: Path
    ) -> None:
        policy = make_policy(write=[])
        (home / "a.txt").write_text("x")

        assert policy.check("~/a.txt")  # reading is fine
        with pytest.raises(PolicyError, match="write_roots"):
            policy.check_write("~/a.txt")

    def test_only_inside_the_write_roots_and_never_blocked_paths(
        self, make_policy: Callable[..., PathPolicy], home: Path
    ) -> None:
        policy = make_policy(write=["~/Documentos"], blocked=["~/Documentos/privado"])
        (home / "Documentos" / "privado").mkdir(parents=True)

        assert policy.check_write("~/Documentos/a.txt") == home / "Documentos" / "a.txt"
        with pytest.raises(PolicyError, match="fuera de las carpetas permitidas"):
            policy.check_write("~/Descargas/a.txt")
        with pytest.raises(PolicyError, match="bloqueada"):
            policy.check_write("~/Documentos/privado/a.txt")

    def test_protected_paths(self, make_policy: Callable[..., PathPolicy], home: Path) -> None:
        policy = make_policy(write=["~"], organize=["~/Descargas"])
        (home / "Documentos" / "Facturas").mkdir(parents=True)
        (home / "Descargas").mkdir()
        (home / "suelto.txt").write_text("x")

        assert policy.is_protected(home)  # the root itself
        assert policy.is_protected(home / "Documentos")  # first-level folder
        assert policy.is_protected(home / "Descargas")
        assert not policy.is_protected(home / "Documentos" / "Facturas")  # deeper folder
        assert not policy.is_protected(home / "suelto.txt")  # a first-level FILE is fine
