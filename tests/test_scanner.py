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
