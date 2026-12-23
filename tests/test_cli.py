import sys
from pathlib import Path

from conftest import WriteFiles
from typer.testing import CliRunner

from dockerpilot import __version__
from dockerpilot.cli import app

runner = CliRunner()


def test_version() -> None:
    result = runner.invoke(app, ["version"])

    assert result.exit_code == 0
    assert result.output.strip() == __version__


def test_analyze_prints_summary(write_files: WriteFiles) -> None:
    root = write_files({"requirements.txt": "flask", "app.py": ""})

    result = runner.invoke(app, ["analyze", str(root)])

    assert result.exit_code == 0
    assert "python" in result.output
    assert "pip" in result.output
    assert "app.py" in result.output


def test_analyze_missing_folder_is_one_line_error(tmp_path: Path) -> None:
    result = runner.invoke(app, ["analyze", str(tmp_path / "missing")])

    assert result.exit_code == 1
    assert "Traceback" not in result.output
    lines = [line for line in result.output.splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0].startswith("Error:")


def test_analyze_escapes_markup_in_folder_names(write_files: WriteFiles) -> None:
    root = write_files({"[bold]x[/bold]/requirements.txt": ""})

    result = runner.invoke(app, ["analyze", str(root)], env={"COLUMNS": "200"})  # no wrapping

    assert result.exit_code == 0
    assert "[bold]x[/bold]" in result.output


def test_module_entry_point_runs() -> None:
    import subprocess

    completed = subprocess.run(
        [sys.executable, "-m", "dockerpilot", "version"], capture_output=True, text=True, check=True
    )

    assert completed.stdout.strip() == __version__
