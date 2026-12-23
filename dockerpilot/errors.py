"""Errors that dockerpilot reports to the user as one clear line."""


class DockerPilotError(Exception):
    """An expected problem, such as a missing folder or Ollama not running.

    fix, when given, is the command or action that solves the problem.
    """

    def __init__(self, message: str, fix: str | None = None) -> None:
        super().__init__(message)
        self.fix = fix
