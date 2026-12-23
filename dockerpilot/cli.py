import typer

from dockerpilot import __version__

app = typer.Typer()


@app.callback()
def main() -> None:
    """dockerpilot command-line interface."""


@app.command()
def version() -> None:
    """Print the dockerpilot version."""
    typer.echo(__version__)


if __name__ == "__main__":
    app()
