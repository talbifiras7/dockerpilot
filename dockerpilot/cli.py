"""The dockerpilot command-line interface."""

from pathlib import Path
from typing import NoReturn

import typer
from rich.console import Console
from rich.table import Table

from dockerpilot import __version__
from dockerpilot.errors import DockerPilotError
from dockerpilot.schemas.project import ProjectAnalysis, ProjectScan
from dockerpilot.tools.analyzer import analyze_project
from dockerpilot.tools.scanner import scan_project
from dockerpilot.utils.security import safe_text

app = typer.Typer(add_completion=False, no_args_is_help=True, pretty_exceptions_enable=False)
console = Console()
error_console = Console(stderr=True)


def fail(message: str, fix: str | None = None) -> NoReturn:
    """Print one clear error line and exit with code 1."""
    line = f"[bold red]Error:[/bold red] {safe_text(message)}"
    if fix:
        line += f" [bold]Fix:[/bold] {safe_text(fix)}"
    error_console.print(line, soft_wrap=True)
    raise typer.Exit(code=1)


@app.callback()
def main() -> None:
    """dockerpilot writes and checks Dockerfiles with a local AI agent."""


@app.command()
def version() -> None:
    """Print the dockerpilot version."""
    typer.echo(__version__)


def print_scan_summary(scan: ProjectScan) -> None:
    """Print one line about what the scanner looked at."""
    parts = [
        f"{scan.files_seen} files looked at",
        f"{len(scan.files)} relevant",
        f"{scan.sensitive_count} sensitive (not read)",
        f"{scan.skipped_dir_count} folders skipped",
        f"{scan.symlink_count} symlinks not followed",
    ]
    if scan.oversized_count:
        parts.append(f"{scan.oversized_count} too large")
    console.print("Scan: " + ", ".join(parts))
    if scan.truncated:
        console.print("[yellow]The scan is incomplete:[/yellow] " + safe_text("; ".join(scan.truncation_reasons)))


def print_analysis(analysis: ProjectAnalysis) -> None:
    """Print a short table of the stacks and any notes."""
    if analysis.stacks:
        table = Table(show_lines=False)
        table.add_column("Folder")
        table.add_column("Language")
        table.add_column("Package manager")
        table.add_column("Framework")
        table.add_column("Entry points")
        for stack in analysis.stacks:
            entries = ", ".join(entry.path for entry in stack.entry_points) or "-"
            table.add_row(
                safe_text(stack.folder),
                stack.language,
                safe_text(stack.package_manager),
                safe_text(stack.framework or "-"),
                safe_text(entries),
            )
        console.print(table)
        for stack in analysis.stacks:
            for note in stack.notes:
                console.print(f"  [yellow]{safe_text(stack.label)}:[/yellow] {safe_text(note)}")
    if analysis.docker_files:
        console.print("Docker files: " + safe_text(", ".join(analysis.docker_files)))
    for note in analysis.notes:
        console.print(f"[yellow]Note:[/yellow] {safe_text(note)}")


@app.command()
def analyze(
    path: Path = typer.Argument(Path("."), help="The project folder to analyze."),
) -> None:
    """Show the stacks dockerpilot finds in a project, without using the AI model."""
    try:
        scan = scan_project(path)
        analysis = analyze_project(scan, path)
    except DockerPilotError as error:
        fail(str(error), error.fix)
    except OSError as error:
        fail(str(error))
    console.print(f"Project: {safe_text(str(path.resolve()))}")
    print_scan_summary(scan)
    print_analysis(analysis)


if __name__ == "__main__":
    app()
