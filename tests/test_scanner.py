import subprocess
import sys
from pathlib import Path

import pytest

from dockerpilot.tools.scanner import scan_project


def test_finds_relevant_file(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("fastapi")

    result = scan_project(tmp_path)

    assert [file.path for file in result.files] == ["requirements.txt"]


def test_ignores_irrelevant_file(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("todo")

    result = scan_project(tmp_path)

    assert result.files == []


def test_finds_file_in_subfolder_with_posix_path(tmp_path: Path) -> None:
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "main.py").write_text("print('hi')")

    result = scan_project(tmp_path)

    assert [file.path for file in result.files] == ["api/main.py"]


def test_skips_excluded_folder(tmp_path: Path) -> None:
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "package.json").write_text("{}")

    result = scan_project(tmp_path)

    assert result.files == []
    assert result.skipped_dir_count == 1


def test_counts_sensitive_file_without_exposing_it(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("SECRET_KEY=abc123")

    result = scan_project(tmp_path)

    assert result.sensitive_count == 1
    assert ".env" not in result.model_dump_json()


def test_missing_folder_raises(tmp_path: Path) -> None:
    with pytest.raises(NotADirectoryError):
        scan_project(tmp_path / "does-not-exist")


def test_rust_files_are_not_relevant(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text("[package]")

    assert scan_project(tmp_path).files == []


@pytest.mark.parametrize(
    "name", ["settings.gradle", "settings.gradle.kts", "build.gradle.kts", "pom.xml", "go.mod", "README.md"]
)
def test_java_go_and_readme_files_are_relevant(tmp_path: Path, name: str) -> None:
    (tmp_path / name).write_text("x")

    assert [file.path for file in scan_project(tmp_path).files] == [name]


def test_records_size_without_opening(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text("{}")

    assert scan_project(tmp_path).files[0].size == 2


def test_oversized_file_is_counted_not_listed(tmp_path: Path) -> None:
    with open(tmp_path / "package.json", "wb") as handle:
        handle.truncate(1_000_001)  # a sparse file: no real data is written

    result = scan_project(tmp_path)

    assert result.files == []
    assert result.oversized_count == 1


def test_depth_limit_sets_truncated(tmp_path: Path) -> None:
    six_levels = tmp_path / "a" / "b" / "c" / "d" / "e" / "f"
    (six_levels / "g").mkdir(parents=True)
    (six_levels / "main.py").write_text("")
    (six_levels / "g" / "app.py").write_text("")

    result = scan_project(tmp_path)

    assert [file.path for file in result.files] == ["a/b/c/d/e/f/main.py"]
    assert result.truncated


def test_file_limit_sets_truncated(tmp_path: Path) -> None:
    for number in range(5):
        (tmp_path / f"file{number}.txt").write_text("")

    assert not scan_project(tmp_path, max_files=5).truncated
    result = scan_project(tmp_path, max_files=4)
    assert result.truncated
    assert result.files_seen == 4


def test_unreadable_folder_sets_truncated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import dockerpilot.tools.scanner as scanner

    def walk_with_error(top, onerror=None, followlinks=False):
        onerror(PermissionError("denied"))
        yield str(top), [], []

    monkeypatch.setattr(scanner.os, "walk", walk_with_error)

    result = scan_project(tmp_path)

    assert result.truncated
    assert "a folder could not be read" in result.truncation_reasons


def test_sensitive_names_are_only_counted(tmp_path: Path) -> None:
    (tmp_path / ".env.local").write_text("TOKEN=abc")
    (tmp_path / "server.pem").write_text("key")

    result = scan_project(tmp_path)

    assert result.sensitive_count == 2
    assert result.env_file_count == 1
    dumped = result.model_dump_json()
    assert ".env.local" not in dumped
    assert "server.pem" not in dumped


def test_symlinks_are_counted_and_not_followed(tmp_path: Path) -> None:
    from conftest import make_symlink

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "package.json").write_text("{}")
    project = tmp_path / "project"
    project.mkdir()
    make_symlink(project / "linked_dir", outside)
    make_symlink(project / "main.py", outside / "package.json")

    result = scan_project(project)

    assert result.files == []
    assert result.symlink_count == 2


@pytest.mark.skipif(sys.platform != "win32", reason="junctions exist only on Windows")
def test_windows_junction_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "package.json").write_text("{}")
    project = tmp_path / "project"
    project.mkdir()
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(project / "junction"), str(outside)],
        check=True,
        capture_output=True,
    )

    result = scan_project(project)

    assert result.files == []
    assert result.symlink_count == 1
