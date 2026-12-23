from pathlib import Path

import pytest

from dockerpilot.utils.security import is_sensitive_file, resolve_inside_root


@pytest.mark.parametrize("name", ["main.py", "package.json"])
def test_ordinary_files_are_not_sensitive(name: str) -> None:
    assert not is_sensitive_file(name)


def test_parent_path_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        resolve_inside_root(tmp_path, Path("../secret.txt"))


def test_normal_path_is_resolved(tmp_path: Path) -> None:
    result = resolve_inside_root(tmp_path, Path("src/main.py"))
    assert result == tmp_path.resolve() / "src" / "main.py"


def test_absolute_path_outside_is_rejected(tmp_path: Path) -> None:
    # root / absolute_path discards root, so the check after the join must catch it.
    with pytest.raises(ValueError):
        resolve_inside_root(tmp_path / "app", tmp_path / "secret.txt")


def test_lookalike_folder_is_rejected(tmp_path: Path) -> None:
    # /tmp/app-secrets starts with the string /tmp/app but is not inside it.
    with pytest.raises(ValueError):
        resolve_inside_root(tmp_path / "app", Path("../app-secrets/x"))

@pytest.mark.parametrize("name", [".env", ".ENV", ".env.local", "server.pem"])
def test_secret_names_are_sensitive(name: str) -> None:
    assert is_sensitive_file(name)