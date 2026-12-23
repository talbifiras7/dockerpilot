"""Set up one agent run: the tools, the first messages, the loop and the report."""

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from dockerpilot.agent import prompts
from dockerpilot.agent.loop import EventHandler, run_loop
from dockerpilot.agent.state import AgentState
from dockerpilot.llm.ollama import OllamaClient
from dockerpilot.schemas.agent import AgentSettings, FinalReport, ToolCallRecord
from dockerpilot.tools.analyzer import ANALYZE_TOOL
from dockerpilot.tools.diagnostics import BUILD_ERRORS_TOOL
from dockerpilot.tools.generator import GENERATE_TOOL
from dockerpilot.tools.optimizer import OPTIMIZE_TOOL
from dockerpilot.tools.registry import ToolContext, ToolRegistry
from dockerpilot.tools.saver import SAVE_TOOL
from dockerpilot.tools.scanner import SCAN_TOOL
from dockerpilot.tools.validator import VALIDATE_TOOL


def build_registry() -> ToolRegistry:
    """Return the registry with every tool the agent may call."""
    return ToolRegistry(
        [SCAN_TOOL, ANALYZE_TOOL, GENERATE_TOOL, VALIDATE_TOOL, BUILD_ERRORS_TOOL, OPTIMIZE_TOOL, SAVE_TOOL]
    )


def new_state(settings: AgentSettings, started_at: float) -> AgentState:
    """Return a fresh state with the system prompt and the objective."""
    objective = prompts.objective_message(settings.project_root.resolve().name)
    return AgentState(
        objective=objective,
        started_at=started_at,
        messages=[
            {"role": "system", "content": prompts.AGENT_SYSTEM_PROMPT},
            {"role": "user", "content": objective},
        ],
    )


def build_report(state: AgentState, elapsed_seconds: float) -> FinalReport:
    """Build the final report from the state alone. The model's claims are not used."""
    candidate = state.candidate
    validation = state.current_validation()
    build = state.current_build()
    succeeded = state.is_success()
    status = "succeeded" if succeeded else ("failed" if state.status in ("running", "succeeded") else state.status)
    message = state.stop_reason or "The agent stopped."
    if not succeeded and state.saved_version is not None:
        message += f" Note: {state.saved_path} holds an earlier candidate (version {state.saved_version})."
    return FinalReport(
        status=status,
        message=message,
        iterations=state.iteration,
        elapsed_seconds=round(elapsed_seconds, 1),
        saved_path=state.saved_path if succeeded else None,
        dockerfile=candidate.content if candidate else None,
        candidate_version=candidate.version if candidate else None,
        validation=validation,
        build=build,
        assumptions=candidate.assumptions if candidate else [],
        uncertainties=candidate.uncertainties if candidate else [],
        suggestions=state.suggestions,
        tool_calls=state.tool_history,
    )


def write_log(path: Path, records: list[ToolCallRecord]) -> None:
    """Write the tool-call log as JSON lines. Records hold no secrets or file contents."""
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record.model_dump(), ensure_ascii=False) + "\n")


def run_agent(
    settings: AgentSettings,
    llm: OllamaClient,
    docker: Any = None,
    ask: Callable[[str], bool] | None = None,
    warn: Callable[[str], None] | None = None,
    on_event: EventHandler | None = None,
    registry: ToolRegistry | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> FinalReport:
    """Run the agent once and return its report. Ollama must already be checked."""
    state = new_state(settings, started_at=clock())
    context = ToolContext(state=state, settings=settings, llm=llm, docker=docker)
    if ask is not None:
        context.ask = ask
    if warn is not None:
        context.warn = warn
    loop_kwargs = {"on_event": on_event} if on_event is not None else {}
    run_loop(state, registry or build_registry(), context, clock=clock, **loop_kwargs)
    report = build_report(state, clock() - state.started_at)
    if settings.log_file is not None:
        write_log(settings.log_file, state.tool_history)
    return report
