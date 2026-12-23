"""The save_dockerfile tool: write the current validated candidate to disk.

The model cannot choose the path or the content. The path comes from the
user's --output and must be inside the project; the content is the current
candidate, and only if it passed validation. An existing file is never
overwritten without --force or the user's yes.
"""

import os
from pathlib import Path, PurePath

from dockerpilot.schemas.agent import AgentSettings, ToolResult
from dockerpilot.tools.registry import Tool, ToolArgs, ToolContext, ToolError
from dockerpilot.utils.filesystem import is_link
from dockerpilot.utils.security import resolve_inside_root


def output_path(settings: AgentSettings) -> tuple[Path, str]:
    """Return the absolute target and its project-relative name, or raise ToolError.

    A relative --output is relative to the project folder.
    """
    root = settings.project_root.resolve()
    requested = settings.output if settings.output.is_absolute() else root / settings.output
    try:
        target = resolve_inside_root(root, requested)
    except ValueError as error:
        raise ToolError(f"--output {settings.output} is outside the project folder.", needs_user=True) from error

    # Refuse a symlink on the way, so the file cannot land somewhere else.
    current = root
    for part in PurePath(os.path.relpath(requested, root)).parts:
        current = current / part
        if is_link(current):
            raise ToolError(f"--output {settings.output} goes through a symlink.", needs_user=True)
    return target, target.relative_to(root).as_posix()


class SaveArgs(ToolArgs):
    """save_dockerfile takes no path: the user chooses it with --output."""


def run_save_tool(args: SaveArgs, context: ToolContext) -> ToolResult:
    state = context.state
    settings = context.settings
    if state.candidate is None:
        raise ToolError("There is no Dockerfile yet. Call generate_dockerfile first.")
    if state.current_validation() is None:
        raise ToolError(f"Version {state.candidate.version} has not been validated. Call validate_dockerfile first.")
    if not state.candidate_is_valid():
        raise ToolError(f"Version {state.candidate.version} did not pass validation, so it cannot be saved.")

    target, name = output_path(settings)
    if target.is_dir():
        raise ToolError(f"{name} is a folder. Choose a file with --output.", needs_user=True)
    if target.exists() and not settings.force:
        allowed = settings.interactive and context.ask(f"{name} already exists. Overwrite it?")
        if not allowed:
            raise ToolError(f"{name} already exists. Rerun with --force to overwrite it, or use --output.", needs_user=True)

    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.dockerpilot-tmp")
    temporary.write_text(state.candidate.content, encoding="utf-8", newline="\n")
    os.replace(temporary, target)  # all or nothing: never a half-written file

    state.saved_path = name
    state.saved_version = state.candidate.version
    return ToolResult(
        ok=True,
        summary=f"Saved version {state.candidate.version} to {name}",
        data={"path": name, "next_step": "Reply with a short plain-text summary to finish."},
    )


SAVE_TOOL = Tool(
    name="save_dockerfile",
    description=(
        "Save the current Dockerfile, only after it passed validate_dockerfile. The file path is chosen "
        "by the user, not by you."
    ),
    args_model=SaveArgs,
    run=run_save_tool,
)
