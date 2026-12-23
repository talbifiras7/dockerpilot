"""The get_build_errors tool: the few build output lines that explain a failure."""

import re

from dockerpilot.schemas.agent import ToolResult
from dockerpilot.tools.registry import Tool, ToolArgs, ToolContext, ToolError
from dockerpilot.utils.security import redact_secrets

MAX_ERROR_LINES = 25
MAX_LINE_LENGTH = 300

_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_ERROR_HINT = re.compile(
    r"(?i)(error|failed|failure|not found|no such file|cannot|could not|denied|exit code|"
    r"non-zero|unable to|invalid|ERR!|^E: |fatal|warning:)"
)


def relevant_error_lines(output: str, limit: int = MAX_ERROR_LINES) -> list[str]:
    """Return the lines that look like errors, shortened and with secrets removed.

    Without any such line, return the last lines of the output instead.
    """
    lines = [_ANSI_ESCAPE.sub("", line).strip() for line in output.splitlines()]
    lines = [line for line in lines if line]
    matching = [line for line in lines if _ERROR_HINT.search(line)]
    chosen = matching[-limit:] if matching else lines[-15:]
    shortened = [line if len(line) <= MAX_LINE_LENGTH else line[:MAX_LINE_LENGTH] + "..." for line in chosen]
    return [redact_secrets(line) for line in shortened]


class BuildErrorArgs(ToolArgs):
    """get_build_errors takes no arguments besides the reason."""


def run_build_errors_tool(args: BuildErrorArgs, context: ToolContext) -> ToolResult:
    state = context.state
    build = state.current_build()
    if build is None or build.status == "passed":
        validation = state.current_validation()
        failed_check = next(
            (c for c in (validation.failed_checks() if validation else []) if c.name == "docker_build_check"), None
        )
        if failed_check is None:
            raise ToolError(
                "There are no build errors for the current Dockerfile: no build failed. "
                "Use the validation results instead."
            )
        lines = relevant_error_lines(failed_check.message)
        source = "docker build --check"
    else:
        lines = relevant_error_lines(build.output)
        source = "docker build" if build.status == "failed" else "docker build (timed out)"
    return ToolResult(
        ok=True,
        summary=f"{len(lines)} relevant lines from {source} of version {state.candidate.version}",
        data={
            "source": source,
            "lines": lines,
            "next_step": "Call generate_dockerfile with feedback based on these errors, then validate again.",
        },
    )


BUILD_ERRORS_TOOL = Tool(
    name="get_build_errors",
    description="Return the relevant error lines of the last failed docker build of the current Dockerfile.",
    args_model=BuildErrorArgs,
    run=run_build_errors_tool,
)
