"""The dockerpilot command-line interface."""

import sys
from pathlib import Path
from typing import NoReturn

import typer
from rich.console import Console
from rich.prompt import Confirm
from rich.syntax import Syntax
from rich.table import Table

from dockerpilot import __version__
from dockerpilot.agent.agent import run_agent
from dockerpilot.agent.loop import AgentEvent
from dockerpilot.errors import DockerPilotError
from dockerpilot.llm.ollama import DEFAULT_CONTEXT_SIZE, DEFAULT_MODEL, DEFAULT_READ_TIMEOUT, OllamaClient
from dockerpilot.schemas.agent import AgentSettings, FinalReport
from dockerpilot.schemas.project import ProjectAnalysis, ProjectScan
from dockerpilot.tools.analyzer import analyze_project
from dockerpilot.tools.registry import ToolError
from dockerpilot.tools.saver import output_path
from dockerpilot.tools.scanner import scan_project
from dockerpilot.utils.docker import DockerRunner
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


# dockerpilot analyze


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
        table = Table()
        table.add_column("Folder")
        table.add_column("Language")
        table.add_column("Package manager")
        table.add_column("Framework")
        table.add_column("Entry points")
        table.add_column("Start command")
        for stack in analysis.stacks:
            entries = ", ".join(entry.path for entry in stack.entry_points) or "-"
            start = " ".join(stack.start_commands[0].command) if stack.start_commands else "-"
            if len(stack.start_commands) > 1:
                start += f" (+{len(stack.start_commands) - 1})"
            table.add_row(
                safe_text(stack.folder),
                stack.language,
                safe_text(stack.package_manager),
                safe_text(stack.framework or "-"),
                safe_text(entries),
                safe_text(start),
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


# dockerpilot generate


STATUS_STYLES = {
    "succeeded": "bold green",
    "failed": "bold red",
    "needs_input": "bold yellow",
    "stopped": "bold yellow",
    "running": "bold",
}
CHECK_STYLES = {"passed": "green", "failed": "red", "skipped": "yellow", "warning": "yellow"}


def print_event(event: AgentEvent) -> None:
    """Show the agent's progress: the reason, the tool and a one-line result."""
    if event.kind == "step":
        console.print(f"[dim]{safe_text(event.message)}[/dim]")
    elif event.kind == "tool_start":
        reason = f"  [dim]{safe_text(event.message)}[/dim]" if event.message else ""
        console.print(f"  [bold cyan]{safe_text(event.tool)}[/bold cyan]{reason}")
    elif event.kind == "tool_end":
        mark = "[green]ok[/green]" if event.ok else "[red]failed[/red]"
        console.print(f"    {mark} {safe_text(event.message)}")
    elif event.kind == "warning":
        console.print(f"  [yellow]warning:[/yellow] {safe_text(event.message)}")
    else:
        console.print(f"  [dim]{safe_text(event.message)}[/dim]")


def print_report(report: FinalReport) -> None:
    """Print the final report. Everything in it comes from the agent's state."""
    console.rule("Report")
    status = report.status.replace("_", " ").upper()
    console.print(f"[{STATUS_STYLES[report.status]}]{status}[/]  {safe_text(report.message)}")
    if report.saved_path:
        console.print(f"Saved: [bold]{safe_text(report.saved_path)}[/bold] (version {report.candidate_version})")

    if report.validation:
        table = Table(title=f"Validation of version {report.validation.candidate_version}", title_justify="left")
        table.add_column("Check")
        table.add_column("Result")
        table.add_column("Details")
        for check in report.validation.checks:
            style = CHECK_STYLES[check.status]
            table.add_row(check.name, f"[{style}]{check.status}[/{style}]", safe_text(check.message))
        console.print(table)
    elif report.candidate_version:
        console.print("[yellow]The current Dockerfile was not validated.[/yellow]")

    if report.dockerfile:
        title = "Saved Dockerfile" if report.saved_path else f"Last candidate (version {report.candidate_version}, not saved)"
        console.print(f"\n[bold]{title}[/bold]")
        console.print(Syntax(report.dockerfile, "docker", line_numbers=True, word_wrap=True))

    for label, items in (("Assumptions", report.assumptions), ("Uncertainties", report.uncertainties)):
        if items:
            console.print(f"\n[bold]{label}[/bold] (from the model)")
            for item in items:
                console.print(f"  - {safe_text(item)}")

    for source, label in (("rule", "Issues found by dockerpilot's rules"), ("model", "Recommendations from the model")):
        suggestions = [s for s in report.suggestions if s.source == source]
        if suggestions:
            console.print(f"\n[bold]{label}[/bold]")
            for s in suggestions:
                console.print(f"  ({s.priority}) [bold]{safe_text(s.title)}[/bold]: {safe_text(s.description)}")
                console.print(f"      [dim]why: {safe_text(s.reason)}[/dim]")

    calls = len(report.tool_calls)
    failed = sum(1 for record in report.tool_calls if not record.ok)
    console.print(
        f"\n{report.iterations} model steps, {calls} tool calls ({failed} failed), {report.elapsed_seconds:.0f} s."
    )


@app.command()
def generate(
    path: Path = typer.Argument(Path("."), help="The project folder."),
    model: str = typer.Option(DEFAULT_MODEL, help="The Ollama model to use. It must support tool calling."),
    output: Path = typer.Option(Path("Dockerfile"), "--output", "-o", help="Where to save, inside the project."),
    force: bool = typer.Option(False, help="Overwrite the output file if it exists."),
    build: bool = typer.Option(
        False, help="Run a real docker build to validate. A build runs the project's own install scripts."
    ),
    stack: str | None = typer.Option(None, help="The stack to containerize, as FOLDER or FOLDER:LANGUAGE."),
    start_command: str | None = typer.Option(None, help="How to start the program, if dockerpilot cannot tell."),
    port: list[int] = typer.Option([], help="A port the program listens on (repeat for more)."),
    max_iterations: int = typer.Option(15, min=1, max=100, help="The most model steps."),
    max_minutes: float = typer.Option(15.0, min=0.5, help="The longest the whole run may take."),
    llm_timeout: float = typer.Option(DEFAULT_READ_TIMEOUT, help="Seconds to wait for one model answer."),
    context_size: int = typer.Option(DEFAULT_CONTEXT_SIZE, help="The model's context window, in tokens."),
    gpu_layers: int | None = typer.Option(None, help="Model layers on the GPU (lower it if memory runs out)."),
    think: bool = typer.Option(False, help="Let models that can think do so (slower)."),
    log: Path | None = typer.Option(None, help="Write the tool-call log (no secrets or file contents) here."),
) -> None:
    """Write, validate and save a Dockerfile with a local AI agent."""
    if not path.is_dir():
        fail(f"{path} is not a directory")
    interactive = sys.stdin.isatty() and console.is_terminal
    settings = AgentSettings(
        project_root=path.resolve(),
        output=output,
        force=force,
        build=build,
        interactive=interactive,
        max_iterations=max_iterations,
        max_seconds=max_minutes * 60,
        stack=stack,
        start_command=start_command,
        ports=port,
        log_file=log,
    )
    try:
        output_path(settings)  # fail now, not after ten minutes of work
    except ToolError as error:
        fail(str(error))

    llm = OllamaClient(
        model=model, read_timeout=llm_timeout, context_size=context_size, gpu_layers=gpu_layers, think=think
    )
    try:
        llm.check_ready()
    except DockerPilotError as error:
        fail(str(error), error.fix)

    console.print(f"[bold]dockerpilot[/bold] {__version__}: model {safe_text(model)}, project {safe_text(str(path.resolve()))}")
    if build:
        console.print("[yellow]--build: a real docker build will run the project's own install scripts.[/yellow]")

    def ask(question: str) -> bool:
        return Confirm.ask(f"[bold yellow]?[/bold yellow] {safe_text(question)}", console=console, default=False)

    def warn(message: str) -> None:
        console.print(f"  [yellow]warning:[/yellow] {safe_text(message)}")

    try:
        report = run_agent(settings, llm, docker=DockerRunner(), ask=ask, warn=warn, on_event=print_event)
    except KeyboardInterrupt:
        error_console.print("[bold red]Stopped by the user.[/bold red] Nothing more was saved.")
        raise typer.Exit(code=130) from None
    except OSError as error:
        fail(str(error))
    finally:
        llm.close()
    print_report(report)
    if report.status != "succeeded":
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
