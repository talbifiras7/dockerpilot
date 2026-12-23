from pathlib import Path

import pytest
from conftest import WriteFiles, make_symlink

from dockerpilot.utils.filesystem import FileAccessError, read_project_file


def test_reads_an_allowlisted_manifest(write_files: WriteFiles) -> None:
    root = write_files({"api/requirements.txt": "flask\n"})

    assert read_project_file(root, "api/requirements.txt") == "flask\n"


@pytest.mark.parametrize("name", [".env", ".npmrc", "main.py", "secrets.json", "id_rsa"])
def test_refuses_files_not_on_the_allowlist(write_files: WriteFiles, name: str) -> None:
    root = write_files({name: "TOKEN=abc"})

    with pytest.raises(FileAccessError):
        read_project_file(root, name)


@pytest.mark.parametrize("path", ["../requirements.txt", "a/../../requirements.txt"])
def test_refuses_parent_paths(tmp_path: Path, path: str) -> None:
    (tmp_path / "requirements.txt").write_text("x")
    project = tmp_path / "project"
    (project / "a").mkdir(parents=True)

    with pytest.raises(FileAccessError):
        read_project_file(project, path)


def test_refuses_absolute_paths(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("x")

    with pytest.raises(FileAccessError):
        read_project_file(tmp_path / "project", (tmp_path / "requirements.txt").as_posix())


def test_refuses_files_over_the_size_limit(write_files: WriteFiles) -> None:
    root = write_files({"package.json": "x" * 101})

    with pytest.raises(FileAccessError):
        read_project_file(root, "package.json", max_bytes=100)
    assert read_project_file(root, "package.json", max_bytes=101)


def test_refuses_a_symlinked_file(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    project = tmp_path / "project"
    project.mkdir()
    make_symlink(project / "requirements.txt", outside)

    with pytest.raises(FileAccessError):
        read_project_file(project, "requirements.txt")


def test_refuses_a_symlinked_folder(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "package.json").write_text("{}")
    project = tmp_path / "project"
    project.mkdir()
    make_symlink(project / "web", outside)

    with pytest.raises(FileAccessError):
        read_project_file(project, "web/package.json")
