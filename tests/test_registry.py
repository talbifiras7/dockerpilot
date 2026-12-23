from pathlib import Path

from pydantic import Field

from dockerpilot.agent.state import AgentState
from dockerpilot.llm.ollama import OllamaClient
from dockerpilot.schemas.agent import AgentSettings, ToolResult
from dockerpilot.tools.registry import Tool, ToolArgs, ToolContext, ToolError, ToolRegistry


class GreetArgs(ToolArgs):
    name: str = Field(..., description="Who to greet.")
    times: int = 1


def greet(args: GreetArgs, context: ToolContext) -> ToolResult:
    if args.name == "boom":
        raise RuntimeError("it broke")
    if args.name == "nobody":
        raise ToolError("Ask the user who to greet.", needs_user=True)
    return ToolResult(ok=True, summary=f"Hello {args.name} x{args.times}")


REGISTRY = ToolRegistry([Tool("greet", "Say hello.", GreetArgs, greet)])


def context() -> ToolContext:
    return ToolContext(
        state=AgentState(objective="test"),
        settings=AgentSettings(project_root=Path(".")),
        llm=OllamaClient(base_url="http://unused.test"),
    )


def test_schema_is_generated_from_the_argument_model() -> None:
    [schema] = REGISTRY.schemas()

    parameters = schema["function"]["parameters"]
    assert schema["type"] == "function"
    assert schema["function"]["name"] == "greet"
    assert parameters["required"] == ["name"]
    assert parameters["properties"]["times"]["type"] == "integer"
    assert "reason" in parameters["properties"]
    assert "title" not in parameters


def test_valid_call_runs_the_tool() -> None:
    result = REGISTRY.call("greet", {"name": "Ada", "times": 2}, context())

    assert result.ok
    assert result.summary == "Hello Ada x2"


def test_unknown_tool_is_a_result_not_an_exception() -> None:
    result = REGISTRY.call("dance", {}, context())

    assert not result.ok
    assert "greet" in result.error


def test_bad_arguments_are_a_result() -> None:
    result = REGISTRY.call("greet", {"times": "many"}, context())

    assert not result.ok
    assert "name" in result.error
    assert "times" in result.error


def test_extra_arguments_are_rejected() -> None:
    result = REGISTRY.call("greet", {"name": "Ada", "shell": "rm -rf /"}, context())

    assert not result.ok
    assert "shell" in result.error


def test_tool_exception_is_a_result() -> None:
    result = REGISTRY.call("greet", {"name": "boom"}, context())

    assert not result.ok
    assert "it broke" in result.error


def test_tool_error_can_ask_for_the_user() -> None:
    result = REGISTRY.call("greet", {"name": "nobody"}, context())

    assert result.needs_user


def test_long_reason_is_shortened() -> None:
    args = GreetArgs(name="x", reason="r" * 1000)

    assert len(args.reason) == 200
