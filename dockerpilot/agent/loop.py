"""The agent loop: ask the model, run the tool it picks, repeat.

The model decides which tool comes next. The loop only checks its choice,
runs it, records what happened and enforces the limits. Every problem with a
tool call goes back to the model as a tool result, so it can recover.
"""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from dockerpilot.agent import prompts
from dockerpilot.agent.state import AgentState
from dockerpilot.llm.ollama import AssistantMessage, OllamaError, looks_like_text_tool_call
from dockerpilot.schemas.agent import AgentStatus, ToolCallRecord, ToolResult
from dockerpilot.tools.registry import ToolContext, ToolRegistry
from dockerpilot.utils.security import clean_for_log


@dataclass
class AgentEvent:
    """Something the user may want to see while the agent works."""

    kind: Literal["step", "tool_start", "tool_end", "warning", "info"]
    message: str
    tool: str = ""
    ok: bool = True


EventHandler = Callable[[AgentEvent], None]


def _no_events(event: AgentEvent) -> None:
    return None


def _assistant_message(reply: AssistantMessage) -> dict[str, Any]:
    """Turn the reply into the message we keep in the history. Thinking is dropped."""
    message: dict[str, Any] = {"role": "assistant", "content": reply.content}
    if reply.tool_calls:
        message["tool_calls"] = [
            {"function": {"name": call.function.name, "arguments": call.function.arguments}}
            for call in reply.tool_calls
        ]
    return message


def _repeat_key(name: str, arguments: dict[str, Any], state: AgentState) -> str:
    """Same tool, same arguments and same state give the same key. The reason is ignored."""
    meaningful = {key: value for key, value in arguments.items() if key != "reason"}
    return f"{name}|{json.dumps(meaningful, sort_keys=True, default=str)}|{state.fingerprint()}"


def _first_line(text: str, limit: int = 120) -> str:
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line[:limit]


def _stop(state: AgentState, status: AgentStatus, reason: str) -> None:
    state.status = status
    state.stop_reason = reason


def run_loop(
    state: AgentState,
    registry: ToolRegistry,
    context: ToolContext,
    on_event: EventHandler = _no_events,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Run the agent until it finishes, fails or reaches a limit. Updates state."""
    settings = context.settings
    tool_names = set(registry.names())
    tool_schemas = registry.schemas()
    seen_calls: set[str] = set()
    warned_text_call = False
    warned_repeat = False
    nudged = False
    deadline = state.started_at + settings.max_seconds

    while state.status == "running":
        if state.iteration >= settings.max_iterations:
            _stop(state, "stopped", f"Reached the limit of {settings.max_iterations} iterations.")
            break
        if clock() >= deadline:
            _stop(state, "stopped", f"Reached the time limit of {settings.max_seconds / 60:.0f} minutes.")
            break

        state.iteration += 1
        on_event(AgentEvent("step", f"Step {state.iteration}: waiting for {context.llm.model}"))
        try:
            reply = context.llm.chat(state.messages, tools=tool_schemas)
        except OllamaError as error:
            fix = f" Fix: {error.fix}" if error.fix else ""
            _stop(state, "failed", f"Ollama failed: {error}{fix}")
            break
        state.messages.append(_assistant_message(reply))

        if not reply.tool_calls:
            if looks_like_text_tool_call(reply.content, tool_names):
                if warned_text_call:
                    _stop(
                        state,
                        "failed",
                        f"The model {context.llm.model} keeps writing tool calls as text instead of using "
                        "native tool calling. Try another model with --model, for example qwen3:8b or llama3.1:8b.",
                    )
                    break
                warned_text_call = True
                on_event(AgentEvent("warning", "The model wrote a tool call as text; asking it to use native calls."))
                state.messages.append({"role": "user", "content": prompts.USE_NATIVE_TOOLS})
                continue
            # The model wants to finish. Only the state decides whether it succeeded.
            if state.is_success():
                _stop(state, "succeeded", "The Dockerfile passed validation and was saved.")
                break
            if not nudged:
                nudged = True
                on_event(AgentEvent("info", "The model tried to finish early; reminding it of the goal."))
                state.messages.append({"role": "user", "content": prompts.NOT_FINISHED})
                continue
            _stop(state, "failed", "The agent stopped before a validated Dockerfile was saved.")
            break

        for call in reply.tool_calls:
            name = call.function.name
            arguments = call.function.arguments
            key = _repeat_key(name, arguments, state)

            if key in seen_calls:
                if warned_repeat:
                    _stop(state, "stopped", f"The model repeated {name} with the same arguments while nothing changed.")
                    break
                warned_repeat = True
                result = ToolResult(ok=False, summary="Repeated call not run", error=prompts.repeated_call_message(name))
                on_event(AgentEvent("warning", f"{name} was repeated with no change; the model was warned.", tool=name))
            else:
                seen_calls.add(key)
                reason = str(arguments.get("reason") or _first_line(reply.content))
                on_event(AgentEvent("tool_start", reason, tool=name))
                started = clock()
                result = registry.call(name, arguments, context)
                state.tool_history.append(
                    ToolCallRecord(
                        iteration=state.iteration,
                        tool=name,
                        arguments=clean_for_log(arguments),
                        ok=result.ok,
                        summary=clean_for_log(result.summary),
                        seconds=round(clock() - started, 2),
                    )
                )
                on_event(AgentEvent("tool_end", result.summary, tool=name, ok=result.ok))

            state.messages.append({"role": "tool", "tool_name": name, "content": result.for_model()})
            if result.needs_user:
                _stop(state, "needs_input", result.error or result.summary)
                break

    # A saved, validated Dockerfile is a success even if a limit was hit later.
    if state.is_success() and state.status != "succeeded":
        note = f" (then: {state.stop_reason})" if state.stop_reason else ""
        _stop(state, "succeeded", "The Dockerfile passed validation and was saved." + note)
