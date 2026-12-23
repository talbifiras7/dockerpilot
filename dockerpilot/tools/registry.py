"""The list of tools the model may call, and the one place that runs them.

Each tool has a name, a description, a Pydantic model for its arguments and a
function that returns a ToolResult. The JSON schemas sent to the model are
generated from the argument models, so the two can never disagree.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from dockerpilot.agent.state import AgentState
from dockerpilot.llm.ollama import OllamaClient
from dockerpilot.schemas.agent import AgentSettings, ToolResult
from dockerpilot.utils.security import redact_secrets

MAX_REASON_LENGTH = 200


class ToolArgs(BaseModel):
    """Base class for tool arguments. Unknown arguments are rejected."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field("", description="One short sentence: why you are calling this tool now.")

    @field_validator("reason")
    @classmethod
    def _shorten_reason(cls, value: str) -> str:
        return value.strip()[:MAX_REASON_LENGTH]


class ToolError(Exception):
    """An expected tool failure. The message goes back to the model.

    needs_user=True stops the agent: only the user can solve the problem.
    """

    def __init__(self, message: str, needs_user: bool = False) -> None:
        super().__init__(message)
        self.needs_user = needs_user


def _never(question: str) -> bool:
    return False


def _ignore(message: str) -> None:
    return None


@dataclass
class ToolContext:
    """What a tool may use. The settings come from the user, never the model."""

    state: AgentState
    settings: AgentSettings
    llm: OllamaClient
    docker: Any = None  # a DockerRunner; Any keeps this module free of Docker imports
    ask: Callable[[str], bool] = _never  # asks the user a yes/no question
    warn: Callable[[str], None] = _ignore  # shows the user a warning


ToolFunction = Callable[[Any, ToolContext], ToolResult]


@dataclass
class Tool:
    name: str
    description: str
    args_model: type[ToolArgs]
    run: ToolFunction


def _without_titles(schema: Any) -> Any:
    """Remove Pydantic's "title" entries, which only cost the model tokens."""
    if isinstance(schema, dict):
        return {
            key: _without_titles(value)
            for key, value in schema.items()
            if not (key == "title" and isinstance(value, str))
        }
    if isinstance(schema, list):
        return [_without_titles(item) for item in schema]
    return schema


def _describe_validation_error(error: ValidationError) -> str:
    parts = []
    for problem in error.errors()[:5]:
        where = ".".join(str(part) for part in problem["loc"]) or "arguments"
        parts.append(f"{where}: {problem['msg']}")
    return "; ".join(parts)


class ToolRegistry:
    def __init__(self, tools: list[Tool] | None = None) -> None:
        self._tools: dict[str, Tool] = {}
        for tool in tools or []:
            self.add(tool)

    def add(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"A tool named {tool.name} is already registered")
        self._tools[tool.name] = tool

    def names(self) -> list[str]:
        return list(self._tools)

    def schemas(self) -> list[dict[str, Any]]:
        """Return the tools in the format Ollama's "tools" field expects."""
        schemas = []
        for tool in self._tools.values():
            parameters = _without_titles(tool.args_model.model_json_schema())
            parameters.pop("description", None)  # the class docstring is for readers of the code
            schemas.append(
                {
                    "type": "function",
                    "function": {"name": tool.name, "description": tool.description, "parameters": parameters},
                }
            )
        return schemas

    def call(self, name: str, arguments: dict[str, Any], context: ToolContext) -> ToolResult:
        """Run a tool. Problems come back as a failed ToolResult, never as an exception."""
        tool = self._tools.get(name)
        if tool is None:
            return ToolResult(
                ok=False,
                summary=f"Unknown tool {name}",
                error=f"There is no tool named {name!r}. Available tools: {', '.join(self._tools)}.",
            )
        try:
            args = tool.args_model.model_validate(arguments)
        except ValidationError as error:
            return ToolResult(
                ok=False,
                summary=f"Invalid arguments for {name}",
                error=f"Invalid arguments: {_describe_validation_error(error)}. Check the tool's parameters.",
            )
        try:
            return tool.run(args, context)
        except ToolError as error:
            return ToolResult(ok=False, summary=str(error), error=str(error), needs_user=error.needs_user)
        except Exception as error:  # a bug or an unexpected system problem
            message = redact_secrets(f"{name} failed unexpectedly: {type(error).__name__}: {error}")
            return ToolResult(ok=False, summary=message, error=message)
