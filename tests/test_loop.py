"""Agent loop tests with scripted model replies and small stand-in tools."""

import json
from pathlib import Path

from conftest import FakeOllama, tool_call

from dockerpilot.agent.agent import run_agent
from dockerpilot.llm.ollama import OllamaClient
from dockerpilot.schemas.agent import AgentSettings, Check, DockerfileCandidate, ToolResult, ValidationResult
from dockerpilot.tools.registry import Tool, ToolArgs, ToolContext, ToolError, ToolRegistry


class NoArgs(ToolArgs):
    pass


class ValidateArgs(ToolArgs):
    should_pass: bool = True


def make_candidate(args: NoArgs, context: ToolContext) -> ToolResult:
    state = context.state
    version = state.candidate.version + 1 if state.candidate else 1
    state.candidate = DockerfileCandidate(version=version, content="FROM python:3.12-slim", stack=". (python)")
    return ToolResult(ok=True, summary=f"Candidate v{version}")


def validate(args: ValidateArgs, context: ToolContext) -> ToolResult:
    state = context.state
    if state.candidate is None:
        raise ToolError("No candidate yet; call make_candidate first.")
    status = "passed" if args.should_pass else "failed"
    state.validations.append(
        ValidationResult(candidate_version=state.candidate.version, checks=[Check(name="x", status=status, message="")])
    )
    return ToolResult(ok=args.should_pass, summary=f"Validation {status}")


def save(args: NoArgs, context: ToolContext) -> ToolResult:
    state = context.state
    if not state.candidate_is_valid():
        raise ToolError("The current candidate has not passed validation.")
    state.saved_version = state.candidate.version
    state.saved_path = "Dockerfile"
    return ToolResult(ok=True, summary="Saved")


def ask_user(args: NoArgs, context: ToolContext) -> ToolResult:
    raise ToolError("No start command found. Pass --start-command.", needs_user=True)


REGISTRY = ToolRegistry(
    [
        Tool("make_candidate", "Make a candidate.", NoArgs, make_candidate),
        Tool("validate", "Validate it.", ValidateArgs, validate),
        Tool("save", "Save it.", NoArgs, save),
        Tool("ask_user", "Needs the user.", NoArgs, ask_user),
    ]
)


def run(replies: list, tmp_path: Path, online: bool = True, clock=None, **settings):
    fake = FakeOllama(replies=replies, online=online)
    llm = OllamaClient(base_url="http://ollama.test", transport=fake.transport())
    agent_settings = AgentSettings(project_root=tmp_path, **settings)
    kwargs = {"clock": clock} if clock else {}
    return run_agent(agent_settings, llm, registry=REGISTRY, **kwargs), fake


def tool_messages(fake: FakeOllama) -> list[dict]:
    last_request = fake.requests[-1]
    return [m for m in last_request["messages"] if m["role"] == "tool"]


def test_success_needs_validation_and_save(tmp_path: Path) -> None:
    report, _ = run(
        [tool_call("make_candidate"), tool_call("validate"), tool_call("save"), {"content": "Done."}],
        tmp_path,
    )

    assert report.status == "succeeded"
    assert report.saved_path == "Dockerfile"
    assert [record.tool for record in report.tool_calls] == ["make_candidate", "validate", "save"]


def test_validation_failure_is_corrected(tmp_path: Path) -> None:
    report, _ = run(
        [
            tool_call("make_candidate"),
            tool_call("validate", should_pass=False),
            tool_call("make_candidate"),
            tool_call("validate"),
            tool_call("save"),
            {"content": "Fixed and saved."},
        ],
        tmp_path,
    )

    assert report.status == "succeeded"
    assert report.candidate_version == 2


def test_tools_in_another_order_get_errors_back(tmp_path: Path) -> None:
    report, fake = run(
        [tool_call("save"), tool_call("validate"), tool_call("make_candidate"), tool_call("validate"),
         tool_call("save"), {"content": "Done."}],
        tmp_path,
    )

    assert report.status == "succeeded"
    first_two = tool_messages(fake)[:2]
    assert "not passed validation" in first_two[0]["content"]
    assert "No candidate yet" in first_two[1]["content"]


def test_model_claiming_success_without_saving_fails(tmp_path: Path) -> None:
    report, fake = run(
        [tool_call("make_candidate"), {"content": "The Dockerfile is saved!"}, {"content": "Really, it is saved."}],
        tmp_path,
    )

    assert report.status == "failed"
    assert report.saved_path is None
    # The model was reminded once before the run ended.
    assert any("No validated Dockerfile" in m["content"] for m in fake.requests[-1]["messages"] if m["role"] == "user")


def test_repeated_call_is_warned_once_then_stops(tmp_path: Path) -> None:
    report, fake = run([tool_call("make_candidate")] + [tool_call("validate")] * 4, tmp_path)

    assert report.status == "stopped"
    assert "repeated validate" in report.message
    # The second validate runs: the first one changed the state. The third is the repeat.
    assert [record.tool for record in report.tool_calls] == ["make_candidate", "validate", "validate"]
    assert "already called validate" in tool_messages(fake)[-1]["content"]


def test_iteration_limit_stops_the_run(tmp_path: Path) -> None:
    report, fake = run([tool_call("make_candidate")] * 10, tmp_path, max_iterations=3)

    assert report.status == "stopped"
    assert "3 iterations" in report.message
    assert len(fake.requests) == 3


def test_time_limit_stops_the_run(tmp_path: Path) -> None:
    times = iter([0.0, 10.0, 100.0, 1000.0, 5000.0])

    report, _ = run([tool_call("make_candidate")] * 5, tmp_path, clock=lambda: next(times, 9999.0), max_seconds=60)

    assert report.status == "stopped"
    assert "time limit" in report.message


def test_unknown_tool_goes_back_to_the_model(tmp_path: Path) -> None:
    report, fake = run(
        [tool_call("delete_everything"), tool_call("make_candidate"), tool_call("validate"), tool_call("save"),
         {"content": "Done."}],
        tmp_path,
    )

    assert report.status == "succeeded"
    assert "no tool named" in tool_messages(fake)[0]["content"]


def test_bad_arguments_go_back_to_the_model(tmp_path: Path) -> None:
    report, fake = run(
        [tool_call("make_candidate"), tool_call("validate", should_pass="maybe", extra=1), tool_call("validate"),
         tool_call("save"), {"content": "Done."}],
        tmp_path,
    )

    assert report.status == "succeeded"
    error = json.loads(tool_messages(fake)[1]["content"])["error"]
    assert "should_pass" in error and "extra" in error


def test_tool_result_message_format(tmp_path: Path) -> None:
    _, fake = run([tool_call("make_candidate"), {"content": "x"}, {"content": "x"}], tmp_path)

    message = tool_messages(fake)[0]
    assert message["tool_name"] == "make_candidate"
    assert json.loads(message["content"])["ok"] is True


def test_needs_user_stops_with_needs_input(tmp_path: Path) -> None:
    report, fake = run([tool_call("ask_user"), tool_call("make_candidate")], tmp_path)

    assert report.status == "needs_input"
    assert "--start-command" in report.message
    assert len(fake.requests) == 1


def test_text_tool_call_is_corrected_once_then_fails(tmp_path: Path) -> None:
    text_call = {"content": '{"name": "make_candidate", "arguments": {}}'}

    report, fake = run([text_call, text_call], tmp_path)

    assert report.status == "failed"
    assert "--model" in report.message
    assert report.tool_calls == []  # text is never executed
    assert any("native tool-calling" in m["content"] for m in fake.requests[-1]["messages"] if m["role"] == "user")


def test_text_tool_call_then_native_call_continues(tmp_path: Path) -> None:
    report, _ = run(
        [{"content": "<tool_call>make_candidate</tool_call>"}, tool_call("make_candidate"), tool_call("validate"),
         tool_call("save"), {"content": "Done."}],
        tmp_path,
    )

    assert report.status == "succeeded"


def test_ollama_offline_gives_a_failed_report(tmp_path: Path) -> None:
    report, _ = run([], tmp_path, online=False)

    assert report.status == "failed"
    assert "ollama serve" in report.message


def test_log_has_no_secrets(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"

    run(
        [tool_call("make_candidate", reason="use token=supersecret123 and https://bob:hunter2@example.com/x"),
         {"content": "x"}, {"content": "x"}],
        tmp_path,
        log_file=log,
    )

    text = log.read_text(encoding="utf-8")
    assert "make_candidate" in text
    assert "supersecret123" not in text
    assert "hunter2" not in text
